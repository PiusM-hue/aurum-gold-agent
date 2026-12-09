"""Persistent Append-Only Trade Memory & Adaptive Learning Engine for Project AURUM.

Design principles:
- Append-only & auditable: past trade records, post-mortem lessons, and tier transitions
  are NEVER erased — only appended and updated as trades close.
- Additive learning: memory complements MIDAS's deterministic rules & Risk Shield; it
  can NEVER loosen a Stop-Loss or push risk above the hard 1.0x cap.
- Two-stage rollout:
  * OBSERVE mode (default for Weeks 1-2): permanently journals every entry/exit,
    generates post-mortem lessons, computes market tiers, and logs/reports what memory
    WOULD have adjusted — without altering live trade execution yet.
  * ACTIVE mode (1-flag switch via AURUM_MEMORY_MODE=active): prioritizes LEADER
    markets, scales PROBATION markets down to 0.5x, and injects rolling symbol lessons
    into AURELIUS to filter repeated traps.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aurum.aurelius.llm_client import call_llm
from aurum.config import AurumConfig

VALID_MEMORY_MODES = {"observe", "active", "off"}

POST_MORTEM_SYSTEM_PROMPT = """You are AURELIUS, a disciplined quantitative trading desk reviewer.
Given a completed trade's entry indicators and final realized outcome, write ONE concise,
actionable structural lesson (max 160 characters) explaining why the trade worked or failed.
Focus strictly on trend alignment, momentum (ADX/RSI), session timing, hold duration, or fee drag.
Never suggest removing stop-losses or averaging down.
Output STRICT JSON only: {"lesson": "..."}"""


@dataclass(frozen=True)
class MarketScorecard:
    symbol: str
    tier: str  # "LEARNING" | "LEADER" | "NORMAL" | "PROBATION"
    allocation_mult: float  # 0.50 .. 1.00 (hard-capped at 1.00)
    priority_weight: float  # -0.25 .. +0.20 (added to confluence ranking in active mode)
    closed_trades: int
    wins: int
    losses: int
    breakevens: int
    win_rate_pct: float
    profit_factor: float
    net_pnl_usd: float
    avg_r: float
    consecutive_losses: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_market_scorecard(
    symbol: str,
    trades: list[dict[str, Any]],
    *,
    rolling_window: int = 20,
    min_sample_for_tier: int = 5,
    min_sample_for_leader: int = 8,
) -> MarketScorecard:
    """Deterministically evaluate a symbol's rolling expectancy and allocation tier."""
    closed = [
        t
        for t in trades
        if t.get("symbol") == symbol and str(t.get("status", "")).upper() == "CLOSED"
    ]
    recent = closed[-rolling_window:]
    n = len(recent)

    if n == 0:
        return MarketScorecard(
            symbol=symbol,
            tier="LEARNING",
            allocation_mult=1.0,
            priority_weight=0.0,
            closed_trades=0,
            wins=0,
            losses=0,
            breakevens=0,
            win_rate_pct=0.0,
            profit_factor=0.0,
            net_pnl_usd=0.0,
            avg_r=0.0,
            consecutive_losses=0,
            reason=f"Gathering baseline sample (0/{min_sample_for_tier} trades)",
        )

    wins = sum(1 for t in recent if float(t.get("pnl_usd", 0.0)) > 0.0)
    losses = sum(1 for t in recent if float(t.get("pnl_usd", 0.0)) < 0.0)
    breakevens = n - wins - losses
    gross_win = sum(float(t.get("pnl_usd", 0.0)) for t in recent if float(t.get("pnl_usd", 0.0)) > 0.0)
    gross_loss = sum(abs(float(t.get("pnl_usd", 0.0))) for t in recent if float(t.get("pnl_usd", 0.0)) < 0.0)
    net_pnl = round(gross_win - gross_loss, 2)
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (9.99 if gross_win > 0 else 0.0)
    win_rate = round((wins / n) * 100.0, 1)
    r_vals = [float(t.get("r_multiple", 0.0)) for t in recent]
    avg_r = round(sum(r_vals) / n, 2)

    consec_losses = 0
    for t in reversed(recent):
        if float(t.get("pnl_usd", 0.0)) < 0.0:
            consec_losses += 1
        else:
            break

    if n < min_sample_for_tier:
        tier = "LEARNING"
        alloc = 1.0
        prio = 0.0
        reason = f"Gathering baseline sample ({n}/{min_sample_for_tier} trades, Net ${net_pnl:+.2f})"
    elif pf < 0.85 or consec_losses >= 3:
        tier = "PROBATION"
        alloc = 0.50
        prio = -0.25
        reason = (
            f"Underperforming ({n} trades, PF={pf:.2f}, {consec_losses} consec loss) "
            "— reduced to 0.50x & deprioritized"
        )
    elif n >= min_sample_for_leader and pf >= 1.35 and net_pnl > 0 and consec_losses < 2:
        tier = "LEADER"
        alloc = 1.00
        prio = 0.20
        reason = f"Proven leader ({n} trades, PF={pf:.2f}, Net ${net_pnl:+.2f}) — Priority #1 & 1.00x"
    else:
        tier = "NORMAL"
        alloc = 0.85 if pf < 1.05 else 1.00
        prio = 0.0
        reason = f"Steady expectancy ({n} trades, PF={pf:.2f}, Net ${net_pnl:+.2f}) — {alloc:.2f}x"

    return MarketScorecard(
        symbol=symbol,
        tier=tier,
        allocation_mult=alloc,
        priority_weight=prio,
        closed_trades=n,
        wins=wins,
        losses=losses,
        breakevens=breakevens,
        win_rate_pct=win_rate,
        profit_factor=pf,
        net_pnl_usd=net_pnl,
        avg_r=avg_r,
        consecutive_losses=consec_losses,
        reason=reason,
    )


