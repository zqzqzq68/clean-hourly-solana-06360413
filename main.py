"""Clean hourly Solana paper bot: cross-sectional momentum with a breadth
regime filter, volatility-aware sizing and a drawdown guard.

Protocol: agent-fun/bars-replay/v1. The harness sends one hello line, then a
batch of hourly bars per step; this bot answers every batch with exactly one
reply line holding its orders. Orders decided on a bar fill at the next bar
open, so every signal here uses only closes already seen.

Design notes (72 scored hourly bars, 7 symbols, long only, 25% weight cap,
10 bps fee + 5 bps slippage + pool impact):
- Ranking is cross-sectional: each symbol is scored on its 3h/6h/12h log
  returns, normalised by its own hourly volatility, so a quiet steady riser
  outranks a jumpy one with the same raw gain.
- Total exposure follows market breadth: the share of symbols with a
  positive 12h trend and the median 6h return set how much capital is at
  risk at all. In a broad slide the bot mostly holds cash, which is how a
  long-only bot beats buy-and-hold; in a broad rise it is near fully in.
- Rebalancing is throttled (every 6 bars, only on a >6% weight gap) because
  each round trip costs roughly 30 bps plus impact; churn is a slow bleed.
- A portfolio drawdown guard halves exposure past -8% from peak equity and
  exits to cash past -12%, then cools down before re-entering.
- Deterministic: no clock, no randomness, no network, stdlib only.
"""

import json
import math
import sys

# --- tunables -------------------------------------------------------------
REBALANCE_EVERY = 6          # bars between portfolio rebalances
MIN_WEIGHT_GAP = 0.06        # ignore target/current gaps below 6% of equity
MAX_WEIGHT = 0.22            # per-symbol cap, under the harness 25% cap
TOP_N = 4                    # hold at most this many symbols
MIN_SCORE = 0.25             # only hold clearly positive momentum
CASH_BUFFER = 0.04           # keep 4% cash so buys never starve on fees
DD_HALVE = 0.08              # drawdown from peak that halves exposure
DD_EXIT = 0.12               # drawdown that exits to cash
COOLDOWN_BARS = 12           # bars in cash after a drawdown exit
STOP_COOLDOWN = 12           # bars before a stopped symbol can be re-bought
STOP_LOSS = 0.08             # per-position exit vs average entry value
TRAIL_STOP = 0.07            # per-position exit from its peak close
SLIPPAGE_BPS = 250           # generous bound: hourly moves can be sharp
MIN_NOTIONAL_FALLBACK = 1_000_000  # micro-USDC, if hello omits the fee block


def log_returns(closes):
    return [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0]


def window_return(closes, hours):
    """Log return over the last `hours` bars, or None without enough bars."""
    if len(closes) <= hours or closes[-1 - hours] <= 0:
        return None
    return math.log(closes[-1] / closes[-1 - hours])


