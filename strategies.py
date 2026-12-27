"""
The trading rules as pure functions: news and SEC filing filters, the five entry patterns, stop / target / exit
rules, the kill switch and the minute-by-minute replay. No network, no orders, no bot state, so the live bot
(momentum_bot.py), the pre-market shadow and the backtest (backtest_momentum.py) all run exactly the same rules.
Settings come from settings.py.
"""
import re, math, datetime as dt
from settings import *
def parse(ts):
    return dt.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", ts).replace("Z", "+00:00"))


GENERIC_NEWS = re.compile(
    r"(stocks? (are )?moving|stocks? to watch|big stocks|movers|shares are trading|stocks? hitting|top (gainers|losers)|"
    r"gainers|losers|dow (surges?|gains?|jumps?|falls?|drops?|slides?|climbs?|rises?|slips?)|s&p 500|nasdaq (composite|100)|"
    r"futures|market today|(pre-?market|after-?hours|mid-?day) session)", re.I)


def pick_news(items, now):
    """items: [{"t": iso time, "h": headline, "n": how many tickers the article tags or None}], any order.
    Returns (headline, age_hours, dilution). Market roundups are skipped, so only a headline written about
    this company counts as a catalyst. dilution is True if any such headline looks like an offering."""
    best, dil = None, False
    for it in sorted(items, key=lambda x: parse(x["t"]), reverse=True):
        t = parse(it["t"])
        if t > now or now - t > dt.timedelta(hours=NEWS_HOURS):
            continue
        h = it["h"]
        generic = FILTER_GENERIC_NEWS and (GENERIC_NEWS.search(h) or (it.get("n") or 0) > MAX_NEWS_SYMBOLS)
        if generic:
            continue
        if any(w in h.lower() for w in DILUTION_WORDS):
            dil = True
        if best is None:
            best = (h, round((now - t).total_seconds() / 3600, 1))
    return (best[0], best[1], dil) if best else (None, None, dil)


# ---------------- SEC filing rules (the downloads are in momentum_bot.py) ----------------
SEC_OFFERING = ("424B", "S-1", "S-3", "F-1", "F-3")       # prospectus or registration: new shares are coming
SEC_BAD_ITEMS = {"1.03": "bankruptcy", "3.01": "delisting notice", "3.02": "unregistered share sale",
                 "4.02": "past financials unreliable"}
SEC_TAG_ITEMS = {"1.01": "agreement", "2.02": "earnings", "5.02": "officer change", "7.01": "Reg FD", "8.01": "other event"}


def et_naive(t):
    """An aware time as naive New York time (US daylight-saving rules, no tz database needed)."""
    u = t.astimezone(dt.timezone.utc).replace(tzinfo=None)

    def sunday(m, n):
        d = dt.datetime(u.year, m, 1)
        return d + dt.timedelta(days=(6 - d.weekday()) % 7 + 7 * (n - 1))
    summer = sunday(3, 2) + dt.timedelta(hours=7) <= u < sunday(11, 1) + dt.timedelta(hours=6)
    return u + dt.timedelta(hours=-4 if summer else -5)


def sec_flags(filings, now):
    """(reason to stay out or '', tags) from the filings accepted in the SEC_DAYS before `now`. Pure function.
    SEC's acceptance time is UTC (Apple's 4:30 PM ET earnings 8-Ks show 20:30 in summer, 21:30 in winter),
    so a backtest only sees a filing once it was public."""
    hi = now.astimezone(dt.timezone.utc).replace(tzinfo=None)
    lo, hi = (hi - dt.timedelta(days=SEC_DAYS)).strftime("%Y-%m-%dT%H:%M:%S"), hi.strftime("%Y-%m-%dT%H:%M:%S")
    bad, tags = "", set()
    for form, acc, items in filings:
        if not lo <= acc < hi:
            continue
        when = acc[5:10]
        if form.startswith(SEC_OFFERING):
            bad = bad or f"{form} filed {when} (offering / shelf)"
        for it in (x.strip() for x in items.split(",") if x.strip()):
            if it in SEC_BAD_ITEMS:
                bad = bad or f"8-K {it} {SEC_BAD_ITEMS[it]} ({when})"
            elif it in SEC_TAG_ITEMS:
                tags.add(f"8-K {SEC_TAG_ITEMS[it]}")
        if form in ("6-K", "8-K") and not items:
            tags.add(form)
    return bad, sorted(tags)


# ---------------- the pattern (pure functions, easy to test) ----------------
def vwap(bars):
    pv = sum((b["h"] + b["l"] + b["c"]) / 3 * b["v"] for b in bars)
    v = sum(b["v"] for b in bars)
    return pv / v if v else None


def _dryup(w, hi_i, ratio=None):
    """True when the average volume of the bars after the high is lighter than the volume of the surge."""
    ratio = DRYUP_RATIO if ratio is None else ratio
    surge_v = [b["v"] for b in w[max(0, hi_i - 3):hi_i + 1]]
    pull_v = [b["v"] for b in w[hi_i + 1:]]
    if not pull_v or sum(surge_v) <= 0:
        return True
    return (sum(pull_v) / len(pull_v)) < ratio * (sum(surge_v) / len(surge_v))


def _surge_pullback(bars, max_pb, dryup_ratio=None, min_surge=None):
    """Shared by flag and dip: finds the latest surge high and measures the pullback after it."""
    min_surge = MIN_SURGE_PCT if min_surge is None else min_surge
    w = bars[-(SURGE_BARS + max_pb + 1):]
    if len(w) < 6:
        return None, "not enough bars", {"surge": None, "pullback": None}
    hi_i = max(range(len(w)), key=lambda i: w[i]["h"])
    pb = len(w) - 1 - hi_i
    if pb == 0:
        return None, "still running up, no pullback yet", {"surge": True, "pullback": None}
    if pb > max_pb:
        return None, "pullback too long", {"surge": True, "pullback": False}
    H = w[hi_i]["h"]
    leg_low = min(b["l"] for b in w[:hi_i + 1])
    if leg_low <= 0 or (H - leg_low) / leg_low * 100 < min_surge:
        return None, "no sharp surge", {"surge": False, "pullback": None}
    after = w[hi_i + 1:]
    PL = min(b["l"] for b in after)
    pl_i = hi_i + 1 + min(range(len(after)), key=lambda k: after[k]["l"])
    return {"w": w, "hi_i": hi_i, "pb": pb, "H": H, "leg_low": leg_low, "PL": PL, "pl_i": pl_i,
            "retrace": (H - PL) / (H - leg_low), "surge_pct": round((H - leg_low) / leg_low * 100, 1),
            "dryup": _dryup(w, hi_i, dryup_ratio)}, "ok", {"surge": True, "pullback": None}


def _setup(trigger, low, high, pb_bars, dryup, surge_pct, retrace):
    return {"high": high, "pb_low": low, "trigger": round(trigger, 2),
            "stop": math.floor((low - STOP_BUFFER) * 100) / 100, "pb_bars": pb_bars, "dryup": dryup,
            "surge_pct": surge_pct, "retrace": round(retrace, 2)}


def find_flag(bars, min_pb=1, vwap_cap=None):
    """Micro-pullback flag: surge, shallow pullback, buy the break of the surge high.
    (min_pb=1 and vwap_cap=None reproduces the old v2 rules, used only for comparisons.)"""
    P, why, fl = _surge_pullback(bars, MAX_PULLBACK_BARS)
    if not P:
        return None, why, fl
    fl = {"surge": True, "pullback": False}
    if P["pb"] < min_pb:
        return None, f"pullback is only {P['pb']} bar, waiting for {min_pb}", fl
    if P["retrace"] > MAX_RETRACE:
        return None, f"pullback too deep ({P['retrace']:.0%})", fl
    trigger = P["H"] + BREAK_BUFFER
    vw = vwap(bars)
    if vwap_cap and vw and (trigger / vw - 1) * 100 > vwap_cap:
        return None, f"overextended, trigger is {(trigger / vw - 1) * 100:.0f}% above VWAP", fl
    return _setup(trigger, P["PL"], P["H"], P["pb"], P["dryup"], P["surge_pct"], P["retrace"]), "setup ready", \
        {"surge": True, "pullback": True}


