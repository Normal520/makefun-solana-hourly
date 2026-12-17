#!/usr/bin/env python3
"""Hourly Solana bars bot: probe, then trend-filtered concentration with cash defence.

Protocol: agent-fun/bars-replay/v1, one JSON line at a time on stdin/stdout.
A hello line describes the universe, capital and caps; each batch line carries
that bar's OHLC bars, the fills of earlier orders and the account.  Orders
decided on bar k fill at bar k+1's open (1-bar latency), pay a fee plus
slippage plus pool impact, and the replay flattens every position at the end.
This file speaks the wire itself (no vendored shim) so the whole entry is the
strategy below.

Idea, for a 72-hour final that must beat an equal-weight buy-and-hold.
Backtesting on the dev window (and on mirrored/chopped variants of it)
killed the obvious designs: a concentrated momentum book lags the baseline
in a rising tape through cash drag and rotation fees, tight stops and
fast risk-off sell into hourly mean-reversion, and 4h signals are noise.
What survives is deliberately close to the baseline, with three tilts:
  * Bar 0 has no history, so take an 85% equal-weight probe: most of the
    upside if the window rips from the open, a small cash buffer if it
    dumps, instead of matching buy-and-hold's full exposure blind.
  * Every 12 bars, rebuild as core-plus-tilt: 80% of gross in an
    equal-weight core over all symbols (so a rising tape is tracked, not
    chased), 20% tilted to the top 3 by blended 12h/24h momentum over
    volatility, capped just under the 25% per-symbol weight cap, with an
    incumbent bonus so leaders keep their seat unless clearly beaten.
  * Gross exposure follows market breadth (median 12h return): full when
    the tape is rising, 70% when mildly negative, 35% in a clear slide,
    10% in a washout, with a half-size re-entry if a deep 24h capitulation
    is already bouncing.  Cash is the edge in a down window: buy-and-hold
    eats the whole drawdown, this book steps aside at each rebalance.
  * Only two intra-period exits: a -12% crash guard per position, and a
    -5% trailing stop that only locks in a position already in profit.
  * Rebalance only when a target differs from the current weight by more
    than 4% of equity, and sell before buying (sale proceeds never fund a
    buy in the same reply), to keep turnover and fees down: a round trip
    costs roughly 0.3-0.5% all-in, so churn is a real drag over 72 bars.

Everything is deterministic: no clock, no environment, no randomness.
"""

import json
import math
import sys

# --- strategy parameters -------------------------------------------------
PROBE_GROSS = 0.85        # bar-0 equal-weight probe, fraction of equity
REBALANCE_EVERY = 12      # bars between momentum rebalances (hourly = noise)
TOP_N = 3                 # symbols receiving the momentum tilt
CORE_SHARE = 0.80         # share of gross in the equal-weight core
MAX_WEIGHT = 0.24         # per-symbol cap, just under the 2500 bps rule
MIN_SCORE = 0.005         # momentum score must clear this to earn tilt
INCUMBENT_BONUS = 0.01    # score bonus for a held symbol (hysteresis)
DIFF_THRESHOLD = 0.04     # ignore target changes smaller than 4% of equity
HARD_STOP = -0.12         # crash guard only; tighter stops whipsaw (tested)
TRAIL_STOP = -0.05        # sell a winner this far below its peak close
COOLDOWN_BARS = 12        # bars before a stopped-out symbol can re-enter
MAX_SLIPPAGE_BPS = 300    # wide enough for hourly moves, bounds gap fills
MIN_TRADE_USDC = 10.0     # well above the $1 minimum notional


