r"""
ORB on "stocks in play", rebuilt 2026-11-14 as a BACKTEST-ONLY research script (STRATEGY_GUIDE.md section 11, task 4).
After Zarattini, Barbon & Aziz (2024), "A Profitable Day Trading Strategy For The U.S. Equity Market" (SSRN 4729284).
The bot never imports this file. Design notes: orb_sip_design.md. The old orb_sip (removed 2026-11-05) ranked the
stocks in play on IEX volume (only 41% the same stocks as a full-market ranking); this one ranks on FULL-MARKET (SIP)
first-5-minute volume, which is what the paper did. Long side only (the account cannot short).

Rules (all known at the minute they are used):
  Universe   : open > $5, 14-day average volume >= 1M shares, 14-day ATR > $0.50 (SIP daily bars up to yesterday).
  In play    : first 5-minute bar volume / its own average over the previous 14 days >= 1.0, top 20 of the day.
  Direction  : first 5-minute bar green -> long setup (red = short in the paper: skipped here).
  Entry      : a 1-minute bar trades above the 5-minute high + $0.01, from 9:35 ET until ORB_UNTIL.
  Stop       : ORB_STOP=atr   -> 10% of the 14-day ATR under the entry (the paper), at least 0.3% / 5 cents away
               ORB_STOP=range -> 2 cents under the low of the first 5 minutes
  Exit       : stop, or flat 5 minutes before the close (no target, no 60-minute limit).
  Size       : min($10 risk / stop distance, $500 / price), like the bot.

Run (PowerShell):
  $env:BT_END="2024-07-05"; $env:BT_SLIP="0.2"; $env:ORB_STOP="range"
  uv run --python 3.12 --with requests --with yfinance --with tzdata orb_bt.py 60
Env: BT_END (last test day), BT_SLIP (% slippage on entry and stop, default 0.2), ORB_STOP (atr | range | both),
     ORB_UNTIL (last entry ET, default 15:30), ORB_TAG (name for the trades file in reports\orb_bt\).
Not financial advice. Paper research only.
"""
import os, sys, csv, math, hashlib, re, datetime as dt

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
import backtest_momentum as bt          # its downloads, cache and report maths (loads momentum_bot.py as bt.bot; no orders)

bot = bt.bot
DAYS = bt.DAYS if len(sys.argv) > 1 else 60
SLIP = bt.SLIP
MIN_PRICE, MIN_AVG_VOL, MIN_ATR = 5.0, 1_000_000, 0.50
LOOKBACK, RANGE_MIN, MIN_RVOL, TOP_N = 14, 5, 1.0, 20
ATR_STOP, MIN_STOP_PCT = 0.10, 0.3
STOPS = {"both": ["atr", "range"]}.get(os.environ.get("ORB_STOP", "range"), [os.environ.get("ORB_STOP", "range")])
UNTIL = os.environ.get("ORB_UNTIL", "15:30")
TAG = os.environ.get("ORB_TAG", "orb")
OUT = os.path.join(HERE, "reports", "orb_bt")
if any(s not in ("atr", "range") for s in STOPS):
    sys.exit("ORB_STOP must be atr, range or both")


# ---------------- pure rules ----------------
def orb_stats(prev_daily, prev_first5):
    """Numbers known before the open. prev_daily: daily bars before today, oldest first; prev_first5: the first-5-minute
    volumes of the previous trading days (0 = no trades). None when the history is too short."""
    d, v5 = prev_daily[-(LOOKBACK + 1):], prev_first5[-LOOKBACK:]
    if len(d) < LOOKBACK + 1 or len(v5) < LOOKBACK // 2 + 1 or not sum(v5):
        return None
    tr = [max(b["h"], a["c"]) - min(b["l"], a["c"]) for a, b in zip(d, d[1:])]
    return {"avg": sum(b["v"] for b in d[1:]) / LOOKBACK, "atr": sum(tr) / LOOKBACK, "base5": sum(v5) / len(v5), "prev": d[-1]["c"]}


def in_universe(st, open_px):
    return bool(st) and open_px > MIN_PRICE and st["avg"] >= MIN_AVG_VOL and st["atr"] > MIN_ATR


