"""
Sceptic veto, part B: the AI news grade (see VETO_PLAN.md). Phase 0: used only by sceptic_bt.py and the self-test.
The bot does not import this yet.

It asks a LOCAL model (Ollama, http://localhost:11434, no key, nothing leaves the PC) to sort a stock's recent
headlines into a category and say whether they explain today's move. Plain code (decide()) turns that into
TAKE / PASS. Any error -> verdict "ERROR" (the caller decides what that means; in block mode it will be PASS).

Self-test:  uv run --python 3.12 --with requests sceptic.py
"""
import json, os, re, time, hashlib, html
import requests

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")   # not "localhost": on Windows it tries IPv6 first (+2 s per call)
PROVIDER = os.environ.get("SCEPTIC_PROVIDER", "ollama")
# "ollama" (local, default), "groq" (Groq only, the LOCKED setup for backtests), or (2026-11-15) "chain" = Groq first,
# then NVIDIA NIM, then Gemini when the one before fails (rate limit, error, timeout). The bot uses "chain".
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = os.environ.get("SCEPTIC_MODEL", "qwen3:14b" if PROVIDER == "ollama" else "openai/gpt-oss-120b")
TIMEOUT_S = 60            # first call loads the model into the GPU; later calls take a few seconds

# Cloud providers, all OpenAI-style chat APIs. Keys ONLY from these env vars, never in files.
# Models picked by a live test on 2026-11-15 (others were retired, not enabled for the account, or took 30 s+).
PROVIDERS = {
    "groq":   {"url": GROQ_URL, "env": "GROQ_API_KEY",
               "model": MODEL if PROVIDER != "ollama" else "openai/gpt-oss-120b"},
    "nvidia": {"url": "https://integrate.api.nvidia.com/v1/chat/completions", "env": "NVIDIA_API_KEY",
               "model": os.environ.get("NVIDIA_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b"),
               # thinking ON: 8-12 s and 3 of 10 replies empty (ran out of tokens); OFF: under 1 s, valid JSON
               "extra": {"chat_template_kwargs": {"enable_thinking": False}}},
    "gemini": {"url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "env": "GEMINI_API_KEY",
               "model": os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")},
}
CHAIN = ["groq", "nvidia", "gemini"]
CHAIN_TIMEOUT_S = 30      # per provider in chain mode; a slow provider is skipped, not waited for
COOLDOWN_S = 300          # after a failure, chain mode skips that provider for 5 minutes
_DOWN = {}                # provider -> time it may be tried again
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(HERE, "sceptic_cache.json")

CATEGORIES = ["earnings_beat", "earnings_weak", "fda_or_trial", "contract_or_deal", "buyout", "product_or_patent",
              "analyst_note", "filler", "bad_news", "offering", "unclear"]
REAL = {"earnings_beat", "fda_or_trial", "contract_or_deal", "buyout", "product_or_patent"}

SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": CATEGORIES},
        "real_catalyst": {"type": "boolean"},
        "explains_move": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["category", "real_catalyst", "explains_move", "reason"],
}

