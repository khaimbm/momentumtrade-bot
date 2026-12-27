"""
Morning briefing (2026-11-15). READ-ONLY: it never places, changes or cancels an order and never changes the bot.

Before the open it writes one page, reports\\morning_brief\\<session day>.md:
  1. Bot status: strategy, kill switch for today (same kill_check as the bot), money limits, paper equity, open positions.
  2. Market tone: SPY / QQQ / IWM pre-market move.
  3. Pre-market gappers from the BOT'S OWN scan (premarket_scan in momentum_bot.py, same filters): the picks with their
     headlines and SEC tags, plus the rejected ones and why. If the bot already scanned today it reuses that result.
  4. A short summary written by Gemini (GEMINI_API_KEY env var) from those facts only. It is told not to give buy / sell
     advice or predictions: the bot trades by its own rules, and the AI news labels failed as a filter (2026-11-13).

Best run 8:45-9:15 AM ET (9:45-10:15 PM Malaysia time in winter, one hour earlier in US summer time).
Run:   run_morning_brief.bat      or   uv run --python 3.12 --with requests --with moomoo-api morning_brief.py
Test on a past morning (Alpaca data only, no Moomoo / Yahoo, news up to that time only):
       $env:BRIEF_AT="2026-11-13 08:45"   (New York time)
Env:   GEMINI_MODEL (default gemini-3.5-flash), BRIEF_NO_AI=1 (skip Gemini).
"""
import os, sys, json, copy, time, datetime as dt
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)
import momentum_bot as B          # needs ALPACA_API_KEY / ALPACA_SECRET_KEY (paper); importing it starts nothing
import strategies as ST
from strategies import parse, et_naive

B.log = lambda msg: print(f"  (bot code) {msg}")      # keep momentum.log for the bot itself
OUT = os.path.join(HERE, "reports", "morning_brief")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_MODELS = [os.environ.get("GEMINI_MODEL", "gemini-3.5-flash"), "gemini-3.5-flash-lite"]
UTC = dt.timezone.utc


def et_to_utc(naive_et):
    """Naive New York time -> aware UTC (the offset is taken at that moment, US daylight-saving rules)."""
    guess = (naive_et + dt.timedelta(hours=5)).replace(tzinfo=UTC)
    off = et_naive(guess) - guess.replace(tzinfo=None)
    return (naive_et - off).replace(tzinfo=UTC)


def session(now):
    """(day, t_open, t_close) of the next session whose close is after `now` (Alpaca calendar)."""
    d0 = et_naive(now).date()
    cal = B.api("GET", f"{B.TRADE}/calendar", params={"start": d0.isoformat(), "end": (d0 + dt.timedelta(days=10)).isoformat()})
    for c in cal:
        day = dt.date.fromisoformat(c["date"])
        o = et_to_utc(dt.datetime.combine(day, dt.time.fromisoformat(c["open"])))
        cl = et_to_utc(dt.datetime.combine(day, dt.time.fromisoformat(c["close"])))
        if cl > now:
            return c["date"], o, cl
    raise RuntimeError("no session in the next 10 days")


def headlines(sym, now):
    """Company headlines of the last NEWS_HOURS up to `now` (no later news, so a past-day test has no hindsight)."""
    n = B.CACHE["news"].get(sym) or B.get_news(sym, now)
    out = []
    for it in sorted(n.get("items") or [], key=lambda x: parse(x["t"]), reverse=True):
        t = parse(it["t"])
        if t > now or now - t > dt.timedelta(hours=B.NEWS_HOURS):
            continue
        generic = bool(ST.GENERIC_NEWS.search(it["h"]) or (it.get("n") or 0) > B.MAX_NEWS_SYMBOLS)
        out.append({"age_h": round((now - t).total_seconds() / 3600, 1), "h": it["h"], "roundup": generic})
    return out[:5]


