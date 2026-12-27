# Results: every strategy tested

Short version: **no strategy here has a proven edge.** These results are published so the failures are visible too.

R = the money risked on one trade. +1R means the trade won what it risked; -1R means a full stop.

## Intraday (1-minute bars, long only)

| Strategy | Trades | Win rate | Average |
|---|---|---|---|
| dip + news, no-hindsight stock picks, 0.5% slippage, 4 windows | 215 | 24% | -0.28R |
| dip + news, 90 days to 2026-11-06, 0.2% slippage | 99 | 38% | 0.00R |
| dip + news, fresh window Oct 2025 - Feb 2026 | 103 | 23% | -0.37R |
| dip + news, best window (60 days to 2025-02-10) | 77 | 47% | +0.28R |
| dip only after an earnings beat (locked test) | 21 | 5% | -0.77R |
| flag | 42 | - | -0.14R |
| ema pullback | 69 | - | -0.15R |
| VWAP reclaim | 21 | - | -0.39R |
| scalp | 43 | - | -0.19R |
| halt resume | 51 | 33% | -0.26R |
| opening range breakout, stocks in play | 400 | 41% | -0.15R |
| opening range breakout (locked test) | 424 | 4% | -1.15R |

`dipai` (a looser dip that only buys stocks whose news an AI model rates as a real catalyst) has **not** been
backtested. It only runs as a forward test on the paper account.

## Daily swing (about 3 years)

None of these beat simply holding SPY.

| Strategy | Trades | Win rate | Average per trade |
|---|---|---|---|
| RSI(2) | 32,232 | 61% | +0.05% |
| swing exhaustion fade | 2,681 | 41% | +0.34% |
| EMA 9/20 trend | 18,741 | 26% | +0.23% |
| earnings gap | 1,614 | 40% | -0.17% |
| 20 EMA pullback | 45,118 | 60% | -0.07R |
| breakout + retest | 23,582 | 32% | -0.33R |
| daily flag | 1,470 | 42% | +0.01R |
| overnight volume shock | 3,815 | 44% | -0.11% |
| gap-down bounce | 3,840 | 47% | -1.11% |

## What I learned

- **Slippage decides everything.** Moving stop fills from 0.2% to 0.5% worse takes dip from about -0.1R to -0.28R.
- **A high win rate is not profit.** The 20 EMA pullback wins 60% of the time and still loses.
- **Hindsight sneaks in through the stock list.** Picking stocks by full-day volume made every strategy look better
  than it was. `BT_HONEST=1` only uses what was known at that minute.
- **Partial-market (IEX) data flatters small caps.** Use full-market SIP data.
- **An AI news veto did not help.** It blocked too many winners and failed on unseen days.

## How to test a new idea

1. Try it on one window (`BT_END` picks the last day).
2. Write down the rule, the window and the pass mark **before** running it on days you have never looked at.
3. Pass mark used here: the whole 95% range above 0R, both halves positive, and still positive at 0.6% slippage.
4. Run the unseen window once. If it fails, it fails. Do not tune on it.
