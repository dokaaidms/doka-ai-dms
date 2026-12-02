"""Free-tier multi-provider AI orchestration for the Doka Cloudflare Python Worker.

Strictly uses Doka's own free-tier keys/endpoints via Web Fetch (Pyodide):
1. Google Gemini API free tier (`GEMINI_API_KEY`, gemini-2.5-flash / gemini-2.5-flash-lite)
2. OpenRouter active `:free` models (`OPENROUTER_API_KEY`)
3. Cloudflare Workers AI (`CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_AI_API_TOKEN`)
4. Groq free tier (`GROQ_API_KEY`, qwen/qwen3.8-27b)
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

try:
    from js import Object, fetch as js_fetch
    from pyodide.ffi import to_js
except ImportError:  # pragma: no cover - local unit-test fallback
    Object = None  # type: ignore[assignment]
    js_fetch = None  # type: ignore[assignment]

    def to_js(value, **_kwargs):  # type: ignore[misc]
        return value


FREE_OPENROUTER_MODELS = (
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-super-vl:free",
)

_USAGE_COUNTERS: dict[str, dict[str, Any]] = {
    "gemini": {"calls_today": 0, "errors_today": 0, "last_used": None, "last_error": None},
    "openrouter": {"calls_today": 0, "errors_today": 0, "last_used": None, "last_error": None},
    "cloudflare": {"calls_today": 0, "errors_today": 0, "last_used": None, "last_error": None},
    "groq": {"calls_today": 0, "errors_today": 0, "last_used": None, "last_error": None},
}


def _record(provider: str, *, ok: bool, error: str | None = None) -> None:
    entry = _USAGE_COUNTERS.setdefault(
        provider,
        {"calls_today": 0, "errors_today": 0, "last_used": None, "last_error": None},
    )
    entry["calls_today"] = int(entry.get("calls_today", 0)) + 1
    entry["last_used"] = datetime.now(timezone.utc).isoformat()
    if not ok:
        entry["errors_today"] = int(entry.get("errors_today", 0)) + 1
        entry["last_error"] = (error or "request failed")[:180]
    else:
        entry["last_error"] = None


def extract_json_object(raw: str) -> dict[str, Any] | None:
    """Parse an LLM JSON reply safely, tolerating fenced markdown blocks."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
        if text.lower().startswith("json"):
            text = text[4:].lstrip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


async def _post_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    fetcher: Callable[..., Any] | None = None,
) -> tuple[int, Any]:
    active_fetch = fetcher or js_fetch
    if active_fetch is None:
        raise RuntimeError("Worker fetch API unavailable outside Pyodide runtime")
    opts = {
        "method": "POST",
        "headers": to_js(headers, dict_converter=Object.fromEntries) if Object else headers,
        "body": json.dumps(payload),
    }
    resp = await active_fetch(
        url,
        to_js(opts, dict_converter=Object.fromEntries) if Object else opts,
    )
    status = int(resp.status)
    raw = str(await resp.text())
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {"raw": raw[:300]}
    return status, data