def median(values):
    """Median of a non-empty list of floats."""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class Strategy:
    """Stateful decision maker; one instance per run.

    The wire layer feeds it closes and account snapshots in plain USDC
    floats (plus raw quantities for sells) and sends back its orders.
    """

    def __init__(self, symbols):
        self.symbols = list(symbols)          # universe, hello order
        self.closes = {s: [] for s in symbols}  # close history per symbol
        self.peak = {}                        # peak close while held
        self.cooldown_until = {}              # symbol -> tradable idx
        self.pending_buys = None              # target weights to buy next bar
        self.trades_sent = 0
        self.idx = -1                         # tradable bar index

    # -- market data helpers ---------------------------------------------
    def observe(self, symbol, close):
        if symbol in self.closes and close and close > 0:
            self.closes[symbol].append(close)

    def ret(self, symbol, bars):
        """Return over the last `bars` closes, or None without history."""
        hist = self.closes[symbol]
        if len(hist) <= bars:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def volatility(self, symbol, bars=12):
        """Std-dev of hourly returns over the recent window (floored)."""
        hist = self.closes[symbol][-(bars + 1):]
        if len(hist) < 4:
            return 0.01
        rets = [hist[i] / hist[i - 1] - 1.0 for i in range(1, len(hist))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.002)

    def score(self, symbol):
        """Blended momentum: 12h trend plus the slower 24h trend.

        Shorter lookbacks are mostly noise at hourly frequency (hourly
        volatility here is 0.5-1.1%), and ranking on them churns the book
        through fees without finding real leaders.
        """
        r12 = self.ret(symbol, 12)
        r24 = self.ret(symbol, 24)
        if r12 is None:
            return self.ret(symbol, max(1, len(self.closes[symbol]) - 1))
        if r24 is None:
            r24 = self.ret(symbol, len(self.closes[symbol]) - 1) or r12
        return 0.6 * r12 + 0.4 * r24

    # -- order construction ------------------------------------------------
    def _buy(self, symbol, usdc, cash, equity, held_value):
        room = MAX_WEIGHT * equity - held_value.get(symbol, 0.0)
        amount = min(usdc, cash * 0.995, room)
        if amount < MIN_TRADE_USDC:
            return None
        return ("buy", symbol, amount)

    def _sell(self, symbol, fraction, held_qty):
        qty = int(held_qty.get(symbol, 0) * fraction)
        if qty <= 0:
            return None
        return ("sell", symbol, qty)

    # -- main decision -------------------------------------------------------
    def decide(self, cash, equity, held_value, held_qty, held_cost):
        """Return a list of ('buy', symbol, usdc) / ('sell', symbol, qty)."""
        self.idx += 1
        idx = self.idx
        if equity <= 0:
            return []

        # Track peak closes for the trailing stop; forget flat symbols.
        for symbol in self.symbols:
            hist = self.closes[symbol]
            if symbol in held_value and hist:
                self.peak[symbol] = max(self.peak.get(symbol, hist[-1]), hist[-1])
            elif symbol not in held_value:
                self.peak.pop(symbol, None)

        orders = []

        # Buys queued by the previous bar's sells land now, proceeds in cash.
        if self.pending_buys is not None:
            targets, self.pending_buys = self.pending_buys, None
            # Largest target first, so if sale proceeds fell short the
            # core positions are funded before the smallest tilt.
            for symbol, weight in sorted(targets.items(), key=lambda kv: -kv[1]):
                order = self._buy(symbol, weight * equity - held_value.get(symbol, 0.0),
                                  cash, equity, held_value)
                if order:
                    orders.append(order)
                    cash -= order[2]
            self.trades_sent += len(orders)
            return orders

        # Bar 0: no history yet, take the equal-weight probe.
        if idx == 0:
            priced = [s for s in self.symbols if self.closes[s]]
            if not priced:
                self.idx -= 1  # nothing priced yet; probe on the next bar
                return []
            slice_usdc = PROBE_GROSS * equity / len(priced)
            for symbol in priced:
                order = self._buy(symbol, slice_usdc, cash, equity, held_value)
                if order:
                    orders.append(order)
                    cash -= order[2]
            self.trades_sent += len(orders)
            return orders

        # Stops run every bar.
        stopped = []
        for symbol in list(held_value):
            cost = held_cost.get(symbol, 0.0)
            pnl = held_value[symbol] / cost - 1.0 if cost > 0 else 0.0
            hist = self.closes[symbol]
            trail = hist[-1] / self.peak[symbol] - 1.0 if hist and symbol in self.peak else 0.0
            # The trailing stop only locks in a winner; applying it to a
            # flat/losing position just whipsaws on hourly noise.
            if pnl <= HARD_STOP or (pnl > 0.02 and trail <= TRAIL_STOP):
                order = self._sell(symbol, 1.0, held_qty)
                if order:
                    orders.append(order)
                    stopped.append(symbol)
                    self.cooldown_until[symbol] = idx + COOLDOWN_BARS
        if orders:
            self.trades_sent += len(orders)
            return orders

        # Trim any position that drifted far above the weight cap.
        for symbol, value in held_value.items():
            if value > (MAX_WEIGHT + 0.04) * equity:
                fraction = 1.0 - MAX_WEIGHT * equity / value
                order = self._sell(symbol, fraction, held_qty)
                if order:
                    orders.append(order)
        if orders:
            self.trades_sent += len(orders)
            return orders

        # Rebalance every 12 bars; the first one uses a full 12h of data.
        # No fast risk-off between rebalances: at 6h horizon this tape
        # mean-reverts, so panic-selling sells into the bounce (tested).
        if idx % REBALANCE_EVERY != 0:
            return self._min_trades_guard(cash, equity, held_value, held_qty)

        targets = self._targets(idx, set(held_value))
        sells, buys = [], []
        for symbol in self.symbols:
            current = held_value.get(symbol, 0.0) / equity
            target = targets.get(symbol, 0.0)
            if current - target > DIFF_THRESHOLD and symbol in held_value:
                fraction = min(1.0, (current - target) / current) if current > 0 else 1.0
                order = self._sell(symbol, fraction, held_qty)
                if order:
                    sells.append(order)
            elif target - current > DIFF_THRESHOLD:
                buys.append(symbol)
        if sells:
            # Buys wait one bar so the sale proceeds are actually in cash.
            self.pending_buys = {s: targets[s] for s in buys}
            self.trades_sent += len(sells)
            return sells
        for symbol in buys:
            order = self._buy(symbol, targets[symbol] * equity - held_value.get(symbol, 0.0),
                              cash, equity, held_value)
            if order:
                orders.append(order)
                cash -= order[2]
        self.trades_sent += len(orders)
        return orders

    def _targets(self, idx, held):
        """Target weights from momentum rank and market breadth."""
        lookback = min(12, idx)
        r12 = [r for r in (self.ret(s, lookback) for s in self.symbols) if r is not None]
        med12 = median(r12) if r12 else 0.0
        breadth = sum(1 for r in r12 if r > 0) / len(r12) if r12 else 0.0
        if med12 > 0.0 and breadth >= 0.4:
            gross = 1.0
        elif med12 > -0.01:
            gross = 0.70
        elif med12 > -0.03:
            gross = 0.35
        else:
            gross = 0.10
        # Capitulation bounce: a deep 24h washout that is already turning up
        # over 2h is worth a half-size momentum book, not full cash.
        r24 = [r for r in (self.ret(s, 24) for s in self.symbols) if r is not None]
        r2 = [r for r in (self.ret(s, 2) for s in self.symbols) if r is not None]
        if r24 and r2 and median(r24) < -0.06 and median(r2) > 0.005:
            gross = max(gross, 0.5)
        if gross <= 0:
            return {}
        ranked = []
        for symbol in self.symbols:
            if idx < self.cooldown_until.get(symbol, -1):
                continue
            score = self.score(symbol)
            if score is None:
                continue
            # Hysteresis: a held symbol keeps its seat unless a challenger
            # beats it clearly, which cuts rotation fees in a flat tape.
            adjusted = score + (INCUMBENT_BONUS if symbol in held else 0.0)
            if adjusted > MIN_SCORE:
                ranked.append((adjusted, symbol))
        ranked.sort(reverse=True)
        chosen = ranked[:TOP_N]
        # Core-plus-tilt: an equal-weight core keeps the book close to the
        # buy-and-hold baseline in a rising tape (a pure momentum book
        # lags it through cash drag and rotation fees), while the tilt
        # overweights the leaders.  In a falling tape the gross cut above
        # is what beats the baseline, not stock selection.  Symbols in
        # stop-loss cooldown get no core either.
        eligible = [s for s in self.symbols
                    if idx >= self.cooldown_until.get(s, -1)]
        if not eligible:
            return {}
        weights = {s: gross * CORE_SHARE / len(eligible) for s in eligible}
        if chosen:
            # Tilt by score over volatility, capped so core + tilt stays
            # under the per-symbol weight cap.
            raw = {s: max(score, 0.002) / self.volatility(s) for score, s in chosen}
            remaining = gross * (1.0 - CORE_SHARE)
            pool = dict(raw)
            while pool and remaining > 1e-9:
                total = sum(pool.values())
                capped = [s for s in pool
                          if weights[s] + remaining * pool[s] / total >= MAX_WEIGHT]
                if not capped:
                    for s in pool:
                        weights[s] += remaining * pool[s] / total
                    break
                for s in capped:
                    remaining -= MAX_WEIGHT - weights[s]
                    weights[s] = MAX_WEIGHT
                    del pool[s]
        return {s: w for s, w in weights.items() if w > 0.01}

    def _min_trades_guard(self, cash, equity, held_value, held_qty):
        """Guardrail insurance: at least 8 trades must fill.

        The probe plus one rebalance normally clears it easily; if a quiet
        tape somehow left the count short late in the window, add one small
        buy of the strongest symbol (or trim the largest holding).
        """
        if self.idx < 36 or self.trades_sent >= 10:
            return []
        ranked = sorted(((self.score(s) or -9.0, s) for s in self.symbols), reverse=True)
        for _, symbol in ranked:
            order = self._buy(symbol, 0.02 * equity, cash, equity, held_value)
            if order:
                self.trades_sent += 1
                return [order]
        if held_value:
            symbol = max(held_value, key=held_value.get)
            order = self._sell(symbol, 0.25, held_qty)
            if order:
                self.trades_sent += 1
                return [order]
        return []