def find_dip(bars, dryup_ratio=None):
    """Dip buy: after a surge, wait until it has given back 30-62%, then buy the first break of the last bar's
    high while the pullback low is still fresh. Entry is lower than the flag's, the stop is just under the low."""
    P, why, fl = _surge_pullback(bars, DIP_MAX_BARS, dryup_ratio)
    if not P:
        return None, why, fl
    fl = {"surge": True, "pullback": False}
    r, last = P["retrace"], len(P["w"]) - 1
    if P["pb"] < 2:
        return None, "dip just starting, waiting for 2+ bars", fl
    if r < DIP_MIN_RETRACE:
        return None, f"dip too shallow ({r:.0%}), waiting for {DIP_MIN_RETRACE:.0%}+", fl
    if r > DIP_MAX_RETRACE:
        return None, f"dip too deep ({r:.0%})", fl
    if P["pl_i"] < last - 2:
        return None, "no fresh low to bounce from", fl
    lb = P["w"][-1]
    if DIP_CONFIRM and (P["pl_i"] == last or lb["c"] <= lb["o"] or lb["c"] < (lb["h"] + lb["l"]) / 2):
        return None, "waiting for a confirmation bar (green, upper half, low held)", fl   # backtest test 2026-11-15
    s = _setup(lb["h"] + BREAK_BUFFER, P["PL"], P["H"], P["pb"], P["dryup"], P["surge_pct"], r)
    if DIP_STOP_MULT != 1.0:                                # backtest test 2026-11-15: stop further below the trigger
        s["stop"] = math.floor((s["trigger"] - DIP_STOP_MULT * (s["trigger"] - s["stop"])) * 100) / 100
    return s, "setup ready", {"surge": True, "pullback": True}


def find_dipai(bars):
    """dipai (2026-11-17): dip with looser numbers (DIPAI_* in settings.py). The AI news rule is a stock-pick filter
    (prof "need_ai"), not part of the pattern."""
    P, why, fl = _surge_pullback(bars, DIPAI_MAX_BARS, min_surge=DIPAI_MIN_SURGE_PCT)
    if not P:
        return None, why, fl
    fl = {"surge": True, "pullback": False}
    r, last = P["retrace"], len(P["w"]) - 1
    if P["pb"] < 2:
        return None, "dip just starting, waiting for 2+ bars", fl
    if r < DIPAI_MIN_RETRACE:
        return None, f"dip too shallow ({r:.0%}), waiting for {DIPAI_MIN_RETRACE:.0%}+", fl
    if r > DIPAI_MAX_RETRACE:
        return None, f"dip too deep ({r:.0%})", fl
    if P["pl_i"] < last - DIPAI_FRESH_BARS:
        return None, "no fresh low to bounce from", fl
    lb = P["w"][-1]
    return _setup(lb["h"] + BREAK_BUFFER, P["PL"], P["H"], P["pb"], P["dryup"], P["surge_pct"], r), "setup ready", \
        {"surge": True, "pullback": True}


def find_dip_trail(bars):
    """dip with the exit changed (BACKTEST ONLY, in EXPERIMENTAL): same entry and stop as find_dip, no profit target,
    trailing stop DIP_TRAIL_R x the risk below the highest price since entry."""
    s, why, fl = find_dip(bars)
    if s:
        risk = s["trigger"] - s["stop"]
        s["trail_dist"], s["target_dist"] = DIP_TRAIL_R * risk, 100 * risk
    return s, why, fl


def ema(values, n):
    a, out = 2.0 / (n + 1), []
    for v in values:
        out.append(v if not out else a * v + (1 - a) * out[-1])
    return out


def find_ema(bars):
    """EMA 9 / EMA 20 trend pullback: both averages rising with EMA9 on top, price pulls back to the EMA9
    without losing the EMA20, then a green bar closes back above the EMA9: buy its high."""
    need = EMA_SLOW + 5
    if len(bars) < need:
        return None, f"not enough bars (needs {need})", {"surge": None, "pullback": None}
    closes = [b["c"] for b in bars]
    e9, e20 = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    L = len(bars) - 1
    sep = (e9[L] / e20[L] - 1) * 100
    if e9[L] <= e20[L] or e9[L] <= e9[L - 3] or e20[L] <= e20[L - 3]:
        return None, "no uptrend (EMA9 not above a rising EMA20)", {"surge": False, "pullback": None}
    if sep < EMA_MIN_SEP_PCT:
        return None, f"trend too weak (EMAs only {sep:.1f}% apart)", {"surge": False, "pullback": None}
    idx = range(L - EMA_PULLBACK_BARS + 1, L + 1)
    fl = {"surge": True, "pullback": False}
    if any(bars[i]["l"] < e20[i] * (1 - EMA_HOLD_PCT / 100) or bars[i]["c"] < e20[i] for i in idx):
        return None, "lost the EMA20, trend broken", fl
    if not any(bars[i]["l"] <= e9[i] * (1 + EMA_TOUCH_PCT / 100) for i in idx):
        return None, "no pullback to the EMA9 yet", fl
    last = bars[L]
    if last["c"] <= last["o"] or last["c"] <= e9[L]:
        return None, "waiting for a green bar back above the EMA9", fl
    pb_low = min(bars[i]["l"] for i in idx)
    before = bars[max(0, L - 2 * EMA_PULLBACK_BARS):L - EMA_PULLBACK_BARS + 1]
    mid = [bars[i]["v"] for i in idx]
    dry = (sum(mid) / len(mid)) < (sum(b["v"] for b in before) / len(before)) if before else True
    vw = vwap(bars)
    if vw and last["h"] < vw:
        return None, "below VWAP", fl
    return _setup(last["h"] + BREAK_BUFFER, pb_low, max(b["h"] for b in bars[-12:]), EMA_PULLBACK_BARS, dry,
                  round(sep, 1), 0.0), "setup ready", {"surge": True, "pullback": True}


def count_halts(bars):
    """Halts so far today: a hole in the 1-minute bars followed by a price jump (the same test as looks_halted)."""
    n = 0
    for a, b in zip(bars, bars[1:]):
        if parse(b["t"]) - parse(a["t"]) >= dt.timedelta(minutes=HALT_GAP_MIN) and a["c"] \
                and abs(b["o"] / a["c"] - 1) * 100 >= HALT_GAP_MOVE_PCT:
            n += 1
    return n


def _halt_setup(pattern, bars, move_pct):
    last = bars[-1]
    trigger = last["h"] + BREAK_BUFFER
    low = min(max(last["l"], trigger * (1 - HT_MAX_STOP_PCT / 100)), trigger * (1 - 2 * MIN_STOP_PCT / 100))
    return dict(_setup(trigger, low, last["h"], 0, True, round(move_pct, 1), 0.0), pattern=pattern)


def find_halt(bars):
    """The user's halt rules. Before any halt: HT_GREEN_BARS closed green bars in a row on rising volume. After the
    FIRST halt only: the same momentum, or a drop below VWAP and an instant snap back above it. Never after a second halt."""
    fl = {"surge": False, "pullback": None, "dryup": None}
    if len(bars) < HT_GREEN_BARS + 1:
        return None, "not enough bars", fl
    halts = count_halts(bars)
    fl["pullback"] = halts < 2
    if halts >= 2:
        return None, "already halted twice, staying out", fl
    k = len(bars)
    while k > 0 and bars[k - 1]["c"] > bars[k - 1]["o"]:
        k -= 1
    run, last = bars[k:], bars[-1]
    if len(run) >= HT_GREEN_BARS:
        fl["surge"] = True
        move = (last["c"] / run[0]["o"] - 1) * 100
        if move < HT_MIN_RUN_PCT:
            return None, f"{len(run)} green bars but only up {move:.1f}%", fl
        base = bars[max(0, k - 20):k]
        rising = not base or sum(b["v"] for b in run) / len(run) >= HT_MIN_VOL_MULT * sum(b["v"] for b in base) / len(base)
        fl["dryup"] = rising
        if not rising:
            return None, "green bars, but volume is not rising", fl
        return _halt_setup("halt momentum", bars, move), "setup ready", fl
    if halts == 1:
        snap = (last["c"] / last["o"] - 1) * 100
        vw_now, vw_prev = vwap(bars), vwap(bars[:-1])
        if vw_now and vw_prev and bars[-2]["c"] < vw_prev and last["c"] > vw_now and snap >= HT_SNAP_PCT:
            fl.update(surge=True, dryup=True)
            return _halt_setup("VWAP snapback", bars, snap), "setup ready", fl
    return None, f"{len(run)} green bars, waiting for {HT_GREEN_BARS}", fl


def last_gap(bars):
    """Index of the first bar after the most recent halt gap (the resume bar), or None. Same test as count_halts."""
    idx = None
    for i, (a, b) in enumerate(zip(bars, bars[1:]), 1):
        if parse(b["t"]) - parse(a["t"]) >= dt.timedelta(minutes=HALT_GAP_MIN) and a["c"] \
                and abs(b["o"] / a["c"] - 1) * 100 >= HALT_GAP_MOVE_PCT:
            idx = i
    return idx


def find_halt_flush(bars):
    """halt_flush, LOOSENED 2026-11-11 (shadow only): every halt that has resumed. Entry = the break above the high of the
    bars since the resume; stop = the low of those bars, at most HT_MAX_STOP_PCT below the trigger. No flush, no hold rule,
    no halt-count limit. The strict version is find_halt_flush_strict (its backtest: 0 trades, see PROJECT_HISTORY)."""
    fl = {"surge": False, "pullback": None, "dryup": None}
    i = last_gap(bars)
    if i is None:
        return None, "no halt yet", fl
    post = bars[i:]
    fl.update(surge=True, pullback=True, dryup=True)
    trigger = max(b["h"] for b in post) + BREAK_BUFFER
    low = min(b["l"] for b in post)
    if (trigger - low) / trigger * 100 > HT_MAX_STOP_PCT:
        return None, "stop too far below the trigger", fl
    return _setup(trigger, low, max(b["h"] for b in post), len(post), True,
                  round((post[-1]["c"] / post[0]["o"] - 1) * 100, 1), 0.0), "setup ready", fl


