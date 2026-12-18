"""Faithful local replay of the make.fun bars-replay/v1 engine (1x fees).

Translates sim/bars/engine.ts decision checks + BarsPool fill math to Python
integers (exact, like the engine's BigInt). Loads the kit's pre-derived bars.
Used ONLY for research/tuning; the entry itself is graded by the real harness.
"""
import gzip
import json
import math
import os
from math import gcd

KIT = os.path.expanduser(
    "~/workspace/makefun/solana-hourly/u-tidy-panda-57-1115-free-solana-e325f39e-kit"
)
BPS = 10_000
CAPITAL = 10_000_000_000  # 10,000 USDC in quote units (6dp)
FEE_BPS = 10
SLIP_BPS = 5
MAX_WEIGHT_BPS = 2500
MAX_POSITIONS = 10
MAX_ORDERS = 16
MIN_NOTIONAL = 1_000_000  # 1 USDC

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]


def load_bars():
    man = json.load(open(os.path.join(KIT, "dataset/manifest.json")))
    scales = {s["symbol"]: (s["price_scale"], s["qty_scale"]) for s in man["symbols"]}
    bars = {}
    for sym in SYMBOLS:
        rows = [
            json.loads(l)
            for l in gzip.open(
                os.path.join(KIT, f"dataset/bars/{sym}.ndjson.gz"), "rt"
            )
        ]
        bars[sym] = [
            {
                "t": int(r["t"]),
                "o": int(r["o"]),
                "h": int(r["h"]),
                "l": int(r["l"]),
                "c": int(r["c"]),
                "o_depth": [int(d) for d in r["o_depth"]],
                "c_depth": [int(d) for d in r["c_depth"]],
            }
            for r in rows
        ]
    return bars, scales


BARS, SCALES = load_bars()
N_BARS = len(BARS["SOL"])


def mirror_bars():
    """Up-market mirror of the dev data: every hourly log-return sign-flipped,
    OHLC scaled proportionally, depths unchanged. Same volatility, opposite drift."""
    import copy
    out = {}
    for s in SYMBOLS:
        rows = BARS[s]
        closes = [r["c"] for r in rows]
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        mc = [closes[0]]
        for r in rets:
            mc.append(int(round(mc[-1] * math.exp(-r))))
        new = []
        for i, r in enumerate(rows):
            ratio = mc[i] / closes[i]
            new.append({
                "t": r["t"],
                "o": max(1, int(r["o"] * ratio)),
                "h": max(1, int(r["h"] * ratio)),
                "l": max(1, int(r["l"] * ratio)),
                "c": mc[i],
                "o_depth": list(r["o_depth"]),
                "c_depth": list(r["c_depth"]),
            })
        out[s] = new
    return out


def set_bars(bars):
    global BARS
    BARS = bars


def value(qty, price, sym):
    ps, qs = SCALES[sym]
    return qty * price * 10**6 // 10 ** (qs + ps)


class BarsPool:
    """Exact translation of engine.ts BarsPool (integer math, reduced fractions)."""

    def __init__(self, yn, yd, kn, kd, unit):
        g = gcd(yn, yd)
        self.yn, self.yd = yn // g, yd // g
        self.kn, self.kd, self.unit = kn, kd, unit

    @classmethod
    def of(cls, depth, quote_scale=6):
        d = [x * 10**quote_scale for x in depth]
        prod = 1
        for x in d:
            prod *= x
        total = 0
        for i in range(len(d)):
            other = 1
            for j, x in enumerate(d):
                if j != i:
                    other *= x
            total += other
        g = gcd(prod, total)
        yn, yd = prod // g, total // g
        return cls(yn, yd, yn * yn, yd * yd, 10**6)

    def buy(self, spend):
        yn2 = self.yn + spend * self.unit * self.yd
        num = self.yn * yn2 * self.kd
        den = self.yd * self.yd * self.kn
        return (num, den), BarsPool(yn2, self.yd, self.kn, self.kd, self.unit)

    def sell(self, val):
        t = self.kn * self.yd + val * self.unit * self.yn * self.kd
        num = t * self.yd
        den = self.kd * self.yn * self.yn
        return (num, den), BarsPool(self.kn * self.yn, t, self.kn, self.kd, self.unit)


