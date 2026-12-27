"""
Settings for momentum_bot.py and backtest_momentum.py: edit these, then restart the bot.
The backtest can override any of them for one run: $env:BT_SET="NAME=value;NAME=value".
PAPER ONLY. Not financial advice.
"""
import os

# ---------------- Settings (edit these) ----------------
FEED = "iex"                  # "iex" is free but thin for small caps; "sip" needs a paid data plan
TOP_N = 50                    # how many top gainers to pull
MAX_CANDS = 12                # how many of them to examine in detail each cycle
MIN_PRICE, MAX_PRICE = 2.0, 20.0
MIN_GAIN_PCT = 0.0            # up at least this % from the previous close (was 10.0 until 2026-11-04; the top-gainer list
                              # itself is the filter now: on Nov 3 its 50th stock was up 23.9%, so this mostly frees watchlist picks)
MIN_RVOL = 1.0                # volume so far today / average FULL-day volume (1.0 = already a normal full day)
MAX_FLOAT_M = 0.0             # float under this many million shares (0 = no limit; was 20.0 until 2026-11-04)
REQUIRE_FLOAT = False         # True = skip stocks whose float is unknown. False since 2026-11-04: unknown floats did fine in
                              # the backtest and blocked 14 of its 84 trades; a KNOWN float above MAX_FLOAT_M is still skipped
REQUIRE_NEWS = False          # True = need a company headline in the last NEWS_HOURS. False since 2026-11-04 (user): no-news
                              # stocks may trade on volume + the top-gainer list; an offering / dilution headline still blocks
                              # Still False for shadow, pre-market and backtest, so no-news setups keep being logged.
REQUIRE_NEWS_LIVE = True      # REAL paper orders (dropdown strategy + halt) need a company headline. Added 2026-11-08 (user):
                              # Nov 4-6 no-news trades went 0 for 9 (6 shadow + EOSU, STEM, APPX real); news trades 9 of 17
NEWS_HOURS = 20
MAX_GAIN_PCT = 0.0            # BACKTEST/REPLAY ONLY (2026-11-09 test): skip a minute when the stock is up this % or more (0 = off)
DILUTION_WORDS = ("offering", "registered direct", "at-the-market", "atm ", "warrant", "shelf", "dilut", "reverse split")
FILTER_GENERIC_NEWS = True    # ignore market roundups ("Dow Surges...", "12 Stocks Moving In Pre-Market")
MAX_NEWS_SYMBOLS = 3          # ...and articles that tag more than this many tickers

STRATEGY = "dip"              # start-up default: dip, flag, vwap or ema (switch live on the dashboard)
WAIT_AFTER_OPEN_MIN = 3       # let the movers list settle after the open
ENTRY_UNTIL_MIN = 210         # stop opening trades this many minutes after the open (13:00 ET = 2 AM Malaysia; the backtest
                              # only ever tested entries until 11:00)
SURGE_BARS = 10               # look for the surge within the last N one-minute bars
MIN_SURGE_PCT = 4.0           # surge from low to high must be at least this %
MAX_PULLBACK_BARS = 4         # pullback lasts at most this many bars
MIN_PULLBACK_BARS = 2         # flag: a real pullback is at least this many bars
MAX_RETRACE = 0.6             # flag: pullback gives back at most this share of the surge (was 0.5 until 2026-11-05)
MAX_VWAP_EXT_PCT = 20.0       # flag: skip when the trigger is more than this % above VWAP (overextended)
DIP_MAX_BARS = 8              # dip: the pullback may last up to this many bars
DIP_MIN_RETRACE, DIP_MAX_RETRACE = 0.30, 0.62     # dip: buy only when it gave back 30-62% of the surge
DIP_STOP_MULT = 1.0           # (2026-11-15, BACKTEST TEST, keep 1.0 live) stop distance x this (1.5 = 50% wider stop, fewer shares)
DIP_CONFIRM = False           # (2026-11-15, BACKTEST TEST, keep False live) last bar must be green, close in its upper half, not the low bar
EMA_FAST, EMA_SLOW = 9, 20    # ema: the two moving averages (on 1-minute closes)
EMA_MIN_SEP_PCT = 0.5         # ema: EMA9 must be at least this % above EMA20 (a real trend, not tangled)
EMA_TOUCH_PCT = 0.4           # ema: the pullback low must come within this % of the EMA9 (or below it)
EMA_PULLBACK_BARS = 4         # ema: look for that touch in the last N bars
EMA_HOLD_PCT = 0.5            # ema: lows may poke at most this % under the EMA20
BREAK_BUFFER = 0.01           # buy this many dollars above the surge high
STOP_BUFFER = 0.02            # stop this many dollars below the pullback low
LIMIT_SLIPPAGE_PCT = 0.5      # entry limit price = trigger price + this %
STOP_SLIP_SIZE_PCT = 0.5      # real orders: size as if the stop fills this % worse, so a normal stop-out stays near
                              # MAX_LOSS_PER_TRADE (real stop fills Nov 4-12 averaged 0.5% worse, worst 1.5%: EOSU -$13.93)
