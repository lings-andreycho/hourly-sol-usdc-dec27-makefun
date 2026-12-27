#!/usr/bin/env python3
"""Hourly SOL/USDC paper bot for agent-fun/bars-replay/v1.

Deterministic, long-only, standard library only.  The bot speaks the
line protocol itself: it reads one ``hello`` message, answers every
``batch`` with exactly one ``reply`` line echoing the batch ``seq``,
and stops on ``done``.  No clock, no environment, no randomness, no
network and no files are consulted, so two runs over the same bars
produce byte-identical replies.

Strategy (hourly bars, seven symbols, a 72-bar scored window):

* Entry A -- Donchian breakout.  A close that clears the highest high
  of the previous 18 bars, with the fast EMA above the slow EMA and
  the bar itself not a vertical spike, is a trend entry.
* Entry B -- trend-filtered dip.  In an established uptrend (fast EMA
  above slow EMA, slow EMA rising) a pullback of a few percent from
  the recent high that closes back up on the bar is bought instead of
  waiting for a fresh breakout.
* At most four symbols are held at once.  Candidates are ranked by a
  blended score of breakout strength / dip depth and trailing
  momentum, and position size is a fixed slice of equity, always
  inside the hello caps (weight, open positions, orders per bar,
  minimum notional) and never spending cash the account does not have.
* Exits are mechanical: a hard stop below the entry reference, a
  trailing stop that arms once a position is comfortably green and
  then only ratchets up, half the position banked at +10%, a trend
  break exit when the fast EMA falls through the slow EMA while the
  position is red, and a late-window trim that de-risks into the
  final bars instead of being flattened at whatever price is left.
* A symbol that was just stopped out sits out a short cooldown, so
  the bot does not pay fees re-entering the same chop bar after bar.
  That also keeps the trade count comfortably above the minimum
  without churning: entries need a real signal, exits are decisive.
"""

import json
import sys

# --------------------------------------------------------------------------
# Tunables.  Everything is in bars (1h) or basis points so the numbers
# read the same whatever the price scale of a symbol happens to be.
# --------------------------------------------------------------------------

DONCHIAN_BARS = 18          # breakout lookback (previous bars, excl. now)
EMA_FAST = 8                # trend filter, fast leg
EMA_SLOW = 21               # trend filter, slow leg
MOMENTUM_BARS = 12          # trailing return used to rank candidates
DIP_HIGH_BARS = 12          # window whose high defines a pullback
DIP_MIN_BPS = 250           # dip must be at least 2.5% off that high ...
DIP_MAX_BPS = 900           # ... but no deeper than 9% (that is a fall)
SPIKE_MAX_BPS = 1200        # never chase a single bar up more than 12%
MAX_HELD = 4                # best four symbols at a time
SLICE_BPS = 2200            # target weight per position, of equity
STOP_BPS = 450              # hard stop: -4.5% from the entry reference
TRAIL_ARM_BPS = 350         # trailing stop arms at +3.5% ...
TRAIL_GAP_BPS = 300         # ... and then trails 3% under the peak
TAKE_HALF_BPS = 1000        # bank half the position at +10%
COOLDOWN_BARS = 4           # bars a stopped-out symbol must sit out
LATE_TRIM_SEQ = 64          # from here, trim winners toward half size
MAX_SLIPPAGE_BPS = 400      # orders refuse fills worse than this

BPS = 10_000


