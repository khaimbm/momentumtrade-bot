"""
Small-cap momentum bot v4 (PAPER ONLY), with switchable strategies and TP1 / TP2 / trailing-stop exits.

Every trading day it:
  1. Pulls the top % gainers from Alpaca (plus any symbols you list in manual_watchlist.txt).
  2. Applies the five pillars: price $2-$20, up 10%+, heavy volume, low float, a SPECIFIC news catalyst
     (market roundups like "Dow Surges..." or "12 Stocks Moving In Pre-Market" are ignored).
  3. Looks for an entry on 1-minute bars using the strategy you picked (switch on the dashboard):
       dip      buy the bounce after a 30-60% dip of a surge, instead of the break of the high  (best in the backtest)
       flag     micro-pullback / bull flag: surge, 2-4 candle pullback, break of the surge high
       ema      EMA 9 above EMA 20 and rising, pullback to the EMA 9 that holds the EMA 20, buy the bounce
     (v3's "classic" and "orb" were removed: they were the two worst in the 30-day backtest. vwap and scalp were
      removed 2026-11-08: worst in backtest and forward shadow. halt runs beside the chosen strategy.)
  4. Confirms with: price above VWAP, volume condition, not chasing, tight spread.
  5. Buys with a limit order + bracket (stop under the pattern low, one 2R target), sized to MAX_LOSS_PER_TRADE.
     Optional (SCALE_OUT = True): split in two, TP1 at +1R for half and a trailing runner. Stocks whose headline
     mentions a halt / circuit breaker always use the faster HALT_* profile: more sold early, runner trails tighter.
  6. Takes ONE try per stock per day (no re-entry after a stop or a win).
  7. Stops for the day at the daily loss limit or profit goal. Everything is logged to journal.csv.

Run (PowerShell):
  $env:ALPACA_API_KEY="your_paper_key_id"
  $env:ALPACA_SECRET_KEY="your_paper_secret"
  uv run --python 3.12 --with requests --with yfinance momentum_bot.py
Dashboard: http://localhost:8000

Files: settings.py (every setting: edit there), strategies.py (the trading rules, shared with the backtest),
dashboard.html (the dashboard page), this file (data, orders, shadow mode, the web server).

Optional files next to this script:
  floats.csv            lines of  SYMBOL,float_in_millions   (overrides the float lookup)
  manual_watchlist.txt  one symbol per line (e.g. picks from a scan done in chat); they still must pass the filters

Not financial advice. Most people who day trade lose money, and paper fills are far kinder than real
small-cap fills (wide spreads, halts, slippage). None of these strategies is proven: the first 30-day
backtest of the v2 flag rules was slightly negative (25 trades, not enough to be sure either way).
"""
import os, sys, json, math, re, csv, subprocess, time, threading, queue, hashlib, datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

import settings, strategies
from settings import *          # every setting: edit settings.py
from strategies import *        # the trading rules (pure functions): strategies.py
import data_moomoo as MM        # moomoo OpenD quotes (used only when DATA_SOURCE = "moomoo" or DATA_COMPARE); never trades

KEY = os.environ.get("ALPACA_API_KEY")
SECRET = os.environ.get("ALPACA_SECRET_KEY")
if not KEY or not SECRET:
    sys.exit("Set ALPACA_API_KEY and ALPACA_SECRET_KEY first (paper keys).")