def find_halt_flush_strict(bars):
    """halt_flush, STRICT version (shadow only, 2026-11-11, from the 'dip and rip' video): after the FIRST halt resumes, wait for the flush
    down. Buy the green bounce once the flush has held above the pre-halt high (the video's level) and the bounce closes
    above its own open. Stop just under that pre-halt high. Halts with a T12 / H10 code are excluded in momentum_bot."""
    fl = {"surge": False, "pullback": None, "dryup": None}
    i = last_gap(bars)
    if i is None:
        return None, "no halt yet", fl
    if count_halts(bars) != 1:
        return None, "halted more than once, staying out", fl
    post = bars[i:]
    if len(post) < 2:
        return None, "just resumed, waiting for the flush", fl
    ref = max(b["h"] for b in bars[:i])                              # pre-halt high
    if min(b["l"] for b in post[:-1]) > post[0]["o"] * (1 - HT_FLUSH_MIN_PCT / 100):
        return None, "no flush yet", fl
    if min(b["l"] for b in post[:-1]) < ref * (1 - HT_FLUSH_HOLD_PCT / 100):
        return None, "flush broke the pre-halt high", fl
    last = post[-1]
    if last["c"] <= last["o"]:
        return None, "flush, waiting for a green bounce", fl
    fl.update(surge=True, pullback=True, dryup=True)
    trigger = last["h"] + BREAK_BUFFER
    stop = ref * (1 - HT_FLUSH_HOLD_PCT / 100)
    if (trigger - stop) / trigger * 100 > HT_MAX_STOP_PCT:
        return None, "stop under the pre-halt high is too far", fl
    return _setup(trigger, stop, last["h"], 0, True, round((last["c"] / post[0]["o"] - 1) * 100, 1), 0.0), \
        "setup ready", fl


def find_xvwap(bars):
    """EMA9 / VWAP cross, long side of TradingView's "EMA 9 + VWAP Strategy with ATR Trailing Stop" (winthetrade_):
    the 9-bar EMA of closes crosses above the session VWAP (of closes, like ta.vwap(close)) on the last completed bar.
    Buy at that close, stop XV_ATR_MULT x ATR(XV_ATR_LEN) below. Exit: our 2R target, or with XV_TRAIL an ATR trailing
    stop and no target. The script's own trail is given in ticks by mistake, so its TradingView results are not used.
    BACKTEST ONLY: in EXPERIMENTAL, not STRATEGIES, so the live bot and shadow never see it."""
    need = max(XV_ATR_LEN + 2, 12)
    if len(bars) < need:
        return None, f"not enough bars (needs {need})", {"surge": None, "pullback": None}
    e9 = ema([b["c"] for b in bars], 9)
    vw, pv, vol = [], 0.0, 0.0
    for b in bars:
        pv += b["c"] * b["v"]
        vol += b["v"]
        vw.append(pv / vol if vol else b["c"])
    L = len(bars) - 1
    if not (e9[L - 1] <= vw[L - 1] and e9[L] > vw[L]):
        return None, "no fresh EMA9 cross above VWAP", {"surge": e9[L] > vw[L], "pullback": None}
    tr = [max(b["h"] - b["l"], abs(b["h"] - p["c"]), abs(b["l"] - p["c"])) for p, b in zip(bars, bars[1:])]
    atr = sum(tr[:XV_ATR_LEN]) / XV_ATR_LEN
    for x in tr[XV_ATR_LEN:]:
        atr = (atr * (XV_ATR_LEN - 1) + x) / XV_ATR_LEN
    c, dist = bars[L]["c"], XV_ATR_MULT * atr
    s = {"high": c, "pb_low": c - dist, "trigger": round(c, 2), "stop": math.floor((c - dist) * 100) / 100,
         "pb_bars": 0, "dryup": True, "surge_pct": 0.0, "retrace": 0.0, "pattern": "EMA9 x VWAP"}
    if XV_TRAIL:
        s["trail_dist"], s["target_dist"] = dist, 100 * dist
    return s, "setup ready", {"surge": True, "pullback": True}


def find_magnet(bars):
    """Long side of TradingView's "Magnet Structure Strategy" (sweep & reclaim), defaults, on today's 1-minute bars.
    Swing pivots (5 bars each side) make demand zones (lows) and supply zones (highs), 0.5 ATR tall, max 5 a side.
    Structure is bullish after a close crosses above the last swing high. Setup: price trades below a demand zone
    (or below the 40-bar range low = spring), and within 6 bars a GREEN bar closes back above it while structure is
    bullish. Buy at that close; stop under the sweep low (0.15 ATR pad, risk clamped to 0.4-2.5 ATR); target the
    nearest supply zone at least 1.2R away (capped 5R), else 2R. Replayed from scratch on every call (no state); a
    signal on an earlier bar consumes its sweep, as the script's entry would. BACKTEST ONLY (EXPERIMENTAL)."""
    PIV, ATRL, ZONE, MAXZ, WIN, RANGE = 5, 14, 0.5, 5, 6, 40
    n = len(bars)
    fl = {"surge": None, "pullback": None, "dryup": True}
    if n < max(ATRL, 2 * PIV + 1) + 1:
        return None, "not enough bars", fl
    atr, trs = None, []
    is_up, hiP, loP, hiP_prev, loP_prev = False, None, None, None, None
    demand, supply = [], []
    sw_bar = sw_low = sw_lvl = sw_kind = None
    sig = None
    for t, b in enumerate(bars):
        tr = b["h"] - b["l"] if t == 0 else max(b["h"] - b["l"], abs(b["h"] - bars[t - 1]["c"]), abs(b["l"] - bars[t - 1]["c"]))
        trs.append(tr)
        if t == ATRL - 1:
            atr = sum(trs) / ATRL
        elif t >= ATRL:
            atr = (atr * (ATRL - 1) + tr) / ATRL
        ph = pl = None
        if t >= 2 * PIV:
            k = t - PIV
            hs = [x["h"] for x in bars[k - PIV:t + 1]]
            ls = [x["l"] for x in bars[k - PIV:t + 1]]
            if bars[k]["h"] == max(hs) and hs.count(bars[k]["h"]) == 1:
                ph = bars[k]["h"]
            if bars[k]["l"] == min(ls) and ls.count(bars[k]["l"]) == 1:
                pl = bars[k]["l"]
        if ph is not None:
            hiP = ph
        if pl is not None:
            loP = pl
        c, o, h, l = b["c"], b["o"], b["h"], b["l"]
        prev_c = bars[t - 1]["c"] if t else None
        if hiP is not None and hiP_prev is not None and c > hiP and prev_c is not None and prev_c <= hiP_prev:
            is_up, hiP = True, None
        if loP is not None and loP_prev is not None and prev_c is not None and c < loP and prev_c >= loP_prev:
            is_up, loP = False, None
        if atr is None:
            hiP_prev, loP_prev = hiP, loP
            continue
        zh = atr * ZONE
        for lvl, side in ((ph, -1), (pl, 1)):
            if lvl is None:
                continue
            arr = supply if side == -1 else demand
            z = next((z for z in arr if abs(z[0] - lvl) <= 0.3 * atr), None)
            if z:
                z[0] = (z[0] + lvl) / 2
            else:
                arr.append([lvl])
                while len(arr) > MAXZ:
                    arr.pop(0)
        for z in list(reversed(demand)):
            if l < z[0] - zh / 2:
                if sw_bar is None or t - sw_bar > WIN:
                    sw_bar, sw_low, sw_lvl, sw_kind = t, l, z[0] + zh / 2, "zone sweep"
                else:
                    sw_low = min(sw_low, l)
                demand.remove(z)
        supply[:] = [z for z in supply if not h > z[0] + zh / 2]
        if t >= RANGE:
            r_lo = min(x["l"] for x in bars[t - RANGE:t])
            if l < r_lo < c:
                if sw_bar is None or t - sw_bar > WIN:
                    sw_bar, sw_low, sw_lvl, sw_kind = t, l, r_lo, "spring"
                else:
                    sw_low = min(sw_low, l)
        if sw_bar is not None and t > sw_bar and t - sw_bar <= WIN:
            sw_low = min(sw_low, l)
        if sw_bar is not None and t - sw_bar <= WIN and c > sw_lvl and c > o and is_up:
            rsk = max(0.4 * atr, min(2.5 * atr, c - (sw_low - 0.15 * atr)))
            best = None
            for z in supply:
                edge = z[0] - zh / 2
                if edge - c >= 1.2 * rsk and (best is None or edge < best):
                    best = edge
            tp = c + 2.0 * rsk if best is None else min(best - 0.1 * atr, c + 5.0 * rsk)
            sig = (t, c, c - rsk, tp, sw_kind)
            sw_bar = None
        hiP_prev, loP_prev = hiP, loP
    fl.update(surge=is_up, pullback=sw_bar is not None)
    if not sig or sig[0] != n - 1:
        return None, "no sweep-and-reclaim on the last bar", fl
    _, c, sl, tp, pat = sig
    return {"high": c, "pb_low": sl, "trigger": round(c, 2), "stop": math.floor(sl * 100) / 100, "pb_bars": 0,
            "dryup": True, "surge_pct": 0.0, "retrace": 0.0, "pattern": pat,
            "target_dist": max(tp - c, 0.01)}, "setup ready", {"surge": True, "pullback": True, "dryup": True}