def _fallback_post_mortem(trade: dict[str, Any]) -> str:
    sym = trade.get("symbol", "UNKNOWN")
    outcome = str(trade.get("outcome", "CLOSED")).upper()
    pnl = float(trade.get("pnl_usd", 0.0))
    r_mult = float(trade.get("r_multiple", 0.0))
    adx_val = trade.get("adx_m15")
    rsi_val = trade.get("rsi_m15")
    h4 = trade.get("h4_trend", "?")
    h1 = trade.get("h1_trend", "?")
    hold_m = trade.get("hold_minutes")
    hold_str = f" in {hold_m}m" if hold_m is not None else ""
    ind_str = f" (H4={h4}/H1={h1}, ADX={adx_val}, RSI={rsi_val})" if adx_val is not None else ""
    if outcome == "WIN":
        return f"{sym} {trade.get('direction', '')} hit {r_mult:+.2f}R (${pnl:+.2f}){hold_str}{ind_str} — clean trend continuation."[:160]
    if outcome == "BREAKEVEN":
        return f"{sym} {trade.get('direction', '')} closed flat (${pnl:+.2f}){hold_str}{ind_str} — shield protected capital."[:160]
    return f"{sym} {trade.get('direction', '')} stopped at {r_mult:+.2f}R (${pnl:+.2f}){hold_str}{ind_str} — review trend strength & fee drag."[:160]


def generate_post_mortem_lesson(cfg: AurumConfig, trade: dict[str, Any]) -> str:
    """Generate a concise 1-sentence structural post-mortem lesson for a closed trade."""
    if cfg.llm_provider.lower() == "mock":
        return _fallback_post_mortem(trade)

    compact_summary = {
        "symbol": trade.get("symbol"),
        "friendly_name": trade.get("friendly_name"),
        "direction": trade.get("direction"),
        "utc_hour_opened": trade.get("utc_hour"),
        "stake_usd": trade.get("stake_usd"),
        "pnl_usd": trade.get("pnl_usd"),
        "r_multiple": trade.get("r_multiple"),
        "outcome": trade.get("outcome"),
        "hold_minutes": trade.get("hold_minutes"),
        "h4_trend": trade.get("h4_trend"),
        "h1_trend": trade.get("h1_trend"),
        "adx_m15": trade.get("adx_m15"),
        "rsi_m15": trade.get("rsi_m15"),
        "setup_reason": trade.get("setup_reason"),
        "aurelius_reason": trade.get("aurelius_reason"),
    }
    try:
        raw = call_llm(
            cfg,
            system_prompt=POST_MORTEM_SYSTEM_PROMPT,
            user_prompt="Review this completed trade and output JSON:\n" + json.dumps(compact_summary, indent=2),
            snapshot=compact_summary,
        )
        cleaned = raw.strip()
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            parsed = json.loads(cleaned[start : end + 1])
            lesson = str(parsed.get("lesson", "")).strip()
            if lesson:
                return lesson[:160]
    except Exception:
        pass
    return _fallback_post_mortem(trade)


