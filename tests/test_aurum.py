"""Comprehensive unit & integration tests for Project AURUM."""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aurum.alchemist.auditor import build_audit_report
from aurum.alchemist.backtester import BacktestConfig, run_backtest
from aurum.alchemist.data import adx, atr, ema, generate_synthetic_xauusd, rsi
from aurum.alchemist.strategies import LiquiditySweepStrategy, SessionBreakoutStrategy, TrendPullbackStrategy
from aurum.aurelius.advisor import AureliusAdvisor
from aurum.aurelius.memory import MemoryLedger, compute_market_scorecard
from aurum.aurelius.news_guard import NewsEvent, NewsGuard
from aurum.aurelius.server import create_server
from aurum.cloud.deriv_client import DerivClient, parse_min_limit_amount, select_deriv_account
from aurum.cloud.deriv_runner import compute_shield_sl_update
from aurum.config import AurumConfig
from aurum.storage import AuditStore


def _make_test_config(tmp_dir: str, provider: str = "mock", port: int = 0) -> AurumConfig:
    return AurumConfig(
        project_name="AURUM",
        executor_name="MIDAS",
        advisor_name="AURELIUS",
        lab_name="ALCHEMIST",
        llm_provider=provider,
        llm_model="mock-v1",
        gemini_api_key="",
        anthropic_api_key="",
        openai_api_key="",
        aurelius_host="127.0.0.1",
        aurelius_port=port,
        aurelius_shared_secret="test-secret-123",
        aurelius_cache_minutes=15,
        news_guard_enabled=True,
        news_blackout_before_min=15,
        news_blackout_after_min=15,
        news_calendar_url="",
        symbol="XAUUSD",
        risk_per_trade_pct=1.0,
        daily_max_drawdown_pct=2.5,
        max_spread_pips=3.5,
        cooldown_after_loss_min=20,
        auto_breakeven_r=0.8,
        breakeven_lock_pips=1.0,
        db_path=Path(tmp_dir) / "audit.sqlite3",
        telegram_bot_token="",
        telegram_chat_id="",
        discord_webhook_url="",
    )


class TestAlchemistEngine(unittest.TestCase):
    def test_indicators_and_synthetic_data(self) -> None:
        candles = generate_synthetic_xauusd(bars=400, seed=7)
        self.assertEqual(len(candles), 400)
        closes = [c.close for c in candles]
        self.assertEqual(len(ema(closes, 20)), 400)
        self.assertEqual(len(atr(candles, 14)), 400)
        self.assertEqual(len(rsi(closes, 14)), 400)
        self.assertEqual(len(adx(candles, 14)), 400)
        self.assertTrue(all(c.high >= max(c.open, c.close) for c in candles))
        self.assertTrue(all(c.low <= min(c.open, c.close) for c in candles))

    def test_backtester_runs_all_strategies_with_shield(self) -> None:
        candles = generate_synthetic_xauusd(bars=2500, seed=42)
        cfg = BacktestConfig(initial_balance=1000.0, daily_max_drawdown_pct=2.5)
        for strat in (TrendPullbackStrategy(), LiquiditySweepStrategy(), SessionBreakoutStrategy()):
            res = run_backtest(candles, strat, cfg)
            self.assertIn("win_rate_pct", res.metrics)
            self.assertGreaterEqual(res.metrics["max_drawdown_pct"], 0.0)
            for t in res.trades:
                # Hard SL & TP must always be present and valid
                if t.direction == "BUY":
                    self.assertLess(t.stop_loss, t.entry_price)
                    self.assertGreater(t.take_profit, t.entry_price)
                else:
                    self.assertGreater(t.stop_loss, t.entry_price)
                    self.assertLess(t.take_profit, t.entry_price)