SYSTEM = """You are a sceptical news checker for a small-cap DIP-BUY day-trading bot.
The stock is ALREADY UP STRONGLY today. The bot wants to buy a pullback. Your only job: decide whether the
recent news is a REAL, company-specific reason for today's move, or not. You do not see the chart and you do
not pick trades. Names are hidden: "the company" is the stock being judged.

Categories:
- earnings_beat: results or guidance that are clearly good (revenue/profit up, beat, raised guidance)
- earnings_weak: results reported but mixed, weak, or no clear good number
- fda_or_trial: drug approval, positive trial data, clearance
- contract_or_deal: a new contract, order, partnership, licensing or financing deal that is material
- buyout: the company is being acquired / merger offer
- product_or_patent: product launch, patent, technology milestone
- analyst_note: upgrade, price target, "analysts revise forecasts"
- filler: articles ABOUT the price move ("why is X stock gaining", "shares are trading higher"), earnings call
  transcripts, conference appearances, routine notices, anything with no new fact
- bad_news: losses, misses, lawsuits, delisting notice, executive leaves, rejection, failed trial
- offering: share offering, warrants, shelf, reverse split, anything that adds shares
- unclear: not enough information

real_catalyst = true only for earnings_beat, fda_or_trial, contract_or_deal, buyout, product_or_patent AND the
news is new (mostly under 20 hours old) and specific.
explains_move = true if the news is big enough for a gain of this size for a small company. A routine item
or a tiny contract does not explain +50%.
If several headlines exist, judge by the most important real one; "filler" headlines do not cancel a real one.
Bad news or an offering anywhere in the list -> that category.
Be strict: when in doubt, real_catalyst = false.

Examples (made up):
1) Gain +38%. Headlines: "the company receives FDA approval for its lead migraine device" (2h).
   -> {"category":"fda_or_trial","real_catalyst":true,"explains_move":true,"reason":"FDA approval of lead product"}
2) Gain +45%. Headlines: "Why is the company stock soaring today?" (1h).
   -> {"category":"filler","real_catalyst":false,"explains_move":false,"reason":"article about the move, no fact"}
3) Gain +60%. Headlines: "the company Q3 earnings call transcript" (3h).
   -> {"category":"filler","real_catalyst":false,"explains_move":false,"reason":"transcript only, no result numbers"}
4) Gain +25%. Headlines: "the company reports record Q3 revenue, up 80%, raises full-year outlook" (12h).
   -> {"category":"earnings_beat","real_catalyst":true,"explains_move":true,"reason":"revenue up 80% and raised outlook"}
5) Gain +70%. Headlines: "the company signs a $150,000 pilot agreement" (4h).
   -> {"category":"contract_or_deal","real_catalyst":true,"explains_move":false,"reason":"tiny contract for a 70% move"}
6) Gain +30%. Headlines: "the company announces $8 million registered direct offering" (1h).
   -> {"category":"offering","real_catalyst":false,"explains_move":false,"reason":"share offering adds shares"}

Answer with JSON only."""


def _load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_CACHE = _load_cache()


def _save_cache():
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_CACHE, f)
    os.replace(tmp, CACHE_FILE)


def name_words(company_name):
    """'Tecogen Inc. Common Stock' -> ['Tecogen Inc', 'Tecogen'] (longest first) for hiding the name."""
    # cut everything from the share-type words on: "Zepp Health Corporation American depositary shares, each..."
    n = re.split(r"\s+(?:common|ordinary|class [a-c]\b|american depositary|depositary|ads\b|units?\b|warrants?\b|\(de\))",
                 company_name or "", maxsplit=1, flags=re.I)[0].strip(" ,.-")
    out = {n}
    core = n
    for _ in range(2):                     # "Rimini Street, Inc." -> "Rimini Street"; "X Holdings Corp" -> "X"
        core = re.sub(r",?\s+(inc|corp|corporation|ltd|limited|plc|holdings?|group|co|company|n\.?v|s\.?a|ag|llc|lp|"
                      r"technologies|therapeutics|pharmaceuticals|biosciences)\.?$", "", core, flags=re.I).strip(" ,.-")
    out.add(core)
    parts = core.split()
    generic = {"the", "first", "american", "global", "united", "international", "new", "general", "national", "china", "us"}
    if parts and len(parts[0]) >= 4 and parts[0].lower() not in generic:
        out.add(parts[0])                  # "Toro Corp" -> "Toro", "Zepp Health" -> "Zepp"
    return sorted((w for w in out if len(w) >= 3), key=len, reverse=True)


def hide_names(text, ticker, words):
    text = html.unescape(text or "")
    for w in words:
        text = re.sub(re.escape(w) + r"('s)?", "the company", text, flags=re.I)
    if ticker:
        text = re.sub(r"\(?\b(NASDAQ|NYSE|NYSE American|AMEX|OTC)?\s*:?\s*" + re.escape(ticker) + r"\b\)?",
                      "the company", text)
    return re.sub(r"(the company)(\s+the company)+", r"\1", text)


def build_message(headlines, gain_pct, price=None, sec=None):
    """headlines: [{"age_h": float, "h": str, "summary": str}], newest first, names already hidden if needed."""
    lines = [f"Gain today: {gain_pct:+.0f}%." + (f" Price ${price:.2f}." if price else "")]
    if sec:
        lines.append("SEC filings in the last 5 days: " + ", ".join(sec))
    lines.append("Headlines (newest first):")
    for i, x in enumerate(headlines[:8], 1):
        s = (x.get("summary") or "").strip().replace("\n", " ")
        lines.append(f"{i}. ({x['age_h']:.0f}h ago) {x['h']}" + (f" | summary: {s[:400]}" if s else ""))
    return "\n".join(lines)


