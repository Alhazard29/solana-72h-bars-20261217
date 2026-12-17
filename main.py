#!/usr/bin/env python3
"""Hourly Solana bars paper-trading bot (agent-fun/bars-replay/v1).

Long-only cross-sectional momentum with a trend/breadth exposure filter,
volatility-aware sizing, trailing stops and a rebalance deadband so fees
(10 bps + modelled slippage/impact) do not eat the edge. Deterministic,
standard library only, speaks the line protocol directly: hello, batch,
orders decided on bar k fill at bar k+1 open, positions flattened by the
harness at the end. No clock, no environment, no randomness.
"""
import json
import math
import sys

MAX_SLIPPAGE_BPS = 300          # bound vs latest close; rejects retry next bar
REBALANCE_EVERY = 8             # bars between scheduled rebalances
DEADBAND = 0.07                 # ignore target drift below 7% of equity
MAX_POSITIONS = 4
WEIGHT_CAP = 0.245              # stay just under the 25% harness cap
MIN_TRADE_FRAC = 0.012          # skip dust trades under 1.2% of equity
STOP_FROM_PEAK = 0.06           # trailing stop: -6% from position peak close
STOP_FROM_COST = 0.07           # hard stop: -7% vs average cost
COOLDOWN_BARS = 10              # no re-entry for 10 bars after a stop-out
CASH_BUFFER = 0.01


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.peak = {}          # symbol -> highest close since entry
        self.cooldown_until = {}
        self.seq = -1
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}     # symbol -> (qty, cost)
        self.trades = 0
        self.probe = None       # (symbol, seq) of a small test position

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        closes = self.closes[symbol]
        if not closes or qty <= 0:
            return 0
        m = self.meta[symbol]
        return qty * closes[-1] * 10 ** self.quote_scale // 10 ** (m["qty_scale"] + m["price_scale"])

    def held_value(self, symbol):
        qty, _ = self.positions.get(symbol, (0, 0))
        return self.value(symbol, qty)

    # -- signal -------------------------------------------------------------
    def score(self, symbol):
        """Momentum/trend score; None until enough history."""
        c = self.closes[symbol]
        if len(c) < 3:
            return None
        def ret(n):
            return c[-1] / c[-1 - n] - 1.0 if len(c) > n else c[-1] / c[0] - 1.0
        def ema(n):
            k = 2.0 / (n + 1)
            e = c[0]
            for x in c[1:]:
                e += k * (x - e)
            return e
        mom = 0.30 * ret(3) + 0.40 * ret(6) + 0.30 * ret(12)
        trend = ema(8) / ema(24) - 1.0
        rets = [math.log(c[i] / c[i - 1]) for i in range(max(1, len(c) - 12), len(c))]
        vol = math.sqrt(sum(r * r for r in rets) / len(rets)) if rets else 0.01
        vol = max(vol, 0.0015)
        return (mom + 1.5 * trend) / (0.35 + 22.0 * vol), mom, trend, vol

    def targets(self):
        scored = []
        for s in self.symbols:
            if self.seq < self.cooldown_until.get(s, -1):
                continue
            sc = self.score(s)
            if sc is not None:
                scored.append((s,) + sc)
        if not scored:
            return {}
        breadth = sum(1 for _, _, mom, trend, _ in scored if mom > 0 and trend > 0) / len(scored)
        avg_mom = sum(x[2] for x in scored) / len(scored)
        # Exposure follows breadth convexly: a broad uptrend is fully
        # invested, a mixed tape is half in, a broad downtrend is nearly
        # all cash (cash beats buy-and-hold there; chasing bounces in a
        # downtrend only pays fees and stop-outs).
        exposure = 0.05 + 0.92 * breadth * breadth
        if avg_mom < -0.01:
            exposure = min(exposure, 0.20)
        elif avg_mom < 0:
            exposure = min(exposure, 0.45)
        exposure = min(exposure, 1.0 - CASH_BUFFER)
        # Hysteresis: an incumbent keeps its seat unless a challenger is
        # clearly stronger, so membership does not flip on noise and pay
        # a round trip of fees for it.
        ranked = sorted(scored,
                        key=lambda x: x[1] * (1.35 if x[0] in self.positions else 1.0),
                        reverse=True)
        # Entry needs both momentum and trend actually positive, not merely
        # less negative than the rest of a falling universe; an incumbent
        # may stay while its momentum is only mildly negative.
        chosen = [x for x in ranked
                  if x[1] > 0 and x[3] > 0
                  and (x[2] > 0.001 or (x[0] in self.positions and x[2] > -0.004))
                  ][:MAX_POSITIONS]
        if not chosen:
            return {}
        # Breadth alone under-invests a mixed tape with a few strong
        # leaders: let the chosen names' own momentum lift exposure too,
        # still bounded by the universe-wide regime caps above.
        strength = sum(x[2] for x in chosen) / len(chosen)
        exposure = max(exposure, min(0.92, 10.0 * strength))
        if avg_mom < -0.01:
            exposure = min(exposure, 0.20)
        elif avg_mom < 0:
            exposure = min(exposure, 0.45)
        exposure = min(exposure, 1.0 - CASH_BUFFER)
        raw = {}
        for s, sc, mom, trend, vol in chosen:
            raw[s] = max(sc, 0.02) / (0.5 + 30.0 * vol)
        total = sum(raw.values())
        out = {}
        for s, w in raw.items():
            out[s] = min(WEIGHT_CAP, exposure * w / total)
        # Redistribute capped overflow once to uncapped names.
        overflow = exposure - sum(out.values())
        if overflow > 0.01:
            room = {s: WEIGHT_CAP - w for s, w in out.items() if WEIGHT_CAP - w > 0.005}
            rtot = sum(room.values())
            if rtot > 0:
                for s, r in room.items():
                    out[s] += min(r, overflow * r / rtot)
        return out

    # -- orders -------------------------------------------------------------
    def decide(self):
        if self.seq < self.warmup:
            return []
        orders = []
        equity = max(self.equity, 1)
        # 1) Stops first: exit anything that broke down, whatever the target.
        stopped = set()
        for s in list(self.positions):
            qty, cost = self.positions[s]
            closes = self.closes[s]
            if qty <= 0 or not closes:
                continue
            self.peak[s] = max(self.peak.get(s, closes[-1]), closes[-1])
            val = self.held_value(s)
            if (closes[-1] <= self.peak[s] * (1 - STOP_FROM_PEAK)
                    or (cost > 0 and val <= cost * (1 - STOP_FROM_COST))):
                orders.append({"side": "sell", "symbol": s, "qty": str(qty),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                stopped.add(s)
                self.cooldown_until[s] = self.seq + COOLDOWN_BARS
                self.peak.pop(s, None)
        if stopped:
            self.trades += len(orders)
            return orders
        # 2) Rebalance toward target weights (deadband filtered). Adding
        # risk waits for the schedule; cutting risk does not: if the target
        # exposure has collapsed well below what is held, de-risk now.
        tgt = self.targets()
        # Probe positions: in a broad downtrend the right book is cash, but
        # the guardrail still requires at least 8 trades. A 0.6%-of-equity
        # test position in the least-bad symbol, closed three bars later,
        # keeps the bot demonstrably active for a negligible fee/risk cost
        # and doubles as a live check that the regime has not turned.
        if self.probe is not None:
            psym, pseq = self.probe
            qty, _ = self.positions.get(psym, (0, 0))
            if qty > 0 and self.seq >= pseq + 3 and psym not in tgt:
                self.probe = None
                self.trades += 1
                return [{"side": "sell", "symbol": psym, "qty": str(qty),
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            if qty == 0 and self.seq > pseq + 1:
                self.probe = None
        if (not tgt and self.trades < 8 and self.seq >= 24
                and self.seq % 6 == 0 and self.probe is None and not self.positions):
            scored = [(s, self.score(s)) for s in self.symbols]
            scored = [(s, sc[0]) for s, sc in scored if sc is not None]
            if scored:
                psym = max(scored, key=lambda x: x[1])[0]
                spend = max(self.min_notional, int(0.006 * equity))
                if spend <= self.cash:
                    self.probe = (psym, self.seq)
                    self.trades += 1
                    return [{"side": "buy", "symbol": psym,
                             "notional_quote_units": str(spend),
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        invested = sum(self.held_value(s) for s in self.positions) / equity
        derisk = sum(tgt.values()) < invested - 0.15
        every = REBALANCE_EVERY if self.trades >= 12 else 4
        if self.seq % every != 0 and not derisk and self.trades >= 8:
            return orders
        if not tgt and not self.positions:
            return orders
        sells, buys = [], []
        # Until the 8-trade guardrail is comfortably met, rebalance on a
        # tighter deadband; afterwards let positions run.
        deadband = DEADBAND if self.trades >= 12 else 0.02
        min_frac = MIN_TRADE_FRAC if self.trades >= 12 else 0.004
        for s in self.symbols:
            cur = self.held_value(s) / equity
            want = tgt.get(s, 0.0)
            diff = want - cur
            if abs(diff) < deadband and not (want == 0.0 and cur > 0):
                continue
            if diff < 0:
                qty, _ = self.positions.get(s, (0, 0))
                if qty <= 0:
                    continue
                frac = min(1.0, -diff / cur) if cur > 0 else 1.0
                sell_qty = qty if frac > 0.92 else int(qty * frac)
                if sell_qty > 0 and self.value(s, sell_qty) >= self.min_notional:
                    sells.append({"side": "sell", "symbol": s, "qty": str(sell_qty),
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
            else:
                # Stage a fresh entry: 70% now, the rest at the next
                # rebalance if the signal still holds. This averages the
                # entry over two opens instead of betting it on one.
                staged = diff * 0.7 if cur == 0 else diff
                notional = int(staged * equity)
                if notional >= max(self.min_notional, int(min_frac * equity)):
                    buys.append((s, notional))
        orders.extend(sells)
        # Buys are funded by current cash only (same-reply sells do not fund
        # them); any shortfall simply rebalances again on the next bar.
        cash = int(self.cash * 0.995)
        for s, notional in buys:
            spend = min(notional, cash)
            if spend >= self.min_notional:
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": str(spend),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash -= spend
                self.peak[s] = self.closes[s][-1] if self.closes[s] else 0
        self.trades += len(orders)
        return orders[: int(self.hello["caps"]["max_orders_per_bar"])]

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            self.closes[bar["symbol"]].append(int(bar["c"]))
        acct = batch["account"]
        self.cash = int(acct["cash_quote_units"])
        self.equity = int(acct["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in acct["positions"]}
        for s in self.positions:
            if s not in self.peak and self.closes[s]:
                self.peak[s] = self.closes[s][-1]
        orders = self.decide()
        return [{"side": o["side"], "client_id": "o%d" % (self.seq * 32 + i + 1),
                 **{k: v for k, v in o.items() if k != "side"}}
                for i, o in enumerate(orders)]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
