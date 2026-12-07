"""Provider-agnostic LLM REST client (Gemini, Claude, OpenAI, and deterministic Mock)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

from aurum.config import AurumConfig


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: int = 20,
    max_retries: int = 2,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            last_err = RuntimeError(f"HTTP {err.code} from {url}: {body[:400]}")
            if err.code in {429, 500, 502, 503, 504} and attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise last_err from err
    assert last_err is not None
    raise last_err


def call_llm(
    cfg: AurumConfig,
    *,
    system_prompt: str,
    user_prompt: str,
    snapshot: dict[str, Any],
) -> str:
    """Invoke the configured LLM provider with temperature=0 and return raw JSON text."""
    provider = cfg.llm_provider.lower()

    if provider == "mock":
        return _mock_decision(snapshot)

    if provider == "gemini":
        if not cfg.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured in .env")
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{cfg.llm_model}:generateContent"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 300,
                "responseMimeType": "application/json",
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": cfg.gemini_api_key,
        }
        resp = _post_json(url, payload, headers)
        return resp["candidates"][0]["content"]["parts"][0]["text"]

    if provider == "claude":
        if not cfg.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not configured in .env")
        url = "https://api.anthropic.com/v1/messages"
        payload = {
            "model": cfg.llm_model,
            "max_tokens": 300,
            "temperature": 0.0,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": cfg.anthropic_api_key,
            "anthropic-version": "2023-06-01",
        }
        resp = _post_json(url, payload, headers)
        return resp["content"][0]["text"]

    if provider == "openai":
        if not cfg.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured in .env")
        url = "https://api.openai.com/v1/chat/completions"
        payload = {
            "model": cfg.llm_model,
            "temperature": 0.0,
            "max_tokens": 300,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.openai_api_key}",
        }
        resp = _post_json(url, payload, headers)
        return resp["choices"][0]["message"]["content"]

    raise ValueError(f"Unsupported LLM_PROVIDER: {cfg.llm_provider}")


def _mock_decision(snapshot: dict[str, Any]) -> str:
    """Deterministic local rule-based mock for offline testing & CI without API keys."""
    h1_trend = str(snapshot.get("h1_trend", "NEUTRAL")).upper()
    h4_trend = str(snapshot.get("h4_trend", h1_trend)).upper()
    adx_val = float(snapshot.get("adx_m15", 25.0))
    spread_pips = float(snapshot.get("spread_pips", 2.0))

    if spread_pips > 3.5:
        verdict = {
            "regime": "CHOP_AVOID",
            "allowed_direction": "PAUSE",
            "risk_multiplier": 0.0,
            "block_new_trades": True,
            "reason": f"Mock filter: spread {spread_pips:.1f} pips exceeds safe Gold limit.",
        }
    elif adx_val < 18.0:
        verdict = {
            "regime": "RANGING",
            "allowed_direction": "PAUSE",
            "risk_multiplier": 0.0,
            "block_new_trades": True,
            "reason": f"Mock filter: low directional strength (ADX {adx_val:.1f}), avoiding chop.",
        }
    elif h1_trend == "BULL" and h4_trend in {"BULL", "NEUTRAL"}:
        verdict = {
            "regime": "TRENDING_UP",
            "allowed_direction": "LONG_ONLY",
            "risk_multiplier": 1.0 if h4_trend == "BULL" else 0.75,
            "block_new_trades": False,
            "reason": f"Mock filter: H1/H4 bullish alignment with ADX {adx_val:.1f}.",
        }
    elif h1_trend == "BEAR" and h4_trend in {"BEAR", "NEUTRAL"}:
        verdict = {
            "regime": "TRENDING_DOWN",
            "allowed_direction": "SHORT_ONLY",
            "risk_multiplier": 1.0 if h4_trend == "BEAR" else 0.75,
            "block_new_trades": False,
            "reason": f"Mock filter: H1/H4 bearish alignment with ADX {adx_val:.1f}.",
        }
    else:
        verdict = {
            "regime": "CHOP_AVOID",
            "allowed_direction": "PAUSE",
            "risk_multiplier": 0.0,
            "block_new_trades": True,
            "reason": f"Mock filter: conflicting H4 ({h4_trend}) vs H1 ({h1_trend}) bias.",
        }
    return json.dumps(verdict)