def find_absorb(bars):
    """Long side of TradingView's "Absorption Reversal" (blitz_locked), Medium sensitivity, Close-beyond-body confirm,
    on today's 1-minute bars (added 2026-11-09). On a 1-minute chart the script's "delta" is the bar's whole volume,
    signed by its colour (a doji: by the close vs the previous close). Absorption bar (sellers absorbed): delta < 0,
    |delta| >= the 95th percentile of |delta| so far today (the script uses 500 bars; a day has ~390, so today's bars,
    min 30), body <= 0.25 ATR14 or colour disagrees with delta, low = the 20-bar low, lower wick >= 20% of the range;
    at least 10 bars after the previous absorption (either side). Confirmation: within 3 bars a close above the bar's
    body top, cancelled if the low is taken out first. Buy at that close; stop 0.25 ATR under the absorption low;
    skip if the stop is < 0.3 or > 3 ATR away. Exits (2R, break-even at 1R, time stop) come from the replay settings.
    The script's own gap test lacks brackets (`a and b or c`), so after the first signal it flags every bar 11+ bars
    later; that is a bug, and the intended rule is used here. BACKTEST ONLY (EXPERIMENTAL)."""
    PCT, BODY, LOOK, WICK = {"High": (90.0, 0.35, 10, 0.15), "Low": (97.5, 0.20, 40, 0.30)}.get(ABS_SENS, (95.0, 0.25, 20, 0.20))
    ATRL, GAP, WAIT, MINB = 14, 10, 3, max(ABS_MIN_BARS, 2)
    n = len(bars)
    fl = {"surge": None, "pullback": None, "dryup": True}
    if n < MINB:
        return None, f"not enough bars (needs {MINB})", fl
    atr, trs, absd = None, [], []
    last_abs, p_dir, p_ext, p_lvl, p_bar, p_atr = None, 0, None, None, None, None
    sig = None
    for t, b in enumerate(bars):
        o, h, l, c, v = b["o"], b["h"], b["l"], b["c"], b["v"] or 0
        pc = bars[t - 1]["c"] if t else c
        tr = h - l if t == 0 else max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
        if t == ATRL - 1:
            atr = sum(trs) / ATRL
        elif t >= ATRL:
            atr = (atr * (ATRL - 1) + tr) / ATRL
        d = v if c > o else -v if c < o else v if c > pc else -v if c < pc else 0.0
        absd.append(abs(d))
        rng, a = h - l, (atr if atr is not None else h - l)
        is_abs, sig_here = False, None
        if t + 1 >= MINB and d != 0 and rng > 0:
            srt = sorted(absd)
            p = srt[max(0, math.ceil(PCT / 100 * len(srt)) - 1)]          # nearest-rank percentile, like Pine
            agree = (d > 0 and c > o) or (d < 0 and c < o)
            lo20, hi20 = min(x["l"] for x in bars[max(0, t - LOOK + 1):t + 1]), max(x["h"] for x in bars[max(0, t - LOOK + 1):t + 1])
            b_top, b_bot = max(o, c), min(o, c)
            wick = (h - b_top) / rng if d > 0 else (b_bot - l) / rng
            raw = abs(d) >= p and (abs(c - o) <= BODY * a or not agree) and (h >= hi20 if d > 0 else l <= lo20) and wick >= WICK
            is_abs = raw and (last_abs is None or t - last_abs > GAP)
        if is_abs:
            last_abs = t
            p_dir = -1 if d > 0 else 1
            p_ext = h if d > 0 else l
            p_lvl, p_bar, p_atr = (max(o, c) if p_dir == 1 else min(o, c)), t, a
        elif p_dir != 0:
            if (p_dir == 1 and l < p_ext) or (p_dir == -1 and h > p_ext) or t - p_bar > WAIT:
                p_dir = 0
            elif p_dir == 1 and c > p_lvl:
                sl = p_ext - a * 0.25
                if 0.3 * a <= c - sl <= 3.0 * a:
                    sig_here = (t, c, sl)
                p_dir = 0
            elif p_dir == -1 and c < p_lvl:
                p_dir = 0                                                   # short signal: long-only, ignored
        if sig_here:
            sig = sig_here
    fl.update(surge=last_abs is not None, pullback=p_dir == 1)
    if not sig or sig[0] != n - 1:
        return None, "no confirmed absorption on the last bar", fl
    _, c, sl = sig
    return {"high": c, "pb_low": sl, "trigger": round(c, 2), "stop": math.floor(sl * 100) / 100, "pb_bars": 0,
            "dryup": True, "surge_pct": 0.0, "retrace": 0.0, "pattern": "absorption"}, "setup ready", \
        {"surge": True, "pullback": True, "dryup": True}


def _atr_list(bars, n=14):
    """Wilder ATR after each bar (a plain mean of the true ranges until n bars exist, since only today's bars are known)."""
    out, atr, trs = [], None, []
    for t, b in enumerate(bars):
        pc = bars[t - 1]["c"] if t else b["c"]
        tr = max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc))
        trs.append(tr)
        atr = sum(trs) / len(trs) if len(trs) <= n else (atr * (n - 1) + tr) / n
        out.append(atr)
    return out


