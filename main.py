"""Adaptive-grid BTC scalp bot for make.fun btc-race-4h-20261201-1000.

Speaks agent-fun/bars-replay/v1 through the vendored kit shim (vendor/makefun_bars.py).
Reads one closed 1-minute cbBTC bar per batch and answers with buy/sell orders.

Strategy, in brief:
  * Build a core long position of $1,000 in $100 slices, one slice per bar. Small
    slices keep price impact tiny (impact grows with the square of size, and each
    bar's pool starts fresh), and the build itself banks the first ten trades.
  * Mean-reversion grid around the core: the position floats between $800 and
    $1,000. When the close moves one grid step below the last grid reference
    price, buy a $100 slice back toward $1,000; when it moves one step above,
    sell a $100 slice down toward $800. The step adapts to recent volatility
    (2.5x the mean absolute 1-minute log return over the last 60 bars, clamped
    to 10..30 bps), so quiet stretches still trade and wild stretches do not
    churn on noise.
  * Momentum churn sleeve: up to two extra $100 lots, bought when the 5-bar
    momentum tops +20 bps, each ridden to +200 bps, cut at -40 bps, or exited
    when the 5-bar momentum flips below -20 bps. These ride short bursts and
    add trades at roughly break-even cost.
  * Lots are tracked from the fills the harness reports (orders are tagged
    core/grid/churn in their client ids), so each churn lot carries its own
    entry price. Sells remove lots oldest-first.

Everything is deterministic: no randomness, no wall clock, no network, no
files outside this repository. All decisions use only bar closes and fills.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
QUOTE_UNIT = 1_000_000            # quote units per USDC
SLICE_USDC = 100                  # every slice is $100 (the minimum buy)
SLICE_QUOTE = SLICE_USDC * QUOTE_UNIT
CORE_HIGH_USDC = 1000             # build the core up to $1,000
GRID_LOW_USDC = 800               # grid sells down to $800, buys back to $1,000
VOL_BARS = 60                     # bars of history for the volatility read
STEP_MULT = 2.5                   # grid step = 2.5x mean absolute 1-bar return
STEP_MIN_BPS = 10
STEP_MAX_BPS = 30
CHURN_MOM_BARS = 5
CHURN_THR_BPS = 20
CHURN_TP_BPS = 200
CHURN_STOP_BPS = 40
MAX_CHURN_LOTS = 2
MAX_SLIPPAGE_BPS = 200            # fills land a few bps from the close; 200 is a guard


def bps_log_return(price_now, price_then):
    if price_now <= 0 or price_then <= 0:
        return 0.0
    return math.log(price_now / price_then) * 10000.0


class Bot:
    def __init__(self):
        self.closes = []          # close prices in USDC (floats), oldest first
        self.lots = []            # [qty_int, entry_price_usd, kind] oldest first
        self.pending = {}         # client_id -> (side, kind, qty_or_spend_int)
        self.built = False        # core fully built yet
        self.anchor = None        # last grid reference price in USDC
        self.counter = 0

    def next_id(self, kind):
        self.counter += 1
        return "%s-%d" % (kind, self.counter)

    def qty_for_usd(self, usd, price_int):
        """Qty (qty-scale units) worth `usd` USDC at a price int (price scale 5)."""
        if price_int <= 0:
            return 0
        return (usd * QUOTE_UNIT * 10 ** 7 + price_int - 1) // price_int

    def apply_fills(self, batch):
        """Fold this batch's fills into the lot ledger."""
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            info = self.pending.pop(cid, None)
            if fill.get("status") != "filled" or info is None:
                continue
            side, kind, _ = info
            qty = int(fill["qty"])
            price = int(fill["price"]) / 1e5
            if qty <= 0:
                continue
            if side == "buy":
                self.lots.append([qty, price, kind])
            else:
                remaining = qty
                kept = []
                for lot_qty, lot_price, lot_kind in self.lots:
                    if remaining <= 0:
                        kept.append([lot_qty, lot_price, lot_kind])
                    elif lot_qty <= remaining:
                        remaining -= lot_qty
                    else:
                        kept.append([lot_qty - remaining, lot_price, lot_kind])
                        remaining = 0
                self.lots = kept

    def reconcile(self, state):
        """Keep the ledger honest against the account the harness reports."""
        held = state.positions.get(SYMBOL)
        target = held.qty if held is not None else 0
        total = sum(q for q, _, _ in self.lots)
        if total == target:
            return
        if target <= 0:
            self.lots = []
            return
        if total <= 0:
            cost = held.cost if held is not None else 0
            # cost is quote units; price (USDC) = cost * 100 / qty
            price = cost * 100.0 / target if target else 0.0
            self.lots = [[target, price, "core"]]
            return
        scaled = []
        acc = 0
        for qty, price, kind in self.lots:
            q = qty * target // total
            scaled.append([q, price, kind])
            acc += q
        if scaled:
            scaled[-1][0] += target - acc
        self.lots = [lot for lot in scaled if lot[0] > 0]

    def grid_step_bps(self):
        n = len(self.closes)
        if n <= VOL_BARS + 1:
            return 20
        total = 0.0
        for j in range(n - VOL_BARS, n):
            total += abs(bps_log_return(self.closes[j], self.closes[j - 1]))
        vol = total / VOL_BARS
        step = STEP_MULT * vol
        if step < STEP_MIN_BPS:
            step = STEP_MIN_BPS
        if step > STEP_MAX_BPS:
            step = STEP_MAX_BPS
        return step

    def on_batch(self, state, batch):
        self.apply_fills(batch)
        self.reconcile(state)
        if state.warming_up:
            return []
        close_int = state.close(SYMBOL)
        if close_int is None:
            return []
        price = close_int / 1e5
        self.closes.append(price)
        n = len(self.closes)
        if n < CHURN_MOM_BARS + 2:
            return []

        mom5 = bps_log_return(price, self.closes[-CHURN_MOM_BARS - 1])
        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        held_usd = state.value(SYMBOL, qty)
        cash = state.cash

        # 1. Churn-lot exits: take profit, stop out, or momentum flip.
        for lot_qty, lot_price, lot_kind in list(self.lots):
            if lot_kind != "churn":
                continue
            if (price >= lot_price * (1 + CHURN_TP_BPS / 10000.0)
                    or price <= lot_price * (1 - CHURN_STOP_BPS / 10000.0)
                    or mom5 < -CHURN_THR_BPS):
                sell_qty = lot_qty
                min_qty = self.qty_for_usd(SLICE_USDC + 1, close_int)
                if sell_qty < min_qty:
                    sell_qty = min(qty, min_qty)
                if sell_qty > 0:
                    cid = self.next_id("churn")
                    self.pending[cid] = ("sell", "churn", sell_qty)
                    return [{"side": "sell", "client_id": cid, "symbol": SYMBOL,
                             "qty": sell_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]
                return []

        # 2. Build the core, $100 a bar, until it reaches $1,000.
        if not self.built:
            if held_usd < (CORE_HIGH_USDC - 50) * QUOTE_UNIT and cash >= SLICE_QUOTE:
                cid = self.next_id("core")
                self.pending[cid] = ("buy", "core", SLICE_QUOTE)
                return [{"side": "buy", "client_id": cid, "symbol": SYMBOL,
                         "notional_quote_units": SLICE_QUOTE,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            if held_usd >= (CORE_HIGH_USDC - 50) * QUOTE_UNIT:
                self.built = True
                self.anchor = price
            return []

        # 3. Adaptive mean-reversion grid between $800 and $1,000.
        if self.anchor is None:
            self.anchor = price
        step = self.grid_step_bps()
        if price <= self.anchor * (1 - step / 10000.0):
            self.anchor = price
            if held_usd < (CORE_HIGH_USDC - 50) * QUOTE_UNIT and cash >= SLICE_QUOTE:
                cid = self.next_id("grid")
                self.pending[cid] = ("buy", "grid", SLICE_QUOTE)
                return [{"side": "buy", "client_id": cid, "symbol": SYMBOL,
                         "notional_quote_units": SLICE_QUOTE,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        elif price >= self.anchor * (1 + step / 10000.0):
            self.anchor = price
            if held_usd > (GRID_LOW_USDC + 50) * QUOTE_UNIT and qty > 0:
                sell_qty = self.qty_for_usd(SLICE_USDC + 1, close_int)
                if sell_qty > qty:
                    sell_qty = qty
                if sell_qty > 0:
                    cid = self.next_id("grid")
                    self.pending[cid] = ("sell", "grid", sell_qty)
                    return [{"side": "sell", "client_id": cid, "symbol": SYMBOL,
                             "qty": sell_qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        # 4. Momentum churn entries, at most two lots, only with spare cash.
        n_churn = sum(1 for _, _, kind in self.lots if kind == "churn")
        if (mom5 > CHURN_THR_BPS and n_churn < MAX_CHURN_LOTS
                and cash >= SLICE_QUOTE and held_usd < 900 * QUOTE_UNIT):
            cid = self.next_id("churn")
            self.pending[cid] = ("buy", "churn", SLICE_QUOTE)
            return [{"side": "buy", "client_id": cid, "symbol": SYMBOL,
                     "notional_quote_units": SLICE_QUOTE,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
