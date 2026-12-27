# MomentumTrade Bot

A small-cap momentum trading bot for US stocks. It runs on your own Windows PC, trades an
[Alpaca](https://alpaca.markets) **paper** account, and has a live dashboard in the browser.

> ### Disclaimer
>
> - **Still being tested, and not profitable so far.** The strategies were backtested, and none showed a proven edge
>   after realistic costs. All results, including the bad ones, are in [docs/RESULTS.md](docs/RESULTS.md).
> - **The bot is a helper, not a money maker.** It only follows the rules it is given, so you don't have to stare at
>   charts all day. If the rules lose money, the bot loses money too.
> - **What happens depends on you:** the rules and settings you choose, and the market.
> - **Paper trading only.** It was built for a practice account. If you change it to trade real money, that is your
>   own decision and risk.
> - **This is not financial advice.** The software comes with no warranty (see [LICENSE](LICENSE.md)).

![The dashboard's Performance page, showing 35 paper trades with a net result of -$44.96](docs/images/dashboard.png)

*Real paper trading results up to 24 December 2026: 35 trades, down $44.96 from a $1,000 start.*

## What it does

- Scans the top 50 gainers plus your own watchlist about every 20 seconds during the US session
- Looks for pullback patterns on 1-minute bars (see [the dip strategy](docs/DIP_STRATEGY.md))
- Filters by price, spread, volume, company news, and SEC filings such as offerings or delistings
- Places paper bracket orders: every trade has a stop and a target from the start
- Runs other strategies in "shadow" mode, which logs what they would have done without placing orders
- Can label news with an AI model (Groq, NVIDIA, Gemini, or a local Ollama model)
- Includes a backtester that uses the same rules as the live bot

## Test results

![Bar chart of the average result per trade for 12 strategy tests: 11 lost, and one was about break-even](docs/images/results.png)

All tests and what I learned: [docs/RESULTS.md](docs/RESULTS.md).

## Safety limits

| Limit | Default |
|---|---|
| Max loss per trade | $10 |
| Max position | $500 |
| Daily loss limit | $30 |
| Open positions | 1 |
| Kill switch | 3 losses in a row, or -5% in a week |

The bot only talks to Alpaca's paper address. The dashboard only listens on `127.0.0.1`, so other computers cannot
reach it. Do not expose it to the internet: it has no login.

## Setup (Windows)

1. Install [uv](https://docs.astral.sh/uv/). It installs Python and the packages for you.
2. Create a free Alpaca account and make **paper** API keys.
3. Save the keys as environment variables, then open a new terminal:

   ```powershell
   [Environment]::SetEnvironmentVariable("ALPACA_API_KEY", "your_paper_key", "User")
   [Environment]::SetEnvironmentVariable("ALPACA_SECRET_KEY", "your_paper_secret", "User")
   ```

4. Double-click `run_bot.bat`. The dashboard opens at http://127.0.0.1:8000.

**The bot places paper orders as soon as it finds a setup.** To only watch, set `DRY_RUN = True` in `settings.py`.

Never put API keys in a file in this folder.

### Optional

- **Moomoo OpenD** for faster market data. `run_bot.bat` starts it if it is installed. Without it, the bot uses Alpaca.
- **AI news labels:** set `GROQ_API_KEY`, `NVIDIA_API_KEY` or `GEMINI_API_KEY`. The `dipai` strategy needs one of them.
- **Your own watchlist:** add symbols on the dashboard, or one per line in `manual_watchlist.txt`.
- **Start by itself on weekdays:** run `install_autostart.bat`. The times are for Malaysia (UTC+8); change them for
  your time zone. `remove_autostart.bat` undoes it.

## Backtest

Double-click `run_backtest.bat`, or run for example the last 60 days of `dip` with 0.5% slippage:

```powershell
$env:BT_SET="MIN_GAIN_PCT=10;REQUIRE_NEWS=1"; $env:BT_SLIP="0.5"; $env:BT_HONEST="1"
uv run --python 3.12 --with requests --with yfinance --with tzdata backtest_momentum.py 60 dip
```

The first run downloads a lot of data and can take an hour or more. Later runs use the cache.

## Files

| File | What it is |
|---|---|
| `momentum_bot.py` | The bot: data, orders, shadow mode, web server |
| `strategies.py` | All trading rules, with no network code |
| `settings.py` | Every setting |
| `dashboard.html` | The dashboard |
| `data_moomoo.py` | Optional Moomoo market data (quotes only) |
| `sceptic.py` | AI news labels |
| `backtest_momentum.py` | The backtester |
| `make_report.py` | Excel report of your trades |
| `morning_brief.py` | One-page summary before the open |
| `research/` | One-off studies. None of them trade. Some need the output of an earlier run. |
| `docs/` | Strategy rules and test results |

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md). You may use, change and share this project for noncommercial purposes.
**Selling it or using it commercially is not allowed** without my permission. No warranty.

This makes the project "source available", not open source. The license text is what counts; this is only a summary.