ENTRY_TIMEOUT_SEC = 45        # cancel an unfilled entry after this long
REQUIRE_ABOVE_VWAP = True     # only buy while price is above the day's VWAP
REQUIRE_VOLUME_DRYUP = True   # pullback volume must be lighter than surge volume
DRYUP_RATIO = 1.0             # (2026-11-12, backtest sweep) dryup passes when avg pullback volume < DRYUP_RATIO x avg surge volume (1.0 = the old rule)
COMBO_DRYUP_RATIO = 0.4       # (2026-11-12) dip_combo, SHADOW ONLY: dry-up ratio tested in the sweep (rejected for live on the fresh window)
COMBO_BREAKEVEN_AT_R = 0.0    # (2026-11-12) dip_combo, SHADOW ONLY: no break-even stop (0 = off)
MAX_CHASE_PCT = 1.0           # skip if price is already this % above the trigger
CHECK_SPREAD = True           # skip if the bid/ask spread is too wide
MAX_SPREAD_PCT = 5.0          # ...wider than this % of the price (was 1.0 until 2026-11-04: the IEX quote shows only IEX's own
                              # thin book, so small caps look far wider than the real market; 1% blocked 51 of 84 backtest trades)
MAX_SPREAD_CENTS = 0          # ...or wider than this many cents (0 = off; was 4 until 2026-11-04). The backtest cannot test spreads
SPREAD_NEEDS_QUOTE = True     # no usable quote = no trade (it used to wave those through)
SKIP_HALTED = True            # stay out of stocks that are halted / just resumed from a halt / have halt or circuit-breaker news
HALT_GAP_MIN = 4              # "just resumed": a hole of at least this many minutes in the 1-minute bars...
HALT_GAP_MOVE_PCT = 5.0       # ...followed by a price jump of at least this %...
HALT_LOOKBACK_MIN = 30        # ...within the last this many minutes
MIN_STOP_PCT = 1.5            # the stop must be at least this % below the entry: a tiny stop is eaten by slippage and spread
MAX_CONSEC_LOSSES = 3         # kill switch: this many losing trades in a row (0 = off)...
KILL_COOLDOWN_DAYS = 1        # ...stops new entries for the rest of that day and this many more trading days
KILL_SCRATCH_USD = 1.0        # a closed trade within +/- this many $ is a scratch: it neither counts as a loss in the
                              # losing streak nor breaks one (2026-11-14: AVEX -$0.24 had helped trigger the switch)
WEEK_LOSS_LIMIT_PCT = 5.0     # kill switch: no new entries when this week's closed trades are down this % of equity (0 = off)
SEC_CHECK = True              # skip stocks whose SEC filings in the last SEC_DAYS show an offering, bankruptcy, delisting
SEC_DAYS = 5                  # notice, unreliable financials or an unregistered share sale (SEC EDGAR, free)
SEC_UA = os.environ.get("SEC_USER_AGENT", "MomentumTrade-bot/1.0")   # SEC asks for a name; set SEC_USER_AGENT to add yours
PREMARKET_SCAN = True         # before the open, pick the best pre-market gappers and add them to the watchlist (auto picks)
PM_START_MIN = 90             # start this many minutes before the open (9:00 PM Malaysia time in winter, 8:00 PM in summer)
PM_EVERY_MIN = 10             # re-scan this often until the open
PM_MIN_GAP_PCT = 10.0         # up at least this % from yesterday's close
PM_MIN_VOLUME = 50000         # pre-market shares traded so far (full-market SIP data, 15+ minutes old: allowed on the free plan)
PM_MIN_RVOL = 0.2             # ...and at least this share of a normal full day's volume (was 0.5 until 2026-11-04: on Nov 4 only
                              # 3 of 32 gappers in range passed 0.5x; RIOT, ARRY, AIOK, NVTS moved on millions of shares below it)
