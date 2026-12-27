r"""
Sceptic veto, phase 0b (see VETO_PLAN.md): grade the backtest's dip + news trades with the local AI, names hidden,
and check whether the trades it would block were worse than the ones it would keep.

Input : reports\time_of_day_bt\news_<END>_trades.csv  (current dip settings, SIP, 0.2% slip, 60 days each)
Output: reports\sceptic_bt\dataset.json  (headlines + summaries + gain, fetched once from Alpaca)
        reports\sceptic_bt\graded_<model>.csv and the printed summary
Windows: DEV 2025-09-30 (may be looked at to fix the prompt), JUDGE 2025-07-07 and 2025-05-07 (judged once).

  uv run --python 3.12 --with requests --with tzdata sceptic_bt.py build     # fetch news (needs Alpaca env keys)
  uv run --python 3.12 --with requests --with tzdata sceptic_bt.py grade dev # grade + summary for DEV only
  uv run --python 3.12 --with requests --with tzdata sceptic_bt.py grade all # all windows (only after LOCK.txt)
"""
import csv, json, os, re, sys, random, datetime as dt
from zoneinfo import ZoneInfo
import requests

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
import sceptic
from strategies import GENERIC_NEWS
from settings import MAX_NEWS_SYMBOLS, NEWS_HOURS, DILUTION_WORDS

IN_DIR = os.path.join(HERE, "reports", "time_of_day_bt")
OUT = os.path.join(HERE, "reports", "sceptic_bt")
DEV, JUDGE = "2025-09-30", ["2025-07-07", "2025-05-07"]
FRESH = "2025-02-10"          # never-used window, see reports\sceptic_bt\LOCK_FRESH.txt ("build fresh" / "grade fresh")
MODE = "fresh" if "fresh" in sys.argv[2:] else "old"
DATA = "https://data.alpaca.markets"
HDR = {"APCA-API-KEY-ID": os.environ.get("ALPACA_API_KEY", ""), "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET_KEY", "")}
ET = ZoneInfo("America/New_York")


def get(url, params):
    for _ in range(4):
        r = requests.get(url, params=params, headers=HDR, timeout=30)
        if r.status_code == 429:
            import time; time.sleep(3); continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def trades():
    rows = []
    for end in ([FRESH] if MODE == "fresh" else [DEV] + JUDGE):
        with open(os.path.join(IN_DIR, f"news_{end}_trades.csv"), encoding="utf-8") as f:
            for r in csv.DictReader(f):
                r["window"] = end
                rows.append(r)
    return rows


def build():
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, "dataset.json")
    ds = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    names = {a["symbol"]: a.get("name", "") for a in json.load(open(os.path.join(HERE, "bt_cache", "assets.json"), encoding="utf-8"))}
    rows = trades()
    for i, r in enumerate(rows):
        key = f"{r['window']}|{r['symbol']}|{r['entry_ts']}"
        if key in ds and ds[key].get("adj") == "raw":
            continue
        t = dt.datetime.fromisoformat(r["entry_ts"])
        d = dt.date.fromisoformat(r["date"])
        if key in ds:                         # older entry: keep its headlines, redo only the raw prior close
            bars = get(f"{DATA}/v2/stocks/{r['symbol']}/bars", {"timeframe": "1Day", "start": (d - dt.timedelta(days=14)).isoformat(),
                       "end": (d - dt.timedelta(days=1)).isoformat(), "feed": "sip", "adjustment": "raw"}).get("bars") or []
            prev = bars[-1]["c"] if bars else None
            ds[key].update(prev_close=prev, adj="raw",
                           gain_pct=round((float(r["entry"]) / prev - 1) * 100, 1) if prev else None)
            continue
        raw = get(f"{DATA}/v1beta1/news", {"symbols": r["symbol"], "start": iso(t - dt.timedelta(hours=NEWS_HOURS)),
                                           "end": iso(t), "limit": 50, "include_content": "false"}).get("news") or []
        heads = []
        for n in sorted(raw, key=lambda x: x["created_at"], reverse=True):
            h = n["headline"]
            if GENERIC_NEWS.search(h) or len(n.get("symbols") or []) > MAX_NEWS_SYMBOLS:
                continue                      # same "company news only" rule as the bot
            age = (t - dt.datetime.fromisoformat(n["created_at"].replace("Z", "+00:00"))).total_seconds() / 3600
            heads.append({"age_h": round(age, 1), "h": h, "summary": n.get("summary") or ""})
        bars = get(f"{DATA}/v2/stocks/{r['symbol']}/bars", {"timeframe": "1Day", "start": (d - dt.timedelta(days=14)).isoformat(),
                   "end": (d - dt.timedelta(days=1)).isoformat(), "feed": "sip", "adjustment": "raw"}).get("bars") or []
        prev = bars[-1]["c"] if bars else None
        ds[key] = {"symbol": r["symbol"], "name": names.get(r["symbol"], ""), "heads": heads, "prev_close": prev, "adj": "raw",
                   "gain_pct": round((float(r["entry"]) / prev - 1) * 100, 1) if prev else None}
        if i % 20 == 0:
            print(f"  {i}/{len(rows)}")
            json.dump(ds, open(path, "w", encoding="utf-8"))
    json.dump(ds, open(path, "w", encoding="utf-8"))
    no_news = sum(1 for v in ds.values() if not v["heads"])
    print(f"dataset: {len(ds)} trades, {no_news} with no company headline found now (counted as unclear)")