def buy_fill(notional, open_px, depth, sym):
    spend = notional * (BPS - FEE_BPS) // BPS
    (num, den), after = BarsPool.of(depth).buy(spend)
    price = open_px * (BPS + SLIP_BPS) * num // (BPS * den)
    ps, qs = SCALES[sym]
    qty = spend * 10 ** (qs + ps) // (price * 10**6)
    return price, spend, notional - spend, qty, after


def sell_fill(qty, open_px, depth, sym):
    (num, den), after = BarsPool.of(depth).sell(value(qty, open_px, sym))
    slipped = open_px * (BPS - SLIP_BPS) * den // (BPS * num)
    price = slipped if slipped > 1 else 1
    gross = value(qty, price, sym)
    proceeds = gross * (BPS - FEE_BPS) // BPS
    return price, gross, gross - proceeds, proceeds, after


class Replay:
    """One replay over bars [start, end). decide(state) -> list of orders.

    state: dict with seq (bar index within window), closes {sym: price},
    cash, equity, positions {sym: qty}, entry_px {sym: fill price of open
    position}, hist {sym: [closes so far incl. current]}.
    Orders: dicts like the SDK: buy {side,symbol,notional_quote_units,
    max_slippage_bps}, sell {side,symbol,qty,max_slippage_bps}.
    """

    def __init__(self, start, end, decide, fee_mult=1):
        self.start, self.end = start, end
        self.decide = decide
        self.fee_bps = FEE_BPS * fee_mult
        self.slip_bps = SLIP_BPS
        self.cash = CAPITAL
        self.qty = {s: 0 for s in SYMBOLS}
        self.entry_px = {}
        self.hist = {s: [] for s in SYMBOLS}
        self.trades = 0
        self.fees = 0
        self.equity_curve = []
        self.peak = CAPITAL
        self.max_dd = 0.0
        self.rejected = 0

    def equity(self, closes):
        eq = self.cash
        for s in SYMBOLS:
            if self.qty[s]:
                eq += value(self.qty[s], closes[s], s)
        return eq

    def run(self):
        n = self.end - self.start
        pending = []  # (order, decided_seq) to fill at next bar open
        for i in range(n):
            gi = self.start + i  # global bar index
            closes = {s: BARS[s][gi]["c"] for s in SYMBOLS}
            for s in SYMBOLS:
                self.hist[s].append(closes[s])
            # resolve pending fills at this bar's open
            pools = {}
            for order in pending:
                sym = order["symbol"]
                bar = BARS[sym][gi]
                pool = pools.get(sym)
                if order["side"] == "buy":
                    depth = bar["o_depth"]
                    spend = order["notional_quote_units"] * (BPS - self.fee_bps) // BPS
                    (num, den), after = (
                        BarsPool.of(depth) if pool is None else pool
                    ).buy(spend)
                    price = bar["o"] * (BPS + self.slip_bps) * num // (BPS * den)
                    ps, qs = SCALES[sym]
                    q = spend * 10 ** (qs + ps) // (price * 10**6)
                    if q == 0 or price * BPS > order["close"] * (BPS + order["max_slippage_bps"]):
                        self.rejected += 1
                        continue
                    pools[sym] = after
                    self.cash -= order["notional_quote_units"]
                    if self.qty[sym] == 0:
                        self.entry_px[sym] = price
                    self.qty[sym] += q
                    self.fees += order["notional_quote_units"] - spend
                    self.trades += 1
                else:
                    depth = bar["o_depth"]
                    (num, den), after = (
                        BarsPool.of(depth) if pool is None else pool
                    ).sell(value(order["qty"], bar["o"], sym))
                    slipped = bar["o"] * (BPS - self.slip_bps) * den // (BPS * num)
                    price = slipped if slipped > 1 else 1
                    gross = value(order["qty"], price, sym)
                    proceeds = gross * (BPS - self.fee_bps) // BPS
                    if price * BPS < order["close"] * (BPS - order["max_slippage_bps"]):
                        self.rejected += 1
                        continue
                    pools[sym] = after
                    self.cash += proceeds
                    self.qty[sym] -= order["qty"]
                    if self.qty[sym] == 0:
                        self.entry_px.pop(sym, None)
                    self.fees += gross - proceeds
                    self.trades += 1
            pending = []
            # equity mark
            eq = self.equity(closes)
            self.equity_curve.append(eq)
            if eq > self.peak:
                self.peak = eq
            dd = (self.peak - eq) / self.peak
            if dd > self.max_dd:
                self.max_dd = dd
            # last bar: no new orders
            if i == n - 1:
                break
            state = {
                "seq": i,
                "closes": closes,
                "cash": self.cash,
                "equity": eq,
                "positions": dict(self.qty),
                "entry_px": dict(self.entry_px),
                "hist": self.hist,
            }
            orders = self.decide(state) or []
            # decision checks (engine order, no clamp in 1x run)
            open_syms = {s for s in SYMBOLS if self.qty[s] > 0}
            buys = 0
            bought = {s: 0 for s in SYMBOLS}
            sold = {s: 0 for s in SYMBOLS}
            for idx, o in enumerate(orders):
                if idx >= MAX_ORDERS:
                    self.rejected += 1
                    continue
                sym = o["symbol"]
                if o["side"] == "buy":
                    amt = o["notional_quote_units"]
                    cash_left = self.cash - buys
                    held = value(self.qty[sym], closes[sym], sym)
                    if amt == 0 or amt < MIN_NOTIONAL or amt > cash_left:
                        self.rejected += 1
                        continue
                    if sym not in open_syms and len(open_syms) >= MAX_POSITIONS:
                        self.rejected += 1
                        continue
                    if (held + bought[sym] + amt) * BPS > MAX_WEIGHT_BPS * eq:
                        self.rejected += 1
                        continue
                    buys += amt
                    bought[sym] += amt
                    open_syms.add(sym)
                    pending.append({**o, "close": closes[sym]})
                else:
                    amt = o["qty"]
                    avail = self.qty[sym] - sold[sym]
                    if amt == 0 or amt > avail:
                        self.rejected += 1
                        continue
                    if amt != avail and value(amt, closes[sym], sym) < MIN_NOTIONAL:
                        self.rejected += 1
                        continue
                    sold[sym] += amt
                    pending.append({**o, "close": closes[sym]})
        # flatten at last close vs c_depth
        gi = self.end - 1
        for sym in SYMBOLS:
            if self.qty[sym]:
                bar = BARS[sym][gi]
                price, gross, fee, proceeds, _ = sell_fill(
                    self.qty[sym], bar["c"], bar["c_depth"], sym
                )
                self.cash += proceeds
                self.fees += fee
                self.qty[sym] = 0
        pnl = self.cash - CAPITAL
        return {
            "pnl_usdc": pnl / 1e6,
            "return": pnl / CAPITAL,
            "max_dd": self.max_dd,
            "trades": self.trades,
            "fees_usdc": self.fees / 1e6,
            "rejected": self.rejected,
            "final_equity_usdc": self.cash / 1e6,
        }


def buy_and_hold(start, end):
    """Equal-weight buy-and-hold on the same window, via the same replay."""
    def decide(state):
        if state["seq"] != 0:
            return []
        n = len(SYMBOLS)
        even = state["cash"] // n
        room = MAX_WEIGHT_BPS * state["equity"] // BPS
        amt = min(even, room)
        return [
            {"side": "buy", "symbol": s, "notional_quote_units": amt,
             "max_slippage_bps": 10000}
            for s in SYMBOLS
        ]
    return Replay(start, end, decide).run()


if __name__ == "__main__":
    print("bars:", N_BARS)
    bh = buy_and_hold(0, N_BARS)
    print("B&H full 136:", {k: (round(v, 4) if isinstance(v, float) else v) for k, v in bh.items()})
    bh72 = buy_and_hold(0, 72)
    print("B&H first 72:", {k: (round(v, 4) if isinstance(v, float) else v) for k, v in bh72.items()})
