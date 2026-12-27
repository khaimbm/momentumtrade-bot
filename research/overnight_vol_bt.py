"""
Volume shock -> overnight return backtest (2026-11-15). LONG ONLY, research only, separate from the bot: nothing
here trades or touches the bot.

Source: Cartea, Cucuringu, Jin, Wilson, "Volume Shocks and Overnight Returns" (Oxford, SSRN 5156605, Feb 2025):
stocks with an unusually high volume today have a higher return from today's CLOSE to tomorrow's OPEN (and no extra
return during the next day). Paper: all US common stocks 2000-2022, top fifth by shock about +71% a year equal-weighted,
+17% value-weighted, BEFORE costs.

Rules, written down BEFORE the first run and not tuned afterwards (DEV run on the cached, already-used daily bars):
  shock      today's volume / EMA of the PREVIOUS days' volume (60-day half-life), minus 1  (the paper's definition)
  universe   close >= $5 and 20-day average dollar volume >= $10M (so the closing / opening auctions have depth)
  trade      buy at today's close (market-on-close order), sell at the next trading day's open (market-on-open)
  PRIMARY    each day the 5 stocks with the highest shock, equal money in each, every night
  costs      OV_SLIP % each way (default 0.10); rows for 0 / 0.05 / 0.10 / 0.20 are always printed
Labelled checks (NOT for picking a rule from): fifths Q1..Q5 (the paper's sort), top 1 / 2 / 10 / 20, the next
day's open-to-close return, up days vs down days, price bands, a random-5 control, SPY overnight.

Pass bar (same as the project's): average net return per night above 0 with the 95% range above 0, both halves
positive, still positive at 0.20% each way, and the $1,000 account beats holding SPY.

Known biases (all flatter the result):
  - full-day volume is used, which is only known AFTER the close. A real bot must decide at ~3:45 PM.
  - only stocks listed TODAY are in the data (delisted losers missing).
  - the daily bar's open / close are assumed to be the fill prices of auction orders.
Run:  $env:SW_END="2026-11-08"; uv run --python 3.12 --with requests overnight_vol_bt.py     (reuses the cache)
      locked older window: $env:SW_START / $env:SW_END (new download), $env:OV_TAG names the output file.
Not financial advice.
"""
import os, sys, csv, math, random

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
import trend_daily_bt as td

sw = td.sw
SLIP = float(os.environ.get("OV_SLIP", "0.10")) / 100
TOPN = 5
HALF_LIFE = 60
ALPHA = 1 - 0.5 ** (1 / HALF_LIFE)
WARM = 25                      # bars of volume history before a stock may be ranked (the cache starts 45 days early)
TAG = os.environ.get("OV_TAG", "dev")
OUT = os.path.join(HERE, "reports", "overnight_bt")
LINES = []


def P(s=""):
    print(s, flush=True)
    LINES.append(s)


def net(c, o, slip):
    return o * (1 - slip) / (c * (1 + slip)) - 1


def build(bars, cal):
    """rows[date] = list of dicts for every liquid stock with a bar on `date` AND on the next trading day."""
    nxt = {cal[k]: cal[k + 1] for k in range(len(cal) - 1)}
    rows = {}
    for s, b in bars.items():
        e = None
        for i in range(len(b) - 1):
            d, o, h, l, c, v = b[i]
            prev_e = e
            e = v if e is None else e + ALPHA * (v - e)          # EMA including today; prev_e excludes today
            if i < WARM or not prev_e or v <= 0 or c <= 0:
                continue
            if nxt.get(d) != b[i + 1][0]:                        # no bar on the next trading day (halt, gap in data)
                continue
            if not td.liquid(b, i):
                continue
            o2, c2 = b[i + 1][1], b[i + 1][4]
            if o2 <= 0:
                continue
            rows.setdefault(d, []).append(dict(sym=s, date=d, exit_date=b[i + 1][0], shock=v / prev_e - 1, close=c,
                                               open2=o2, on=o2 / c - 1, day2=c2 / o2 - 1,
                                               up=c >= b[i - 1][4], dv=c * v))
    return rows


