"""
Backtest for momentum_bot.py. Replays the bot's own rules on past trading days.

Put this file in the SAME folder as momentum_bot.py, settings.py and strategies.py (it runs the bot's own rules
from strategies.py, so whatever you set in settings.py is what gets tested).

Run (PowerShell, paper keys are fine; they are only used to download history):
  $env:ALPACA_API_KEY="your_key_id"
  $env:ALPACA_SECRET_KEY="your_secret"
  uv run --python 3.12 --with requests backtest_momentum.py              # last 30 days, ALL strategies side by side
  uv run --python 3.12 --with requests backtest_momentum.py 60           # last 60 days, all strategies
  uv run --python 3.12 --with requests backtest_momentum.py 30 dip       # one strategy, full report
Strategies: dip, flag, ema, halt (vwap and scalp removed 2026-11-08)
Optional:  $env:BT_END="2026-06-30" (last test day; default yesterday in New York. For out-of-sample checks)
           $env:BT_FEED="iex"   (the old free IEX feed; the default is now full-market SIP, free for older data)
           $env:BT_SESSION="pre" (PRE-MARKET: entries 8:00-9:15 ET, flat by 9:28, on full-market SIP bars, which the free
                                 plan allows for history; slippage defaults to the bot's PRE_SLIP_PCT; see pre_window)
           $env:BT_FLOAT="1"    (also apply the float filter, using TODAY's float: see the warning below)
           $env:BT_TRIES="2"    (allow a second try per stock per day, like v2 did)
           $env:BT_GENERIC="0"  (count market-roundup headlines as news, like v2 did)
           $env:BT_SCALE="1"    (TP1 + trailing runner instead of the default single 2R target: compare the exits)
           $env:BT_HALT="0"     (no special profile for halted / circuit-breaker stocks)
           $env:BT_SLIP="0.6"   (percent slippage on entries and stops; the default 0.2 is kind to tight-stop strategies)
           $env:BT_SET="MIN_STOP_PCT=0;SEC_CHECK=0"
                                (override ANY setting from momentum_bot.py for this run only, separated by ;
                                 e.g. MIN_STOP_PCT=0;SEC_CHECK=0)

How it works, day by day:
  1. From daily bars of every US-listed stock, it finds stocks that gapped or ran 10%+ in your price range
     with heavy volume, then downloads their 1-minute bars and headlines.
  2. It replays each day minute by minute using only information available at that minute, applies the
     same pattern/VWAP/volume/news rules, simulates the bracket order (stop first when a bar touches both),
     the break-even stop, the time exit and the end-of-day close, then applies your daily limits.
  Downloads are cached in the bt_cache folder, so a second run is fast.

Read the warnings printed at the end. A backtest that looks good is not evidence of a working strategy.
Not financial advice.
"""
import os, sys, json, math, time, re, csv, random, hashlib, importlib.util, datetime as dt
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
DAYS = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 30
PRE = os.environ.get("BT_SESSION", "").lower() == "pre"
FEED = os.environ.get("BT_FEED", "sip")   # full-market SIP: free for history >= 15 min old, matches the live Moomoo bars
                                          # (default since 2026-11-09; was iex, which sees only 2-5% of small-cap volume)
USE_FLOAT = os.environ.get("BT_FLOAT") == "1"
SLIP = float(os.environ.get("BT_SLIP", "0.2"))   # % extra slippage on every entry and stop fill, on top of the bot's own buffers
EQUITY = float(os.environ.get("BT_EQUITY", "1000"))   # account size for the kill switch's weekly loss limit
LAST_DAY = ""
MIN_COVERAGE = 0.4      # skip a stock-day if fewer than 40% of the first 30 minutes have a 1-minute bar
MAX_CAND_PER_DAY = 30   # examine at most this many stocks per day (highest relative volume first)
MIN_DAY_VOL = 20000     # ignore stock-days with fewer shares than this on the feed
MAX_GAIN_PCT = 250.0    # ignore gains above this: usually a reverse split, not a real move
WHICH = (sys.argv[2] if len(sys.argv) > 2 else os.environ.get("BT_STRATEGY", "all")).lower()
CACHE_DIR = os.path.join(HERE, "bt_cache")

spec = importlib.util.spec_from_file_location("bot", os.path.join(HERE, "momentum_bot.py"))
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

if PRE and "BT_SLIP" not in os.environ:
    SLIP = bot.PRE_SLIP_PCT
if os.environ.get("BT_TRIES"):
    bot.set_setting("MAX_TRIES_PER_SYMBOL", int(os.environ["BT_TRIES"]))
if os.environ.get("BT_GENERIC") == "0":
    bot.set_setting("FILTER_GENERIC_NEWS", False)
if os.environ.get("BT_SCALE") in ("0", "1"):
    bot.set_setting("SCALE_OUT", os.environ["BT_SCALE"] == "1")
if os.environ.get("BT_HALT") == "0":
    bot.set_setting("HALT_PROFILE", False)
for item in filter(None, os.environ.get("BT_SET", "").split(";")):
    name, _, val = item.partition("=")
    name = name.strip()
    if not hasattr(bot, name) or not isinstance(getattr(bot, name), (bool, int, float, str)):
        sys.exit(f"BT_SET: '{name}' is not a plain setting in momentum_bot.py")
    cur = getattr(bot, name)
    bot.set_setting(name, (val.strip().lower() in ("1", "true", "yes")) if isinstance(cur, bool) else type(cur)(val.strip()))
    print(f"  setting override: {name} = {getattr(bot, name)}")
