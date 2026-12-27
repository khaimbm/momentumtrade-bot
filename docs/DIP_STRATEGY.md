# The dip strategy

Paper trading only. This is a research bot, not financial advice. The rules below are the ones in the code
(`strategies.py`, `find_dip`) as of 2026-11-11.

## Idea

A small cap surges. After the surge high, it gives back part of the move. The bot buys the first break above the
last bar's high once the pullback has given back 30-62% of the surge, while the pullback low is still fresh.
The entry is lower than a breakout entry, and the stop sits just under the pullback low.

## Rules

1. **Surge:** inside the last `SURGE_BARS` (10) one-minute bars, the stock's rise from the leg low to the surge high
   is at least `MIN_SURGE_PCT` (4%).
2. **Pullback length:** the pullback lasts 2 to `DIP_MAX_BARS` (8) bars after the surge high. Fewer than 2 bars
   means the dip has not started. More than 8 means the pullback is too long.
3. **Depth:** the pullback gives back between `DIP_MIN_RETRACE` (30%) and `DIP_MAX_RETRACE` (62%) of the surge.
   Retrace = (surge high − pullback low) / (surge high − leg low).
4. **Fresh low:** the pullback low must be in the last 3 bars, so the bounce starts from a recent low.
5. **Trigger:** buy at the high of the last bar + `BREAK_BUFFER` ($0.01). Skip if the price is already more than
   `MAX_CHASE_PCT` (1%) above the trigger.
6. **Volume dry-up:** the pullback's volume must be lighter than the surge's (`_dryup`). Required (`REQUIRE_VOLUME_DRYUP` = True).
7. **Stock filters** (general, not dip-specific): price $2-$20, up from the previous close (`MIN_GAIN_PCT` 0),
   relative volume at least `MIN_RVOL` (1.0), spread at most 5%.
8. **News and SEC:** a company headline is required for real paper orders (`REQUIRE_NEWS_LIVE`). Offering,
   bankruptcy, delisting or dilution headlines skip the stock. SEC filings in the last few days are checked.

## Stop and exits

- **Stop:** the pullback low − `STOP_BUFFER` ($0.02), rounded down to the cent. The stop must be at least
  `MIN_STOP_PCT` (1.5%) below the entry. A stop further than `MAX_STOP_PCT` (10%) away is skipped.
- **Size:** shares = `MAX_LOSS_PER_TRADE` ($10) ÷ risk per share, capped at `MAX_POSITION_USD` ($500).
- **Target:** 2R (`TARGET_R`) for a single position. Break-even at +1R (`BREAKEVEN_AT_R`).
- **Time:** no new entries after 13:00 ET (`ENTRY_UNTIL_MIN` 210). Flat by 15:55.
- **Halts:** stocks that look halted or just resumed are skipped (`SKIP_HALTED`).

## Limits

- One position at a time (`MAX_OPEN` 1). One try per stock per day (`MAX_TRIES_PER_SYMBOL` 1).
- Daily loss limit $30, daily profit goal $60. Weekly kill switch: no new entries when this week's closed trades are down 5% of equity (`WEEK_LOSS_LIMIT_PCT`). Three losses in a row stop trading (see `settings.py`).

## Evidence so far

- Dip is the dashboard's default strategy, but **no edge is proven**. Full-market SIP backtests on three 90-day
  windows: to 2026-11-06 +$2 (0.00R), to 2026-07-01 +$32 (+0.03R), and fresh Oct 2025 - Feb 2026 −$372 (−0.37R, 103 trades).
- Judge the forward paper results on dip's own trades only, aiming for about 100.
- Every tested strategy and its numbers: [RESULTS.md](RESULTS.md).

## Where it lives

- Rules: `strategies.py` (`find_dip`, `_surge_pullback`, `_setup`)
- Settings: `settings.py` (`DIP_MIN_RETRACE`, `DIP_MAX_RETRACE`, `DIP_MAX_BARS`, `MIN_SURGE_PCT`, `STOP_BUFFER`, ...)
- Backtest: `uv run --python 3.12 --with requests --with yfinance --with tzdata backtest_momentum.py 60 dip`