def boot(xs, seed=1):
    random.seed(seed)
    n = len(xs)
    bs = sorted(sum(random.choice(xs) for _ in range(n)) / n for _ in range(2000))
    return bs[50], bs[1949]


def night_stats(label, nights):
    """nights = list of per-night portfolio returns (fractions)."""
    if not nights:
        P(f"{label:<40} 0 nights"); return
    n = len(nights)
    m = sum(nights) / n
    lo, hi = boot(nights)
    eq, peak, dd = 1.0, 1.0, 0.0
    for r in nights:
        eq *= 1 + r
        peak = max(peak, eq); dd = min(dd, eq / peak - 1)
    yrs = n / 252
    cagr = eq ** (1 / yrs) - 1 if eq > 0 and yrs > 0 else -1
    P(f"{label:<40} {n:>4} nights  win {sum(r > 0 for r in nights) / n:>4.0%}  avg {m * 100:+.3f}% "
      f"(95% {lo * 100:+.3f}..{hi * 100:+.3f})  per year {cagr:+7.1%}  worst drawdown {dd:.1%}")


def pick_top(day_rows, n):
    return sorted(day_rows, key=lambda r: -r["shock"])[:n]


def series(rows, days, picker, slip, key="on"):
    out = []
    for d in days:
        p = picker(rows[d])
        if not p:
            out.append(0.0); continue
        if key == "on":
            out.append(sum(net(r["close"], r["open2"], slip) for r in p) / len(p))
        else:
            out.append(sum(r[key] for r in p) / len(p))
    return out


