"""AURELIUS — Focused AI Regime Advisor with strict JSON validation, caching & audit logs."""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from aurum.aurelius.llm_client import call_llm
from aurum.aurelius.news_guard import NewsGuard
from aurum.config import AurumConfig
from aurum.storage import AuditStore


VALID_REGIMES = {"TRENDING_UP", "TRENDING_DOWN", "RANGING", "CHOP_AVOID", "EVENT_RISK_BLOCK"}
VALID_DIRECTIONS = {"LONG_ONLY", "SHORT_ONLY", "BOTH", "PAUSE"}

SYSTEM_PROMPT = """You are AURELIUS, a disciplined quantitative multi-asset regime analyst (covering Metals, Crypto, Forex, and Derivatives).
Your ONLY job is to classify the current intraday market regime for the instrument in the snapshot and filter out low-quality chop.
You NEVER suggest averaging down, widening stop-losses, or forcing mediocre trades.

Analyze the multi-timeframe market snapshot and return STRICT JSON matching this exact schema:
{
  "regime": "TRENDING_UP" | "TRENDING_DOWN" | "RANGING" | "CHOP_AVOID",
  "allowed_direction": "LONG_ONLY" | "SHORT_ONLY" | "BOTH" | "PAUSE",
  "risk_multiplier": number between 0.0 and 1.0,
  "block_new_trades": true | false,
  "reason": "1 concise sentence (max 140 chars) explaining the structural regime"
}

Decision rules:
- If volatility is dead/choppy (ADX < 18), spread is abnormal, or H1 trend directly opposes the candidate_direction -> set regime="CHOP_AVOID", allowed_direction="PAUSE", risk_multiplier=0.0, block_new_trades=true.
- If H4 and H1 are cleanly aligned bullish with healthy momentum (ADX >= 18) -> regime="TRENDING_UP", allowed_direction="LONG_ONLY", risk_multiplier=0.85 to 1.0, block_new_trades=false.
- If H4 and H1 are cleanly aligned bearish with healthy momentum (ADX >= 18) -> regime="TRENDING_DOWN", allowed_direction="SHORT_ONLY", risk_multiplier=0.85 to 1.0, block_new_trades=false.
- If H4 lags behind a strong fresh H1/M15 trend transition (ADX >= 25 and H1 matches candidate_direction) -> approve in the H1 direction at REDUCED risk (risk_multiplier=0.5, block_new_trades=false) so fresh trends are captured safely at half size.
- If H4 and H1 conflict AND ADX < 25 -> set regime="CHOP_AVOID", allowed_direction="PAUSE", risk_multiplier=0.0, block_new_trades=true.
- If `symbol_memory` is present in the snapshot, treat it as ADDITIVE institutional experience (never discard core structural rules, never scale risk above 1.0): if recent lessons flag a repeated trap pattern matching the current setup, veto (`PAUSE`) or scale risk down; if the symbol is a proven LEADER with clean alignment, maintain full confidence.
- Output ONLY valid JSON. No markdown fences, no extra commentary."""


@dataclass(frozen=True)
class RegimeVerdict:
    decision_id: int
    timestamp_utc: str
    symbol: str
    regime: str
    allowed_direction: str
    risk_multiplier: float
    block_new_trades: bool
    news_blocked: bool
    reason: str
    next_news: str | None
    cached: bool
    provider: str
    model: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"No JSON object found in LLM output: {raw_text[:200]}")
    return json.loads(cleaned[start : end + 1])