def index_moves(day, now, live):
    """{SPY: pct, ...} pre-market move vs yesterday's close. Live Moomoo price when available, else SIP 15-min bars."""
    syms = ["SPY", "QQQ", "IWM"]
    d0 = dt.date.fromisoformat(day)
    if now < et_to_utc(dt.datetime.combine(d0, dt.time(4, 0))):
        raise RuntimeError("pre-market not open yet; any price now is still the previous session's")
    # a date-only end of "today" counts as recent SIP on the free plan (403), so end at a time >= 20 min ago
    d_end = min(et_to_utc(dt.datetime.combine(d0, dt.time(0, 0))), now - dt.timedelta(minutes=20))
    daily = B.pm_bars(syms, {"timeframe": "1Day", "start": (d0 - dt.timedelta(days=7)).isoformat(),
                             "end": d_end.strftime("%Y-%m-%dT%H:%M:%SZ")})
    px = B.pm_live_prices(syms) if live else None
    end = now - dt.timedelta(minutes=16)
    start = et_to_utc(dt.datetime.combine(d0, dt.time(4, 0)))
    bars = B.pm_bars(syms, {"timeframe": "15Min", "start": start.isoformat(), "end": end.isoformat()}) if end > start else {}
    out = {}
    for s in syms:
        prev = [b for b in daily.get(s, []) if b["t"][:10] < day]
        last = (px or {}).get(s) or (bars.get(s) or [{}])[-1].get("c")
        if prev and last:
            out[s] = round((last / prev[-1]["c"] - 1) * 100, 2)
    return out


def bot_status(day, state, test):
    st = {"strategy": state.get("strategy", B.STRATEGY), "require_news_live": B.REQUIRE_NEWS_LIVE}
    eq = None
    try:
        acct = B.api("GET", f"{B.TRADE}/account")
        eq = float(acct.get("equity") or 0)
        st["equity"] = round(eq, 2)
        st["open_positions"] = [p["symbol"] for p in B.api("GET", f"{B.TRADE}/positions")]
    except Exception as ex:
        st["account_error"] = str(ex)[:80]
    ks = copy.deepcopy(state.get("kill") or {"history": [], "from": 0, "until": "", "why": ""})
    st["kill"] = ST.kill_check(ks, day, eq) or "off (new entries allowed)"
    st["last_trades"] = [f"{t['day']} {t['sym']} {t['pnl']:+.2f}" for t in (state.get("kill") or {}).get("history", [])[-5:]]
    money = {k: (state.get("money") or {}).get(k, getattr(B.settings, k)) for k in B.MONEY_KEYS}
    st["money"] = money
    if test:
        st["note"] = "TEST on a past morning: status above is TODAY's, not that day's"
    return st


def scan(day, now, t_open, state, test):
    """The bot's own pre-market scan. Reuses the bot's saved result when it scanned this session already."""
    pm = state.get("pm") or {}
    if not test and pm.get("day") == day and pm.get("ran"):
        return pm.get("picks") or [], pm.get("rejected") or [], f"from the bot's own scan at {pm['ran']}: {pm.get('note', '')}"
    if now < et_to_utc(dt.datetime.combine(dt.date.fromisoformat(day), dt.time(4, 45))):
        return [], [], "pre-market has not started yet (first data about 4:45 AM ET)"
    at = min(now, t_open)
    picks, rejected, note, _ = B.premarket_scan(at, t_open)
    return picks, rejected, note


