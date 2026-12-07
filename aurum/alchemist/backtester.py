"""Realistic event-driven Gold (XAUUSD) backtester with Shield guardrails.

Models:
- Broker spread + commission + slippage
- Fixed % equity risk sizing (0.01-lot increments, 100 oz per standard XAUUSD lot)
- Hard Stop-Loss and Take-Profit on every order (zero averaging / martingale)
- Auto-Breakeven stop lock once price reaches `auto_breakeven_r`
- Max 1 active trade at a time (uncapped daily trade count!)
- Post-loss cooldown & Daily Max Drawdown kill-switch
- Conservative intrabar fill order (if SL & TP both inside bar, SL fills first)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from aurum.alchemist.data import Candle
from aurum.alchemist.strategies import Signal, Strategy


@dataclass
class BacktestConfig:
    initial_balance: float = 1000.0
    risk_per_trade_pct: float = 1.0
    daily_max_drawdown_pct: float = 2.5
    max_spread_pips: float = 3.5
    commission_per_lot_usd: float = 7.0  # Round-turn raw ECN commission
    slippage_pips: float = 0.3
    auto_breakeven_r: float = 0.8
    breakeven_lock_pips: float = 1.0
    cooldown_after_loss_min: int = 20
    contract_size_oz: float = 100.0  # 1.00 XAUUSD lot = 100 troy oz ($10/pip)
    min_lot: float = 0.01
    max_lot: float = 10.0


@dataclass
class SimulatedTrade:
    strategy: str
    direction: str
    open_time: datetime
    close_time: datetime
    entry_price: float
    stop_loss: float
    take_profit: float
    exit_price: float
    lots: float
    pnl_usd: float
    r_multiple: float
    exit_reason: str
    moved_to_be: bool


@dataclass
class BacktestResult:
    strategy: str
    trades: list[SimulatedTrade] = field(default_factory=list)
    final_balance: float = 0.0
    metrics: dict[str, Any] = field(default_factory=dict)


def _round_lot(raw_lots: float, min_lot: float, max_lot: float) -> float:
    clamped = max(min_lot, min(max_lot, raw_lots))
    return math.floor(clamped * 100.0) / 100.0


import math  # noqa: E402


def run_backtest(
    candles: list[Candle],
    strategy: Strategy,
    cfg: BacktestConfig | None = None,
) -> BacktestResult:
    cfg = cfg or BacktestConfig()
    signals = strategy.generate_signals(candles)

    balance = cfg.initial_balance
    peak_balance = balance
    max_dd_pct = 0.0

    open_pos: dict[str, Any] | None = None
    trades: list[SimulatedTrade] = []

    current_day: str | None = None
    day_start_balance = balance
    daily_halted = False
    cooldown_until: datetime | None = None

    # 1 pip on XAUUSD = $0.10 price move (10 points on 2-decimal quotes)
    pip_value_price = 0.10

    for i, bar in enumerate(candles):
        day = bar.timestamp.strftime("%Y-%m-%d")
        if day != current_day:
            current_day = day
            day_start_balance = balance
            daily_halted = False

        # 1. Manage open position on current bar
        if open_pos is not None:
            direction = open_pos["direction"]
            entry = open_pos["entry"]
            sl = open_pos["sl"]
            tp = open_pos["tp"]
            initial_risk = open_pos["initial_risk"]
            lots = open_pos["lots"]

            exit_price: float | None = None
            exit_reason: str | None = None

            if direction == "BUY":
                # Conservative: check SL hit before TP
                if bar.low <= sl:
                    exit_price = sl - cfg.slippage_pips * pip_value_price
                    exit_reason = "BE" if open_pos["moved_to_be"] else "SL"
                elif bar.high >= tp:
                    exit_price = tp
                    exit_reason = "TP"
                elif not open_pos["moved_to_be"] and bar.high >= entry + initial_risk * cfg.auto_breakeven_r:
                    open_pos["sl"] = entry + cfg.breakeven_lock_pips * pip_value_price
                    open_pos["moved_to_be"] = True
            else:  # SELL
                if bar.high >= sl:
                    exit_price = sl + cfg.slippage_pips * pip_value_price
                    exit_reason = "BE" if open_pos["moved_to_be"] else "SL"
                elif bar.low <= tp:
                    exit_price = tp
                    exit_reason = "TP"
                elif not open_pos["moved_to_be"] and bar.low <= entry - initial_risk * cfg.auto_breakeven_r:
                    open_pos["sl"] = entry - cfg.breakeven_lock_pips * pip_value_price
                    open_pos["moved_to_be"] = True

            if exit_price is not None and exit_reason is not None:
                price_diff = (exit_price - entry) if direction == "BUY" else (entry - exit_price)
                gross_pnl = price_diff * cfg.contract_size_oz * lots
                commission = cfg.commission_per_lot_usd * lots
                net_pnl = gross_pnl - commission
                risk_usd = initial_risk * cfg.contract_size_oz * lots
                r_mult = net_pnl / risk_usd if risk_usd > 0 else 0.0

                balance += net_pnl
                peak_balance = max(peak_balance, balance)
                dd_pct = ((peak_balance - balance) / peak_balance * 100.0) if peak_balance > 0 else 0.0
                max_dd_pct = max(max_dd_pct, dd_pct)

                trades.append(
                    SimulatedTrade(
                        strategy=strategy.name,
                        direction=direction,
                        open_time=open_pos["open_time"],
                        close_time=bar.timestamp,
                        entry_price=round(entry, 2),
                        stop_loss=round(open_pos["initial_sl"], 2),
                        take_profit=round(tp, 2),
                        exit_price=round(exit_price, 2),
                        lots=lots,
                        pnl_usd=round(net_pnl, 2),
                        r_multiple=round(r_mult, 3),
                        exit_reason=exit_reason,
                        moved_to_be=open_pos["moved_to_be"],
                    )
                )

                if net_pnl < 0:
                    cooldown_until = bar.timestamp + timedelta(minutes=cfg.cooldown_after_loss_min)

                day_dd_pct = (
                    (day_start_balance - balance) / day_start_balance * 100.0
                    if day_start_balance > 0
                    else 0.0
                )
                if day_dd_pct >= cfg.daily_max_drawdown_pct:
                    daily_halted = True

                open_pos = None

        # 2. Evaluate new signal at bar close (execute at next bar open to prevent lookahead)
        if open_pos is None and not daily_halted and i in signals and (i + 1) < len(candles):
            next_bar = candles[i + 1]
            if cooldown_until is not None and next_bar.timestamp < cooldown_until:
                continue

            spread_pips = next_bar.spread_points / 10.0
            if spread_pips > cfg.max_spread_pips:
                continue

            sig: Signal = signals[i]
            half_spread = (spread_pips * pip_value_price) / 2.0
            slip = cfg.slippage_pips * pip_value_price

            if sig.direction == "BUY":
                exec_entry = next_bar.open + half_spread + slip
                risk_price = exec_entry - sig.stop_loss
            else:
                exec_entry = next_bar.open - half_spread - slip
                risk_price = sig.stop_loss - exec_entry

            if risk_price <= 0.30:
                continue

            risk_usd = balance * (cfg.risk_per_trade_pct / 100.0)
            raw_lots = risk_usd / (risk_price * cfg.contract_size_oz)
            lots = _round_lot(raw_lots, cfg.min_lot, cfg.max_lot)
            if lots < cfg.min_lot:
                continue

            open_pos = {
                "direction": sig.direction,
                "open_time": next_bar.timestamp,
                "entry": exec_entry,
                "sl": sig.stop_loss,
                "initial_sl": sig.stop_loss,
                "tp": sig.take_profit,
                "initial_risk": risk_price,
                "lots": lots,
                "moved_to_be": False,
            }

    metrics = _compute_metrics(trades, cfg.initial_balance, balance, max_dd_pct, candles)
    return BacktestResult(strategy=strategy.name, trades=trades, final_balance=round(balance, 2), metrics=metrics)


def _compute_metrics(
    trades: list[SimulatedTrade],
    initial_balance: float,
    final_balance: float,
    max_dd_pct: float,
    candles: list[Candle],
) -> dict[str, Any]:
    total = len(trades)
    if total == 0:
        return {
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "breakevens": 0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "expectancy_r": 0.0,
            "avg_pnl_usd": 0.0,
            "net_pnl_usd": 0.0,
            "net_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "max_consec_losses": 0,
            "avg_trades_per_day": 0.0,
        }

    wins = [t for t in trades if t.pnl_usd > 0]
    losses = [t for t in trades if t.pnl_usd < 0]
    bes = [t for t in trades if t.exit_reason == "BE"]

    gross_profit = sum(t.pnl_usd for t in wins)
    gross_loss = abs(sum(t.pnl_usd for t in losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.9 if gross_profit > 0 else 0.0)

    max_consec_losses = 0
    cur_streak = 0
    for t in trades:
        if t.pnl_usd < 0:
            cur_streak += 1
            max_consec_losses = max(max_consec_losses, cur_streak)
        else:
            cur_streak = 0

    unique_days = len({c.timestamp.strftime("%Y-%m-%d") for c in candles}) or 1
    net_pnl = final_balance - initial_balance

    return {
        "total_trades": total,
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(bes),
        "win_rate_pct": round(len(wins) / total * 100.0, 2),
        "profit_factor": round(profit_factor, 2),
        "expectancy_r": round(sum(t.r_multiple for t in trades) / total, 3),
        "avg_pnl_usd": round(net_pnl / total, 2),
        "net_pnl_usd": round(net_pnl, 2),
        "net_return_pct": round((net_pnl / initial_balance) * 100.0, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "max_consec_losses": max_consec_losses,
        "avg_trades_per_day": round(total / unique_days, 2),
    }
