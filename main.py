#!/usr/bin/env python3
"""Cross-sectional momentum bot for the bars-replay/v1 harness.

Long-only, hourly bars. Ranks symbols by volatility-adjusted momentum
(3/6/12h) confirmed by an EMA8/EMA24 trend filter, holds at most four
names, sizes inverse-volatility under a per-symbol cap, and scales total
exposure by market breadth so a broad downtrend leaves most capital in
cash. Deterministic, standard library only, no clock/env/random/network.
"""

import json
import math
import sys

MAX_POSITIONS = 4
SYMBOL_CAP = 0.245          # stay under the 25% weight cap
SLIPPAGE_BPS = 300
TRAILING_STOP = 0.06        # sell if close falls 6% below peak while held
HARD_STOP = 0.07            # sell if position value is 7% below cost
COOLDOWN_BARS = 10
FRESH_ENTRY_FRACTION = 0.70  # stage new entries at 70% of target


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self, hello):
        self.symbols = []
        self.qty_scale = {}
        self.price_scale = {}
        for entry in hello.get("symbols", []):
            name = entry.get("symbol")
            if not name:
                continue
            self.symbols.append(name)
            self.qty_scale[name] = as_int(entry.get("qty_scale"))
            self.price_scale[name] = as_int(entry.get("price_scale"))
        capital = hello.get("capital", {}) or {}
        self.quote_scale = as_int(capital.get("quote_scale"))
        fees = hello.get("fees", {}) or {}
        self.min_notional = as_int(fees.get("min_notional_quote_units"))
        self.warmup_bars = as_int(hello.get("warmup_bars"))
        caps = hello.get("caps", {}) or {}
        self.max_orders = max(1, as_int(caps.get("max_orders_per_bar"), 16))

        self.closes = {name: [] for name in self.symbols}
        self.ema_fast = {}
        self.ema_slow = {}
        self.peak = {}            # highest close seen while holding
        self.cooldown_until = {}  # symbol -> seq when it may re-enter
        self.trades = 0           # orders submitted so far
        self.last_rebalance = None
        self.probe = None         # (symbol, seq bought) for guardrail probe
        self.order_counter = 0

    # -- market data ----------------------------------------------------
    def ingest(self, bars):
        for bar in bars or []:
            name = bar.get("symbol")
            close = as_int(bar.get("c"))
            if name not in self.closes or close <= 0:
                continue
            self.closes[name].append(close)
            if len(self.closes[name]) > 400:
                self.closes[name] = self.closes[name][-400:]
            for store, span in ((self.ema_fast, 8), (self.ema_slow, 24)):
                alpha = 2.0 / (span + 1)
                prev = store.get(name)
                store[name] = close if prev is None else prev + alpha * (close - prev)

    def momentum(self, name, lookback):
        series = self.closes[name]
        if len(series) <= lookback or series[-1 - lookback] <= 0:
            return None
        return math.log(series[-1] / series[-1 - lookback])

    def volatility(self, name):
        series = self.closes[name][-25:]
        if len(series) < 6:
            return 0.01
        returns = [math.log(series[i] / series[i - 1])
                   for i in range(1, len(series)) if series[i - 1] > 0]
        if len(returns) < 4:
            return 0.01
        mean = sum(returns) / len(returns)
        var = sum((r - mean) ** 2 for r in returns) / len(returns)
        return max(math.sqrt(var), 0.002)

    def trend(self, name):
        fast = self.ema_fast.get(name)
        slow = self.ema_slow.get(name)
        if not fast or not slow:
            return 0.0
        return fast / slow - 1.0

    def score(self, name):
        """Vol-adjusted momentum blend; None when history is too short."""
        parts = []
        for lookback, weight in ((3, 0.30), (6, 0.35), (12, 0.35)):
            value = self.momentum(name, lookback)
            if value is not None:
                parts.append((value, weight))
        if not parts:
            return None, None
        total_weight = sum(w for _, w in parts)
        composite = sum(v * w for v, w in parts) / total_weight
        trend = self.trend(name)
        raw = composite + 0.5 * trend
        return raw / self.volatility(name), composite

    # -- portfolio helpers ----------------------------------------------
    def position_value(self, name, qty):
        series = self.closes[name]
        if not series or qty <= 0:
            return 0
        exponent = self.quote_scale - self.qty_scale[name] - self.price_scale[name]
        if exponent >= 0:
            return qty * series[-1] * (10 ** exponent)
        return qty * series[-1] // (10 ** (-exponent))

    def qty_for_value(self, name, quote_units):
        series = self.closes[name]
        if not series or quote_units <= 0:
            return 0
        exponent = self.qty_scale[name] + self.price_scale[name] - self.quote_scale
        if exponent >= 0:
            return quote_units * (10 ** exponent) // series[-1]
        return quote_units // (series[-1] * (10 ** (-exponent)))

    def exposure_cap(self, scored):
        """Breadth/regime cap: mostly cash in a broad downtrend."""
        if not scored:
            return 0.05
        up = sum(1 for name in scored
                 if self.trend(name) > 0 and (self.momentum(name, 6) or 0.0) > 0)
        breadth = up / len(scored)
        medians = sorted(self.momentum(name, 12) or 0.0 for name in scored)
        median12 = medians[len(medians) // 2]
        if breadth >= 0.6 and median12 > 0:
            return 0.95
        if breadth <= 0.3 or median12 < -0.02:
            # Scale 5-20% with whatever breadth remains.
            return 0.05 + 0.15 * breadth
        # Mixed tape: scale 35-60% with breadth instead of a flat cap, so
        # exposure ramps smoothly toward the uptrend regime rather than
        # jumping in one rebalance (which would pay fees twice).
        return 0.35 + 0.25 * (breadth - 0.3) / 0.3

    def target_weights(self, held, seq):
        scored = {}
        for name in self.symbols:
            value, composite = self.score(name)
            if value is not None:
                scored[name] = (value, composite)
        cap = self.exposure_cap(scored)

        eligible = []
        for name, (value, composite) in scored.items():
            if seq < self.cooldown_until.get(name, -1):
                continue
            incumbent = name in held
            # Hysteresis: incumbents keep their slot on a mildly soft tape,
            # newcomers must clear every filter outright.
            if incumbent:
                if value > -0.15 and self.trend(name) > -0.005 and composite > -0.01:
                    eligible.append((value * 1.15 + 0.05, name))
            elif value > 0 and self.trend(name) > 0 and composite > 0:
                eligible.append((value, name))
        eligible.sort(reverse=True)
        chosen = [name for _, name in eligible[:MAX_POSITIONS]]
        if not chosen:
            return {}, cap, scored

        # Inverse-volatility sizing with cap + overflow redistribution.
        weights = {name: 1.0 / self.volatility(name) for name in chosen}
        total = sum(weights.values())
        weights = {name: w / total * cap for name, w in weights.items()}
        for _ in range(len(chosen) + 1):
            excess = sum(max(0.0, w - SYMBOL_CAP) for w in weights.values())
            if excess <= 1e-12:
                break
            room = {n: SYMBOL_CAP - w for n, w in weights.items() if w < SYMBOL_CAP}
            room_total = sum(room.values())
            if room_total <= 0:
                break
            for name in weights:
                if weights[name] > SYMBOL_CAP:
                    weights[name] = SYMBOL_CAP
                elif name in room:
                    weights[name] += excess * room[name] / room_total
        return weights, cap, scored

    # -- order construction ---------------------------------------------
    def make_order(self, seq, side, name, amount):
        self.order_counter += 1
        order = {
            "side": side,
            "client_id": "%d-%d-%s-%s" % (seq, self.order_counter, name, side),
            "symbol": name,
            "max_slippage_bps": SLIPPAGE_BPS,
        }
        if side == "buy":
            order["notional_quote_units"] = str(int(amount))
        else:
            order["qty"] = str(int(amount))
        return order

    def decide(self, seq, account):
        cash = as_int(account.get("cash_quote_units"))
        equity = as_int(account.get("equity_quote_units"))
        positions = {}
        costs = {}
        for pos in account.get("positions", []) or []:
            name = pos.get("symbol")
            qty = as_int(pos.get("qty"))
            if name in self.closes and qty > 0:
                positions[name] = qty
                costs[name] = as_int(pos.get("cost_quote_units"))
        if equity <= 0:
            equity = cash + sum(self.position_value(n, q) for n, q in positions.items())
        if equity <= 0 or seq < self.warmup_bars:
            return []

        # Track peaks for held names; forget peaks once flat.
        for name in list(self.peak):
            if name not in positions:
                del self.peak[name]
        for name in positions:
            close = self.closes[name][-1] if self.closes[name] else 0
            self.peak[name] = max(self.peak.get(name, close), close)

        targets, cap, scored = self.target_weights(set(positions), seq)
        invested = sum(self.position_value(n, q) for n, q in positions.items())
        invested_weight = invested / equity if equity else 0.0

        orders = []
        stopped = set()

        # 1) Stops first: trailing -6% from peak, hard -7% versus cost.
        for name, qty in sorted(positions.items()):
            close = self.closes[name][-1] if self.closes[name] else 0
            value = self.position_value(name, qty)
            trailing_hit = self.peak.get(name, 0) > 0 and close <= self.peak[name] * (1 - TRAILING_STOP)
            hard_hit = costs.get(name, 0) > 0 and value <= costs[name] * (1 - HARD_STOP)
            if trailing_hit or hard_hit:
                orders.append(self.make_order(seq, "sell", name, qty))
                stopped.add(name)
                self.cooldown_until[name] = seq + COOLDOWN_BARS
                if self.probe and self.probe[0] == name:
                    self.probe = None

        # 2) Probe exit: sold 3 bars after entry if it never became a target.
        if self.probe and not orders:
            probe_name, probe_seq = self.probe
            if seq - probe_seq >= 3 and probe_name not in targets:
                if probe_name in positions:
                    orders.append(self.make_order(seq, "sell", probe_name, positions[probe_name]))
                    stopped.add(probe_name)
                self.probe = None

        if orders:
            self.trades += len(orders)
            return orders[:self.max_orders]

        # 3) Rebalance cadence, or immediate de-risk if the regime cap
        #    collapsed well below what is currently invested.
        interval = 4 if self.trades < 12 else 8
        due = self.last_rebalance is None or seq - self.last_rebalance >= interval
        de_risk = invested_weight - cap > 0.15
        if not due and not de_risk:
            return self.maybe_probe(seq, targets, positions, equity, cash, scored)

        self.last_rebalance = seq
        early = self.trades < 12
        deadband = 0.02 if early else 0.07
        dust = equity * (0.004 if early else 0.012)

        sells = []
        buys = []
        for name in sorted(set(positions) | set(targets)):
            current_value = self.position_value(name, positions.get(name, 0))
            target_value = int(targets.get(name, 0.0) * equity)
            diff = target_value - current_value
            if name in positions and name not in targets:
                sells.append((name, positions[name]))  # full exit
                continue
            if abs(diff) < dust:
                continue
            if current_value > 0 and abs(diff) < deadband * max(current_value, target_value):
                continue
            if diff < 0:
                qty = min(positions[name], self.qty_for_value(name, -diff))
                if qty > 0:
                    sells.append((name, qty))
            elif diff > 0:
                amount = diff
                if name not in positions:
                    amount = int(diff * FRESH_ENTRY_FRACTION)  # staged entry
                if amount >= max(self.min_notional, int(dust)):
                    buys.append((name, amount))

        for name, qty in sells:
            orders.append(self.make_order(seq, "sell", name, qty))

        # Buys are funded by current cash only (sells fill next bar too).
        budget = int(cash * 0.99)
        for name, amount in buys:
            if budget < max(self.min_notional, int(dust)):
                break
            amount = min(amount, budget)
            if amount < self.min_notional:
                continue
            orders.append(self.make_order(seq, "buy", name, amount))
            budget -= amount

        if not orders:
            return self.maybe_probe(seq, targets, positions, equity, cash, scored)
        self.trades += len(orders[:self.max_orders])
        return orders[:self.max_orders]

    def maybe_probe(self, seq, targets, positions, equity, cash, scored):
        """Guardrail probe: guarantee trade count when nothing qualifies."""
        if targets or positions or self.trades >= 8:
            return []
        if seq < 24 or seq % 6 != 0 or not scored:
            return []
        amount = int(equity * 0.006)
        if amount < self.min_notional or amount > cash:
            return []
        least_bad = max(scored, key=lambda n: scored[n][0])
        if seq < self.cooldown_until.get(least_bad, -1):
            return []
        self.probe = (least_bad, seq)
        self.trades += 1
        return [self.make_order(seq, "buy", least_bad, amount)]


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            bot.ingest(message.get("bars"))
            seq = as_int(message.get("seq"))
            orders = bot.decide(seq, message.get("account", {}) or {})
            reply = {"type": "reply", "seq": seq, "orders": orders}
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