def find_orb(bars, t_open, atr, stop_mode):
    """Long setup from the first RANGE_MIN minutes (bars: 1-minute, oldest first), or None (red / flat / no bars)."""
    end = t_open + dt.timedelta(minutes=RANGE_MIN)
    rng = [b for b in bars if bot.parse(b["t"]) < end]
    if not rng or not atr or rng[-1]["c"] <= rng[0]["o"]:
        return None
    hi, lo = max(b["h"] for b in rng), min(b["l"] for b in rng)
    trig = hi + bot.BREAK_BUFFER
    stop = trig - ATR_STOP * atr if stop_mode == "atr" else lo - bot.STOP_BUFFER
    return {"trigger": round(trig, 2), "stop": math.floor(stop * 100) / 100}


def replay_orb(cand, bars, info, stop_mode, slip, filings):
    """One stock-day, minute by minute, long only. Conservative fills as in strategies.replay_exit: inside one bar the
    stop wins, a gap through the stop fills at the open. Returns [] or [trade]."""
    ts = [bot.parse(b["t"]) for b in bars]
    t_from = info["open"] + dt.timedelta(minutes=RANGE_MIN)
    t_to = info["open"].replace(hour=int(UNTIL[:2]), minute=int(UNTIL[3:]), second=0, microsecond=0)
    flat = info["close"] - dt.timedelta(minutes=bot.FLAT_BEFORE_CLOSE_MIN)
    setup = None
    for i in range(len(bars) - 1):
        now = ts[i] + dt.timedelta(minutes=1)
        if now < t_from:
            continue
        if setup is None:
            setup = find_orb(bars[:i + 1], info["open"], cand["atr"], stop_mode)
            if not setup:
                return []
        if ts[i + 1] > t_to:
            return []
        trig, nxt = setup["trigger"], bars[i + 1]
        if ts[i + 1] - ts[i] > dt.timedelta(minutes=3) or nxt["h"] < trig:
            continue
        fill = max(nxt["o"], trig)
        if (fill / trig - 1) * 100 > bot.MAX_CHASE_PCT:
            continue
        if bot.SKIP_HALTED and bot.looks_halted(None, bars[:i + 1], now):
            continue
        if bot.SEC_CHECK and bot.sec_flags(filings(), now)[0]:
            return []
        entry = fill * (1 + slip / 100)
        gap = max(entry * MIN_STOP_PCT / 100, bot.MIN_STOP_CENTS / 100)      # the strategy's own minimum stop distance
        stop = min(setup["stop"], math.floor((entry - gap) * 100) / 100)
        risk = entry - stop
        qty = min(int(bot.MAX_LOSS_PER_TRADE // risk), int(bot.MAX_POSITION_USD // entry))
        if qty < 1:
            return []
        px, why, j = None, "end of data", len(bars) - 1
        for j in range(i + 1, len(bars)):
            b = bars[j]
            if j > i + 1 and b["o"] <= stop:
                px, why = b["o"], "stop (gap)"
            elif b["l"] <= stop:
                px, why = stop * (1 - slip / 100), "stop"
            elif ts[j] + dt.timedelta(minutes=1) >= flat:
                px, why = b["c"], "close"
            if px is not None:
                break
        if px is None:
            px = bars[-1]["c"]
        pnl = (px - entry) * qty
        return [{"symbol": cand["sym"], "date": info["date"], "entry_ts": ts[i + 1], "exit_ts": ts[j] + dt.timedelta(minutes=1),
                 "entry": round(entry, 3), "stop": stop, "exit": round(px, 3), "qty": qty, "pnl": round(pnl, 2),
                 "r": round(pnl / (qty * risk), 2), "risk_usd": round(qty * risk, 2), "reason": why, "stop_mode": stop_mode,
                 "rvol5": round(cand["rvol5"], 2), "rank": cand["rank"]}]
    return []


# ---------------- data ----------------
def first5_volumes(syms, info):
    """{symbol: full-market volume of the first 5-minute bar} for one day (missing = no trades in those 5 minutes)."""
    out = {}
    for k in range(0, len(syms), 100):
        batch = syms[k:k + 100]
        key = "orb5_%s_sip_%s" % (info["date"], hashlib.md5(",".join(batch).encode()).hexdigest()[:10])

        def run(batch=batch):
            rows, live = {}, list(batch)
            while live:
                p = {"symbols": ",".join(live), "timeframe": "5Min", "start": bt.utc_str(info["open"]),
                     "end": bt.utc_str(info["open"] + dt.timedelta(minutes=1)), "limit": 10000, "adjustment": "raw", "feed": "sip"}
                try:
                    j = bt.get(f"{bot.DATA}/v2/stocks/bars", p)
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
        out.update(bt.cached(key, run))
    return out


def picks_per_day(daily, days, infos):
    """Stocks in play per test day from data known at 9:35 ET only."""
    tests = days[LOOKBACK:]
    univ = {d: {} for d in tests}
    for sym, bs in daily.items():
        idx = {b["t"][:10]: k for k, b in enumerate(bs)}
        for d in tests:
            k = idx.get(d)
            if k is None:
                continue
            st = orb_stats(bs[:k], [1] * LOOKBACK)             # volumes come later; this only checks avg volume / ATR
            if in_universe(st, bs[k]["o"]):
                univ[d][sym] = k
    pool = sorted({s for u in univ.values() for s in u})
    print(f"{len(pool)} symbols pass the universe filter on at least one day "
          f"(median {sorted(len(u) for u in univ.values())[len(univ) // 2]} per day). First-5-minute bars, full market...", flush=True)
    v5 = {}
    for k, d in enumerate(days):
        v5[d] = first5_volumes(pool, infos[d])
        if k % 10 == 0:
            print(f"  {k + 1}/{len(days)} days", flush=True)
    picks = {}
    for t, d in enumerate(tests):
        prev, rows = days[t:t + LOOKBACK], []
        for sym, k in univ[d].items():
            if sym not in v5[d]:
                continue
            st = orb_stats(daily[sym][:k], [v5[p].get(sym, 0) for p in prev])
            if st:
                rows.append({"sym": sym, "atr": st["atr"], "rvol5": v5[d][sym] / st["base5"]})
        top = sorted((r for r in rows if r["rvol5"] >= MIN_RVOL), key=lambda r: -r["rvol5"])[:TOP_N]
        picks[d] = [dict(r, rank=n + 1) for n, r in enumerate(top)]
    return picks


# ---------------- report ----------------
def block(title, trades):
    m = bt.summarize(trades)
    print(f"\n{title}")
    if not m:
        print("  no trades")
        return
    n, pnls = m["n"], m["pnls"]
    rs = [t["r"] for t in trades]
    pf = "inf" if m["pf"] == float("inf") else f"{m['pf']:.2f}"
    print(f"  Trades: {n}   wins: {m['wins']} ({m['wins'] / n:.0%})   total P&L: ${m['pnl']:+.2f}   worst drawdown: ${m['dd']:.2f}   PF {pf}")
    print(f"  Average result per trade: {m['avg_r']:+.2f}R   (95% range from resampling: {m['lo']:+.2f}R to {m['hi']:+.2f}R)")
    h = n // 2
    if h:
        print(f"  First half of trades: ${sum(pnls[:h]):+.2f} ({sum(rs[:h]) / h:+.2f}R)   second half: ${sum(pnls[h:]):+.2f} ({sum(rs[h:]) / (n - h):+.2f}R)")
    print(f"  Average money at risk per trade: ${sum(t['risk_usd'] for t in trades) / n:.2f} (the $500 position cap binds before the $10 risk)")
    days = {}
    for t in trades:
        days[t["date"]] = days.get(t["date"], 0) + t["pnl"]
    best = max(days.values())
    months = {}
    for t in trades:
        months[t["date"][:7]] = months.get(t["date"][:7], 0) + t["pnl"]
    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    print("  By month: " + ", ".join(f"{k} ${v:+.2f}" for k, v in sorted(months.items())))
    print(f"  Best day ${best:+.2f}" + (f" = {best / m['pnl']:.0%} of the profit" if m["pnl"] > 0 else "")
          + "   ended: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))


def main():
    end = bot.et_naive(dt.datetime.now(dt.timezone.utc)).date() - dt.timedelta(days=1)
    if os.environ.get("BT_END"):
        end = min(end, dt.date.fromisoformat(os.environ["BT_END"]))
    cal = bt.get(f"{bot.TRADE}/calendar", {"start": (end - dt.timedelta(days=int((DAYS + LOOKBACK) * 1.7) + 10)).isoformat(),
                                           "end": end.isoformat()})[-(DAYS + LOOKBACK):]
    infos = {c["date"]: {"date": c["date"], "open": bt.et_at(dt.date.fromisoformat(c["date"]), c["open"]),
                         "close": bt.et_at(dt.date.fromisoformat(c["date"]), c["close"])} for c in cal}
    days = [c["date"] for c in cal]
    tests = days[LOOKBACK:]
    print(f"ORB stocks in play (full-market ranking, long only): {len(tests)} trading days {tests[0]} to {tests[-1]}, "
          f"stop {' and '.join(STOPS)}, entries until {UNTIL} ET, slippage {SLIP}%, bars {bt.FEED}", flush=True)
    syms = bt.universe(stocks_only=True)
    start = (dt.date.fromisoformat(days[0]) - dt.timedelta(days=40)).isoformat()
    daily = bt.fetch_daily(syms, start, days[-1], feed="sip")
    picks = picks_per_day(daily, days, infos)
    total = sum(len(v) for v in picks.values())
    print(f"{total} stocks in play ({total / len(tests):.1f} per day). Downloading their 1-minute bars...", flush=True)
    trades, sparse, green, done = {s: [] for s in STOPS}, 0, 0, 0
    for d in tests:
        info = infos[d]
        for c in picks[d]:
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{total}", flush=True)
            try:
                bars = bt.minute_bars(c["sym"], info)
            except RuntimeError as e:
                print(f"  skip {c['sym']} {d}: {e}")
                continue
            first30 = [b for b in bars if info["open"] <= bot.parse(b["t"]) < info["open"] + dt.timedelta(minutes=30)]
            if len(first30) < bt.MIN_COVERAGE * 30:
                sparse += 1
                continue
            green += bool(find_orb(bars, info["open"], c["atr"], "range"))
            for s in STOPS:
                trades[s] += replay_orb(c, bars, info, s, SLIP, lambda sym=c["sym"]: bt.sec_for(sym, days[-1]))
    print(f"\nFunnel: {total} stocks in play, {sparse} skipped (sparse minute data), {green} had a green first 5 minutes.")
    os.makedirs(OUT, exist_ok=True)
    for s in STOPS:
        every = sorted(trades[s], key=lambda t: t["entry_ts"])
        print("\n" + "=" * 78)
        print(f"RESULTS, stop = {s}: {len(tests)} days, slippage {SLIP}%, max loss ${bot.MAX_LOSS_PER_TRADE:.0f}, max position ${bot.MAX_POSITION_USD:.0f}")
        print("=" * 78)
        block("EVERY SIGNAL (long), no daily limits:", every)
        ks, live, by_day = {"history": [], "from": 0, "until": "", "why": ""}, [], {}
        for t in sorted(every, key=lambda t: t["rank"]):      # same minute: the highest relative volume first
            by_day.setdefault(t["date"], []).append(t)
        for d in sorted(by_day):
            live += bot.replay_limits(by_day[d], ks, bt.EQUITY)
        block("LIVE-LIKE (one position at a time, daily limits, kill switch):", sorted(live, key=lambda t: t["entry_ts"]))
        path = os.path.join(OUT, f"{TAG}_{s}_slip{str(SLIP).replace('.', '')}_trades.csv")
        with open(path, "w", newline="", encoding="utf-8") as f:
            cols = ["date", "symbol", "rank", "rvol5", "entry_ts", "exit_ts", "entry", "stop", "exit", "qty", "pnl", "r", "risk_usd",
                    "reason", "stop_mode"]
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(every)
        print(f"\nEvery signal is saved in {path}")
    print("\nCaveats: spreads are not simulated beyond the slippage %, delisted stocks are missing (survivorship), the paper's")
    print("results include shorts and 4x leverage, and a backtest that looks good is not proof. Paper research only.")


if __name__ == "__main__":
    main()
