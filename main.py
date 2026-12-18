"""Hourly Solana momentum-rotation bot for make.fun's
Free Solana Hourly Bars Sprint (72h Net PnL, top 10 paid).

Strategy (original, written for this competition):
- Per symbol, EMA(12)/EMA(26) trend + trailing 12-bar momentum. A symbol is
  a candidate only when its fast EMA is above its slow EMA and its trailing
  momentum is positive: in a down market this leaves the bot mostly in cash
  instead of riding the universe down (the edge vs buy-and-hold, which holds
  all 7 assets from the first bar).
- Candidates are ranked by risk-adjusted momentum (momentum / trailing
  24-bar volatility) and the top 4 are held, equal-weighted, each capped by
  the harness 25%-of-equity weight limit.
- Rebalance every 12 bars; sells fill at the next open and the buys for the
  freed cash go out once the sells are worked (a sell's proceeds never fund
  a buy in the same reply).
- New entries and full exits are worked in 3 equal parts on consecutive bars
  (TWAP-style): smaller fills meet less pool impact, the parts land on
  different opens, and the bot reliably clears the 8-trade minimum bar.
- A per-position stop-loss sells at once when the close falls 6% below the
  position's entry fill price; a trend flip (fast EMA under slow EMA) also
  exits at once instead of waiting for the next rebalance.
- Held targets drifting above target weight are trimmed back; those below
  are topped up (zero tolerance: every rebalance re-equalises weights).

Tuning: parameters were chosen by sweeping 2,916 + 1,536 + 1,024 variants in
a local replay that re-implements the harness fill model exactly (fees
10 bps, slippage 5 bps, constant-product pool impact), scored on every
rolling 72-bar window of the dev data and on its sign-flipped (up-market)
mirror, then stress-checked at 2x fees and on 48-bar windows. The chosen
variant is the best of its neighbourhood on both regimes, passes the
8-trade bar in 100% of the 130 test windows (min 11 trades), and degrades
gracefully at 2x fees. See research/TUNING.md for the numbers.

Deterministic: pure function of the closes seen so far. No clock, no
environment, no randomness, no network. Standard library only.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
BPS = 10_000

# Chosen parameters (see research/TUNING.md for the sweep that picked them).
PARAMS = dict(
    fast=12, slow=26, mom_lb=12, top_k=4, rebalance_every=12,
    stop_bps=600, min_mom_bps=0, vol_lb=24, vol_rank=True,
    exit_on_flip=True, weight_rebalance=True, reb_tol_bps=0,
    swap_margin_bps=10 ** 9, max_swaps=0,
    take_profit_bps=0, take_profit_frac_bps=2500,
    dip_bps=0, split_n=3,
)


def _value(sym, qty, price, scales):
    ps, qs = scales[sym]
    return qty * price * 10 ** 6 // 10 ** (qs + ps)


class TrendMomentum:
    """Trend-filtered cross-sectional momentum rotation (see module docstring)."""

    def __init__(self, fast=12, slow=26, mom_lb=12, top_k=4, rebalance_every=12,
                 stop_bps=600, min_mom_bps=0, vol_lb=24, vol_rank=True,
                 exit_on_flip=True, weight_rebalance=True, reb_tol_bps=0,
                 swap_margin_bps=10 ** 9, max_swaps=0,
                 take_profit_bps=0, take_profit_frac_bps=2500,
                 dip_bps=0, split_n=3,
                 scales=None, max_weight_bps=2500, min_notional=1_000_000):
        self.fast = fast
        self.slow = slow
        self.mom_lb = mom_lb
        self.top_k = top_k
        self.rebalance_every = rebalance_every
        self.stop_bps = stop_bps
        self.min_mom_bps = min_mom_bps
        self.vol_lb = vol_lb
        self.vol_rank = vol_rank
        self.exit_on_flip = exit_on_flip
        self.weight_rebalance = weight_rebalance
        self.reb_tol_bps = reb_tol_bps
        self.swap_margin_bps = swap_margin_bps
        self.max_swaps = max_swaps
        self.take_profit_bps = take_profit_bps
        self.take_profit_frac_bps = take_profit_frac_bps
        self.dip_bps = dip_bps
        self.split_n = split_n
        self.scales = scales or {}
        self.max_weight_bps = max_weight_bps
        self.min_notional = min_notional
        self.ema_f = {}
        self.ema_s = {}
        self.pending_buys = None  # {"targets": [...], "due": seq}
        self.pending_splits = []  # queued order parts, each with a due bar
        # EMAs are defined from bar 1, so warm-up only waits for the momentum
        # and volatility lookbacks: the bot must be able to trade early in a
        # 72-bar window, not sit out a third of it building history.
        self.warmup = max(mom_lb, vol_lb)

    def _emas(self, sym, close):
        af = 2.0 / (self.fast + 1)
        a_slow = 2.0 / (self.slow + 1)
        if sym not in self.ema_f:
            self.ema_f[sym] = float(close)
            self.ema_s[sym] = float(close)
        else:
            self.ema_f[sym] += af * (close - self.ema_f[sym])
            self.ema_s[sym] += a_slow * (close - self.ema_s[sym])
        return self.ema_f[sym], self.ema_s[sym]

    def _mom_vol(self, hist, sym):
        closes = hist[sym]
        n = len(closes)
        mom = None
        if n > self.mom_lb:
            mom = (closes[-1] / closes[-1 - self.mom_lb] - 1.0) * BPS
        vol = None
        if n > self.vol_lb:
            rets = [math.log(closes[i] / closes[i - 1])
                    for i in range(n - self.vol_lb, n)]
            m = sum(rets) / len(rets)
            var = sum((r - m) ** 2 for r in rets) / len(rets)
            vol = math.sqrt(var) * BPS  # hourly vol in bps
        return mom, vol

    def _score(self, state, sym):
        """Risk-adjusted momentum score if the symbol is a candidate, else None."""
        ef = self.ema_f[sym]
        es = self.ema_s[sym]
        mom, vol = self._mom_vol(state["hist"], sym)
        if mom is None or vol is None:
            return None
        if not (ef > es and mom > self.min_mom_bps):
            return None
        return mom / vol if (self.vol_rank and vol > 0) else mom

    def _ranked(self, state):
        scored = []
        for sym in SYMBOLS:
            sc = self._score(state, sym)
            if sc is not None:
                scored.append((sc, sym))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return scored

    def _target_weight(self, equity):
        return min(BPS // self.top_k, self.max_weight_bps) * equity // BPS

    def observe(self, state):
        """Fold this bar's closes into the EMAs (call once per bar, before decide)."""
        for sym in SYMBOLS:
            c = state["closes"].get(sym)
            if c is not None:
                self._emas(sym, c)

    def _split_parts(self, side, symbol, total, state):
        """Split one order into split_n equal parts; emit part 1, queue the rest.

        Each queued part carries the bar it is due on, so the parts land on
        consecutive opens.
        """
        n = self.split_n
        if n <= 1 or total <= 0:
            return None
        part = total // n
        if part <= 0:
            return None
        key = "notional_quote_units" if side == "buy" else "qty"
        for i in range(n - 1):
            amt = total - part * (n - 1) if i == n - 2 else part
            self.pending_splits.append(
                {"side": side, "symbol": symbol, key: amt,
                 "due": state["seq"] + 1 + i})
        return {"side": side, "symbol": symbol, key: part,
                "max_slippage_bps": 10000}

    def _due_splits(self, state, cash_avail):
        """Emit the queued split parts due on this bar."""
        orders = []
        keep = []
        for item in self.pending_splits:
            if item["due"] > state["seq"]:
                keep.append(item)
                continue
            sym = item["symbol"]
            if item["side"] == "buy":
                amt = item["notional_quote_units"]
                if amt >= self.min_notional and amt <= cash_avail:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": amt,
                                   "max_slippage_bps": 10000})
                    cash_avail -= amt
                # a part that cannot execute now is dropped, not retried:
                # its size was fixed when decided and the market has moved on.
            else:
                q = min(item["qty"], state["positions"].get(sym, 0))
                if q > 0 and _value(sym, q, state["closes"][sym], self.scales) >= self.min_notional:
                    orders.append({"side": "sell", "symbol": sym, "qty": q,
                                   "max_slippage_bps": 10000})
        self.pending_splits = keep
        return orders, cash_avail

    def decide(self, state):
        held = {s for s, q in state["positions"].items() if q > 0}
        # 1) stop-loss / trend-flip exits, checked every bar (whole sells)
        exits = []
        for sym in held:
            flip = self.exit_on_flip and self.ema_f[sym] < self.ema_s[sym]
            stop = False
            if self.stop_bps > 0 and sym in state["entry_px"]:
                stop = state["closes"][sym] < state["entry_px"][sym] * (BPS - self.stop_bps) // BPS
            if flip or stop:
                exits.append(sym)
        if exits:
            return [{"side": "sell", "symbol": s, "qty": state["positions"][s],
                     "max_slippage_bps": 10000} for s in exits]
        orders = []
        cash_avail = state["cash"]
        # 2) split parts due this bar
        if self.pending_splits:
            part_orders, cash_avail = self._due_splits(state, cash_avail)
            orders += part_orders
        # 3) buys deferred from a sell bar land once the sell's parts are
        # all worked (their proceeds are in cash by then)
        if self.pending_buys is not None:
            if state["seq"] >= self.pending_buys["due"]:
                targets = self.pending_buys["targets"]
                self.pending_buys = None
                orders += self._buy_orders(state, targets, cash_avail)
            return orders
        # 4) rebalance on schedule, once warm
        if len(state["hist"]["SOL"]) < self.warmup:
            return orders
        if state["seq"] % self.rebalance_every != 0:
            return orders
        ranked = self._ranked(state)
        scores = dict((s, sc) for sc, s in ranked)
        targets = [s for _, s in ranked[: self.top_k]]
        sells = []  # (sym, qty or None for full)
        # full exits: held symbols that are no longer targets
        for s in held:
            if s not in targets:
                sells.append((s, None))
        # challenger swaps: weakest held out for a better non-held candidate
        sold_syms = {s for s, _ in sells}
        if self.max_swaps > 0:
            held_targets = [s for s in targets if s in held]
            challengers = [s for _, s in ranked if s not in held and s not in targets]
            swaps = 0
            while swaps < self.max_swaps and held_targets and challengers:
                weakest = min(held_targets, key=lambda s: (scores.get(s, -1e18), s))
                best = challengers[0]
                ws = scores.get(weakest)
                bs = scores.get(best)
                if ws is None or bs is None:
                    break
                if bs <= ws * (BPS + self.swap_margin_bps) // BPS:
                    break
                sells.append((weakest, None))
                sold_syms.add(weakest)
                targets.remove(weakest)
                targets.append(best)
                held_targets.remove(weakest)
                challengers.pop(0)
                swaps += 1
        # partial sells: profit-taking and weight-drift trims on held targets
        for s in list(targets):
            if s not in held or s in sold_syms:
                continue
            q = state["positions"][s]
            entry = state["entry_px"].get(s)
            if entry and self.take_profit_bps > 0:
                gain_bps = (state["closes"][s] - entry) * BPS // entry
                if gain_bps >= self.take_profit_bps:
                    sell_q = q * self.take_profit_frac_bps // BPS
                    if 0 < sell_q < q:
                        sells.append((s, sell_q))
                        continue
            if self.weight_rebalance:
                tgt_v = self._target_weight(state["equity"])
                held_v = _value(s, q, state["closes"][s], self.scales)
                if held_v > tgt_v * (BPS + self.reb_tol_bps) // BPS:
                    excess_v = held_v - tgt_v
                    sell_q = excess_v * q // held_v
                    if 0 < sell_q < q:
                        sells.append((s, sell_q))
        if sells:
            self.pending_buys = {"targets": targets,
                                 "due": state["seq"] + self.split_n}
            for s, q in sells:
                if q is None:
                    total_q = state["positions"][s]
                    part = self._split_parts("sell", s, total_q, state)
                    if part is not None:
                        orders.append(part)
                    else:
                        orders.append({"side": "sell", "symbol": s, "qty": total_q,
                                       "max_slippage_bps": 10000})
                else:
                    orders.append({"side": "sell", "symbol": s, "qty": q,
                                   "max_slippage_bps": 10000})
            return orders
        orders += self._buy_orders(state, targets, cash_avail)
        return orders

    def _buy_orders(self, state, targets, cash_avail):
        held = {s for s, q in state["positions"].items() if q > 0}
        equity = state["equity"]
        cash = cash_avail
        tgt_v = self._target_weight(equity)
        intents = {}  # sym -> desired notional
        # new entries: even split of cash among new targets
        new = [s for s in targets if s not in held]
        room = self.top_k - len(held)
        new = new[: max(room, 0)]
        if new:
            amt = min(cash // len(new), self.max_weight_bps * equity // BPS)
            for s in new:
                intents[s] = amt
        # top-ups: held targets below target weight (drift / dip)
        for s in targets:
            if s not in held or s in intents:
                continue
            q = state["positions"][s]
            held_v = _value(s, q, state["closes"][s], self.scales)
            entry = state["entry_px"].get(s)
            want = 0
            if self.weight_rebalance and held_v < tgt_v * (BPS - self.reb_tol_bps) // BPS:
                want = tgt_v - held_v
            if entry and self.dip_bps > 0:
                dip = (entry - state["closes"][s]) * BPS // entry
                if dip >= self.dip_bps:
                    want = max(want, tgt_v - held_v)
            if want > 0:
                intents[s] = min(want, self.max_weight_bps * equity // BPS - held_v)
        # allocate: cash is the binding constraint; scale down proportionally
        total = sum(intents.values())
        orders = []
        if total <= 0 or cash <= 0:
            return []
        for s, amt in intents.items():
            if total > cash:
                amt = amt * cash // total
            if amt < self.min_notional:
                continue
            if s in new:
                part = self._split_parts("buy", s, amt, state)
                orders.append(part if part is not None else
                              {"side": "buy", "symbol": s,
                               "notional_quote_units": amt,
                               "max_slippage_bps": 10000})
            else:
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": amt,
                               "max_slippage_bps": 10000})
        return orders


