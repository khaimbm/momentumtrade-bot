"""
Daily PULLBACK (buy-the-dip) backtest, 2026-11-09. LONG ONLY, separate from the bot (nothing trades).

  rsi2   Classic RSI(2) pullback (Larry Connors): close above its 200-day average (uptrend) and RSI(2) < 10
         (2-3 sharp down days) -> buy at that close; sell at the first close above the 5-day average, or after
         10 days. No stop (the published rule has none).
  fade   Long side of "Swing Exhaustion Fade" by blitz_algo (New Strategies\\), ported from the Pine code with its
         defaults, run on daily bars: ATR swing engine (k 2.5), learned odds per (retrace, swing size) cell with
         shrinkage + Wilson lower bound >= 0.60, warm-up 20 swings each way, swing >= 2 ATR, retrace 0.35-0.80,
         a liquidity sweep below in the last 12 bars; stop 0.25 ATR under the swing low, target 1.5R or the nearest
         liquidity cluster 1R-4R above, time stop 40 bars. Fills at the next open, like TradingView.

PB_DAYS = how many of the most recent trading days may have entries (default 60). Indicators use all the cached
history before that (needed for the 200-day average and the fade's warm-up). Price >= $5, $10M+/day.
Run:  uv run --python 3.12 --with requests pullback_daily_bt.py      ($env:PB_DAYS="750" for the full 3 years)
Not financial advice.
"""
import os, sys, math, csv, datetime as dt

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # project root (this file is in research/)
sys.path.insert(0, HERE)
import trend_daily_bt as td

sw, SLIP = td.sw, td.SLIP
DAYS = int(os.environ.get("PB_DAYS", "60"))
OUT = os.path.join(HERE, "reports", "pullback_bt")


def sma(xs, n):
    out, s = [], 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def rsi(xs, n=2):
    out, ag, al = [None], None, None
    for i in range(1, len(xs)):
        ch = xs[i] - xs[i - 1]
        g, l = max(ch, 0), max(-ch, 0)
        if ag is None:
            ag, al = g, l
        else:
            ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
        out.append(100.0 if al == 0 else 100 - 100 / (1 + ag / al))
    return out


def trade(sym, b, i, j, entry, ex, why):
    return dict(sym=sym, date=b[i][0], entry_date=b[i][0] if j is None else b[j][0], exit_date=b[why[1]][0],
                entry=entry, exit=ex, why=why[0], ret=ex / entry - 1, dv=sum(r[4] * r[5] for r in b[i - 20:i]) / 20)


def run_rsi2(sym, b, start, check_liq=True):
    c = [r[4] for r in b]
    s200, s5, r2 = sma(c, 200), sma(c, 5), rsi(c, 2)
    out, i = [], 200
    while i < len(b) - 1:
        if b[i][0] >= start and s200[i] and c[i] > s200[i] and r2[i] < 10 and (not check_liq or td.liquid(b, i)):
            entry = c[i] * (1 + SLIP)
            j = i + 1
            while j < len(b) - 1 and not (c[j] > s5[j]) and j - i < 10:
                j += 1
            why = "above 5-day avg" if c[j] > s5[j] else ("10 days" if j - i >= 10 else "open at end")
            ex = c[j] * (1 - SLIP)
            t = trade(sym, b, i, None, entry, ex, (why, j))
            out.append(t)
            i = j
        i += 1
    return out


def wilson(p, n, z):
    if n <= 0:
        return 0.0
    return (p + z * z / (2 * n) - z * math.sqrt(max(p * (1 - p) / n + z * z / (4 * n * n), 0.0))) / (1 + z * z / n)


