"""
Overnight gap-down -> intraday bounce backtest (2026-11-15). LONG ONLY, research only, separate from the bot.

Source: Della Corte, Kosowski, Wang, "Market Closure and Short-Term Reversal" (2015/2016): stocks with the worst
OVERNIGHT return (close -> open) tend to bounce during the day (open -> close). Paper: US stocks 1993-2014, long
losers / short winners about +1.7% a day BEFORE costs, 100% turnover a day. Only the long half is possible here.

Rules, written down BEFORE the first run and not tuned afterwards (DEV run on the cached, already-used daily bars):
  gap        today's open / yesterday's close - 1
  universe   yesterday's close >= $5 and 20-day average dollar volume >= $10M (measured before today)
  trade      buy at today's open (market-on-open order), sell at today's close (market-on-close). No overnight risk.
  PRIMARY    each day the 5 stocks with the biggest gap DOWN, equal money in each, every day
  costs      OV_SLIP % each way (default 0.10); rows for 0 / 0.05 / 0.10 / 0.20 are always printed
Labelled checks (NOT for picking a rule from): tenths by gap (the paper's sort), top 1 / 2 / 10 / 20, gap size
bands, price bands, a random-5 control, SPY open-to-close.

Pass bar: average net return per day above 0 with the 95% range above 0, both halves positive, still positive at
0.20% each way, and the $1,000 account beats holding SPY.

Known biases (all flatter the result):
  - the stock is PICKED by its opening price and BOUGHT at that same price. A real bot must pick before 9:28 from
    pre-market prices, and a low opening print that snaps back is partly a data / spread effect, not a profit.
  - only stocks listed TODAY are in the data (delisted losers missing).
Run:  $env:SW_END="2026-11-08"; uv run --python 3.12 --with requests gapdown_bt.py     (reuses the cache)
Not financial advice.
"""
import os, sys, csv, random

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
import overnight_vol_bt as ov

td, sw, P, night_stats = ov.td, ov.sw, ov.P, ov.night_stats
SLIP = ov.SLIP
TOPN = 5
TAG = os.environ.get("OV_TAG", "dev")
OUT = os.path.join(HERE, "reports", "gapdown_bt")


def build(bars):
    rows = {}
    for s, b in bars.items():
        for i in range(21, len(b)):
            d, o, h, l, c, v = b[i]
            pc = b[i - 1][4]
            if pc < 5 or o <= 0 or c <= 0:
                continue
            if sum(r[4] * r[5] for r in b[i - 20:i]) / 20 < 10e6:
                continue
            rows.setdefault(d, []).append(dict(sym=s, date=d, gap=o / pc - 1, open=o, close=c, prev=pc, low=l))
    return rows


def series(rows, days, picker, slip):
    out = []
    for d in days:
        p = picker(rows[d])
        out.append(sum(ov.net(r["open"], r["close"], slip) for r in p) / len(p) if p else 0.0)
    return out


def worst(rs, n):
    return sorted(rs, key=lambda r: r["gap"])[:n]