# ---------------------------------------------------------------- wiring
_strat = None
_hist = {s: [] for s in SYMBOLS}
_last_close = {}
_my_qty = {s: 0 for s in SYMBOLS}
_entry_px = {}


def on_hello(state):
    global _strat
    scales = {s["symbol"]: (s["price_scale"], s["qty_scale"])
              for s in state.hello["symbols"]}
    caps = state.hello["caps"]
    fees = state.hello["fees"]
    _strat = TrendMomentum(
        scales=scales,
        max_weight_bps=int(caps["max_weight_bps"]),
        min_notional=int(fees["min_notional_quote_units"]),
        **PARAMS,
    )


def on_batch(state, batch):
    # Fold the fills of the orders decided on the previous bar into the
    # position/entry-price bookkeeping (fills arrive before this batch's bars
    # are decided on, in reply order).
    for f in batch.get("fills", []):
        if f.get("status") != "filled":
            continue
        sym = f["symbol"]
        qty = int(f["qty"])
        if qty <= 0:
            continue
        if f["side"] == "buy":
            if _my_qty[sym] == 0:
                _entry_px[sym] = int(f["price"])
            _my_qty[sym] += qty
        else:
            _my_qty[sym] = max(0, _my_qty[sym] - qty)
            if _my_qty[sym] == 0:
                _entry_px.pop(sym, None)
    # Fold this bar's closes into history (a missing bar reuses the last close).
    closes = {}
    for sym in SYMBOLS:
        c = state.close(sym)
        if c is None:
            c = _last_close.get(sym)
        if c is not None:
            _last_close[sym] = c
            _hist[sym].append(c)
            closes[sym] = c
    sdict = {
        "seq": state.seq,
        "closes": closes,
        "cash": state.cash,
        "equity": state.equity,
        "positions": {s: h.qty for s, h in state.positions.items()},
        "entry_px": dict(_entry_px),
        "hist": _hist,
    }
    _strat.observe(sdict)
    if state.warming_up:
        return []
    return _strat.decide(sdict)


makefun_bars.run(on_batch, on_hello=on_hello)