def run_fade(sym, b, start, check_liq=True):
    """Bar-by-bar port of the Pine script (long side only); same order of steps as the script."""
    K, ATRL, LB, RMIN, RMAX, MINEXT, SHR, Z, WARMN = 2.5, 14, 0.60, 0.35, 0.80, 2.0, 10, 1.28, 20
    SWEEPB, PIV, TIERS, MERGE, DECAY, MAXCL = 12, 8, (1.0, 2.0, 4.0), 0.35, 0.995, 24
    STOPBUF, RR, MAXBARS = 0.25, 1.5, 40
    a = td.atr(b, ATRL)
    vol = [r[5] for r in b]
    cs, cs2 = [0.0], [0.0]
    for x in vol:
        cs.append(cs[-1] + x); cs2.append(cs2[-1] + x * x)
    cN, cH, mN, mH = [0] * 40, [0] * 40, [0] * 10, [0] * 10
    live = []
    cl = []                                   # liquidity clusters [price, mass, side] side -1 above, 1 below
    started, sid, dirn = False, 0, 1
    p0 = pe = atr0 = atre = deep = None
    be = None
    kept0 = kept1 = 0
    last_dn = None
    last_trade_sid = -1
    pos = None                                # open position
    pending = None                            # entry to fill at next open
    close_next = False
    out = []
    for i, (d, o, h, l, c, v) in enumerate(b):
        # ---- fills for orders placed on the previous bar
        if pending and pos is None:
            pos = dict(pending, entry_i=i, entry=o * (1 + SLIP))
            pending = None
        if pos:
            ex = None
            if close_next:
                ex, why = o, "time stop"
            elif l <= pos["stop"]:
                ex, why = min(o, pos["stop"]), "stop"
            elif h >= pos["tgt"]:
                ex, why = max(o, pos["tgt"]), "target"
            if ex is not None:
                ex *= (1 - SLIP)
                out.append(dict(sym=sym, date=b[pos["sig_i"]][0], entry_date=b[pos["entry_i"]][0], exit_date=d,
                                entry=pos["entry"], exit=ex, why=why, ret=ex / pos["entry"] - 1, dv=pos["dv"]))
                pos, close_next = None, False
        if i < ATRL:
            continue
        atrv = a[i]
        # ---- volume z-score (50) for cluster mass
        if i >= 50:
            mu = (cs[i + 1] - cs[i - 49]) / 50
            sd = math.sqrt(max((cs2[i + 1] - cs2[i - 49]) / 50 - mu * mu, 0.0))
            vz = (v - mu) / sd if sd else 0.0
        else:
            vz = 0.0
        base = 1.0 + max(vz, 0.0) * 0.6
        # ---- pivots (confirmed PIV bars later) feed clusters
        if i >= 2 * PIV:
            k = i - PIV
            hs = [r[2] for r in b[k - PIV:i + 1]]
            ls = [r[3] for r in b[k - PIV:i + 1]]
            ph = b[k][2] if b[k][2] == max(hs) and hs.count(b[k][2]) == 1 else None
            pl = b[k][3] if b[k][3] == min(ls) and ls.count(b[k][3]) == 1 else None
            for px0, sdn in ((ph, -1), (pl, 1)):
                if px0 is None:
                    continue
                for n_t, t in enumerate(TIERS):
                    px = px0 * (1 - sdn * t / 100)
                    ms = base * (0.8 if n_t == 0 else 1.0)
                    hit = next((c_ for c_ in cl if c_[2] == sdn and abs(c_[0] - px) <= atrv * MERGE), None)
                    if hit:
                        hit[0] = (hit[0] * hit[1] + px * ms) / (hit[1] + ms); hit[1] += ms
                    else:
                        cl.append([px, ms, sdn])
        # ---- sweeps consume clusters
        keep = []
        for c_ in cl:
            if c_[2] == 1 and l <= c_[0]:
                last_dn = i
            elif c_[2] == -1 and h >= c_[0]:
                pass
            else:
                keep.append(c_)
        cl = keep
        for c_ in cl:
            c_[1] *= DECAY
        cl = [c_ for c_ in cl if c_[1] >= 0.25]
        while len(cl) > MAXCL:
            cl.remove(min(cl, key=lambda c_: c_[1]))
        # ---- swing engine
        conf = False
        if not started:
            started, dirn, p0, atr0, pe, be, atre, deep = True, 1, l, atrv, h, i, atrv, c
            b0 = i
        else:
            if dirn == 1:
                if h > pe:
                    pe, be, atre, deep = h, i, atrv, c
                else:
                    deep = min(deep, l)
                conf = pe - deep >= K * atre
            else:
                if l < pe:
                    pe, be, atre, deep = l, i, atrv, c
                else:
                    deep = max(deep, h)
                conf = deep - pe >= K * atre
            if conf:
                if sid >= 2 and live:
                    for tt, cc, mm in live:
                        y = 1 if be <= tt else 0
                        cN[cc] += 1; cH[cc] += y; mN[mm] += 1; mH[mm] += y
                    if dirn == 1:
                        kept0 += 1
                    else:
                        kept1 += 1
                live = []
                sid += 1
                p0, b0, atr0 = pe, be, atre
                pe, be, atre, deep = deep, i, atrv, c
                dirn = -dirn
        # ---- live odds (TradingView gives 'no value' when ATR is 0, so nothing can trigger on such a bar)
        if not atre or not atr0:
            if pos and i - pos["sig_i"] >= MAXBARS:
                close_next = True
            continue
        dd_ = 0 if dirn == 1 else 1
        rho = dirn * (pe - c) / (K * atre)
        ext = dirn * (pe - p0) / atr0
        ri = min(int(max(min(rho, 1.0), 0.0) / 0.2), 4)
        r_ = ext / K
        xi = 0 if r_ < 1.5 else 1 if r_ < 2.5 else 2 if r_ < 4.0 else 3
        cc, mm = dd_ * 20 + ri * 4 + xi, dd_ * 5 + ri
        live.append((i, cc, mm))
        pm = mH[mm] / mN[mm] if mN[mm] > 0 else 0.5
        p_in = (cH[cc] + SHR * pm) / (cN[cc] + SHR)
        lb = wilson(p_in, cN[cc] + SHR, Z)
        ready = kept0 >= WARMN and kept1 >= WARMN
        odds_ok = ready and lb >= LB and ext >= MINEXT and RMIN <= rho <= RMAX
        # ---- time stop: closes at the next open
        if pos and i - pos["sig_i"] >= MAXBARS:
            close_next = True
        # ---- new long entry
        if (odds_ok and pos is None and pending is None and sid != last_trade_sid and dirn == -1
                and last_dn is not None and i - last_dn <= SWEEPB and i < len(b) - 1):
            stop = pe - STOPBUF * atre
            risk = c - stop
            tgt = c + RR * risk
            best = None
            for px, ms, sdn in cl:
                if sdn == -1 and risk <= px - c <= 4 * risk and (best is None or px < best):
                    best = px
            if best is not None:
                tgt = best
            if risk > 0:
                last_trade_sid = sid          # the script marks the swing as traded even if a filter of ours skips it
                if d >= start and (not check_liq or td.liquid(b, i)):
                    pending = dict(sig_i=i, stop=stop, tgt=tgt, dv=sum(r[4] * r[5] for r in b[i - 20:i]) / 20)
    if pos:
        ex = b[-1][4] * (1 - SLIP)
        out.append(dict(sym=sym, date=b[pos["sig_i"]][0], entry_date=b[pos["entry_i"]][0], exit_date=b[-1][0],
                        entry=pos["entry"], exit=ex, why="open at end", ret=ex / pos["entry"] - 1, dv=pos["dv"]))
    return out


