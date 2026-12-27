"""
Earnings-gap swing backtest (2026-11-09). Separate from the day-trading bot: nothing here trades or touches the bot.

Idea (post-earnings drift, a well-documented effect): a stock that gaps up on earnings news with heavy volume and
closes strong that day tends to keep drifting up for days to weeks.

Rules, chosen BEFORE seeing any result (primary row "A"):
  event day D:  open >= 5% above the previous close, volume >= 2x its 20-day average, previous close >= $5,
                20-day average dollar volume >= $5M, an earnings headline between the previous close and D's open,
                no offering / dilution headline, and D closes at or above its open (the gap held)
  entry:        D's close (a bot would buy at ~3:55 PM ET) plus slippage
  stop:         D's low (checked on each later day; a gap below the stop fills at that day's open)
  exit:         close of the 10th trading day after D
  cost:         SW_SLIP % on entry and on exit (default 0.2)
Other rows are labelled checks (hold 5 / 20, no stop, no strong-close filter, gappers WITHOUT earnings news).

Data: Alpaca daily SIP bars (split-adjusted) and Alpaca news, free for history. Cache in bt_cache\\swing.
Run:  uv run --python 3.12 --with requests swing_earn_bt.py
      $env:SW_START="2023-11-01"  $env:SW_END="2026-11-06"  $env:SW_SLIP="0.2"
Biases: only stocks listed TODAY (delisted losers are missing = survivorship, flatters results), Alpaca's news
coverage, close-of-day entry assumed exact. Not financial advice.
"""
import os, sys, re, json, time, math, random, hashlib, csv, datetime as dt
import requests

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
from settings import EARN_NEWS_RE, DILUTION_WORDS

KEY, SECRET = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY")
if not KEY or not SECRET:
    sys.exit("Set ALPACA_API_KEY and ALPACA_SECRET_KEY (paper keys are fine).")
HDR = {"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET}
DATA, TRADE = "https://data.alpaca.markets", "https://paper-api.alpaca.markets/v2"
CACHE = os.path.join(HERE, "bt_cache", "swing")
OUT = os.path.join(HERE, "reports", "swing_bt")
SLIP = float(os.environ.get("SW_SLIP", "0.2")) / 100
START = dt.date.fromisoformat(os.environ.get("SW_START", "2023-11-01"))
GAP, VOLX, MIN_PX, MIN_DV = 0.05, 2.0, 5.0, 5e6
EARN = re.compile(EARN_NEWS_RE, re.I)
BAD_NAME = re.compile(r"\b(warrants?|rights?|units?|preferred|notes?|etf|fund|trust)\b", re.I)


def nth_sunday(y, m, n):
    first = dt.date(y, m, 1)
    return first + dt.timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def et(d, h, m):
    off = -4 if nth_sunday(d.year, 3, 2) <= d < nth_sunday(d.year, 11, 1) else -5
    return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=dt.timezone(dt.timedelta(hours=off)))


def zs(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


now_ny = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=-5)
END = min(now_ny.date() - dt.timedelta(days=1), dt.date.fromisoformat(os.environ.get("SW_END", "2100-01-01")))


def get(url, params=None):
    for a in range(6):
        try:
            r = requests.get(url, headers=HDR, params=params, timeout=30)
        except requests.RequestException:
            time.sleep(3 * (a + 1)); continue
        if r.status_code == 429:
            time.sleep(5 * (a + 1)); continue
        if r.status_code >= 400:
            raise RuntimeError(f"{r.status_code} {r.text[:150]}")
        time.sleep(0.3)
        return r.json()
    raise RuntimeError("request failed repeatedly")


def cached(name, fn):
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    v = fn()
    with open(p, "w") as f:
        json.dump(v, f)
    return v


def universe():
    assets = cached("assets", lambda: get(f"{TRADE}/assets", {"asset_class": "us_equity"}))
    return sorted(a["symbol"] for a in assets if a.get("exchange") in ("NASDAQ", "NYSE", "AMEX")
                  and re.fullmatch(r"[A-Z]{1,5}", a.get("symbol", "")) and not BAD_NAME.search(a.get("name") or ""))


