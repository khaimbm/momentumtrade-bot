"""
Daily SWING setups from the Velotrade article (2026-11-15). LONG ONLY, research only, separate from the bot.
Rules written down BEFORE the first run and not tuned afterwards (DEV run on already-used cached days).

All: daily bars from bt_cache\\swing (reuses trend_daily_bt / swing_earn_bt), price >= $5, $10M+/day, signal on a
daily close, fill at the NEXT open (+ slippage), stop fills at min(open, stop) (gaps go through stops), target fills
at max(open, target), max hold 20 trading days (then sell at that close). One trade per stock at a time.
R = return / (entry - stop) / entry, so 2R target = +2.0R.

  ema20   20 EMA pullback: EMA20 rising (above its value 5 days ago), close > 50-day average, one of the last 3 lows
          touched EMA20, today closes above yesterday's high and above EMA20 (bullish close). Stop 0.1 ATR under the
          lowest low of the last 5 days. Target = the closer of 2R and the 20-day swing high (if it is above entry).
  retest  Breakout and retest: resistance = highest high of the 20 days before the breakout day, base (20-day range)
          <= 25% of resistance. Breakout = a close above resistance. Within the next 10 days a retest: low <= 1% above
          resistance, close > resistance and close > open -> signal. A close back under resistance first = cancelled.
          Stop 0.1 ATR under the retest low. Target = measured move (resistance + base height); 2R if that is closer.
  flag    Flag continuation: pole = close up >= 15% within 5 days. Flag = 3-10 days after the pole top, never closing
          more than half the pole back, average volume lower than the pole's. Signal = a close above the flag's high
          (highest high since the pole top). Stop = flag low. Target = the closer of entry + pole length and 2R.

SW_DAYS = trading days that may have entries (default 730, about 3 years of the cache). $env:SW_SLIP="0.5" = percent.
Run:  $env:SW_END="2026-11-08"; uv run --python 3.12 --with requests swing_setups_bt.py   (SW_END reuses the cache)
Not financial advice.
"""
import os, sys, csv, random

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
import trend_daily_bt as td

sw = td.sw
SLIP = td.SLIP                     # fraction; set $env:SW_SLIP in percent (swing_earn_bt reads it)
DAYS = int(os.environ.get("SW_DAYS", "730"))
MAXHOLD = 20
OUT = os.path.join(HERE, "reports", "swing_setups_bt")


def sma(xs, n):
    return [sum(xs[i - n + 1:i + 1]) / n if i >= n - 1 else None for i in range(len(xs))]


def run_trade(sym, b, i, stop, target_fn):
    """Signal on bar i's close; fill next open. target_fn(entry, risk) -> target price."""
    j = i + 1
    if j >= len(b):
        return None, i
    entry = b[j][1] * (1 + SLIP)
    risk = entry - stop
    if risk <= 0:
        return None, i
    tgt = target_fn(entry, risk)
    ex = None
    k = j
    while k < len(b):
        o, h, l, c = b[k][1], b[k][2], b[k][3], b[k][4]
        if l <= stop:
            ex, why = min(o, stop), "stop"; break
        if h >= tgt:
            ex, why = max(o, tgt), "target"; break
        if k - j >= MAXHOLD - 1:
            ex, why = c, "20 days"; break
        k += 1
    if ex is None:
        k = len(b) - 1; ex, why = b[k][4], "open at end"
    ex *= (1 - SLIP)
    ret = ex / entry - 1
    return dict(sym=sym, date=b[i][0], entry_date=b[j][0], exit_date=b[k][0], entry=entry, exit=ex, why=why,
                ret=ret, r=(ex - entry) / risk, risk_pct=risk / entry,
                dv=sum(r[4] * r[5] for r in b[i - 20:i]) / 20), k


def run_ema20(sym, b, start, check_liq=True):
    c = [r[4] for r in b]
    e20, s50, a = td.ema(c, 20), sma(c, 50), td.atr(b)
    out, i = [], 60
    while i < len(b) - 1:
        if (b[i][0] >= start and e20[i] > e20[i - 5] and s50[i] and c[i] > s50[i]
                and any(b[k][3] <= e20[k] for k in (i - 2, i - 1, i))
                and c[i] > b[i - 1][2] and c[i] > e20[i] and c[i] > b[i][1]
                and (not check_liq or td.liquid(b, i))):
            stop = min(r[3] for r in b[i - 4:i + 1]) - 0.1 * a[i]
            swing_hi = max(r[2] for r in b[i - 19:i + 1])
            t, k = run_trade(sym, b, i, stop,
                             lambda e, rk: min(e + 2 * rk, swing_hi) if swing_hi > e else e + 2 * rk)
            if t:
                out.append(t); i = k
        i += 1
    return out


def run_retest(sym, b, start, check_liq=True):
    c = [r[4] for r in b]
    a = td.atr(b)
    out, i = [], 60
    while i < len(b) - 1:
        res = max(r[2] for r in b[i - 20:i])
        lo = min(r[3] for r in b[i - 20:i])
        if c[i] > res and (res - lo) <= 0.25 * res and c[i - 1] <= res:      # breakout day i
            for k in range(i + 1, min(i + 11, len(b) - 1)):
                d, o, h, l, cl, v = b[k]
                if cl < res:
                    break                                                    # failed back into the range
                if l <= res * 1.01 and cl > o:
                    if d >= start and (not check_liq or td.liquid(b, k)):
                        stop = l - 0.1 * a[k]
                        mm = res + (res - lo)
                        t, e = run_trade(sym, b, k, stop, lambda en, rk: min(mm, en + 2 * rk) if mm > en else en + 2 * rk)
                        if t:
                            out.append(t); i = e
                    break
        i += 1
    return out