def grade(message, use_cache=True):
    """Returns dict(category, real_catalyst, explains_move, reason, ms, model, ok).
    "model" says who answered, e.g. "nvidia:nvidia/nemotron-..." when chain mode fell back to NVIDIA."""
    if PROVIDER == "chain":
        return _grade_chain(message, use_cache)
    tag = MODEL if PROVIDER == "ollama" else (f"{PROVIDER}:{PROVIDERS[PROVIDER]['model']}" if PROVIDER in ("nvidia", "gemini")
                                               else f"{PROVIDER}:{MODEL}")
    key = _cache_key(tag, message)
    if use_cache and key in _CACHE:
        return dict(_CACHE[key], cached=True)
    t0 = time.time()
    try:
        if PROVIDER == "groq":
            out = _groq(message)
        elif PROVIDER in PROVIDERS:
            out = _openai_style(PROVIDER, message, TIMEOUT_S)
        else:
            r = requests.post(f"{OLLAMA_URL}/api/chat", timeout=TIMEOUT_S, json={
                "model": MODEL, "stream": False, "think": False, "keep_alive": "30m", "format": SCHEMA,
                "options": {"temperature": 0, "seed": 1},
                "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": message}]})
            r.raise_for_status()
            out = json.loads(r.json()["message"]["content"])
        res = _result(out, t0, tag)
        _CACHE[key] = res
        _save_cache()
        return res
    except Exception as e:
        return {"category": "error", "real_catalyst": False, "explains_move": False, "reason": _safe(e),
                "ms": int((time.time() - t0) * 1000), "model": tag, "ok": False}


def _cache_key(tag, message):
    return hashlib.sha1((tag + "\n" + SYSTEM + "\n" + message).encode("utf-8")).hexdigest()


def _as_bool(v):
    return v is True or str(v).strip().lower() in ("true", "yes", "1")


def _result(out, t0, tag):
    if out.get("category") not in CATEGORIES:
        raise ValueError(f"bad category {out.get('category')!r}")
    return {"category": out["category"], "real_catalyst": _as_bool(out.get("real_catalyst")),
            "explains_move": _as_bool(out.get("explains_move")), "reason": str(out.get("reason", ""))[:200],
            "ms": int((time.time() - t0) * 1000), "model": tag, "ok": True}


def _safe(e):
    """Error text with any API key removed (keys never reach logs or sceptic.csv)."""
    s = str(e)
    for p in PROVIDERS.values():
        k = os.environ.get(p["env"])
        if k:
            s = s.replace(k, "***")
    return re.sub(r"(gsk_|nvapi-|AIza|AQ\.)[A-Za-z0-9_\-\.]{8,}", r"\1***", s)[:200]


def chain_keys():
    """Names of the chain providers whose key env var is set."""
    return [n for n in CHAIN if os.environ.get(PROVIDERS[n]["env"])]


def _grade_chain(message, use_cache=True):
    """Groq -> NVIDIA -> Gemini. Uses the first cached answer in that order, else asks each provider in turn.
    A provider that fails is skipped for COOLDOWN_S so one outage does not slow every call."""
    tags = {n: f"{n}:{PROVIDERS[n]['model']}" for n in CHAIN}
    if use_cache:
        for n in CHAIN:
            k = _cache_key(tags[n], message)
            if k in _CACHE:
                return dict(_CACHE[k], cached=True)
    t0, errs = time.time(), []
    for n in CHAIN:
        if not os.environ.get(PROVIDERS[n]["env"]):
            errs.append(f"{n}: no key")
            continue
        if _DOWN.get(n, 0) > time.time():
            errs.append(f"{n}: cooling down")
            continue
        try:
            out = _groq(message, chain=True) if n == "groq" else _openai_style(n, message, CHAIN_TIMEOUT_S)
            res = _result(out, t0, tags[n])
            if errs:
                res["fallback"] = "; ".join(errs)[:200]
            _CACHE[_cache_key(tags[n], message)] = res
            _save_cache()
            return res
        except Exception as e:
            _DOWN[n] = time.time() + COOLDOWN_S
            errs.append(f"{n}: {_safe(e)[:80]}")
    return {"category": "error", "real_catalyst": False, "explains_move": False,
            "reason": ("all providers failed: " + "; ".join(errs))[:200],
            "ms": int((time.time() - t0) * 1000), "model": "chain", "ok": False}