PM_PICKS = 5                  # auto picks added to the watchlist
PM_FEED = "sip"               # "iex" sees about 1% of pre-market volume, so the scan uses delayed SIP
PM_YAHOO = True               # refresh the best candidates' prices from Yahoo (current, not 15 min old); volume stays SIP
PM_REFRESH_TOP = 30           # how many candidates to refresh (one Yahoo request each)
PM_POOL_GAP_PCT = 5.0         # delayed gap needed to be refreshed, so stocks that only took off in the last 15 min are caught
SHADOW_PRE = True             # pre-market shadow: replays every strategy on the pre-market scan's candidates (no orders)
PRE_SHADOW_FILE = "shadow_pre.csv"
PRE_FROM, PRE_UNTIL, PRE_FLAT = "08:00", "09:15", "09:28"   # ET: entries from / until, flat by (before the 9:30 open)
PRE_MIN_RVOL = 0.5            # pre-market volume so far / average FULL-day volume (the regular 1x is rare before the open)
PRE_SLIP_PCT = 0.5            # pre-market spreads are wide: entry this % above the trigger, stops fill this % worse
SHADOW = True                 # shadow mode: log what EVERY strategy would have traded today (no orders) to shadow.csv
SHADOW_FILE = "shadow.csv"
MIRROR_FILE = "shadow_live.csv"   # (2026-11-14) every REAL entry is also replayed by the rule book as "<strategy>_live": same stock
                              # and minute as the real order, shadow fills and exits. For the report's real-vs-rules check only.
SCEPTIC_LABELS = True        # AI news labels (2026-11-14): LOG ONLY. Every real and shadow candidate with a company headline
                              # gets a news category from the AI (sceptic.py) in a background thread, written to sceptic.csv.
                              # Nothing in the bot reads the label: it never blocks, delays or resizes a trade.
                              # (2026-11-15) Chain: Groq first, then NVIDIA NIM, then Gemini when the one before fails.
                              # Keys only in env vars GROQ_API_KEY / NVIDIA_API_KEY / GEMINI_API_KEY; with none set, labels are off.
SCEPTIC_FILE = "sceptic.csv"
SCEPTIC_MAX_PER_DAY = 150     # at most this many AI calls per trading day (Groq free tier)
SHADOW_MAX_CANDS = 12         # shadow mode looks at this many top gainers per cycle
SHADOW_SLIP_PCT = 0.3         # shadow fills: entry this % above the trigger, stops fill this % worse

# moomoo OpenD market data (quotes only; orders stay on Alpaca paper). Design: moomoo_data_design.md
DATA_SOURCE = "moomoo"        # "moomoo" = 1-minute / daily bars, bid/ask and last price from OpenD (full market), with
                              # Alpaca as the automatic fallback for any call that fails. "alpaca" = the free IEX feed
DATA_COMPARE = True           # while DATA_SOURCE is "alpaca": also fetch Moomoo data for the same stocks and log both to
                              # DATA_COMPARE_FILE (bars, volume, close, spread), at most once per stock every 5 minutes
DATA_COMPARE_FILE = "data_compare.csv"
MOOMOO_HOST, MOOMOO_PORT = "127.0.0.1", 11111   # OpenD must be running and logged in (its own login, no key here)
MOOMOO_MAX_SYMBOLS = 45       # each stock uses 2 of the 100 subscriptions (1-minute + daily bars)

# halt: the user's rules for stocks about to halt (Doc1.docx, 2026-11-05). Runs beside the dashboard's strategy with paper orders.
# Exits are a normal stop + 2R target: Alpaca has no trailing stop limit, and the user said to use a normal TP in that case.
# dipai (2026-11-17, user's choice: REAL paper orders, NOT backtested): a looser dip that only buys stocks whose company
# news the AI labeller (sceptic.py chain) rated a real catalyst (real_catalyst = true). Runs beside the dashboard's
# strategy and shares its one-position slot, money limits, kill switch and entries count. Never selectable as the main one.
DIPAI_TRADE = True             # False = shadow record only (no orders)
DIPAI_MIN_PRICE, DIPAI_MAX_PRICE = 2.0, 50.0   # was 0.50 until 2026-11-19 (user): under-$2 dip lost (33 tr -0.15R, failed
                                                # unseen days); 1 cent = 0.5%+ of a sub-$2 price (KULR Nov 18 at $1.83, -1R)