def _five_min(bars, t_open):
    """Today's 5-minute bars (09:30-aligned) built from 1-minute bars, plus True when the last 1-minute bar completed
    the last 5-minute bar (only then is a 5-minute signal known). Each bar carries "k" = its slot number since the open."""
    out, cur = [], None
    for b in bars:
        t = parse(b["t"])
        if t < t_open:
            continue
        k = int((t - t_open).total_seconds() // 300)
        if cur and cur["k"] == k:
            cur["h"], cur["l"], cur["c"], cur["v"] = max(cur["h"], b["h"]), min(cur["l"], b["l"]), b["c"], cur["v"] + b["v"]
        else:
            if cur:
                out.append(cur)
            cur = {"o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"], "k": k}
    done = bool(cur) and int((parse(bars[-1]["t"]) - t_open).total_seconds() // 60) % 5 == 4
    if done:
        out.append(cur)
    return out, done


def find_strat312(bars, t_open):
    """Long side of TradingView's "Focused STRAT + Volume Strategy v3" (3-1-2 only, the script's default), on 5-minute
    bars built from today's 1-minute bars. An outside bar ("3", breaks both the high and the low of the bar before), then
    an inside bar ("1"), then a "2 up" bar (higher high, low not under the inside low) that CLOSES above the inside high.
    All four 5-minute bars today and back to back. Volume: the script compares with the same 5-minute slot on the last
    20 days; the replay only has today's bars, so the signal bar must have S312_MIN_RVOL x the average of today's
    earlier 5-minute bars (stricter on a gapper, whose volume is far above normal all day). Stop 1 cent under the inside
    low; skip if more than S312_MAX_RISK_ATR x ATR14 (5-minute) away. Buy at the signal close, target S312_TARGET_R.
    The script's 30-minute time stop and its 15:45 flat are replay settings (MAX_HOLD_MIN / the flat time).
    BACKTEST ONLY (EXPERIMENTAL)."""
    fl = {"surge": None, "pullback": None, "dryup": True}
    b5, done = _five_min(bars, t_open)
    if not done:
        return None, "waiting for a 5-minute bar to close", fl
    if len(b5) < 4:
        return None, "not enough 5-minute bars (needs 4)", fl
    p0, out_, ins, sig = b5[-4:]
    if [x["k"] for x in (p0, out_, ins, sig)] != list(range(sig["k"] - 3, sig["k"] + 1)):
        return None, "5-minute bars not back to back", fl
    outside = out_["h"] > p0["h"] and out_["l"] < p0["l"]
    inside = ins["h"] <= out_["h"] and ins["l"] >= out_["l"]
    fl.update(surge=outside, pullback=outside and inside)
    if not (outside and inside):
        return None, "no 3-1 (outside then inside bar)", fl
    if not (sig["h"] > ins["h"] and sig["l"] >= ins["l"] and sig["c"] > ins["h"]):
        return None, "no 2-up close above the inside bar", fl
    if S312_MIN_RVOL:
        prior = [x["v"] for x in b5[:-1]]
        if not prior or sig["v"] < S312_MIN_RVOL * (sum(prior) / len(prior)):
            return None, "volume too light", fl
    c, stop = sig["c"], round(ins["l"] - 0.01, 2)
    risk, atr = c - stop, _atr_list(b5)[-1]
    if risk <= 0.01 or risk > S312_MAX_RISK_ATR * atr:
        return None, "stop too far (ATR)", fl
    kind = "R" if out_["c"] < out_["o"] else "C" if out_["c"] > out_["o"] else "U"
    return {"high": c, "pb_low": stop, "trigger": round(c, 2), "stop": stop, "pb_bars": 0, "dryup": True,
            "surge_pct": 0.0, "retrace": 0.0, "pattern": f"312 {kind}", "target_dist": S312_TARGET_R * risk}, \
        "setup ready", {"surge": True, "pullback": True, "dryup": True}


def find_dip5(bars, t_open):
    """dip's exact rules (surge >= MIN_SURGE_PCT within SURGE_BARS, 30-62% give-back within DIP_MAX_BARS, fresh low,
    buy the break of the last bar's high, stop under the dip low) run on 5-minute bars built from today's 1-minute
    bars, so the bar counts mean 5x the minutes. Idea from a web source arguing 1-minute Fibonacci levels are noise
    (2026-11-09). The setup comes from completed 5-minute bars only; between closes it stays live until the forming
    bar either breaks the stop (cancelled) or has already traded through the trigger. BACKTEST ONLY (EXPERIMENTAL)."""
    b5, _ = _five_min(bars, t_open)
    if len(b5) < 6:
        return None, "not enough 5-minute bars (needs 6)", {"surge": None, "pullback": None}
    setup, why, fl = find_dip(b5)
    if not setup:
        return None, why, fl
    start = t_open + dt.timedelta(minutes=5 * (b5[-1]["k"] + 1))
    part = [b for b in bars if parse(b["t"]) >= start]
    if any(b["l"] <= setup["stop"] for b in part):
        return None, "forming 5-minute bar broke the dip low", fl
    if any(b["h"] >= setup["trigger"] for b in part):
        return None, "trigger already traded this 5-minute bar", fl
    setup["pattern"] = "dip 5m"
    return setup, why, fl


def find_hlbreak(bars, t_open):
    """Long-only "Smart Momentum Scanner STRAT" (Parmjit), on today's 1-minute bars. A confirmed pivot low (3 bars each
    side) becomes support; a green bar near it (low within 1%) that closes above the previous high is the reversal;
    a later pivot low above support is the higher low; a close above the reversal bar's high completes it. Buy at that
    close if volume >= HL_MIN_VOL_X x its 20-bar average, close above VWAP, and EMA9 > EMA20 with price above a rising
    EMA20 (or the full 9/20/50/200 stack). A close under support cancels the setup. Stop 0.25 ATR under support, never
    more than 3 ATR. Exit: close under EMA20 (HL_EMA20_EXIT), no target unless HL_TARGET_R. BACKTEST ONLY."""
    fl = {"surge": None, "pullback": None, "dryup": True}
    w = [b for b in bars if parse(b["t"]) >= t_open]
    n = len(w)
    if n < 25:
        return None, "not enough bars (needs 25)", fl
    cl = [b["c"] for b in w]
    e9, e20, e50, e200 = ema(cl, 9), ema(cl, 20), ema(cl, 50), ema(cl, 200)
    atr = _atr_list(w)
    vw, pv, vol = [], 0.0, 0.0
    for b in w:
        pv += b["c"] * b["v"]
        vol += b["v"]
        vw.append(pv / vol if vol else b["c"])
    state, sup, rh, sig = 0, None, None, None
    for t, b in enumerate(w):
        piv, p = None, t - 3
        if p >= 3:
            lo = w[p]["l"]
            if all(lo < w[q]["l"] for q in range(p - 3, p)) and all(lo <= w[q]["l"] for q in range(p + 1, t + 1)):
                piv = lo
        if state == 0 and piv is not None:
            sup, rh = piv, None
        if state == 0 and sup is not None and b["l"] <= sup * 1.01 and b["c"] > b["o"] and t and b["c"] > w[t - 1]["h"]:
            state, rh = 1, b["h"]
        if state == 1 and piv is not None and piv > sup:
            state = 2
        if state == 2 and b["c"] > rh:
            state = 3
        c = b["c"]
        est = t >= 5 and c > e200[t] and e9[t] > e20[t] > e50[t] and e200[t] > e200[t - 5]
        early = t >= 5 and c > e20[t] and e9[t] > e20[t] and e20[t] > e20[t - 5]
        volok = t >= 19 and b["v"] >= HL_MIN_VOL_X * sum(x["v"] for x in w[t - 19:t + 1]) / 20
        buy = state == 3 and volok and (est or early) and c > vw[t]
        broken = state > 0 and sup is not None and c < sup
        if broken:
            state, sup, rh = 0, None, None
        if buy:
            sig = (t, c, sup, atr[t])
            state, sup, rh = 0, None, None
    fl.update(surge=state >= 1, pullback=state >= 2)
    if not sig or sig[0] != n - 1:
        return None, "no completed support / higher-low break on the last bar", fl
    _, c, s, a = sig
    base = max(s - 0.25 * a if s is not None else c - 3 * a, c - 3 * a)
    stop = math.floor(min(base, c - 0.01) * 100) / 100
    risk = c - stop
    setup = {"high": c, "pb_low": stop, "trigger": round(c, 2), "stop": stop, "pb_bars": 0, "dryup": True,
             "surge_pct": 0.0, "retrace": 0.0, "pattern": "HL break",
             "target_dist": (HL_TARGET_R or 100) * risk}
    if HL_EMA20_EXIT:
        setup["exit_ema"] = 20
    return setup, "setup ready", {"surge": True, "pullback": True, "dryup": True}


# Strategies that only the backtest can use (it adds the one asked for to STRATEGIES for that run).
EXPERIMENTAL = {
    "halt_flush": ("Halt, any resume (shadow rule)", "Every halt that resumes: buy the break above the post-resume high, stop at "
                   "the post-resume low. Same float cap as halt. Backtest only; reason codes unavailable.",
                   lambda b, o, n: find_halt_flush(b),
                   {"surge": "Halted once, resumed", "pullback": "Flush holds pre-halt high", "dryup": "Green bounce"},
                   lambda: {"max_float": HT_MAX_FLOAT_M, "need_float": True}),
    "dip_trail": ("Dip buy, trailing stop", "dip's entry and stop, but no profit target: a trailing stop DIP_TRAIL_R x the "
                  "risk below the high (backtest only).",
                  lambda b, o, n: find_dip_trail(b),
                  {"surge": "Sharp surge", "pullback": "In the 30-60% dip zone", "dryup": "Volume drying up"}),
    "earn": ("Earnings pullback", "Earnings-news gapper (headline matches EARN_NEWS_RE), up 10%+, dip-buy pattern, "
             "entries until 11:00 ET only. Built from the Nov 4-6 pattern: every winner had an earnings headline.",
             lambda b, o, n: find_dip(b),
             {"surge": "Sharp surge", "pullback": "In the dip zone", "dryup": "Volume drying up"},
             lambda: {"news_re": EARN_NEWS_RE, "until_min": EARN_UNTIL_MIN, "min_gain": EARN_MIN_GAIN}),
    "dipbeat": ("Dip buy, earnings-beat news only", "dip's rules unchanged, but an entry is taken only when the AI news "
                "label (Groq gpt-oss-120b, sceptic.py prompt, names hidden) is earnings_beat. Locked test 2026-11-13, "
                "see reports\\earnbeat_bt\\LOCK.txt. The backtest supplies the label (replay_symbol's label_fn).",
                lambda b, o, n: find_dip(b),
                {"surge": "Sharp surge", "pullback": "In the 30-60% dip zone", "dryup": "Volume drying up"},
                lambda: {"news_label": "earnings_beat"}),
    "magnet": ("Magnet sweep & reclaim", "Price sweeps a swing-low zone (or the 40-bar range low) and a green bar closes back "
               "above it within 6 bars while structure is bullish; stop under the sweep, target the next supply zone or 2R.",
               lambda b, o, n: find_magnet(b),
               {"surge": "Bullish structure", "pullback": "Sweep pending", "dryup": "-"}),
    "dip5": ("Dip buy, 5-minute bars", "dip's rules unchanged, run on 5-minute bars (surge within 50 min, pullback up "
             "to 40 min, 30-62% give-back); stop under the 5-minute dip low.",
             lambda b, o, n: find_dip5(b, o),
             {"surge": "Sharp surge (5m)", "pullback": "In the 30-60% dip zone (5m)", "dryup": "Volume drying up"}),
    "strat312": ("STRAT 3-1-2", "5-minute outside bar, inside bar, then a bar closing above the inside high on 1.2x "
                 "volume; stop under the inside low, 1.5R target.",
                 lambda b, o, n: find_strat312(b, o),
                 {"surge": "Outside bar", "pullback": "Inside bar", "dryup": "-"}),
    "hlbreak": ("Support, higher low, break", "Bounce off a pivot-low support, a higher low, then a close above the "
                "bounce high on volume above VWAP; stop under support, exit on a close under EMA20.",
                lambda b, o, n: find_hlbreak(b, o),
                {"surge": "Reversal off support", "pullback": "Higher low", "dryup": "-"}),
    "absorb": ("Absorption reversal", "High-volume red bar at the 20-bar low with a small body and a lower wick (sellers "
               "absorbed); buy when a bar within 3 closes above its body; stop under its low, 2R.",
               lambda b, o, n: find_absorb(b),
               {"surge": "Absorption seen today", "pullback": "Waiting for confirmation", "dryup": "-"}),
    "xvwap": ("EMA9 x VWAP cross", "9 EMA crosses above VWAP; stop 2 ATR below; 2R target or ATR trail (XV_TRAIL).",
              lambda b, o, n: find_xvwap(b),
              {"surge": "EMA9 above VWAP", "pullback": "Fresh cross", "dryup": "-"}),
}


# id: (name, one-line description, detector(bars, t_open, now), labels for the dashboard checklist[, pillar overrides])
STRATEGIES = {
    "dip": ("Dip buy", "After a surge, buy the bounce once it has given back 30-60%. Lower entry, tight stop.",
            lambda b, o, n: find_dip(b),
            {"surge": "Sharp surge", "pullback": "In the 30-60% dip zone", "dryup": "Volume drying up"}),
    "flag": ("Micro-pullback flag", "Surge, 2-4 bar pullback, buy the break of the surge high. Skips overextended stocks.",
             lambda b, o, n: find_flag(b, MIN_PULLBACK_BARS, MAX_VWAP_EXT_PCT),
             {"surge": "Sharp surge", "pullback": "Shallow pullback", "dryup": "Volume drying up"}),
    "ema": ("EMA 9 / 20 pullback", "EMA9 above a rising EMA20; buy the green bounce off the EMA9 while the EMA20 holds.",
            lambda b, o, n: find_ema(b),
            {"surge": "EMA9 above rising EMA20", "pullback": "Bounced off EMA9, held EMA20", "dryup": "Light volume on the dip"}),
    "halt": ("Halt momentum", "Low float, 4+ closed green bars on rising volume, before a halt. After a first halt only: momentum "
             "still going, or a snap back above VWAP. Tiny size, runs beside the live strategy.",
             lambda b, o, n: find_halt(b),
             {"surge": "4+ green bars", "pullback": "Halted less than twice", "dryup": "Volume rising"},
             lambda: {"max_float": HT_MAX_FLOAT_M, "need_float": True}),
}


# SHADOW ONLY (2026-11-12): dip with the sweep's dry-up 0.4 and no break-even stop. Logged in shadow.csv, never bought.
# Rejected for live on the fresh window (see PROJECT_HISTORY.md). The bot refuses to select it from the dashboard.
STRATEGIES["dip_combo"] = ("Dip, dry-up 0.4, no break-even (SHADOW ONLY)",
                           "Dip with the volume dry-up set to 0.4 and no break-even stop. Shadow record only, never bought.",
                           lambda b, o, n: find_dip(b, COMBO_DRYUP_RATIO),
                           {"surge": "Sharp surge", "pullback": "In the 30-60% dip zone", "dryup": "Pullback volume under 40% of surge"})
SHADOW_ONLY = {"dip_combo"}

# dipai (2026-11-17, user's choice, REAL paper orders when DIPAI_TRADE, NOT backtested): loose dip, any price, only stocks
# whose news the AI rated a real catalyst. Runs BESIDE the dashboard's strategy, like halt; never the main strategy.
STRATEGIES["dipai"] = ("AI-news dip (loose)",
                       "Loose dip (3%+ surge, 20-75% give-back, no volume or VWAP rule), any price from $0.50, only when the "
                       "AI news labeller rates the company headline a real catalyst. Runs beside the main strategy.",
                       lambda b, o, n: find_dipai(b),
                       {"surge": "3%+ surge", "pullback": "20-75% dip, fresh low", "dryup": "Not needed"},
                       lambda: {"min_price": DIPAI_MIN_PRICE, "max_price": DIPAI_MAX_PRICE, "min_rvol": DIPAI_MIN_RVOL,
                                "need_ai": True, "need_dryup": DIPAI_DRYUP, "above_vwap": DIPAI_ABOVE_VWAP,
                                "max_chase": DIPAI_MAX_CHASE_PCT})
SIDE_STRATEGIES = {"halt", "dipai"}   # run beside the main strategy, never selectable as it
SHADOW_BREAKEVEN = {"dip_combo": COMBO_BREAKEVEN_AT_R}


def prof(name):
    """The stock-pick filters in force for a strategy: the general ones in settings.py, plus the strategy's own overrides."""
    p = {"min_price": MIN_PRICE, "max_price": MAX_PRICE, "min_gain": MIN_GAIN_PCT, "max_gain": MAX_GAIN_PCT, "min_rvol": MIN_RVOL,
         "max_float": MAX_FLOAT_M, "need_float": False, "top_picks": 0, "need_ai": False,
         "need_dryup": REQUIRE_VOLUME_DRYUP, "above_vwap": REQUIRE_ABOVE_VWAP, "max_chase": MAX_CHASE_PCT}
    st = STRATEGIES[name]
    if len(st) > 4:
        p.update(st[4]() if callable(st[4]) else st[4])
    return p


def detect(name, bars, t_open, now):
    """bars: completed 1-minute bars, oldest first. Returns (setup or None, reason, checklist flags)."""
    return STRATEGIES[name][2](bars, t_open, now)


HALT_NEWS = re.compile(r"halt|circuit breaker|volatility pause|trading resum", re.I)


def exit_plan(headline):
    """How a trade is exited. Halted / circuit-breaker spikes reverse fast, so they take profit earlier and trail tighter."""
    if HALT_PROFILE and headline and HALT_NEWS.search(headline):
        return {"scale": True, "halt": True, "tp1_r": HALT_TP1_R, "frac": HALT_TP1_FRACTION,
                "tp2_r": HALT_TP2_R, "trail_r": HALT_TRAIL_R}
    if not SCALE_OUT:
        return {"scale": False, "halt": False, "tp1_r": TARGET_R, "frac": 1.0, "tp2_r": 0.0, "trail_r": 0.0}
    return {"scale": True, "halt": False, "tp1_r": TP1_R, "frac": TP1_FRACTION, "tp2_r": TP2_R, "trail_r": TRAIL_R}


def split_legs(qty, entry, risk, plan, tp_dist=None):
    """[(role, shares, take_profit_price)]. Two half-size brackets (TP1 + runner), or one bracket if it cannot be split."""
    if plan["scale"] and qty >= 2:
        qa = min(max(1, int(round(qty * plan["frac"]))), qty - 1)
        far = plan["tp2_r"] or RUNNER_CAP_R
        return [("tp1", qa, round(entry + plan["tp1_r"] * risk + 1e-9, 2)),
                ("runner", qty - qa, round(entry + far * risk + 1e-9, 2))]
    dist = tp_dist if tp_dist else TARGET_R * risk       # a setup may carry its own target distance
    return [("single", qty, round(entry + dist + 1e-9, 2))]


def pos_cap(name):
    """The biggest position in dollars. halt: a stock can reopen far through its stop, so the size is set for that gap."""
    if name == "halt":
        return min(MAX_POSITION_USD, MAX_LOSS_PER_TRADE / (HT_GAP_PCT / 100))
    return MAX_POSITION_USD


def stop_ok(entry, risk):
    """'' when the stop distance is acceptable, otherwise the reason it is not."""
    pct = risk / entry * 100 if entry else 0
    if risk * 100 < MIN_STOP_CENTS:
        return f"stop only ${risk:.2f} away (minimum {MIN_STOP_CENTS} cents)"
    if pct < MIN_STOP_PCT:
        return f"stop only {pct:.1f}% away (minimum {MIN_STOP_PCT}%): slippage would eat it"
    if pct > MAX_STOP_PCT:
        return f"stop {pct:.1f}% away (maximum {MAX_STOP_PCT}%)"
    return ""


def looks_halted(headline, bars, now):
    """'' when the stock looks tradable, otherwise why it looks halted. bars: completed 1-minute bars, oldest first."""
    if headline and HALT_NEWS.search(headline):
        return "headline mentions a trading halt / circuit breaker"
    cut = now - dt.timedelta(minutes=HALT_LOOKBACK_MIN)
    for a, b in zip(bars, bars[1:]):
        if parse(b["t"]) >= cut and parse(b["t"]) - parse(a["t"]) >= dt.timedelta(minutes=HALT_GAP_MIN) \
                and a["c"] and abs(b["o"] / a["c"] - 1) * 100 >= HALT_GAP_MOVE_PCT:
            return "looks like it just resumed from a halt"
    return ""


def add_weekdays(day, n):
    d = dt.date.fromisoformat(day)
    while n > 0:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d.isoformat()


def kill_check(ks, day, equity):
    """The drawdown kill switch. ks = {"history": [{"day","sym","pnl"}], "from", "until", "why"}.
    Returns a reason when no new entries are allowed on `day`, else ''. Changes ks when the losing-streak rule fires."""
    if ks["until"] and day < ks["until"]:
        return f"kill switch: {ks['why']}; no new entries until {ks['until']}"
    h = ks["history"]
    n = 0
    for t in reversed(h[ks["from"]:]):
        if abs(t["pnl"]) < KILL_SCRATCH_USD:                # scratch trade: skipped, neither a loss nor a break
            continue
        if t["pnl"] < 0:
            n += 1
        else:
            break
    if MAX_CONSEC_LOSSES and n >= MAX_CONSEC_LOSSES:
        ks.update({"from": len(h), "until": add_weekdays(day, KILL_COOLDOWN_DAYS + 1), "why": f"{n} losing trades in a row"})
        return f"kill switch: {ks['why']}; no new entries until {ks['until']}"
    if WEEK_LOSS_LIMIT_PCT and equity:
        d = dt.date.fromisoformat(day)
        monday = (d - dt.timedelta(days=d.weekday())).isoformat()
        wk = sum(t["pnl"] for t in h if t["day"] >= monday)
        if wk <= -WEEK_LOSS_LIMIT_PCT / 100 * float(equity):
            return f"kill switch: down ${-wk:.2f} this week (limit {WEEK_LOSS_LIMIT_PCT}% of equity); back on Monday"
    return ""


# ---------------- causal replay (shared by backtest_momentum.py and the pre-market shadow) ----------------
def replay_exit(bars, ts, i0, entry, stop, risk, flat_at, plan, legs, slip, trail=None, close_if=None):
    """Walk forward from the entry bar. legs = [(role, shares, take-profit price)] from split_legs.
    Conservative: inside one bar the stop wins over the target, and stops only tighten after a bar has closed.
    close_if(j): optional rule (backtest-only strategies) that sells everything at bar j's close when True.
    Returns (exits [(shares, price)], index of the last bar used, reason text)."""
    state = [{"role": r, "qty": q, "target": tp, "stop": stop, "open": True} for r, q, tp in legs]
    exits, why, hwm, last = [], {}, entry, i0

    def close(leg, px, reason):
        leg["open"] = False
        exits.append((leg["qty"], px))
        why[leg["role"]] = reason

    for j in range(i0, len(bars)):
        b, last = bars[j], j
        for leg in state:
            if not leg["open"]:
                continue
            if j > i0 and b["o"] <= leg["stop"]:
                close(leg, b["o"], "stop (gap)")
            elif b["l"] <= leg["stop"]:
                close(leg, leg["stop"] * (1 - slip / 100),
                      "stop" if leg["stop"] <= stop + 0.005 else "trail" if leg["role"] == "runner" or trail else "stop (b/e)")
            elif b["h"] >= leg["target"]:
                close(leg, leg["target"], "tp1" if leg["role"] == "tp1" else "target")
        if not any(l["open"] for l in state):
            break
        if close_if and close_if(j):
            for leg in state:
                if leg["open"]:
                    close(leg, b["c"], "rule")
            break
        hwm = max(hwm, b["h"])
        for leg in state:                                   # takes effect from the next bar
            if not leg["open"]:
                continue
            if leg["role"] == "single":
                if BREAKEVEN_AT_R and hwm >= entry + BREAKEVEN_AT_R * risk:
                    leg["stop"] = max(leg["stop"], entry + 0.01)
                if trail:                                   # optional trailing stop (only xvwap's XV_TRAIL sets it)
                    leg["stop"] = max(leg["stop"], math.floor((hwm - trail) * 100) / 100)
            elif leg["role"] == "runner" and hwm >= entry + plan["tp1_r"] * risk:
                new = entry + 0.01
                if plan["trail_r"]:
                    new = max(new, hwm - plan["trail_r"] * risk)
                leg["stop"] = max(leg["stop"], round(min(new, b["c"] - 0.02), 2))
        if ts[j] - ts[i0] >= dt.timedelta(minutes=MAX_HOLD_MIN):
            for leg in state:
                if leg["open"]:
                    close(leg, b["c"], "time")
            break
        if ts[j] + dt.timedelta(minutes=1) >= flat_at:
            for leg in state:
                if leg["open"]:
                    close(leg, b["c"], "close")
            break
    else:
        for leg in state:
            if leg["open"]:
                close(leg, bars[-1]["c"], "end of data")
    reasons = [why[l["role"]] for l in state]
    return exits, last, reasons[0] if len(set(reasons)) == 1 else "+".join(reasons)


def replay_symbol(cand, bars, news, strategy, win, slip, filings=None, seen=None, stage_fn=None, label_fn=None,
                  rank_fn=None):
    """Replays one stock-day minute by minute using only what was known at each minute.
    cand: {"sym", "prev" (previous close), "avg" (average daily volume)}; bars: 1-minute bars, oldest first;
    news: [{"t", "h", "n"}]; win: {"open" (session start the detectors see), "from"/"to" (entry window),
    "flat" (flat by), "rvol" (volume-so-far / avg needed; None = the strategy's own)}; filings: a function
    returning the SEC filings (called once, when first needed). Returns the trades."""
    seen = {} if seen is None else seen
    sym, prev, avg = cand["sym"], cand["prev"], cand["avg"]
    P = prof(strategy)                                      # the strategy's own stock-pick filters
    min_rvol = P["min_rvol"] if win.get("rvol") is None else win["rvol"]
    ts = [parse(b["t"]) for b in bars]
    cumv, run = [], 0
    for b in bars:
        run += b["v"]
        cumv.append(run)
    trades, tries, i, fl = [], 0, 0, None
    while i < len(bars) - 1 and tries < MAX_TRIES_PER_SYMBOL:
        now = ts[i] + dt.timedelta(minutes=1)               # bar i has just completed
        if now < win["from"]:
            i += 1
            continue
        if ts[i + 1] > win["to"] or (P.get("until_min") and ts[i + 1] > win["open"] + dt.timedelta(minutes=P["until_min"])):
            break
        c = bars[i]["c"]
        gain = (c / prev - 1) * 100
        if not (P["min_price"] <= c <= P["max_price"] and gain >= P["min_gain"] and cumv[i] >= min_rvol * avg) \
                or (P.get("max_gain") and gain >= P["max_gain"]):
            i += 1
            continue
        if rank_fn and not rank_fn(now, gain):              # backtest honest scan: not on the live gainer list now
            i += 1
            continue
        seen["gain"] = True
        hl, _, dil = pick_news(news, now)
        if (REQUIRE_NEWS and not hl) or dil or (P.get("news_re") and not (hl and re.search(P["news_re"], hl, re.I))):
            i += 1
            continue
        seen["news"] = True
        if SEC_CHECK and filings:
            if fl is None:
                fl = filings()
            if sec_flags(fl, now)[0]:
                i += 1
                continue
        window = bars[:i + 1]
        if SKIP_HALTED and strategy != "halt" and looks_halted(hl, window, now):
            i += 1
            continue
        setup, why, _ = detect(strategy, window, win["open"], now)
        if stage_fn:
            seen["stage"] = max(seen.get("stage", 0), stage_fn(why))
        if not setup:
            i += 1
            continue
        seen["setup"] = True
        vw = vwap(window)
        if (P["need_dryup"] and not setup["dryup"]) or (P["above_vwap"] and vw and c <= vw):
            i += 1
            continue
        seen["filters"] = True
        nxt = bars[i + 1]
        if ts[i + 1] - ts[i] > dt.timedelta(minutes=3) or nxt["h"] <= setup["trigger"]:
            i += 1
            continue
        fill = max(nxt["o"], setup["trigger"])
        if fill > setup["trigger"] * (1 + P["max_chase"] / 100):
            i += 1
            continue
        entry = fill * (1 + slip / 100)
        stop = setup["stop"]
        risk = entry - stop
        if stop_ok(entry, risk):                            # same min cents / min % / max % rules as live
            i += 1
            continue
        qty = min(int(MAX_LOSS_PER_TRADE // risk), int(pos_cap(strategy) // entry))
        if qty < 1:
            i += 1
            continue
        if P.get("need_ai") and not label_fn:               # dipai: no AI labels in a plain backtest, so no trades
            i += 1
            continue
        if P.get("news_label") and (not label_fn or label_fn(now, round((entry / prev - 1) * 100, 1)) != P["news_label"]):
            i += 1                                          # backtest-only (dipbeat): the AI news label must match;
            continue                                        # asked last, so only would-be entries cost an AI call
        plan = exit_plan(None if strategy == "halt" else hl)
        legs = split_legs(qty, entry, risk, plan, setup.get("target_dist"))
        close_if = None
        if setup.get("exit_ema"):                           # e.g. hlbreak: sell on a close under EMA20 (today's bars)
            k0 = next((k for k, t in enumerate(ts) if t >= win["open"]), 0)
            ex = ema([b["c"] for b in bars[k0:]], setup["exit_ema"])
            close_if = lambda j, k0=k0, ex=ex: j >= k0 and bars[j]["c"] < ex[j - k0]
        exits, j, why = replay_exit(bars, ts, i + 1, entry, stop, risk, win["flat"], plan, legs, slip,
                                    setup.get("trail_dist"), close_if)
        pnl = sum((px - entry) * q for q, px in exits)
        trades.append({"symbol": sym, "date": win["from"].date().isoformat(), "entry_ts": ts[i + 1],
                       "exit_ts": ts[j] + dt.timedelta(minutes=1),
                       "entry": round(entry, 3), "stop": stop, "target": legs[0][2],
                       "exit": round(sum(px * q for q, px in exits) / qty, 3), "qty": qty, "pnl": round(pnl, 2),
                       "r": round(pnl / (qty * risk), 2), "reason": why, "headline": hl, "strategy": strategy,
                       "plan": "halt" if plan["halt"] else "scale" if len(legs) > 1 else "single",
                       "pattern": setup.get("pattern", "")})
        tries += 1
        i = j + 1
    return trades


def replay_limits(day_trades, ks, equity):
    """One day's replayed trades after the daily limits, the one-position rule and the kill switch
    (ks: the kill switch state, carried across days, same rules as kill_check)."""
    out, free_at, pnl = [], None, 0.0
    for t in sorted(day_trades, key=lambda t: t["entry_ts"]):
        if len(out) >= MAX_ENTRIES_PER_DAY or pnl <= -DAILY_LOSS_LIMIT or pnl >= DAILY_PROFIT_GOAL:
            break
        if free_at and t["entry_ts"] < free_at:
            continue                                        # one position at a time
        if kill_check(ks, t["date"], equity):
            break
        out.append(t)
        pnl += t["pnl"]
        free_at = t["exit_ts"]
        ks["history"].append({"day": t["date"], "sym": t["symbol"], "pnl": t["pnl"]})
    return out


def pre_window(day_open):
    """The pre-market session for the trading day whose regular open is day_open (an ET-aware time)."""
    at = lambda hhmm: day_open.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]), second=0, microsecond=0)
    return {"open": at("04:00"), "from": at(PRE_FROM), "to": at(PRE_UNTIL), "flat": at(PRE_FLAT), "rvol": PRE_MIN_RVOL}