def main():
    syms = sw.universe()
    P(f"Universe: {len(syms)} NASDAQ/NYSE/AMEX stocks, cache window {sw.START}..{sw.END}")
    bars = sw.daily(syms + ["SPY"], sw.START - td.dt.timedelta(days=45), sw.END)
    spyb = bars.pop("SPY")
    cal = [r[0] for r in spyb]
    rows = build(bars, cal)
    days = sorted(d for d in rows if len(rows[d]) >= 100)
    if not days:
        sys.exit("no data")
    per_day = sorted(len(rows[d]) for d in days)
    P(f"Nights: {len(days)} ({days[0]}..{days[-1]}); liquid stocks per day: median {per_day[len(per_day) // 2]} "
      f"(min {per_day[0]}, max {per_day[-1]}). Filters: close >= $5, $10M+/day.")
    spy_i = {r[0]: k for k, r in enumerate(spyb)}
    spy_on = [spyb[spy_i[d] + 1][1] / spyb[spy_i[d]][4] - 1 for d in days]
    spy_hold = spyb[spy_i[days[-1]] + 1][1] / spyb[spy_i[days[0]]][4] - 1
    P(f"SPY buy-and-hold over the same days: {spy_hold:+.1%}")
    P()

    top = lambda n: (lambda rs: pick_top(rs, n))
    P(f"=== PRIMARY: top {TOPN} volume shocks each day, buy the close, sell the next open ===")
    for s in (0.0, 0.0005, 0.001, 0.002):
        night_stats(f"  cost {s * 100:.2f}% each way", series(rows, days, top(TOPN), s))
    prim = series(rows, days, top(TOPN), SLIP)
    mid = len(days) // 2
    P(f"\n  At {SLIP * 100:.2f}% each way, by half (split at {days[mid]}) and by year:")
    night_stats("  first half", prim[:mid])
    night_stats("  second half", prim[mid:])
    for y in sorted({d[:4] for d in days}):
        night_stats(f"  {y}", [r for d, r in zip(days, prim) if d[:4] == y])

    trades = [r for d in days for r in pick_top(rows[d], TOPN)]
    tn = sorted(net(r["close"], r["open2"], SLIP) for r in trades)
    n = len(tn)
    P(f"\n  Single trades at {SLIP * 100:.2f}% each way: {n} trades, win {sum(x > 0 for x in tn) / n:.0%}, "
      f"avg {sum(tn) / n * 100:+.3f}%, median {tn[n // 2] * 100:+.3f}%, worst {tn[0] * 100:+.1f}%, "
      f"best {tn[-1] * 100:+.1f}%")
    cut = max(1, n // 100)
    P(f"  Without the best 1% of trades ({cut}): avg {sum(tn[:-cut]) / (n - cut) * 100:+.3f}%   "
      f"without the worst 1%: avg {sum(tn[cut:]) / (n - cut) * 100:+.3f}%")
    sh = sorted(r["shock"] for r in trades)
    P(f"  Shock of the picked stocks: median {sh[n // 2]:.1f}x above normal (min {sh[0]:.1f}x)")

    P("\n=== CHECKS (labelled, not for picking a rule) ===")
    P("The paper's sort: liquid stocks in fifths by shock, average return per night BEFORE costs")
    P(f"  {'':<22}{'overnight':>12}{'next day open-close':>22}")
    for q in range(5):
        def pk(rs, q=q):
            o = sorted(rs, key=lambda r: r["shock"])
            k = len(o) // 5
            return o[q * k:(q + 1) * k] if q < 4 else o[4 * k:]
        a = series(rows, days, pk, 0.0)
        b = series(rows, days, pk, 0.0, key="day2")
        P(f"  Q{q + 1} {'(lowest shock)' if q == 0 else '(highest shock)' if q == 4 else '':<18}"
          f"{sum(a) / len(a) * 100:>+11.3f}%{sum(b) / len(b) * 100:>+21.3f}%")
    night_stats("  SPY overnight, no cost", spy_on)
    P(f"\nOther sizes at {SLIP * 100:.2f}% each way:")
    for k in (1, 2, 10, 20):
        night_stats(f"  top {k}", series(rows, days, top(k), SLIP))

    def q5(rs):
        o = sorted(rs, key=lambda r: r["shock"])
        return o[4 * (len(o) // 5):]
    night_stats("  whole top fifth (Q5)", series(rows, days, q5, SLIP))
    random.seed(7)
    night_stats("  CONTROL: 5 random liquid stocks", series(rows, days, lambda rs: random.sample(rs, min(5, len(rs))), SLIP))
    night_stats("  top 5, only stocks that closed UP", series(rows, days, lambda rs: pick_top([r for r in rs if r["up"]], TOPN), SLIP))
    night_stats("  top 5, only stocks that closed DOWN", series(rows, days, lambda rs: pick_top([r for r in rs if not r["up"]], TOPN), SLIP))
    for lo, hi in ((5, 20), (20, 100), (100, 1e9)):
        night_stats(f"  top 5 among ${lo}-{hi if hi < 1e9 else 'up'}",
                    series(rows, days, lambda rs, lo=lo, hi=hi: pick_top([r for r in rs if lo <= r["close"] < hi], TOPN), SLIP))
    nd = series(rows, days, top(TOPN), 0.0, key="day2")
    P(f"  top 5, NEXT DAY open-to-close before costs: avg {sum(nd) / len(nd) * 100:+.3f}% per day "
      f"(the paper says no edge there)")

    eq = 1000.0
    for r in prim:
        eq *= 1 + r
    P(f"\n$1,000 account, top {TOPN} every night, {SLIP * 100:.2f}% each way, all money in: ended ${eq:,.2f} "
      f"({eq / 1000 - 1:+.1%}) vs SPY buy-and-hold {spy_hold:+.1%}")
    P("Pass bar: avg per night > 0 with the 95% range above 0, both halves positive, still positive at 0.20% "
      "each way, account beats SPY.")
    P("Biases that flatter this: full-day volume (not known until after the close), delisted stocks missing, "
      "auction fills assumed at the bar's close / open.")

    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{TAG}_trades.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "symbol", "shock_x", "close", "next_open", "overnight_pct", "net_pct", "next_day_pct",
                    "closed_up", "dollar_vol_m"])
        for r in trades:
            w.writerow([r["date"], r["sym"], round(r["shock"], 2), r["close"], r["open2"], round(r["on"] * 100, 3),
                        round(net(r["close"], r["open2"], SLIP) * 100, 3), round(r["day2"] * 100, 3), int(r["up"]),
                        round(r["dv"] / 1e6, 1)])
    with open(os.path.join(OUT, f"{TAG}_result.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(LINES) + "\n")
    print(f"\nSaved: {os.path.join(OUT, TAG + '_result.txt')} and {TAG}_trades.csv")


if __name__ == "__main__":
    main()