def message_for(v):
    words = sceptic.name_words(v["name"])
    heads = [dict(x, h=sceptic.hide_names(x["h"], v["symbol"], words),
                  summary=sceptic.hide_names(x["summary"], v["symbol"], words)) for x in v["heads"]]
    return sceptic.build_message(heads, v["gain_pct"] if v["gain_pct"] is not None else 0)


def summarize(g, label):
    take = [x for x in g if x["verdict"] != "PASS"]
    block = [x for x in g if x["verdict"] == "PASS"]
    avg = lambda xs: sum(x["r"] for x in xs) / len(xs) if xs else float("nan")
    print(f"\n== {label}: {len(g)} trades, avg {avg(g):+.2f}R, ${sum(x['pnl'] for x in g):+.0f}")
    print(f"   KEEP  {len(take):3} trades  avg {avg(take):+.2f}R  ${sum(x['pnl'] for x in take):+.0f}  wins {sum(x['r'] > 0 for x in take)}")
    print(f"   BLOCK {len(block):3} trades  avg {avg(block):+.2f}R  ${sum(x['pnl'] for x in block):+.0f}  wins {sum(x['r'] > 0 for x in block)}")
    if block and take:
        saved = -sum(x["pnl"] for x in block if x["pnl"] < 0)
        missed = sum(x["pnl"] for x in block if x["pnl"] > 0)
        rnd = random.Random(7)
        actual = avg(take)
        better = 0
        for _ in range(5000):
            s = rnd.sample(g, len(take))
            better += avg(s) >= actual
        print(f"   losses avoided ${saved:.0f}, wins missed ${missed:.0f}; random block of the same size does as well "
              f"or better {100 * better / 5000:.0f}% of the time")
    cats = {}
    for x in g:
        cats.setdefault(x["category"], []).append(x)
    for c, xs in sorted(cats.items(), key=lambda kv: -len(kv[1])):
        print(f"     {c:17} {len(xs):3} trades  avg {avg(xs):+.2f}R")


def grade(which):
    ds = json.load(open(os.path.join(OUT, "dataset.json"), encoding="utf-8"))
    if which == "all" and not os.path.exists(os.path.join(OUT, "LOCK.txt")):
        sys.exit("Write reports\\sceptic_bt\\LOCK.txt (prompt + model fixed) before grading the judge windows.")
    if which == "fresh" and not os.path.exists(os.path.join(OUT, "LOCK_FRESH.txt")):
        sys.exit("Write reports\\sceptic_bt\\LOCK_FRESH.txt before grading the fresh window.")
    windows = [DEV] if which == "dev" else [FRESH] if which == "fresh" else [DEV] + JUDGE
    out = []
    rows = [r for r in trades() if r["window"] in windows]
    for i, r in enumerate(rows):
        v = ds[f"{r['window']}|{r['symbol']}|{r['entry_ts']}"]
        if not v["heads"]:
            gr = {"category": "unclear", "real_catalyst": False, "explains_move": False, "reason": "no headline found", "ok": True, "ms": 0}
        else:
            gr = sceptic.grade(message_for(v))
        verdict = sceptic.decide(gr)
        out.append({"window": r["window"], "date": r["date"], "symbol": r["symbol"], "entry_ts": r["entry_ts"],
                    "r": float(r["r"]), "pnl": float(r["pnl"]), "gain_pct": v["gain_pct"],
                    "headline": v["heads"][0]["h"] if v["heads"] else "", "category": gr["category"],
                    "real_catalyst": gr["real_catalyst"], "explains_move": gr["explains_move"],
                    "verdict": verdict, "reason": gr["reason"], "ms": gr.get("ms", 0)})
        if i % 10 == 0:
            print(f"  graded {i}/{len(rows)}")
    errs = sum(x["verdict"] == "ERROR" for x in out)
    path = os.path.join(OUT, f"graded_{re.sub(r'[^A-Za-z0-9.-]+', '_', sceptic.MODEL)}_{which}.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)
    print(f"\nmodel {sceptic.MODEL}, errors {errs} (counted as KEEP), file {path}")
    if errs:
        print("  WARNING: errors are counted as KEEP; rerun to fill them from the API before judging.")
    for wnd in windows:
        summarize([x for x in out if x["window"] == wnd],
                  f"{'DEV' if wnd == DEV else 'FRESH' if wnd == FRESH else 'JUDGE'} window to {wnd}")
    if which == "all":
        summarize([x for x in out if x["window"] in JUDGE], "JUDGE windows together")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "build":
        build()
    elif cmd == "grade":
        grade(sys.argv[2] if len(sys.argv) > 2 else "dev")
    else:
        print(__doc__)