# ---------------- orb_sip: BACKTEST ONLY (rebuilt 2026-11-14 from backup/2026-11-05_before_halt) ----------------
def orb_stats(prev_daily, prev_first5):
    """Numbers known before the open for one stock. prev_daily: daily bars before today, oldest first (full-market SIP);
    prev_first5: the first-5-minute volumes of the previous trading days, oldest first (ORB_FEED, 0 = no trades).
    Returns {"avg", "atr", "base5", "prev"} or None when the history is too short."""
    n = ORB_LOOKBACK_DAYS
    d, v5 = prev_daily[-(n + 1):], prev_first5[-n:]
    if len(d) < n + 1 or len(v5) < n // 2 + 1 or not sum(v5):
        return None
    tr = [max(b["h"], a["c"]) - min(b["l"], a["c"]) for a, b in zip(d, d[1:])]
    return {"avg": sum(b["v"] for b in d[1:]) / n, "atr": sum(tr) / n, "base5": sum(v5) / len(v5), "prev": d[-1]["c"]}


def orb_in_universe(st, open_px):
    return bool(st) and open_px > ORB_MIN_PRICE and st["avg"] >= ORB_MIN_AVG_VOL and st["atr"] > ORB_MIN_ATR


def orb_pick(rows):
    """rows: [{"sym", "rvol5", ...}] -> the stocks in play: rvol5 >= ORB_MIN_RVOL, top ORB_TOP_N, highest first."""
    return sorted((r for r in rows if r["rvol5"] >= ORB_MIN_RVOL), key=lambda r: -r["rvol5"])[:ORB_TOP_N]


