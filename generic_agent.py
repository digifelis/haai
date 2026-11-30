import argparse
import asyncio
import csv
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from bs4 import BeautifulSoup

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from playwright_stealth import stealth

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=True, encoding="utf-8-sig", interpolate=False)

_KEY_SLOTS = [f"_{i}" for i in range(1, 10)] + [""]  # EVREN_LLM_API_KEY_1.._9, then EVREN_LLM_API_KEY
_PROVIDERS = [
    ("EVREN_LLM_BASE_URL", "EVREN_LLM_API_KEY"),
    ("OPENAI_BASE_URL", "OPENAI_API_KEY"),
    ("ALIBABA_LLM_BASE_URL", "ALIBABA_LLM_API_KEY"),
]
QUOTA_STATE = ROOT / ".quota_state.json"  # holds only key fingerprints + date, never the key
PIN_SLOT = (os.getenv("HAI_KEY_SLOT") or "").strip()  # run_multimodel.py --parallel isci: yalniz KEYS[PIN_SLOT]


def _resolve_keys() -> list:
    """(url, key) pairs of the FIRST configured gateway, in failover order.
    Failover never crosses gateways: model names and pricing differ between them."""
    for url_var, key_var in _PROVIDERS:
        url = (os.getenv(url_var) or "").strip().rstrip("/")
        keys = [(os.getenv(key_var + s) or "").strip().strip('"').strip("'") for s in _KEY_SLOTS]
        keys = list(dict.fromkeys(k for k in keys if k))
        if url and keys:
            return [(url, k) for k in keys]
    return []


def _fp(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:10]


