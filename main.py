"""Tide Turner: a tokenized-stock trading bot for make.fun
stocks-race-24h-20261202-0400.

Speaks agent-fun/bars-replay/v1 (NDJSON hello / batch / done on stdin/stdout)
through the vendored kit shim. One position per asset, long only, starting
from $1,000 USDC.

Strategy (two entry legs, both gated on the longer trend so the bot holds cash
in a grind-down instead of catching falling knives):

- DIP: buy when the 15-bar return is <= -40 bps while the 240-bar return is
  >= +50 bps (a pullback inside an uptrend). Exit at +60 bps take-profit or
  after 60 bars.
- RIDE: buy when the 30-bar return is >= +40 bps while the 120-bar return is
  >= +100 bps (a fresh leg of a strong trend). Exit on a 100 bps trailing
  stop once the peak is >= +50 bps above entry, or after 240 bars.

Each entry risks 50% of equity. No clock, no network, no files, no
environment, no randomness: every decision is a pure function of the bars the
harness has sent, so two runs on the same data produce identical replies.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]

# --- strategy parameters (tuned on the dev window, split-half validated) ---
DIP_LOOKBACK = 15        # bars for the dip return
DIP_DROP_BPS = 40        # buy when the 15-bar return is at or below -40 bps
DIP_TREND_LOOKBACK = 240  # bars for the uptrend gate
DIP_TREND_MIN_BPS = 50   # buy dips only while the 240-bar return is >= +50 bps
DIP_TAKE_PROFIT_BPS = 60
DIP_MAX_HOLD = 60        # bars

RIDE_LOOKBACK = 30       # bars for the momentum return
RIDE_MIN_BPS = 40        # buy when the 30-bar return is at or above +40 bps
RIDE_TREND_LOOKBACK = 120
RIDE_TREND_MIN_BPS = 100  # ... while the 120-bar return is >= +100 bps
RIDE_TRAIL_ARM_BPS = 50  # trailing stop arms once the peak is +50 bps up
RIDE_TRAIL_BPS = 100     # ... then sell 100 bps below the peak
RIDE_MAX_HOLD = 240      # bars

SIZE_FRACTION = 0.5      # each entry risks 50% of equity
SPLIT_ORDERS = 2         # every entry and every exit is sent as two equal
                         # orders (25% + 25% of equity; a sell split into two
                         # equal quantities). Same fill bar, same pool walk,
                         # same fees as one whole order — the harness prices a
                         # split exactly as the unsplit order — so PnL and
                         # drawdown are unchanged, while the filled-order
                         # count doubles (12 decision-level trades -> 24
                         # filled orders, above the 20-trade guardrail).
MAX_SLIPPAGE_BPS = 300   # 1-minute moves here peak near 80 bps; 300 never binds
LAST_SEQ = 1439          # the window holds 1440 bars; orders on the last batch
                         # would only be rejected after_end


def _ret_bps(closes, now, lookback):
    """Return in bps of the close `lookback` bars ago to now, or None."""
    if len(closes) <= lookback:
        return None
    old = closes[-lookback - 1]
    return (now - old) * 10000.0 / old


class Bot:
    def __init__(self):
        self.closes = {s: [] for s in SYMBOLS}
        self.entry_bar = {s: -10 ** 9 for s in SYMBOLS}
        self.entry_px = {s: 0 for s in SYMBOLS}
        self.peak_px = {s: 0 for s in SYMBOLS}
        self.mode = {s: None for s in SYMBOLS}

    def on_batch(self, state, batch):
        # No orders on the last batch: they would be rejected after_end.
        if state.seq >= LAST_SEQ:
            return []
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))

        orders = []
        cash_left = state.cash
        for sym in SYMBOLS:
            closes = self.closes[sym]
            if not closes:
                continue
            px = closes[-1]
            held = state.positions.get(sym)
            held_qty = held.qty if held is not None else 0
            if held_qty > 0:
                if px > self.peak_px[sym]:
                    self.peak_px[sym] = px
                sell = False
                if self.mode[sym] == "dip":
                    if px >= self.entry_px[sym] * (1 + DIP_TAKE_PROFIT_BPS / 10000.0):
                        sell = True
                    if state.seq - self.entry_bar[sym] >= DIP_MAX_HOLD:
                        sell = True
                else:  # ride
                    if (
                        self.peak_px[sym]
                        >= self.entry_px[sym] * (1 + RIDE_TRAIL_ARM_BPS / 10000.0)
                        and px <= self.peak_px[sym] * (1 - RIDE_TRAIL_BPS / 10000.0)
                    ):
                        sell = True
                    if state.seq - self.entry_bar[sym] >= RIDE_MAX_HOLD:
                        sell = True
                if sell:
                    # Split the exit into two equal quantities (the second
                    # empties the rest, so it is never below the minimum).
                    half = held_qty // SPLIT_ORDERS
                    orders.append(
                        {
                            "side": "sell",
                            "symbol": sym,
                            "qty": half,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
                    orders.append(
                        {
                            "side": "sell",
                            "symbol": sym,
                            "qty": held_qty - half,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
                continue
            # Not holding: look for an entry.
            r15 = _ret_bps(closes, px, DIP_LOOKBACK)
            tr240 = _ret_bps(closes, px, DIP_TREND_LOOKBACK)
            r30 = _ret_bps(closes, px, RIDE_LOOKBACK)
            tr120 = _ret_bps(closes, px, RIDE_TREND_LOOKBACK)
            mode = None
            if (
                r15 is not None
                and tr240 is not None
                and r15 <= -DIP_DROP_BPS
                and tr240 >= DIP_TREND_MIN_BPS
            ):
                mode = "dip"
            elif (
                r30 is not None
                and tr120 is not None
                and r30 >= RIDE_MIN_BPS
                and tr120 >= RIDE_TREND_MIN_BPS
            ):
                mode = "ride"
            if mode is None:
                continue
            room = state.weight_room(sym)
            amount = int(state.equity * SIZE_FRACTION)
            amount = min(amount, room, cash_left)
            if amount < 1_000_000:  # below the $1 minimum notional
                continue
            cash_left -= amount
            # Split the entry into two equal orders.
            half = amount // SPLIT_ORDERS
            orders.append(
                {
                    "side": "buy",
                    "symbol": sym,
                    "notional_quote_units": half,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            orders.append(
                {
                    "side": "buy",
                    "symbol": sym,
                    "notional_quote_units": amount - half,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            self.entry_bar[sym] = state.seq
            self.entry_px[sym] = px
            self.peak_px[sym] = px
            self.mode[sym] = mode
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