def run_flag(sym, b, start, check_liq=True):
    c = [r[4] for r in b]
    v = [r[5] for r in b]
    out, i = [], 60
    while i < len(b) - 1:
        # pole top at p: close up >= 15% vs 5 days earlier, and p is the highest close of that run
        p = i
        base = min(c[p - 5:p])
        if c[p] >= 1.15 * base and c[p] == max(c[p - 5:p + 1]):
            pole_lo = min(r[3] for r in b[p - 5:p + 1])
            pole = b[p][2] - pole_lo
            pole_vol = sum(v[p - 5:p + 1]) / 6
            done = False
            for k in range(p + 3, min(p + 11, len(b) - 1)):
                flag = b[p + 1:k]                                            # flag bars before today
                fhi = max([b[p][2]] + [r[2] for r in flag])
                flo = min(r[3] for r in flag)
                if min(r[4] for r in flag) < b[p][2] - 0.5 * pole or fhi > b[p][2]:
                    break                                                    # retraced > half / made a new high = no flag
                if c[k] > fhi:
                    if (sum(r[5] for r in flag) / len(flag) < pole_vol and b[k][0] >= start
                            and (not check_liq or td.liquid(b, k))):
                        stop = min(flo, b[k][3])
                        t, e = run_trade(sym, b, k, stop, lambda en, rk: min(en + pole, en + 2 * rk))
                        if t:
                            out.append(t); i = e; done = True
                    break
                if c[k] < b[p][2] - 0.5 * pole:
                    break
            if done:
                continue
        i += 1
    return out


def rstats(label, tr):
    td.stats(label, tr)
    if tr:
        rs = [t["r"] for t in tr]
        random.seed(2)
        bs = sorted(sum(random.choice(rs) for _ in rs) / len(rs) for _ in range(2000))
        med_risk = sorted(t["risk_pct"] for t in tr)[len(tr) // 2]
        print(f"{'':<34}        avg {sum(rs) / len(rs):+.2f}R (95% {bs[50]:+.2f}..{bs[1949]:+.2f})  "
              f"median stop distance {med_risk:.1%}")


def main():
    syms = sw.universe()
    bars = sw.daily(syms + ["SPY"], sw.START - td.dt.timedelta(days=45), sw.END)
    spyb = bars.pop("SPY")
    spy = {r[0]: r[4] for r in spyb}
    start = spyb[-min(DAYS, len(spyb) - 70)][0]
    s0, s1 = spy[start], spyb[-1][4]
    print(f"{len(bars)} stocks; entries from {start} to {spyb[-1][0]}; slippage {SLIP * 100:.1f}% each way; "
          f"price >= $5, $10M+/day. SPY over the same days: {s1 / s0 - 1:+.1%}\n")
    os.makedirs(OUT, exist_ok=True)
    for name, fn in (("ema20", run_ema20), ("retest", run_retest), ("flag", run_flag)):
        tr = []
        for s, b in bars.items():
            if len(b) > 80:
                tr += fn(s, b, start)
        tr = td.add_spy(tr, spy)
        tr.sort(key=lambda t: t["entry_date"])
        print(f"=== {name} ===")
        rstats("  all signals", tr)
        if tr:
            mid = tr[len(tr) // 2]["entry_date"]
            rstats(f"  first half (before {mid})", [t for t in tr if t["entry_date"] < mid])
            rstats("  second half", [t for t in tr if t["entry_date"] >= mid])
            for y in sorted({t["entry_date"][:4] for t in tr}):
                td.stats(f"  {y}", [t for t in tr if t["entry_date"][:4] == y])
            for lo, hi in ((5, 20), (20, 100), (100, 1e9)):
                td.stats(f"  ${lo}-{hi if hi < 1e9 else 'up'}", [t for t in tr if lo <= t["entry"] < hi])
            why = {}
            for t in tr:
                why[t["why"]] = why.get(t["why"], 0) + 1
            print("  exits:", why)
            for slots in (2, 5):
                n, end, dd = td.account(tr, slots)
                print(f"  $1,000 account, {slots} slots: took {n}, ended ${end:,.2f} ({end / 1000 - 1:+.1%}), "
                      f"worst drawdown {dd:.1%}")
        with open(os.path.join(OUT, f"{name}_{DAYS}d_trades.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["signal_date", "symbol", "entry_date", "entry", "exit_date", "exit", "why", "ret_pct", "R",
                        "vs_spy_pct"])
            for t in tr:
                w.writerow([t["date"], t["sym"], t["entry_date"], round(t["entry"], 4), t["exit_date"],
                            round(t["exit"], 4), t["why"], round(t["ret"] * 100, 2), round(t["r"], 3),
                            round(t["xs"] * 100, 2)])
        print()
    print("Pass bar: avg R and vs SPY > 0 with the 95% range above 0, both halves positive, $1,000 account beats SPY.")


if __name__ == "__main__":
    main()