def gemini(facts):
    key = os.environ.get("GEMINI_API_KEY", "")
    if os.environ.get("BRIEF_NO_AI"):
        return None, "skipped (BRIEF_NO_AI)"
    if not key:
        return None, "GEMINI_API_KEY is not set"
    system = (
        "You write a short pre-market briefing for the owner of a small-cap DIP-BUY day-trading bot (paper account). "
        "Use ONLY the facts in the JSON. Never invent news, prices or numbers. Do NOT give buy or sell advice, price "
        "targets or predictions: the bot decides by its own fixed rules. Your job is to save the owner reading time.\n"
        "Write Markdown, at most 200 words:\n"
        "**Market tone**: one line from the index moves.\n"
        "**Gappers**: one bullet per pick: ticker, gap %, what the news is in plain words (real company news, an article "
        "only about the price move, results, or no headline at all), and any flag: no company headline (with "
        "require_news_live true the bot can only shadow-trade it), gap above 50% (very extended). SEC tags such as "
        "'8-K earnings' are information, not a warning (offerings and bankruptcy are already rejected by the scan).\n"
        "If bot.note says this is a TEST, say the bot status is today's, not that morning's.\n"
        "**Watch out**: 1-3 bullets: kill switch or limits that matter today, offerings among the rejected, anything odd.\n"
        "If there are no picks, say so in one line. Plain, short sentences.")
    last = ""
    for model in GEMINI_MODELS:
        for attempt in range(2):
            try:
                r = requests.post(GEMINI_URL, timeout=60, headers={"Authorization": f"Bearer {key}"},
                                  json={"model": model, "temperature": 0.2, "max_tokens": 4000, "reasoning_effort": "low",
                                        "messages": [{"role": "system", "content": system},
                                                     {"role": "user", "content": json.dumps(facts, default=str)}]})
                if r.status_code in (429, 500, 503):
                    last = f"{model}: HTTP {r.status_code}"
                    time.sleep(15)
                    continue
                if r.status_code >= 400:
                    last = f"{model}: HTTP {r.status_code} {r.text[:100]}"
                    break
                txt = (r.json()["choices"][0]["message"].get("content") or "").strip()
                if txt:
                    return txt, model
                last = f"{model}: empty reply"
            except Exception as ex:
                last = f"{model}: {type(ex).__name__}"
    return None, f"Gemini unavailable ({last})"


def fmt_pick(g, heads):
    news = [h for h in heads if not h["roundup"]]
    line = (f"| **{g['sym']}** | ${g['price']:.2f} | {g['gap']:+.1f}% | {g.get('rvol', 0):,.1f}x | "
            f"{(g.get('src') or '')} {g.get('asof', '')} | {', '.join(g.get('sec') or []) or '-'} | ")
    line += (f"{news[0]['h'][:110]} ({news[0]['age_h']:.0f} h)" if news else "*no company headline: shadow only*") + " |"
    return line


