"""
Moomoo OpenD market data for momentum_bot.py (QUOTES ONLY: this file never opens a trade context).
Returns the shapes the bot already uses, so strategies.py does not change: 1-minute and daily bars as Alpaca-style dicts
{"t", "o", "h", "l", "c", "v"} (t = bar START time, UTC, ISO "Z"), a quote {"bp", "ap"} and a last price.
Every function returns None on any problem (OpenD closed, not logged in, no subscription slot, an error), so the caller
falls back to Alpaca. OpenD's own login is the authorization: no key or password here. Design: moomoo_data_design.md.
"""
import socket, threading, time, datetime as dt
from settings import MOOMOO_HOST, MOOMOO_PORT, MOOMOO_MAX_SYMBOLS
from strategies import et_naive

_lock = threading.RLock()
_ctx = None
_down_until = 0.0
_subs = {}                     # code -> [subscribed at, last used] (time.time())
_snap = {}                     # code -> (fetched at, row)
STATUS = {"ok": False, "note": "not connected yet", "subs": 0}
WAIT_SECONDS = 5               # longest wait for a lost OpenD connection (the moomoo library default is forever)


def _utc(naive_et):
    """A naive New York time as an aware UTC time (the right daylight-saving offset for that date)."""
    for off in (-4, -5):
        t = naive_et.replace(tzinfo=dt.timezone(dt.timedelta(hours=off)))
        if et_naive(t) == naive_et:
            return t.astimezone(dt.timezone.utc)
    return naive_et.replace(tzinfo=dt.timezone(dt.timedelta(hours=-5))).astimezone(dt.timezone.utc)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _fail(note):
    """Close the connection and stay on Alpaca for a minute."""
    global _ctx, _down_until
    STATUS.update(ok=False, note=note)
    try:
        if _ctx:
            _ctx.close()
    except Exception:
        pass
    _ctx, _down_until = None, time.time() + 60
    _subs.clear()
    return None


def port_open():
    """True when something answers on OpenD's port (at most half a second)."""
    try:
        with socket.create_connection((MOOMOO_HOST, MOOMOO_PORT), timeout=0.5):
            return True
    except OSError:
        return False


def _lost(c, note):
    """After a failed call: if the connection itself is gone, drop it so the next calls go straight to Alpaca."""
    if c._is_ready():
        STATUS["note"] = note
    else:
        _fail(f"OpenD connection lost ({note[:60]})")


def _conn():
    global _ctx
    if _ctx is not None:
        return _ctx
    if time.time() < _down_until:
        return None
    try:
        if not port_open():
            return _fail("OpenD is not running")
        from moomoo import OpenQuoteContext, RET_OK
        # async connect + a time limit: the blocking connect and every query otherwise wait FOREVER when OpenD is
        # closed, which froze the whole bot on 2026-12-23
        _ctx = OpenQuoteContext(host=MOOMOO_HOST, port=MOOMOO_PORT, is_async_connect=True)
        _ctx.set_sync_query_connect_timeout(WAIT_SECONDS)
        ret, st = _ctx.get_global_state()
        if ret != RET_OK or not st.get("qot_logined"):
            return _fail("OpenD is running but not logged in to quotes" if ret == RET_OK else f"OpenD: {str(st)[:80]}")
        STATUS.update(ok=True, note=f"OpenD quotes logged in, US market {st.get('market_us', '?')}")
        return _ctx
    except Exception as e:
        return _fail(f"OpenD not reachable ({str(e)[:60]})")


def health():
    """{"ok", "note", "subs"}; checks OpenD at most every 30 seconds."""
    with _lock:
        if STATUS.get("checked", 0) + 30 < time.time():
            STATUS["checked"] = time.time()
            c = _conn()
            if c:
                try:
                    from moomoo import RET_OK
                    ret, st = c.get_global_state()
                    if ret != RET_OK or not st.get("qot_logined"):
                        _fail("OpenD lost its quote login")
                    else:
                        STATUS.update(ok=True, note=f"OpenD quotes logged in, US market {st.get('market_us', '?')}")
                except Exception as e:
                    _fail(f"OpenD error ({str(e)[:60]})")
        STATUS["subs"] = len(_subs)
        return {k: STATUS[k] for k in ("ok", "note", "subs")}