async def call_free_ai_text(
    env_fn: Callable[[str, str], str],
    *,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 900,
    temperature: float = 0.25,
    fetcher: Callable[..., Any] | None = None,
) -> tuple[str, str]:
    """Call Doka's free-tier AI chain (Gemini -> OpenRouter -> Cloudflare AI -> Groq)."""
    errors: list[str] = []

    # 1. Google Gemini Free Tier
    gemini_key = env_fn("GEMINI_API_KEY", "").strip()
    if gemini_key:
        model = env_fn("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        try:
            st, data = await _post_json(
                url,
                headers={"Content-Type": "application/json", "User-Agent": "DokaDMS-Worker/1.0"},
                payload=payload,
                fetcher=fetcher,
            )
            if st == 200:
                candidates = data.get("candidates") if isinstance(data, dict) else None
                if isinstance(candidates, list) and candidates:
                    parts = ((candidates[0] or {}).get("content") or {}).get("parts") or []
                    text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                    if text:
                        _record("gemini", ok=True)
                        return text, f"gemini:{model}"
            err_msg = f"HTTP {st}"
            _record("gemini", ok=False, error=err_msg)
            errors.append(f"gemini:{err_msg}")
        except Exception as exc:
            _record("gemini", ok=False, error=type(exc).__name__)
            errors.append(f"gemini:{type(exc).__name__}")

    # 2. OpenRouter Active :free Models
    or_key = env_fn("OPENROUTER_API_KEY", "").strip()
    if or_key:
        raw_models = env_fn("OPENROUTER_MODELS", "").strip()
        models = [m.strip() for m in raw_models.split(",") if m.strip().endswith(":free")] if raw_models else list(FREE_OPENROUTER_MODELS)
        for model in models[:3]:
            try:
                st, data = await _post_json(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {or_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://enterprise-ai-dms.vercel.app",
                        "X-Title": "Doka AI DMS",
                        "User-Agent": "DokaDMS-Worker/1.0",
                    },
                    payload={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                    },
                    fetcher=fetcher,
                )
                if st == 200 and isinstance(data, dict):
                    choices = data.get("choices") or []
                    if choices:
                        text = str((choices[0].get("message") or {}).get("content") or "").strip()
                        if text:
                            _record("openrouter", ok=True)
                            return text, f"openrouter:{model}"
                _record("openrouter", ok=False, error=f"HTTP {st} ({model})")
                errors.append(f"openrouter:{st}")
                if st in (401, 402, 429):
                    break
            except Exception as exc:
                _record("openrouter", ok=False, error=type(exc).__name__)
                errors.append(f"openrouter:{type(exc).__name__}")

    # 3. Cloudflare Workers AI Free Tier
    cf_acct = env_fn("CLOUDFLARE_ACCOUNT_ID", "").strip()
    cf_tok = (env_fn("CLOUDFLARE_AI_API_TOKEN", "") or env_fn("CLOUDFLARE_API_KEY", "")).strip()
    if cf_acct and cf_tok:
        cf_model = env_fn("CLOUDFLARE_AI_MODEL", "@cf/meta/llama-3.1-8b-instruct").strip() or "@cf/meta/llama-3.1-8b-instruct"
        try:
            st, data = await _post_json(
                f"https://api.cloudflare.com/client/v4/accounts/{cf_acct}/ai/run/{cf_model}",
                headers={"Authorization": f"Bearer {cf_tok}", "Content-Type": "application/json"},
                payload={
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "max_tokens": max_tokens,
                },
                fetcher=fetcher,
            )
            if st == 200 and isinstance(data, dict):
                res_obj = data.get("result") or {}
                text = ""
                if isinstance(res_obj, dict):
                    text = str(res_obj.get("response") or "").strip()
                    if not text and isinstance(res_obj.get("choices"), list) and res_obj["choices"]:
                        text = str((res_obj["choices"][0].get("message") or {}).get("content") or "").strip()
                if text:
                    _record("cloudflare", ok=True)
                    return text, f"cloudflare:{cf_model}"
            _record("cloudflare", ok=False, error=f"HTTP {st}")
            errors.append(f"cloudflare:{st}")
        except Exception as exc:
            _record("cloudflare", ok=False, error=type(exc).__name__)
            errors.append(f"cloudflare:{type(exc).__name__}")

    # 4. Groq Free Tier
    groq_key = env_fn("GROQ_API_KEY", "").strip()
    if groq_key:
        groq_model = env_fn("GROQ_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
        try:
            st, data = await _post_json(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {groq_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "DokaDMS-Worker/1.0",
                },
                payload={
                    "model": groq_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                },
                fetcher=fetcher,
            )
            if st == 200 and isinstance(data, dict):
                choices = data.get("choices") or []
                if choices:
                    text = str((choices[0].get("message") or {}).get("content") or "").strip()
                    if text:
                        _record("groq", ok=True)
                        return text, f"groq:{groq_model}"
            _record("groq", ok=False, error=f"HTTP {st}")
            errors.append(f"groq:{st}")
        except Exception as exc:
            _record("groq", ok=False, error=type(exc).__name__)
            errors.append(f"groq:{type(exc).__name__}")

    raise RuntimeError("No free AI provider succeeded (" + (", ".join(errors) or "no keys configured") + ")")


def get_worker_ai_usage(env_fn: Callable[[str, str], str]) -> dict[str, Any]:
    """Build non-secret free-tier provider telemetry for `/api/ai/usage`."""
    gemini_cfg = bool(env_fn("GEMINI_API_KEY", "").strip())
    or_cfg = bool(env_fn("OPENROUTER_API_KEY", "").strip())
    cf_cfg = bool(env_fn("CLOUDFLARE_ACCOUNT_ID", "").strip() and (env_fn("CLOUDFLARE_AI_API_TOKEN", "").strip() or env_fn("CLOUDFLARE_API_KEY", "").strip()))
    groq_cfg = bool(env_fn("GROQ_API_KEY", "").strip())

    def _entry(name: str, configured: bool, model: str, purpose: str, env_var: str) -> dict[str, Any]:
        c = _USAGE_COUNTERS.get(name, {})
        errs = int(c.get("errors_today", 0))
        calls = int(c.get("calls_today", 0))
        status = "unconfigured" if not configured else ("degraded" if (errs > 0 and errs == calls) else "active")
        return {
            "configured": configured,
            "enabled": configured,
            "status": status,
            "model": model,
            "env_var": env_var,
            "purpose": purpose,
            "calls_today": calls,
            "errors_today": errs,
            "last_used": c.get("last_used"),
            "last_error": c.get("last_error"),
        }

    providers = {
        "gemini": _entry("gemini", gemini_cfg, env_fn("GEMINI_MODEL", "gemini-2.5-flash"), "Free-tier Document Q&A, Receipt OCR Parsing, AI Tagging", "GEMINI_API_KEY"),
        "openrouter": _entry("openrouter", or_cfg, env_fn("OPENROUTER_MODELS", ",".join(FREE_OPENROUTER_MODELS)), "Free `:free` fallback LLM chain", "OPENROUTER_API_KEY"),
        "cloudflare": _entry("cloudflare", cf_cfg, env_fn("CLOUDFLARE_AI_MODEL", "@cf/meta/llama-3.1-8b-instruct"), "Edge Workers AI fallback", "CLOUDFLARE_AI_API_TOKEN"),
        "groq": _entry("groq", groq_cfg, env_fn("GROQ_MODEL", "qwen/qwen3.8-27b"), "Fast inference fallback", "GROQ_API_KEY"),
    }
    active_chain = [name for name in ("gemini", "openrouter", "cloudflare", "groq") if providers[name]["configured"]]
    return {
        "project": "Doka-AI-DMS",
        "edition": "cloudflare-worker-free-tier",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "date": datetime.now(timezone.utc).date().isoformat(),
        "total_calls_today": sum(p["calls_today"] for p in providers.values()),
        "total_errors_today": sum(p["errors_today"] for p in providers.values()),
        "active_chain": active_chain,
        "providers": providers,
    }
