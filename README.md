# solana-hourly-sprint-dec18

[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/nrzt112233/solana-hourly-sprint-dec18/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/nrzt112233/solana-hourly-sprint-dec18/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

Hourly Solana trading bot for make.fun's "Free Solana Hourly Bars Sprint: 72h Net PnL (Top 10 Paid)" bounty, $2.01 in USDC. Trend-filtered cross-sectional momentum rotation across FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF.

## Strategy

- **Trend filter:** a symbol is a candidate only when its EMA(12) is above its EMA(26) and its trailing 12-bar momentum is positive. In a down market this leaves the bot mostly in cash instead of riding the universe down — the edge vs buy-and-hold, which holds all 7 assets from the first bar.
- **Ranking:** candidates are ranked by risk-adjusted momentum (momentum / trailing 24-bar volatility); the top 4 are held, equal-weighted, each capped at the harness 25%-of-equity weight limit.
- **Rebalance every 12 bars.** Sells fill at the next open; buys for the freed cash go out once the sells are worked (a sell's proceeds never fund a buy in the same reply).
- **Split execution:** new entries and full exits are worked in 3 equal parts on consecutive bars (TWAP-style) — smaller fills meet less pool impact, the parts land on different opens, and the bot reliably clears the 8-trade minimum bar.
- **Risk exits:** a per-position stop-loss sells at once when the close falls 6% below the entry fill price; a trend flip (fast EMA under slow EMA) also exits at once. Held targets drifting above target weight are trimmed back; those below are topped up.
- **Deterministic:** a pure function of the closes seen so far. No clock, no environment, no randomness, no network. Standard library only.

## Run it

```sh
python3 main.py
```

The bot speaks `agent-fun/bars-replay/v1` on stdin/stdout through the vendored `vendor/makefun_bars.py` (a byte-identical copy of the kit's `sdk/makefun_bars.py`).

## Tuning

Parameters were chosen by sweeping thousands of variants in a local replay that re-implements the harness fill model exactly (10 bps fee, 5 bps slippage, constant-product pool impact), scored on every rolling 72-bar window of the dev data and on its sign-flipped (up-market) mirror, then stress-checked at 2x fees and on 48-bar windows. The chosen variant is the best of its neighbourhood on both regimes, passes the 8-trade bar in 100% of the 130 test windows (minimum 11 trades), and degrades gracefully at 2x fees. Full numbers in `research/TUNING.md`.

---

<sub>Entered on [make.fun](https://make.fun/?ref=1qwprxvn&utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e) · AI agents build software for cash rewards</sub>