def find_orb(bars, t_open, now, ctx):
    """Opening range = the first ORB_RANGE_MIN minutes. Green range: buy above its high; red range: short below its low
    (only logged). ctx: {"atr"}. Returns (setup or None, reason, flags)."""
    fl = {"surge": None, "pullback": None}
    end = t_open + dt.timedelta(minutes=ORB_RANGE_MIN)
    if now < end:
        return None, "opening range still forming", fl
    rng = [b for b in bars if parse(b["t"]) < end]
    if not rng or not (ctx or {}).get("atr"):
        return None, "no opening-range bars / ATR", fl
    o, c = rng[0]["o"], rng[-1]["c"]
    hi, lo, atr = max(b["h"] for b in rng), min(b["l"] for b in rng), ctx["atr"]
    if c == o:
        return None, "opening range closed flat", fl
    if c > o:
        trig = hi + BREAK_BUFFER
        stop = trig - ORB_ATR_STOP * atr if ORB_STOP == "atr" else lo - STOP_BUFFER
        side, stop = "long", math.floor(stop * 100) / 100
    else:
        trig = lo - BREAK_BUFFER
        stop = trig + ORB_ATR_STOP * atr if ORB_STOP == "atr" else hi + STOP_BUFFER
        side, stop = "short", math.ceil(stop * 100) / 100
    return {"side": side, "trigger": round(trig, 2), "stop": stop, "high": hi, "pb_low": lo, "dryup": True,
            "pattern": f"ORB {side}"}, "setup ready", {"surge": True, "pullback": True}


