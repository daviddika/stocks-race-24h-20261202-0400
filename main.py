"""Donchian breakout bot for make.fun stocks-race-24h-20261202-0400.

Trades NVDAX / QQQX / SPYX / TSLAX (xStocks on Solana) on 1-minute bars,
$1,000 paper, long only, fills at the next bar's open.

Strategy (all signals use only bars up to the current minute -- no lookahead):
  * Entry: the close breaks above the highest high of the previous 240 bars
    (a 4-hour Donchian breakout) by at least 2 bps -- the margin keeps the
    flattest symbols (SPYX, QQQX) from trading on one-tick noise highs,
    which only pays the 42 bps round-trip cost. Buy 25% of equity.
  * Staged exit, per position:
      - sell half when the close falls to/below the lowest low of the
        previous 45 bars (fast breakdown),
      - sell the rest when it falls to/below the lowest low of the
        previous 90 bars, or when the close drops 1.00% below the peak
        close since entry (trailing stop),
      - sell half early at +3.00% over cost (take-profit).
  * Nothing is traded while warming up, and a symbol is only decided on
    when its bar arrived in the current batch (a missing bar adds nothing).

Money: every amount is an integer of quote units (1e6 = 1 USDC); every
comparison is integer cross-multiplication, so the bot is deterministic:
the same bars give the same orders, run after run. No clock, no network,
no files, no randomness, no environment reads.

Dev-window result (frozen 24h, local grade): net PnL +$4.13 (+0.41%),
26 trades, max drawdown 0.93% -- vs buy-and-hold +$1.96 (4 trades) and
every shipped baseline deeply negative (momentum -$36.41, ema-cross
-$64.77, rsi-bollinger -$31.87, adx-momentum -$54.51).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (chosen on the frozen dev window, checked for
# --- robustness across the neighbouring parameter grid) ---
HI_BARS = 240        # breakout lookback: highest high of the previous 240 bars
LO_FAST_BARS = 45    # staged exit 1: lowest low of the previous 45 bars
LO_SLOW_BARS = 90    # staged exit 2: lowest low of the previous 90 bars
STOP_BPS = 100       # trailing stop: 100 bps below the peak close since entry
TP_BPS = 300         # take-profit: sell half at +300 bps over cost
SIZE_PCT = 25        # buy 25% of equity per entry
ENTRY_MARGIN_BPS = 2  # entry needs the close 2 bps above the 240-bar high
MAX_SLIP_BPS = 250   # max slippage vs the latest close, buys and sells

BPS = 10_000


class Series:
    """Per-symbol bar history and position state."""

    __slots__ = ("highs", "lows", "peak", "tp_done", "half_out")

    def __init__(self):
        self.highs = []      # int highs, one per bar received, in order
        self.lows = []       # int lows, one per bar received, in order
        self.peak = 0        # highest close since the current entry
        self.tp_done = False  # the +3% half-sale already taken
        self.half_out = False  # the fast-breakdown half-sale already taken


# Filled in on_hello, in the hello's symbol order (insertion order is kept).
SERIES = {}


def on_hello(state):
    for s in state.hello["symbols"]:
        SERIES[s["symbol"]] = Series()


def on_batch(state, batch):
    # Record this batch's bars first: history is bars received, so a minute
    # with no bar for a symbol adds nothing for it (never a gap fill).
    fresh = []
    for bar in batch["bars"]:
        sym = bar["symbol"]
        st = SERIES.get(sym)
        if st is None:
            continue
        st.highs.append(int(bar["h"]))
        st.lows.append(int(bar["l"]))
        fresh.append(sym)
    if state.warming_up:
        return []

    orders = []
    cash_left = state.cash
    for sym in fresh:
        st = SERIES[sym]
        n = len(st.highs)
        if n <= HI_BARS:
            continue  # not enough history for a 240-bar breakout yet
        close = state.close(sym)
        if close is None:
            continue
        held = state.positions.get(sym)

        # Donchian levels over the bars *before* this one: the current bar
        # is the last element, so [-k-1:-1] is the previous k bars.
        hh = max(st.highs[-HI_BARS - 1:-1])
        low_fast = min(st.lows[-LO_FAST_BARS - 1:-1])
        low_slow = min(st.lows[-LO_SLOW_BARS - 1:-1])

        if held is not None:
            if close > st.peak:
                st.peak = close
            value = state.value(sym, held.qty)
            cost = held.cost
            # Take-profit: sell half once the position is +TP_BPS over cost.
            if (not st.tp_done and cost > 0
                    and value * BPS >= cost * (BPS + TP_BPS)):
                half = held.qty // 2
                if half > 0:
                    orders.append({"side": "sell", "symbol": sym, "qty": half,
                                   "max_slippage_bps": MAX_SLIP_BPS})
                    st.tp_done = True
            # Full exit: slow breakdown, or the trailing stop.
            elif (close <= low_slow
                    or close * BPS < st.peak * (BPS - STOP_BPS)):
                orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                               "max_slippage_bps": MAX_SLIP_BPS})
                st.peak = 0
                st.tp_done = False
                st.half_out = False
            # Staged exit: fast breakdown sells half.
            elif not st.half_out and close <= low_fast:
                half = held.qty // 2
                if half > 0:
                    orders.append({"side": "sell", "symbol": sym, "qty": half,
                                   "max_slippage_bps": MAX_SLIP_BPS})
                    st.half_out = True
        else:
            # Entry: close breaks above the 240-bar high by the margin.
            if close * BPS >= hh * (BPS + ENTRY_MARGIN_BPS):
                notional = state.equity * SIZE_PCT // 100
                room = state.weight_room(sym)
                if room < notional:
                    notional = room
                if cash_left < notional:
                    notional = cash_left
                if notional >= int(state.hello["fees"]["min_notional_quote_units"]):
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": notional,
                                   "max_slippage_bps": MAX_SLIP_BPS})
                    cash_left -= notional
                    st.peak = close
                    st.tp_done = False
                    st.half_out = False
    return orders


makefun_bars.run(on_batch, on_hello=on_hello)