class TestAureliusAdvisor(unittest.TestCase):
    def test_news_guard_blackout_overrides_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_test_config(tmp, provider="mock")
            now = datetime(2026, 6, 10, 12, 20, tzinfo=timezone.utc)
            ng = NewsGuard(enabled=True, before_minutes=15, after_minutes=15)
            ng.set_events(
                [
                    NewsEvent(
                        title="Core CPI m/m",
                        country="USD",
                        impact="High",
                        event_time_utc=datetime(2026, 6, 10, 12, 30, tzinfo=timezone.utc),
                    )
                ]
            )
            advisor = AureliusAdvisor(cfg, news_guard=ng)
            verdict = advisor.advise(
                {"symbol": "XAUUSD", "h4_trend": "BULL", "h1_trend": "BULL", "adx_m15": 30.0},
                now_utc=now,
            )
            self.assertTrue(verdict.news_blocked)
            self.assertTrue(verdict.block_new_trades)
            self.assertEqual(verdict.regime, "EVENT_RISK_BLOCK")
            self.assertEqual(verdict.allowed_direction, "PAUSE")
            self.assertEqual(verdict.risk_multiplier, 0.0)

    def test_mock_bull_trend_and_caching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_test_config(tmp, provider="mock")
            ng = NewsGuard(enabled=False)
            advisor = AureliusAdvisor(cfg, news_guard=ng)
            t0 = datetime(2026, 6, 10, 9, 0, tzinfo=timezone.utc)
            snap = {"symbol": "XAUUSD", "h4_trend": "BULL", "h1_trend": "BULL", "adx_m15": 28.5, "spread_pips": 1.8}

            v1 = advisor.advise(snap, now_utc=t0)
            self.assertFalse(v1.cached)
            self.assertEqual(v1.regime, "TRENDING_UP")
            self.assertEqual(v1.allowed_direction, "LONG_ONLY")
            self.assertEqual(v1.risk_multiplier, 1.0)

            # 5 minutes later should hit cache
            v2 = advisor.advise(snap, now_utc=t0 + timedelta(minutes=5))
            self.assertTrue(v2.cached)
            self.assertEqual(v2.decision_id, v1.decision_id)

    def test_transient_error_uses_recent_cached_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_test_config(tmp, provider="mock")
            advisor = AureliusAdvisor(cfg, news_guard=NewsGuard(enabled=False))
            t0 = datetime(2026, 6, 10, 9, 0, tzinfo=timezone.utc)
            snap = {"symbol": "XAUUSD", "h4_trend": "BULL", "h1_trend": "BULL", "adx_m15": 28.5, "spread_pips": 1.8}
            v1 = advisor.advise(snap, now_utc=t0)
            self.assertEqual(v1.allowed_direction, "LONG_ONLY")

            # Switch provider to invalid to simulate transient API failure 16 min later
            advisor.cfg = _make_test_config(tmp, provider="gemini")
            v2 = advisor.advise(snap, force_refresh=True, now_utc=t0 + timedelta(minutes=16))
            self.assertTrue(v2.cached)
            self.assertEqual(v2.allowed_direction, "LONG_ONLY")
            self.assertIn("cached fallback", v2.reason)

    def test_deriv_live_safety_lock_blocks_live_unless_explicit(self) -> None:
        only_real = [{"account_id": "DOT900099", "balance": 500.0, "currency": "USD", "status": "active", "account_type": "real"}]
        with self.assertRaises(RuntimeError) as ctx:
            select_deriv_account(only_real, allow_live=False)
        self.assertIn("SAFETY LOCK", str(ctx.exception))

        both = [
            {"account_id": "DOT900010", "balance": 10000.0, "currency": "USD", "status": "active", "account_type": "demo"},
            {"account_id": "DOT900099", "balance": 500.0, "currency": "USD", "status": "active", "account_type": "real"},
        ]
        demo_acct = select_deriv_account(both, allow_live=False)
        self.assertTrue(demo_acct.is_virtual)
        self.assertEqual(demo_acct.account_id, "DOT900010")

        live_acct = select_deriv_account(both, allow_live=True)
        self.assertFalse(live_acct.is_virtual)
        self.assertEqual(live_acct.account_id, "DOT900099")

    def test_stepped_risk_shield_and_pre_news_guard(self) -> None:
        # Below +0.5R -> no change
        self.assertIsNone(compute_shield_sl_update(stake_usd=100.0, current_sl_usd=100.0, profit_usd=30.0))
        # At +0.5R -> cut SL in half to $50
        act1 = compute_shield_sl_update(stake_usd=100.0, current_sl_usd=100.0, profit_usd=52.0)
        self.assertEqual(act1[0], 50.0)
        # Already at $50 SL and profit $60 (< 0.8R) -> no duplicate update
        self.assertIsNone(compute_shield_sl_update(stake_usd=100.0, current_sl_usd=50.0, profit_usd=60.0))
        # At +0.8R -> lock Breakeven $0.50
        act2 = compute_shield_sl_update(stake_usd=100.0, current_sl_usd=50.0, profit_usd=82.0)
        self.assertEqual(act2[0], 0.50)
        # Pre-News guard at +0.4R -> immediate Breakeven $0.50
        act3 = compute_shield_sl_update(
            stake_usd=100.0, current_sl_usd=100.0, profit_usd=42.0, news_blackout_active=True
        )
        self.assertEqual(act3[0], 0.50)
        self.assertIn("PRE-NEWS", act3[1])

        # Respects Deriv's dynamic per-contract minimum Stop-Loss (e.g. $4.58 on 1HZ100V)
        act4 = compute_shield_sl_update(
            stake_usd=89.10, current_sl_usd=89.10, profit_usd=82.02, min_stop_loss_usd=4.58
        )
        self.assertIsNotNone(act4)
        self.assertEqual(act4[0], 4.58)
        # Once tightened to $4.58, subsequent cycles must NOT re-trigger duplicate updates
        self.assertIsNone(
            compute_shield_sl_update(
                stake_usd=89.10, current_sl_usd=4.58, profit_usd=104.38, min_stop_loss_usd=4.58
            )
        )

    def test_deriv_min_sl_error_parsing_and_auto_recovery(self) -> None:
        self.assertEqual(
            parse_min_limit_amount(
                "Deriv API error [LimitOrderAmountTooLow]: Enter an amount equal to or higher than 4.58."
            ),
            4.58,
        )
        self.assertIsNone(parse_min_limit_amount("Deriv API error [OtherError]: something else"))

        calls: list[dict] = []

        class FakeDerivClient(DerivClient):
            async def _call(self, payload: dict) -> dict:
                calls.append(payload)
                sl = payload["limit_order"]["stop_loss"]
                if sl < 4.58:
                    raise RuntimeError(
                        "Deriv API error [LimitOrderAmountTooLow]: Enter an amount equal to or higher than 4.58."
                    )
                return {"contract_update": {"stop_loss": {"order_amount": sl}}}

        fake = FakeDerivClient()
        # 1. Auto-recovers when current SL ($89.10) > required min ($4.58)
        resp = asyncio.run(
            fake.tighten_stop_loss(
                contract_id=23249287919,
                new_stop_loss_usd=0.50,
                take_profit_usd=160.38,
                current_stop_loss_usd=89.10,
            )
        )
        self.assertEqual(resp["_applied_stop_loss_usd"], 4.58)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["limit_order"]["stop_loss"], 4.58)

        # 2. Skips cleanly without widening/spamming if current SL is already at Deriv's floor ($4.58)
        calls.clear()
        resp2 = asyncio.run(
            fake.tighten_stop_loss(
                contract_id=23249287919,
                new_stop_loss_usd=0.50,
                take_profit_usd=160.38,
                current_stop_loss_usd=4.58,
            )
        )
        self.assertTrue(resp2.get("_skipped_already_at_min"))
        self.assertEqual(len(calls), 1)

    def test_memory_ledger_append_only_tiers_and_weekly_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_test_config(tmp, provider="mock")
            mem_path = Path(tmp) / "aurum_memory.json"
            ledger = MemoryLedger(mem_path)

            # 1. Record an open trade, persist, reload, and reconcile its close
            ledger.record_open_trade(
                contract_id="23249287919",
                symbol="1HZ100V",
                friendly_name="Volatility 100 (1s)",
                direction="BUY",
                stake_usd=89.10,
                multiplier=100,
                entry_price=2369.11,
                snapshot={"h4_trend": "BULL", "h1_trend": "BULL", "adx_m15": 24.8, "rsi_m15": 62.2},
                setup_reason="Bull EMA stack + pullback bounce",
                confluence_score=0.70,
                aurelius_regime="TRENDING_UP",
                aurelius_reason="H4 and H1 aligned bullish",
                aurelius_risk_mult=0.90,
                memory_mode="observe",
                opened_at_utc=datetime(2026, 12, 9, 7, 17, tzinfo=timezone.utc),
            )
            ledger.save()

            reloaded = MemoryLedger(mem_path)
            self.assertIn("23249287919", reloaded.get_open_trade_ids())
            rec = reloaded.reconcile_closed_trade(
                cfg=cfg,
                contract_id="23249287919",
                symbol="1HZ100V",
                friendly_name="Volatility 100 (1s)",
                buy_price_usd=89.10,
                sell_price_usd=249.75,
                pnl_usd=160.65,
                closed_at_utc=datetime(2026, 12, 9, 11, 29, tzinfo=timezone.utc),
                direction="BUY",
            )
            self.assertIsNotNone(rec)
            self.assertEqual(rec["outcome"], "WIN")
            self.assertEqual(rec["scorecard"].tier, "LEARNING")  # 1/5 sample -> no overreaction!
            # Duplicate reconciliation must be ignored cleanly
            self.assertIsNone(
                reloaded.reconcile_closed_trade(
                    cfg=cfg,
                    contract_id="23249287919",
                    symbol="1HZ100V",
                    friendly_name="Volatility 100 (1s)",
                    buy_price_usd=89.10,
                    sell_price_usd=249.75,
                    pnl_usd=160.65,
                )
            )

            # 2. Demotion to PROBATION (0.50x) after 5 poor trades & logged tier_change
            for idx in range(5):
                pnl = -100.0 if idx != 1 else 50.0
                reloaded.reconcile_closed_trade(
                    cfg=cfg,
                    contract_id=f"900{idx}",
                    symbol="frxXAGUSD",
                    friendly_name="Silver/USD",
                    buy_price_usd=100.0,
                    sell_price_usd=100.0 + pnl,
                    pnl_usd=pnl,
                    closed_at_utc=datetime(2026, 12, 9, 12 + idx, 0, tzinfo=timezone.utc),
                    direction="BUY",
                )
            silver_sc = reloaded.scorecard("frxXAGUSD")
            self.assertEqual(silver_sc.tier, "PROBATION")
            self.assertEqual(silver_sc.allocation_mult, 0.50)
            self.assertLess(silver_sc.priority_weight, 0.0)
            self.assertTrue(any(tc["symbol"] == "frxXAGUSD" and tc["new_tier"] == "PROBATION" for tc in reloaded.data["tier_changes"]))

            # 3. Promotion to LEADER (1.00x, +priority) after 8 strong trades
            gold_trades = [
                {"symbol": "frxXAUUSD", "status": "CLOSED", "pnl_usd": 180.0 if i % 2 == 0 else -100.0, "r_multiple": 1.8 if i % 2 == 0 else -1.0}
                for i in range(8)
            ]
            gold_sc = compute_market_scorecard("frxXAUUSD", gold_trades)
            self.assertEqual(gold_sc.tier, "LEADER")
            self.assertEqual(gold_sc.allocation_mult, 1.00)
            self.assertGreater(gold_sc.priority_weight, 0.0)

            # 4. Weekly Sunday audit fires once per ISO week and deduplicates
            sun_18 = datetime(2026, 12, 13, 18, 7, tzinfo=timezone.utc)
            audit1 = reloaded.maybe_build_weekly_audit(sun_18, mode="observe", symbols=["1HZ100V", "frxXAGUSD"])
            self.assertIsNotNone(audit1)
            self.assertIn("AURUM WEEKLY LEARNING AUDIT", audit1)
            audit2 = reloaded.maybe_build_weekly_audit(sun_18 + timedelta(minutes=15), mode="observe", symbols=["1HZ100V", "frxXAGUSD"])
            self.assertIsNone(audit2)

    def test_http_server_and_auditor_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_test_config(tmp, provider="mock", port=0)
            store = AuditStore(cfg.db_path)
            advisor = AureliusAdvisor(cfg, store=store, news_guard=NewsGuard(enabled=False))
            server = create_server(cfg, advisor=advisor)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. Health check
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")
                    self.assertEqual(health["advisor"], "AURELIUS")

                # 2. Advise endpoint (simulating MT5 WebRequest)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/advise",
                    data=json.dumps(
                        {"symbol": "XAUUSD", "h4_trend": "BEAR", "h1_trend": "BEAR", "adx_m15": 26.0, "spread_pips": 2.0}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Aurum-Secret": "test-secret-123"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    verdict = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(verdict["allowed_direction"], "SHORT_ONLY")
                    self.assertFalse(verdict["block_new_trades"])

                # 3. Log a closed trade and run Auditor
                trade_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/log_trade",
                    data=json.dumps(
                        {
                            "ticket": "90001",
                            "symbol": "XAUUSD",
                            "strategy": "trend_pullback",
                            "direction": "SELL",
                            "open_time_utc": datetime.now(timezone.utc).isoformat(),
                            "close_time_utc": datetime.now(timezone.utc).isoformat(),
                            "entry_price": 2660.0,
                            "stop_loss": 2665.0,
                            "take_profit": 2651.0,
                            "exit_price": 2651.0,
                            "lots": 0.02,
                            "pnl_usd": 18.0,
                            "r_multiple": 1.8,
                            "exit_reason": "TP",
                            "advisor_decision_id": verdict["decision_id"],
                            "ai_aligned": True,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Aurum-Secret": "test-secret-123"},
                    method="POST",
                )
                with urllib.request.urlopen(trade_req, timeout=5) as resp:
                    logged = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(logged["status"], "logged")

                report = build_audit_report(store, days=7)
                self.assertEqual(report["overall"]["trades"], 1)
                self.assertEqual(report["ab_comparison"]["ai_aligned"]["win_rate_pct"], 100.0)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
