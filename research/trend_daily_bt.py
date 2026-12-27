"""
Daily trend backtest of two TradingView scripts (2026-11-09), LONG ONLY, separate from the bot (nothing trades).

  jas   "9EMA + VWAP x 20EMA (Daily)" by jaspreet1998: buy on the first day EMA9 > EMA20, rolling 20-day VWAP > EMA20
        and close > EMA20; stop = signal close - 2 x ATR14 (fixed); sell on the first day all three are below EMA20.
  bp    "Strategy Auto-Optimized by Backpulse": buy when EMA14 crosses above EMA44 and close > EMA44; exits: ATR14 x 2.5
        trailing stop (ratchets up on each close) or a +6% take profit. Long Only mode, so a cross down does not exit.
  bp_round  the same with plain round numbers EMA10 / EMA50 (if only the "optimized" 14/44 works, it is curve-fit).

Like TradingView: signals on a day's close, orders fill at the NEXT day's open; a stop or target touched intraday
fills at its price (or at the open if the day opens beyond it); stop first if a day touches both. One position per
stock. Slippage SW_SLIP % each way (default 0.2). Stocks: NASDAQ/NYSE/AMEX, price >= $5, 20-day average dollar
volume >= $10M at the signal. SPY row = the same rules run on SPY alone.
Data: the daily bars already cached by swing_earn_bt.py (bt_cache\\swing), so it is quick.
Run:  uv run --python 3.12 --with requests trend_daily_bt.py
Biases: survivorship (only stocks listed today), no dividends, small-cap fills at the open assumed. Not financial advice.
"""
import os, sys, csv, math, random, datetime as dt

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
import swing_earn_bt as sw

SLIP = sw.SLIP
MIN_PX, MIN_DV, WARM = 5.0, 10e6, 60
OUT = os.path.join(HERE, "reports", "trend_bt")


def ema(xs, n):
    out, k, e = [], 2 / (n + 1), None
    for x in xs:
        e = x if e is None else e + k * (x - e)
        out.append(e)
    return out


def atr(b, n=14):
    out, a = [], None
    for i, r in enumerate(b):
        tr = r[2] - r[3] if i == 0 else max(r[2] - r[3], abs(r[2] - b[i - 1][4]), abs(r[3] - b[i - 1][4]))
        a = tr if a is None else (a * (n - 1) + tr) / n
        out.append(a)
    return out


def liquid(b, i):
    if b[i][4] < MIN_PX or i < 20:
        return False
    return sum(r[4] * r[5] for r in b[i - 20:i]) / 20 >= MIN_DV


def run_jas(sym, b, check_liq=True):
    c = [r[4] for r in b]
    e9, e20, a = ema(c, 9), ema(c, 20), atr(b)
    vw = []
    for i in range(len(b)):
        w = b[max(0, i - 19):i + 1]
        v = sum(r[5] for r in w)
        vw.append(sum((r[2] + r[3] + r[4]) / 3 * r[5] for r in w) / v if v else c[i])
    buy = [e9[i] > e20[i] and vw[i] > e20[i] and c[i] > e20[i] for i in range(len(b))]
    sell = [e9[i] < e20[i] and vw[i] < e20[i] and c[i] < e20[i] for i in range(len(b))]
    trades, i = [], WARM
    while i < len(b) - 1:
        if buy[i] and not buy[i - 1] and (not check_liq or liquid(b, i)):
            stop = c[i] - 2 * a[i]
            j = i + 1
            entry = b[j][1] * (1 + SLIP)
            ex = None
            while j < len(b):
                o, h, l = b[j][1], b[j][2], b[j][3]
                if l <= stop:
                    ex, why = min(o, stop) * (1 - SLIP), "stop"; break
                if sell[j] and not sell[j - 1] and j + 1 < len(b):
                    j += 1; ex, why = b[j][1] * (1 - SLIP), "signal"; break
                j += 1
            if ex is None:
                j = len(b) - 1; ex, why = c[j] * (1 - SLIP), "open at end"
            trades.append(dict(sym=sym, date=b[i][0], entry_date=b[i + 1][0], exit_date=b[j][0], entry=entry,
                               exit=ex, why=why, ret=ex / entry - 1, dv=sum(r[4] * r[5] for r in b[i - 20:i]) / 20))
            i = j
        i += 1
    return trades