def _load_quota_state() -> dict:
    try:
        return json.loads(QUOTA_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


IST = timezone(timedelta(hours=3))  # Europe/Istanbul, fixed UTC+3 (no DST since 2016)
QUOTA_RESET_HOUR = 3  # Evren daily token quota resets at 03:00 Istanbul time


def next_quota_reset(t: datetime) -> datetime:
    """First 03:00 Istanbul strictly after t (naive t is read as Istanbul time)."""
    t = t.replace(tzinfo=IST) if t.tzinfo is None else t.astimezone(IST)
    reset = t.replace(hour=QUOTA_RESET_HOUR, minute=0, second=0, microsecond=0)
    return reset if t < reset else reset + timedelta(days=1)


def _mark_exhausted(key: str) -> None:
    st = _load_quota_state()
    st[_fp(key)] = datetime.now(IST).isoformat(timespec="seconds")
    tmp = QUOTA_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
    os.replace(tmp, QUOTA_STATE)


KEYS = _resolve_keys()


def _pick_key() -> tuple:
    """First key whose quota has reset since it was marked exhausted; ("", "") if none left."""
    now = datetime.now(IST)
    dead = set()
    for fp, ts in _load_quota_state().items():
        try:
            if now < next_quota_reset(datetime.fromisoformat(ts)):
                dead.add(fp)
        except ValueError:
            continue
    pool = KEYS[int(PIN_SLOT):int(PIN_SLOT) + 1] if PIN_SLOT else KEYS  # sabitli isci baska isci anahtarina gecmez
    for url, key in pool:
        if _fp(key) not in dead:
            return url, key
    return "", ""


BASE_URL, API_KEY = _pick_key()
MODEL_LIST = [m.strip() for m in (os.getenv("MODEL_NAMES") or os.getenv("ALIBABA_MODEL_NAMES") or "").split(",") if m.strip()]
PROXY_POOL = [p.strip() for p in (os.getenv("PROXY_POOL") or os.getenv("PROXY_SERVERS") or "").split(",") if p.strip()]
PROXY_SERVER = PROXY_POOL[0] if PROXY_POOL else os.getenv("PROXY_SERVER", "").strip()
ALIBABA_URL = (os.getenv("ALIBABA_LLM_BASE_URL") or "").strip().rstrip("/")
ACCEPT_TERMS = os.getenv("ACCEPT_GATEWAY_TERMS", "0" if BASE_URL and BASE_URL == ALIBABA_URL else "1") == "1"

SYSTEM_PROMPT = """You are an autonomous web browser agent controlling a real Chromium browser via Playwright.

You will receive the FULL HTML of the current page (possibly several iframes) and a TASK.
Your job is to decide the SINGLE next action that moves the task forward, and return it as JSON.

TASK TYPE: Hotel availability search.
- Find the booking/reservation engine, enter the exact check-in / check-out dates and guest occupancy, and submit the availability search.
- Success means you can SEE room names and prices for the exact task dates.
- NEVER enter personal data, NEVER log in, NEVER confirm a booking, NEVER pay. Reject cookies when possible.

JSON OUTPUT (only this object, no prose, no markdown fences):
{
  "action": {
    "type": "click | fill | select | hover | press_key | wait | goto | scroll | finish | stop",
    "frame_index": 0,
    "selector": "valid CSS selector that exists in the HTML",
    "value": "",
    "reasoning": "one short sentence"
  },
  "evidence": "observable fact from the HTML that justifies this action",
  "done": false,
  "result": {
    "outcome": "available | unavailable | blocked | unknown",
    "room": "",
    "price_quote": "",
    "availability_quote": "",
    "search_quote": ""
  }
}

ACTION RULES:
- click, fill, select, hover, press_key REQUIRE "selector". Use a CSS selector you actually saw in the HTML (id, class, name, aria-label, text via :has-text()).
- "frame_index" selects which iframe to act in (0 = main page, use the FRAME index shown in the input).
- fill / select use "value" (the text to type, or the option value/label). For dates use the format the site expects.
- press_key uses "value" as a key name (e.g. "Enter", "Escape").
- wait uses "value" as milliseconds.
- goto uses "value" as a full URL.
- scroll uses "value" as pixels (positive = down, negative = up). Omit to scroll 800px.
- finish: set "done": true and fill "result" ONLY when room + price + matching dates are visible.
- stop: set "done": true when truly blocked (CAPTCHA, login wall, payment form) or task is impossible.

STRATEGY:
- If a cookie/consent dialog covers the page, close/reject it first.
- If the booking widget is closed, click the element that opens it (e.g. "Book your stay", "Check availability").
- Calendar widgets: open the date field, then navigate months and click the exact days.
- Guest pickers: open them and set adults/rooms to the task values.
- Prefer the primary call-to-action button over footer links.
- If the previous action produced no visible change, choose a different element.
- Use only selectors present in the HTML you were given. Never invent URLs or code.

Return exactly one JSON object. Reasoning must be brief."""


# --------------------------------------------------------------------------- #
# HAI Technical Auditor (Academic Blueprint Specification)
# --------------------------------------------------------------------------- #
class HAIAuditor:
    def __init__(self, url, html, raw_html=None):
        self.url = url
        self.html = html
        self.soup = BeautifulSoup(html, "html.parser")
        # clean_html() strips every <script>, JSON-LD included, so schema detection needs the raw page.
        self.raw_soup = BeautifulSoup(raw_html, "html.parser") if raw_html else self.soup
        self.schema_from_raw = bool(raw_html)
        self.text = self.soup.get_text(separator=" ", strip=True)

    def audit_dimension_a(self) -> dict:
        # DOM Depth
        depth = 0
        for tag in self.soup.find_all():
            curr_depth = 0
            parent = tag.parent
            while parent:
                curr_depth += 1
                parent = parent.parent
            depth = max(depth, curr_depth)
        
        depth_score = 10 if depth <= 12 else max(0, 10 - (depth - 12) // 3)
        if depth > 42: depth_score = 0
        
        # Schema Validation
        schema_score = 0
        scripts = self.raw_soup.find_all("script", type="application/ld+json")
        for s in scripts:
            content = s.string or s.get_text() or ""
            if re.search(r'"@type"\s*:\s*"(Hotel|LodgingBusiness|LodgingReservation)"', content):
                schema_score = 10
                break
        if schema_score == 0:
            if self.soup.find(["div", "span"], attrs={"itemtype": True}):
                schema_score = 4
        
        # Protocols (Simple approximation via URL patterns here or simulation)
        protocol_score = 0  # no network probe implemented; reported via proto_probed=False

        return {"score": depth_score + schema_score + protocol_score,
                "details": {"dom_depth": depth, "depth_pts": depth_score, "schema_pts": schema_score, "proto_pts": protocol_score, "proto_probed": False, "schema_from_raw": self.schema_from_raw}}

    def audit_dimension_b(self) -> dict:
        # Fact density
        fact_patterns = r"(\d+(\.\d+)?\s*(?:sqm|m²|km|miles|meters|€|\$|£|percent|%)|[\d,.]+')"
        facts = len(re.findall(fact_patterns, self.text))
        total_tokens = len(self.text.split()) or 1
        noise_score = min(15, (facts / total_tokens) * 100) # Normalized approx
        
        # Fee Transparency
        fee_keywords = ["cancellation fee", "tax", "resort fee", "VAT", "local levy", "non-refundable"]
        policy_pts = 10 if any(k.lower() in self.text.lower() for k in fee_keywords) else 0
        
        return {"score": noise_score + policy_pts, 
                "details": {"fact_density": f"{facts}/{total_tokens}", "noise_pts": round(noise_score, 2), "policy_pts": policy_pts}}

    def audit_dimension_c(self) -> dict:
        inputs = self.soup.find_all("input")
        if not inputs: return {"score": 0, "details": "No inputs found"}
        
        bindings = 0
        for i in inputs:
            if i.get("aria-label") or i.get("aria-labelledby") or self.soup.find("label", attrs={"for": i.get("id")}):
                bindings += 1
        binding_score = (bindings / len(inputs)) * 15
        
        interface_pts = 10 if self.soup.find("input", {"type": "date"}) else 0
        # Penalty for heavy JS containers (Approximate by looking for deeply nested divs around input)
        if any(len(i.find_parents()) > 15 for i in inputs):
            interface_pts -= 7
            
        return {"score": binding_score + interface_pts, 
                "details": {"aria_bindings": f"{bindings}/{len(inputs)}", "binding_pts": round(binding_score, 2), "interface_pts": interface_pts}}

    def audit_dimension_d(self, waf_blocked=False) -> dict:
        waf_pts = 0 if waf_blocked else 10
        
        # Compute burden (Ratio Original HTML / Cleaned Text)
        orig_size = len(self.html)
        markdown_approx_size = len(self.text) or 1
        ratio = orig_size / markdown_approx_size
        burden_pts = 10 if ratio <= 3 else (0 if ratio > 25 else 5)
        
        return {"score": waf_pts + burden_pts, 
                "details": {"payload_ratio": round(ratio, 2), "burden_pts": burden_pts, "waf_pts": waf_pts}}

    def full_audit(self, waf_blocked=False) -> dict:
        if waf_blocked:
            return {"total_score": 0, "dimensions": {"A": 0, "B": 0, "C": 0, "D": 0}, "status": "BLOCKED"}
        
        a = self.audit_dimension_a()
        b = self.audit_dimension_b()
        c = self.audit_dimension_c()
        d = self.audit_dimension_d(waf_blocked)
        
        total = a["score"] + b["score"] + c["score"] + d["score"]
        return {
            "total_score": round(total, 2),
            "dimensions": {
                "A_Structural": a,
                "B_Contextual": b,
                "C_Executable": c,
                "D_Network": d
            }
        }
class GatewayError(RuntimeError):
    pass


_CONTEXT_RE = re.compile(r"context|too long|maximum|tavan|modelin", re.I)


class QuotaExhausted(GatewayError):
    """Every configured key hit its daily token limit."""


def _is_daily_quota(exc: Exception) -> bool:
    s = str(exc).lower()
    return "http 429" in s and any(m in s for m in ("daily", "günlük", "gunluk"))


def _failover(reason: str) -> bool:
    """Mark the active key exhausted for today and switch to the next one. False if none left."""
    global BASE_URL, API_KEY
    _mark_exhausted(API_KEY)
    old = _fp(API_KEY)
    BASE_URL, API_KEY = _pick_key()
    if not API_KEY:
        return False
    print(f"  [quota] key {old} exhausted ({reason[:80]}); switched to key {_fp(API_KEY)}", flush=True)
    return True


_TERMS_DONE = set()


def _headers() -> dict:
    return {
        "X-API-Key": API_KEY,
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }


def _get_json(path: str) -> dict:
    req = urllib.request.Request(BASE_URL + path, headers=_headers(), method="GET")
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"text": raw}


def ensure_terms() -> None:
    """Accept the Evren gateway terms once per key. Harmless on a plain OpenAI endpoint."""
    done_id = _fp(API_KEY)
    if not ACCEPT_TERMS or done_id in _TERMS_DONE:
        return
    try:
        status = _get_json("/terms/status")
        version = status.get("current_version")
        if not isinstance(version, int):
            _TERMS_DONE.add(done_id)
            return
        if status.get("accepted") is True or status.get("accepted_version") == version:
            print(f"[terms] v{version} already accepted", flush=True)
            _TERMS_DONE.add(done_id)
            return
        body = json.dumps({"version": version}).encode()
        req = urllib.request.Request(BASE_URL + "/terms/accept", data=body, headers=_headers(), method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            resp.read()
        print(f"[terms] accepted v{version}", flush=True)
        _TERMS_DONE.add(done_id)
    except Exception as exc:  # not an Evren gateway or already fine
        print(f"[terms] skipped ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
        _TERMS_DONE.add(done_id)


def chat(model: str, user_prompt: str, max_tokens: int = 8192, deadline_s: float = 600.0,
         retries: int = 5, backoff_s: float = 20.0) -> dict:  # 5: glm-5.3 often answers 503 "model dolu"
    """Streaming Chat Completions. Daily-quota 429 -> next key (same call); 429/503 capacity -> backoff retry.
    Claude models go to the Claude Code CLI instead (subscription, no API key)."""
    if is_claude_model(model):
        return _chat_claude(model, user_prompt, max_tokens, deadline_s, retries, backoff_s)
    if is_codex_model(model):
        return _codex_once(model, user_prompt, max_tokens, deadline_s)
    last_exc = None
    attempt = 0
    while attempt < retries:
        attempt += 1
        try:
            return _chat_once(model, user_prompt, max_tokens, deadline_s)
        except GatewayError as exc:
            last_exc = exc
            if _is_daily_quota(exc):
                if not _failover(str(exc)):
                    raise QuotaExhausted(str(exc)) from exc
                attempt -= 1  # a key switch is not a retry
                continue
            transient = any(code in str(exc) for code in ("HTTP 429", "HTTP 503", "HTTP 502", "capacity",
                                                          "connection error"))
            if not transient or attempt >= retries:
                raise
            wait = backoff_s * attempt
            print(f"  [gateway busy] {str(exc)[:100]} — retry {attempt}/{retries - 1} in {wait:.0f}s",
                  flush=True)
            time.sleep(wait)
    raise last_exc


def _chat_once(model: str, user_prompt: str, max_tokens: int, deadline_s: float) -> dict:
    """One streaming Chat Completions call. Returns content, reasoning, usage."""
    ensure_terms()
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": max_tokens,
    }
    req = urllib.request.Request(
        BASE_URL + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers=_headers(),
        method="POST",
    )
    started = time.time()
    content, reasoning, usage, finish_reason = [], [], {}, None
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            for raw in resp:
                if time.time() - started > deadline_s:
                    raise GatewayError(f"call exceeded {deadline_s:.0f}s")
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                finish_reason = choices[0].get("finish_reason") or finish_reason
                delta = choices[0].get("delta") or {}
                r = delta.get("reasoning") or delta.get("reasoning_content")
                if r:
                    reasoning.append(r)
                if delta.get("content"):
                    content.append(delta["content"])
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise GatewayError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise GatewayError(f"connection error: {exc.reason}") from exc
    except (OSError, http.client.HTTPException) as exc:  # mid-stream read timeout / reset / truncation
        raise GatewayError(f"connection error: {type(exc).__name__}: {exc}") from exc

    return {
        "content": "".join(content),
        "reasoning": "".join(reasoning),
        "usage": usage,
        "finish_reason": finish_reason,
        "latency_ms": int((time.time() - started) * 1000),
    }


# --------------------------------------------------------------------------- #
# Claude backend: Claude Code CLI (`claude -p`) on the user's Claude subscription
# --------------------------------------------------------------------------- #
CLAUDE_ALIASES = {"haiku": "claude-haiku-5-5", "opus": "claude-opus-5-5"}
CLAUDE_EFFORTS = ("low", "medium")
CLAUDE_DEFAULT_EFFORT = "low"  # Haiku 5.5 / Opus 5.5: thinking cannot be switched off, effort is the control
CLAUDE_LIMIT_MARK = "claude-cli usage limit"  # run_multimodel_parallel.py reads the reset time after this
CLAUDE_INFRA_MARK = "claude-cli infra"  # login / CLI problems: not a model x site result, rerun later
# "You've hit your 5-hour limit", "...session limit", "...weekly limit", "...Opus limit" (+ "· resets <time>")
_CLAUDE_LIMIT_RE = re.compile(r"hit your [\w\s.-]{0,40}limit|usage limit|limit reached|out of extra usage|"
                              r"limit\W{0,5}resets\b", re.I)
_CLAUDE_CONTEXT_RE = re.compile(r"prompt is too long|context (window|length)|too many tokens|1M context", re.I)
_CLAUDE_TRANSIENT_RE = re.compile(r"overloaded|\b529\b|server_error|temporarily limiting|rate_limit|\(429\)|"
                                  r"ECONNRESET|ETIMEDOUT|socket hang up|network|api_error|internal server", re.I)
_CLAUDE_AUTH_RE = re.compile(r"not logged in|please run /login|authentication|oauth|invalid api key|"
                             r"credential|billing_error|account_on_hold|model_not_found|/login", re.I)
_CLAUDE_STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
                     "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_CLAUDE = {}  # bin, workdir, system prompt file (set once per process)


def split_claude_model(name: str) -> tuple:
    """'opus@high' -> ('claude-opus-5-5', 'high'); 'claude-haiku-5-5' -> ('claude-haiku-5-5', default effort)."""
    base, _, effort = name.strip().partition("@")
    mid = CLAUDE_ALIASES.get(base.strip().lower(), base.strip())
    effort = (effort.strip().lower() or CLAUDE_DEFAULT_EFFORT)
    if effort not in CLAUDE_EFFORTS:
        raise ValueError(f"unknown effort '{effort}' (choose: {', '.join(CLAUDE_EFFORTS)})")
    return mid, effort


def is_claude_model(name: str) -> bool:
    return split_claude_model(name)[0].lower().startswith("claude-")


def is_codex_model(name: str) -> bool:
    return name.partition("@")[0] == "gpt-5.6-luna"


def _codex_once(model, user_prompt, max_tokens, deadline_s):
    mid, effort = split_claude_model(model)
    exe = shutil.which("codex")
    if not exe:
        raise GatewayError("codex-cli infra: codex executable missing")
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hai_codex_") as work:
        instructions = Path(work, "instructions.txt")
        instructions.write_text(SYSTEM_PROMPT, encoding="utf-8")
        cmd = [exe, "exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
               "--sandbox", "read-only", "--json", "-m", mid,
               "-c", f"model_reasoning_effort={effort}", "-c", "web_search=disabled",
               "-c", f"model_instructions_file={json.dumps(instructions.as_posix(), ensure_ascii=False)}"]
        for feature in ("shell_tool", "unified_exec", "multi_agent", "plugins", "image_generation",
                        "view_image", "skill_search"):
            cmd.extend(["--disable", feature])
        cmd.extend(["--enable", "skip_host_skill_discovery", "-"])
        try:
            proc = subprocess.run(cmd, input=user_prompt, cwd=work, env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=deadline_s)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GatewayError(f"codex-cli infra: {exc}") from exc
    content = None
    usage = None
    error = ""
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "turn.failed":
            error = event.get("error", {}).get("message", "")
        elif kind == "turn.completed":
            usage = event.get("usage")
        elif kind in ("item.started", "item.completed"):
            item = event["item"]
            if item["type"] == "agent_message":
                content = item.get("text")
            elif item["type"] not in ("reasoning", "error"):
                raise GatewayError(f"codex-cli infra: unexpected item {item['type']}")
    if proc.returncode or usage is None or content is None:
        msg = error or proc.stderr.strip()[-400:] or "missing completion"
        if re.search(r"usage_limit_reached|usage limit|insufficient_quota", msg, re.I):
            raise QuotaExhausted(f"codex-cli quota: {msg}")
        if re.search(r"context_length_exceeded|context window|context length", msg, re.I):
            raise GatewayError("HTTP 400: context too long (codex-cli)")
        raise GatewayError(f"codex-cli infra: {msg}")
    inp, out = usage["input_tokens"], usage["output_tokens"]
    if out > max_tokens:
        raise GatewayError(f"codex-cli output exceeds completion budget ({out} > {max_tokens})")
    return {"content": content, "reasoning": "", "model_id": mid, "effort": effort,
            "backend": "codex-cli", "finish_reason": "stop",
            "usage": {"prompt_tokens": inp, "completion_tokens": out,
                      "total_tokens": inp + out, "codex_usage": usage},
            "latency_ms": round((time.monotonic() - started) * 1000)}


def _key_label(model: str) -> str:
    if is_codex_model(model):
        return "codex-subscription"
    if is_claude_model(model):
        return "claude-subscription"
    return _fp(API_KEY) if API_KEY else ""


def codex_selftest(model):
    prompt = ('TASK: Find hotel availability. Current HTML: '
              '<button id="book">Check availability</button>')
    reply = _codex_once(model, prompt, 8192, 180)
    decision = parse_decision(reply["content"], model)
    if not (decision.get("action") or {}).get("type"):
        raise GatewayError("codex-cli infra: preflight returned no action")
    print(f"Codex on kontrolu basarili: {model}", flush=True)


def _claude_setup() -> dict:
    if not _CLAUDE:
        exe = (os.getenv("HAI_CLAUDE_BIN") or "").strip() or shutil.which("claude")  # HAI_CLAUDE_BIN: testler
        if not exe:
            raise GatewayError(f"{CLAUDE_INFRA_MARK}: 'claude' command not found on PATH (install Claude Code CLI)")
        # empty working dir: no project CLAUDE.md / .claude settings / .mcp.json from hotel_agent leak in
        work = Path(tempfile.mkdtemp(prefix="hai_claude_"))
        sp = work / "system_prompt.txt"
        sp.write_text(SYSTEM_PROMPT, encoding="utf-8")
        _CLAUDE.update(bin=exe, workdir=work, system_prompt=sp)
    return _CLAUDE


def _claude_env(max_tokens: int) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _CLAUDE_STRIP_ENV}  # never bill an API key
    env.update({
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",       # no user/project CLAUDE.md in the prompt
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_tokens),  # same output cap as the API models
        # each step's prompt (page HTML) differs and history precedes HTML, so the 1h cache was written
        # every step but almost never read (Haiku run: 105.8M written vs 1.26M read). Prompt unchanged.
        "DISABLE_PROMPT_CACHING": "1",
    })
    return env