# HONEST SCAN (BT_HONEST=1, added 2026-11-14): pick stocks the way the live bot does, with no hindsight. The old
# pre-screen keeps the top 30 stock-days by FULL-DAY relative volume, i.e. it already knows which stocks ran. Honest
# mode downloads every stock-day that reached HONEST_MIN_GAIN% in the $ range (no cap) and, at each minute, lets a
# stock trade only if it is among the top BT_RANK (default MAX_CANDS = 12, as live) in-range gainers at that minute.
# The minute gain gate is raised to HONEST_MIN_GAIN too, which makes the rank exact (every stock that could outrank a
# 10%+ gainer is in the download). Not modelled: sub-$2 stocks crowding the live top-50 list, the manual watchlist.
HONEST = os.environ.get("BT_HONEST") == "1"
HONEST_MIN_GAIN = 10.0
RANK_TOP = int(os.environ.get("BT_RANK", bot.MAX_CANDS))
if HONEST and not PRE:
    if bot.MIN_GAIN_PCT < HONEST_MIN_GAIN:
        bot.set_setting("MIN_GAIN_PCT", HONEST_MIN_GAIN)
    MAX_CAND_PER_DAY = 10 ** 6
    print(f"  HONEST scan: every {HONEST_MIN_GAIN:g}%+ stock-day, top {RANK_TOP} in-range gainers at each minute")
if WHICH in bot.EXPERIMENTAL:                            # backtest-only strategies, e.g. xvwap
    bot.STRATEGIES[WHICH] = bot.EXPERIMENTAL[WHICH]
NAMES = list(bot.STRATEGIES) if WHICH == "all" else [WHICH]
if WHICH != "orb_sip" and any(n not in bot.STRATEGIES for n in NAMES):   # orb_sip has its own path (orb_main)
    sys.exit(f"Unknown strategy '{WHICH}'. Choose one of: all, " + ", ".join(bot.STRATEGIES))

BAD_NAME = re.compile(r"\b(warrants?|rights?|units?|preferred|notes?)\b", re.I)


def get(url, params=None):
    for attempt in range(6):
        r = requests.get(url, headers=bot.HDR, params=params, timeout=30)
        if r.status_code == 429:
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 403 and FEED != "iex":
            sys.exit(f"403: your Alpaca plan cannot use the '{FEED}' feed. Remove BT_FEED to use the free one.")
        if r.status_code >= 400:
            raise RuntimeError(f"{r.status_code} {r.text[:150]}")
        time.sleep(0.3)                      # stay under the free plan's 200 requests per minute
        return r.json()
    raise RuntimeError("rate limited for too long")


def cached(name, fn):
    os.makedirs(CACHE_DIR, exist_ok=True)
    p = os.path.join(CACHE_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    v = fn()
    with open(p, "w") as f:
        json.dump(v, f)
    return v


# ---------------- time helpers (no tz database needed on Windows) ----------------
def nth_sunday(y, m, n):
    first = dt.date(y, m, 1)
    return first + dt.timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def et_at(d, hhmm):
    h, m = map(int, hhmm.split(":"))
    off = -4 if nth_sunday(d.year, 3, 2) <= d < nth_sunday(d.year, 11, 1) else -5
    return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=dt.timezone(dt.timedelta(hours=off)))