class AureliusAdvisor:
    """Combines NewsGuard + cached LLM Regime Analysis + SQLite audit logging."""

    def __init__(
        self,
        cfg: AurumConfig,
        store: AuditStore | None = None,
        news_guard: NewsGuard | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store or AuditStore(cfg.db_path)
        self.news_guard = news_guard or NewsGuard(
            enabled=cfg.news_guard_enabled,
            calendar_url=cfg.news_calendar_url,
            before_minutes=cfg.news_blackout_before_min,
            after_minutes=cfg.news_blackout_after_min,
        )
        self._cached_verdict: RegimeVerdict | None = None
        self._cached_at: datetime | None = None

    def advise(
        self,
        snapshot: dict[str, Any],
        *,
        force_refresh: bool = False,
        now_utc: datetime | None = None,
        skip_news_guard: bool = False,
    ) -> RegimeVerdict:
        now = now_utc or datetime.now(timezone.utc)
        symbol = str(snapshot.get("symbol", self.cfg.symbol))

        # 1. Deterministic Red-Folder USD News Blackout ALWAYS takes priority for USD-linked assets
        news_check = (
            self.news_guard.check(now)
            if not skip_news_guard
            else type("NC", (), {"blocked": False, "reason": "N/A (non-USD synthetic)", "next_high_impact_event": None})()
        )
        if news_check.blocked:
            decision_id = self.store.log_decision(
                symbol=symbol,
                provider="news_guard",
                model="calendar",
                regime="EVENT_RISK_BLOCK",
                allowed_direction="PAUSE",
                risk_multiplier=0.0,
                block_new_trades=True,
                news_blocked=True,
                reason=news_check.reason,
                latency_ms=0,
                snapshot=snapshot,
                raw_response="{}",
                timestamp_utc=now.isoformat(),
            )
            return RegimeVerdict(
                decision_id=decision_id,
                timestamp_utc=now.isoformat(),
                symbol=symbol,
                regime="EVENT_RISK_BLOCK",
                allowed_direction="PAUSE",
                risk_multiplier=0.0,
                block_new_trades=True,
                news_blocked=True,
                reason=news_check.reason[:180],
                next_news=news_check.next_high_impact_event,
                cached=False,
                provider="news_guard",
                model="calendar",
            )

        # 2. Return cached verdict if within cadence window (controls API cost)
        cache_ttl = timedelta(minutes=self.cfg.aurelius_cache_minutes)
        if (
            not force_refresh
            and self._cached_verdict is not None
            and self._cached_at is not None
            and self._cached_verdict.symbol == symbol
            and (now - self._cached_at) < cache_ttl
        ):
            cached = self._cached_verdict
            return RegimeVerdict(
                decision_id=cached.decision_id,
                timestamp_utc=cached.timestamp_utc,
                symbol=cached.symbol,
                regime=cached.regime,
                allowed_direction=cached.allowed_direction,
                risk_multiplier=cached.risk_multiplier,
                block_new_trades=cached.block_new_trades,
                news_blocked=False,
                reason=cached.reason,
                next_news=news_check.next_high_impact_event,
                cached=True,
                provider=cached.provider,
                model=cached.model,
            )

        # 3. Query LLM with compact, high-signal multi-timeframe snapshot
        enriched_snapshot = dict(snapshot)
        if news_check.next_high_impact_event:
            enriched_snapshot["next_usd_high_impact_news"] = news_check.next_high_impact_event

        user_prompt = (
            f"Evaluate this live {symbol} multi-timeframe snapshot and output strict JSON:\n"
            + json.dumps(enriched_snapshot, indent=2, default=str)
        )

        t0 = time.monotonic()
        try:
            raw_text = call_llm(
                self.cfg,
                system_prompt=SYSTEM_PROMPT,
                user_prompt=user_prompt,
                snapshot=enriched_snapshot,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            parsed = _extract_json_object(raw_text)
            verdict = self._sanitize_and_store(
                parsed=parsed,
                raw_text=raw_text,
                snapshot=enriched_snapshot,
                symbol=symbol,
                latency_ms=latency_ms,
                next_news=news_check.next_high_impact_event,
                now=now,
            )
            self._cached_verdict = verdict
            self._cached_at = now
            return verdict
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            # Graceful resilience: on transient API errors, reuse last valid verdict if <30 min old
            if (
                self._cached_verdict is not None
                and self._cached_at is not None
                and self._cached_verdict.symbol == symbol
                and not self._cached_verdict.news_blocked
                and (now - self._cached_at) < timedelta(minutes=30)
            ):
                prev = self._cached_verdict
                return RegimeVerdict(
                    decision_id=prev.decision_id,
                    timestamp_utc=prev.timestamp_utc,
                    symbol=prev.symbol,
                    regime=prev.regime,
                    allowed_direction=prev.allowed_direction,
                    risk_multiplier=prev.risk_multiplier,
                    block_new_trades=prev.block_new_trades,
                    news_blocked=False,
                    reason=f"{prev.reason[:120]} [cached fallback]",
                    next_news=news_check.next_high_impact_event,
                    cached=True,
                    provider=prev.provider,
                    model=prev.model,
                )

            err_reason = f"Advisor fail-safe PAUSE ({type(exc).__name__}: {str(exc)[:90]})"
            decision_id = self.store.log_decision(
                symbol=symbol,
                provider=self.cfg.llm_provider,
                model=self.cfg.llm_model,
                regime="CHOP_AVOID",
                allowed_direction="PAUSE",
                risk_multiplier=0.0,
                block_new_trades=True,
                news_blocked=False,
                reason=err_reason,
                latency_ms=latency_ms,
                snapshot=enriched_snapshot,
                raw_response=str(exc),
                timestamp_utc=now.isoformat(),
            )
            return RegimeVerdict(
                decision_id=decision_id,
                timestamp_utc=now.isoformat(),
                symbol=symbol,
                regime="CHOP_AVOID",
                allowed_direction="PAUSE",
                risk_multiplier=0.0,
                block_new_trades=True,
                news_blocked=False,
                reason=err_reason[:180],
                next_news=news_check.next_high_impact_event,
                cached=False,
                provider=self.cfg.llm_provider,
                model=self.cfg.llm_model,
            )

    def _sanitize_and_store(
        self,
        *,
        parsed: dict[str, Any],
        raw_text: str,
        snapshot: dict[str, Any],
        symbol: str,
        latency_ms: int,
        next_news: str | None,
        now: datetime,
    ) -> RegimeVerdict:
        regime = str(parsed.get("regime", "CHOP_AVOID")).upper()
        if regime not in VALID_REGIMES:
            regime = "CHOP_AVOID"

        direction = str(parsed.get("allowed_direction", "PAUSE")).upper()
        if direction not in VALID_DIRECTIONS:
            direction = "PAUSE"

        raw_mult = float(parsed.get("risk_multiplier", 0.0))
        # AI can NEVER scale risk above 1.0x
        risk_mult = round(max(0.0, min(1.0, raw_mult)), 2)

        block_new = bool(parsed.get("block_new_trades", False))
        if direction == "PAUSE" or regime in {"CHOP_AVOID", "EVENT_RISK_BLOCK"} or risk_mult <= 0.0:
            block_new = True
            direction = "PAUSE"
            risk_mult = 0.0

        reason = str(parsed.get("reason", "Regime classified")).strip()[:180]

        decision_id = self.store.log_decision(
            symbol=symbol,
            provider=self.cfg.llm_provider,
            model=self.cfg.llm_model,
            regime=regime,
            allowed_direction=direction,
            risk_multiplier=risk_mult,
            block_new_trades=block_new,
            news_blocked=False,
            reason=reason,
            latency_ms=latency_ms,
            snapshot=snapshot,
            raw_response=raw_text,
            timestamp_utc=now.isoformat(),
        )
        return RegimeVerdict(
            decision_id=decision_id,
            timestamp_utc=now.isoformat(),
            symbol=symbol,
            regime=regime,
            allowed_direction=direction,
            risk_multiplier=risk_mult,
            block_new_trades=block_new,
            news_blocked=False,
            reason=reason,
            next_news=next_news,
            cached=False,
            provider=self.cfg.llm_provider,
            model=self.cfg.llm_model,
        )
