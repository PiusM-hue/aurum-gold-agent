"""Stateless Multi-Asset Cloud Autonomous Runner for GitHub Actions + Deriv + AURELIUS.

Scans Watchlist B (9 confirmed Deriv Multiplier derivatives — $0/month on Demo & Live!):
- Metals (Mon-Fri 07-19 UTC)    : frxXAUUSD (Gold), frxXAGUSD (Silver)
- Forex (Mon-Fri 07-19 UTC)     : frxEURUSD, frxGBPUSD, frxUSDJPY
- Crypto (24/7 incl. weekends)  : cryBTCUSD (BTC), cryETHUSD (ETH)
- Synthetics (24/7)             : 1HZ75V (Vol 75 1s), 1HZ100V (Vol 100 1s)

Smart cost & quality architecture:
1. Protects all open positions with Auto-Breakeven SL tightening (>= 0.8R profit)
2. Enforces global Daily Max Drawdown Shield (2.5%), Post-Loss Cooldown, and Max 2 open positions
3. Deterministically pre-screens M15 candles across all active symbols ($0 LLM cost)
4. Calls AURELIUS (Gemini + NewsGuard) ONLY when an instrument prints a genuine A+ setup
5. Executes guaranteed-risk MULTUP/MULTDOWN with 1.8R TP and sends instant Telegram alert!
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from aurum.alchemist.auditor import send_notifications
from aurum.alchemist.data import adx, atr, ema, rsi
from aurum.alchemist.strategies import get_all_strategies
from aurum.aurelius.advisor import AureliusAdvisor
from aurum.aurelius.memory import MemoryLedger
from aurum.aurelius.news_guard import NewsGuard
from aurum.cloud.deriv_client import DerivClient
from aurum.config import AurumConfig


def compute_shield_sl_update(
    *,
    stake_usd: float,
    current_sl_usd: float | None,
    profit_usd: float,
    auto_breakeven_r: float = 0.8,
    step_half_r: float = 0.5,
    news_blackout_active: bool = False,
    min_stop_loss_usd: float | None = None,
) -> tuple[float, str] | None:
    """Return (new_stop_loss_usd, label) if Stepped Risk Shield should tighten SL, else None.

    Uses initial stake_usd as the fixed 1.0R reference so tightening SL at +0.5R
    never shifts the +0.8R Breakeven threshold. Respects Deriv's per-contract
    minimum stop-loss floor when provided.
    """
    be_sl = round(max(0.50, min_stop_loss_usd or 0.50), 2)
    if stake_usd <= be_sl + 0.05:
        return None
    cur_sl = stake_usd if current_sl_usd is None else current_sl_usd

    # 1. Pre-News Breakeven Guard (protect green USD-linked trades before CPI/NFP/FOMC)
    if news_blackout_active and profit_usd >= stake_usd * 0.40 and cur_sl > be_sl + 0.05:
        return be_sl, "PRE-NEWS BREAKEVEN LOCK"

    # 2. Full Breakeven Lock at +0.8R
    if profit_usd >= stake_usd * auto_breakeven_r and cur_sl > be_sl + 0.05:
        return be_sl, "BREAKEVEN LOCK (+0.8R)"

    # 3. Stepped Half-Risk Shield at +0.5R (cuts worst-case loss in half)
    half_sl = round(max(be_sl, stake_usd * 0.50), 2)
    if profit_usd >= stake_usd * step_half_r and cur_sl > half_sl + 0.05:
        return half_sl, "STEPPED RISK SHIELD (+0.5R -> -0.5R SL)"

    return None


SYMBOL_META: dict[str, tuple[str, bool, bool]] = {
    # symbol: (friendly_name, is_24_7, is_usd_news_sensitive)
    "frxXAUUSD": ("Gold/USD", False, True),
    "frxXAGUSD": ("Silver/USD", False, True),
    "cryBTCUSD": ("BTC/USD", True, True),
    "cryETHUSD": ("ETH/USD", True, True),
    "frxEURUSD": ("EUR/USD", False, True),
    "frxGBPUSD": ("GBP/USD", False, True),
    "frxUSDJPY": ("USD/JPY", False, True),
    "1HZ75V": ("Volatility 75 (1s)", True, False),
    "1HZ100V": ("Volatility 100 (1s)", True, False),
}


def _is_symbol_active_now(symbol: str, now_utc: datetime, ignore_session: bool) -> bool:
    if ignore_session:
        return True
    _, is_24_7, _ = SYMBOL_META.get(symbol, (symbol, False, True))
    if is_24_7:
        return True
    # Real-world Forex & Metals: Mon-Fri active London + NY sessions (07:00 - 19:00 UTC)
    if now_utc.weekday() >= 5:
        return False
    return 7 <= now_utc.hour <= 19


def _trend_label(fast: float, slow: float) -> str:
    if fast > slow:
        return "BULL"
    if fast < slow:
        return "BEAR"
    return "NEUTRAL"


def _symbol_from_shortcode(shortcode: str) -> tuple[str, str]:
    for sym, meta in SYMBOL_META.items():
        if sym in shortcode:
            return sym, meta[0]
    fallback = shortcode[:24] or "UNKNOWN"
    return fallback, fallback


async def run_cycle(*, dry_run: bool = False, ignore_session: bool = False) -> dict[str, Any]:
    cfg = AurumConfig.load()
    now = datetime.now(timezone.utc)
    memory_mode = cfg.memory_mode if cfg.memory_mode in {"observe", "active", "off"} else "observe"
    ledger = MemoryLedger(cfg.memory_path) if memory_mode != "off" else None

    if not cfg.deriv_api_token:
        raise RuntimeError("DERIV_API_TOKEN is missing. Add it to .env or GitHub Repository Secrets.")

    watchlist = list(cfg.deriv_watchlist)
    active_symbols = [s for s in watchlist if _is_symbol_active_now(s, now, ignore_session)]
    if not active_symbols:
        print(f"[{cfg.project_name} CLOUD] No watchlist symbols active at {now.strftime('%a %H:%M UTC')}.")
        return {"status": "NO_ACTIVE_SYMBOLS"}

    try:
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
                f"Balance: ${acct.balance:.2f} {acct.currency} | Scanning {len(active_symbols)}/{len(watchlist)} markets | "
                f"Memory: {memory_mode.upper()}"
            )

            # 1. Fetch recent & today's closed trades, reconcile persistent memory, & alert Telegram
            day_start_utc = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
            closed_recent = await client.get_recent_closed_trades(days=7, symbol=None)
            closed_today = [
                t for t in closed_recent if t["sell_time_utc"] is not None and t["sell_time_utc"] >= day_start_utc
            ]
            today_pnl = round(sum(float(t["pnl_usd"]) for t in closed_today), 2)
            last_loss_utc = next(
                (t["sell_time_utc"] for t in closed_today if float(t["pnl_usd"]) < 0 and t["sell_time_utc"]),
                None,
            )

            if ledger is not None:
                # Reconcile chronologically (oldest first) so rolling stats & lessons stay exact
                for tx in reversed(closed_recent):
                    cid = tx.get("contract_id")
                    if cid is None:
                        continue
                    sym_code, sym_name = _symbol_from_shortcode(tx["shortcode"])
                    direction = "BUY" if "MULTUP" in tx["shortcode"] else ("SELL" if "MULTDOWN" in tx["shortcode"] else "UNKNOWN")
                    rec = ledger.reconcile_closed_trade(
                        cfg=cfg,
                        contract_id=cid,
                        symbol=sym_code,
                        friendly_name=sym_name,
                        buy_price_usd=float(tx["buy_price"]),
                        sell_price_usd=float(tx["sell_price"]),
                        pnl_usd=float(tx["pnl_usd"]),
                        closed_at_utc=tx.get("sell_time_utc"),
                        direction=direction,
                    )
                    if rec is not None:
                        sell_dt = tx.get("sell_time_utc")
                        is_recent = sell_dt is not None and (now - sell_dt) <= timedelta(hours=24)
                        sc = rec["scorecard"]
                        tier_line = (
                            f"Memory Tier ({memory_mode.upper()}): {sc.tier} ({sc.allocation_mult:.2f}x | "
                            f"{sc.closed_trades}T PF={sc.profit_factor:.2f})"
                        )
                        if rec["tier_changed"] is not None:
                            tc = rec["tier_changed"]
                            tier_line = (
                                f"TIER SHIFT ({memory_mode.upper()}): {tc['old_tier']} ({tc['old_mult']:.2f}x) -> "
                                f"{tc['new_tier']} ({tc['new_mult']:.2f}x)"
                            )
                        close_msg = (
                            f"[{cfg.project_name} {mode_tag}] TRADE CLOSED: {rec['outcome']} ({rec['pnl_usd']:+.2f} USD | {rec['r_multiple']:+.2f}R)\n"
                            f"Market: {sym_name} ({sym_code}) (#{cid})\n"
                            f"Stake: ${tx['buy_price']:.2f} -> Payout: ${tx['sell_price']:.2f}\n"
                            f"Balance: ${acct.balance:.2f} | Today Net PnL: ${today_pnl:+.2f}\n"
                            f"Lesson: {rec['lesson']}\n"
                            f"{tier_line}"
                        )
                        print(" ", close_msg.replace("\n", " | "))
                        if is_recent and not dry_run:
                            send_notifications(cfg, close_msg)
            else:
                recent_window_min = 16 if (now.weekday() < 5 and 7 <= now.hour <= 19) else 62
                for tx in closed_today:
                    sell_dt = tx.get("sell_time_utc")
                    if sell_dt is not None and (now - sell_dt) <= timedelta(minutes=recent_window_min):
                        pnl = float(tx["pnl_usd"])
                        outcome = "WIN" if pnl > 0 else ("BREAKEVEN" if pnl == 0 else "LOSS")
                        sym_code, sym_name = _symbol_from_shortcode(tx["shortcode"])
                        close_msg = (
                            f"[{cfg.project_name} {mode_tag}] TRADE CLOSED: {outcome} ({pnl:+.2f} USD)\n"
                            f"Market: {sym_name} ({sym_code}) (#{tx['contract_id']})\n"
                            f"Stake: ${tx['buy_price']:.2f} -> Payout: ${tx['sell_price']:.2f}\n"
                            f"Balance: ${acct.balance:.2f} | Today Net PnL: ${today_pnl:+.2f}"
                        )
                        print(" ", close_msg.replace("\n", " | "))
                        send_notifications(cfg, close_msg)

            # 2. Manage ALL existing open positions (Stepped Risk Shield + Pre-News BE Guard)
            news_guard = NewsGuard(
                enabled=cfg.news_guard_enabled,
                calendar_url=cfg.news_calendar_url,
                before_minutes=cfg.news_blackout_before_min,
                after_minutes=cfg.news_blackout_after_min,
            )
            usd_news_blocked = news_guard.check(now).blocked

            open_contracts = await client.get_open_contracts(symbol=None)
            open_symbols: set[str] = set()
            for c in open_contracts:
                open_symbols.add(c.symbol)
                name, _, usd_news_sensitive = SYMBOL_META.get(c.symbol, (c.symbol, True, False))
                cur_sl = c.stop_loss if c.stop_loss is not None else c.buy_price
                print(
                    f"  [OPEN] #{c.contract_id} {name} ({c.symbol}) {c.contract_type} | "
                    f"Stake=${c.buy_price:.2f} | PnL=${c.profit:+.2f} | SL=${cur_sl:.2f}"
                )
                shield_action = compute_shield_sl_update(
                    stake_usd=c.buy_price,
                    current_sl_usd=c.stop_loss,
                    profit_usd=c.profit,
                    auto_breakeven_r=cfg.auto_breakeven_r,
                    step_half_r=0.5,
                    news_blackout_active=(usd_news_blocked and usd_news_sensitive),
                    min_stop_loss_usd=c.min_stop_loss,
                )
                if shield_action is not None:
                    new_sl, shield_label = shield_action
                    applied_sl = new_sl
                    if not dry_run:
                        try:
                            upd_resp = await client.tighten_stop_loss(
                                contract_id=c.contract_id,
                                new_stop_loss_usd=new_sl,
                                take_profit_usd=c.take_profit,
                                current_stop_loss_usd=cur_sl,
                            )
                            if upd_resp.get("_skipped_already_at_min"):
                                print(
                                    f"  [SHIELD] #{c.contract_id} SL (${cur_sl:.2f}) already at Deriv minimum floor."
                                )
                                continue
                            applied_sl = float(upd_resp.get("_applied_stop_loss_usd", new_sl))
                        except Exception as exc:
                            print(
                                f"  [SHIELD WARN] Could not tighten SL on #{c.contract_id} ({c.symbol}): {exc}"
                            )
                            continue
                    msg = (
                        f"[{cfg.project_name} {mode_tag}] {shield_label} on {name} (#{c.contract_id})\n"
                        f"Tightened SL: ${cur_sl:.2f} -> ${applied_sl:.2f} at floating PnL ${c.profit:+.2f}"
                    )
                    print(" ", msg.replace("\n", " | "))
                    send_notifications(cfg, msg)

            # Always-on London Open (07:00-07:14 UTC) & End-of-Day NY Close (19:00-19:14 UTC) Telegram Summary
            if now.weekday() < 5 and now.hour in {7, 19} and now.minute < 15:
                wins_n = sum(1 for t in closed_today if float(t["pnl_usd"]) > 0)
                losses_n = sum(1 for t in closed_today if float(t["pnl_usd"]) < 0)
                title = "London Open Pulse" if now.hour == 7 else "End-of-Day NY Close Recap"
                recap_body = (
                    f"[{cfg.project_name} {mode_tag}] {title}\n"
                    f"Balance: ${acct.balance:.2f} | Today PnL: ${today_pnl:+.2f}\n"
                    f"Today Closed: {len(closed_today)} ({wins_n}W / {losses_n}L) | Open Now: {len(open_contracts)}"
                )
                if now.hour == 19 and ledger is not None:
                    recap_body += "\n" + ledger.format_daily_learning_recap(now.strftime("%Y-%m-%d"), mode=memory_mode)
                if not dry_run:
                    send_notifications(cfg, recap_body)

            # Weekly Sunday Evening Learning Audit (deduplicated per ISO week)
            if ledger is not None:
                weekly_msg = ledger.maybe_build_weekly_audit(now, mode=memory_mode, symbols=watchlist)
                if weekly_msg:
                    print(" ", weekly_msg.replace("\n", " | "))
                    if not dry_run:
                        send_notifications(cfg, weekly_msg)

            if len(open_contracts) >= cfg.deriv_max_open_positions:
                print(
                    f"[MIDAS SHIELD] Portfolio cap reached ({len(open_contracts)}/{cfg.deriv_max_open_positions} open). "
                    "Holding current trades."
                )
                return {"status": "PORTFOLIO_CAP_REACHED", "open_positions": len(open_contracts)}

            # 3. Global Daily Max Drawdown Kill-Switch & Post-Loss Cooldown
            max_loss_usd = acct.balance * (cfg.daily_max_drawdown_pct / 100.0)
            if today_pnl <= -max_loss_usd and max_loss_usd > 0:
                print(
                    f"[MIDAS SHIELD] Global daily DD kill-switch active (today PnL=${today_pnl:.2f} <= -${max_loss_usd:.2f})."
                )
                return {"status": "DAILY_DD_HALTED", "today_pnl": today_pnl}

            if last_loss_utc is not None and (now - last_loss_utc) < timedelta(minutes=cfg.cooldown_after_loss_min):
                mins_left = cfg.cooldown_after_loss_min - int((now - last_loss_utc).total_seconds() // 60)
                print(f"[MIDAS SHIELD] Post-loss cooldown active ({mins_left}m remaining).")
                return {"status": "COOLDOWN_ACTIVE", "minutes_left": mins_left}

            # 4. Deterministic Fast Pre-Screen Across All Active Markets ($0 LLM cost!)
            candidates: list[tuple[float, str, Any, list[Any]]] = []
            for sym in active_symbols:
                if sym in open_symbols:
                    print(f"  [SCAN] {sym:<10} | SKIP (already open)")
                    continue
                try:
                    m15_all = await client.fetch_candles(sym, granularity=900, count=500)
                except Exception as exc:
                    print(f"  [SCAN] {sym:<10} | DATA ERR ({str(exc)[:60]})")
                    continue

                if len(m15_all) < 220:
                    print(f"  [SCAN] {sym:<10} | SKIP (insufficient bars: {len(m15_all)})")
                    continue

                m15 = m15_all[:-1]  # strictly closed candles
                best_sig = None
                for strat in get_all_strategies():
                    if hasattr(strat, "enforce_session"):
                        strat.enforce_session = False
                    signals = strat.generate_signals(m15)
                    cand = signals.get(len(m15) - 1) or signals.get(len(m15) - 2)
                    if cand is not None and (best_sig is None or cand.confluence_score > best_sig.confluence_score):
                        best_sig = cand
                sig = best_sig
                cur_adx = adx(m15, 14)[-1]
                cur_rsi = rsi([c.close for c in m15], 14)[-1]

                if sig is None:
                    print(
                        f"  [SCAN] {sym:<10} | Close={m15[-1].close:<10} | ADX={cur_adx:4.1f} | "
                        f"RSI={cur_rsi:4.1f} | no A+ setup"
                    )
                else:
                    rank_score = sig.confluence_score
                    if ledger is not None and memory_mode == "active":
                        rank_score += ledger.scorecard(sym).priority_weight
                    print(
                        f"  [SCAN] {sym:<10} | Close={m15[-1].close:<10} | ADX={cur_adx:4.1f} | "
                        f"RSI={cur_rsi:4.1f} | >>> A+ {sig.direction} CANDIDATE ({sig.strategy}, score={sig.confluence_score:.2f})"
                    )
                    candidates.append((rank_score, sym, sig, m15))

            if not candidates:
                print(
                    f"[MIDAS] Scanned {len(active_symbols)} markets cleanly — 0 A+ setups right now (0 Gemini calls used)."
                )
                return {"status": "NO_SETUPS", "scanned": len(active_symbols)}

            # Rank candidates (by confluence + LEADER/PROBATION priority in active mode) and evaluate with AURELIUS
            candidates.sort(key=lambda item: item[0], reverse=True)
            advisor = AureliusAdvisor(cfg)
            opened: list[dict[str, Any]] = []
            slots_left = cfg.deriv_max_open_positions - len(open_contracts)

            for _, sym, sig, m15 in candidates:
                if slots_left <= 0:
                    break
                name, _, usd_news_sensitive = SYMBOL_META.get(sym, (sym, True, True))
                h1 = (await client.fetch_candles(sym, granularity=3600, count=300))[:-1]
                h4 = (await client.fetch_candles(sym, granularity=14400, count=300))[:-1]
                h1_trend = _trend_label(ema([c.close for c in h1], 20)[-1], ema([c.close for c in h1], 50)[-1])
                h4_trend = _trend_label(ema([c.close for c in h4], 20)[-1], ema([c.close for c in h4], 50)[-1])

                snapshot: dict[str, Any] = {
                    "symbol": f"{name} ({sym})",
                    "timeframe": "M15",
                    "price": m15[-1].close,
                    "h4_trend": h4_trend,
                    "h1_trend": h1_trend,
                    "atr_m15": round(atr(m15, 14)[-1], 5),
                    "adx_m15": round(adx(m15, 14)[-1], 2),
                    "rsi_m15": round(rsi([c.close for c in m15], 14)[-1], 2),
                    "candidate_direction": sig.direction,
                    "open_positions": len(open_contracts) + len(opened),
                    "daily_pnl_pct": round((today_pnl / acct.balance) * 100.0, 2) if acct.balance > 0 else 0.0,
                }
                sc = ledger.scorecard(sym) if ledger is not None else None
                if ledger is not None:
                    print(f"  [MEMORY :: {sym}] {ledger.shadow_advisory_note(sym, mode=memory_mode)}")
                    if memory_mode == "active":
                        snapshot["symbol_memory"] = ledger.build_symbol_memory_brief(sym)

                verdict = advisor.advise(
                    snapshot,
                    force_refresh=True,
                    now_utc=now,
                    skip_news_guard=not usd_news_sensitive,
                )
                print(
                    f"  [AURELIUS #{verdict.decision_id} :: {sym}] {verdict.regime} | {verdict.allowed_direction} | "
                    f"Risk x{verdict.risk_multiplier:.2f} | {verdict.reason}"
                )

                allowed = (
                    not verdict.block_new_trades
                    and verdict.risk_multiplier > 0.0
                    and (
                        verdict.allowed_direction == "BOTH"
                        or (sig.direction == "BUY" and verdict.allowed_direction == "LONG_ONLY")
                        or (sig.direction == "SELL" and verdict.allowed_direction == "SHORT_ONLY")
                    )
                )
                if not allowed:
                    print(f"  [VETO] {sym} {sig.direction} blocked by AURELIUS ({verdict.allowed_direction}).")
                    continue

                alloc_mult = sc.allocation_mult if (sc is not None and memory_mode == "active") else 1.0
                combined_mult = min(1.0, verdict.risk_multiplier * alloc_mult)
                effective_risk_pct = cfg.risk_per_trade_pct * combined_mult
                stake_usd = round(max(1.0, acct.balance * (effective_risk_pct / 100.0)), 2)
                stop_loss_usd = stake_usd
                take_profit_usd = round(stake_usd * 1.8, 2)
                multiplier = await client.choose_multiplier(sym, desired=cfg.deriv_multiplier)

                if dry_run:
                    print(
                        f"  [DRY-RUN] Would open {sig.direction} {name} ({sym}) | "
                        f"Stake=${stake_usd:.2f} x{multiplier} | SL=${stop_loss_usd:.2f} TP=${take_profit_usd:.2f}"
                    )
                    opened.append({"symbol": sym, "direction": sig.direction, "dry_run": True})
                    slots_left -= 1
                    continue

                buy = await client.open_multiplier_trade(
                    symbol=sym,
                    direction=sig.direction,
                    stake_usd=stake_usd,
                    multiplier=multiplier,
                    stop_loss_usd=stop_loss_usd,
                    take_profit_usd=take_profit_usd,
                    currency=acct.currency,
                )
                cid = buy.get("contract_id")
                if ledger is not None and cid is not None:
                    ledger.record_open_trade(
                        contract_id=cid,
                        symbol=sym,
                        friendly_name=name,
                        direction=sig.direction,
                        stake_usd=stake_usd,
                        multiplier=multiplier,
                        entry_price=m15[-1].close,
                        snapshot=snapshot,
                        setup_reason=sig.reason,
                        confluence_score=sig.confluence_score,
                        aurelius_regime=verdict.regime,
                        aurelius_reason=verdict.reason,
                        aurelius_risk_mult=verdict.risk_multiplier,
                        memory_mode=memory_mode,
                        opened_at_utc=now,
                    )
                mem_line = (
                    f"\nMemory: {ledger.shadow_advisory_note(sym, mode=memory_mode)}"
                    if ledger is not None
                    else ""
                )
                msg = (
                    f"[{cfg.project_name} {mode_tag}] OPENED {sig.direction} {name} ({sym}) #{cid}\n"
                    f"Stake: ${stake_usd:.2f} (x{multiplier}) | SL: ${stop_loss_usd:.2f} | TP: ${take_profit_usd:.2f}\n"
                    f"Setup: {sig.reason}\n"
                    f"AURELIUS: {verdict.regime} — {verdict.reason}{mem_line}"
                )
                print(" ", msg.replace("\n", " | "))
                send_notifications(cfg, msg)
                opened.append({"symbol": sym, "contract_id": cid, "direction": sig.direction, "stake_usd": stake_usd})
                slots_left -= 1

            return {"status": "OPENED" if opened else "CANDIDATES_VETOED", "opened": opened, "scanned": len(active_symbols)}
    finally:
        if ledger is not None and ledger.dirty and not dry_run:
            ledger.save()


def main() -> None:
    parser = argparse.ArgumentParser(description="Project AURUM — Multi-Asset Cloud Deriv Runner")
    parser.add_argument("--dry-run", action="store_true", help="Analyze & signal without placing orders")
    parser.add_argument("--ignore-session", action="store_true", help="Scan all 9 markets regardless of UTC hour")
    args = parser.parse_args()
    asyncio.run(run_cycle(dry_run=args.dry_run, ignore_session=args.ignore_session))


if __name__ == "__main__":
    main()