def _parse_json(text):
    """JSON from a model reply that may carry ```json fences or <think>...</think> reasoning around it."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.findall(r"\{[^{}]*\}", text, flags=re.S)
        if not m:
            raise ValueError(f"no JSON in reply: {text[:80]!r}")
        return json.loads(m[-1])


def _openai_style(name, message, timeout):
    """NVIDIA NIM / Gemini (and Groq outside the locked path): OpenAI-style chat. One try; chain mode moves on."""
    p = PROVIDERS[name]
    key = os.environ.get(p["env"], "")
    if not key:
        raise RuntimeError(f"{p['env']} not set")
    body = {"model": p["model"], "temperature": 0, "max_tokens": 1500, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM + "\nReturn exactly these keys: category, real_catalyst, "
                          "explains_move, reason."}, {"role": "user", "content": message}]}
    body.update(p.get("extra", {}))
    r = requests.post(p["url"], json=body, timeout=timeout, headers={"Authorization": f"Bearer {key}"})
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
    return _parse_json(r.json()["choices"][0]["message"].get("content"))


LAST_LIMITS = {}   # Groq rate-limit headers from the last call (no key in here)


def _groq(message, chain=False):
    """Groq's OpenAI-style API. Key only from the GROQ_API_KEY env var. Waits and retries on rate limits
    (Groq-only mode). In chain mode a rate limit longer than 5 s fails at once so NVIDIA / Gemini can answer."""
    key = os.environ.get("GROQ_API_KEY", "")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    body = {"model": MODEL, "temperature": 0, "seed": 1, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM + "\nReturn exactly these keys: category, real_catalyst, "
                          "explains_move, reason."}, {"role": "user", "content": message}]}
    if "gpt-oss" in MODEL:
        body["reasoning_effort"] = "low"           # gpt-oss always reasons a little; keep it short
    for attempt in range(2 if chain else 6):
        r = requests.post(GROQ_URL, json=body, timeout=CHAIN_TIMEOUT_S if chain else TIMEOUT_S,
                          headers={"Authorization": f"Bearer {key}"})
        LAST_LIMITS.clear()
        LAST_LIMITS.update({k: v for k, v in r.headers.items() if k.lower().startswith("x-ratelimit")})
        if r.status_code == 429:
            wait = float(r.headers.get("retry-after", "10") or 10)
            if chain and wait > 5:
                raise RuntimeError(f"Groq rate limit (retry after {wait:.0f} s)")
            time.sleep(min(max(wait, 2), 120))
            continue
        r.raise_for_status()
        return json.loads(r.json()["choices"][0]["message"]["content"])
    raise RuntimeError(f"Groq rate limit: gave up after {attempt + 1} tries")


def decide(g, pass_if_too_small=True):
    """Decision table from VETO_PLAN.md. Code, not AI."""
    if not g.get("ok"):
        return "ERROR"
    real = g["real_catalyst"] and g["category"] in REAL
    if not real:
        return "PASS"
    if not g["explains_move"] and pass_if_too_small:
        return "PASS"
    return "TAKE"


if __name__ == "__main__":
    # Phase 0a: made-up headlines (not real stocks, not the prompt's examples). Checks JSON, speed, sense.
    tests = [
        (52, [{"age_h": 3, "h": "the company announces positive Phase 2 results for its liver fibrosis drug, meets primary endpoint"}], "TAKE"),
        (40, [{"age_h": 1, "h": "Why Is the company Stock Gaining Thursday?"}], "PASS"),
        (35, [{"age_h": 5, "h": "the company Q3 2026 Earnings Call Transcript"}], "PASS"),
        (28, [{"age_h": 9, "h": "the company Analysts Revise Their Forecasts Following Q3 Results"}], "PASS"),
        (90, [{"age_h": 2, "h": "the company to be acquired for $6.50 per share in cash"}], "TAKE"),
        (33, [{"age_h": 4, "h": "the company prices $5 million public offering of common stock and warrants"}], "PASS"),
        (45, [{"age_h": 6, "h": "the company receives Nasdaq deficiency notice regarding minimum bid price"}], "PASS"),
        (24, [{"age_h": 1, "h": "Shares of the company are trading higher"},
              {"age_h": 11, "h": "the company wins $48 million multi-year defense contract"}], "TAKE"),
        (80, [{"age_h": 2, "h": "the company to present at upcoming investor conference"}], "PASS"),
        (30, [{"age_h": 14, "h": "the company reports Q3 revenue of $12.1M vs $7.4M a year ago, swings to profit"}], "TAKE"),
    ]
    ok = 0
    for gain, heads, want in tests:
        g = grade(build_message(heads, gain), use_cache=False)
        v = decide(g)
        ok += v == want
        print(f"{v:5} (want {want:4}) {g['category']:17} {g['ms']:6} ms  {heads[-1]['h'][:60]}  | {g['reason']}")
    print(f"\n{ok}/{len(tests)} as expected")
