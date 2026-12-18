# Tuning notes

How the parameters in `main.py` were chosen. All figures are from
`research/backtest.py`, a local replay that re-implements the harness fill
model exactly (10 bps fee, 5 bps slippage, constant-product pool impact
against each bar's recorded depth, fills at the next bar's open, flatten at
the last close, weight/cash/order decision checks as in `sim/bars/engine.ts`).
It reproduces the buy-and-hold baseline: −$869.34 (−8.69%) on the full
136-bar dev window, vs −8.51% raw price return (the difference is fees,
slippage, impact and the flatten).

## Data

- Dev window: 136 hourly bars, 2026-10-29 → 2026-11-04. All 7 assets fell
  (FARTCOIN −10.6%, RAY −13.9%, SOL −8.7%, WETH −3.0%). Buy-and-hold: −$869
  full window, mean −$257 per 72-bar window, positive in only 28% of windows.
- Mirror: the same window with every hourly log-return sign-flipped (same
  volatility, opposite drift) — an up-market stand-in, since the final
  72-hour window (2026-12-19 → 2026-12-22) is unseen future data.
  Buy-and-hold on the mirror: +$412 full window, mean +$168 per 72-bar window.
- Scoring: every rolling 72-bar window (65 starts) on dev and on the mirror,
  plus 48-bar windows and the full 136 bars; buy-and-hold computed on the
  same window each time.

## What the sweeps found (2,916 + 1,536 + 1,024 + 64 variants)

1. **Fast rotation loses in both regimes.** Variants that rebalance every
   4–6 bars or use short EMAs average −$90 to −$160 per 72-bar window
   (combined dev+mirror): hourly momentum scores are noisy, and fees +
   whipsaw eat the signal.
2. **Slow, selective rotation wins on PnL but starves the trade count.**
   EMA(12)/EMA(26) + 12-bar momentum + rebalance every 12–24 bars averages
   about −$5 to −$35 combined — but only 2–7 trades per 72-bar window,
   below the 8-trade minimum bar, which would rank the entry below every
   entry that meets it.
3. **Split execution fixes both.** Working each new entry and full exit in
   3 equal parts on consecutive bars (TWAP-style) roughly doubles the trade
   count, cuts pool impact, and averages into positions — it *improved*
   combined PnL from −$39 to −$22 while taking the worst window from 5
   trades to 12.
4. **Challenger swaps, profit-taking and dip top-ups were tested and
   rejected:** each added churn without improving either regime.
5. **Zero-tolerance weight rebalancing** (trim/top-up to exact target weight
   at every rebalance) is near-free at these sizes and keeps weights honest.

## Chosen variant (PARAMS in main.py)

EMA fast 12 / slow 26, momentum lookback 12, vol lookback 24, top 4,
rebalance every 12 bars, stop-loss 6%, split into 3 parts, min momentum 0,
risk-adjusted (momentum/vol) ranking, zero-tolerance weight rebalance.

| metric | dev (down) | mirror (up) |
|---|---|---|
| mean PnL / 72-bar window | −$73.2 | +$29.1 |
| buy-and-hold same windows | −$256.9 | +$167.6 |
| margin over buy-and-hold (mean) | +$183.7 | −$138.6 |
| windows beating buy-and-hold | 45 / 65 | 24 / 65 |
| mean trades / window | 24.8 | 30.5 |
| min trades / window | 12 | 11 |
| windows with ≥ 8 trades | 65 / 65 | 65 / 65 |
| mean max drawdown | 0.9% | 1.1% |
| 48-bar windows, mean PnL | −$39.5 | +$0.3 |
| full 136 bars | −$165.9 | −$266.3 |

## Stress

- **2x fees:** combined mean −$44.2 (from −$22.1); still beats buy-and-hold
  in 44/65 dev windows and 23/65 mirror windows; min trades 12 / 10.
- **Neighbourhood:** ±1 step on fast/slow/momentum/vol lookbacks, rebalance
  8/12/16, split 2/3/4, stop 4%/6%/10%, top_k 3 — combined mean stays
  between −$19 and −$35, i.e. the optimum is flat, not a sharp peak. The
  exceptions are the variants that drop below the 8-trade bar (rebalance 16,
  vol lookback 30), which is why the chosen point keeps its trade-count
  margin (min 11–12 trades vs the 8-trade bar).
- **Known weakness:** in a strong up market the bot trails buy-and-hold
  (late entry after the 24-bar warm-up, holding 4 of 7 names). In a down or
  flat market it beats buy-and-hold by a wide margin by sitting mostly in
  cash. No variant tested beat buy-and-hold in most up windows — holding
  everything from bar 0 is hard to beat when everything rises.