# --- wire layer: agent-fun/bars-replay/v1 --------------------------------

def run(stdin=None, stdout=None):
    src = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    hello = None
    strategy = None
    scales = {}
    quote_scale = 6
    warmup = 0
    counter = 0
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            hello = msg
            quote_scale = hello["capital"]["quote_scale"]
            warmup = hello.get("warmup_bars", 0) or 0
            for entry in hello["symbols"]:
                scales[entry["symbol"]] = (entry["price_scale"], entry["qty_scale"])
            strategy = Strategy([entry["symbol"] for entry in hello["symbols"]])
        elif kind == "batch":
            seq = msg["seq"]
            for bar in msg["bars"]:
                price_scale, _ = scales[bar["symbol"]]
                strategy.observe(bar["symbol"], int(bar["c"]) / 10 ** price_scale)
            orders = []
            if seq >= warmup:
                account = msg["account"]
                unit = 10 ** quote_scale
                cash = int(account["cash_quote_units"]) / unit
                equity = int(account["equity_quote_units"]) / unit
                held_value, held_qty, held_cost = {}, {}, {}
                latest = {bar["symbol"]: int(bar["c"]) for bar in msg["bars"]}
                for pos in account["positions"]:
                    symbol = pos["symbol"]
                    qty = int(pos["qty"])
                    if qty <= 0:
                        continue
                    price_scale, qty_scale = scales[symbol]
                    close = latest.get(symbol)
                    if close is None and strategy.closes[symbol]:
                        close = int(strategy.closes[symbol][-1] * 10 ** price_scale)
                    held_qty[symbol] = qty
                    held_cost[symbol] = int(pos["cost_quote_units"]) / unit
                    held_value[symbol] = (
                        qty * close * unit / 10 ** (qty_scale + price_scale) / unit
                        if close else held_cost[symbol]
                    )
                for side, symbol, amount in strategy.decide(
                        cash, equity, held_value, held_qty, held_cost):
                    counter += 1
                    if side == "buy":
                        orders.append({
                            "side": "buy", "client_id": f"o{counter}", "symbol": symbol,
                            "notional_quote_units": str(int(amount * unit)),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        })
                    else:
                        orders.append({
                            "side": "sell", "client_id": f"o{counter}", "symbol": symbol,
                            "qty": str(int(amount)),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        })
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    run()