def _kill_tree(proc) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


def _claude_once(model: str, user_prompt: str, max_tokens: int, deadline_s: float) -> dict:
    """One `claude -p` call: SYSTEM_PROMPT replaces Claude Code's own prompt, every tool removed, one answer."""
    c = _claude_setup()
    mid, effort = split_claude_model(model)
    cmd = [c["bin"], "-p", "--model", mid, "--effort", effort, "--output-format", "json",
           "--system-prompt-file", str(c["system_prompt"]), "--disallowedTools", "*",
           "--strict-mcp-config", "--no-session-persistence",
           # user settings (~/.claude/settings.json: language, outputStyle, hooks...) must not reach the model;
           # cwd is an empty temp dir, so "project" loads nothing either. Pilot 2026-11-26: a user-level
           # language setting made Haiku answer (and translate page quotes) in Turkish.
           "--setting-sources", "project"]
    started = time.time()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(c["workdir"]), env=_claude_env(max_tokens))
    try:
        out_b, err_b = proc.communicate(user_prompt.encode("utf-8"), timeout=deadline_s)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        proc.communicate()
        raise GatewayError(f"call exceeded {deadline_s:.0f}s")
    out = out_b.decode("utf-8", "replace").strip()
    err = err_b.decode("utf-8", "replace").strip()
    data = None
    for line in reversed(out.splitlines() or [""]):  # the result object is the last JSON line
        try:
            cand = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(cand, dict):
            data = cand
            break
    if data is None:
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            data = None
    text = ""
    if isinstance(data, dict):
        text = str(data.get("result") or data.get("error") or data.get("errors") or "")
    failed = data is None or data.get("is_error") or data.get("subtype") not in (None, "success")
    if failed:
        msg = " | ".join(x for x in (text, err, out if data is None else "") if x)[:600] or f"exit {proc.returncode}"
        if _CLAUDE_LIMIT_RE.search(msg):
            raise QuotaExhausted(f"{CLAUDE_LIMIT_MARK}: {msg}")
        if _CLAUDE_CONTEXT_RE.search(msg):
            raise GatewayError(f"HTTP 400: context too long (claude-cli): {msg}")
        if _CLAUDE_TRANSIENT_RE.search(msg):
            raise GatewayError(f"HTTP 503: claude-cli transient: {msg}")
        if _CLAUDE_AUTH_RE.search(msg) or data is None:
            raise GatewayError(f"{CLAUDE_INFRA_MARK}: {msg}")
        raise GatewayError(f"claude-cli error: {msg}")
    u = data.get("usage") or {}
    inp = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    outp = int(u.get("output_tokens") or 0)
    model_usage = data.get("modelUsage") or {}
    return {
        "content": text,
        "reasoning": "",  # Claude Code does not return thinking text in -p json output
        "usage": {"prompt_tokens": inp, "completion_tokens": outp, "total_tokens": inp + outp, "claude_usage": u},
        "finish_reason": data.get("stop_reason") or data.get("subtype"),
        "latency_ms": int((time.time() - started) * 1000),
        "backend": "claude-cli",
        "model_id": mid,
        "effort": effort,
        "served_models": sorted(model_usage),
        "cost_usd_estimate": data.get("total_cost_usd"),  # Claude Code's client-side estimate; subscription is not billed per token
    }