DIPAI_MIN_RVOL = 0.5           # dip needs 1.0x a normal day's volume; dipai half that
DIPAI_MIN_SURGE_PCT = 3.0      # dip 4%
DIPAI_MAX_BARS = 10            # dip 8
DIPAI_MIN_RETRACE, DIPAI_MAX_RETRACE = 0.20, 0.75   # dip 0.30-0.62
DIPAI_FRESH_BARS = 3           # pullback low within the last N bars (dip 2)
DIPAI_DRYUP = False            # dip needs volume drying up; dipai does not
DIPAI_ABOVE_VWAP = False       # dip needs price above VWAP; dipai does not
DIPAI_MAX_CHASE_PCT = 1.5      # dip 1.0
DIPAI_MAX_CANDS = 25           # stocks checked per cycle (AI-rated first)
AI_PRIORITY = True             # (2026-11-17) stocks the AI rated a real catalyst are checked and bought FIRST; re-order only, nothing is blocked
HT_TRADE = False              # False = shadow only, no paper orders. False since 2026-11-08 (user will rework halt)
HT_HALT_LIST = True           # also check every stock on Nasdaq's public halt list today (all US exchanges), not only top gainers
HT_FLOAT_PER_CYCLE = 5        # new float lookups per cycle, so checking 50 gainers never stalls the main loop at the open
HT_GREEN_BARS = 4             # this many closed green 1-minute bars in a row ("more than 3")
HT_MAX_FLOAT_M = 20.0         # float must be known and under this many million shares
HT_MIN_RUN_PCT = 5.0          # the green run must have moved at least this % (how volatile)
HT_MIN_VOL_MULT = 1.5         # average volume in the run vs the 20 bars before it
EARN_NEWS_RE = r"earnings|results|quarter|Q[1-4]|revenue|guidance|EPS|outlook|fiscal"
                              # earn (BACKTEST ONLY, 2026-11-08): the company headline must match this (earnings catalyst)
EARN_UNTIL_MIN = 90           # earn: entries only in the first 90 minutes (09:33-11:00 ET), where every winner so far was
EARN_MIN_GAIN = 10.0          # earn: up at least 10% on the day
XV_ATR_LEN = 14              # xvwap (BACKTEST ONLY, 2026-11-08): EMA9 crosses above VWAP; ATR period (Wilder, like ta.atr)
XV_ATR_MULT = 2.0             # xvwap: stop this many ATRs below the entry
XV_TRAIL = False              # xvwap: True = ATR trailing stop and no target (like the TradingView script); False = our 2R target
DIP_TRAIL_R = 1.0             # dip_trail (BACKTEST ONLY, 2026-11-10): no profit target; trailing stop this many R (entry-to-stop distance) below the high
ABS_SENS = "Medium"           # absorb (BACKTEST ONLY, 2026-11-09): the script's sensitivity, "Low" / "Medium" / "High"
ABS_MIN_BARS = 30             # absorb: bars of today needed before the volume percentile is trusted
S312_TARGET_R = 1.5           # strat312 (BACKTEST ONLY, 2026-11-09): 5-min 3-1-2 breakout; target in R (script: 1.5)
S312_MIN_RVOL = 1.2           # strat312: signal bar volume vs the average of today's earlier 5-min bars (0 = off)
S312_MAX_RISK_ATR = 2.0       # strat312: skip if the stop is more than this many 5-min ATR14 away
HL_TARGET_R = 0.0             # hlbreak (BACKTEST ONLY, 2026-11-09): support, reversal, higher low, break; 0 = no target (script)
HL_EMA20_EXIT = True          # hlbreak: sell at the close of the first bar that closes under EMA20 (script default)
HL_MIN_VOL_X = 1.2            # hlbreak: signal bar volume vs its 20-bar average
HT_SNAP_PCT = 3.0             # after a first halt: the bar that closes back above VWAP must rise at least this %
HT_MAX_STOP_PCT = 8.0         # stop: low of the last bar, but never further than this % below the trigger
HT_GAP_PCT = 30.0             # size so a reopen this far through the stop still loses at most MAX_LOSS_PER_TRADE ($10 -> about $33)
# halt rework (2026-11-11, from Warrior Trading's halt article and the "dip and rip" video). Shadow only; HT_TRADE stays False.
HT_BAD_CODES = ("T12", "H10")  # Nasdaq halt codes never bought: T12 resumes far lower, H10 is an SEC suspension
HT_FLUSH_SHADOW = True        # halt_flush: shadow-only record of "buy the flush after the resume" (never orders)
HT_FLUSH_MIN_PCT = 3.0        # the flush must drop at least this % from the resume open
HT_FLUSH_HOLD_PCT = 0.5       # the flush must not close more than this % under the pre-halt high (the video's level)
HT_FLUSH_SLIP_PCT = 2.0       # ASSUMED reopen slippage for halt_flush shadow fills (the article warns of 10-20% on market fills; not measured)
HALT_LOG_FILE = "halt_log.csv"  # every new Nasdaq halt seen today: day, symbol, code, halt time, resume time