def ema_series(values, span):
    """Exponential moving average of ``values`` (floats), seeded simply."""
    if not values:
        return []
    k = 2.0 / (span + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


class SymbolState:
    """Rolling bar history plus the bot's own bookkeeping per symbol."""

    __slots__ = (
        "closes", "highs", "lows", "entry_ref", "peak", "banked_half",
        "cooldown_until", "pending_entry",
    )

    def __init__(self):
        self.closes = []        # float closes, oldest first
        self.highs = []
        self.lows = []
        self.entry_ref = None   # close when the buy was decided
        self.peak = None        # highest close since entry
        self.banked_half = False
        self.cooldown_until = -1
        self.pending_entry = None  # reference price of an unfilled buy

    def add_bar(self, bar):
        self.closes.append(float(bar["c"]))
        self.highs.append(float(bar["h"]))
        self.lows.append(float(bar["l"]))
        # History only ever needs the longest lookback plus slack for
        # the EMAs to stay meaningful; cap it so memory stays flat.
        keep = 160
        if len(self.closes) > keep:
            del self.closes[:-keep]
            del self.highs[:-keep]
            del self.lows[:-keep]

    @property
    def last(self):
        return self.closes[-1] if self.closes else None


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.state = {s: SymbolState() for s in self.symbols}
        caps = hello["caps"]
        self.max_positions = min(MAX_HELD, caps["max_open_positions"])
        self.max_orders = caps["max_orders_per_bar"]
        self.max_weight_bps = caps["max_weight_bps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.order_seq = 0

    # -- order helpers -----------------------------------------------------

    def _client_id(self):
        self.order_seq += 1
        return "b%d" % self.order_seq

    def buy_order(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self._client_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self._client_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- signal helpers ----------------------------------------------------

    def trend(self, st):
        """(fast, slow, slow_is_rising) from the closes seen so far."""
        fast = ema_series(st.closes, EMA_FAST)
        slow = ema_series(st.closes, EMA_SLOW)
        rising = len(slow) >= 4 and slow[-1] > slow[-4]
        return fast[-1], slow[-1], rising

    def breakout_score(self, st):
        """How far the close clears the prior Donchian high, in bps.

        Returns None when there is no breakout (or not enough history).
        """
        if len(st.closes) <= DONCHIAN_BARS:
            return None
        prior_high = max(st.highs[-DONCHIAN_BARS - 1:-1])
        if prior_high <= 0:
            return None
        over_bps = (st.last / prior_high - 1.0) * BPS
        return over_bps if over_bps > 0 else None

    def dip_score(self, st):
        """Pullback depth in bps when a trend dip is on offer, else None."""
        if len(st.closes) <= DIP_HIGH_BARS:
            return None
        recent_high = max(st.highs[-DIP_HIGH_BARS:])
        if recent_high <= 0:
            return None
        depth_bps = (1.0 - st.last / recent_high) * BPS
        if not (DIP_MIN_BPS <= depth_bps <= DIP_MAX_BPS):
            return None
        # The dip must be turning, not still falling: this bar closed
        # above the previous close.
        if st.closes[-1] <= st.closes[-2]:
            return None
        return depth_bps

    def momentum_bps(self, st):
        if len(st.closes) <= MOMENTUM_BARS:
            return 0.0
        then = st.closes[-MOMENTUM_BARS - 1]
        if then <= 0:
            return 0.0
        return (st.last / then - 1.0) * BPS

    def spiked(self, st):
        """True when the latest bar is a vertical move not worth chasing."""
        if len(st.closes) < 2 or st.closes[-2] <= 0:
            return False
        return (st.last / st.closes[-2] - 1.0) * BPS > SPIKE_MAX_BPS

    # -- main decision -----------------------------------------------------

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            st = self.state.get(bar["symbol"])
            if st is not None:
                st.add_bar(bar)

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {
            p["symbol"]: int(p["qty"]) for p in account["positions"]
        }

        # Reconcile bookkeeping with what the account actually holds:
        # a pending buy that filled becomes the entry reference, and a
        # position that is gone clears its stops.
        for symbol, st in self.state.items():
            if symbol in positions:
                if st.entry_ref is None:
                    st.entry_ref = st.pending_entry or st.last
                    st.peak = st.last
                    st.banked_half = False
                st.pending_entry = None
                if st.last is not None and (st.peak is None or st.last > st.peak):
                    st.peak = st.last
            else:
                if st.entry_ref is not None and st.pending_entry is None:
                    st.entry_ref = None
                    st.peak = None
                    st.banked_half = False

        if seq < self.warmup_bars:
            return []  # warm-up bars build history; orders would reject

        orders = []
        sold_this_bar = set()
        fully_sold = set()  # only a full exit frees a slot for a new name

        # ---- exits first: stops, trailing, take-half, trend break ----
        for symbol in self.symbols:
            if symbol not in positions or len(orders) >= self.max_orders:
                continue
            st = self.state[symbol]
            if st.last is None or st.entry_ref is None:
                continue
            qty = positions[symbol]
            gain_bps = (st.last / st.entry_ref - 1.0) * BPS
            peak_gain_bps = (
                (st.peak / st.entry_ref - 1.0) * BPS if st.peak else gain_bps
            )
            fast, slow, _ = self.trend(st)

            reason = None
            sell_qty = qty
            if gain_bps <= -STOP_BPS:
                reason = "stop"
            elif (
                peak_gain_bps >= TRAIL_ARM_BPS
                and st.peak
                and (1.0 - st.last / st.peak) * BPS >= TRAIL_GAP_BPS
            ):
                reason = "trail"
            elif fast < slow and gain_bps < 0:
                reason = "trend-break"
            elif gain_bps >= TAKE_HALF_BPS and not st.banked_half:
                reason = "take-half"
                sell_qty = qty // 2
            elif seq >= LATE_TRIM_SEQ and gain_bps > 0 and not st.banked_half:
                reason = "late-trim"
                sell_qty = qty // 2

            if reason is None or sell_qty <= 0:
                continue
            orders.append(self.sell_order(symbol, sell_qty))
            sold_this_bar.add(symbol)
            if sell_qty >= qty:
                fully_sold.add(symbol)
                st.entry_ref = None
                st.peak = None
                st.banked_half = False
                if reason in ("stop", "trend-break"):
                    st.cooldown_until = seq + COOLDOWN_BARS
            else:
                st.banked_half = True

        # ---- entries: rank breakout and dip candidates ----------------
        # A half-sale still holds the symbol, so it keeps its slot;
        # only a full exit (or a name never held) opens room to buy.
        held = [s for s in positions if s not in fully_sold]
        room = self.max_positions - len(held)
        if room > 0 and cash > 0 and equity > 0 and seq < LATE_TRIM_SEQ:
            candidates = []
            for symbol in self.symbols:
                if symbol in positions or symbol in sold_this_bar:
                    continue
                st = self.state[symbol]
                if st.last is None or seq <= st.cooldown_until:
                    continue
                if self.spiked(st):
                    continue
                fast, slow, slow_rising = self.trend(st)
                if fast <= slow:
                    continue  # long only, and only with the trend
                score = None
                over = self.breakout_score(st)
                if over is not None:
                    # A fresh breakout is the strongest signal; cap its
                    # contribution so a wild bar cannot outrank quality.
                    score = 1000.0 + min(over, 600.0)
                elif slow_rising:
                    depth = self.dip_score(st)
                    if depth is not None:
                        # Deeper (but not broken) dips rank higher.
                        score = 500.0 + depth
                if score is None:
                    continue
                score += max(-400.0, min(400.0, self.momentum_bps(st) / 4.0))
                candidates.append((score, symbol))

            # Highest score first; symbol name breaks ties so the order
            # is identical on every run.
            candidates.sort(key=lambda item: (-item[0], item[1]))

            slice_bps = min(SLICE_BPS, self.max_weight_bps)
            target = equity * slice_bps // BPS
            for _score, symbol in candidates[:room]:
                if len(orders) >= self.max_orders:
                    break
                notional = min(target, cash)
                if notional < self.min_notional:
                    break
                orders.append(self.buy_order(symbol, notional))
                cash -= notional
                self.state[symbol].pending_entry = self.state[symbol].last

        return orders[: self.max_orders]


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
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