def hourly_vol(closes):
    rets = log_returns(closes[-25:])
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    return ordered[mid] if n % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.warmup = int(hello.get("warmup_bars", 0))
        fees = hello.get("fees") or {}
        self.min_notional = int(fees.get("min_notional_quote_units",
                                         MIN_NOTIONAL_FALLBACK))
        caps = hello.get("caps") or {}
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> (qty, cost_quote_units)
        self.peak_equity = self.equity
        self.cooldown_until = -1
        self.stop_until = {}         # symbol -> seq it may be re-bought
        self.entry_value = {}        # symbol -> value when first seen held
        self.peak_close = {}         # symbol -> best close since entry
        self.order_seq = 0
        self.seeded = False

    # -- account helpers ----------------------------------------------------
    def position_value(self, symbol):
        held = self.positions.get(symbol)
        bar = self.latest.get(symbol)
        if not held or bar is None:
            return 0
        meta = self.meta[symbol]
        qty, _cost = held
        return (qty * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"])))

    def apply_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.closes:
                self.closes[symbol] = []
                self.symbols.append(symbol)
            self.closes[symbol].append(int(bar["c"]))
            self.latest[symbol] = bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"] if int(p["qty"]) > 0
        }
        self.peak_equity = max(self.peak_equity, self.equity)
        # Track per-position entry value / peak close for the stop rules.
        for symbol in list(self.entry_value):
            if symbol not in self.positions:
                del self.entry_value[symbol]
                self.peak_close.pop(symbol, None)
        for symbol in self.positions:
            close = self.closes[symbol][-1] if self.closes[symbol] else 0
            if symbol not in self.entry_value:
                self.entry_value[symbol] = max(self.position_value(symbol), 1)
                self.peak_close[symbol] = close
            elif close > self.peak_close.get(symbol, 0):
                self.peak_close[symbol] = close

    # -- signal -------------------------------------------------------------
    def score(self, symbol):
        closes = self.closes[symbol]
        vol = hourly_vol(closes)
        total = 0.0
        weight = 0.0
        for hours, w in ((3, 0.45), (6, 0.35), (12, 0.20)):
            ret = window_return(closes, hours)
            if ret is None:
                # Short history: fall back to the longest return available.
                ret = window_return(closes, max(1, len(closes) - 1))
                if ret is None:
                    return None
            total += w * ret / (vol * math.sqrt(hours))
            weight += w
        return total / weight if weight else None

    def target_weights(self, seq):
        """Desired weight per symbol (fraction of equity), cash is the rest."""
        scores = {}
        for symbol in self.symbols:
            value = self.score(symbol)
            if value is not None:
                scores[symbol] = value
        if not scores:
            return {}

        # Breadth regime: how many symbols trend up over 12h (or what
        # history exists), and the median 6h move across the universe.
        trends = []
        six_hour = []
        for symbol in self.symbols:
            closes = self.closes[symbol]
            trend = window_return(closes, 12)
            if trend is None:
                trend = window_return(closes, max(1, len(closes) - 1))
            if trend is not None:
                trends.append(trend)
            ret6 = window_return(closes, 6)
            if ret6 is not None:
                six_hour.append(ret6)
        breadth = (sum(1 for t in trends if t > 0) / len(trends)
                   if trends else 0.5)
        median6 = median(six_hour)

        if breadth >= 0.7 and median6 > 0:
            exposure = 0.90
        elif breadth >= 0.55 and median6 > -0.005:
            exposure = 0.65
        elif breadth >= 0.4:
            exposure = 0.40
        elif breadth >= 0.25:
            exposure = 0.20
        else:
            exposure = 0.0

        # Drawdown guard scales the whole book down, never up.
        drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown >= DD_EXIT:
            self.cooldown_until = seq + COOLDOWN_BARS
            return {}
        if seq <= self.cooldown_until:
            return {}
        if drawdown >= DD_HALVE:
            exposure *= 0.5

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        chosen = [(s, v) for s, v in ranked[:TOP_N]
                  if v > MIN_SCORE and seq > self.stop_until.get(s, -1)]
        if not chosen:
            return {}
        # Softmax-ish split: stronger scores get more, nobody exceeds cap.
        strengths = {s: math.exp(max(min(v, 3.0), -1.0)) for s, v in chosen}
        total_strength = sum(strengths.values())
        targets = {}
        for symbol, strength in strengths.items():
            targets[symbol] = min(MAX_WEIGHT,
                                  exposure * strength / total_strength)
        return targets

    # -- orders -------------------------------------------------------------
    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def decide(self, batch):
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        orders = []

        # Stop rules run every bar, ahead of any rebalance.
        stopped = set()
        for symbol in list(self.positions):
            closes = self.closes[symbol]
            if not closes:
                continue
            value = self.position_value(symbol)
            entry = self.entry_value.get(symbol, value)
            peak = self.peak_close.get(symbol, closes[-1])
            hard_stop = entry > 0 and value < entry * (1.0 - STOP_LOSS)
            trail_stop = peak > 0 and closes[-1] < peak * (1.0 - TRAIL_STOP)
            if hard_stop or trail_stop:
                qty, _cost = self.positions[symbol]
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "symbol": symbol, "qty": str(qty),
                               "max_slippage_bps": SLIPPAGE_BPS})
                stopped.add(symbol)
                self.stop_until[symbol] = seq + STOP_COOLDOWN
        if orders:
            return orders[:self.max_orders]

        # Seed on the first tradable bar: rank by that bar's open->close
        # move and take a diversified starter book, so a rising tape is not
        # missed while the longer windows fill in.
        if not self.seeded and not self.positions:
            self.seeded = True
            moves = []
            for symbol in self.symbols:
                bar = self.latest.get(symbol)
                if bar and int(bar["o"]) > 0:
                    moves.append((math.log(int(bar["c"]) / int(bar["o"])), symbol))
            moves.sort(reverse=True)
            # A starter book only when the first bar is broadly green, and
            # only ~40% invested: one bar is weak evidence, the regime
            # filter sizes the real book once 6h/12h windows exist.
            if median([m for m, _s in moves]) <= 0:
                return []
            budget = int(self.cash * 0.40)
            picks = [s for m, s in moves[:TOP_N] if m > 0] or self.symbols[:TOP_N]
            per_pick = min(int(self.equity * 0.12), budget // max(len(picks), 1))
            for symbol in picks:
                if per_pick >= self.min_notional:
                    orders.append({"side": "buy", "client_id": self.next_id(),
                                   "symbol": symbol,
                                   "notional_quote_units": str(per_pick),
                                   "max_slippage_bps": SLIPPAGE_BPS})
            return orders[:self.max_orders]

        if seq % REBALANCE_EVERY != 0:
            return []

        targets = self.target_weights(seq)
        # Sells first: trim or exit anything above its target weight.
        spendable = int(self.cash * 0.99)
        for symbol in self.symbols:
            if symbol in stopped or symbol not in self.positions:
                continue
            current = self.position_value(symbol)
            desired = int(self.equity * targets.get(symbol, 0.0))
            excess = current - desired
            if excess > self.equity * MIN_WEIGHT_GAP and current > 0:
                qty, _cost = self.positions[symbol]
                if desired <= self.min_notional:
                    sell_qty = qty
                else:
                    sell_qty = max(1, qty * excess // current)
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "symbol": symbol, "qty": str(sell_qty),
                               "max_slippage_bps": SLIPPAGE_BPS})
        # Then buys toward target, limited to cash on hand (sell proceeds
        # from this same reply cannot fund them; the next rebalance tops up).
        for symbol, weight in sorted(targets.items(),
                                     key=lambda kv: kv[1], reverse=True):
            current = self.position_value(symbol)
            desired = int(self.equity * weight)
            gap = desired - current
            if gap <= self.equity * MIN_WEIGHT_GAP:
                continue
            spend = min(gap, spendable)
            if spend < self.min_notional:
                continue
            orders.append({"side": "buy", "client_id": self.next_id(),
                           "symbol": symbol,
                           "notional_quote_units": str(spend),
                           "max_slippage_bps": SLIPPAGE_BPS})
            spendable -= spend
        return orders[:self.max_orders]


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
            if bot is None:
                raise RuntimeError("batch before hello")
            bot.apply_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]),
                     "orders": bot.decide(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