def _chat_claude(model: str, user_prompt: str, max_tokens: int, deadline_s: float,
                 retries: int, backoff_s: float) -> dict:
    for attempt in range(1, retries + 1):
        try:
            return _claude_once(model, user_prompt, max_tokens, deadline_s)
        except QuotaExhausted:
            raise
        except GatewayError as exc:
            if "HTTP 503" not in str(exc) or attempt >= retries:
                raise
            wait = backoff_s * attempt
            print(f"  [claude busy] {str(exc)[:100]} — retry {attempt}/{retries - 1} in {wait:.0f}s", flush=True)
            time.sleep(wait)


def claude_selftest(model: str) -> None:
    """Preflight used by run_multimodel_parallel.py: one tiny call with the real flags. Prints JSON, exit 0 if usable."""
    try:
        r = _claude_once(model, 'Reply with exactly this JSON and nothing else: {"ok": true}', 256, 180)
        print(json.dumps({"ok": True, "model_id": r["model_id"], "effort": r["effort"],
                          "served_models": r["served_models"], "tokens": r["usage"]["total_tokens"],
                          "reply": r["content"][:80]}))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:400]}"}))
        raise SystemExit(1)


# --------------------------------------------------------------------------- #
# HTML helpers
# --------------------------------------------------------------------------- #
def clean_html(html: str) -> str:
    """Remove non-actionable bulk (scripts/styles/svg/base64) but keep full DOM."""
    html = re.sub(r"<script\b[^>]*>.*?</script>", "<!--script-->", html, flags=re.S | re.I)
    html = re.sub(r"<style\b[^>]*>.*?</style>", "<!--style-->", html, flags=re.S | re.I)
    html = re.sub(r"<svg\b[^>]*>.*?</svg>", "<svg/>", html, flags=re.S | re.I)
    html = re.sub(r"data:[^\"')]{0,80};base64,[A-Za-z0-9+/=\s]+", "data:base64,...", html)
    html = re.sub(r"<!--(?!script|style).*?-->", "", html, flags=re.S)
    html = re.sub(r"[ \t]+\n", "\n", html)
    html = re.sub(r"\n{2,}", "\n", html)
    return html