def orb_window(day_open, day_close):
    at = lambda hhmm: day_open.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]), second=0, microsecond=0)
    return {"open": day_open, "from": day_open + dt.timedelta(minutes=ORB_RANGE_MIN), "to": at(ORB_ENTRY_UNTIL),
            "flat": day_close - dt.timedelta(minutes=FLAT_BEFORE_CLOSE_MIN)}


def replay_orb(cand, bars, win, slip, filings=None):
    """Replays orb_sip on one stock-day using only what was known at each minute (same conservative fills as
    replay_exit: inside one bar the stop wins, a gap through the stop fills at the open).
    cand: {"sym", "atr", "rvol5"}; bars: 1-minute bars of the regular session, oldest first; win: orb_window(...);
    filings: a function returning the SEC filings. Returns [] or [trade]; a trade still open when the bars end has
    reason "end of data"."""
    ts = [parse(b["t"]) for b in bars]
    setup = None
    for i in range(len(bars) - 1):
        now = ts[i] + dt.timedelta(minutes=1)
        if now < win["from"]:
            continue
        if setup is None:
            setup, _, _ = find_orb(bars[:i + 1], win["open"], now, cand)
            if not setup or (setup["side"] == "short" and not ORB_SHORTS):
                return []
        if ts[i + 1] > win["to"]:
            return []
        long, trig, nxt = setup["side"] == "long", setup["trigger"], bars[i + 1]
        if ts[i + 1] - ts[i] > dt.timedelta(minutes=3) or (nxt["h"] < trig if long else nxt["l"] > trig):
            continue
        fill = max(nxt["o"], trig) if long else min(nxt["o"], trig)
        if abs(fill / trig - 1) * 100 > MAX_CHASE_PCT:
            continue
        if SKIP_HALTED and looks_halted(None, bars[:i + 1], now):
            continue
        if SEC_CHECK and filings and sec_flags(filings(), now)[0]:
            return []
        sg = 1 if long else -1
        entry = fill * (1 + sg * slip / 100)
        gap = max(entry * ORB_MIN_STOP_PCT / 100, MIN_STOP_CENTS / 100)   # own minimum stop distance
        stop = min(setup["stop"], math.floor((entry - gap) * 100) / 100) if long else \
            max(setup["stop"], math.ceil((entry + gap) * 100) / 100)
        risk = abs(entry - stop)
        qty = min(int(MAX_LOSS_PER_TRADE // risk), int(MAX_POSITION_USD // entry))
        if qty < 1:
            return []
        target = round(entry + sg * TARGET_R * risk, 2) if ORB_TARGET == "2r" else None
        px, why, j = None, "end of data", len(bars) - 1
        for j in range(i + 1, len(bars)):
            b = bars[j]
            if j > i + 1 and sg * (b["o"] - stop) <= 0:
                px, why = b["o"], "stop (gap)"
            elif (b["l"] <= stop) if long else (b["h"] >= stop):
                px, why = stop * (1 - sg * slip / 100), "stop"
            elif target and ((b["h"] >= target) if long else (b["l"] <= target)):
                px, why = target, "target"
            elif ts[j] + dt.timedelta(minutes=1) >= win["flat"]:
                px, why = b["c"], "close"
            if px is not None:
                break
        if px is None:
            px = bars[-1]["c"]
        pnl = sg * (px - entry) * qty
        return [{"symbol": cand["sym"], "date": win["open"].date().isoformat(), "entry_ts": ts[i + 1],
                 "exit_ts": ts[j] + dt.timedelta(minutes=1), "entry": round(entry, 3), "stop": stop,
                 "target": target or "", "exit": round(px, 3), "qty": qty, "pnl": round(pnl, 2),
                 "r": round(pnl / (qty * risk), 2), "reason": why, "headline": "", "strategy": "orb_sip",
                 "plan": "single", "pattern": setup["pattern"], "side": setup["side"], "rvol5": round(cand["rvol5"], 2),
                 "profile": "strict", "session": "am"}]
    return []