TRADE = "https://paper-api.alpaca.markets/v2"     # paper only, on purpose
DATA = "https://data.alpaca.markets"
HDR = {"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET}

lock = threading.RLock()
S = {"paused": False, "market_open": False, "day": "", "entries": [], "tries": {}, "traded": [],
     "owned": [], "pending": {}, "track": {}, "halt": "", "journaled": False, "pnl": None, "cands": {},
     "equity": None, "next_open": None, "last_check": None, "now": None, "window": None,
     "error": None, "log": [], "strategy": STRATEGY,
     "shadow_open": [], "shadow_keys": [], "shadow_day": {},
     "kill": {"history": [], "from": 0, "until": "", "why": ""},
     "pm": {"day": "", "picks": [], "dismissed": [], "ran": "", "note": ""},
     "pre": {"day": "", "keys": [], "open": []}, "money": {}}
CACHE = {"float": {}, "news": {}, "asset": {}, "rvol": {}, "bars": {}}
FLOATS = {}


def prof(name=None):
    """The stock-pick filters for a strategy (default: the one picked on the dashboard)."""
    return strategies.prof(name or S["strategy"])


def set_setting(name, value):
    """Changes a setting everywhere it is used (settings.py, strategies.py and here). For the backtest's overrides."""
    for m in (settings, strategies):
        if hasattr(m, name):
            setattr(m, name, value)
    globals()[name] = value


def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    with lock:
        S["log"] = ([line] + S["log"])[:100]
    with open("momentum.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def api(method, url, **kw):
    r = requests.request(method, url, headers=HDR, timeout=15, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{r.status_code} {r.text[:200]}")
    return r.json() if r.text else {}


SAVE_KEYS = ("day", "entries", "tries", "traded", "owned", "pending", "track", "halt", "journaled", "paused", "strategy",
             "shadow_open", "shadow_keys", "shadow_day", "kill", "pm", "pre", "money")
MONEY_KEYS = ("MAX_LOSS_PER_TRADE", "MAX_POSITION_USD", "DAILY_LOSS_LIMIT", "DAILY_PROFIT_GOAL")
MONEY_CAPS = {k: getattr(settings, k) for k in MONEY_KEYS}   # settings.py values are ceilings: the dashboard can only lower them


def set_money(vals):
    """Money limits from the dashboard: each must be 1..its settings.py value. Returns an error, or None once applied."""
    clean = {}
    for k, v in vals.items():
        if k not in MONEY_KEYS:
            return f"unknown setting {k}"
        try:
            v = round(float(v), 2)
        except (TypeError, ValueError):
            return f"{k} must be a number"
        if not 1 <= v <= MONEY_CAPS[k]:
            return f"{k} must be between 1 and {MONEY_CAPS[k]:g} (raise the ceiling in settings.py)"
        clean[k] = v
    for k, v in clean.items():
        set_setting(k, v)
    S["money"] = {k: globals()[k] for k in MONEY_KEYS if globals()[k] != MONEY_CAPS[k]}
    return None


def save():
    with lock, open(STATE_FILE, "w") as f:
        json.dump({k: S[k] for k in SAVE_KEYS}, f)


def load():
    try:
        with open(STATE_FILE) as f:
            S.update(json.load(f))
    except FileNotFoundError:
        pass
    if S.get("paused"):                                  # a pause never survives a restart (it once silently blocked a night)
        S["paused"] = False
        print("Entries were paused when the bot last stopped: resumed on start (pause again from the dashboard).", flush=True)
    if S.get("strategy") not in STRATEGIES or S.get("strategy") in SHADOW_ONLY | SIDE_STRATEGIES:
        S["strategy"] = STRATEGY if STRATEGY in STRATEGIES and STRATEGY not in SHADOW_ONLY | SIDE_STRATEGIES else "dip"
    saved = {k: min(v, MONEY_CAPS[k]) for k, v in (S.get("money") or {}).items() if k in MONEY_KEYS}
    if set_money(saved):                                 # a bad saved value: fall back to settings.py
        S["money"] = {}
    try:
        with open("floats.csv") as f:
            for row in csv.reader(f):
                if len(row) >= 2:
                    try:
                        FLOATS[row[0].strip().upper()] = float(row[1])
                    except ValueError:
                        pass
    except FileNotFoundError:
        pass


JOURNAL_COLS = ["time", "type", "strategy", "pattern", "plan", "symbol", "qty", "limit", "stop", "target", "target2", "score",
                "surge_pct", "retrace", "rvol", "float_m", "spread_pct", "gain_pct", "headline", "day_pnl",
                "entry_fill", "exit", "pnl", "r", "reason", "hold_min",      # these six: EXIT rows (2026-11-14)
                "mae_r", "mfe_r", "mae_pct", "mfe_pct", "mae_min", "mfe_min"]  # EXIT rows, 1-min bars (2026-11-15)


def journal(row):
    cols = JOURNAL_COLS
    if os.path.exists(JOURNAL_FILE):                  # an older journal has different columns: keep it aside...
        with open(JOURNAL_FILE, encoding="utf-8", newline="") as f:
            rd = csv.DictReader(f)
            old = rd.fieldnames or []
            rows = list(rd) if old != cols and set(old) <= set(cols) else None
        if old != cols:
            os.replace(JOURNAL_FILE, "journal_old_%s.csv" % dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
            if rows is not None:                      # ...and when it only has fewer columns, carry its rows over
                with open(JOURNAL_FILE, "w", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=cols)
                    w.writeheader()
                    w.writerows({k: r.get(k, "") for k in cols} for r in rows)
    new = not os.path.exists(JOURNAL_FILE)
    with open(JOURNAL_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in cols})


# ---------------- the five pillars ----------------
def get_float_m(sym):
    if sym in FLOATS:
        return FLOATS[sym]
    if sym in CACHE["float"]:
        return CACHE["float"][sym]
    v = None
    try:
        import yfinance as yf
        f = yf.Ticker(sym).info.get("floatShares")
        v = f / 1e6 if f else None
    except Exception:
        v = None
    CACHE["float"][sym] = v
    return v


def get_news(sym, now):
    hit = CACHE["news"].get(sym)
    if hit and now - hit["t"] < dt.timedelta(minutes=5):
        return hit
    start = (now - dt.timedelta(hours=NEWS_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = api("GET", f"{DATA}/v1beta1/news", params={"symbols": sym, "start": start, "limit": 20}).get("news") or []
    items = [{"t": n["created_at"], "h": n["headline"], "n": len(n.get("symbols") or []), "s": n.get("summary") or ""}
             for n in raw]                                # "s" (summary) is only used by the AI news label
    h, age, dil = pick_news(items, now)
    CACHE["news"][sym] = {"headline": h, "age": age, "dil": dil, "t": now, "items": items}
    return CACHE["news"][sym]


def tradable(sym):
    if sym not in CACHE["asset"]:
        a = api("GET", f"{TRADE}/assets/{sym}")
        name = a.get("name") or ""
        CACHE.setdefault("name", {})[sym] = name         # company name: hidden from the AI news label
        CACHE["asset"][sym] =(bool(a.get("tradable")) and a.get("exchange") != "OTC"
                               and not re.search(r"\b(warrants?|rights?|units?|preferred|notes?)\b", name, re.I))
    return CACHE["asset"][sym]


def rvol(sym, today, now):
    hit = CACHE["rvol"].get(sym)
    if hit and (now - hit[0]).total_seconds() < 90:
        return hit[1]
    start = (dt.date.fromisoformat(today) - dt.timedelta(days=50)).isoformat()
    bars = mm_call(MM.bars_day, sym, 40)                 # full-market volume on both sides of the ratio
    if bars is None:
        bars = api("GET", f"{DATA}/v2/stocks/{sym}/bars",
                   params={"timeframe": "1Day", "start": start, "limit": 100, "feed": FEED}).get("bars") or []
    val = None
    if bars and bars[-1]["t"][:10] == today:
        prev = [b["v"] for b in bars[:-1]][-30:]
        if len(prev) >= 10 and sum(prev) > 0:
            val = bars[-1]["v"] / (sum(prev) / len(prev))
    CACHE["rvol"][sym] = (now, val)
    return val


# ---------------- SEC EDGAR filings (free, one request per company, cached 30 minutes) ----------------
def sec_get(url):
    for attempt in range(3):
        r = requests.get(url, headers={"User-Agent": SEC_UA}, timeout=15)
        if r.status_code == 429:
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise RuntimeError(f"SEC {r.status_code}")
        time.sleep(0.12)                                 # SEC allows 10 requests a second
        return r.json()
    raise RuntimeError("SEC rate limited")


def sec_cik(sym):
    """Ticker -> CIK from SEC's company_tickers.json (downloaded once a day)."""
    hit = CACHE.get("sec_ciks")
    if not hit or time.time() - hit[0] > 86400:
        j = sec_get("https://www.sec.gov/files/company_tickers.json") or {}
        CACHE["sec_ciks"] = hit = (time.time(), {v["ticker"].upper(): int(v["cik_str"]) for v in j.values()})
    return hit[1].get(sym.upper().replace(".", "-"))


def sec_filings(sym):
    """[(form, accepted 'YYYY-MM-DDTHH:MM:SS', items)] newest first; [] when SEC has no record of the ticker."""
    hit = CACHE.setdefault("sec", {}).get(sym)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    cik, out = sec_cik(sym), []
    if cik:
        r = ((sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json") or {}).get("filings") or {}).get("recent") or {}
        out = [(f, a[:19], i or "") for f, a, i in zip(r.get("form", []), r.get("acceptanceDateTime", []), r.get("items", []))]
    CACHE["sec"][sym] = (time.time(), out)
    return out


def sec_check(sym, now):
    """sec_flags for one ticker. If SEC cannot be reached it does not block the trade, and says so once."""
    try:
        return sec_flags(sec_filings(sym), now)
    except Exception as ex:
        if not CACHE.get("sec_err"):
            CACHE["sec_err"] = True
            log(f"SEC check unavailable ({str(ex)[:60]}); carrying on without it")
        return "", []


# ---------------- pre-market watchlist builder (read-only: it never trades) ----------------
def pm_bars(syms, params, feed=None):
    """Multi-symbol bars, 100 symbols a request. A symbol Alpaca calls invalid is dropped instead of failing the batch."""
    out = {}
    for k in range(0, len(syms), 100):
        live, tok = list(syms[k:k + 100]), None
        while live:
            p = dict(params, symbols=",".join(live), limit=10000, feed=feed or PM_FEED, adjustment="raw")
            if tok:
                p["page_token"] = tok
            try:
                j = api("GET", f"{DATA}/v2/stocks/bars", params=p)
            except RuntimeError as e:
                if str(e).startswith("429"):
                    time.sleep(5)
                    continue
                bad = re.search(r"invalid symbol: ([^\"\s,}]+)", str(e))
                if bad and bad.group(1) in live and not tok:
                    live.remove(bad.group(1))
                    continue
                raise
            for s, bs in (j.get("bars") or {}).items():
                out.setdefault(s, []).extend(bs)
            tok = j.get("next_page_token")
            if not tok:
                break
        time.sleep(0.3)                                  # free plan: 200 requests a minute
    return out


def listed_stocks():
    """Tradable listed common stocks (no ETFs, warrants, rights, units, preferreds or notes)."""
    assets = api("GET", f"{TRADE}/assets", params={"status": "active", "asset_class": "us_equity"})
    return sorted(a["symbol"] for a in assets if a.get("tradable") and re.fullmatch(r"[A-Z]{1,5}", a.get("symbol", ""))
                  and a.get("exchange") in ("NASDAQ", "NYSE", "AMEX")      # ARCA / BATS listings are mostly ETFs
                  and not re.search(r"\b(warrants?|rights?|units?|preferred|notes?)\b", a.get("name") or "", re.I))


def pm_universe(day):
    """{symbol: (last close before `day`, average daily volume)} for listed common stocks, built once a day."""
    hit = CACHE.get("pm_univ")
    if hit and hit[0] == day:
        return hit[1]
    syms = listed_stocks()
    top = max(prof(n)["max_price"] for n in STRATEGIES)
    d0 = dt.date.fromisoformat(day)
    daily = pm_bars(syms, {"timeframe": "1Day", "start": (d0 - dt.timedelta(days=21)).isoformat(),
                           "end": (d0 - dt.timedelta(days=1)).isoformat()})   # end=today counts as recent SIP: 403
    out = {}
    for s, bs in daily.items():
        bs = [b for b in bs if b["t"][:10] < day]
        vols = [b["v"] for b in bs[-20:]]
        if bs and 0.5 <= bs[-1]["c"] <= top and len(vols) >= 10 and sum(vols):
            out[s] = (bs[-1]["c"], sum(vols) / len(vols))
    CACHE["pm_univ"] = (day, out)
    return out


YAHOO_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}


def yahoo_last(sym, start, now):
    """(price, time) of the last 1-minute Yahoo bar between `start` and `now`, extended hours included; None on any
    failure. Unofficial and unkeyed: it can rate-limit or change, so callers fall back to the delayed SIP price.
    Yahoo's pre-market volume is always 0, so only the price is used."""
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym.replace('.', '-')}", headers=YAHOO_UA,
                         params={"interval": "1m", "range": "1d", "includePrePost": "true"}, timeout=8)
        if r.status_code != 200:
            return None
        j = r.json()["chart"]["result"][0]
        last = None
        for t, c in zip(j.get("timestamp") or [], j["indicators"]["quote"][0].get("close") or []):
            t = dt.datetime.fromtimestamp(t, dt.timezone.utc)
            if c and start <= t <= now:
                last = (c, t)
        return last
    except Exception:
        return None


def premarket_scan(now, t_open):
    """Ranks today's pre-market gappers. Returns (picks, rejected, note). Uses completed 15-minute bars at least
    16 minutes old, which the free plan allows on the full-market SIP feed, then (PM_YAHOO) re-prices the best
    PM_REFRESH_TOP candidates from Yahoo, so a stock that faded since is dropped and one still running is caught."""
    day = t_open.date().isoformat()
    univ = pm_universe(day)
    start = t_open.replace(hour=4, minute=0, second=0, microsecond=0)
    end = now - dt.timedelta(minutes=16)
    end = end.replace(minute=end.minute - end.minute % 15, second=0, microsecond=0)
    if end <= start + dt.timedelta(minutes=15):
        return [], [], "no completed pre-market bars yet", []
    bars = pm_bars(sorted(univ), {"timeframe": "15Min", "start": start.isoformat(), "end": end.isoformat()})
    live = pm_live_prices(sorted(univ)) if DATA_SOURCE == "moomoo" else None   # live price for every stock, or None
    pool, P = [], prof()
    floor = PM_MIN_GAP_PCT if live else min(PM_POOL_GAP_PCT, PM_MIN_GAP_PCT) if PM_YAHOO else PM_MIN_GAP_PCT
    for s, bs in bars.items():
        bs = [b for b in bs if parse(b["t"]) + dt.timedelta(minutes=15) <= end]     # completed bars only
        if not bs:
            continue
        prev, avg = univ[s]
        px, vol = bs[-1]["c"], sum(b["v"] for b in bs)                  # volume stays full-market SIP (see pm_live_prices)
        g = {"sym": s, "prev": prev, "src": "delayed"}
        if live and s in live:
            g.update(src="moomoo", asof=f"{et_naive(now):%H:%M}", gap15=round((px / prev - 1) * 100, 1))
            px = live[s]
        gap = (px / prev - 1) * 100
        if gap >= floor and vol >= PM_MIN_VOLUME and vol >= PM_MIN_RVOL * avg:
            pool.append(dict(g, price=round(px, 2), gap=round(gap, 1), vol=int(vol), rvol=round(vol / avg, 2)))
    fresh = sum(1 for g in pool if g["src"] == "moomoo")
    if PM_YAHOO and not live:                            # backup when Moomoo is off or failed
        near = [g for g in pool if 0.8 * P["min_price"] <= g["price"] <= 1.25 * P["max_price"]]
        for g in sorted(near, key=lambda g: -g["rvol"])[:PM_REFRESH_TOP]:
            y = yahoo_last(g["sym"], start, now)
            if y and y[1] > end:                         # newer than the SIP data
                g["gap15"] = g["gap"]
                g["price"], g["gap"] = round(y[0], 2), round((y[0] / g["prev"] - 1) * 100, 1)
                g["src"], g["asof"] = "yahoo", f"{et_naive(y[1]):%H:%M}"
                fresh += 1
            time.sleep(0.2)
    gappers = [g for g in pool if g["gap"] >= PM_MIN_GAP_PCT]
    for g in pool:
        g.pop("prev", None)
    ranged = sorted((g for g in gappers if P["min_price"] <= g["price"] <= P["max_price"]), key=lambda g: -g["rvol"])
    picks, rejected = [], []
    for g in ranged[:25]:
        if len(picks) >= PM_PICKS:
            break
        why = ""
        if not tradable(g["sym"]):
            why = "not tradable here (or a warrant / unit)"
        else:
            n = get_news(g["sym"], now)
            g["news"] = n["headline"]
            if n["dil"]:
                why = "a headline looks like an offering"
            elif REQUIRE_NEWS and not n["headline"]:
                why = "no company-specific news"
            elif SEC_CHECK:
                bad, g["sec"] = sec_check(g["sym"], now)
                why = f"SEC: {bad}" if bad else ""
        if why:
            rejected.append(dict(g, why=why))
        else:
            picks.append(g)
    note = (f"{len(univ):,} stocks checked, {len(gappers)} up {PM_MIN_GAP_PCT:g}%+ on heavy volume, "
            f"{len(ranged)} in the ${P['min_price']:g}-${P['max_price']:g} range, {len(picks)} picked (volume to {et_naive(end):%H:%M} ET"
            + ("; current Moomoo prices for every stock)" if live else
               f"; current Yahoo prices for {fresh} of the best candidates)" if PM_YAHOO else ")"))
    return picks, rejected[:10], note, [g["sym"] for g in ranged[:25]]


def pm_live_prices(syms):
    """{symbol: live pre-market price} for the whole universe from Moomoo snapshots (400 a call, about 3 seconds for
    3,500 stocks; snapshots use no subscription quota). Only stocks that traded pre-market today. None when Moomoo fails
    for more than 2 batches, so the scan uses Yahoo instead. Moomoo's pre_volume is NOT used: on Nov 4 it was 34-74% of
    the full-market SIP total for the same stocks (CRIS, DKI, AIOK, SOFI), so volume stays on SIP."""
    out, bad = {}, 0
    for k in range(0, len(syms), 400):
        r = mm_call(MM.snapshot, syms[k:k + 400], 60)
        if r is None:
            bad += 1
            continue
        for s, row in r.items():
            try:
                px, v = float(row.get("pre_price") or 0), float(row.get("pre_volume") or 0)
            except (TypeError, ValueError):
                continue
            if px > 0 and v > 0:
                out[s] = px
    return out if out and bad <= 2 else None


def premarket_tick():
    """Runs the scan every PM_EVERY_MIN minutes in the PM_START_MIN before the open. Called outside the lock:
    the first scan of a day downloads a few thousand daily charts and takes about a minute."""
    if not PREMARKET_SCAN:
        return
    with lock:
        if S["market_open"] or not S.get("next_open") or not S.get("now"):
            return
        now, t_open = parse(S["now"]), parse(S["next_open"])
    last = CACHE.get("pm_last")
    if not 0 < (t_open - now).total_seconds() / 60 <= PM_START_MIN or (last and (now - last).total_seconds() < PM_EVERY_MIN * 60):
        return
    CACHE["pm_last"] = now
    try:
        picks, rejected, note, pool = premarket_scan(now, t_open)
    except Exception as ex:
        log(f"pre-market scan failed: {str(ex)[:100]}")
        return
    with lock:
        pm, day = S["pm"], t_open.date().isoformat()
        if pm.get("day") != day:
            pm.update(day=day, picks=[], dismissed=[], seen={})
        for s in pool:                                   # when each candidate was first known (pre-market shadow)
            pm.setdefault("seen", {}).setdefault(s, now.isoformat())
        old = {p["sym"] for p in pm["picks"]}
        pm.update(picks=picks, rejected=rejected, note=note, ran=f"{et_naive(now):%H:%M} ET")
        CACHE.pop("focus_preview", None)
        save()
    new = [p["sym"] for p in picks if p["sym"] not in old]
    log(f"Pre-market scan: {note}" + (f". New picks: {', '.join(new)}" if new else ""))


PRE_COLS = ["day", "strategy", "pattern", "symbol", "entry_time", "exit_time", "entry", "stop", "target", "exit", "qty", "pnl", "r",
            "reason", "headline"]


def pre_shadow_tick():
    """Pre-market shadow (never trades). Replays every strategy minute by minute on the pre-market scan's candidates and
    your watchlist, with the backtest's own code (replay_symbol), on full-market SIP 1-minute bars at least 16 minutes
    old (the free plan's limit). It runs about 16 minutes behind the clock, which is fine for keeping score. A stock can
    only trade from the moment it first became a candidate, so the result is causal. Called outside the lock."""
    if not SHADOW_PRE:
        return
    with lock:
        if not S.get("now"):
            return
        now = parse(S["now"])
        if not S["market_open"] and S.get("next_open"):
            CACHE["pre_day_open"] = parse(S["next_open"])     # kept: next_open moves to tomorrow once the market opens
        day_open = CACHE.get("pre_day_open")
        if not day_open:
            return
        day, pm = day_open.date().isoformat(), S["pm"]
        if S["pre"].get("day") != day:
            S["pre"] = {"day": day, "keys": [], "open": []}
        if pm.get("day") == day:
            for s in manual_symbols():
                pm.setdefault("seen", {}).setdefault(s, now.isoformat())
        seen = dict(pm.get("seen") or {}) if pm.get("day") == day else {}
    win = pre_window(day_open)
    cutoff = (now - dt.timedelta(minutes=16)).replace(second=0, microsecond=0)
    final = cutoff >= win["flat"]
    last = CACHE.get("pre_last")
    if cutoff < win["from"] or not seen or CACHE.get("pre_done") == day or (not final and last and (now - last).total_seconds() < 120):
        return
    CACHE["pre_last"] = now
    univ = pm_universe(day)
    syms = sorted(s for s in seen if s in univ)
    bars = pm_bars(syms, {"timeframe": "1Min", "start": win["open"].isoformat(), "end": cutoff.isoformat()}) if syms else {}
    by_strat = {n: [] for n in STRATEGIES}
    for sym in syms:
        bs = [b for b in bars.get(sym, []) if parse(b["t"]) + dt.timedelta(minutes=1) <= cutoff]
        if len(bs) < 2:
            continue
        try:
            if not tradable(sym):
                continue
            items, fl = get_news(sym, now).get("items") or [], get_float_m(sym)
        except Exception:
            continue
        cand = {"sym": sym, "prev": univ[sym][0], "avg": univ[sym][1]}
        w = dict(win, **{"from": max(win["from"], parse(seen[sym]))})

        def filings(sym=sym):
            try:
                return sec_filings(sym)
            except Exception:
                return []                                # fails open, like sec_check
        for name in STRATEGIES:
            P = prof(name)
            if (fl is None and (REQUIRE_FLOAT or P["need_float"])) or (fl is not None and P["max_float"] and fl > P["max_float"]):
                continue
            by_strat[name] += replay_symbol(cand, bs, items, name, w, PRE_SLIP_PCT, filings)
    rows, opened = [], []
    for name, trades in by_strat.items():
        ks = {"history": [], "from": 0, "until": "", "why": ""}
        for t in replay_limits(trades, ks, S.get("equity") or 1000):
            if t["reason"] == "end of data" and not final:
                opened.append({"strategy": name, "symbol": t["symbol"], "entry": t["entry"], "stop": t["stop"], "target": t["target"]})
                continue
            key = f"{name}|{t['symbol']}|{t['entry_ts'].isoformat()}"
            if key not in S["pre"]["keys"]:
                rows.append((key, t))
    with lock:
        for key, t in rows:
            S["pre"]["keys"].append(key)
            new = not os.path.exists(PRE_SHADOW_FILE)
            with open(PRE_SHADOW_FILE, "a", newline="", encoding="utf-8") as f:
                wr = csv.DictWriter(f, fieldnames=PRE_COLS)
                if new:
                    wr.writeheader()
                wr.writerow({"day": day, "strategy": t["strategy"], "pattern": t["pattern"], "symbol": t["symbol"],
                             "entry_time": f"{et_naive(t['entry_ts']):%H:%M}", "exit_time": f"{et_naive(t['exit_ts']):%H:%M}",
                             "entry": t["entry"], "stop": t["stop"], "target": t["target"], "exit": t["exit"], "qty": t["qty"],
                             "pnl": t["pnl"], "r": t["r"], "reason": t["reason"], "headline": t["headline"]})
        S["pre"]["open"] = opened
        save()
    for key, t in rows:
        log(f"[pre-market shadow] {t['strategy']} {t['symbol']} {et_naive(t['entry_ts']):%H:%M}-{et_naive(t['exit_ts']):%H:%M} ET "
            f"{t['reason']}: {'+' if t['pnl'] >= 0 else '-'}${abs(t['pnl']):.2f}")
    if final:
        CACHE["pre_done"] = day
        log(f"Pre-market shadow done for {day}: {len(syms)} candidates replayed, {len(rows)} new trades in {PRE_SHADOW_FILE}")


def auto_picks():
    """Today's pre-market picks that were not dismissed (the session date, or the next one while the market is closed)."""
    pm = S["pm"]
    day = S["day"] if S["market_open"] else (S.get("next_open") or "")[:10]
    if not day or pm.get("day") != day:
        return []
    return [p["sym"] for p in pm["picks"] if p["sym"] not in pm.get("dismissed", [])]


def focus_symbols():
    """Your watchlist file first, then the pre-market auto picks."""
    man = manual_symbols()
    return man + [s for s in auto_picks() if s not in man]


def fill_totals(fills, sym):
    """Shares and dollars bought and sold in `sym` from the day's FILL activities."""
    t = {"buy_qty": 0.0, "buy_amt": 0.0, "sell_qty": 0.0, "sell_amt": 0.0, "n": 0, "bad": False}
    for f in fills:
        if f.get("symbol") == sym:
            try:
                q, px = float(f["qty"]), float(f["price"])
            except (KeyError, TypeError, ValueError):
                t["bad"] = True                          # a fill without a usable price or size
                continue
            if q <= 0 or px <= 0:
                t["bad"] = True
                continue
            amt = q * px
            if f["side"].startswith("sell"):
                t["sell_qty"] += q
                t["sell_amt"] += amt
            else:
                t["buy_qty"] += q
                t["buy_amt"] += amt
                t["n"] += 1
    return t


def fills_settled(t, positions, sym):
    """True when bought - sold shares = shares still held. Alpaca's activity list can lag a few seconds behind
    a fill: on 2026-11-09 the DCTH sell was missing, so a +$2.92 trade was booked as -$261.52."""
    held = float(positions[sym]["qty"]) if sym in positions else 0.0
    if t.get("bad") or t["buy_amt"] <= 0 or t["sell_amt"] <= 0:
        return False                                     # a leg has no dollars yet: never book it
    return abs(t["buy_qty"] - t["sell_qty"] - held) < 1e-6


def record_closed(day, positions):
    """Adds each finished real trade (one per symbol) to the kill switch's history, from the day's fills."""
    if DRY_RUN:
        return
    hist = S["kill"]["history"]
    todo = [x for x in S["traded"] if x not in positions and x not in S["pending"] and x not in S["owned"]
            and not any(t["day"] == day and t["sym"] == x for t in hist)]
    if not todo:
        return
    fills = api("GET", f"{TRADE}/account/activities/FILL", params={"date": day})
    for sym in todo:
        t = fill_totals(fills, sym)
        if not t["n"]:
            continue
        if not fills_settled(t, positions, sym):
            continue                                     # sell fills not listed yet: try again next loop
        buys, sells = t["buy_amt"], t["sell_amt"]
        hist.append({"day": day, "sym": sym, "pnl": round(sells - buys, 2)})
        log(f"{sym} finished: {'won' if sells >= buys else 'lost'} ${abs(sells - buys):.2f}")
        try:
            journal(exit_row(sym, fills, t))             # EXIT row: record only, the kill switch never depends on it
        except Exception as ex:
            log(f"could not write the EXIT row for {sym}: {str(ex)[:100]}")
    del hist[:-200]
    save()


def exit_row(sym, fills, t):
    """The journal's EXIT row for a finished real trade, from the day's settled fills (t = fill_totals of them).
    Reason: the order type of the last sell (stop / target), or why the bot closed it itself."""
    mine = [f for f in fills if f.get("symbol") == sym and f.get("transaction_time")]
    sells = sorted((f for f in mine if f["side"].startswith("sell")), key=lambda f: f["transaction_time"])
    buys = sorted((f for f in mine if not f["side"].startswith("sell")), key=lambda f: f["transaction_time"])
    e = next((x for x in reversed(S["entries"]) if x["symbol"] == sym), {})
    fill, out = t["buy_amt"] / t["buy_qty"], t["sell_amt"] / t["sell_qty"]
    pnl, stop = round(t["sell_amt"] - t["buy_amt"], 2), e.get("stop")
    risk = (fill - stop) * t["buy_qty"] if stop else 0
    t_in, t_out = (parse(buys[0]["transaction_time"]), parse(sells[-1]["transaction_time"])) if buys and sells else (None, None)
    reason = CACHE.get("exit_why", {}).pop(sym, "")      # set by close_owned when the bot closed it itself
    if not reason and sells:
        try:
            o = api("GET", f"{TRADE}/orders/{sells[-1]['order_id']}")
            kind = o.get("order_type") or o.get("type") or ""
            if kind.startswith("stop"):
                reason = "stop (b/e)" if stop and float(o.get("stop_price") or 0) > stop + 0.005 else "stop"
            elif kind == "limit":
                reason = "target"
            else:
                reason = "closed by hand / other"
        except Exception:
            reason = "target" if e.get("target") and out >= e["target"] - 0.005 else "stop" if stop and out <= stop + 0.005 else "unknown"
    tz = parse(e["time"]).tzinfo if e.get("time") else None
    exc = {}
    if t_in and t_out:
        try:                                             # record only: a failure leaves the six columns blank
            exc = excursion(trade_bars(sym, t_in), t_in, t_out, fill, stop)
        except Exception as ex:
            log(f"could not measure MAE/MFE for {sym}: {str(ex)[:100]}")
    return {**exc, "time": (t_out.astimezone(tz) if tz else t_out).isoformat() if t_out else S.get("now", ""), "type": "EXIT",
            "strategy": e.get("strategy"), "plan": e.get("plan"), "symbol": sym, "qty": round(t["sell_qty"], 4),
            "limit": e.get("entry"), "stop": stop, "target": e.get("target"), "entry_fill": round(fill, 4), "exit": round(out, 4),
            "pnl": pnl, "r": round(pnl / risk, 2) if risk > 0 else "", "reason": reason,
            "hold_min": round((t_out - t_in).total_seconds() / 60, 1) if t_in and t_out else ""}


def trade_bars(sym, t_in):
    """1-minute bars from the entry minute on (Moomoo, else Alpaca). Not cached: get_bars' cache starts at the open."""
    start = t_in.replace(second=0, microsecond=0)
    bars = mm_call(MM.bars_1m, sym, start)
    if bars is None:
        bars = api("GET", f"{DATA}/v2/stocks/{sym}/bars",
                   params={"timeframe": "1Min", "start": start.isoformat(), "limit": 1000, "feed": FEED}).get("bars") or []
    return bars


def excursion(bars, t_in, t_out, fill, stop):
    """MAE / MFE of a finished long trade (2026-11-15, record only): the lowest low and highest high of the 1-minute bars
    from the entry minute to the exit minute, both included, vs the average fill. In R (per-share risk = fill - stop)
    and in %, plus minutes after the entry when each extreme came first. Approximate: the entry minute's bar can hold
    prices from before the fill, and the exit minute's bar prices from after the exit."""
    t0, t1 = t_in.replace(second=0, microsecond=0), t_out.replace(second=0, microsecond=0)
    bs = [(parse(b["t"]), b) for b in bars]
    bs = [(t, b) for t, b in bs if t0 <= t <= t1]
    if not bs or not fill:
        return {}
    lo_t, lo = min(((t, b["l"]) for t, b in bs), key=lambda x: x[1])
    hi_t, hi = max(((t, b["h"]) for t, b in bs), key=lambda x: x[1])
    risk = fill - stop if stop and fill > stop else None
    mins = lambda t: round(max((t - t0).total_seconds() / 60, 0), 1)
    return {"mae_r": round((lo - fill) / risk, 2) if risk else "", "mfe_r": round((hi - fill) / risk, 2) if risk else "",
            "mae_pct": round((lo / fill - 1) * 100, 2), "mfe_pct": round((hi / fill - 1) * 100, 2),
            "mae_min": mins(lo_t), "mfe_min": mins(hi_t)}


def heat(c):
    """0-100 ranking score shown on the dashboard; also decides which ready setup is bought first."""
    s = min(c.get("gain") or 0, 100) / 100 * 35
    s += min(c.get("rvol") or 0, 10) / 10 * 25
    age = c.get("news_age")
    s += 15 if age is not None and age <= 2 else 8 if age is not None and age <= 8 else 3 if c.get("news") else 0
    s += {"setup": 25, "forming": 12, "ready": 25, "entered": 25}.get(c.get("stage"), 0)
    if c.get("float"):
        s += (1 - min(c["float"], 20) / 20) * 8                  # the lower the float the cleaner the squeeze
    return int(round(min(s, 100)))


# ---------------- orders and bookkeeping ----------------
def close_owned(positions, reason, only=None):
    for sym in list(S["owned"]):
        if only and sym not in only:
            continue
        if sym in positions:
            if DRY_RUN:
                log(f"[dry run] would close {sym}: {reason}")
                S["owned"].remove(sym)
                continue
            for o in api("GET", f"{TRADE}/orders", params={"status": "open", "symbols": sym}):
                api("DELETE", f"{TRADE}/orders/{o['id']}")
            try:
                api("DELETE", f"{TRADE}/positions/{sym}")
                log(f"CLOSE {sym}: {reason}")
                CACHE.setdefault("exit_why", {})[sym] = reason       # for the journal's EXIT row
            except RuntimeError as e:
                log(f"close {sym} failed, will retry: {e}")
                continue
        S["owned"].remove(sym)
        S["track"].pop(sym, None)
    save()


def day_pnl(day, positions):
    """Dollar P&L of everything this bot traded today: cash flow from fills + open position value.
    Returns None while the fill list is still catching up (shares don't add up yet); keep the last value then."""
    if not S["traded"]:
        return 0.0
    fills = api("GET", f"{TRADE}/account/activities/FILL", params={"date": day})
    total = 0.0
    for sym in S["traded"]:
        t = fill_totals(fills, sym)
        if t["n"] and not fills_settled(t, positions, sym):
            return None
        total += t["sell_amt"] - t["buy_amt"]
        if sym in positions:
            total += float(positions[sym]["market_value"])
    return round(total, 2)


def spread_ok(sym):
    if not CHECK_SPREAD:
        return True, ""
    try:
        q = mm_call(MM.quote, sym) or api("GET", f"{DATA}/v2/stocks/{sym}/quotes/latest", params={"feed": FEED}).get("quote") or {}
        ap, bp = float(q.get("ap") or 0), float(q.get("bp") or 0)
    except Exception:
        ap = bp = 0
    if ap <= 0 or bp <= 0 or ap < bp:                 # no usable quote
        return (not SPREAD_NEEDS_QUOTE), "no usable bid/ask quote"
    pct = (ap - bp) / ((ap + bp) / 2) * 100
    CACHE.setdefault("spread", {})[sym] = round(pct, 2)
    cents = (ap - bp) * 100
    return (pct <= MAX_SPREAD_PCT and (not MAX_SPREAD_CENTS or cents <= MAX_SPREAD_CENTS + 1e-9)), f"spread {pct:.1f}% / {cents:.0f} cents"


def enter(sym, c, setup, price, today, now, name=None):
    name = name or S["strategy"]
    ok, why = spread_ok(sym)
    if not ok:
        return f"spread too wide ({why})"
    entry = round(max(price, setup["trigger"]) * (1 + LIMIT_SLIPPAGE_PCT / 100), 2)
    risk = round(entry - setup["stop"], 2)
    bad = stop_ok(entry, risk)
    if bad:
        return bad
    size_risk = risk + setup["stop"] * STOP_SLIP_SIZE_PCT / 100   # leave room for the stop filling worse
    qty = min(int(MAX_LOSS_PER_TRADE // size_risk), int(pos_cap(name) // entry))
    if qty < 1:
        return f"risk ${risk}/share too big for a ${MAX_LOSS_PER_TRADE:.0f} max loss"
    plan = exit_plan(None if name == "halt" else c.get("news"))
    legs = split_legs(qty, entry, risk, plan, setup.get("target_dist"))
    stop = setup["stop"]
    desc = " + ".join(f"{q} sh -> {tp:.2f} ({r})" for r, q, tp in legs)
    plan_name = "halt" if plan["halt"] else "scale" if len(legs) > 1 else "single"
    orders = []
    if DRY_RUN:
        log(f"[dry run] would BUY {qty} {sym} limit {entry} [{name}{' ' + setup['pattern'] if setup.get('pattern') else ''}, {plan_name} exit] stop {stop:.2f}, "
            f"targets {desc}, move {setup['surge_pct']}%, heat {c.get('score')}")
    else:
        try:
            for role, q, tp in legs:
                body = {"symbol": sym, "qty": str(q), "side": "buy", "type": "limit", "limit_price": f"{entry:.2f}",
                        "time_in_force": "day", "order_class": "bracket",
                        "client_order_id": f"mom-{sym}-{today}-{now:%H%M%S}-{role}",   # unique even when a try is retried
                        "take_profit": {"limit_price": f"{tp:.2f}"}, "stop_loss": {"stop_price": f"{stop:.2f}"}}
                o = api("POST", f"{TRADE}/orders", json=body)
                orders.append({"id": o["id"], "role": role, "qty": q, "stop": stop, "tp": tp, "limit": entry})
        except Exception as ex:
            if not orders:
                raise                                    # nothing was placed: nothing to track
            log(f"second half of the {sym} entry failed ({ex}); continuing with {len(orders)} order(s)")
        S["pending"][sym] = {"orders": orders, "t": now.isoformat(), "rps": risk, "plan": plan}
        log(f"BUY {qty} {sym} limit {entry} [{name}, {plan_name} exit] stop {stop:.2f}, targets {desc}")
    S["tries"][sym] = S["tries"].get(sym, 0) + 1
    if sym not in S["traded"]:
        S["traded"].append(sym)
    rec = {"symbol": sym, "qty": qty, "entry": entry, "stop": stop, "target": legs[0][2],
           "target2": legs[1][2] if len(legs) > 1 and plan["tp2_r"] else None, "rps": risk,
           "risk": round(qty * risk, 2), "time": now.isoformat(), "strategy": name, "plan": plan_name}
    S["entries"].append(rec)
    jrow = {"time": now.isoformat(), "type": "ENTRY" + (" (dry run)" if DRY_RUN else ""), "strategy": name,
            "pattern": setup.get("pattern"), "plan": plan_name, "symbol": sym, "qty": qty, "limit": entry, "stop": stop, "target": rec["target"],
            "target2": rec["target2"], "score": c.get("score"), "surge_pct": setup["surge_pct"],
            "retrace": setup["retrace"], "rvol": c.get("rvol"), "float_m": c.get("float"),
            "spread_pct": CACHE.get("spread", {}).get(sym), "gain_pct": round(c.get("gain") or 0, 1), "headline": c.get("news")}
    if DRY_RUN:
        journal(jrow)
    else:                                            # 2026-11-18: real ENTRY row only once a fill is confirmed
        S["pending"][sym]["journal"] = jrow          # (written in the pending check; an unfilled order gets none)
    try:
        shadow_mirror(sym, name, setup, price, today, now, c)    # record only: the same entry, replayed by the rule book
    except Exception as ex:
        log(f"mirror record for {sym} skipped: {str(ex)[:80]}")
    save()
    return None


def retarget(sym, got):
    """2026-11-18 (TARGET_FROM_FILL): a fill better than the limit moves that bracket's take-profit down by the same
    cents, so the target is target-R from the real entry, like the break-even move and the rule book. Never moves up;
    a failure (e.g. the target already filled) only logs."""
    for od in got:
        if not od.get("tp_leg") or not od.get("tp") or not od.get("limit"):
            continue
        shift = round(od["limit"] - od["fill"], 2)
        new = round(od["tp"] - shift, 2)
        if shift < 0.01 or new <= od["fill"] + 0.01:
            continue
        try:
            o = api("PATCH", f"{TRADE}/orders/{od['tp_leg']}", json={"limit_price": f"{new:.2f}"})
            log(f"{sym} {od['role']} target moved {od['tp']:.2f} -> {new:.2f} (filled {od['fill']:.2f}, limit {od['limit']:.2f})")
            od["tp"], od["tp_leg"] = new, (o or {}).get("id") or od["tp_leg"]
        except Exception as ex:
            log(f"could not move {sym} {od['role']} target to {new:.2f}: {str(ex)[:100]}")


def shadow_mirror(sym, name, setup, price, day, now, c):
    """A shadow record of the SAME entry the real bot just placed, as strategy "<name>_live" in shadow_live.csv:
    same stock, same minute, same stop, but shadow fills and the rule-book exit. The plain shadow record of the live
    strategy is not a mirror (it also takes no-news stocks, has its own one-position slot and looks a few seconds
    earlier), so only this one shows what real fills and exits cost against the rules."""
    if not SHADOW:
        return
    entry = round(max(price, setup["trigger"]) * (1 + SHADOW_SLIP_PCT / 100), 3)
    risk = entry - setup["stop"]
    qty = min(int(MAX_LOSS_PER_TRADE // risk), int(pos_cap(name) // entry)) if risk > 0 else 0
    if qty < 1:
        return
    plan = {"scale": False, "halt": False, "tp1_r": TARGET_R, "frac": 1.0, "tp2_r": 0.0, "trail_r": 0.0}
    target = split_legs(qty, entry, risk, plan, setup.get("target_dist"))[0][2]
    t_entry = now.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    S["shadow_open"].append({"day": day, "strategy": name + "_live", "pattern": setup.get("pattern", ""), "symbol": sym,
                             "t": now.isoformat(), "t_entry": t_entry.isoformat(), "entry": entry, "stop": setup["stop"],
                             "target": target, "qty": qty, "risk": round(risk, 4), "rvol": c.get("rvol"), "float": c.get("float"),
                             "gain": round(c.get("gain") or 0, 1), "spread": CACHE.get("spread", {}).get(sym),
                             "headline": c.get("news")})


# ---------------- AI news labels (LOG ONLY: never blocks, delays or resizes a trade) ----------------
LABEL_COLS = ["time", "day", "symbol", "gain_pct", "category", "real_catalyst", "explains_move", "reason", "headline",
              "heads", "model", "ms", "key"]
_LBL = {"q": queue.Queue(maxsize=200), "seen": set(), "tries": {}, "day": "", "n": 0, "off": "", "thread": None, "warned": set()}


def ai_label(sym, day):
    """Today's newest AI news label for a stock ({category, real, explains, reason}) or None. Since 2026-11-17 the bot
    READS labels: AI_PRIORITY checks AI-rated stocks first (re-order only) and dipai buys only AI-rated stocks."""
    L = _LBL.setdefault("labels", {})
    if L.get("_day") != day:                              # new day or a restart: reload today's labels from sceptic.csv
        L.clear()
        L["_day"] = day
        try:
            if os.path.exists(SCEPTIC_FILE):
                with open(SCEPTIC_FILE, encoding="utf-8", newline="") as f:
                    for r in csv.DictReader(f):
                        if r.get("day") == day:
                            L[r["symbol"]] = {"category": r.get("category", ""), "real": r.get("real_catalyst") == "True",
                                              "explains": r.get("explains_move") == "True", "reason": r.get("reason", "")}
        except Exception as ex:
            _label_warn(f"could not read {SCEPTIC_FILE}: {str(ex)[:80]}")
    return L.get(sym)


AI_REAL = {"earnings_beat", "fda_or_trial", "contract_or_deal", "buyout", "product_or_patent"}   # = sceptic.REAL


def ai_ok(sym, day):
    """True when the AI rated this stock's company news a real catalyst today. Both must agree: real_catalyst = true
    AND one of the five real categories (the model once said real_catalyst true for an analyst note, LXEO 2026-11-16)."""
    lb = ai_label(sym, day)
    return bool(lb and lb["real"] and lb["category"] in AI_REAL)


def _label_warn(msg):
    if msg not in _LBL["warned"]:                         # each kind of problem is logged once, not every cycle
        _LBL["warned"].add(msg)
        log(f"[news label] {msg}")


def label_news(sym, gain, now, day):
    """Queues this stock's company headlines for an AI news label (sceptic.py chain: Groq gpt-oss-120b, then NVIDIA NIM,
    then Gemini if the one before fails; the "model" column says who answered). Called for real and
    shadow candidates that passed the stock-pick filters. Returns at once: a background thread asks the AI and writes
    sceptic.csv. One label per stock, day and headline set. Read back by ai_label() (since 2026-11-17: AI_PRIORITY
    order and dipai's stock pick); it never blocks, delays or resizes the main strategy's trades."""
    if not SCEPTIC_LABELS or _LBL["off"]:
        return
    try:
        if not any(os.environ.get(k) for k in ("GROQ_API_KEY", "NVIDIA_API_KEY", "GEMINI_API_KEY")):
            _LBL["off"] = "no AI key is set"
            _label_warn("off: none of GROQ_API_KEY / NVIDIA_API_KEY / GEMINI_API_KEY is set (trading is not affected)")
            return
        heads, raw = [], []
        for it in sorted((CACHE["news"].get(sym) or {}).get("items") or [], key=lambda x: parse(x["t"]), reverse=True):
            t = parse(it["t"])
            if t > now or now - t > dt.timedelta(hours=NEWS_HOURS):
                continue
            if GENERIC_NEWS.search(it["h"]) or (it.get("n") or 0) > MAX_NEWS_SYMBOLS:
                continue                                  # company news only, the same rule as pick_news
            raw.append(it["t"] + it["h"])
            heads.append({"age_h": round((now - t).total_seconds() / 3600, 1), "h": it["h"], "summary": it.get("s") or ""})
        if not heads:
            return
        if _LBL["day"] != day:                            # new trading day (or first call): what is already in the file
            done = set()
            if os.path.exists(SCEPTIC_FILE):
                with open(SCEPTIC_FILE, encoding="utf-8", newline="") as f:
                    done = {r.get("key", "") for r in csv.DictReader(f) if r.get("day") == day}
            _LBL.update(day=day, seen=done, n=len(done), tries={})
        key = f"{sym}|{day}|{hashlib.sha1('|'.join(raw).encode('utf-8')).hexdigest()[:12]}"
        if key in _LBL["seen"]:
            return
        if _LBL["n"] >= SCEPTIC_MAX_PER_DAY:
            _label_warn(f"daily limit of {SCEPTIC_MAX_PER_DAY} labels reached on {day}")
            return
        _LBL["seen"].add(key)
        _LBL["n"] += 1
        _LBL["q"].put_nowait({"key": key, "sym": sym, "day": day, "time": now.isoformat(), "gain": round(gain, 1),
                              "heads": heads, "name": CACHE.get("name", {}).get(sym, "")})
        if _LBL["thread"] is None:
            _LBL["thread"] = threading.Thread(target=_label_worker, daemon=True)
            _LBL["thread"].start()
    except Exception as ex:                               # a label problem must never reach the trading code
        _label_warn(f"skipped: {str(ex)[:100]}")


def _label_worker():
    try:
        os.environ.setdefault("SCEPTIC_PROVIDER", "chain")
        import sceptic
        if sceptic.PROVIDER == "chain":
            log(f"[news label] AI chain: {' -> '.join(sceptic.chain_keys()) or 'no keys'} (priority + dipai picks)" if AI_PRIORITY or DIPAI_TRADE else
                f"[news label] AI chain: {' -> '.join(sceptic.chain_keys()) or 'no keys'} (log only)")
    except Exception as ex:
        _LBL["off"] = str(ex)[:100]
        _label_warn(f"off: sceptic.py could not be loaded ({_LBL['off']})")
        return
    while True:
        job = _LBL["q"].get()
        try:
            words = sceptic.name_words(job["name"])
            heads = [dict(h, h=sceptic.hide_names(h["h"], job["sym"], words),
                          summary=sceptic.hide_names(h["summary"], job["sym"], words)) for h in job["heads"]]
            g = sceptic.grade(sceptic.build_message(heads, job["gain"]))
            if not g.get("ok"):
                n = _LBL["tries"][job["key"]] = _LBL["tries"].get(job["key"], 0) + 1
                if n < 2:
                    _LBL["seen"].discard(job["key"])      # one more try at the next news refresh
                _label_warn(f"AI call failed: {g.get('reason', '')[:100]}")
                continue
            new = not os.path.exists(SCEPTIC_FILE)
            with open(SCEPTIC_FILE, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=LABEL_COLS)
                if new:
                    w.writeheader()
                w.writerow({"time": job["time"], "day": job["day"], "symbol": job["sym"], "gain_pct": job["gain"],
                            "category": g["category"], "real_catalyst": g["real_catalyst"], "explains_move": g["explains_move"],
                            "reason": g["reason"], "headline": job["heads"][0]["h"], "heads": len(job["heads"]),
                            "model": g.get("model", ""), "ms": g.get("ms", ""), "key": job["key"]})
            ai_label(job["sym"], job["day"])                  # make sure today's memory is loaded, then add this one
            _LBL["labels"][job["sym"]] = {"category": g["category"], "real": g["real_catalyst"] is True,
                                          "explains": g["explains_move"] is True, "reason": g["reason"]}
            if g.get("fallback"):
                _label_warn(f"fallback used ({g['fallback'][:100]})")
            log(f"[news label] {job['sym']}: {g['category']}{' (REAL catalyst: priority)' if ai_ok(job['sym'], job['day']) else ''} "
                f"via {g.get('model', '').split(':')[0]}")
        except Exception as ex:
            _label_warn(f"skipped {job['sym']}: {str(ex)[:100]}")


# ---------------- shadow mode ----------------
def shadow_exit(bars, t_entry, entry, stop, target, risk, flat_at, now, final=False, be_r=None):
    """Replays the COMPLETED 1-minute bars after a shadow entry with the same single-exit rules as the backtest
    (stop wins inside a bar, break-even at +1R, time stop, flat before the close).
    Returns (exit price, exit time, reason) or None while the trade is still open."""
    be_r = BREAKEVEN_AT_R if be_r is None else be_r
    cur, hwm, last, first = stop, entry, None, True
    for b in bars:
        t0 = parse(b["t"])
        if t0 < t_entry:
            continue
        t1 = t0 + dt.timedelta(minutes=1)
        if t1 > now:
            break
        last = (b, t1)
        if not first and b["o"] <= cur:
            return b["o"], t1, "stop (gap)"
        if b["l"] <= cur:
            return cur * (1 - SHADOW_SLIP_PCT / 100), t1, "stop" if cur <= stop + 0.005 else "stop (b/e)"
        if b["h"] >= target:
            return target, t1, "target"
        hwm = max(hwm, b["h"])
        if be_r and hwm >= entry + be_r * risk:
            cur = max(cur, entry + 0.01)
        if t0 - t_entry >= dt.timedelta(minutes=MAX_HOLD_MIN):
            return b["c"], t1, "time"
        if t1 >= flat_at:
            return b["c"], t1, "close"
        first = False
    if final and last:
        return last[0]["c"], last[1], "end of day"
    return None


SHADOW_COLS = ["day", "strategy", "pattern", "symbol", "entry_time", "exit_time", "entry", "stop", "target", "exit", "qty", "pnl", "r",
               "reason", "live", "rvol", "float_m", "gain_pct", "spread_pct", "headline"]


def shadow_log(row, path=None):
    path = path or SHADOW_FILE
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SHADOW_COLS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in SHADOW_COLS})


def shadow_resolve(now, t_open, flat_at, day, final=False):
    keep = []
    for r in S["shadow_open"]:
        if r["day"] != day:
            log(f"shadow trade {r['strategy']} {r['symbol']} from {r['day']} was never resolved (bot was not running at the close)")
            continue
        res = shadow_exit(get_bars(r["symbol"], t_open, now), parse(r["t_entry"]), r["entry"], r["stop"], r["target"], r["risk"],
                          flat_at, now, final, SHADOW_BREAKEVEN.get(r["strategy"], BREAKEVEN_AT_R))
        if res is None:
            keep.append(r)
            continue
        px, t1, why = res
        pnl = round((px - r["entry"]) * r["qty"], 2)
        mirror = r["strategy"].endswith("_live")         # a real entry's rule-book twin: own file, no shadow day limits
        if not mirror:
            d = S["shadow_day"].setdefault(r["strategy"], {"n": 0, "pnl": 0.0})
            d["pnl"] = round(d["pnl"] + pnl, 2)
        shadow_log({"day": day, "strategy": r["strategy"], "pattern": r.get("pattern"), "symbol": r["symbol"], "entry_time": r["t"],
                    "exit_time": t1.astimezone(parse(r["t"]).tzinfo).isoformat(), "entry": r["entry"], "stop": r["stop"], "target": r["target"], "exit": round(px, 3),
                    "qty": r["qty"], "pnl": pnl, "r": round(pnl / (r["qty"] * r["risk"]), 2), "reason": why,
                    "live": r["strategy"] == S["strategy"], "rvol": r.get("rvol"), "float_m": r.get("float"),
                    "gain_pct": r.get("gain"), "spread_pct": r.get("spread"), "headline": r.get("headline")},
                   MIRROR_FILE if mirror else SHADOW_FILE)
        log(f"[shadow] {r['strategy']} {r['symbol']} closed {why}: {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
    S["shadow_open"] = keep
    save()


def _shadow_symbol(sym, price, gain, elig, profs, picks, now, cal, t_open):
    if not tradable(sym):
        return
    fl = get_float_m(sym)
    nw = get_news(sym, now)
    if SEC_CHECK and sec_check(sym, now)[0]:
        return                                           # same SEC rule as the live entries
    rv = None
    for name in elig:
        P = profs[name]
        if (fl is None and (REQUIRE_FLOAT or P["need_float"])) or (fl is not None and P["max_float"] and fl > P["max_float"]):
            continue
        if nw["dil"] or (REQUIRE_NEWS and not nw["headline"]):
            continue
        if rv is None:
            rv = rvol(sym, cal["date"], now) or 0
        if rv < P["min_rvol"]:
            continue
        label_news(sym, gain, now, cal["date"])              # AI news label (once per stock and headline set)
        if P["need_ai"] and not ai_ok(sym, cal["date"]):
            continue                                          # dipai: only stocks the AI rated a real catalyst
        picks[name] += 1
        if P["top_picks"] and picks[name] > P["top_picks"]:
            continue
        if f"{name}|{sym}" in S["shadow_keys"]:
            continue
        d = S["shadow_day"].setdefault(name, {"n": 0, "pnl": 0.0})
        if d["n"] >= MAX_ENTRIES_PER_DAY or d["pnl"] <= -DAILY_LOSS_LIMIT or d["pnl"] >= DAILY_PROFIT_GOAL:
            continue
        if any(r["strategy"] == name for r in S["shadow_open"]):
            continue                                          # one position at a time, like the real bot
        bars = get_bars(sym, t_open, now)
        done = [b for b in bars if parse(b["t"]) + dt.timedelta(minutes=1) <= now]
        if not done or now - parse(done[-1]["t"]) > dt.timedelta(minutes=5):
            continue
        if (SKIP_HALTED or name == "halt") and ((name != "halt" and looks_halted(nw["headline"], done, now))
                                                or mm_call(MM.halted, sym)):
            continue
        setup, _, _ = detect(name, done, t_open, now)
        if not setup or (P["need_dryup"] and not setup["dryup"]):
            continue
        vw = vwap(done)
        px = last_price(sym)
        if P["above_vwap"] and vw and px <= vw:
            continue
        if px <= setup["trigger"] or px > setup["trigger"] * (1 + P["max_chase"] / 100):
            continue
        ok, _ = spread_ok(sym)
        if not ok:
            continue
        entry = round(max(px, setup["trigger"]) * (1 + SHADOW_SLIP_PCT / 100), 3)
        risk = entry - setup["stop"]
        if stop_ok(entry, risk):
            continue
        qty = min(int(MAX_LOSS_PER_TRADE // risk), int(pos_cap(name) // entry))
        if qty < 1:
            continue
        plan = {"scale": False, "halt": False, "tp1_r": TARGET_R, "frac": 1.0, "tp2_r": 0.0, "trail_r": 0.0}
        target = split_legs(qty, entry, risk, plan, setup.get("target_dist"))[0][2]
        t_entry = now.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
        S["shadow_open"].append({"day": cal["date"], "strategy": name, "pattern": setup.get("pattern", ""), "symbol": sym,
                                 "t": now.isoformat(), "t_entry": t_entry.isoformat(), "entry": entry, "stop": setup["stop"],
                                 "target": target, "qty": qty, "risk": round(risk, 4), "rvol": round(rv, 1), "float": fl,
                                 "gain": round(gain, 1), "spread": CACHE.get("spread", {}).get(sym), "headline": nw["headline"]})
        S["shadow_keys"].append(f"{name}|{sym}")
        d["n"] += 1
        log(f"[shadow] {name} would BUY {qty} {sym} at {entry} (stop {setup['stop']:.2f}, target {target:.2f})")
        save()


def shadow_scan(gainers, now, cal, t_open):
    m_open = (now - t_open).total_seconds() / 60
    if not SHADOW or m_open < WAIT_AFTER_OPEN_MIN or m_open > ENTRY_UNTIL_MIN:
        return
    profs = {n: prof(n) for n in STRATEGIES if n != "halt"}   # halt has its own pass: shadow_halt, below
    picks, seen, scanned, scanned_side = {n: 0 for n in STRATEGIES}, set(), 0, 0
    for g in gainers:
        try:
            sym, price, gain = g["symbol"], float(g["price"]), float(g["percent_change"])
        except (KeyError, TypeError, ValueError):
            continue
        elig = [n for n, P in profs.items() if P["min_price"] <= price <= P["max_price"] and gain >= P["min_gain"]]
        if sym in seen or not elig:
            continue
        seen.add(sym)
        if not g.get("manual"):                          # focus picks do not use up the top-gainer slots
            main = [n for n in elig if n not in SIDE_STRATEGIES]
            if main:                                     # the main strategies keep their own 12 slots...
                scanned += 1
                if scanned > SHADOW_MAX_CANDS:
                    elig = [n for n in elig if n in SIDE_STRATEGIES]
            if len(main) < len(elig):                    # ...and dipai (any price) has its own DIPAI_MAX_CANDS
                scanned_side += 1
                if scanned_side > DIPAI_MAX_CANDS:
                    elig = main if scanned <= SHADOW_MAX_CANDS else []
            if not elig:
                continue
        try:
            _shadow_symbol(sym, price, gain, elig, profs, picks, now, cal, t_open)
        except Exception as ex:
            if sym not in CACHE.setdefault("shadow_err", set()):
                CACHE["shadow_err"].add(sym)
                log(f"shadow mode skipped {sym}: {str(ex)[:80]}")
    shadow_halt(gainers, now, cal, t_open)
    shadow_flush(now, cal, t_open)


def shadow_flush(now, cal, t_open):
    """halt_flush's shadow record (2026-11-11, loosened): every stock halted today (not T12 / H10) that has resumed, entered
    on the break above the post-resume high (find_halt_flush). One entry per stock per day. Uses the halt float cap and spread check.
    Logs only: it never places an order. Fills assume HT_FLUSH_SLIP_PCT of reopen slippage (a guess)."""
    if not HT_FLUSH_SHADOW or any(r["strategy"] == "halt_flush" for r in S["shadow_open"]):
        return
    counts, resumed = halts_today(now)
    bad = bad_halt_syms(now)
    P = prof("halt")
    for sym, n in counts.items():
        if sym in bad or f"halt_flush|{sym}" in S["shadow_keys"] or sym in S["owned"]:
            continue
        try:
            fl = get_float_m(sym)
            if fl is None or fl > HT_MAX_FLOAT_M:
                continue
            bars = get_bars(sym, t_open, now)
            done = [b for b in bars if parse(b["t"]) + dt.timedelta(minutes=1) <= now]
            if not done or now - parse(done[-1]["t"]) > dt.timedelta(minutes=5):
                continue
            setup, _, _ = find_halt_flush(done)
            if not setup:
                continue
            px = last_price(sym)
            if px is None or px <= setup["trigger"] or px > setup["trigger"] * (1 + MAX_CHASE_PCT / 100):
                continue
            ok, _ = spread_ok(sym)
            if not ok:
                continue
            entry = round(max(px, setup["trigger"]) * (1 + HT_FLUSH_SLIP_PCT / 100), 3)
            risk = entry - setup["stop"]
            if stop_ok(entry, risk):
                continue
            qty = min(int(MAX_LOSS_PER_TRADE // risk), int(pos_cap("halt") // entry))
            if qty < 1:
                continue
            plan = exit_plan("halt")                              # halt profile: the video's quick scale-out and trail
            target = split_legs(qty, entry, risk, plan)[0][2]
            t_entry = now.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
            S["shadow_open"].append({"day": cal["date"], "strategy": "halt_flush", "pattern": "flush after resume",
                                     "symbol": sym, "t": now.isoformat(), "t_entry": t_entry.isoformat(), "entry": entry,
                                     "stop": setup["stop"], "target": target, "qty": qty, "risk": round(risk, 4),
                                     "rvol": None, "float": fl, "gain": None, "spread": None, "headline": "halt flush"})
            S["shadow_keys"].append(f"halt_flush|{sym}")
            log(f"[shadow] halt_flush {sym} entered at {entry}, stop {setup['stop']}, target {target}")
            return                                                # one position at a time, like the real bot
        except Exception as ex:
            if sym not in CACHE.setdefault("shadow_err", set()):
                CACHE["shadow_err"].add(sym)
                log(f"halt_flush shadow skipped {sym}: {str(ex)[:80]}")


def shadow_halt(gainers, now, cal, t_open):
    """halt's shadow record, on the same stocks as halt_scan (every gainer plus the resumed stocks on Nasdaq's list) and with
    its 2-halt rule. Runs whatever the kill switch, pause or daily limits say, so halt keeps a record when it cannot trade.
    Logs only: it never places an order."""
    if any(r["strategy"] == "halt" for r in S["shadow_open"]):
        return                                           # one position at a time, like the real bot
    P, seen, lookups, picks = prof("halt"), set(), 0, {"halt": 0}
    counts, resumed = halts_today(now) if HT_HALT_LIST else ({}, [])
    bad = bad_halt_syms(now)
    try:
        gainers = manual_movers(resumed[-30:]) + gainers
    except Exception as ex:
        log(f"halted stocks skipped (shadow): {str(ex)[:80]}")
    for g in gainers:
        try:
            sym, price, gain = g["symbol"], float(g["price"]), float(g["percent_change"])
        except (KeyError, TypeError, ValueError):
            continue
        if sym in seen or not P["min_price"] <= price <= P["max_price"] or gain < P["min_gain"]:
            continue
        seen.add(sym)
        if counts.get(sym, 0) >= 2 or sym in bad or f"halt|{sym}" in S["shadow_keys"]:
            continue
        if sym not in FLOATS and sym not in CACHE["float"]:
            lookups += 1
            if lookups > HT_FLOAT_PER_CYCLE:
                continue                                 # its float is looked up on a later cycle
        try:
            fl = get_float_m(sym)
            if fl is None or fl > P["max_float"]:
                continue                                 # checked first: news and SEC calls only for stocks that can qualify
            _shadow_symbol(sym, price, gain, ["halt"], {"halt": P}, picks, now, cal, t_open)
            if any(r["strategy"] == "halt" for r in S["shadow_open"]):
                return
        except Exception as ex:
            if sym not in CACHE.setdefault("shadow_err", set()):
                CACHE["shadow_err"].add(sym)
                log(f"shadow mode skipped {sym}: {str(ex)[:80]}")


_SH = {}


def shadow_summary():
    """Per-strategy totals from shadow.csv (and shadow_pre.csv as pre_n / pre_w / pre_pnl), for the dashboard."""
    out = {k: dict(v, open=sum(1 for r in S["shadow_open"] if r["strategy"] == k)) for k, v in _totals(SHADOW_FILE).items()}
    if SHADOW_PRE:
        for k, v in _totals(PRE_SHADOW_FILE).items():
            out[k].update(pre_n=v["n"], pre_w=v["w"], pre_pnl=v["pnl"], pre_open=sum(1 for r in S["pre"]["open"] if r["strategy"] == k))
    return out


def _totals(path):
    try:
        st = os.stat(path)
        sig = (st.st_mtime, st.st_size, S["day"])
    except OSError:
        sig = None
    hit = _SH.get(path)
    if not hit or sig != hit[0]:
        out = {n: {"n": 0, "w": 0, "pnl": 0.0, "today_n": 0, "today_pnl": 0.0} for n in STRATEGIES}
        if sig:
            with open(path, encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    o = out.get(r["strategy"])
                    if not o:
                        continue
                    pnl = float(r["pnl"] or 0)
                    o["n"] += 1
                    o["w"] += pnl > 0
                    o["pnl"] = round(o["pnl"] + pnl, 2)
                    if r["day"] == S["day"]:
                        o["today_n"] += 1
                        o["today_pnl"] = round(o["today_pnl"] + pnl, 2)
        _SH[path] = hit = (sig, out)
    return hit[1]


def get_bars(sym, t_open, now):
    hit = CACHE["bars"].get(sym)
    if hit and (now - hit[0]).total_seconds() < 15:
        return hit[1]
    bars = mm_call(MM.bars_1m, sym, t_open)
    if bars is None:
        bars = api("GET", f"{DATA}/v2/stocks/{sym}/bars",
                   params={"timeframe": "1Min", "start": t_open.isoformat(), "limit": 1000, "feed": FEED}).get("bars") or []
        if DATA_COMPARE and DATA_SOURCE != "moomoo":
            data_compare(sym, bars, t_open, now)
    CACHE["bars"][sym] = (now, bars)
    return bars


# ---------------- data source: moomoo OpenD with Alpaca as the fallback (data_moomoo.py) ----------------
DATA_STATS = {"moomoo": 0, "alpaca": 0}


def mm_call(fn, *args):
    """fn(*args) from Moomoo when DATA_SOURCE is "moomoo", else None. None (any failure) means: use Alpaca for this call."""
    if DATA_SOURCE != "moomoo":
        return None
    try:
        v = fn(*args)
    except Exception:
        v = None
    DATA_STATS["moomoo" if v is not None else "alpaca"] += 1
    return v


def last_price(sym):
    px = mm_call(MM.last_price, sym)
    return px if px is not None else float(api("GET", f"{DATA}/v2/stocks/{sym}/trades/latest", params={"feed": FEED})["trade"]["p"])


DC_COLS = ["time", "symbol", "alpaca_bars", "moomoo_bars", "alpaca_missing", "alpaca_vol", "moomoo_vol", "close_diff_max_pct",
           "alpaca_spread_pct", "moomoo_spread_pct"]


def data_compare(sym, bars, t_open, now):
    """Compare mode: the same stock's completed 1-minute bars from Alpaca (what the bot used) and Moomoo, plus both
    spreads, at most once per stock every 5 minutes, to DATA_COMPARE_FILE. Never changes what the bot does."""
    seen = CACHE.setdefault("dc", {})
    if sym in seen and (now - seen[sym]).total_seconds() < 300:
        return
    seen[sym] = now
    try:
        mm, q = MM.bars_1m(sym, t_open), MM.quote(sym)
    except Exception:
        return
    if mm is None:
        return
    done = lambda bs: {b["t"]: b for b in bs if parse(b["t"]) + dt.timedelta(minutes=1) <= now}
    A, M = done(bars), done(mm)
    common = A.keys() & M.keys()
    diff = max((abs(A[t]["c"] / M[t]["c"] - 1) * 100 for t in common if M[t]["c"]), default=None)
    ms = None
    if q and q["ap"] > 0 and q["bp"] > 0 and q["ap"] >= q["bp"]:
        ms = round((q["ap"] - q["bp"]) / ((q["ap"] + q["bp"]) / 2) * 100, 3)
    new = not os.path.exists(DATA_COMPARE_FILE)
    with open(DATA_COMPARE_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=DC_COLS)
        if new:
            w.writeheader()
        w.writerow({"time": f"{et_naive(now):%Y-%m-%d %H:%M}", "symbol": sym, "alpaca_bars": len(A), "moomoo_bars": len(M),
                    "alpaca_missing": len(M.keys() - A.keys()), "alpaca_vol": sum(b["v"] for b in A.values()),
                    "moomoo_vol": sum(b["v"] for b in M.values()), "close_diff_max_pct": "" if diff is None else round(diff, 3),
                    "alpaca_spread_pct": CACHE.get("spread", {}).get(sym, ""), "moomoo_spread_pct": "" if ms is None else ms})


def data_state():
    """For the dashboard: where the market data comes from and whether OpenD is healthy."""
    use = DATA_SOURCE == "moomoo" or DATA_COMPARE
    h = MM.health() if use else {"ok": False, "note": "off", "subs": 0}
    return {"source": DATA_SOURCE, "compare": DATA_COMPARE, "moomoo_ok": h["ok"], "note": h["note"], "subs": h["subs"],
            "calls": dict(DATA_STATS)}


def focus_sync():
    """Drops the focus tag (and closed-market preview cards) of tickers no longer in the focus list."""
    syms = focus_symbols()
    for sym, c in list(S["cands"].items()):
        if c.get("focus") and sym not in syms:
            if c.get("preview"):
                del S["cands"][sym]
            else:
                c["focus"] = False
    return syms


def focus_edit(sym, add):
    """Adds or removes one ticker in the focus file (comments are kept). Returns '' or the reason it was refused."""
    sym = sym.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z.]{0,9}", sym):
        return "not a ticker"
    if not add and sym not in manual_symbols() and sym in auto_picks():
        S["pm"]["dismissed"].append(sym)                 # an auto pick: dismiss it for today
        save()
        focus_sync()
        log(f"Focus list: dismissed pre-market pick {sym}")
        return ""
    try:
        with open(MANUAL_FILE, encoding="utf-8-sig") as f:
            lines = [l.rstrip("\r\n") for l in f]
    except FileNotFoundError:
        lines = []
    keep = [l for l in lines if l.strip().upper() != sym]
    if add:
        if len(manual_symbols()) >= 30:
            return "the focus list is full (30)"
        keep.append(sym)
    with open(MANUAL_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(keep) + "\n")
    CACHE.pop("focus_preview", None)
    if add and not S.get("market_open"):
        focus_preview(dt.datetime.now(dt.timezone.utc))  # show the new card now, not on the next cycle
    focus_sync()
    log(f"Focus list: {'added' if add else 'removed'} {sym}")
    return ""


def focus_preview(now):
    """Market closed: show the focus list on the dashboard (last price, change from the previous close), once a minute."""
    syms = focus_sync()
    last = CACHE.get("focus_preview")
    if last and (now - last).total_seconds() < 60 and all(s in S["cands"] for s in syms):
        return
    CACHE["focus_preview"] = now
    try:
        movers = manual_movers(syms)
    except Exception as ex:
        log(f"focus list skipped: {str(ex)[:80]}")
        return
    found = {g["symbol"] for g in movers}
    for g in movers:
        S["cands"][g["symbol"]] = {"focus": True, "preview": True, "price": g["price"], "gain": g["percent_change"],
                                   "stage": "watching", "seen": now.isoformat(),
                                   "status": "market closed: checked with the radar from 3 minutes after the open"}
    for sym in syms:
        if sym not in found:
            S["cands"][sym] = {"focus": True, "preview": True, "gain": 0, "stage": "filtered", "seen": now.isoformat(),
                               "status": "no quote from Alpaca: check the ticker"}


def manual_symbols():
    try:
        with open(MANUAL_FILE, encoding="utf-8-sig") as f:   # utf-8-sig: Notepad may save with a BOM
            return [l.strip().upper() for l in f if l.strip() and not l.strip().startswith("#")]
    except FileNotFoundError:
        return []


def manual_movers(syms):
    out = []
    # plain tickers only (2026-11-22): one odd symbol from Nasdaq's halt list ("ALUB=") failed the whole snapshot request
    syms = [s for s in (syms or []) if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z]{1,2})?", str(s).strip().upper())]
    syms = [s.strip().upper() for s in syms]
    if not syms:
        return out
    snaps = api("GET", f"{DATA}/v2/stocks/snapshots", params={"symbols": ",".join(syms[:30]), "feed": FEED})
    for sym, s in snaps.items():
        try:
            price, prev = float(s["latestTrade"]["p"]), float(s["prevDailyBar"]["c"])
            out.append({"symbol": sym, "price": price, "percent_change": (price / prev - 1) * 100, "manual": True})
        except (KeyError, TypeError, ZeroDivisionError):
            continue
    return out


def evaluate(sym, price, gain, now, cal, t_open, positions):
    """Runs one candidate through every check. Returns (setup, last_price) when ready to buy, else None."""
    c = S["cands"].setdefault(sym, {})
    ck = {"price": True, "gain": True}
    P = prof()
    c.update(pillars=False, price=price, gain=gain, checks=ck, stage="filtered", seen=now.isoformat(), trigger=None, stop=None,
             target=None, target2=None, dist=None, setup=None)
    if sym in S["owned"] or sym in S["pending"]:
        c.update(stage="entered", status="in a trade")
        return None
    if S["tries"].get(sym, 0) >= MAX_TRIES_PER_SYMBOL:
        c["status"] = "max tries reached for today"
        return None
    if sym in positions:
        c["status"] = "you already hold it (not managed by the bot)"
        return None
    if not tradable(sym):
        c["status"] = "not tradable at Alpaca"
        return None
    fl = get_float_m(sym)
    c["float"] = fl
    ck["float"] = None if fl is None or not P["max_float"] else fl <= P["max_float"]
    if fl is None and REQUIRE_FLOAT:
        c["status"] = "float unknown (add it to floats.csv)"
        return None
    if fl is not None and P["max_float"] and fl > P["max_float"]:
        c["status"] = f"float too big ({fl:.1f}M)"
        return None
    n = get_news(sym, now)
    c["news"], c["news_age"] = n["headline"], n["age"]
    ck["news"] = bool(n["headline"])
    if n["dil"]:
        ck["news"] = False
        c["status"] = "a recent headline looks like an offering / dilution"
        return None
    if (REQUIRE_NEWS or REQUIRE_NEWS_LIVE) and not n["headline"]:
        c["status"] = "no company-specific news (market roundups are ignored)"
        return None
    if SEC_CHECK:
        bad, c["sec"] = sec_check(sym, now)
        if bad:
            c["status"] = f"SEC filing: {bad}"
            return None
    rv = rvol(sym, cal["date"], now)
    c["rvol"] = round(rv, 1) if rv else None
    ck["rvol"] = bool(rv and rv >= P["min_rvol"])
    if not ck["rvol"]:
        c["status"] = f"volume too light (rvol {c['rvol']}, needs {P['min_rvol']}x)"
        return None
    c["pillars"] = True                                  # passed every stock-pick pillar
    label_news(sym, gain, now, cal["date"])              # AI news label: returns at once; read back next cycle
    c["ai"] = ai_label(sym, cal["date"])                 # shown on the dashboard; AI_PRIORITY orders by it
    bars = get_bars(sym, t_open, now)
    c["spark"] = [round(b["c"], 3) for b in bars[-40:]]
    done = [b for b in bars if parse(b["t"]) + dt.timedelta(minutes=1) <= now]
    if not done or now - parse(done[-1]["t"]) > dt.timedelta(minutes=5):
        c["stage"], c["status"] = "watching", "no recent trades"
        c["score"] = heat(c)
        return None
    if SKIP_HALTED:
        bad = looks_halted(n["headline"], done, now) or ("Moomoo shows trading suspended" if mm_call(MM.halted, sym) else "")
        if bad:
            c["stage"], c["status"] = "filtered", bad + ": staying out"
            return None
    px = bars[-1]["c"]
    c["price"] = px
    vw = vwap(done)
    c["vwap"] = round(vw, 3) if vw else None
    ck["vwap"] = None if not vw else px > vw
    setup, why, flags = detect(S["strategy"], done, t_open, now)
    ck.update(flags)
    ck["dryup"] = setup["dryup"] if setup else None
    if not setup:
        c["stage"] = "forming" if why.startswith(("still running", "building")) else "watching"
        c["status"] = why
        c["score"] = heat(c)
        return None
    c.update(stage="setup", trigger=setup["trigger"], stop=setup["stop"], setup=setup)
    est_entry = setup["trigger"] * (1 + LIMIT_SLIPPAGE_PCT / 100)
    plan = exit_plan(c.get("news"))
    legs = split_legs(10, est_entry, est_entry - setup["stop"], plan, setup.get("target_dist"))
    c["target"] = legs[0][2]
    c["target2"] = legs[1][2] if len(legs) > 1 and plan["tp2_r"] else None
    c["plan"] = "halt" if plan["halt"] else "scale" if len(legs) > 1 else "single"
    c["dist"] = round((setup["trigger"] - px) / px * 100, 2)
    c["score"] = heat(c)
    if REQUIRE_VOLUME_DRYUP and not setup["dryup"]:
        c["status"] = "setup, but the volume condition is not met"
        return None
    if REQUIRE_ABOVE_VWAP and ck["vwap"] is False:
        c["status"] = f"setup, but below VWAP ({c['vwap']})"
        return None
    last = last_price(sym)
    c["price"] = last
    c["dist"] = round((setup["trigger"] - last) / last * 100, 2)
    if last <= setup["trigger"]:
        c["status"] = f"setup ready, buy above {setup['trigger']} ({c['dist']}% away)"
        return None
    if last > setup["trigger"] * (1 + MAX_CHASE_PCT / 100):
        c["status"] = "already broke out, not chasing"
        return None
    c["stage"], c["status"] = "ready", "BREAKOUT, placing order"
    c["score"] = heat(c)
    return setup, last


def _halt_log_row(day, sym, code, halt_time, resume_time):
    """One line per halt (and again when it resumes) in halt_log.csv: the raw data for judging halt rules later."""
    new = not os.path.exists(HALT_LOG_FILE)
    with open(HALT_LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["day", "symbol", "code", "halt_time", "resume_time"])
        w.writerow([day, sym, code, halt_time, resume_time])


def bad_halt_syms(now):
    """Symbols halted today with a code in HT_BAD_CODES (T12, H10): never bought, shadow or real."""
    halts_today(now)                                         # refreshes the list (once a minute)
    hit = CACHE.get("bad_halt", (None, set()))
    return hit[1] if hit[0] == et_naive(now).strftime("%m/%d/%Y") else set()


def halts_today(now):
    """{symbol: halts today} and the symbols that have resumed, from Nasdaq's public halt list (every US exchange, once a
    minute). Stocks still halted are left out of the second result: they cannot be bought. Unreachable = last good list."""
    hit = CACHE.get("halt_list")
    if hit and (now - hit[0]).total_seconds() < 60:
        return hit[1], hit[2]
    counts, resumed = (hit[1], hit[2]) if hit else ({}, [])
    try:
        r = requests.get("https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts", headers={"User-Agent": "MomentumBot"}, timeout=8)
        r.raise_for_status()
        day = et_naive(now).strftime("%m/%d/%Y")
        tag = lambda item, name: (re.search(rf"<ndaq:{name}>([^<]*)<", item) or [None, ""])[1].strip()
        counts, resumed = {}, []
        bad = set(CACHE.get("bad_halt", (None, set()))[1]) if CACHE.get("bad_halt", (None,))[0] == day else set()
        seen_log = CACHE.setdefault("halt_logged", set())
        for item in r.text.split("<item>")[1:]:
            if tag(item, "HaltDate") != day:
                continue
            sym = tag(item, "IssueSymbol")
            code = tag(item, "ReasonCode")
            counts[sym] = counts.get(sym, 0) + 1
            if code in HT_BAD_CODES:
                bad.add(sym)                                 # never bought, even after it resumes (see bad_halt_syms)
            key = f"{day}|{sym}|{tag(item, 'HaltTime')}|{code}|{tag(item, 'ResumptionTradeTime')}"   # a row again once it resumes
            if key not in seen_log:
                seen_log.add(key)
                _halt_log_row(day, sym, code, tag(item, "HaltTime"), tag(item, "ResumptionTradeTime"))
            if tag(item, "ResumptionTradeTime") and sym not in resumed and code not in HT_BAD_CODES:
                resumed.append(sym)
        CACHE["bad_halt"] = (day, bad)
        resumed = [x for x in resumed if not any(tag(i, "IssueSymbol") == x and tag(i, "HaltDate") == day
                                                 and not tag(i, "ResumptionTradeTime") for i in r.text.split("<item>")[1:])]
    except Exception as ex:
        log(f"Nasdaq halt list unavailable: {str(ex)[:80]}")
    CACHE["halt_list"] = (now, counts, resumed)
    return counts, resumed


def halt_scan(gainers, now, cal, t_open, positions):
    """Halt momentum runs beside the dashboard's strategy, at tiny size (pos_cap). True once an order went in."""
    if not HT_TRADE:
        return False
    P, seen, lookups = prof("halt"), set(), 0
    counts, resumed = halts_today(now) if HT_HALT_LIST else ({}, [])
    bad = bad_halt_syms(now)
    try:
        gainers = manual_movers(resumed[-30:]) + gainers  # any stock that halted today, top gainer or not
    except Exception as ex:
        log(f"halted stocks skipped: {str(ex)[:80]}")
    for g in gainers:
        try:
            sym, price, gain = g["symbol"], float(g["price"]), float(g["percent_change"])
        except (KeyError, TypeError, ValueError):
            continue
        if sym in seen or not P["min_price"] <= price <= P["max_price"] or gain < P["min_gain"]:
            continue
        seen.add(sym)
        if counts.get(sym, 0) >= 2 or sym in bad:
            continue                                     # entries after a first halt only; never T12 / H10
        if sym not in FLOATS and sym not in CACHE["float"]:
            lookups += 1
            if lookups > HT_FLOAT_PER_CYCLE:
                continue                                 # its float is looked up on a later cycle
        if sym in S["owned"] or sym in S["pending"] or sym in positions or S["tries"].get(sym, 0) >= MAX_TRIES_PER_SYMBOL:
            continue                                     # one try per stock: a stop-out ends that stock for the day
        try:
            fl = get_float_m(sym)
            if fl is None or fl > P["max_float"] or not tradable(sym):
                continue
            nw = get_news(sym, now)
            if nw["dil"] or ((REQUIRE_NEWS or REQUIRE_NEWS_LIVE) and not nw["headline"]) \
                    or (SEC_CHECK and sec_check(sym, now)[0]):
                continue
            rv = rvol(sym, cal["date"], now) or 0
            if rv < P["min_rvol"]:
                continue
            done = [b for b in get_bars(sym, t_open, now) if parse(b["t"]) + dt.timedelta(minutes=1) <= now]
            if not done or now - parse(done[-1]["t"]) > dt.timedelta(minutes=5) or mm_call(MM.halted, sym):
                continue
            setup, _, _ = detect("halt", done, t_open, now)
            if not setup:
                continue
            px, vw = last_price(sym), vwap(done)
            if (REQUIRE_ABOVE_VWAP and vw and px <= vw) or px <= setup["trigger"] \
                    or px > setup["trigger"] * (1 + MAX_CHASE_PCT / 100):
                continue
            c = S["cands"].setdefault(sym, {})
            c.update(news=nw["headline"], float=fl, rvol=round(rv, 1), gain=gain, price=px, seen=now.isoformat())
            err = enter(sym, c, setup, px, cal["date"], now, name="halt")
            if err:
                log(f"SKIP {sym} (halt): {err}")
                continue
            c.update(stage="entered", status="halt order placed")
            return True
        except Exception as ex:
            log(f"halt scan skipped {sym}: {str(ex)[:80]}")
    return False


def dipai_scan(gainers, now, cal, t_open, positions):
    """dipai (2026-11-17): loose dip on any stock from $0.50 whose company news the AI rated a real catalyst. Runs beside
    the main strategy before it (AI first), with its own pick filters (prof("dipai")) but the same money limits, spread,
    stop and SEC rules, kill switch and one-position slot. Real orders only when DIPAI_TRADE. True once an order went in."""
    if not DIPAI_TRADE:
        return False
    P, seen, n, day = prof("dipai"), set(), 0, cal["date"]
    for g in gainers:
        try:
            sym, price, gain = g["symbol"], float(g["price"]), float(g["percent_change"])
        except (KeyError, TypeError, ValueError):
            continue
        if sym in seen or not P["min_price"] <= price <= P["max_price"] or gain < P["min_gain"]:
            continue
        seen.add(sym)
        n += 1
        if n > DIPAI_MAX_CANDS:
            break
        if sym in S["owned"] or sym in S["pending"] or sym in positions or S["tries"].get(sym, 0) >= MAX_TRIES_PER_SYMBOL:
            continue
        try:
            if not tradable(sym):
                continue
            fl = get_float_m(sym)
            if (fl is None and REQUIRE_FLOAT) or (fl is not None and P["max_float"] and fl > P["max_float"]):
                continue
            nw = get_news(sym, now)
            if nw["dil"] or not nw["headline"] or (SEC_CHECK and sec_check(sym, now)[0]):
                continue
            rv = rvol(sym, day, now) or 0
            if rv < P["min_rvol"]:
                continue
            label_news(sym, gain, now, day)              # asks the AI once; the answer is read on a later cycle
            if not ai_ok(sym, day):
                continue
            done = [b for b in get_bars(sym, t_open, now) if parse(b["t"]) + dt.timedelta(minutes=1) <= now]
            if not done or now - parse(done[-1]["t"]) > dt.timedelta(minutes=5):
                continue
            if SKIP_HALTED and (looks_halted(nw["headline"], done, now) or mm_call(MM.halted, sym)):
                continue
            setup, _, _ = detect("dipai", done, t_open, now)
            if not setup or (P["need_dryup"] and not setup["dryup"]):
                continue
            px, vw = last_price(sym), vwap(done)
            if (P["above_vwap"] and vw and px <= vw) or px <= setup["trigger"] \
                    or px > setup["trigger"] * (1 + P["max_chase"] / 100):
                continue
            c = S["cands"].setdefault(sym, {})
            c.update(news=nw["headline"], float=fl, rvol=round(rv, 1), gain=gain, price=px, seen=now.isoformat(),
                     ai=ai_label(sym, day))
            err = enter(sym, c, setup, px, day, now, name="dipai")
            if err:
                k = f"{day}|{sym}|{err[:25]}"
                if k not in CACHE.setdefault("dipai_skip", set()):   # once per stock and reason, not every cycle
                    CACHE["dipai_skip"].add(k)
                    log(f"SKIP {sym} (dipai): {err}")
                continue
            c.update(stage="entered", status="AI-news dip order placed")
            return True
        except Exception as ex:
            log(f"dipai scan skipped {sym}: {str(ex)[:80]}")
    return False


def step():
    with lock:
        acct = api("GET", f"{TRADE}/account")
        clock = api("GET", f"{TRADE}/clock")
        now = parse(clock["timestamp"])
        S.update(equity=acct["equity"], market_open=clock["is_open"], next_open=clock["next_open"],
                 last_check=now.strftime("%H:%M:%S"), now=now.isoformat())
        CACHE["data_state"] = data_state()
        if not clock["is_open"]:
            focus_preview(now)
            return
        day = now.date().isoformat()
        cal = api("GET", f"{TRADE}/calendar", params={"start": day, "end": day})
        if not cal:
            return
        cal = cal[0]
        t_open = parse(f"{cal['date']}T{cal['open']}:00{clock['timestamp'][-6:]}")
        flat_at = parse(clock["next_close"]) - dt.timedelta(minutes=FLAT_BEFORE_CLOSE_MIN)
        S["window"] = {"open": t_open.isoformat(), "scan": (t_open + dt.timedelta(minutes=WAIT_AFTER_OPEN_MIN)).isoformat(),
                       "end": (t_open + dt.timedelta(minutes=ENTRY_UNTIL_MIN)).isoformat(), "flat": flat_at.isoformat()}
        positions = {p["symbol"]: p for p in api("GET", f"{TRADE}/positions")}

        if S["day"] != cal["date"]:                      # new trading day
            if S["owned"]:
                close_owned(positions, "left over from an earlier day")
            S.update(day=cal["date"], entries=[], tries={}, traded=[], pending={}, track={}, halt="",
                     journaled=False, pnl=None, cands={}, shadow_keys=[], shadow_day={})
            CACHE.update(float={}, news={}, asset={}, rvol={}, bars={})
            save()
            log(f"New trading day {cal['date']}")

        for sym, p in list(S["pending"].items()):       # entries placed: filled, ended or timed out?
            live = 0
            for od in p["orders"]:
                if od.get("done"):
                    continue
                o = api("GET", f"{TRADE}/orders/{od['id']}", params={"nested": "true"})
                leg = next((l for l in (o.get("legs") or []) if (l.get("order_type") or l.get("type")) == "stop"), None)
                tpl = next((l for l in (o.get("legs") or []) if (l.get("order_type") or l.get("type")) == "limit"), None)
                if o["status"] in ("filled", "canceled", "expired", "rejected"):
                    od.update(done=True, filled=float(o.get("filled_qty") or 0), fill=float(o.get("filled_avg_price") or 0),
                              stop_leg=leg["id"] if leg else None, tp_leg=tpl["id"] if tpl else None)
                    log(f"{sym} {od['role']} order {o['status']}" + (f" at {o['filled_avg_price']}" if od["filled"] else ""))
                else:
                    live += 1
            if live and (now - parse(p["t"])).total_seconds() > ENTRY_TIMEOUT_SEC:
                for od in p["orders"]:
                    if not od.get("done"):
                        try:
                            api("DELETE", f"{TRADE}/orders/{od['id']}")
                        except Exception as ex:
                            log(f"cancel of {sym} entry failed: {ex}")
                log(f"Cancelled unfilled entry for {sym} (price ran away)")
            if live == 0:                                # every order is resolved
                del S["pending"][sym]
                got = [od for od in p["orders"] if od.get("filled", 0) > 0]
                if got:
                    tot = sum(od["filled"] for od in got)
                    avg = sum(od["fill"] * od["filled"] for od in got) / tot
                    if sym not in S["owned"]:
                        S["owned"].append(sym)
                    S["track"][sym] = {"fill": avg, "rps": p.get("rps", 0), "hwm": avg, "plan": p["plan"],
                                       "legs": [{"role": od["role"], "stop_leg": od.get("stop_leg"), "stop": od["stop"],
                                                 "moved": False} for od in got]}
                    if TARGET_FROM_FILL and not DRY_RUN:
                        retarget(sym, got)
                    if p.get("journal"):                 # the ENTRY row, now that shares were bought (filled qty)
                        jr = dict(p["journal"])
                        jr["qty"] = int(tot) if tot == int(tot) else tot
                        try:
                            journal(jr)
                        except Exception as ex:
                            log(f"journal ENTRY row for {sym} failed: {str(ex)[:80]}")
                else:                                    # never filled: give the try and the entry slot back
                    S["tries"][sym] = max(0, S["tries"].get(sym, 1) - 1)
                    S["shadow_open"] = [r for r in S["shadow_open"]      # no real trade: drop its rule-book twin too
                                        if not (r["symbol"] == sym and r["strategy"].endswith("_live"))]
                    for k in range(len(S["entries"]) - 1, -1, -1):
                        if S["entries"][k]["symbol"] == sym:
                            del S["entries"][k]
                            break
            save()
        for sym in list(S["owned"]):                     # owned positions that have since closed
            if sym not in positions and sym not in S["pending"]:
                S["owned"].remove(sym)
                S["track"].pop(sym, None)
                log(f"{sym} position closed (stop, target or manual)")
        for sym in positions:                            # a partial fill still counts as ours
            if sym in S["pending"] and sym not in S["owned"]:
                S["owned"].append(sym)

        try:
            record_closed(day, positions)                # finished real trades feed the kill switch
        except Exception as ex:
            log(f"could not record finished trades: {ex}")

        if not DRY_RUN:                                  # break-even and trailing stops (they only ever move up)
            for sym in S["owned"]:
                t = S["track"].get(sym)
                if not t or sym not in positions or not t.get("rps"):
                    continue
                px = float(positions[sym]["current_price"])
                t["hwm"] = max(t.get("hwm", t["fill"]), px)
                plan, rps = t.get("plan") or {}, t["rps"]
                for leg in t["legs"]:
                    if not leg.get("stop_leg"):
                        continue
                    new = None
                    if leg["role"] == "single":
                        if BREAKEVEN_AT_R and not leg["moved"] and px >= t["fill"] + BREAKEVEN_AT_R * rps:
                            new = t["fill"] + 0.01
                    elif leg["role"] == "runner" and t["hwm"] >= t["fill"] + plan.get("tp1_r", TP1_R) * rps:
                        new = t["fill"] + 0.01                         # TP1 level reached: at least break-even
                        if plan.get("trail_r"):
                            new = max(new, t["hwm"] - plan["trail_r"] * rps)
                    if new is None:
                        continue
                    new = round(min(new, px - 0.02), 2)                # a stop must sit below the market
                    if new <= leg["stop"] + 0.005:
                        continue
                    try:
                        api("PATCH", f"{TRADE}/orders/{leg['stop_leg']}", json={"stop_price": f"{new:.2f}"})
                        log(f"{sym} {leg['role']} stop raised {leg['stop']:.2f} -> {new:.2f} (high {t['hwm']:.2f})")
                        leg["stop"], leg["moved"] = new, True
                    except Exception as ex:
                        leg["moved"] = True
                        log(f"could not raise {sym} {leg['role']} stop to {new:.2f}: {ex}")
                    save()

        if now >= flat_at:
            try:
                shadow_resolve(now, t_open, flat_at, day, final=True)
            except Exception as ex:
                log(f"shadow close-out failed: {ex}")
            close_owned(positions, "end-of-day close")
            try:
                pnl = day_pnl(day, positions)
            except Exception:
                pnl = None
            if pnl is None:
                pnl = S["pnl"]
            S["pnl"] = pnl
            S["halt"] = S["halt"] or "day over"
            if not S["journaled"]:
                S["journaled"] = True
                journal({"time": now.isoformat(), "type": "DAY", "day_pnl": pnl, "qty": len(S["entries"])})
                save()
            return
        for e in S["entries"]:                           # held too long
            if e["symbol"] in S["owned"] and (now - parse(e["time"])).total_seconds() > MAX_HOLD_MIN * 60:
                close_owned(positions, f"held more than {MAX_HOLD_MIN} min", only=[e["symbol"]])

        p = None
        try:                                             # daily limits
            p = day_pnl(day, positions)
            if p is not None:                            # None = fills still catching up; keep the last value
                S["pnl"] = p
        except Exception as ex:
            S["pnl"] = None
            if not S["halt"]:
                S["halt"] = f"cannot read P&L ({ex}); no new entries"
                log(S["halt"])
        if S["pnl"] is not None and not S["halt"]:
            if S["pnl"] <= -DAILY_LOSS_LIMIT:
                S["halt"] = f"daily loss limit hit (${S['pnl']})"
                log(S["halt"])
                close_owned(positions, "daily loss limit")
            elif S["pnl"] >= DAILY_PROFIT_GOAL:
                S["halt"] = f"daily profit goal hit (${S['pnl']}); done for today"
                log(S["halt"])
        if not S["halt"]:
            why = kill_check(S["kill"], day, S["equity"])
            if why:
                S["halt"] = why
                log(why)
        # DAY row as soon as the day's real trading is over (2026-11-17): entry window closed, nothing open or
        # pending, fills settled. The bot is usually stopped long before the 15:55 flat, so waiting for it lost the row.
        if (not S["journaled"] and now >= t_open + dt.timedelta(minutes=ENTRY_UNTIL_MIN)
                and not S["owned"] and not S["pending"] and p is not None):
            S["journaled"] = True
            journal({"time": now.isoformat(), "type": "DAY", "day_pnl": p, "qty": len(S["entries"])})
            log(f"Day summary written to the journal: {len(S['entries'])} entries, P&L ${p}")
        save()

        m_open = (now - t_open).total_seconds() / 60
        if m_open < WAIT_AFTER_OPEN_MIN:
            return                                       # radar starts a few minutes after the open
        can_trade = (not S["halt"] and not S["paused"] and m_open <= ENTRY_UNTIL_MIN
                     and len(S["entries"]) < MAX_ENTRIES_PER_DAY and len(S["owned"]) + len(S["pending"]) < MAX_OPEN)

        for sym in [s for s, c in S["cands"].items() if (now - parse(c.get("seen", now.isoformat()))).total_seconds() > 900]:
            del S["cands"][sym]                          # drop candidates not seen for 15 minutes
        gainers = list(api("GET", f"{DATA}/v1beta1/screener/stocks/movers", params={"top": TOP_N}).get("gainers") or [])
        try:
            gainers = manual_movers(focus_sync()) + gainers
        except Exception as ex:
            log(f"manual watchlist skipped: {ex}")
        if AI_PRIORITY:                                  # AI-rated real catalysts first (stable: order kept inside each group)
            gainers.sort(key=lambda g: 0 if ai_ok(g.get("symbol", ""), cal["date"]) else 1)
        if SHADOW:
            try:
                shadow_resolve(now, t_open, flat_at, day)
                shadow_scan(gainers, now, cal, t_open)
            except Exception as ex:
                log(f"shadow mode error: {str(ex)[:100]}")
        seen, ready, picks, P, scanned = set(), [], 0, prof(), 0
        for g in gainers:
            sym, price, gain = g["symbol"], float(g["price"]), float(g["percent_change"])
            focus = bool(g.get("manual"))                # from manual_watchlist.txt
            if sym in seen:
                continue
            if not (P["min_price"] <= price <= P["max_price"] and gain >= P["min_gain"]):
                if focus:                                # show it on the dashboard instead of dropping it silently
                    S["cands"].setdefault(sym, {}).update(focus=True, price=price, gain=gain, stage="filtered", seen=now.isoformat(),
                        status=f"focus pick, outside the filter (${P['min_price']:g}-${P['max_price']:g}, up {P['min_gain']:g}%+)")
                continue
            seen.add(sym)
            if not focus:                                # focus picks do not use up the top-gainer slots
                scanned += 1
                if scanned > MAX_CANDS:
                    break
            S["cands"].setdefault(sym, {})["focus"] = focus
            try:
                res = evaluate(sym, price, gain, now, cal, t_open, positions)
                if S["cands"][sym].get("pillars"):
                    picks += 1
                    if P["top_picks"] and picks > P["top_picks"]:
                        S["cands"][sym].update(stage="watching", status=f"not one of the top {P['top_picks']} low-float gainers")
                        res = None
                if res:
                    ready.append((S["cands"][sym].get("score", 0), sym, res[0], res[1]))
            except Exception as ex:
                S["cands"].setdefault(sym, {}).update(status=f"error: {str(ex)[:60]}", stage="filtered", seen=now.isoformat())
        if can_trade and halt_scan(gainers, now, cal, t_open, positions):
            return
        if can_trade and dipai_scan(gainers, now, cal, t_open, positions):
            return
        if not can_trade:
            for _, sym, _, _ in ready:
                S["cands"][sym].update(stage="setup", status="breakout seen, but trading is paused / limit reached / outside window")
            return
        for _, sym, setup, last in sorted(ready, reverse=True,
                                          key=lambda x: (AI_PRIORITY and ai_ok(x[1], cal["date"]), x[0])):
            err = enter(sym, S["cands"][sym], setup, last, cal["date"], now)
            if err:
                S["cands"][sym].update(stage="setup", status="skipped: " + err)
                log(f"SKIP {sym}: {err}")
            else:
                S["cands"][sym].update(stage="entered", status="order placed")
                for _, other, _, _ in ready:
                    if other != sym:
                        S["cands"][other].update(stage="setup", status="breakout seen, but another entry was taken first")
                return


OPEND_EXE = os.path.join(os.environ.get("APPDATA", ""), "moomoo_OpenD", "moomoo_OpenD.exe")
_OPEND = {"checked": 0.0, "started": 0.0}


def opend_tick():
    """Reopens Moomoo OpenD when it has closed: checked every 30 s, started at most once every 5 minutes."""
    now = time.time()
    if DATA_SOURCE != "moomoo" or os.name != "nt" or now - _OPEND["checked"] < 30:
        return
    _OPEND["checked"] = now
    if MM.port_open() or now - _OPEND["started"] < 300 or not os.path.exists(OPEND_EXE):
        return
    running = subprocess.run(["tasklist", "/fi", "imagename eq moomoo_OpenD.exe"], capture_output=True, text=True,
                             errors="replace", timeout=15, stdin=subprocess.DEVNULL).stdout
    if "moomoo_opend.exe" in running.lower():      # still starting or logging in
        return
    _OPEND["started"] = now
    subprocess.Popen([OPEND_EXE], cwd=os.path.dirname(OPEND_EXE), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log("Moomoo OpenD was closed: opening it again (Alpaca data until it is ready)")


def loop():
    while True:
        try:
            opend_tick()
        except Exception as ex:
            log(f"OpenD restart error: {str(ex)[:100]}")
        try:
            step()
            with lock:
                S["error"] = None
            premarket_tick()
            try:
                pre_shadow_tick()
            except Exception as ex:
                log(f"pre-market shadow error: {str(ex)[:100]}")
        except Exception as e:
            with lock:
                S["error"] = str(e)
            log(f"ERROR {e}")
        time.sleep(POLL_SECONDS)


def _csv_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        return list(csv.DictReader(f))


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def perf_data():
    """Read-only data for the dashboard's Performance / Shadow / AI news tabs (2026-11-17). Finished real trades come
    from the kill-switch history (settled P&L), joined in order to journal ENTRY rows (time, strategy, risk) and EXIT
    rows (R, reason, hold) of the same day and stock. Nothing here changes a trade."""
    rows = _csv_rows(JOURNAL_FILE)
    ent = {}
    for r in rows:
        if r.get("type") in ("ENTRY", "EXIT"):
            ent.setdefault((r["type"], r["time"][:10], r.get("symbol", "")), []).append(r)
    real, used = [], {}
    with lock:
        hist = list(S["kill"]["history"])
    for h in hist:
        k = (h["day"], h["sym"])
        i = used[k] = used.get(k, -1) + 1
        es, xs = ent.get(("ENTRY",) + k) or [], ent.get(("EXIT",) + k) or []
        e, x = (es[i] if i < len(es) else None), (xs[i] if i < len(xs) else None)
        risk = None
        if e and _num(e.get("limit")) and _num(e.get("stop")) and _num(e.get("qty")):
            risk = (_num(e["limit"]) - _num(e["stop"])) * _num(e["qty"])
        r_val = _num(x.get("r")) if x else None
        if r_val is None and risk:
            r_val = round(h["pnl"] / risk, 2)
        real.append({"day": h["day"], "symbol": h["sym"], "pnl": h["pnl"], "r": r_val,
                     "strategy": (e or {}).get("strategy") or "dip", "time": (e or {}).get("time") or h["day"],
                     "exit_time": (x or {}).get("time"), "reason": (x or {}).get("reason") or "",
                     "hold": _num((x or {}).get("hold_min")), "headline": (e or {}).get("headline") or "",
                     "qty": _num((e or {}).get("qty")), "entry": _num((e or {}).get("limit")), "stop": _num((e or {}).get("stop"))})
    shadow = [{"day": r["day"], "strategy": r["strategy"], "symbol": r["symbol"], "time": r["entry_time"],
               "exit_time": r["exit_time"], "pnl": _num(r["pnl"]), "r": _num(r["r"]), "reason": r["reason"],
               "headline": r.get("headline", "")} for r in _csv_rows(SHADOW_FILE) if _num(r.get("pnl")) is not None]
    labels = [{k: r.get(k, "") for k in ("time", "day", "symbol", "gain_pct", "category", "real_catalyst", "explains_move",
                                           "reason", "headline", "model")} for r in _csv_rows(SCEPTIC_FILE)[-300:]]
    return {"real": real, "shadow": shadow, "labels": labels, "start_equity": START_EQUITY}


PAGE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html"), encoding="utf-8").read()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass                                          # browser closed / refreshed the tab: nothing to send to

    def do_GET(self):
        if self.path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/state":
            with lock:
                view = dict(S, dry_run=DRY_RUN, max_entries=MAX_ENTRIES_PER_DAY,
                            loss_limit=DAILY_LOSS_LIMIT, goal=DAILY_PROFIT_GOAL,
                            money={k: globals()[k] for k in MONEY_KEYS}, money_caps=MONEY_CAPS,
                            strategies=[[k, v[0], v[1]] for k, v in STRATEGIES.items()], profile=prof(),
                            side=sorted(SIDE_STRATEGIES | SHADOW_ONLY),
                            side_on={"halt": HT_TRADE, "dipai": DIPAI_TRADE}, ai_priority=AI_PRIORITY,
                            shadow=shadow_summary() if SHADOW else {},
                            data=CACHE.get("data_state") or {},
                            labels=STRATEGIES[S["strategy"]][3], focus=focus_symbols(),
                            focus_auto={p["sym"]: p for p in S["pm"]["picks"] if p["sym"] in auto_picks()},
                            premarket=PREMARKET_SCAN)
                self._send(200, json.dumps(view, default=str))
        elif self.path == "/api/perf":
            try:
                self._send(200, json.dumps(perf_data(), default=str))
            except Exception as ex:
                self._send(500, json.dumps({"error": str(ex)[:200]}))
        else:
            self._send(404, "{}")

    def do_POST(self):
        if self.headers.get("X-Bot") != "1":             # blocks cross-site requests
            return self._send(403, "{}")
        try:
            with lock:
                if self.path == "/api/pause":
                    S["paused"] = True; save(); log("Paused from dashboard")
                elif self.path == "/api/resume":
                    S["paused"] = False; save(); log("Resumed from dashboard")
                elif self.path.startswith("/api/strategy/"):
                    name = self.path.rsplit("/", 1)[1]
                    if name not in STRATEGIES or name in SIDE_STRATEGIES or name in SHADOW_ONLY:   # halt / dipai run beside the live strategy; shadow-only rules are never live
                        return self._send(400, "{}")
                    S["strategy"] = name
                    save()
                    log(f"Strategy switched to {STRATEGIES[name][0]} from the dashboard (applies to new entries)")
                elif self.path.startswith(("/api/focus/add/", "/api/focus/remove/")):
                    why = focus_edit(self.path.rsplit("/", 1)[1], "/add/" in self.path)
                    if why:
                        return self._send(400, json.dumps({"error": why}))
                elif self.path == "/api/money":
                    n = int(self.headers.get("Content-Length") or 0)
                    try:
                        vals = json.loads(self.rfile.read(n) or b"{}")
                    except ValueError:
                        vals = None
                    why = set_money(vals) if isinstance(vals, dict) else "bad request"
                    if why:
                        return self._send(400, json.dumps({"error": why}))
                    save()
                    log(f"Money limits from the dashboard: max loss ${MAX_LOSS_PER_TRADE:g}/trade, max position "
                        f"${MAX_POSITION_USD:g}, daily loss limit ${DAILY_LOSS_LIMIT:g}, goal ${DAILY_PROFIT_GOAL:g} (new entries)")
                elif self.path == "/api/flatten":
                    S["paused"] = True
                    close_owned({p["symbol"]: p for p in api("GET", f"{TRADE}/positions")}, "manual close")
                    log("Paused after manual close")
            self._send(200, "{}")
        except Exception as e:
            log(f"ERROR {e}")
            self._send(500, "{}")


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"    # on Windows, address reuse would let a second bot share the port


if __name__ == "__main__":
    try:
        srv = Server(("127.0.0.1", PORT), Handler)                     # localhost only
    except OSError:
        sys.exit(f"Port {PORT} is busy: another bot is probably already running.")
    load()
    log(f"Momentum bot v4 starting ({'DRY RUN' if DRY_RUN else 'PAPER TRADING'}): strategy {STRATEGIES[S['strategy']][0]}, "
        f"max loss ${MAX_LOSS_PER_TRADE:.0f}/trade, daily loss limit ${DAILY_LOSS_LIMIT:.0f}, goal ${DAILY_PROFIT_GOAL:.0f}, "
        f"data {DATA_SOURCE}" + (f" (Alpaca {FEED} fallback)" if DATA_SOURCE != "alpaca" else f" ({FEED})")
        + f", dipai {'REAL orders' if DIPAI_TRADE else 'shadow only'}, halt {'REAL orders' if HT_TRADE else 'shadow only'}, "
        f"news needed for real entries: {'yes' if REQUIRE_NEWS_LIVE else 'no'}")
    ks = S.get("kill") or {}
    if ks.get("until") and ks["until"] >= dt.date.today().isoformat():
        log(f"Kill switch on: {ks.get('why', '')}; no new entries before the {ks['until']} (ET) session")
    threading.Thread(target=loop, daemon=True).start()
    log(f"Dashboard: http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("Stopped. Bracket orders keep their stop/target at Alpaca.")