# Claude Haiku format slip: closes a string, then writes a stray '","' before '}' ->  ...popin.","},"evidence":...
# (20 of Haiku's 22 bad-JSON steps; never seen in the other models). Repaired only for Claude models, only when the
# reply does not parse as is, and only if the repaired text then parses.
_CLAUDE_STRAY_COMMA_RE = re.compile(r'(?<!\\)",\s*"\}')


def parse_decision(text: str, model: str = "") -> dict:
    """Parse the model's JSON reply. Sets obj['_json_repaired'] = True when the Claude repair was needed."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    repaired = False
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        fixed = _CLAUDE_STRAY_COMMA_RE.sub('"}', text) if model and is_claude_model(model) else text
        if fixed == text:
            raise
        obj = json.loads(fixed)  # still invalid -> the repair's error is raised and the step stays a bad-JSON step
        repaired = True
    action = obj.get("action")
    if not isinstance(action, dict) or not action.get("type"):
        raise ValueError("missing action.type")
    if repaired:
        obj["_json_repaired"] = True
    return obj


# --------------------------------------------------------------------------- #
# Playwright execution
# --------------------------------------------------------------------------- #
async def apply_stealth(page) -> None:
    try:
        res = stealth(page)
        if asyncio.iscoroutine(res):
            await res
    except Exception as exc:
        print(f"  [stealth skipped] {type(exc).__name__}: {str(exc)[:120]}", flush=True)


async def snapshot(page) -> dict:
    frames = []
    for i, frame in enumerate(page.frames[:10]):
        try:
            html = await frame.content()
        except Exception as exc:
            html = f"<!-- frame error: {type(exc).__name__} -->"
        frames.append({"index": i, "url": frame.url, "html": clean_html(html), "raw": html if i == 0 else ""})
    return {"url": page.url, "title": await page.title(), "frames": frames}


async def capture_evidence(page, out_dir: Path, result: dict) -> dict:
    """Final-state screenshots for blind human verification. Best effort: never fails the run.
    Outlines the element showing the claimed price (else room name) in red before capturing."""
    ev = {"captured_at": datetime.now().isoformat(timespec="seconds"), "final_url": "",
          "highlight_text": "", "viewport": "", "fullpage": "", "errors": []}
    try:
        ev["final_url"] = page.url
    except Exception:
        pass
    for field in ("price_quote", "room"):
        needle = " ".join(str((result or {}).get(field) or "").split())[:60]
        if len(needle) < 3:
            continue
        for frame in page.frames[:10]:
            try:
                loc = frame.get_by_text(needle, exact=False).first
                if await loc.count():
                    await loc.scroll_into_view_if_needed(timeout=3000)
                    await loc.evaluate("e => { e.style.outline = '4px solid red'; e.style.outlineOffset = '2px'; }")
                    ev["highlight_text"] = needle
                    break
            except Exception:
                continue
        if ev["highlight_text"]:
            break
    for name, full in (("viewport", False), ("fullpage", True)):
        path = out_dir / f"evidence_{name}.png"
        try:
            await page.screenshot(path=str(path), full_page=full, timeout=20000)
            ev[name] = path.name
        except Exception as exc:
            ev["errors"].append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
    return ev


def build_user_prompt(task: dict, snap: dict, history: list) -> str:
    parts = [
        "TASK:\n" + json.dumps(task, ensure_ascii=False),
        "\nCURRENT URL: " + snap["url"],
        "\nPAGE TITLE: " + (snap["title"] or ""),
        "\nRECENT HISTORY (newest last):\n" + json.dumps(history[-8:], ensure_ascii=False, indent=1),
        "\nPAGE FRAMES:",
    ]
    for f in snap["frames"]:
        parts.append(f"\n===== FRAME {f['index']} | url={f['url']} =====\n{f['html']}")
    parts.append("\nReturn the next action as one JSON object only.")
    return "\n".join(parts)


async def execute_action(page, action: dict, timeout_ms: int) -> dict:
    kind = (action.get("type") or "").lower()
    selector = (action.get("selector") or "").strip()
    value = action.get("value", "")
    frame_index = int(action.get("frame_index") or 0)
    frames = page.frames[:10]  # same frame list snapshot() showed the LLM
    frame = frames[frame_index] if 0 <= frame_index < len(frames) else None

    before_pages = list(page.context.pages)
    before_url = page.url
    before_len = await page.evaluate("document.body ? document.body.innerText.length : 0")

    if kind == "wait":
        await page.wait_for_timeout(int(value or 1500))
    elif kind == "goto":
        await page.goto(str(value), wait_until="domcontentloaded", timeout=timeout_ms)
    elif kind == "scroll":
        await page.mouse.wheel(0, int(value or 800))
    elif kind in ("click", "hover", "fill", "select", "press_key"):
        if not selector:
            raise ValueError(f"{kind} requires a selector")
        if frame is None:
            raise ValueError(f"frame_index {frame_index} out of range (0-{len(frames) - 1})")
        loc = frame.locator(selector).first
        if kind == "click":
            await loc.click(timeout=timeout_ms)
        elif kind == "hover":
            await loc.hover(timeout=timeout_ms)
        elif kind == "fill":
            await loc.fill(str(value), timeout=timeout_ms)
        elif kind == "press_key":
            await loc.press(str(value or "Enter"), timeout=timeout_ms)
        elif kind == "select":
            try:
                await loc.select_option(value=str(value), timeout=timeout_ms)
            except Exception:
                await loc.select_option(label=str(value), timeout=timeout_ms)
    else:
        raise ValueError(f"unsupported action type: {kind}")

    await page.wait_for_timeout(1200)
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except Exception:
        pass

    new_pages = [p for p in page.context.pages if p not in before_pages and not p.is_closed()]
    switched = False
    if new_pages:
        page = new_pages[-1]
        switched = True

    after_len = await page.evaluate("document.body ? document.body.innerText.length : 0")
    return {
        "status": "ok",
        "new_url": page.url,
        "url_changed": page.url != before_url,
        "text_changed": after_len != before_len,
        "opened_new_tab": switched,
    }, page


async def run_single(page, url: str, task: dict, model: str, out_dir: Path, args, initial_state=None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    
    # Resume state
    history = initial_state.get("history", []) if initial_state else []
    total_tokens = initial_state.get("total_tokens", 0) if initial_state else 0
    result = initial_state.get("result", {"outcome": "unknown"}) if initial_state else {"outcome": "unknown"}
    status = initial_state.get("status", "ERR_MAX_STEPS") if initial_state else "ERR_MAX_STEPS"
    if status == "ERR_LLM_JSON":  # older periodic saves: bad JSON used to stick as the run status
        status = "ERR_MAX_STEPS"
    json_repairs = initial_state.get("json_repairs", 0) if initial_state else 0
    hai_metrics = initial_state.get("hai_metrics") if initial_state else None
    start_step = len(history) + 1
    
    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] {model} -> {url} {'(resuming)' if initial_state else ''}", flush=True)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=args.nav_timeout)
        await page.wait_for_timeout(2000)
    except Exception as exc:
        rec = {"model": model, "url": url, "status": "ERR_NAVIGATION",
                "error": f"{type(exc).__name__}: {str(exc)[:200]}", "steps": 0,
                "result": result, "latency_ms": int((time.time() - started) * 1000),
                "task": task, "total_tokens": 0, "final_url": "", "hai_metrics": None,
                "evidence": None, "api_key_fp": _key_label(model), "complete": True}
        (out_dir / "result.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        return rec

    for step in range(start_step, args.max_steps + 1):
        try:
            snap = await snapshot(page)
        except Exception as exc:
            status = "ERR_SNAPSHOT"
            history.append({"step": step, "error": f"snapshot: {type(exc).__name__}: {str(exc)[:300]}"})
            print(f"  [snapshot error] {str(exc)[:160]}", flush=True)
            break
        
        surface = (snap["title"] or "") + " " + " ".join(f["html"][:400] for f in snap["frames"])
        waf_hit = bool(re.search(r"verify you are human|checking your browser|attention required|access denied", surface, re.I))

        if step == 1:
            auditor = HAIAuditor(url, snap["frames"][0]["html"], raw_html=snap["frames"][0].get("raw"))
            hai_metrics = auditor.full_audit(waf_blocked=waf_hit)
            
        if args.html_max_chars and len(snap["frames"][0]["html"]) > args.html_max_chars:
            snap["frames"][0]["html"] = snap["frames"][0]["html"][:args.html_max_chars] + "\n<!-- truncated -->"

        (out_dir / f"step_{step:03d}.html").write_text(
            "\n\n".join(f"<!-- FRAME {f['index']} {f['url']} -->\n{f['html']}" for f in snap["frames"]),
            encoding="utf-8")
        try:
            await page.screenshot(path=str(out_dir / f"step_{step:03d}.png"), timeout=5000)
        except Exception:
            pass

        if waf_hit:
            status = "ERR_WAF_CHALLENGE"
            result = {"outcome": "blocked"}
            hai_metrics = {"total_score": 0, "dimensions": {"A": 0, "B": 0, "C": 0, "D": 0}, "status": "BLOCKED"}
            break

        if args.run_deadline and time.time() - started > args.run_deadline:
            # wall-clock budget per run (same for every model): slow models fail here instead of being killed
            status = "ERR_TIMEOUT"
            history.append({"step": step, "error": f"run budget {args.run_deadline:.0f}s exceeded"})
            print(f"  [timeout] run budget {args.run_deadline:.0f}s exceeded", flush=True)
            break

        prompt = build_user_prompt(task, snap, history)
        try:
            reply = await asyncio.to_thread(chat, model, prompt, args.max_completion_tokens, args.call_deadline)
            usage = reply.get("usage") or {}
            total_tokens += usage.get("total_tokens", 0)
        except Exception as exc:
            # ERR_CONTEXT: page too large for this model's window (model x site property, not a gateway glitch)
            status = ("ERR_QUOTA" if isinstance(exc, QuotaExhausted)
                      else "ERR_CONTEXT" if "HTTP 400" in str(exc) and _CONTEXT_RE.search(str(exc))
                      else "ERR_LLM_CALL")
            history.append({"step": step, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
            print(f"  [llm error] {str(exc)[:200]}", flush=True)
            break

        (out_dir / f"step_{step:03d}.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2), encoding="utf-8")

        try:
            decision = parse_decision(reply["content"], model)
        except Exception as exc:
            # The step is lost, the run goes on. Not a run status: if the run then hits the step cap it is
            # ERR_MAX_STEPS like any other (before 2026-11-27 this set status = "ERR_LLM_JSON" and it stuck).
            history.append({"step": step, "error": f"invalid JSON: {exc}",
                            "raw": reply["content"][:500]})
            print(f"  [bad json] {str(exc)[:120]}", flush=True)
            continue

        if decision.pop("_json_repaired", False):
            json_repairs += 1
            reply["json_repaired"] = True
            (out_dir / f"step_{step:03d}.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2),
                                                         encoding="utf-8")
            print("  [json repaired] stray '\",\"' before '}' removed", flush=True)

        action = decision["action"]
        kind = (action.get("type") or "").lower()
        msg = f"  step {step}: {kind} {action.get('selector','')} {action.get('value','')} " f"— {action.get('reasoning','')[:80]}"
        print(msg.encode('ascii', 'replace').decode('ascii'), flush=True)

        if kind in ("finish", "stop") or decision.get("done"):
            # bazi modeller (gpt-5.6-luna) sonucu/kaniti eylem nesnesinin icine yaziyor (2026-11-28 duzeltmesi)
            result = decision.get("result") or action.get("result") or {"outcome": "unknown"}
            status = "SUCCESS" if kind == "finish" else "AGENT_STOPPED"
            history.append({"step": step, "action": action,
                            "evidence": decision.get("evidence") or action.get("evidence", "")})
            break

        try:
            outcome, page = await execute_action(page, action, args.action_timeout)
        except Exception as exc:
            outcome = {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
            print(f"  [action error] {outcome['error'][:160]}", flush=True)

        history.append({"step": step, "action": action, "evidence": decision.get("evidence", ""), "outcome": outcome})
        
        # Periodic Save
        rec = {
            "model": model, "url": url, "status": status, "steps": len(history),
            "result": result, "latency_ms": int((time.time() - started) * 1000), "task": task, "history": history,
            "final_url": page.url, "hai_metrics": hai_metrics, "total_tokens": total_tokens,
            "json_repairs": json_repairs,
        }
        (out_dir / "result.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")

    latency = int((time.time() - started) * 1000)
    evidence = await capture_evidence(page, out_dir, result) if status != "ERR_QUOTA" else None
    record = {
        "model": model, "url": url, "status": status, "steps": len(history),
        "result": result, "latency_ms": latency, "task": task, "history": history,
        "final_url": page.url,
        "hai_metrics": hai_metrics,
        "total_tokens": total_tokens,
        "json_repairs": json_repairs,
        "evidence": evidence,
        "api_key_fp": _key_label(model),
        "complete": status != "ERR_QUOTA",  # periodic saves lack this flag; run_multimodel.py reruns those
    }
    (out_dir / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  => {status} | outcome={result.get('outcome')} | {latency/1000:.0f}s", flush=True)
    return record


def make_task(args) -> dict:
    today = date.today()
    check_in = date.fromisoformat(args.check_in or (today + timedelta(days=30)).isoformat())
    check_out = date.fromisoformat(args.check_out or (check_in + timedelta(days=2)).isoformat())
    return {
        "check_in": check_in.isoformat(),
        "check_out": check_out.isoformat(),
        "adults": args.adults,
        "rooms": args.rooms,
    }


async def main():
    global CLAUDE_DEFAULT_EFFORT
    parser = argparse.ArgumentParser(description="Generic full-HTML LLM web agent")
    parser.add_argument("--urls", default="pilot_booking.txt", help="file with one URL per line")
    parser.add_argument("--url", help="single URL to run")
    parser.add_argument("--models", help="comma separated models (default: MODEL_NAMES from .env)")
    parser.add_argument("--headless", action="store_true", help="run browser headless")
    parser.add_argument("--max-steps", type=int, default=40, help="safety step cap per site (0 = unlimited)")
    parser.add_argument("--nav-timeout", type=int, default=45000, help="page load timeout ms")
    parser.add_argument("--action-timeout", type=int, default=15000, help="per-action timeout ms")
    parser.add_argument("--call-deadline", type=float, default=600.0, help="max seconds per LLM call")
    parser.add_argument("--run-deadline", type=float, default=0.0,
                        help="wall-clock budget per site run in seconds, checked before each LLM call (0 = off)")
    parser.add_argument("--max-completion-tokens", type=int, default=8192)
    parser.add_argument("--html-max-chars", type=int, default=0, help="0 = send full HTML (no limit)")
    parser.add_argument("--raw-html", action="store_true", help="do not strip script/style/svg")
    parser.add_argument("--check-in", help="YYYY-MM-DD (default +30 days)")
    parser.add_argument("--check-out", help="YYYY-MM-DD (default +2 days after check-in)")
    parser.add_argument("--adults", type=int, default=2)
    parser.add_argument("--rooms", type=int, default=1)
    parser.add_argument("--out", default="runs_generic")
    parser.add_argument("--effort", choices=CLAUDE_EFFORTS, default="low",
                        help="reasoning effort for Claude and Codex CLI models")
    args = parser.parse_args()

    CLAUDE_DEFAULT_EFFORT = args.effort

    if args.url:
        urls = [args.url.strip()]
    else:
        urls = [l.strip() for l in (ROOT / args.urls).read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    if not urls:
        raise SystemExit("No URLs given.")

    models = [m.strip() for m in (args.models or "").split(",") if m.strip()] or MODEL_LIST
    models = [f"{m}@{args.effort}" if is_codex_model(m) and "@" not in m and args.effort != "low"
              else m for m in models]
    if not models:
        raise SystemExit("No models. Set ALIBABA_MODEL_NAMES or MODEL_NAMES in .env, or pass --models.")
    subscription_only = all(is_claude_model(m) or is_codex_model(m) for m in models)
    if not subscription_only:
        if not KEYS:
            raise SystemExit("Set ALIBABA_LLM_API_KEY, EVREN_LLM_API_KEY(_1.._9), or OPENAI_API_KEY in .env")
        if not API_KEY:
            print(f"All {len(KEYS)} API keys hit the daily token limit; quota resets at 03:00 Istanbul "
                  f"({QUOTA_STATE.name}).", flush=True)
            raise SystemExit(3)

    task = make_task(args)
    run_dir = ROOT / args.out
    run_dir.mkdir(parents=True, exist_ok=True)

    print(json.dumps({
        "base_url": ", ".join(dict.fromkeys(_key_label(m) for m in models)) if subscription_only else BASE_URL,
        "models": models, "urls": urls, "task": task,
        "max_steps": args.max_steps, "html_limit": args.html_max_chars, "out": str(run_dir),
    }, ensure_ascii=False, indent=2), flush=True)

    records = []
    async with async_playwright() as pw:
        for model in models:
            for idx, url in enumerate(urls, 1):
                # Retry loop for Proxy Rotation
                success = False
                attempts = 0
                max_attempts = len(PROXY_POOL) if PROXY_POOL else 1
                
                while attempts < max_attempts and not success:
                    current_proxy = PROXY_POOL[attempts % max_attempts] if PROXY_POOL else PROXY_SERVER
                    browser = await pw.chromium.launch(
                        headless=args.headless,
                        proxy={"server": current_proxy} if current_proxy else None,
                        args=["--disable-blink-features=AutomationControlled"]
                    )
                    context = await browser.new_context(
                        viewport={"width": 1920, "height": 1080},
                        locale="en-US",
                        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                     "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"),
                    )
                    page = await context.new_page()
                    await apply_stealth(page)
                    await page.add_init_script(
                        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                        "window.chrome={runtime:{}};"
                    )
                    page.on("dialog", lambda d: asyncio.create_task(d.dismiss()))
                    
                    hotel_slug = url.split("//")[-1].replace("/", "_").replace(":", "_")
                    target_dir = run_dir / f"{model}" / hotel_slug
                    existing_res = None
                    if (target_dir / "result.json").exists():
                        with open(target_dir / "result.json", encoding="utf-8") as fh:
                            existing_res = json.load(fh)
                        print(f"  [resume] {url} resuming from step {existing_res.get('steps', 0)}", flush=True)
                    
                    try:
                        try:
                            rec = await run_single(page, url, task, model, run_dir / f"{model}" / hotel_slug, args, initial_state=existing_res)
                        except Exception as exc:
                            rec = {"model": model, "url": url, "status": "ERR_RUNTIME",
                                    "error": f"{type(exc).__name__}: {str(exc)[:200]}", "steps": 0,
                                    "result": {"outcome": "unknown"}, "latency_ms": 0,
                                    "total_tokens": 0, "final_url": ""}
                            print(f"  [run error] {rec['error']}", flush=True)
                        if rec["status"] != "ERR_WAF_CHALLENGE":
                            success = True
                        else:
                            print(f"  [!] WAF Blocked with proxy {current_proxy}. Rotating...", flush=True)
                    finally:
                        try:
                            await context.close()
                        except: pass
                        await browser.close()
                    
                    attempts += 1

                records.append(rec)
                if rec["status"] == "ERR_QUOTA":  # all keys spent: later URLs would be recorded as false failures
                    print("Quota / usage limit reached; stopping.", flush=True)
                    raise SystemExit(3)


    (run_dir / "results.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    with open(run_dir / "summary.csv", "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["model", "url", "status", "outcome", "steps", "latency_s", "tokens", "final_url"])
        for r in records:
            outcome = (r.get("result") or {}).get("outcome", "")
            writer.writerow([r["model"], r["url"], r["status"], outcome, r["steps"],
                             f"{r['latency_ms']/1000:.1f}", r.get("total_tokens", 0), r.get("final_url", "")])

    print("\n=== SUMMARY ===")
    for r in records:
        print(f"{r['status']:<18} {r['model']:<22} {r['url']}")
    print(f"\nArtifacts: {run_dir}")


if __name__ == "__main__":
    asyncio.run(main())