def daily(syms, start, end):
    out = {}
    for k in range(0, len(syms), 100):
        batch = syms[k:k + 100]
        key = f"d_{start}_{end}_{hashlib.md5(','.join(batch).encode()).hexdigest()[:10]}"

        def run(batch=batch):
            rows, tok, live = {}, None, list(batch)
            while live:
                p = {"symbols": ",".join(live), "timeframe": "1Day", "start": str(start), "end": str(end),
                     "limit": 10000, "adjustment": "split", "feed": "sip"}
                if tok:
                    p["page_token"] = tok
                try:
                    j = get(f"{DATA}/v2/stocks/bars", p)
                except RuntimeError as e:
                    bad = re.search(r"invalid symbol: ([^\"\s,}]+)", str(e))
                    if str(e).startswith("400") and bad and bad.group(1) in live and not tok:
                        live.remove(bad.group(1)); continue
                    raise
                for s, bs in (j.get("bars") or {}).items():
                    rows.setdefault(s, []).extend([[b["t"][:10], b["o"], b["h"], b["l"], b["c"], b["v"]] for b in bs])
                tok = j.get("next_page_token")
                if not tok:
                    break
            return rows
        out.update(cached(key, run))
        if (k // 100) % 5 == 0:
            print(f"  daily bars {min(k + 100, len(syms))}/{len(syms)}", flush=True)
    return out


def news_day(day, prev_day, syms):
    """Headlines per symbol published between prev_day 16:00 ET and day 09:30 ET."""
    def run():
        res = {}
        for k in range(0, len(syms), 40):
            tok = None
            while True:
                p = {"symbols": ",".join(syms[k:k + 40]), "start": zs(et(prev_day, 16, 0)), "end": zs(et(day, 9, 30)),
                     "limit": 50, "sort": "asc"}
                if tok:
                    p["page_token"] = tok
                j = get(f"{DATA}/v1beta1/news", p)
                for n in j.get("news") or []:
                    ss = n.get("symbols") or []
                    for s in ss:
                        res.setdefault(s, []).append([n["headline"], len(ss)])
                tok = j.get("next_page_token")
                if not tok:
                    break
        return res
    return cached(f"news_{day}_{hashlib.md5(','.join(syms).encode()).hexdigest()[:8]}", run)


def classify(heads):
    heads = [h for h, n in heads if n <= 3]           # drop market roundups that tag many tickers
    if any(any(w in h.lower() for w in DILUTION_WORDS) for h in heads):
        return "dilution", heads
    e = [h for h in heads if EARN.search(h)]
    if e:
        return "earnings", e
    return ("other" if heads else "none"), heads


def simulate(b, i, hold, use_stop):
    entry = b[i][4] * (1 + SLIP)
    stop = b[i][3]
    for j in range(1, hold + 1):
        o, h, l, c = b[i + j][1:5]
        if use_stop and o <= stop:
            return o * (1 - SLIP), b[i + j][0], "gap stop", stop, entry
        if use_stop and l <= stop:
            return stop * (1 - SLIP), b[i + j][0], "stop", stop, entry
    return b[i + hold][4] * (1 - SLIP), b[i + hold][0], "time", stop, entry


def stats(label, tr):
    if not tr:
        print(f"{label:<44} 0 trades"); return
    r = [t["ret"] for t in tr]; x = [t["xs"] for t in tr]
    random.seed(1)
    boots = sorted(sum(random.choice(r) for _ in r) / len(r) for _ in range(2000))
    print(f"{label:<44} {len(tr):>4} tr  win {sum(v > 0 for v in r) / len(r):>4.0%}  avg {sum(r) / len(r) * 100:+6.2f}%  "
          f"(95% {boots[50] * 100:+.2f}..{boots[1949] * 100:+.2f})  vs SPY {sum(x) / len(x) * 100:+6.2f}%  "
          f"$500/trade {sum(r) * 500:+9.2f}")


def portfolio(tr, cash0=1000.0, slots=2):
    """One small account: at most `slots` positions of cash/slots each; first signals of the day (most volume) win."""
    cash, open_, curve = cash0, [], []
    days = sorted({t["date"] for t in tr} | {t["exit_date"] for t in tr})
    by_day = {}
    for t in tr:
        by_day.setdefault(t["date"], []).append(t)
    taken = 0
    for d in days:
        for p in [p for p in open_ if p["exit_date"] == d]:
            cash += p["size"] * (1 + p["ret"]); open_.remove(p)
        eq = cash + sum(p["size"] for p in open_)
        for t in sorted(by_day.get(d, []), key=lambda t: -t["volx"]):
            if len(open_) < slots:
                size = min(cash, eq / slots)
                if size < 50:
                    break
                cash -= size; open_.append(dict(t, size=size)); taken += 1
        curve.append(cash + sum(p["size"] for p in open_))
    peak, dd = cash0, 0
    for v in curve:
        peak = max(peak, v); dd = min(dd, v / peak - 1)
    end = curve[-1] if curve else cash0
    return taken, end, dd


def main():
    syms = universe()
    print(f"Universe: {len(syms)} NASDAQ/NYSE/AMEX stocks. Window {START}..{END}, slippage {SLIP * 100:.1f}% each way.")
    bars = daily(syms + ["SPY"], START - dt.timedelta(days=45), END)
    spy = {r[0]: r[4] for r in bars.pop("SPY", [])}
    events = []
    for s, b in bars.items():
        for i in range(20, len(b) - 1):
            d = dt.date.fromisoformat(b[i][0])
            if d < START:
                continue
            pc, (o, h, l, c, v) = b[i - 1][4], b[i][1:6]
            av = sum(x[5] for x in b[i - 20:i]) / 20
            adv = sum(x[4] * x[5] for x in b[i - 20:i]) / 20
            if pc < MIN_PX or adv < MIN_DV or av <= 0:
                continue
            gap = o / pc - 1
            if GAP <= gap <= 1.0 and v >= VOLX * av:
                events.append({"sym": s, "i": i, "date": b[i][0], "prev": b[i - 1][0], "gap": gap,
                               "volx": v / av, "strong": c >= o})
    print(f"Gap-up events (gap >= 5%, volume >= 2x, price >= $5, $5M+/day): {len(events)}")
    by_day = {}
    for e in events:
        by_day.setdefault(e["date"], []).append(e)
    for n, d in enumerate(sorted(by_day)):
        es = by_day[d]
        nw = news_day(dt.date.fromisoformat(d), dt.date.fromisoformat(es[0]["prev"]), sorted({e["sym"] for e in es}))
        for e in es:
            e["kind"], hs = classify(nw.get(e["sym"], []))
            e["headline"] = (hs[0] if hs else "")[:120]
        if n % 50 == 0:
            print(f"  news {n + 1}/{len(by_day)} days", flush=True)
    kinds = {}
    for e in events:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    print("Headline type:", kinds)

    def run(hold=10, use_stop=True, strong=True, kind="earnings"):
        tr = []
        for e in events:
            b = bars[e["sym"]]
            if e["kind"] != kind or (strong and not e["strong"]) or e["i"] + hold >= len(b):
                continue
            ex, exd, why, stop, entry = simulate(b, e["i"], hold, use_stop)
            ret = ex / entry - 1
            s0, s1 = spy.get(e["date"]), spy.get(exd)
            tr.append(dict(e, exit_date=exd, entry=round(entry, 4), stop=stop, exit=round(ex, 4), why=why, ret=ret,
                           xs=ret - (s1 / s0 - 1 if s0 and s1 else 0)))
        return tr

    print()
    print("All rows: buy at the event day's close. 'vs SPY' = return minus SPY over the same days.")
    A = run()
    rows = [("A PRIMARY: earnings, strong close, stop, 10 d", A),
            ("B hold 5 days", run(hold=5)), ("C hold 20 days", run(hold=20)),
            ("D no stop, 10 d", run(use_stop=False)), ("E no strong-close filter", run(strong=False)),
            ("F CONTROL: other news, not earnings", run(kind="other")),
            ("G CONTROL: no news at all", run(kind="none"))]
    for lab, tr in rows:
        stats(lab, tr)
    mid = START + (END - START) / 2
    print(f"\nPrimary A by half (split at {mid}) and by year:")
    stats("  first half", [t for t in A if t["date"] < str(mid)])
    stats("  second half", [t for t in A if t["date"] >= str(mid)])
    for y in sorted({t["date"][:4] for t in A}):
        stats(f"  {y}", [t for t in A if t["date"][:4] == y])
    print("\nPrimary A price bands:")
    for lo, hi in ((5, 20), (20, 50), (50, 1e9)):
        stats(f"  ${lo}-{hi if hi < 1e9 else 'up'}", [t for t in A if lo <= t["entry"] < hi])
    why = {}
    for t in A:
        why[t["why"]] = why.get(t["why"], 0) + 1
    print("Primary A exits:", why)
    taken, end_eq, dd = portfolio(A)
    s0 = spy.get(min(spy)) if spy else None
    s_start = next((spy[d] for d in sorted(spy) if d >= str(START)), None)
    s_end = spy[max(spy)] if spy else None
    print(f"\nOne $1,000 account, 2 positions of ~$500, primary rules: took {taken} of {len(A)} signals, "
          f"ended ${end_eq:,.2f} ({end_eq / 1000 - 1:+.1%}), worst drawdown {dd:.1%}. "
          f"SPY buy-and-hold same window: {s_end / s_start - 1:+.1%}." if s_start else "")
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "swing_A_trades.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "symbol", "gap_pct", "vol_x", "entry", "stop", "exit_date", "exit", "why", "ret_pct", "vs_spy_pct", "headline"])
        for t in A:
            w.writerow([t["date"], t["sym"], round(t["gap"] * 100, 1), round(t["volx"], 1), t["entry"], t["stop"], t["exit_date"],
                        t["exit"], t["why"], round(t["ret"] * 100, 2), round(t["xs"] * 100, 2), t["headline"]])
    print(f"Trades: {os.path.join(OUT, 'swing_A_trades.csv')}")
    print("Warnings: survivorship (delisted stocks missing), news coverage, many rows = some will look good by luck. "
          "Judge row A only, and on both halves.")


if __name__ == "__main__":
    main()
