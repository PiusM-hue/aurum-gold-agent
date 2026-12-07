"""ALCHEMIST Daily Post-Trade Auditor & Optional Telegram/Discord Notifier."""

from __future__ import annotations

import argparse
import json
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from aurum.config import AurumConfig
from aurum.storage import AuditStore


def build_audit_report(store: AuditStore, *, days: int = 7) -> dict[str, Any]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    trades = store.fetch_trades(since_iso=since)
    decisions = store.fetch_recent_decisions(limit=500)

    closed = [t for t in trades if t.get("pnl_usd") is not None]
    wins = [t for t in closed if float(t["pnl_usd"]) > 0]
    losses = [t for t in closed if float(t["pnl_usd"]) < 0]

    ai_aligned = [t for t in closed if t.get("ai_aligned") == 1]
    ai_unaligned = [t for t in closed if t.get("ai_aligned") == 0]

    def _group_stats(group: list[dict[str, Any]]) -> dict[str, Any]:
        if not group:
            return {"trades": 0, "win_rate_pct": 0.0, "net_pnl_usd": 0.0, "avg_r": 0.0}
        w = sum(1 for t in group if float(t["pnl_usd"]) > 0)
        pnl = sum(float(t["pnl_usd"]) for t in group)
        r_vals = [float(t["r_multiple"]) for t in group if t.get("r_multiple") is not None]
        avg_r = sum(r_vals) / len(r_vals) if r_vals else 0.0
        return {
            "trades": len(group),
            "win_rate_pct": round(w / len(group) * 100.0, 2),
            "net_pnl_usd": round(pnl, 2),
            "avg_r": round(avg_r, 3),
        }

    news_blocks = sum(1 for d in decisions if d.get("news_blocked") == 1)
    pauses = sum(1 for d in decisions if d.get("allowed_direction") == "PAUSE")

    return {
        "window_days": days,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "overall": _group_stats(closed),
        "wins": len(wins),
        "losses": len(losses),
        "ab_comparison": {
            "ai_aligned": _group_stats(ai_aligned),
            "base_or_unaligned": _group_stats(ai_unaligned),
        },
        "advisor_activity": {
            "decisions_logged": len(decisions),
            "pauses_issued": pauses,
            "news_blackouts_triggered": news_blocks,
        },
    }


def format_report_text(cfg: AurumConfig, report: dict[str, Any]) -> str:
    ov = report["overall"]
    ab_ai = report["ab_comparison"]["ai_aligned"]
    ab_base = report["ab_comparison"]["base_or_unaligned"]
    adv = report["advisor_activity"]
    return (
        f"=== {cfg.project_name} :: {cfg.lab_name} Audit ({report['window_days']}d) ===\n"
        f"Closed Trades : {ov['trades']} (Win Rate: {ov['win_rate_pct']}%, Avg R: {ov['avg_r']})\n"
        f"Net PnL       : ${ov['net_pnl_usd']:.2f}\n"
        f"A/B Check     : AI-Aligned={ab_ai['trades']} ({ab_ai['win_rate_pct']}% WR, ${ab_ai['net_pnl_usd']:.2f}) | "
        f"Base/Other={ab_base['trades']} ({ab_base['win_rate_pct']}% WR, ${ab_base['net_pnl_usd']:.2f})\n"
        f"Advisor Logs  : {adv['decisions_logged']} checks | {adv['pauses_issued']} pauses | "
        f"{adv['news_blackouts_triggered']} USD news blocks"
    )


def send_notifications(cfg: AurumConfig, message: str) -> None:
    if cfg.telegram_bot_token and cfg.telegram_chat_id:
        url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
        payload = json.dumps({"chat_id": cfg.telegram_chat_id, "text": message}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10):
            pass

    if cfg.discord_webhook_url:
        payload = json.dumps({"content": f"```\n{message}\n```"}).encode("utf-8")
        req = urllib.request.Request(
            cfg.discord_webhook_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "Project-AURUM/0.1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="ALCHEMIST Daily Trade & AI Advisor Auditor")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--notify", action="store_true", help="Send summary to Telegram/Discord if configured")
    args = parser.parse_args()

    cfg = AurumConfig.load()
    store = AuditStore(cfg.db_path)
    report = build_audit_report(store, days=args.days)
    text = format_report_text(cfg, report)
    print(text)
    if args.notify:
        send_notifications(cfg, text)


if __name__ == "__main__":
    main()
