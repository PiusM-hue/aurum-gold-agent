"""SQLite audit log shared by AURELIUS (AI Advisor) and ALCHEMIST (Lab/Auditor)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS advisor_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    symbol TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    regime TEXT NOT NULL,
    allowed_direction TEXT NOT NULL,
    risk_multiplier REAL NOT NULL,
    block_new_trades INTEGER NOT NULL,
    news_blocked INTEGER NOT NULL,
    reason TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    raw_response TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket TEXT UNIQUE,
    symbol TEXT NOT NULL,
    strategy TEXT NOT NULL,
    direction TEXT NOT NULL,
    open_time_utc TEXT NOT NULL,
    close_time_utc TEXT,
    entry_price REAL NOT NULL,
    stop_loss REAL NOT NULL,
    take_profit REAL NOT NULL,
    exit_price REAL,
    lots REAL NOT NULL,
    pnl_usd REAL,
    r_multiple REAL,
    exit_reason TEXT,
    advisor_decision_id INTEGER,
    ai_aligned INTEGER,
    FOREIGN KEY(advisor_decision_id) REFERENCES advisor_decisions(id)
);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_time_utc TEXT NOT NULL,
    strategy TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    bars INTEGER NOT NULL,
    total_trades INTEGER NOT NULL,
    win_rate_pct REAL NOT NULL,
    profit_factor REAL NOT NULL,
    expectancy_r REAL NOT NULL,
    net_return_pct REAL NOT NULL,
    max_drawdown_pct REAL NOT NULL,
    max_consec_losses INTEGER NOT NULL,
    metrics_json TEXT NOT NULL
);
"""


class AuditStore:
    """Thread-safe lightweight SQLite logger for decisions, trades, and backtests."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def log_decision(
        self,
        *,
        symbol: str,
        provider: str,
        model: str,
        regime: str,
        allowed_direction: str,
        risk_multiplier: float,
        block_new_trades: bool,
        news_blocked: bool,
        reason: str,
        latency_ms: int,
        snapshot: dict[str, Any],
        raw_response: str,
        timestamp_utc: str | None = None,
    ) -> int:
        ts = timestamp_utc or datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO advisor_decisions (
                    timestamp_utc, symbol, provider, model, regime,
                    allowed_direction, risk_multiplier, block_new_trades,
                    news_blocked, reason, latency_ms, snapshot_json, raw_response
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    symbol,
                    provider,
                    model,
                    regime,
                    allowed_direction,
                    float(risk_multiplier),
                    int(bool(block_new_trades)),
                    int(bool(news_blocked)),
                    reason,
                    int(latency_ms),
                    json.dumps(snapshot, default=str),
                    raw_response,
                ),
            )
            return int(cur.lastrowid)

    def log_trade(self, trade: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO trades (
                    ticket, symbol, strategy, direction, open_time_utc, close_time_utc,
                    entry_price, stop_loss, take_profit, exit_price, lots,
                    pnl_usd, r_multiple, exit_reason, advisor_decision_id, ai_aligned
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(trade["ticket"]),
                    trade["symbol"],
                    trade.get("strategy", "MIDAS"),
                    trade["direction"],
                    trade["open_time_utc"],
                    trade.get("close_time_utc"),
                    float(trade["entry_price"]),
                    float(trade["stop_loss"]),
                    float(trade["take_profit"]),
                    None if trade.get("exit_price") is None else float(trade["exit_price"]),
                    float(trade["lots"]),
                    None if trade.get("pnl_usd") is None else float(trade["pnl_usd"]),
                    None if trade.get("r_multiple") is None else float(trade["r_multiple"]),
                    trade.get("exit_reason"),
                    trade.get("advisor_decision_id"),
                    None if trade.get("ai_aligned") is None else int(bool(trade["ai_aligned"])),
                ),
            )

    def log_backtest(
        self,
        *,
        strategy: str,
        symbol: str,
        timeframe: str,
        bars: int,
        metrics: dict[str, Any],
    ) -> int:
        ts = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO backtest_runs (
                    run_time_utc, strategy, symbol, timeframe, bars,
                    total_trades, win_rate_pct, profit_factor, expectancy_r,
                    net_return_pct, max_drawdown_pct, max_consec_losses, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    strategy,
                    symbol,
                    timeframe,
                    int(bars),
                    int(metrics["total_trades"]),
                    float(metrics["win_rate_pct"]),
                    float(metrics["profit_factor"]),
                    float(metrics["expectancy_r"]),
                    float(metrics["net_return_pct"]),
                    float(metrics["max_drawdown_pct"]),
                    int(metrics["max_consec_losses"]),
                    json.dumps(metrics, default=str),
                ),
            )
            return int(cur.lastrowid)

    def fetch_recent_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM advisor_decisions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def fetch_trades(self, since_iso: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if since_iso:
                rows = conn.execute(
                    "SELECT * FROM trades WHERE open_time_utc >= ? ORDER BY open_time_utc ASC",
                    (since_iso,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM trades ORDER BY open_time_utc ASC"
                ).fetchall()
            return [dict(r) for r in rows]