TARGET_R = 2.0                # target when the position is NOT split (SCALE_OUT off, or only 1 share)
BREAKEVEN_AT_R = 1.0          # single-leg positions only: at +1R move the stop to break-even (0 = off)
TARGET_FROM_FILL = True       # (2026-11-18) real orders: after a fill better than the limit, move each take-profit down by
                              # the same cents, so the target stays target-R from the REAL entry (rules/shadow already do this)
SCALE_OUT = False             # True = split every position into TP1 + trailing runner. Off by default: in the 30-day
                              # backtest one 2R target made roughly twice the profit of TP1 + trailing on every strategy
TP1_R, TP1_FRACTION = 1.0, 0.5    # sell this share of the position at +1R
TP2_R = 3.0                   # the runner's hard target in R (0 = no target, trailing stop only)
TRAIL_R = 1.0                 # after TP1 level is reached the runner's stop trails the high by this many R (0 = off)
RUNNER_CAP_R = 10.0           # when TP2_R is 0 the bracket still needs a far-away limit: this many R
HALT_PROFILE = True           # headline mentions a halt / circuit breaker: use the faster profile below (works even
                              # when SCALE_OUT is off; only a handful of halted stocks were in the backtest, so it is a guess)
HALT_TP1_R, HALT_TP1_FRACTION = 0.8, 0.6
HALT_TP2_R = 0.0              # 0 = no fixed target, the runner just trails
HALT_TRAIL_R = 0.75
MAX_LOSS_PER_TRADE = 10.0     # $ lost if the stop is hit (sets the share count)
MAX_POSITION_USD = 500.0      # biggest single position, in dollars
MIN_STOP_CENTS, MAX_STOP_PCT = 5, 10.0
DAILY_LOSS_LIMIT = 30.0       # stop trading for the day if the bot is down this much
DAILY_PROFIT_GOAL = 60.0      # stop trading for the day if the bot is up this much
MAX_ENTRIES_PER_DAY = 999     # 2026-11-09 user: no entry cap (was 4); the daily loss limit / profit goal stop the day instead
MAX_TRIES_PER_SYMBOL = 1      # v2 allowed 2; re-entries lost money in the backtest (an unfilled order does not count)
MAX_OPEN = 1                  # positions at once
MAX_HOLD_MIN = 60
FLAT_BEFORE_CLOSE_MIN = 5
POLL_SECONDS = 20
DRY_RUN = False               # True = log what it WOULD do, send no orders. False = real orders to the PAPER account
                              # (set False by the user 2026-11-01 for the paper forward test)
PORT = 8000
STATE_FILE = "momentum_state.json"
JOURNAL_FILE = "journal.csv"
START_EQUITY = 1000.0          # paper account size when the forward test began (dashboard equity curve only)
MANUAL_FILE = "manual_watchlist.txt"
# --------------------------------------------------------

# ---- orb_sip: BACKTEST ONLY (rebuilt 2026-11-14 from backup\2026-11-05_before_halt; the bot never sees it) ----
# Opening range breakout on "stocks in play" (Zarattini, Barbon & Aziz 2024). Ranked on FULL-market (SIP) first-5-minute
# volume this time (the 2026-11-04 IEX-ranked version failed; IEX and SIP top-20 shared only 41% of stocks).
ORB_MIN_PRICE = 5.0           # opening price above this
ORB_MIN_AVG_VOL = 1_000_000   # 14-day average daily volume (full market, SIP daily bars)
ORB_MIN_ATR = 0.50            # 14-day average true range in dollars
ORB_LOOKBACK_DAYS = 14
ORB_RANGE_MIN = 5             # opening range = the first 5 minutes
ORB_MIN_RVOL = 1.0            # first-5-minute volume / its 14-day average
ORB_TOP_N = 20                # only the top N by that relative volume are stocks in play
ORB_FEED = "sip"              # feed for the first-5-minute ranking (live it would need Moomoo's 9:35 volume)
ORB_STOP = "atr"              # "atr": stop ORB_ATR_STOP x ATR beyond the entry (paper); "range": the other side of the range
ORB_ATR_STOP = 0.10
ORB_MIN_STOP_PCT = 0.3        # orb_sip's own minimum stop distance (replaces MIN_STOP_PCT 1.5)
ORB_TARGET = "close"          # "close": no target, flat before the close (paper); "2r": 2R target
ORB_ENTRY_UNTIL = "11:00"     # ET, last entry
ORB_SHORTS = True             # also replay red ranges as shorts in the backtest (research only, never traded)