def main():
    syms = sw.universe()
    P(f"Universe: {len(syms)} NASDAQ/NYSE/AMEX stocks, cache window {sw.START}..{sw.END}")
    bars = sw.daily(syms + ["SPY"], sw.START - td.dt.timedelta(days=45), sw.END)
    spyb = bars.pop("SPY")
    rows = build(bars)
    days = sorted(d for d in rows if len(rows[d]) >= 100)
    per_day = sorted(len(rows[d]) for d in days)
    P(f"Days: {len(days)} ({days[0]}..{days[-1]}); liquid stocks per day: median {per_day[len(per_day) // 2]}. "
      f"Filters: yesterday's close >= $5, $10M+/day.")
    spy = {r[0]: r for r in spyb}
    spy_hold = spy[days[-1]][4] / spy[days[0]][1] - 1
    P(f"SPY buy-and-hold over the same days: {spy_hold:+.1%}")
    P()

    top = lambda n: (lambda rs: worst(rs, n))
    P(f"=== PRIMARY: the {TOPN} biggest gap-downs each day, buy the open, sell the close ===")
    for s in (0.0, 0.0005, 0.001, 0.002):
        night_stats(f"  cost {s * 100:.2f}% each way", series(rows, days, top(TOPN), s))
    prim = series(rows, days, top(TOPN), SLIP)
    mid = len(days) // 2
    P(f"\n  At {SLIP * 100:.2f}% each way, by half (split at {days[mid]}) and by year:")
    night_stats("  first half", prim[:mid])
    night_stats("  second half", prim[mid:])
    for y in sorted({d[:4] for d in days}):
        night_stats(f"  {y}", [r for d, r in zip(days, prim) if d[:4] == y])

    trades = [r for d in days for r in worst(rows[d], TOPN)]
    tn = sorted(ov.net(r["open"], r["close"], SLIP) for r in trades)
    n = len(tn)
    P(f"\n  Single trades at {SLIP * 100:.2f}% each way: {n} trades, win {sum(x > 0 for x in tn) / n:.0%}, "
      f"avg {sum(tn) / n * 100:+.3f}%, median {tn[n // 2] * 100:+.3f}%, worst {tn[0] * 100:+.1f}%, "
      f"best {tn[-1] * 100:+.1f}%")
    cut = max(1, n // 100)
    P(f"  Without the best 1% of trades ({cut}): avg {sum(tn[:-cut]) / (n - cut) * 100:+.3f}%")
    g = sorted(r["gap"] for r in trades)
    P(f"  Gap of the picked stocks: median {g[n // 2]:+.1%} (smallest {g[-1]:+.1%})")
    dd = sorted(r["low"] / r["open"] - 1 for r in trades)
    P(f"  Worst point during the day vs the open: median {dd[n // 2]:+.1%}, 1 in 10 trades worse than {dd[n // 10]:+.1%}")

    P("\n=== CHECKS (labelled, not for picking a rule) ===")
    P("The paper's sort: liquid stocks in tenths by gap, average open-to-close return per day BEFORE costs")
    for q in range(10):
        def pk(rs, q=q):
            o = sorted(rs, key=lambda r: r["gap"])
            k = len(o) // 10
            return o[q * k:(q + 1) * k] if q < 9 else o[9 * k:]
        a = series(rows, days, pk, 0.0)
        gm = sum(sum(r["gap"] for r in pk(rows[d])) / max(1, len(pk(rows[d]))) for d in days) / len(days)
        P(f"  D{q + 1:<2} {'(biggest gap down)' if q == 0 else '(biggest gap up)' if q == 9 else '':<20} "
          f"avg gap {gm * 100:+6.2f}%   open-to-close {sum(a) / len(a) * 100:+.3f}%   "
          f"win days {sum(x > 0 for x in a) / len(a):.0%}")
    night_stats("  SPY open-to-close, no cost", [spy[d][4] / spy[d][1] - 1 for d in days])
    P(f"\nOther sizes at {SLIP * 100:.2f}% each way:")
    for k in (1, 2, 10, 20):
        night_stats(f"  biggest {k} gap-downs", series(rows, days, top(k), SLIP))
    night_stats("  whole bottom tenth", series(rows, days, lambda rs: worst(rs, len(rs) // 10), SLIP))
    random.seed(7)
    night_stats("  CONTROL: 5 random liquid stocks", series(rows, days, lambda rs: random.sample(rs, min(5, len(rs))), SLIP))
    for lo, hi in ((-0.03, -0.01), (-0.06, -0.03), (-0.12, -0.06), (-1.0, -0.12)):
        night_stats(f"  5 biggest among gaps {lo:+.0%}..{hi:+.0%}",
                    series(rows, days, lambda rs, lo=lo, hi=hi: worst([r for r in rs if lo <= r["gap"] < hi], TOPN), SLIP))
    for lo, hi in ((5, 20), (20, 100), (100, 1e9)):
        night_stats(f"  5 biggest among ${lo}-{hi if hi < 1e9 else 'up'}",
                    series(rows, days, lambda rs, lo=lo, hi=hi: worst([r for r in rs if lo <= r["prev"] < hi], TOPN), SLIP))

    eq = 1000.0
    for r in prim:
        eq *= 1 + r
    P(f"\n$1,000 account, {TOPN} biggest gap-downs every day, {SLIP * 100:.2f}% each way, all money in: ended "
      f"${eq:,.2f} ({eq / 1000 - 1:+.1%}) vs SPY buy-and-hold {spy_hold:+.1%}")
    P("Pass bar: avg per day > 0 with the 95% range above 0, both halves positive, still positive at 0.20% each "
      "way, account beats SPY.")
    P("Biases that flatter this: picked and bought at the same opening price (a real bot picks earlier, from "
      "pre-market prices), delisted stocks missing.")

    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{TAG}_trades.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "symbol", "gap_pct", "prev_close", "open", "close", "day_pct", "net_pct", "low_vs_open_pct"])
        for r in trades:
            w.writerow([r["date"], r["sym"], round(r["gap"] * 100, 2), r["prev"], r["open"], r["close"],
                        round((r["close"] / r["open"] - 1) * 100, 3), round(ov.net(r["open"], r["close"], SLIP) * 100, 3),
                        round((r["low"] / r["open"] - 1) * 100, 2)])
    with open(os.path.join(OUT, f"{TAG}_result.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(ov.LINES) + "\n")
    print(f"\nSaved: {os.path.join(OUT, TAG + '_result.txt')} and {TAG}_trades.csv")


if __name__ == "__main__":
    main()