def run_bp(sym, b, fast=14, slow=44, mult=2.5, tp=0.06, check_liq=True):
    c = [r[4] for r in b]
    ef, es, a = ema(c, fast), ema(c, slow), atr(b)
    trades, i = [], WARM
    while i < len(b) - 1:
        if ef[i] > es[i] and ef[i - 1] <= es[i - 1] and c[i] > es[i] and (not check_liq or liquid(b, i)):
            trail = c[i] - mult * a[i]
            j = i + 1
            entry = b[j][1] * (1 + SLIP)
            target = b[j][1] * (1 + tp)                    # TradingView: position average price (the fill) + 6%
            ex = None
            while j < len(b):
                o, h, l = b[j][1], b[j][2], b[j][3]
                if l <= trail:
                    ex, why = min(o, trail) * (1 - SLIP), "trail stop"; break
                if h >= target:
                    ex, why = max(o, target) * (1 - SLIP), "target"; break
                trail = max(trail, c[j] - mult * a[j])
                j += 1
            if ex is None:
                j = len(b) - 1; ex, why = c[j] * (1 - SLIP), "open at end"
            trades.append(dict(sym=sym, date=b[i][0], entry_date=b[i + 1][0], exit_date=b[j][0], entry=entry,
                               exit=ex, why=why, ret=ex / entry - 1, dv=sum(r[4] * r[5] for r in b[i - 20:i]) / 20))
            i = j
        i += 1
    return trades


def run_ut(sym, b, key=3.0, atr_n=10, vol_mult=1.2, stop_mult=2.0, check_liq=True):
    """UT Bot Strategy with Risk Management [TradeIQ], Long only, its defaults (added 2026-11-09):
    trailing line ts = close -/+ key x ATR10 (QuantNomad UT Bot), buy when the close crosses above ts on a bar with
    volume >= 1.2 x the 20-bar average (previous bars); fixed stop = signal close - 2 x ATR14; the opposite UT signal
    (close crosses below ts) closes the trade at the next open, even when its own filter would block a new entry."""
    c = [r[4] for r in b]
    xa, a = atr(b, atr_n), atr(b)
    ts, prev = [], 0.0
    for i in range(len(b)):
        s, s1, nl = c[i], (c[i - 1] if i else 0.0), key * xa[i]
        if s > prev and s1 > prev:
            t = max(prev, s - nl)
        elif s < prev and s1 < prev:
            t = min(prev, s + nl)
        else:
            t = s - nl if s > prev else s + nl
        ts.append(t); prev = t
    up = [i > 0 and c[i] > ts[i] and c[i - 1] <= ts[i - 1] for i in range(len(b))]
    dn = [i > 0 and c[i] < ts[i] and c[i - 1] >= ts[i - 1] for i in range(len(b))]
    trades, i = [], WARM
    while i < len(b) - 1:
        vavg = sum(r[5] for r in b[i - 20:i]) / 20
        if up[i] and b[i][5] >= vol_mult * vavg and (not check_liq or liquid(b, i)):
            stop = c[i] - stop_mult * a[i]
            j = i + 1
            entry = b[j][1] * (1 + SLIP)
            ex = None
            while j < len(b):
                o, l = b[j][1], b[j][3]
                if l <= stop:
                    ex, why = min(o, stop) * (1 - SLIP), "stop"; break
                if dn[j] and j + 1 < len(b):
                    j += 1; ex, why = b[j][1] * (1 - SLIP), "UT sell"; break
                j += 1
            if ex is None:
                j = len(b) - 1; ex, why = c[j] * (1 - SLIP), "open at end"
            trades.append(dict(sym=sym, date=b[i][0], entry_date=b[i + 1][0], exit_date=b[j][0], entry=entry,
                               exit=ex, why=why, ret=ex / entry - 1, dv=sum(r[4] * r[5] for r in b[i - 20:i]) / 20))
            i = j
        i += 1
    return trades


def add_spy(tr, spy):
    for t in tr:
        s0, s1 = spy.get(t["entry_date"]), spy.get(t["exit_date"])
        t["xs"] = t["ret"] - (s1 / s0 - 1 if s0 and s1 else 0)
        t["days"] = (dt.date.fromisoformat(t["exit_date"]) - dt.date.fromisoformat(t["entry_date"])).days
    return tr


def stats(label, tr):
    if not tr:
        print(f"{label:<34} 0 trades"); return
    r = [t["ret"] for t in tr]; x = [t["xs"] for t in tr]
    random.seed(1)
    bs = sorted(sum(random.choice(r) for _ in r) / len(r) for _ in range(2000))
    print(f"{label:<34} {len(tr):>5} tr  win {sum(v > 0 for v in r) / len(r):>4.0%}  avg {sum(r) / len(r) * 100:+6.2f}% "
          f"(95% {bs[50] * 100:+.2f}..{bs[1949] * 100:+.2f})  vs SPY {sum(x) / len(x) * 100:+6.2f}%  "
          f"hold {sorted(t['days'] for t in tr)[len(tr) // 2]:>3} d")