class MemoryLedger:
    """Append-only persistent trade memory, post-mortem lessons, and market tier tracker."""

    SCHEMA_VERSION = 1

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.dirty = False
        self.data: dict[str, Any] = self._load()

    def _default_state(self) -> dict[str, Any]:
        return {
            "schema_version": self.SCHEMA_VERSION,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            "trades": [],
            "lessons": [],
            "tier_state": {},
            "tier_changes": [],
            "last_weekly_audit_iso_week": "",
        }

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return self._default_state()
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return self._default_state()
            base = self._default_state()
            base.update(loaded)
            return base
        except Exception:
            return self._default_state()

    def save(self) -> None:
        if not self.dirty and self.path.is_file():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
        self.path.write_text(json.dumps(self.data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
        self.dirty = False

    def get_trade(self, contract_id: int | str) -> dict[str, Any] | None:
        cid_str = str(contract_id)
        for t in self.data["trades"]:
            if str(t.get("contract_id")) == cid_str:
                return t
        return None

    def get_open_trade_ids(self) -> set[str]:
        return {
            str(t["contract_id"])
            for t in self.data["trades"]
            if str(t.get("status", "")).upper() == "OPEN"
        }

    def scorecard(self, symbol: str) -> MarketScorecard:
        return compute_market_scorecard(symbol, self.data["trades"])

    def recent_lessons(self, symbol: str, limit: int = 4) -> list[str]:
        matched = [
            f"[{item.get('outcome', '?')} {float(item.get('r_multiple', 0.0)):+.1f}R] {item.get('lesson', '')}"
            for item in self.data["lessons"]
            if item.get("symbol") == symbol and item.get("lesson")
        ]
        return matched[-limit:]

    def build_symbol_memory_brief(self, symbol: str) -> dict[str, Any]:
        sc = self.scorecard(symbol)
        return {
            "tier": sc.tier,
            "recommended_allocation_mult": sc.allocation_mult,
            "closed_trades": sc.closed_trades,
            "win_rate_pct": sc.win_rate_pct,
            "profit_factor": sc.profit_factor,
            "net_pnl_usd": sc.net_pnl_usd,
            "consecutive_losses": sc.consecutive_losses,
            "tier_reason": sc.reason,
            "recent_lessons": self.recent_lessons(symbol, limit=4),
        }

    def shadow_advisory_note(self, symbol: str, *, mode: str) -> str:
        sc = self.scorecard(symbol)
        if mode == "active":
            return f"ACTIVE: {sc.tier} ({sc.allocation_mult:.2f}x, prio {sc.priority_weight:+.2f}) — {sc.reason}"
        return f"OBSERVE SHADOW: {sc.tier} (would apply {sc.allocation_mult:.2f}x, prio {sc.priority_weight:+.2f}) — {sc.reason}"

    def record_open_trade(
        self,
        *,
        contract_id: int | str,
        symbol: str,
        friendly_name: str,
        direction: str,
        stake_usd: float,
        multiplier: int,
        entry_price: float,
        snapshot: dict[str, Any],
        setup_reason: str,
        confluence_score: float,
        aurelius_regime: str,
        aurelius_reason: str,
        aurelius_risk_mult: float,
        memory_mode: str,
        opened_at_utc: datetime | None = None,
    ) -> dict[str, Any]:
        existing = self.get_trade(contract_id)
        if existing is not None:
            return existing

        opened_dt = opened_at_utc or datetime.now(timezone.utc)
        rec: dict[str, Any] = {
            "contract_id": str(contract_id),
            "symbol": symbol,
            "friendly_name": friendly_name,
            "direction": direction.upper(),
            "status": "OPEN",
            "opened_at_utc": opened_dt.isoformat(),
            "utc_hour": opened_dt.hour,
            "stake_usd": round(float(stake_usd), 2),
            "multiplier": int(multiplier),
            "entry_price": float(entry_price),
            "h4_trend": snapshot.get("h4_trend"),
            "h1_trend": snapshot.get("h1_trend"),
            "adx_m15": snapshot.get("adx_m15"),
            "rsi_m15": snapshot.get("rsi_m15"),
            "atr_m15": snapshot.get("atr_m15"),
            "confluence_score": round(float(confluence_score), 3),
            "setup_reason": setup_reason,
            "aurelius_regime": aurelius_regime,
            "aurelius_reason": aurelius_reason,
            "aurelius_risk_mult": round(float(aurelius_risk_mult), 2),
            "memory_mode": memory_mode,
            "memory_shadow_note": self.shadow_advisory_note(symbol, mode=memory_mode),
        }
        self.data["trades"].append(rec)
        self.dirty = True
        return rec

    def reconcile_closed_trade(
        self,
        *,
        cfg: AurumConfig,
        contract_id: int | str,
        symbol: str,
        friendly_name: str,
        buy_price_usd: float,
        sell_price_usd: float,
        pnl_usd: float,
        closed_at_utc: datetime | None = None,
        direction: str = "UNKNOWN",
        explicit_lesson: str | None = None,
    ) -> dict[str, Any] | None:
        """Close an existing trade (or append if opened prior to ledger) and update lessons/tiers.

        Returns a summary dict ONLY if this trade was newly reconciled (prevents duplicates).
        """
        existing = self.get_trade(contract_id)
        if existing is not None and str(existing.get("status", "")).upper() == "CLOSED":
            return None

        close_dt = closed_at_utc or datetime.now(timezone.utc)
        stake = round(float(buy_price_usd), 2)
        pnl = round(float(pnl_usd), 2)
        r_mult = round(pnl / stake, 2) if stake > 0 else 0.0
        outcome = "WIN" if pnl > 0 else ("BREAKEVEN" if pnl == 0 else "LOSS")

        if existing is None:
            existing = {
                "contract_id": str(contract_id),
                "symbol": symbol,
                "friendly_name": friendly_name,
                "direction": direction.upper(),
                "status": "OPEN",
                "opened_at_utc": None,
                "utc_hour": None,
                "stake_usd": stake,
                "multiplier": None,
                "entry_price": None,
            }
            self.data["trades"].append(existing)

        hold_minutes: int | None = None
        if existing.get("opened_at_utc"):
            try:
                open_dt = datetime.fromisoformat(str(existing["opened_at_utc"]).replace("Z", "+00:00"))
                hold_minutes = max(0, int((close_dt - open_dt).total_seconds() // 60))
            except ValueError:
                hold_minutes = None

        existing["status"] = "CLOSED"
        existing["closed_at_utc"] = close_dt.isoformat()
        existing["sell_price_usd"] = round(float(sell_price_usd), 2)
        existing["pnl_usd"] = pnl
        existing["r_multiple"] = r_mult
        existing["outcome"] = outcome
        existing["hold_minutes"] = hold_minutes

        lesson = (explicit_lesson or "").strip() or generate_post_mortem_lesson(cfg, existing)
        existing["post_mortem_lesson"] = lesson
        self.data["lessons"].append(
            {
                "timestamp_utc": close_dt.isoformat(),
                "contract_id": str(contract_id),
                "symbol": symbol,
                "outcome": outcome,
                "pnl_usd": pnl,
                "r_multiple": r_mult,
                "lesson": lesson,
            }
        )

        # Evaluate deterministic market tier & log any transition transparently
        prev_state = self.data["tier_state"].get(symbol) or {"tier": "LEARNING", "allocation_mult": 1.0}
        new_sc = self.scorecard(symbol)
        tier_changed_event: dict[str, Any] | None = None
        if prev_state.get("tier") != new_sc.tier or float(prev_state.get("allocation_mult", 1.0)) != new_sc.allocation_mult:
            tier_changed_event = {
                "timestamp_utc": close_dt.isoformat(),
                "symbol": symbol,
                "old_tier": prev_state.get("tier", "LEARNING"),
                "new_tier": new_sc.tier,
                "old_mult": float(prev_state.get("allocation_mult", 1.0)),
                "new_mult": new_sc.allocation_mult,
                "trigger_reason": new_sc.reason,
            }
            self.data["tier_changes"].append(tier_changed_event)

        self.data["tier_state"][symbol] = {
            "tier": new_sc.tier,
            "allocation_mult": new_sc.allocation_mult,
            "priority_weight": new_sc.priority_weight,
            "closed_trades": new_sc.closed_trades,
            "profit_factor": new_sc.profit_factor,
            "net_pnl_usd": new_sc.net_pnl_usd,
            "updated_at_utc": close_dt.isoformat(),
        }
        self.dirty = True

        return {
            "contract_id": str(contract_id),
            "symbol": symbol,
            "friendly_name": friendly_name,
            "outcome": outcome,
            "pnl_usd": pnl,
            "r_multiple": r_mult,
            "lesson": lesson,
            "scorecard": new_sc,
            "tier_changed": tier_changed_event,
        }

    def format_daily_learning_recap(self, day_utc_str: str, *, mode: str) -> str:
        """Build a concise daily memory update block for the NY Close Telegram digest."""
        today_lessons = [
            l for l in self.data["lessons"] if str(l.get("timestamp_utc", "")).startswith(day_utc_str)
        ]
        today_tiers = [
            tc for tc in self.data["tier_changes"] if str(tc.get("timestamp_utc", "")).startswith(day_utc_str)
        ]
        lines = [f"Memory Mode: {mode.upper()} | Total Journaled Lessons: {len(self.data['lessons'])}"]
        if today_lessons:
            lines.append("New Lessons Today:")
            for item in today_lessons[-3:]:
                lines.append(f"- {item['symbol']} ({item['outcome']} {item['r_multiple']:+.1f}R): {item['lesson']}")
        else:
            lines.append("New Lessons Today: None (no trades closed today)")
        if today_tiers:
            lines.append("Tier Updates Today:")
            for tc in today_tiers[-3:]:
                lines.append(
                    f"- {tc['symbol']}: {tc['old_tier']} ({tc['old_mult']:.2f}x) -> "
                    f"{tc['new_tier']} ({tc['new_mult']:.2f}x) | {tc['trigger_reason']}"
                )
        return "\n".join(lines)

    def maybe_build_weekly_audit(self, now_utc: datetime, *, mode: str, symbols: list[str]) -> str | None:
        """Build a deduplicated Sunday evening Weekly Learning Audit digest (once per ISO week)."""
        if now_utc.weekday() != 6 or now_utc.hour != 18:
            return None
        iso_year, iso_week, _ = now_utc.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        if self.data.get("last_weekly_audit_iso_week") == week_key:
            return None

        self.data["last_weekly_audit_iso_week"] = week_key
        self.dirty = True

        scorecards = [self.scorecard(s) for s in symbols]
        active_scs = [sc for sc in scorecards if sc.closed_trades > 0]
        active_scs.sort(key=lambda s: (s.profit_factor, s.net_pnl_usd), reverse=True)

        lines = [
            f"[AURUM WEEKLY LEARNING AUDIT :: {week_key}]",
            f"Memory Mode: {mode.upper()} | Total Closed Trades: {sum(1 for t in self.data['trades'] if t.get('status') == 'CLOSED')}",
        ]
        if active_scs:
            lines.append("Market Scorecards (Rolling):")
            for sc in active_scs:
                lines.append(
                    f"- {sc.symbol}: {sc.tier} ({sc.allocation_mult:.2f}x) | "
                    f"{sc.closed_trades}T ({sc.wins}W/{sc.losses}L) | PF={sc.profit_factor:.2f} | Net=${sc.net_pnl_usd:+.2f}"
                )
        else:
            lines.append("No closed trades recorded yet.")

        recent_l = self.data["lessons"][-4:]
        if recent_l:
            lines.append("Latest Lessons Learned:")
            for item in recent_l:
                lines.append(f"- {item['symbol']} ({item['outcome']}): {item['lesson']}")

        if mode == "observe":
            lines.append(
                "Status: OBSERVE mode active (not altering live sizing yet). "
                "Set GitHub Secret AURUM_MEMORY_MODE=active whenever ready to enable live allocation."
            )
        return "\n".join(lines)