def main():
    test_at = os.environ.get("BRIEF_AT")
    now = et_to_utc(dt.datetime.strptime(test_at, "%Y-%m-%d %H:%M")) if test_at else dt.datetime.now(UTC)
    if test_at:                                       # past morning: Alpaca SIP only, no live prices from today
        B.set_setting("DATA_SOURCE", "alpaca")
        B.set_setting("PM_YAHOO", False)
    try:
        with open(B.STATE_FILE) as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    B.S["strategy"] = state.get("strategy", B.STRATEGY)

    day, t_open, t_close = session(now)
    if os.environ.get("BRIEF_SCHEDULED") == "1" and not test_at:
        # Task Scheduler runs this at 8:50 PM and 9:50 PM MYT; only the run 25-60 min before a session
        # opening TODAY (ET) goes on, so US summer/winter time and US holidays need no manual change.
        mins = (t_open - now).total_seconds() / 60
        if day != et_naive(now).date().isoformat() or not 25 <= mins <= 60:
            print(f"Scheduled briefing skipped: next open {day} is {mins:.0f} min away (runs only 25-60 min before).")
            return 3
    print(f"Morning briefing for {day} (now {et_naive(now):%Y-%m-%d %H:%M} ET{', TEST' if test_at else ''})")
    status = bot_status(day, state, bool(test_at))
    live = B.DATA_SOURCE == "moomoo"
    try:
        idx = index_moves(day, now, live)
    except Exception as ex:
        idx = {"error": str(ex)[:80]}
    try:
        picks, rejected, note = scan(day, now, t_open, state, bool(test_at))
    except Exception as ex:
        picks, rejected, note = [], [], f"scan failed: {str(ex)[:120]}"
    heads = {}
    for g in picks:
        try:
            heads[g["sym"]] = headlines(g["sym"], min(now, t_open))
        except Exception:
            heads[g["sym"]] = []
    watch = [l.strip().upper() for l in open("manual_watchlist.txt", encoding="utf-8", errors="ignore")
             if l.strip() and not l.lstrip().startswith("#")] if os.path.exists("manual_watchlist.txt") else []

    facts = {"session_day": day, "now_et": f"{et_naive(now):%H:%M}", "minutes_to_open": int((t_open - now).total_seconds() // 60),
             "bot": status, "index_premarket_pct": idx, "scan_note": note,
             "picks": [{k: g.get(k) for k in ("sym", "price", "gap", "rvol", "sec")} | {"headlines": heads.get(g["sym"], [])}
                       for g in picks],
             "rejected": [{"sym": g.get("sym"), "gap": g.get("gap"), "why": g.get("why")} for g in rejected],
             "manual_watchlist": watch}
    summary, who = gemini(facts)

    mins = facts["minutes_to_open"]
    L = [f"# Morning briefing: {day}", "",
         f"Made {et_naive(now):%H:%M} ET ({(now + dt.timedelta(hours=8)).strftime('%H:%M')} MYT), "
         + (f"{mins} min before the open." if mins > 0 else "after the open.")
         + (" **TEST on a past morning.**" if test_at else ""),
         "Read-only page: nothing here trades. Not financial advice.", ""]
    L += ["## Summary (AI: " + (who if summary else "none") + ")", "", summary or f"_No AI summary: {who}_", ""]
    L += ["## Bot status", "",
          f"- Strategy: **{status['strategy']}**; real entries need a company headline: {status['require_news_live']}",
          f"- Kill switch today: **{status['kill']}**",
          f"- Money limits: max loss/trade ${status['money']['MAX_LOSS_PER_TRADE']:g}, max position "
          f"${status['money']['MAX_POSITION_USD']:g}, daily loss limit ${status['money']['DAILY_LOSS_LIMIT']:g}, "
          f"daily goal ${status['money']['DAILY_PROFIT_GOAL']:g}",
          f"- Paper equity: {('$%.2f' % status['equity']) if status.get('equity') else status.get('account_error', '?')}; "
          f"open positions: {', '.join(status.get('open_positions') or []) or 'none'}",
          f"- Last trades: {'; '.join(status['last_trades']) or 'none'}"]
    if status.get("note"):
        L.append(f"- _{status['note']}_")
    L += ["", "## Market tone (pre-market vs yesterday's close)", "",
          ", ".join(f"{s} {v:+.2f}%" for s, v in idx.items() if s != "error") or f"_not available ({idx.get('error', 'no data')})_",
          "", "## Pre-market gappers (the bot's own scan and filters)", "", f"_{note}_", ""]
    if picks:
        L += ["| Pick | Price | Gap | Pre-mkt vol vs day avg | Price source | SEC tags | Newest company headline |",
              "|---|---|---|---|---|---|---|"]
        L += [fmt_pick(g, heads.get(g["sym"], [])) for g in picks]
        L.append("")
        for g in picks:
            hs = heads.get(g["sym"], [])
            if hs:
                L.append(f"**{g['sym']}** headlines:")
                L += [f"- {h['h'][:160]} ({h['age_h']:.0f} h ago{', market roundup: ignored by the bot' if h['roundup'] else ''})"
                      for h in hs]
                L.append("")
    else:
        L += ["No picks.", ""]
    if rejected:
        L += ["**Rejected:** " + "; ".join(f"{g.get('sym')} {g.get('gap', 0):+.0f}% ({g.get('why')})" for g in rejected), ""]
    L += [f"**Your watchlist:** {', '.join(watch) if watch else 'empty'}", ""]

    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"{day}{'_test' if test_at else ''}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))
    print("\n".join(L))
    print(f"\nSaved: {path}")


if __name__ == "__main__":
    code = 0
    try:
        code = main() or 0
    except Exception as ex:
        print(f"Morning briefing failed: {ex}")
        code = 1
    finally:
        try:
            B.MM.close()                  # Moomoo's connection threads would otherwise keep Python running forever
        except Exception:
            pass
        sys.stdout.flush()
        os._exit(code)
