"""Stateless 15-minute Cloud Autonomous Runner for GitHub Actions + Deriv + AURELIUS.

Runs every 15 minutes on GitHub Actions ($0/month forever on Demo & Live!):
1. Authorizes Deriv (enforces DERIV_ALLOW_LIVE safety lock)
2. Enforces Gold Session Window, Daily Max Drawdown Shield, and Post-Loss Cooldown
3. Protects any open contract with Auto-Breakeven SL tightening at >= 0.8R profit
4. Evaluates multi-timeframe Gold structure via AURELIUS (NewsGuard + Gemini)
5. Runs our proven TrendPullbackStrategy on latest closed M15 candle
6. Executes MULTUP / MULTDOWN with guaranteed max-loss stake + 1.8R TP & notifies phone
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from aurum.alchemist.auditor import send_notifications
from aurum.alchemist.data import adx, atr, ema, rsi
from aurum.alchemist.strategies import TrendPullbackStrategy
from aurum.aurelius.advisor import AureliusAdvisor
from aurum.cloud.deriv_client import DerivClient
from aurum.config import AurumConfig


def _trend_label(fast: float, slow: float) -> str:
    if fast > slow:
        return "BULL"
    if fast < slow:
        return "BEAR"
    return "NEUTRAL"


async def run_cycle(*, dry_run: bool = False, ignore_session: bool = False) -> dict[str, Any]:
    cfg = AurumConfig.load()
    now = datetime.now(timezone.utc)

    if not cfg.deriv_api_token:
        raise RuntimeError("DERIV_API_TOKEN is missing. Add it to .env or GitHub Repository Secrets.")

    # Active London + NY Gold liquidity window (07:00 - 19:00 UTC)
    if not ignore_session and not (7 <= now.hour <= 19):
        summary = {"status": "SKIPPED_OUTSIDE_SESSION", "utc_hour": now.hour}
        print(f"[{cfg.project_name} CLOUD] Outside active London/NY Gold session ({now.strftime('%H:%M UTC')}).")
        return summary

    async with DerivClient(
        token=cfg.deriv_api_token,
        app_id=cfg.deriv_app_id,
        allow_live=cfg.deriv_allow_live,
    ) as client:
        assert client.account is not None
        await client.refresh_balance()
        acct = client.account
        mode_tag = "DEMO" if acct.is_virtual else "LIVE"
        print(
            f"[{cfg.project_name} CLOUD] Connected Deriv {mode_tag} ({acct.account_id}) | "
            f"Balance: ${acct.balance:.2f} {acct.currency}"
        )

        # 1. Manage existing open position (Max 1 open trade + Auto-Breakeven protection)
        open_contracts = await client.get_open_contracts(cfg.deriv_symbol)
        if open_contracts:
            c = open_contracts[0]
            risk_ref = c.stop_loss or c.buy_price
            print(
                f"[MIDAS SHIELD] Open {c.contract_type} #{c.contract_id} | "
                f"Stake=${c.buy_price:.2f} | PnL=${c.profit:+.2f} | SL=${risk_ref:.2f}"
            )
            if risk_ref > 0.10 and c.profit >= risk_ref * cfg.auto_breakeven_r and (c.stop_loss is None or c.stop_loss > 0.50):
                if not dry_run:
                    await client.tighten_stop_loss(
                        contract_id=c.contract_id,
                        new_stop_loss_usd=0.50,
                        take_profit_usd=c.take_profit,
                    )
                msg = f"[{cfg.project_name}] Tightened SL on #{c.contract_id} to minimal risk ($0.50) at PnL=${c.profit:+.2f}"
                print(msg)
                send_notifications(cfg, msg)
            return {"status": "HOLDING_OPEN_POSITION", "contract_id": c.contract_id, "profit": c.profit}

        # 2. Daily Max Drawdown Kill-Switch & Post-Loss Cooldown
        today_pnl, last_loss_utc = await client.get_today_pnl_and_last_loss(cfg.deriv_symbol)
        max_loss_usd = acct.balance * (cfg.daily_max_drawdown_pct / 100.0)
        if today_pnl <= -max_loss_usd and max_loss_usd > 0:
            print(f"[MIDAS SHIELD] Daily DD kill-switch active (today PnL=${today_pnl:.2f} <= -${max_loss_usd:.2f}).")
            return {"status": "DAILY_DD_HALTED", "today_pnl": today_pnl}

        if last_loss_utc is not None and (now - last_loss_utc) < timedelta(minutes=cfg.cooldown_after_loss_min):
            mins_left = cfg.cooldown_after_loss_min - int((now - last_loss_utc).total_seconds() // 60)
            print(f"[MIDAS SHIELD] Post-loss cooldown active ({mins_left}m remaining).")
            return {"status": "COOLDOWN_ACTIVE", "minutes_left": mins_left}

        # 3. Fetch live multi-timeframe Gold candles from Deriv
        m15_all = await client.fetch_candles(cfg.deriv_symbol, granularity=900, count=260)
        h1_all = await client.fetch_candles(cfg.deriv_symbol, granularity=3600, count=120)
        h4_all = await client.fetch_candles(cfg.deriv_symbol, granularity=14400, count=220)

        # Drop the currently forming bar (use strictly closed bars -> zero repainting!)
        m15 = m15_all[:-1]
        h1 = h1_all[:-1]
        h4 = h4_all[:-1]

        h1_closes = [c.close for c in h1]
        h4_closes = [c.close for c in h4]
        m15_closes = [c.close for c in m15]

        h1_trend = _trend_label(ema(h1_closes, 20)[-1], ema(h1_closes, 50)[-1])
        h4_trend = _trend_label(ema(h4_closes, 50)[-1], ema(h4_closes, 200)[-1])
        cur_atr = atr(m15, 14)[-1]
        cur_adx = adx(m15, 14)[-1]
        cur_rsi = rsi(m15_closes, 14)[-1]
        last_close = m15[-1].close

        # 4. Ask AURELIUS (NewsGuard + Gemini) for live Regime Verdict
        snapshot = {
            "symbol": cfg.deriv_symbol,
            "timeframe": "M15",
            "price": round(last_close, 2),
            "spread_pips": 2.0,
            "h4_trend": h4_trend,
            "h1_trend": h1_trend,
            "atr_m15": round(cur_atr, 2),
            "adx_m15": round(cur_adx, 2),
            "rsi_m15": round(cur_rsi, 2),
            "open_positions": 0,
            "daily_pnl_pct": round((today_pnl / acct.balance) * 100.0, 2) if acct.balance > 0 else 0.0,
        }
        advisor = AureliusAdvisor(cfg)
        verdict = advisor.advise(snapshot, force_refresh=True, now_utc=now)
        print(
            f"[AURELIUS #{verdict.decision_id}] {verdict.regime} | {verdict.allowed_direction} | "
            f"Risk x{verdict.risk_multiplier:.2f} | {verdict.reason}"
        )

        if verdict.block_new_trades or verdict.allowed_direction == "PAUSE" or verdict.risk_multiplier <= 0.0:
            return {"status": "PAUSED_BY_AURELIUS", "verdict": verdict.to_dict()}

        # 5. Evaluate proven TrendPullbackStrategy on latest closed M15 candle
        strat = TrendPullbackStrategy(rr_ratio=1.8)
        signals = strat.generate_signals(m15)
        last_idx = len(m15) - 1
        sig = signals.get(last_idx)

        if sig is None:
            print(f"[MIDAS] No A+ TrendPullback trigger on latest closed M15 bar ({m15[-1].timestamp.strftime('%H:%M UTC')}).")
            return {"status": "NO_SETUP", "verdict": verdict.to_dict()}

        # Verify direction matches AURELIUS regime filter
        allowed = (
            verdict.allowed_direction == "BOTH"
            or (sig.direction == "BUY" and verdict.allowed_direction == "LONG_ONLY")
            or (sig.direction == "SELL" and verdict.allowed_direction == "SHORT_ONLY")
        )
        if not allowed:
            print(f"[MIDAS] Signal {sig.direction} vetoed by AURELIUS ({verdict.allowed_direction}).")
            return {"status": "VETOED_BY_AURELIUS", "signal": sig.direction, "verdict": verdict.to_dict()}

        # 6. Execute Guaranteed-Risk Multiplier Trade on Deriv
        effective_risk_pct = cfg.risk_per_trade_pct * verdict.risk_multiplier
        stake_usd = round(max(1.0, acct.balance * (effective_risk_pct / 100.0)), 2)
        stop_loss_usd = stake_usd
        take_profit_usd = round(stake_usd * 1.8, 2)
        multiplier = await client.choose_multiplier(cfg.deriv_symbol, desired=cfg.deriv_multiplier)

        if dry_run:
            print(
                f"[DRY-RUN] Would open {sig.direction} {cfg.deriv_symbol} | "
                f"Stake=${stake_usd:.2f} x{multiplier} | SL=${stop_loss_usd:.2f} TP=${take_profit_usd:.2f}"
            )
            return {"status": "DRY_RUN_SIGNAL", "direction": sig.direction, "stake_usd": stake_usd}

        buy = await client.open_multiplier_trade(
            symbol=cfg.deriv_symbol,
            direction=sig.direction,
            stake_usd=stake_usd,
            multiplier=multiplier,
            stop_loss_usd=stop_loss_usd,
            take_profit_usd=take_profit_usd,
            currency=acct.currency,
        )
        cid = buy.get("contract_id")
        msg = (
            f"[{cfg.project_name} {mode_tag}] OPENED {sig.direction} {cfg.deriv_symbol} #{cid}\n"
            f"Stake: ${stake_usd:.2f} (x{multiplier}) | SL: ${stop_loss_usd:.2f} | TP: ${take_profit_usd:.2f}\n"
            f"Setup: {sig.reason}\n"
            f"AURELIUS: {verdict.regime} — {verdict.reason}"
        )
        print(msg)
        send_notifications(cfg, msg)
        return {"status": "TRADE_OPENED", "contract_id": cid, "direction": sig.direction, "stake_usd": stake_usd}


def main() -> None:
    parser = argparse.ArgumentParser(description="Project AURUM — Stateless Cloud Deriv Runner")
    parser.add_argument("--dry-run", action="store_true", help="Analyze & signal without placing orders")
    parser.add_argument("--ignore-session", action="store_true", help="Allow running outside 07-19 UTC for testing")
    args = parser.parse_args()
    asyncio.run(run_cycle(dry_run=args.dry_run, ignore_session=args.ignore_session))


if __name__ == "__main__":
    main()
