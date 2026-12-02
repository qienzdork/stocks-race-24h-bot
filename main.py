"""Tokenized-stock trading bot for make.fun stocks-race-24h-20261202-0400.

Protocol: agent-fun/bars-replay/v1 (newline-delimited JSON on stdin/stdout).
Universe: NVDAX, QQQX, SPYX, TSLAX vs USDC, $1,000 paper, long only.
Runtime: Python 3.13, standard library only; the kit's bars shim is vendored
under vendor/ (byte-for-byte copy, kept out of authorship counts).

STRATEGY (designed from scratch against the frozen dev window)
---------------------------------------------------------------
The dev window is a low-volatility chop day: 1-minute volatility is 1-9 bps
per asset while a full round trip costs ~32-42 bps, so every fast signal
tested (EMA cross, jump chase, dip-buying NVDA, up-jump momentum) loses
money to fees -- the house baselines lose $30-65 on the same window. The
only structures that survive costs are slow and selective:

1. CORE (the bulk of the PnL): buy the four assets equal-weight in three
   tranches (8% of equity each at tradable bars 0, 30 and 60; 96% invested)
   and hold them to harvest the day's drift. Each core position carries a
   deep trailing stop: exit everything when the close falls 1.2% below its
   240-minute high. Re-enter only on a fresh 240-minute high breakout
   (24% of equity in one buy). On the dev window this cuts the late
   NVDA slide and never re-enters into chop. Core alone: +$8.97, 13 trades.

2. SLEEVE (TSLA only): TSLA's xStock pool overshoots down on single trades
   and reverts -- after a -15 bps 1-minute drop it gains +38 bps net over
   the next 60 minutes on the dev window (15 events, 73% win rate), while
   NVDA's down-jumps keep falling (so NVDA dips are NOT bought). Buy 15%
   of equity on a -15 bps 1-minute TSLA drop; exit at +0.6% take-profit,
   -0.5% stop-loss, or 60 minutes, whichever comes first. Total TSLA
   exposure is capped at 45% of equity. Sleeve adds ~+$2 on the dev window.

Everything is decided from bar closes and the account the harness sends;
no wall clock, no network, no files, no randomness -- two runs on the
same data produce identical orders. All decision thresholds use exact
integer comparisons (prices are ints at price_scale 7), never floats.

Guardrails: at least 20 trades and max drawdown <= 25% on the race window.
Dev-window backtest of this exact logic: net PnL +$11.10, 23 trades,
max drawdown 0.79%.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
SLEEVE_SYMBOL = "TSLAX"

# --- tuned parameters (see module docstring for why) ---
TRAILING_WINDOW = 240          # bars for the rolling high of the core stop
TRAILING_STOP_NUM = 988        # exit when close * 1000 <= high * 988 (-1.2%)
TRAILING_STOP_DEN = 1000
TRANCHE_BARS = (0, 30, 60)     # tradable-bar indices of the three core buys
TRANCHE_BPS = 800              # 8% of equity per tranche (24% per asset total)
REENTRY_BPS = 2400             # 24% of equity on a fresh 240-min high
DIP_THRESHOLD_NUM = 1997      # buy TSLA when close * 2000 <= prev * 1997 (-15 bps)
DIP_THRESHOLD_DEN = 2000
DIP_SIZE_BPS = 1500            # 15% of equity per sleeve buy
DIP_TP_NUM = 1006              # take profit at +0.6% over the sleeve fill price
DIP_TP_DEN = 1000
DIP_SL_NUM = 995               # stop loss at -0.5% under the sleeve fill price
DIP_SL_DEN = 1000
DIP_MAX_HOLD = 60              # bars
MAX_POSITION_BPS = 4500        # never hold more than 45% of equity in one asset
TOTAL_BARS = 1440              # bars per window (both windows are 1,440)
LAST_ENTRY_BAR = TOTAL_BARS - 30   # no new decisions after this bar
LAST_SLEEVE_BAR = TOTAL_BARS - 70  # sleeve buys stop earlier (60-min hold)
MIN_NOTIONAL = 1_000_000       # $1 in quote units

BUY_SLIPPAGE_BPS = 100
SELL_SLIPPAGE_BPS = 500


class Bot:
    """Per-run state. All fields derive from the harness messages only."""

    def __init__(self):
        self.closes = {s: [] for s in SYMBOLS}   # close prices (ints) per symbol
        self.core_qty = {}      # symbol -> raw qty held as core tranche(s)
        self.sleeve_qty = {}    # symbol -> raw qty held as sleeve tranche
        self.sleeve_px = {}     # symbol -> fill price (int) of the sleeve tranche
        self.sleeve_seq = {}    # symbol -> batch seq of the sleeve fill
        self.next_core_id = 1
        self.next_sleeve_id = 1

    # -- fills: fold the previous batch's fills into the core/sleeve ledger --
    def apply_fills(self, batch, seq):
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id", "")
            sym = fill.get("symbol")
            qty = int(fill.get("qty", "0"))
            if qty <= 0:
                continue
            if fill.get("side") == "buy":
                if cid.startswith("s-"):
                    self.sleeve_qty[sym] = self.sleeve_qty.get(sym, 0) + qty
                    self.sleeve_px[sym] = int(fill.get("price", "0"))
                    self.sleeve_seq[sym] = seq
                elif cid.startswith("c-"):
                    self.core_qty[sym] = self.core_qty.get(sym, 0) + qty
            else:  # sell
                if cid.startswith("s-"):
                    left = self.sleeve_qty.get(sym, 0) - qty
                    if left <= 0:
                        self.sleeve_qty.pop(sym, None)
                        self.sleeve_px.pop(sym, None)
                        self.sleeve_seq.pop(sym, None)
                    else:
                        self.sleeve_qty[sym] = left
                elif cid.startswith("c-"):
                    # a core exit sells the whole position: clear both tranches
                    self.core_qty.pop(sym, None)
                    self.sleeve_qty.pop(sym, None)
                    self.sleeve_px.pop(sym, None)
                    self.sleeve_seq.pop(sym, None)

    def record_bars(self, batch):
        for bar in batch.get("bars", []):
            sym = bar.get("symbol")
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))

    def buy_order(self, state, symbol, notional, sleeve):
        """A buy order dict, or None when the size is unusable."""
        room = state.weight_room(symbol)
        size = min(notional, room, int(state.cash * 0.95))
        if size < MIN_NOTIONAL:
            return None
        if sleeve:
            cid = "s-%d" % self.next_sleeve_id
            self.next_sleeve_id += 1
        else:
            cid = "c-%d" % self.next_core_id
            self.next_core_id += 1
        return {
            "side": "buy",
            "client_id": cid,
            "symbol": symbol,
            "notional_quote_units": size,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, qty, sleeve):
        if qty <= 0:
            return None
        if sleeve:
            cid = "s-%d" % self.next_sleeve_id
            self.next_sleeve_id += 1
            bps = SELL_SLIPPAGE_BPS
        else:
            cid = "c-%d" % self.next_core_id
            self.next_core_id += 1
            bps = SELL_SLIPPAGE_BPS
        return {
            "side": "sell",
            "client_id": cid,
            "symbol": symbol,
            "qty": str(qty),
            "max_slippage_bps": bps,
        }


BOT = Bot()


def on_batch(state, batch):
    """Decide the orders for one batch (one minute of bars)."""
    seq = state.seq
    BOT.apply_fills(batch, seq)
    BOT.record_bars(batch)
    if state.warming_up:
        return []
    idx = seq - state.warmup_bars  # tradable-bar index (0-based)
    orders = []
    sold_this_bar = set()

    # --- core tranche buys: bars 0, 30, 60 only, and only while held ---
    if idx in TRANCHE_BARS:
        for sym in SYMBOLS:
            if idx == TRANCHE_BARS[0] or sym in BOT.core_qty:
                order = BOT.buy_order(state, sym, state.equity * TRANCHE_BPS // 10000, False)
                if order is not None:
                    orders.append(order)
        return orders

    if idx > LAST_ENTRY_BAR:
        return []

    # --- core: deep trailing stop, then breakout re-entry ---
    for sym in SYMBOLS:
        closes = BOT.closes[sym]
        held = state.positions.get(sym)
        held_qty = held.qty if held is not None else 0
        if sym in BOT.core_qty and held_qty > 0 and len(closes) >= TRAILING_WINDOW:
            high = max(closes[-TRAILING_WINDOW:])
            close = closes[-1]
            if close * TRAILING_STOP_DEN <= high * TRAILING_STOP_NUM:
                order = BOT.sell_order(sym, held_qty, False)
                if order is not None:
                    orders.append(order)
                    sold_this_bar.add(sym)
        elif held_qty == 0 and sym not in BOT.core_qty and len(closes) >= TRAILING_WINDOW:
            high = max(closes[-TRAILING_WINDOW:])
            close = closes[-1]
            if close >= high:
                order = BOT.buy_order(state, sym, state.equity * REENTRY_BPS // 10000, False)
                if order is not None:
                    orders.append(order)

    # --- sleeve: TSLA dip-buy with TP / SL / max-hold ---
    sym = SLEEVE_SYMBOL
    closes = BOT.closes[sym]
    if sym not in sold_this_bar and len(closes) >= 2:
        held = state.positions.get(sym)
        held_qty = held.qty if held is not None else 0
        close = closes[-1]
        if sym in BOT.sleeve_qty:
            entry_px = BOT.sleeve_px[sym]
            age = seq - BOT.sleeve_seq[sym]
            take_profit = close * DIP_TP_DEN >= entry_px * DIP_TP_NUM
            stop_loss = close * DIP_SL_DEN <= entry_px * DIP_SL_NUM
            if take_profit or stop_loss or age >= DIP_MAX_HOLD:
                order = BOT.sell_order(sym, BOT.sleeve_qty[sym], True)
                if order is not None:
                    orders.append(order)
        elif idx <= LAST_SLEEVE_BAR:
            prev = closes[-2]
            if close * DIP_THRESHOLD_DEN <= prev * DIP_THRESHOLD_NUM:
                room = state.equity * MAX_POSITION_BPS // 10000 - state.value(sym, held_qty)
                size = min(state.equity * DIP_SIZE_BPS // 10000, room)
                order = BOT.buy_order(state, sym, size, True)
                if order is not None:
                    orders.append(order)

    return orders


makefun_bars.run(on_batch)