def account(tr, slots=2, cash0=1000.0):
    """$1,000 split into `slots`; on a day with more signals than free slots, the most liquid stocks go first."""
    cash, open_, taken, curve = cash0, [], 0, []
    by = {}
    for t in tr:
        by.setdefault(t["entry_date"], []).append(t)
    days = sorted({t["entry_date"] for t in tr} | {t["exit_date"] for t in tr})
    for d in days:
        for p in [p for p in open_ if p["exit_date"] == d]:
            cash += p["size"] * (1 + p["ret"]); open_.remove(p)
        eq = cash + sum(p["size"] for p in open_)
        for t in sorted(by.get(d, []), key=lambda t: -t["dv"]):
            if len(open_) < slots and t["exit_date"] > d:
                size = min(cash, eq / slots)
                if size < 50:
                    break
                cash -= size; open_.append(dict(t, size=size)); taken += 1
        curve.append(cash + sum(p["size"] for p in open_))
    peak, dd = cash0, 0.0
    for v in curve:
        peak = max(peak, v); dd = min(dd, v / peak - 1)
    return taken, (curve[-1] if curve else cash0), dd


def main():
    syms = sw.universe()
    bars = sw.daily(syms + ["SPY"], sw.START - dt.timedelta(days=45), sw.END)
    spyb = bars.pop("SPY")
    spy = {r[0]: r[4] for r in spyb}
    first = spyb[WARM][0]
    print(f"{len(bars)} stocks, signals from {first} to {sw.END} (first {WARM} days are indicator warm-up), "
          f"slippage {SLIP * 100:.1f}% each way, price >= $5, $10M+/day.")
    s_start, s_end = spy[first], spyb[-1][4]
    print(f"SPY buy-and-hold over the same window: {s_end / s_start - 1:+.1%}\n")
    runs = {"jas": lambda s, b, q=True: run_jas(s, b, q),
            "bp": lambda s, b, q=True: run_bp(s, b, 14, 44, check_liq=q),
            "bp_round": lambda s, b, q=True: run_bp(s, b, 10, 50, check_liq=q),
            "ut": lambda s, b, q=True: run_ut(s, b, check_liq=q),
            "ut_novol": lambda s, b, q=True: run_ut(s, b, vol_mult=0, check_liq=q)}
    only = [x for x in os.environ.get("TD_RUNS", "").split(",") if x]   # e.g. $env:TD_RUNS="ut,ut_novol"
    if only:
        runs = {k: v for k, v in runs.items() if k in only}
    os.makedirs(OUT, exist_ok=True)
    mid = None
    for name, fn in runs.items():
        tr = []
        for s, b in bars.items():
            if len(b) > WARM + 2:
                tr += fn(s, b)
        tr = add_spy(tr, spy)
        tr.sort(key=lambda t: t["entry_date"])
        mid = mid or tr[len(tr) // 2]["entry_date"] if tr else mid
        print(f"=== {name} ===")
        stats("  all signals", tr)
        stats(f"  first half (before {mid})", [t for t in tr if t["entry_date"] < mid])
        stats("  second half", [t for t in tr if t["entry_date"] >= mid])
        for y in sorted({t["entry_date"][:4] for t in tr}):
            stats(f"  {y}", [t for t in tr if t["entry_date"][:4] == y])
        for lo, hi in ((5, 20), (20, 100), (100, 1e9)):
            stats(f"  ${lo}-{hi if hi < 1e9 else 'up'}", [t for t in tr if lo <= t["entry"] < hi])
        why = {}
        for t in tr:
            why[t["why"]] = why.get(t["why"], 0) + 1
        print("  exits:", why)
        sp = add_spy(fn("SPY", spyb, False), spy)
        stats("  on SPY alone", sp)
        if sp:
            g = math.prod(1 + t["ret"] for t in sp)
            print(f"  SPY alone, compounded: {g - 1:+.1%} (buy-and-hold {s_end / s_start - 1:+.1%})")
        for slots in (2, 5):
            n, end, dd = account(tr, slots)
            print(f"  $1,000 account, {slots} slots: took {n}, ended ${end:,.2f} ({end / 1000 - 1:+.1%}), worst drawdown {dd:.1%}")
        with open(os.path.join(OUT, f"{name}_trades.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["signal_date", "symbol", "entry_date", "entry", "exit_date", "exit", "why", "ret_pct", "vs_spy_pct"])
            for t in tr:
                w.writerow([t["date"], t["sym"], t["entry_date"], round(t["entry"], 4), t["exit_date"], round(t["exit"], 4),
                            t["why"], round(t["ret"] * 100, 2), round(t["xs"] * 100, 2)])
        print()
    print("Pass bar: positive in BOTH halves and better than SPY (vs SPY > 0), and the account beats SPY buy-and-hold.")


if __name__ == "__main__":
    main()