def main():
    syms = sw.universe()
    bars = sw.daily(syms + ["SPY"], sw.START - dt.timedelta(days=45), sw.END)
    spyb = bars.pop("SPY")
    spy = {r[0]: r[4] for r in spyb}
    start = spyb[-DAYS][0]
    s0, s1 = spy[start], spyb[-1][4]
    print(f"{len(bars)} stocks; entries from {start} to {spyb[-1][0]} ({DAYS} trading days); slippage {SLIP * 100:.1f}% "
          f"each way; price >= $5, $10M+/day. SPY over the same days: {s1 / s0 - 1:+.1%}\n")
    os.makedirs(OUT, exist_ok=True)
    for name, fn in (("rsi2", run_rsi2), ("fade", run_fade)):
        tr = []
        for s, b in bars.items():
            if len(b) > 60:
                tr += fn(s, b, start)
        tr = td.add_spy(tr, spy)
        tr.sort(key=lambda t: t["entry_date"])
        print(f"=== {name} ===")
        td.stats("  all signals", tr)
        if tr:
            mid = tr[len(tr) // 2]["entry_date"]
            td.stats(f"  first half (before {mid})", [t for t in tr if t["entry_date"] < mid])
            td.stats("  second half", [t for t in tr if t["entry_date"] >= mid])
            for m in sorted({t["entry_date"][:7] for t in tr}):
                td.stats(f"  {m}", [t for t in tr if t["entry_date"][:7] == m])
            for lo, hi in ((5, 20), (20, 100), (100, 1e9)):
                td.stats(f"  ${lo}-{hi if hi < 1e9 else 'up'}", [t for t in tr if lo <= t["entry"] < hi])
            why = {}
            for t in tr:
                why[t["why"]] = why.get(t["why"], 0) + 1
            print("  exits:", why)
            for slots in (2, 5):
                n, end, dd = td.account(tr, slots)
                print(f"  $1,000 account, {slots} slots: took {n}, ended ${end:,.2f} ({end / 1000 - 1:+.1%}), worst drawdown {dd:.1%}")
        sp = td.add_spy(fn("SPY", spyb, start, False), spy)
        td.stats("  on SPY alone", sp)
        with open(os.path.join(OUT, f"{name}_{DAYS}d_trades.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["signal_date", "symbol", "entry_date", "entry", "exit_date", "exit", "why", "ret_pct", "vs_spy_pct"])
            for t in tr:
                w.writerow([t["date"], t["sym"], t["entry_date"], round(t["entry"], 4), t["exit_date"], round(t["exit"], 4),
                            t["why"], round(t["ret"] * 100, 2), round(t["xs"] * 100, 2)])
        print()
    print("Pass bar: positive in both halves, better than SPY (vs SPY > 0), account beats SPY. 60 days is a first look only.")


if __name__ == "__main__":
    main()