def utc_str(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------- data ----------------
def universe(stocks_only=False):
    assets = cached("assets", lambda: get(f"{bot.TRADE}/assets", {"asset_class": "us_equity"}))
    syms = set()
    for a in assets:
        s = a.get("symbol", "")
        if a.get("exchange") not in (("NASDAQ", "NYSE", "AMEX") if PRE or stocks_only else ("NASDAQ", "NYSE", "AMEX", "ARCA", "BATS")):
            continue
        if not re.fullmatch(r"[A-Z]{1,5}", s) or BAD_NAME.search(a.get("name") or ""):
            continue                                        # also drops junk IDs like 0029900E0 and class shares like BRK.B
        syms.add(s)
    return sorted(syms)


def fetch_daily(syms, start, end, tf="1Day", feed=None):
    out, feed = {}, feed or FEED
    for k in range(0, len(syms), 100):
        batch = syms[k:k + 100]
        key = "%s_%s_%s_%s_%s" % ("daily" if tf == "1Day" else tf, start, end, feed, hashlib.md5(",".join(batch).encode()).hexdigest()[:10])

        def run(batch=batch):
            rows, tok, live = {}, None, list(batch)
            while live:
                p = {"symbols": ",".join(live), "timeframe": tf, "start": start, "end": end,
                     "limit": 10000, "adjustment": "raw", "feed": feed}
                if tok:
                    p["page_token"] = tok
                try:
                    j = get(f"{bot.DATA}/v2/stocks/bars", p)
                except RuntimeError as e:
                    bad = re.search(r"invalid symbol: ([^\"\s,}]+)", str(e))
                    if str(e).startswith("400") and bad and bad.group(1) in live and not tok:
                        live.remove(bad.group(1))           # Alpaca rejects the whole batch for one bad symbol
                        continue
                    raise
                for s, bs in (j.get("bars") or {}).items():
                    rows.setdefault(s, []).extend(bs)
                tok = j.get("next_page_token")
                if not tok:
                    break
            return rows
        out.update(cached(key, run))
        if (k // 100) % 10 == 0:
            print(f"  {tf} bars: {min(k + 100, len(syms))}/{len(syms)} symbols", flush=True)
    return out


def find_candidates(daily, test_days):
    by_day = {d: [] for d in test_days}
    for sym, bs in daily.items():
        for k in range(1, len(bs)):
            d = bs[k]["t"][:10]
            if d not in by_day:
                continue
            prev = bs[k - 1]["c"]
            prior = [b["v"] for b in bs[max(0, k - 30):k]]
            if prev <= 0 or len(prior) < 10 or sum(prior) == 0:
                continue
            avg, b = sum(prior) / len(prior), bs[k]
            up = (b["h"] / prev - 1) * 100
            if not (bot.MIN_GAIN_PCT <= up <= MAX_GAIN_PCT) or b["o"] / prev > 1 + MAX_GAIN_PCT / 100:
                continue
            if b["l"] > bot.MAX_PRICE or b["h"] < bot.MIN_PRICE:
                continue
            if b["v"] < (MIN_DAY_VOL if HONEST else max(MIN_DAY_VOL, bot.MIN_RVOL * avg)):   # honest: a quiet
                # gainer still holds a slot on the live list; the replay's minute volume gate still applies to entries
                continue
            by_day[d].append({"sym": sym, "prev": prev, "avg": avg, "rv": b["v"] / avg})
    for d in by_day:
        by_day[d] = sorted(by_day[d], key=lambda c: -c["rv"])[:MAX_CAND_PER_DAY]
    return by_day


PRE_SHORTLIST = 60      # pre-market: stock-days per day whose pre-market minute bars are downloaded


def find_pre_candidates(daily, test_days, infos):
    """Pre-market version of find_candidates. A loose daily shortlist (opened or traded 5%+ above the previous close
    on at least half a normal day's volume, top PRE_SHORTLIST by volume), then the real pre-market check on SIP
    1-minute bars from 4:00 to 9:00 ET: 10%+ above the previous close on real volume. A superset: replay_symbol
    re-checks every gate minute by minute. Small bias: a gapper that faded under +5% by the open is missed."""
    lo = min(bot.prof(n)["min_price"] for n in NAMES)
    hi = max(bot.prof(n)["max_price"] for n in NAMES)
    gain = min(bot.prof(n)["min_gain"] for n in NAMES)
    short = {d: [] for d in test_days}
    for sym, bs in daily.items():
        for k in range(1, len(bs)):
            d = bs[k]["t"][:10]
            if d not in short:
                continue
            prev = bs[k - 1]["c"]
            prior = [b["v"] for b in bs[max(0, k - 30):k]]
            if prev <= 0 or len(prior) < 10 or sum(prior) == 0:
                continue
            avg, b = sum(prior) / len(prior), bs[k]
            if max(b["o"], b["h"]) / prev < 1.05 or b["o"] / prev > 1 + MAX_GAIN_PCT / 100 or b["l"] > hi or b["h"] < lo:
                continue
            if b["v"] < max(MIN_DAY_VOL, 0.5 * avg):
                continue
            short[d].append({"sym": sym, "prev": prev, "avg": avg, "rv": b["v"] / avg})
    total = sum(min(len(v), PRE_SHORTLIST) for v in short.values())
    print(f"{total} stock-days on the daily shortlist. Downloading their pre-market minute bars (about {total * 0.5 / 60:.0f} minutes the first time)...")
    by_day, done = {}, 0
    for d, lst in short.items():
        w, keep = bot.pre_window(infos[d]["open"]), []
        for c in sorted(lst, key=lambda c: -c["rv"])[:PRE_SHORTLIST]:
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{total}", flush=True)
            try:
                bars = [b for b in minute_bars(c["sym"], infos[d]) if bot.parse(b["t"]) < w["to"].replace(minute=0)]
            except RuntimeError:
                continue
            if not bars:
                continue
            h, v = max(b["h"] for b in bars), sum(b["v"] for b in bars)
            if gain <= (h / c["prev"] - 1) * 100 <= MAX_GAIN_PCT and v >= max(MIN_DAY_VOL, 0.6 * bot.PRE_MIN_RVOL * c["avg"]):
                keep.append(dict(c, rv=v / c["avg"]))
        by_day[d] = sorted(keep, key=lambda c: -c["rv"])[:MAX_CAND_PER_DAY]
    return by_day


def minute_bars(sym, info):
    start, end = (bot.pre_window(info["open"])["open"], info["open"]) if PRE else (info["open"], info["close"])

    def run():
        j = get(f"{bot.DATA}/v2/stocks/{sym}/bars", {"timeframe": "1Min", "start": utc_str(start),
                "end": utc_str(end), "limit": 1000, "adjustment": "raw", "feed": FEED})
        return j.get("bars") or []
    return cached(f"min{'pre' if PRE else ''}_{sym}_{info['date']}_{FEED}", run)


def news_for(sym, info):
    def run():
        t0 = bot.pre_window(info["open"])["open"] if PRE else info["open"]
        start = utc_str(t0 - dt.timedelta(hours=bot.NEWS_HOURS))
        j = get(f"{bot.DATA}/v1beta1/news", {"symbols": sym, "start": start, "end": utc_str(info["open"] if PRE else info["close"]),
                                             "limit": 50, "sort": "desc"})
        return [{"t": n["created_at"], "h": n["headline"], "n": len(n.get("symbols") or [])} for n in (j.get("news") or [])]
    return cached(f"news{'pre' if PRE else '2'}_{sym}_{info['date']}", run)


def sec_for(sym, last_day):
    """The company's SEC filings as listed on (or after) last_day; bot.sec_flags only uses those public at the time."""
    return cached(f"sec_{sym}_{last_day}", lambda: [list(f) for f in bot.sec_filings(sym)])


# ---------------- simulation (the replay itself lives in momentum_bot.py, shared with the pre-market shadow) ----------------
def simulate(cand, info, bars, news, seen, strategy):
    if PRE:
        win = bot.pre_window(info["open"])
    else:
        win = {"open": info["open"], "from": info["open"] + dt.timedelta(minutes=bot.WAIT_AFTER_OPEN_MIN),
               "to": info["open"] + dt.timedelta(minutes=bot.ENTRY_UNTIL_MIN),
               "flat": info["close"] - dt.timedelta(minutes=bot.FLAT_BEFORE_CLOSE_MIN), "rvol": None}
    label_fn = (lambda now, gain: news_label(cand, info, now, gain)) if bot.prof(strategy).get("news_label") else None
    rank_fn = cand.get("rank_fn")
    return bot.replay_symbol(cand, bars, news, strategy, win, SLIP, lambda: sec_for(cand["sym"], LAST_DAY), seen,
                             label_fn=label_fn, rank_fn=rank_fn)


class DayRanker:
    """Honest scan: where a stock stood among the day's in-range gainers at a given minute, using only bars that
    had completed by then (the same 'bar i done at ts+1 min' rule as the replay)."""
    def __init__(self, day_stocks):
        import bisect
        self.bisect = bisect
        self.rows = []                                       # (sym, prev, [bar end epoch], [close])
        for c, bars in day_stocks:
            if bars:
                self.rows.append((c["sym"], c["prev"], [bot.parse(b["t"]).timestamp() + 60 for b in bars],
                                  [b["c"] for b in bars]))

    def rank(self, sym, now, gain):
        """1 + the number of OTHER stocks in the price range that are further up than `gain` at `now`."""
        t, ahead = now.timestamp(), 0
        for s, prev, ends, closes in self.rows:
            if s == sym:
                continue
            k = self.bisect.bisect_right(ends, t) - 1
            if k < 0:
                continue
            px = closes[k]
            if bot.MIN_PRICE <= px <= bot.MAX_PRICE and (px / prev - 1) * 100 > gain:
                ahead += 1
        return ahead + 1

    def fn(self, sym):
        return lambda now, gain: self.rank(sym, now, gain) <= RANK_TOP


def ever_ranked(c, bars, info, ranker):
    """Honest scan: True if the stock was ever a top-RANK_TOP in-range gainer (and over the gain gate) inside the
    entry window. Stocks that never were are skipped before their news is downloaded."""
    lo = info["open"] + dt.timedelta(minutes=bot.WAIT_AFTER_OPEN_MIN)
    hi = info["open"] + dt.timedelta(minutes=bot.ENTRY_UNTIL_MIN)
    for b in bars:
        now = bot.parse(b["t"]) + dt.timedelta(minutes=1)
        if now < lo:
            continue
        if now > hi:
            break
        gain = (b["c"] / c["prev"] - 1) * 100
        if bot.MIN_PRICE <= b["c"] <= bot.MAX_PRICE and gain >= bot.MIN_GAIN_PCT and ranker.rank(c["sym"], now, gain) <= RANK_TOP:
            return True
    return False


# ---------------- AI news label (only for backtest-only strategies with "news_label", e.g. dipbeat) ----------------
LABEL_FILE = os.path.join(HERE, "reports", "earnbeat_bt", "labels.json")
_LAB = {"labels": None, "names": None, "sceptic": None}


def news_full(sym, info):
    """The day's headlines WITH summaries (news_for keeps headlines only; the AI prompt was built on both)."""
    def run():
        out, tok = [], None
        for _ in range(4):
            p = {"symbols": sym, "start": utc_str(info["open"] - dt.timedelta(hours=bot.NEWS_HOURS)),
                 "end": utc_str(info["close"]), "limit": 50, "sort": "desc"}
            if tok:
                p["page_token"] = tok
            j = get(f"{bot.DATA}/v1beta1/news", p)
            out += [{"t": n["created_at"], "h": n["headline"], "summary": n.get("summary") or "",
                     "n": len(n.get("symbols") or [])} for n in (j.get("news") or [])]
            tok = j.get("next_page_token")
            if not tok:
                break
        return out
    return cached(f"newsS_{sym}_{info['date']}", run)


def news_label(cand, info, now, gain):
    """The AI's news category for this stock at `now`, from the company headlines of the last NEWS_HOURS only
    (same rules and message as sceptic_bt.py: roundups dropped, names and ticker hidden). One label per stock-day
    and headline set, saved in labels.json, so a rerun (e.g. at another slippage) uses the same labels and a run
    stopped by a rate limit continues where it stopped. An AI error stops the run: it is never counted as a label."""
    L = _LAB
    if L["sceptic"] is None:
        import sceptic
        if sceptic.PROVIDER != "groq" or sceptic.MODEL != "openai/gpt-oss-120b":
            sys.exit("This strategy needs the locked AI: set $env:SCEPTIC_PROVIDER='groq' (model openai/gpt-oss-120b).")
        L["sceptic"] = sceptic
        L["names"] = {a["symbol"]: a.get("name", "") for a in cached("assets", lambda: [])}
        os.makedirs(os.path.dirname(LABEL_FILE), exist_ok=True)
        L["labels"] = json.load(open(LABEL_FILE, encoding="utf-8")) if os.path.exists(LABEL_FILE) else {}
    sc, sym = L["sceptic"], cand["sym"]
    words, heads, raw = sc.name_words(L["names"].get(sym, "")), [], []
    for n in sorted(news_full(sym, info), key=lambda x: bot.parse(x["t"]), reverse=True):
        t = bot.parse(n["t"])
        if t > now or now - t > dt.timedelta(hours=bot.NEWS_HOURS):
            continue
        if bot.GENERIC_NEWS.search(n["h"]) or n["n"] > bot.MAX_NEWS_SYMBOLS:
            continue
        raw.append(n["t"] + n["h"])
        heads.append({"age_h": round((now - t).total_seconds() / 3600, 1), "h": sc.hide_names(n["h"], sym, words),
                      "summary": sc.hide_names(n["summary"], sym, words)})
    key = f"{sym}|{info['date']}|{hashlib.sha1('|'.join(raw).encode('utf-8')).hexdigest()[:12]}"
    if key not in L["labels"]:
        if not heads:
            g = {"category": "unclear", "reason": "no headline found"}
        else:
            msg = sc.build_message(heads, gain)
            for attempt in range(2):
                g = sc.grade(msg)
                if g["ok"]:
                    break
                time.sleep(30)
            else:
                sys.exit(f"\nAI label failed for {sym} {info['date']}: {g['reason']}\nNothing is lost: the labels so far "
                         f"are saved in {LABEL_FILE}. Run the same command again later to continue.")
        L["labels"][key] = {"category": g["category"], "reason": g.get("reason", ""), "gain": gain,
                            "at": now.isoformat(), "headline": heads[0]["h"] if heads else ""}
        with open(LABEL_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(L["labels"], f, indent=0)
        os.replace(LABEL_FILE + ".tmp", LABEL_FILE)
        print(f"  AI label {len(L['labels'])}: {sym} {info['date']} {g['category']}", flush=True)
    return L["labels"][key]["category"]


def apply_limits(day_trades, ks):
    return bot.replay_limits(day_trades, ks, EQUITY)


# ---------------- report ----------------
def summarize(trades):
    n = len(trades)
    if not n:
        return None
    pnls, rs = [t["pnl"] for t in trades], [t["r"] for t in trades]
    w, l = [p for p in pnls if p > 0], [p for p in pnls if p <= 0]
    eq = peak = dd = 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    rnd = random.Random(1)
    boots = sorted(sum(rnd.choice(rs) for _ in rs) / n for _ in range(4000))
    return {"n": n, "wins": len(w), "pnl": sum(pnls), "dd": dd, "avg_win": sum(w) / len(w) if w else 0,
            "avg_loss": sum(l) / len(l) if l else 0, "avg_r": sum(rs) / n, "lo": boots[100], "hi": boots[3899],
            "pf": (sum(w) / -sum(l)) if l and sum(l) < 0 else float("inf"), "pnls": pnls}


def write_csv(trades):
    with open(os.path.join(HERE, "backtest_trades.csv"), "w", newline="", encoding="utf-8") as f:
        cols = ["strategy", "pattern", "plan", "date", "symbol", "entry_ts", "exit_ts", "entry", "stop", "target", "exit", "qty", "pnl", "r",
                "reason", "headline"]
        wr = csv.DictWriter(f, fieldnames=cols)
        wr.writeheader()
        for t in sorted(trades, key=lambda t: (t["strategy"], t["entry_ts"])):
            wr.writerow({k: t[k] for k in cols})


def warnings_block():
    print("\nHOW TO READ THIS, AND WHY IT FLATTERS THE STRATEGY:")
    print(" - Under about 100 trades per strategy the result is mostly luck: if the resampling range crosses 0R there is no proof.")
    print(" - Comparing 5 strategies on the same 30 days and picking the winner is itself a form of overfitting. Treat the best one")
    print("   as a candidate for the forward (paper) test, not as proven.")
    print(" - Survivorship: delisted stocks may be missing, and small caps that later collapsed are the ones that would have hurt.")
    print(" - Fills are assumed at the trigger price plus a small slippage. Real low-float stocks gap, halt and have wide spreads.")
    print(" - The free feed (IEX) sees only a small share of trades, so it hides most real moves of small stocks." if FEED == "iex"
          else " - Check that the feed you chose really covers every exchange.")
    print(" - Float is " + ("today's float, which is look-ahead bias." if USE_FLOAT else "NOT filtered (history is not available), so large-float stocks are included."))
    print(" - Paper-trading these rules is a separate test. Do not trade real money on a backtest alone.")


def report(name, trades, funnel, cov, ndays):
    """Full report for one strategy."""
    print("\n" + "=" * 70)
    print(f"RESULTS [{name}: {bot.STRATEGIES[name][0]}]: {ndays} trading days, feed={FEED}, max loss per trade ${bot.MAX_LOSS_PER_TRADE:.0f}")
    print(f"exits: {'TP1 + trailing runner' if bot.SCALE_OUT else 'single target (2R)'}, halt profile {'on' if bot.HALT_PROFILE else 'off'}, slippage {SLIP}%")
    print("=" * 70)
    print("Funnel (stock-days):")
    for k, v in funnel:
        print(f"  {k:<58}{v:>5}")
    if cov:
        cov = sorted(cov)
        print(f"  median 1-minute bar coverage in the first 30 minutes: {cov[len(cov) // 2]:.0%}")
    m = summarize(trades)
    if not m:
        print("\nNo trades. Either nothing passed the filters or the data was too sparse. See the funnel above.")
        return
    n, pnls = m["n"], m["pnls"]
    print(f"\nTrades: {n}   wins: {m['wins']} ({m['wins'] / n:.0%})   total P&L: ${m['pnl']:+.2f}   worst drawdown: ${m['dd']:.2f}")
    pf = "inf" if m["pf"] == float("inf") else f"{m['pf']:.2f}"
    print(f"Average win ${m['avg_win']:.2f}   average loss ${m['avg_loss']:.2f}   profit factor {pf}")
    print(f"Average result per trade: {m['avg_r']:+.2f}R   (95% range from resampling: {m['lo']:+.2f}R to {m['hi']:+.2f}R)")
    h = n // 2
    if h:
        print(f"First half of trades: ${sum(pnls[:h]):+.2f}   second half: ${sum(pnls[h:]):+.2f}")
    months = {}
    for t in trades:
        months[t["date"][:7]] = months.get(t["date"][:7], 0) + t["pnl"]
    print("By month: " + ", ".join(f"{k} ${v:+.2f}" for k, v in sorted(months.items())))
    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    print("How trades ended: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))
    write_csv(trades)
    print("\nEvery trade is saved in backtest_trades.csv.")
    warnings_block()


def compare(results, shared, cov, ndays):
    print("\n" + "=" * 78)
    print(f"STRATEGY COMPARISON: {ndays} trading days, feed={FEED}, max loss per trade ${bot.MAX_LOSS_PER_TRADE:.0f}")
    print(f"exits: {'TP1 + trailing runner' if bot.SCALE_OUT else 'single target (2R)'}, halt profile {'on' if bot.HALT_PROFILE else 'off'}, slippage {SLIP}%")
    print("=" * 78)
    for k, v in shared:
        print(f"  {k:<58}{v:>5}")
    if cov:
        cov = sorted(cov)
        print(f"  median 1-minute bar coverage in the first 30 minutes: {cov[len(cov) // 2]:.0%}")
    print(f"\n{'strategy':<9}{'setups':>7}{'trades':>7}{'win%':>6}{'P&L':>9}{'PF':>6}{'avg R':>7}   95% range (R)    worst dd")
    all_trades = []
    for name, (trades, funnel) in results.items():
        all_trades += trades
        m = summarize(trades)
        setups = funnel["passed filters"]
        if not m:
            print(f"{name:<9}{setups:>7}{0:>7}   no trades")
            continue
        pf = "inf" if m["pf"] == float("inf") else f"{m['pf']:.2f}"
        print(f"{name:<9}{setups:>7}{m['n']:>7}{m['wins'] / m['n'] * 100:>5.0f}%{m['pnl']:>+9.2f}{pf:>6}{m['avg_r']:>+7.2f}"
              f"   {m['lo']:+.2f} to {m['hi']:+.2f}   {m['dd']:>8.2f}")
    write_csv(all_trades)
    print("\n'setups' = stock-days where the pattern passed every filter. Every trade is saved in backtest_trades.csv.")
    print("For a full report on one strategy (months, how trades ended), run:  backtest_momentum.py 30 <name>")
    print("To compare exits, run again with $env:BT_SCALE=\"1\"; to stress the tight stops, try $env:BT_SLIP=\"0.6\".")
    warnings_block()


# ---------------- orb_sip: BACKTEST ONLY, rebuilt 2026-11-14 (own stock pick, see orb_sip_design.md) ----------------
def first5_volumes(syms, info, feed):
    """{symbol: volume of the first 5-minute bar} for one day (no trades in those 5 minutes = missing)."""
    out = {}
    for k in range(0, len(syms), 100):
        batch = syms[k:k + 100]
        key = "orb5_%s_%s_%s" % (info["date"], feed, hashlib.md5(",".join(batch).encode()).hexdigest()[:10])

        def run(batch=batch):
            rows, live = {}, list(batch)
            while live:
                p = {"symbols": ",".join(live), "timeframe": "5Min", "start": utc_str(info["open"]),
                     "end": utc_str(info["open"] + dt.timedelta(minutes=1)), "limit": 10000, "adjustment": "raw", "feed": feed}
                try:
                    j = get(f"{bot.DATA}/v2/stocks/bars", p)
                except RuntimeError as e:
                    bad = re.search(r"invalid symbol: ([^\"\s,}]+)", str(e))
                    if str(e).startswith("400") and bad and bad.group(1) in live:
                        live.remove(bad.group(1))
                        continue
                    raise
                for s, bs in (j.get("bars") or {}).items():
                    if bs:
                        rows[s] = bs[0]["v"]
                break
            return rows
        out.update(cached(key, run))
    return out


def orb_picks(daily, days, infos, feed):
    """Stocks in play per test day, using only data known at 9:35 ET: the universe from the previous days' SIP daily
    bars and today's open, relative volume = today's first 5-minute bar / its average over the previous 14 days."""
    n = bot.ORB_LOOKBACK_DAYS
    tests, hist = days[n:], days
    univ = {d: {} for d in tests}
    for sym, bs in daily.items():
        idx = {b["t"][:10]: k for k, b in enumerate(bs)}
        for d in tests:
            k = idx.get(d)
            if k is None:
                continue
            st = bot.orb_stats(bs[:k], [1] * n)                 # volumes come later; this only checks avg / ATR
            if bot.orb_in_universe(st, bs[k]["o"]):
                univ[d][sym] = st
    pool = sorted({s for u in univ.values() for s in u})
    print(f"orb_sip: {len(pool)} symbols pass the universe filter on at least one day "
          f"(median {sorted(len(u) for u in univ.values())[len(univ) // 2]} per day). First-5-minute bars on {feed}...")
    v5 = {}
    for k, d in enumerate(hist):
        v5[d] = first5_volumes(pool, infos[d], feed)
        if k % 10 == 0:
            print(f"  {k + 1}/{len(hist)} days", flush=True)
    picks = {}
    for t, d in enumerate(tests):
        prev = hist[t:t + n]
        rows = []
        for sym, st in univ[d].items():
            if sym not in v5[d]:
                continue
            base = [v5[p].get(sym, 0) for p in prev]
            full = bot.orb_stats(daily_before(daily[sym], d), base)
            if full:
                rows.append({"sym": sym, "atr": full["atr"], "avg": full["avg"], "prev": full["prev"],
                             "rvol5": v5[d][sym] / full["base5"]})
        picks[d] = bot.orb_pick(rows)
    return picks


def daily_before(bs, d):
    return [b for b in bs if b["t"][:10] < d]


def orb_block(title, trades, ndays, split_day):
    m = summarize(trades)
    print(f"\n{title}")
    if not m:
        print("  no trades")
        return
    pf = "inf" if m["pf"] == float("inf") else f"{m['pf']:.2f}"
    days = {}
    for t in trades:
        days[t["date"]] = days.get(t["date"], 0) + t["pnl"]
    best = max(days.values())
    share = best / m["pnl"] if m["pnl"] > 0 else float("nan")
    old = [t for t in trades if t["date"] < split_day]
    new = [t for t in trades if t["date"] >= split_day]
    print(f"  trades {m['n']} ({m['n'] / ndays:.1f}/day)   win {m['wins'] / m['n']:.0%}   P&L ${m['pnl']:+.2f}   PF {pf}   "
          f"avg {m['avg_r']:+.2f}R (95% {m['lo']:+.2f} to {m['hi']:+.2f})   worst dd ${m['dd']:.2f}")
    half = ndays // 2
    for lbl, part in ((f"older {ndays - half} days (unseen)", old), (f"newer {half} days", new)):
        s = summarize(part)
        print(f"  {lbl:<24}" + (f"{s['n']} trades, ${s['pnl']:+.2f}, {s['avg_r']:+.2f}R" if s else "no trades"))
    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    print(f"  best day ${best:+.2f}" + (f" = {share:.0%} of the profit" if m["pnl"] > 0 else "") +
          "   ended: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))
    ok = m["n"] >= 30 and m["avg_r"] > 0 and m["pnl"] > 0 and share <= 0.5
    print(f"  pass bar (30+ trades, avg R > 0, best day <= 50% of profit): {'PASS' if ok else 'no'}")


def orb_main():
    """orb_sip backtest: universe from full-market (SIP) daily bars, stocks in play ranked on ORB_FEED's first 5-minute
    bar (IEX by default, what the live bot can see at 9:35), then strategies.replay_orb on each pick's 1-minute bars."""
    global LAST_DAY
    n = bot.ORB_LOOKBACK_DAYS
    end = bot.et_naive(dt.datetime.now(dt.timezone.utc)).date() - dt.timedelta(days=1)   # New York date: Malaysia is a day ahead
    if os.environ.get("BT_END"):                          # test an older (unseen) window ending on this date
        end = min(end, dt.date.fromisoformat(os.environ["BT_END"]))
    cal = get(f"{bot.TRADE}/calendar", {"start": (end - dt.timedelta(days=int((DAYS + n) * 1.7) + 10)).isoformat(),
                                        "end": end.isoformat()})[-(DAYS + n):]
    LAST_DAY = cal[-1]["date"]
    infos = {c["date"]: {"date": c["date"], "open": et_at(dt.date.fromisoformat(c["date"]), c["open"]),
                         "close": et_at(dt.date.fromisoformat(c["date"]), c["close"])} for c in cal}
    days = [c["date"] for c in cal]
    tests = days[n:]
    print(f"orb_sip: {len(tests)} trading days {tests[0]} to {tests[-1]}, rank feed {bot.ORB_FEED}, bars {FEED}, slippage {SLIP}%, "
          f"stop {bot.ORB_STOP}{' ' + str(bot.ORB_ATR_STOP) + ' ATR' if bot.ORB_STOP == 'atr' else ''} (min {bot.ORB_MIN_STOP_PCT}%), "
          f"target {bot.ORB_TARGET}, entries until {bot.ORB_ENTRY_UNTIL} ET")
    syms = universe(stocks_only=True)
    start = (dt.date.fromisoformat(days[0]) - dt.timedelta(days=40)).isoformat()
    daily = fetch_daily(syms, start, days[-1], feed="sip")
    picks = orb_picks(daily, days, infos, bot.ORB_FEED)
    if os.environ.get("BT_ORB_COMPARE") == "1":           # how much would ranking on the full market change the picks?
        alt = orb_picks(daily, days, infos, "sip" if bot.ORB_FEED == "iex" else "iex")
        same = [len({p["sym"] for p in picks[d]} & {p["sym"] for p in alt[d]}) / max(1, len(picks[d])) for d in tests]
        print(f"Top-{bot.ORB_TOP_N} overlap between the two feeds' rankings: average {sum(same) / len(same):.0%} per day")
    total = sum(len(v) for v in picks.values())
    print(f"{total} stocks in play ({total / len(tests):.1f}/day). Downloading their 1-minute bars...")
    longs, shorts, sparse = [], [], 0
    for d in tests:
        info = infos[d]
        win = bot.orb_window(info["open"], info["close"])
        for c in picks[d]:
            try:
                bars = minute_bars(c["sym"], info)
            except RuntimeError as e:
                print(f"  skip {c['sym']} {d}: {e}")
                continue
            first30 = [b for b in bars if info["open"] <= bot.parse(b["t"]) < info["open"] + dt.timedelta(minutes=30)]
            if len(first30) < MIN_COVERAGE * 30:
                sparse += 1
                continue
            for t in bot.replay_orb(c, bars, win, SLIP, lambda s=c["sym"]: sec_for(s, LAST_DAY)):
                (longs if t["side"] == "long" else shorts).append(t)
    if sparse:
        print(f"  {sparse} stock-days skipped: under 40% of the first 30 minutes have a 1-minute bar")
    split_day = tests[len(tests) // 2]
    longs.sort(key=lambda t: t["entry_ts"])
    shorts.sort(key=lambda t: t["entry_ts"])
    print("\n" + "=" * 78)
    print(f"orb_sip RESULTS: {len(tests)} days, max loss per trade ${bot.MAX_LOSS_PER_TRADE:.0f}, max position ${bot.MAX_POSITION_USD:.0f}")
    print("=" * 78)
    orb_block("LONG, every signal (the shadow-mode sample, no daily limits):", longs, len(tests), split_day)
    orb_block("SHORT, every signal (research only, the account cannot short):", shorts, len(tests), split_day)
    ks, live = {"history": [], "from": 0, "until": "", "why": ""}, []
    by_day = {}
    for t in sorted(longs, key=lambda t: -t["rvol5"]):    # ties at the same minute: highest relative volume first
        by_day.setdefault(t["date"], []).append(t)
    for d in sorted(by_day):
        live += apply_limits(by_day[d], ks)
    orb_block(f"LONG, live-like (one position at a time, {bot.MAX_ENTRIES_PER_DAY}/day max, daily limits, kill switch):",
              live, len(tests), split_day)
    with open(os.path.join(HERE, "backtest_orb_trades.csv"), "w", newline="", encoding="utf-8") as f:
        cols = ["strategy", "profile", "session", "side", "pattern", "date", "symbol", "rvol5", "entry_ts", "exit_ts",
                "entry", "stop", "target", "exit", "qty", "pnl", "r", "reason"]
        wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        wr.writeheader()
        for t in longs + shorts:
            wr.writerow(t)
    print("\nEvery signal is saved in backtest_orb_trades.csv.")
    print("Caveats: spreads are not simulated (liquid stocks, so smaller than for small caps), survivorship, the paper's")
    print("results include shorts and leverage, and every variant tried on these same days is a multiple comparison.")



def main():
    if WHICH == "orb_sip":
        return orb_main()
    end = bot.et_naive(dt.datetime.now(dt.timezone.utc)).date() - dt.timedelta(days=1)   # New York date: a session
                                                    # still running in the US is never tested (SIP refuses recent data)
    if os.environ.get("BT_END"):                    # test an older window ending on this date (unseen days)
        end = min(end, dt.date.fromisoformat(os.environ["BT_END"]))
    cal = get(f"{bot.TRADE}/calendar", {"start": (end - dt.timedelta(days=int(DAYS * 1.7) + 10)).isoformat(), "end": end.isoformat()})
    cal = cal[-DAYS:]
    global LAST_DAY
    LAST_DAY = cal[-1]["date"]                      # SEC filings are cached per last test day
    infos = {c["date"]: {"date": c["date"], "open": et_at(dt.date.fromisoformat(c["date"]), c["open"]),
                         "close": et_at(dt.date.fromisoformat(c["date"]), c["close"])} for c in cal}
    print(f"Testing {len(infos)} trading days: {cal[0]['date']} to {cal[-1]['date']}   strategies: {', '.join(NAMES)}"
          + (f"   PRE-MARKET {bot.PRE_FROM}-{bot.PRE_UNTIL} ET, flat {bot.PRE_FLAT}, feed {FEED}, slippage {SLIP}%" if PRE else ""))
    syms = universe()
    print(f"Universe: {len(syms)} US-listed symbols (warrants, rights, units and OTC removed)")
    start = (dt.date.fromisoformat(cal[0]["date"]) - dt.timedelta(days=60)).isoformat()
    daily = fetch_daily(syms, start, cal[-1]["date"])
    if PRE:
        cands = find_pre_candidates(daily, list(infos), infos)
    else:
        cands = find_candidates(daily, list(infos))
    total = sum(len(v) for v in cands.values())
    print(f"{total} stock-days passed the {'pre-market check' if PRE else 'daily pre-screen'}. Downloading their minute bars (about {total * 0.7 / 60:.0f} minutes the first time)...")
    shared = {("pre-screened by pre-market minute data" if PRE else "pre-screened by daily data"): total, "skipped: under 40% of minutes have a bar (sparse data)": 0}
    cov, work, done = [], [], 0
    honest = HONEST and not PRE
    if honest:
        shared["honest: never a top-%d in-range gainer in the entry window" % RANK_TOP] = 0
    for d, lst in cands.items():                    # download once, then replay every strategy on the same data
        info = infos[d]
        day = []
        for c in lst:
            done += 1
            if done % 25 == 0:
                print(f"  {done}/{total}", flush=True)
            try:
                day.append((c, minute_bars(c["sym"], info)))
            except RuntimeError as e:
                print(f"  skip {c['sym']} {d}: {e}")
        ranker = DayRanker(day) if honest else None   # every downloaded stock counts in the ranking, sparse or not
        for c, bars in day:
            t30 = bot.pre_window(info["open"])["from"] if PRE else info["open"]
            first30 = [b for b in bars if t30 <= bot.parse(b["t"]) < t30 + dt.timedelta(minutes=30)]
            coverage = min(len(first30) / 30, 1.0)
            cov.append(coverage)
            if coverage < MIN_COVERAGE or len(bars) < 8:
                shared["skipped: under 40% of minutes have a bar (sparse data)"] += 1
                continue
            if USE_FLOAT:
                fl = bot.get_float_m(c["sym"])
                if fl is None or (bot.MAX_FLOAT_M and fl > bot.MAX_FLOAT_M):
                    continue
            if honest:
                if not ever_ranked(c, bars, info, ranker):
                    shared["honest: never a top-%d in-range gainer in the entry window" % RANK_TOP] += 1
                    continue
                c = dict(c, rank_fn=ranker.fn(c["sym"]))
            work.append((d, c, info, bars, news_for(c["sym"], info)))
    results = {}
    for name in NAMES:
        fun = {"reached price / gain / volume gates": 0, "had a specific news catalyst (no roundups / dilution)": 0,
               "showed the strategy's pattern": 0, "passed filters": 0}
        by_day = {}
        for d, c, info, bars, news in work:
            seen = {"gain": False, "news": False, "setup": False, "filters": False}
            by_day.setdefault(d, []).extend(simulate(c, info, bars, news, seen, name))
            for k, label in (("gain", "reached price / gain / volume gates"), ("news", "had a specific news catalyst (no roundups / dilution)"),
                             ("setup", "showed the strategy's pattern"), ("filters", "passed filters")):
                fun[label] += 1 if seen[k] else 0
        trades, ks = [], {"history": [], "from": 0, "until": "", "why": ""}
        for d in sorted(by_day):
            trades += apply_limits(by_day[d], ks)
        results[name] = (sorted(trades, key=lambda t: t["entry_ts"]), fun)
    if len(NAMES) == 1:
        trades, fun = results[NAMES[0]]
        funnel = [(k, v) for k, v in shared.items()] + list(fun.items()) + \
                 [("trades taken after daily limits / one-position rule", len(trades))]
        report(NAMES[0], trades, funnel, cov, len(infos))
    else:
        compare(results, list(shared.items()), cov, len(infos))


if __name__ == "__main__":
    main()