def _subscribe(code):
    """Keeps K_1M + K_DAY subscribed for `code` (2 of the 100 quota). Least recently used stocks are dropped once the
    budget is full; Moomoo needs a subscription to be at least a minute old before it can be dropped."""
    c = _conn()
    if not c:
        return False
    from moomoo import SubType, RET_OK
    now = time.time()
    if code in _subs:
        _subs[code][1] = now
        return True
    if len(_subs) >= MOOMOO_MAX_SYMBOLS:
        old = [k for k, (t0, _) in _subs.items() if now - t0 > 61]
        if not old:
            return False
        victim = min(old, key=lambda k: _subs[k][1])
        try:
            c.unsubscribe([victim], [SubType.K_1M, SubType.K_DAY])
        except Exception:
            pass
        _subs.pop(victim, None)
    ret, err = c.subscribe([code], [SubType.K_1M, SubType.K_DAY], subscribe_push=False)
    if ret != RET_OK:
        _lost(c, f"subscribe {code} failed: {str(err)[:60]}")
        return False
    _subs[code] = [now, now]
    return True


def _kline(sym, n, daily):
    with _lock:
        code = "US." + sym
        if not _subscribe(code):
            return None
        try:
            from moomoo import KLType, RET_OK
            ret, df = _ctx.get_cur_kline(code, n, KLType.K_DAY if daily else KLType.K_1M)
        except Exception as e:
            return _fail(f"kline error ({str(e)[:60]})")
        if ret != RET_OK:
            _lost(_ctx, f"kline {code}: {str(df)[:60]}")
            return None
        return df.to_dict("records")


def bars_1m(sym, start):
    """Completed and current 1-minute bars from `start` (aware) on, oldest first, Alpaca-style. Moomoo labels a bar by
    its END time in New York time; Alpaca by its START in UTC, so t = time_key - 1 minute, converted to UTC."""
    rows = _kline(sym, 1000, False)
    if rows is None:
        return None
    out = []
    for r in rows:
        t = _utc(dt.datetime.fromisoformat(r["time_key"]) - dt.timedelta(minutes=1))
        if t >= start:
            out.append({"t": _iso(t), "o": float(r["open"]), "h": float(r["high"]), "l": float(r["low"]),
                        "c": float(r["close"]), "v": int(round(float(r["volume"])))})
    return out


def bars_day(sym, n=60):
    """Daily bars, oldest first, t = midnight New York time in UTC (only its date is used by the bot)."""
    rows = _kline(sym, n, True)
    if rows is None:
        return None
    return [{"t": _iso(_utc(dt.datetime.fromisoformat(r["time_key"][:10]))), "o": float(r["open"]), "h": float(r["high"]),
             "l": float(r["low"]), "c": float(r["close"]), "v": int(round(float(r["volume"])))} for r in rows]


def snapshot(syms, max_age=3.0):
    """{sym: row} from get_market_snapshot (no subscription quota, up to 400 a call), cached `max_age` seconds."""
    with _lock:
        now, codes = time.time(), ["US." + s for s in syms]
        need = [c for c in codes if c not in _snap or now - _snap[c][0] > max_age]
        if need:
            c = _conn()
            if not c:
                return None
            try:
                from moomoo import RET_OK
                ret, df = c.get_market_snapshot(need[:400])
            except Exception as e:
                return _fail(f"snapshot error ({str(e)[:60]})")
            if ret != RET_OK:
                _lost(c, f"snapshot: {str(df)[:60]}")
                return None
            for r in df.to_dict("records"):
                _snap[r["code"]] = (now, r)
        return {c[3:]: _snap[c][1] for c in codes if c in _snap}


def quote(sym):
    """{"bp", "ap"} (full-market best bid / ask), or None."""
    s = (snapshot([sym]) or {}).get(sym)
    if not s:
        return None
    return {"bp": float(s.get("bid_price") or 0), "ap": float(s.get("ask_price") or 0)}


def last_price(sym):
    s = (snapshot([sym]) or {}).get(sym)
    try:
        return float(s["last_price"]) if s and float(s["last_price"]) > 0 else None
    except (TypeError, ValueError, KeyError):
        return None


def halted(sym):
    """True when Moomoo says trading is suspended, None when unknown."""
    s = (snapshot([sym], max_age=10) or {}).get(sym)
    return bool(s.get("suspension")) if s else None


def close():
    global _ctx
    with _lock:
        try:
            if _ctx:
                _ctx.close()
        except Exception:
            pass
        _ctx = None
        _subs.clear()
