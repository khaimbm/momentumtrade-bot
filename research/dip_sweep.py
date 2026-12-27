"""
dip SETTINGS MAP (2026-11-15). Research only: reads the backtest cache, changes nothing in the bot or settings.py.

Question: what is the "right" value of each dip setting? Method: replay dip + news the honest way (BT_HONEST=1,
0.5% slippage, SIP) on the 4 already-USED windows, changing ONE setting at a time around today's value, and show the
average R per window and pooled. A setting has a real "best value" only if neighbouring values agree and the same
value wins in every window. Otherwise the differences are noise.

This is a DEV map on used days, NOT a tuning run: nothing here may go live. A value that looks good in ALL windows
is only a candidate for ONE locked test on unused days (before 2024-04-04), with a LOCK.txt written first.
With ~60 rows, 2-3 rows will look "good" by luck alone.

Run:  uv run --python 3.12 --with requests --with yfinance --with tzdata dip_sweep.py
      $env:SWEEP_WINDOWS="paper"  (only some windows)   $env:SWEEP_ONLY="MIN_SURGE_PCT,TARGET_R"  (only some settings)
Output: reports/dip_sweep/sweep_result.txt and sweep.csv.  Not financial advice.
"""
import os, sys, csv, time, random, datetime as dt

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
os.environ["BT_HONEST"] = "1"
os.environ.setdefault("BT_SLIP", "0.5")
os.environ["BT_SET"] = "MIN_GAIN_PCT=10;REQUIRE_NEWS=1"
os.environ.pop("BT_END", None)
sys.argv = [sys.argv[0], "60", "dip"]
sys.path.insert(0, HERE)
import backtest_momentum as bt

bot = bt.bot
OUT = os.path.join(HERE, "reports", "dip_sweep")
WINDOWS = [("paper", 10, "2026-11-13"), ("to2025-09-30", 60, "2025-09-30"), ("to2025-07-07", 60, "2025-07-07"),
           ("to2025-05-07", 60, "2025-05-07")]
SWEEP = [
    ("MIN_SURGE_PCT", [2.0, 3.0, 4.0, 5.0, 6.0, 8.0]),
    ("SURGE_BARS", [5, 8, 10, 15, 20]),
    ("DIP_MAX_BARS", [4, 6, 8, 10, 12]),
    ("DIP_MIN_RETRACE", [0.20, 0.30, 0.40, 0.50]),
    ("DIP_MAX_RETRACE", [0.50, 0.62, 0.75, 0.90]),
    ("DRYUP_RATIO", [0.4, 0.6, 0.8, 1.0, 1.5]),
    ("REQUIRE_VOLUME_DRYUP", [True, False]),
    ("REQUIRE_ABOVE_VWAP", [True, False]),
    ("MIN_STOP_PCT", [0.5, 1.0, 1.5, 2.0, 3.0]),
    ("MAX_CHASE_PCT", [0.3, 0.5, 1.0, 2.0]),
    ("BREAK_BUFFER", [0.01, 0.02, 0.05]),
    ("STOP_BUFFER", [0.01, 0.02, 0.05]),
    ("TARGET_R", [1.0, 1.5, 2.0, 3.0]),
    ("BREAKEVEN_AT_R", [0.0, 0.5, 1.0]),
    ("MAX_HOLD_MIN", [15, 30, 60, 120]),
    ("MIN_RVOL", [0.5, 1.0, 2.0, 3.0]),
    ("MIN_GAIN_PCT", [10.0, 20.0, 30.0]),
]
LINES = []


def P(s=""):
    print(s, flush=True)
    LINES.append(s)


def load_window(days, end_s):
    """Same loading as backtest_momentum.main() (honest scan), so every file comes from the cache."""
    end = bot.et_naive(dt.datetime.now(dt.timezone.utc)).date() - dt.timedelta(days=1)
    end = min(end, dt.date.fromisoformat(end_s))
    cal = bt.get(f"{bot.TRADE}/calendar", {"start": (end - dt.timedelta(days=int(days * 1.7) + 10)).isoformat(),
                                           "end": end.isoformat()})[-days:]
    bt.LAST_DAY = cal[-1]["date"]
    infos = {c["date"]: {"date": c["date"], "open": bt.et_at(dt.date.fromisoformat(c["date"]), c["open"]),
                         "close": bt.et_at(dt.date.fromisoformat(c["date"]), c["close"])} for c in cal}
    syms = bt.universe()
    start = (dt.date.fromisoformat(cal[0]["date"]) - dt.timedelta(days=60)).isoformat()
    daily = bt.fetch_daily(syms, start, cal[-1]["date"])
    cands = bt.find_candidates(daily, list(infos))
    work = []
    for d, lst in cands.items():
        info, day = infos[d], []
        for c in lst:
            try:
                day.append((c, bt.minute_bars(c["sym"], info)))
            except RuntimeError as e:
                print(f"  skip {c['sym']} {d}: {e}")
        ranker = bt.DayRanker(day)
        for c, bars in day:
            first30 = [b for b in bars if info["open"] <= bot.parse(b["t"]) < info["open"] + dt.timedelta(minutes=30)]
            if min(len(first30) / 30, 1.0) < bt.MIN_COVERAGE or len(bars) < 8:
                continue
            if not bt.ever_ranked(c, bars, info, ranker):
                continue
            raw, memo = ranker.fn(c["sym"]), {}

            def rank_fn(now, gain, raw=raw, memo=memo):          # same answer every replay: remember it
                if now not in memo:
                    memo[now] = raw(now, gain)
                return memo[now]
            work.append((d, dict(c, rank_fn=rank_fn), info, bars, bt.news_for(c["sym"], info)))
    return work, cal[0]["date"], cal[-1]["date"]


