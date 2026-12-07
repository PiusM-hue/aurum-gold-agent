"""Zero-cost High-Impact ("Red-Folder") USD Economic News Blackout Guard."""

from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any


@dataclass(frozen=True)
class NewsEvent:
    title: str
    country: str
    impact: str
    event_time_utc: datetime


@dataclass(frozen=True)
class NewsCheckResult:
    blocked: bool
    reason: str
    next_high_impact_event: str | None = None


class NewsGuard:
    """Fetches & caches weekly USD high-impact economic releases (CPI, NFP, FOMC, etc.)."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        calendar_url: str = "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        before_minutes: int = 15,
        after_minutes: int = 15,
        refresh_hours: int = 6,
    ) -> None:
        self.enabled = enabled
        self.calendar_url = calendar_url
        self.before_minutes = before_minutes
        self.after_minutes = after_minutes
        self.refresh_hours = refresh_hours
        self._events: list[NewsEvent] = []
        self._last_fetch: datetime | None = None

    def set_events(self, events: list[NewsEvent]) -> None:
        """Inject events directly (useful for testing or custom calendar feeds)."""
        self._events = list(events)
        self._last_fetch = datetime.now(timezone.utc)

    def _refresh_if_needed(self, now: datetime) -> None:
        if not self.enabled:
            return
        if self._last_fetch and (now - self._last_fetch) < timedelta(hours=self.refresh_hours):
            return
        try:
            req = urllib.request.Request(
                self.calendar_url,
                headers={"User-Agent": "Project-AURUM/0.1"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw_items = json.loads(resp.read().decode("utf-8"))
            self._events = self._parse_events(raw_items)
            self._last_fetch = now
        except Exception:
            # Keep previous cached events if feed temporarily unavailable
            if self._last_fetch is None:
                self._last_fetch = now - timedelta(hours=self.refresh_hours - 1)

    @staticmethod
    def _parse_events(items: list[dict[str, Any]]) -> list[NewsEvent]:
        parsed: list[NewsEvent] = []
        for item in items:
            country = str(item.get("country", "")).upper()
            impact = str(item.get("impact", "")).strip().lower()
            if country != "USD" or impact != "high":
                continue
            date_str = str(item.get("date", "")).strip()
            if not date_str:
                continue
            try:
                dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                parsed.append(
                    NewsEvent(
                        title=str(item.get("title", "USD High-Impact News")),
                        country=country,
                        impact="High",
                        event_time_utc=dt,
                    )
                )
            except ValueError:
                continue
        parsed.sort(key=lambda e: e.event_time_utc)
        return parsed

    def check(self, now_utc: datetime | None = None) -> NewsCheckResult:
        if not self.enabled:
            return NewsCheckResult(blocked=False, reason="News guard disabled")

        now = now_utc or datetime.now(timezone.utc)
        self._refresh_if_needed(now)

        before_delta = timedelta(minutes=self.before_minutes)
        after_delta = timedelta(minutes=self.after_minutes)

        upcoming: NewsEvent | None = None
        for ev in self._events:
            if (ev.event_time_utc - before_delta) <= now <= (ev.event_time_utc + after_delta):
                mins = int((ev.event_time_utc - now).total_seconds() // 60)
                timing = f"in {mins}m" if mins >= 0 else f"{abs(mins)}m ago"
                return NewsCheckResult(
                    blocked=True,
                    reason=f"USD Red-Folder blackout: {ev.title} ({timing})",
                    next_high_impact_event=f"{ev.title} @ {ev.event_time_utc.strftime('%H:%M UTC')}",
                )
            if ev.event_time_utc > now and upcoming is None:
                upcoming = ev

        next_label = None
        if upcoming is not None:
            hrs = (upcoming.event_time_utc - now).total_seconds() / 3600.0
            if hrs <= 24.0:
                next_label = f"{upcoming.title} in {hrs:.1f}h"

        return NewsCheckResult(
            blocked=False,
            reason="Clear of Red-Folder USD news",
            next_high_impact_event=next_label,
        )