def replay(work):
    by_day = {}
    for d, c, info, bars, news in work:
        by_day.setdefault(d, []).extend(bt.simulate(c, info, bars, news, {}, "dip"))
    trades, ks = [], {"history": [], "from": 0, "until": "", "why": ""}
    for d in sorted(by_day):
        trades += bt.apply_limits(by_day[d], ks)
    return [t["r"] for t in sorted(trades, key=lambda t: t["entry_ts"])]


def fmt(v):
    return str(v) if isinstance(v, bool) else f"{v:g}"


def main():
    only_w = [x for x in os.environ.get("SWEEP_WINDOWS", "").split(",") if x]
    only_s = [x for x in os.environ.get("SWEEP_ONLY", "").split(",") if x]
    wins = [w for w in WINDOWS if not only_w or w[0] in only_w]
    sweep = [s for s in SWEEP if not only_s or s[0] in only_s]
    base = {name: getattr(bot, name) for name, _ in SWEEP}
    configs = [("BASE", None)] + [(name, v) for name, vals in sweep for v in vals if v != base[name]]
    res = {k: {} for k in configs}                         # config -> window -> [R]
    P(f"dip + news, honest scan, {bt.SLIP}% slippage, one setting changed at a time. {len(configs)} rows, "
      f"{len(wins)} windows (all already used).")
    P("Today's values: " + ", ".join(f"{k}={fmt(v)}" for k, v in base.items()))
    for wname, days, end in wins:
        t0 = time.time()
        print(f"\nLoading window {wname} ({days} days to {end}) from the cache...", flush=True)
        work, d0, d1 = load_window(days, end)
        print(f"  {len(work)} stock-days ({d0}..{d1}), loaded in {time.time() - t0:.0f} s", flush=True)
        t0 = time.time()
        for n, (name, v) in enumerate(configs):
            if name != "BASE":
                bot.set_setting(name, v)
            res[(name, v)][wname] = replay(work)
            if name != "BASE":
                bot.set_setting(name, base[name])
            if n == 0:
                r = res[(name, v)][wname]
                print(f"  BASE: {len(r)} trades, avg {sum(r) / max(1, len(r)):+.2f}R; one replay took "
                      f"{time.time() - t0:.0f} s, so about {(time.time() - t0) * len(configs) / 60:.0f} min for this window",
                      flush=True)
            elif n % 10 == 0:
                print(f"  {n}/{len(configs)}", flush=True)
        del work

    def row(k):
        per = [res[k].get(w[0], []) for w in wins]
        allr = [r for p in per for r in p]
        n = len(allr)
        avg = sum(allr) / n if n else 0.0
        rnd = random.Random(1)
        bs = sorted(sum(rnd.choice(allr) for _ in allr) / n for _ in range(2000)) if n else [0.0] * 2000
        pos = sum(1 for p in per if p and sum(p) > 0)
        return per, n, avg, bs[50], bs[1949], pos, (sum(r > 0 for r in allr) / n if n else 0.0)

    b_per, b_n, b_avg, *_ = row(("BASE", None))
    P()
    head = f"{'setting = value':<30}" + "".join(f"{w[0][-10:]:>17}" for w in wins) + \
        f"{'ALL':>8}{'win':>6}{'avg R':>8}{'95% range':>17}{'vs now':>8}{'windows +':>11}"
    P(head)
    P("-" * len(head))
    out_rows, good = [], []
    last = None
    for k in configs:
        name, v = k
        if name != last and name != "BASE":
            P()
            # show today's value in its place in the list as a reference row
        last = name
        per, n, avg, lo, hi, pos, wr = row(k)
        label = "TODAY'S SETTINGS" if name == "BASE" else f"{name} = {fmt(v)}"
        cells = "".join(f"{len(p):>6} {sum(p) / len(p) if p else 0:>+6.2f}R  " for p in per)
        mark = ""
        if name != "BASE" and n >= 100 and pos == len(wins) and lo > 0:
            mark = "  <-- all windows +, range above 0"
            good.append(label)
        P(f"{label:<30}{cells}{n:>7}{wr:>6.0%}{avg:>+7.2f}R  {lo:>+6.2f}..{hi:>+5.2f}{avg - b_avg:>+8.2f}{pos:>6}/{len(wins)}{mark}")
        out_rows.append([name, "" if v is None else fmt(v), n, round(wr, 3), round(avg, 3), round(lo, 3), round(hi, 3),
                         round(avg - b_avg, 3), pos] + [x for p in per for x in (len(p), round(sum(p) / len(p), 3) if p else 0)])
    P()
    P("How to read: each window cell = trades and average R. 'vs now' = average R minus today's settings.")
    P("A real best value shows as a smooth hill (neighbours agree) that is positive in every window.")
    P(f"Rows positive in every window with the whole 95% range above 0R: {', '.join(good) if good else 'NONE'}")
    P("Even such a row is only a candidate for ONE locked test on unused days. Nothing here is a live rule.")
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "sweep.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["setting", "value", "trades", "win_rate", "avg_r", "lo95", "hi95", "vs_today", "windows_positive"]
                   + [f"{x[0]}_{s}" for x in wins for s in ("trades", "avg_r")])
        w.writerows(out_rows)
    with open(os.path.join(OUT, "sweep_result.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(LINES) + "\n")
    print(f"\nSaved: {os.path.join(OUT, 'sweep_result.txt')} and sweep.csv")


if __name__ == "__main__":
    main()
