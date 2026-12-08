"""ALCHEMIST Quant Lab: Compare 5 Institutional Dynamic Trade-Management Engines on real data.

Tests exact same TrendPullback entries across 5 exit/management policies on 15,000 real
XAUUSD M15 candles (Full 8mo, In-Sample 60%, and Unseen Out-of-Sample 40%).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from aurum.alchemist.data import Candle, atr, ema, load_candles_csv
from aurum.alchemist.strategies import TrendPullbackStrategy


@dataclass(frozen=True)
class ExitPolicy:
    name: str
    tp_r: float
    step_half_r: float | None = None        # Move SL to -0.5R once profit hits this R
    be_r: float = 0.8                       # Move SL to BE once profit hits this R
    ema_exit_after_r: float | None = None   # Close early on M15 close past EMA20 once >= this R
    atr_trail_after_r: float | None = None  # Trail SL behind peak by atr_trail_mult*ATR once >= this R
    atr_trail_mult: float = 1.2
    ladder_locks: tuple[tuple[float, float], ...] = ()  # ((trigger_r, lock_sl_r), ...)


def simulate_policy(candles: list[Candle], policy: ExitPolicy, initial_balance: float = 3000.0) -> dict[str, Any]:
    strat = TrendPullbackStrategy(rr_ratio=policy.tp_r)
    signals = strat.generate_signals(candles)
    closes = [c.close for c in candles]
    ema20 = ema(closes, 20)
    atr14 = atr(candles, 14)

    balance = initial_balance
    peak_bal = balance
    max_dd = 0.0
    open_pos: dict[str, Any] | None = None
    trades_pnl: list[float] = []
    trades_r: list[float] = []
    exit_counts: dict[str, int] = {}

    cur_day: str | None = None
    day_start = balance
    halted = False
    cooldown_until = None
    pip_px = 0.10

    for i, bar in enumerate(candles):
        day = bar.timestamp.strftime("%Y-%m-%d")
        if day != cur_day:
            cur_day = day
            day_start = balance
            halted = False

        if open_pos is not None:
            d = open_pos["dir"]
            entry = open_pos["entry"]
            sl = open_pos["sl"]
            tp = open_pos["tp"]
            r0 = open_pos["r0"]
            lots = open_pos["lots"]

            exit_px: float | None = None
            reason: str | None = None

            if d == "BUY":
                open_pos["peak"] = max(open_pos["peak"], bar.high)
                fav_r = (bar.high - entry) / r0
                if bar.low <= sl:
                    exit_px = sl - 0.3 * pip_px
                    reason = open_pos["sl_tag"]
                elif bar.high >= tp:
                    exit_px = tp
                    reason = "TP"
                else:
                    # 1. Stepped Risk Reduction (-0.5R)
                    if policy.step_half_r and fav_r >= policy.step_half_r and sl < entry - 0.5 * r0:
                        open_pos["sl"] = entry - 0.5 * r0
                        open_pos["sl_tag"] = "HALF_SL"
                    # 2. Breakeven Lock
                    if fav_r >= policy.be_r and open_pos["sl"] < entry + pip_px:
                        open_pos["sl"] = entry + pip_px
                        open_pos["sl_tag"] = "BE"
                    # 3. Profit Ladder Staircase
                    for trig_r, lock_r in policy.ladder_locks:
                        target_sl = entry + lock_r * r0
                        if fav_r >= trig_r and open_pos["sl"] < target_sl:
                            open_pos["sl"] = target_sl
                            open_pos["sl_tag"] = "PROFIT_LOCK"
                    # 4. ATR Chandelier Trailing Stop
                    if policy.atr_trail_after_r and fav_r >= policy.atr_trail_after_r:
                        trail_sl = open_pos["peak"] - atr14[i] * policy.atr_trail_mult
                        if trail_sl > open_pos["sl"]:
                            open_pos["sl"] = trail_sl
                            open_pos["sl_tag"] = "ATR_TRAIL"
                    # 5. EMA20 Structure Exit (at bar close if already deep in profit)
                    if (
                        policy.ema_exit_after_r
                        and ((open_pos["peak"] - entry) / r0) >= policy.ema_exit_after_r
                        and bar.close < ema20[i]
                        and bar.close > entry
                    ):
                        exit_px = bar.close - 0.3 * pip_px
                        reason = "EMA_LOCK"
            else:  # SELL
                open_pos["peak"] = min(open_pos["peak"], bar.low)
                fav_r = (entry - bar.low) / r0
                if bar.high >= sl:
                    exit_px = sl + 0.3 * pip_px
                    reason = open_pos["sl_tag"]
                elif bar.low <= tp:
                    exit_px = tp
                    reason = "TP"
                else:
                    if policy.step_half_r and fav_r >= policy.step_half_r and sl > entry + 0.5 * r0:
                        open_pos["sl"] = entry + 0.5 * r0
                        open_pos["sl_tag"] = "HALF_SL"
                    if fav_r >= policy.be_r and open_pos["sl"] > entry - pip_px:
                        open_pos["sl"] = entry - pip_px
                        open_pos["sl_tag"] = "BE"
                    for trig_r, lock_r in policy.ladder_locks:
                        target_sl = entry - lock_r * r0
                        if fav_r >= trig_r and open_pos["sl"] > target_sl:
                            open_pos["sl"] = target_sl
                            open_pos["sl_tag"] = "PROFIT_LOCK"
                    if policy.atr_trail_after_r and fav_r >= policy.atr_trail_after_r:
                        trail_sl = open_pos["peak"] + atr14[i] * policy.atr_trail_mult
                        if trail_sl < open_pos["sl"]:
                            open_pos["sl"] = trail_sl
                            open_pos["sl_tag"] = "ATR_TRAIL"
                    if (
                        policy.ema_exit_after_r
                        and ((entry - open_pos["peak"]) / r0) >= policy.ema_exit_after_r
                        and bar.close > ema20[i]
                        and bar.close < entry
                    ):
                        exit_px = bar.close + 0.3 * pip_px
                        reason = "EMA_LOCK"

            if exit_px is not None and reason is not None:
                diff = (exit_px - entry) if d == "BUY" else (entry - exit_px)
                net = diff * 100.0 * lots - 7.0 * lots
                risk_usd = r0 * 100.0 * lots
                r_mult = net / risk_usd if risk_usd > 0 else 0.0
                balance += net
                peak_bal = max(peak_bal, balance)
                max_dd = max(max_dd, (peak_bal - balance) / peak_bal * 100.0)
                trades_pnl.append(net)
                trades_r.append(r_mult)
                exit_counts[reason] = exit_counts.get(reason, 0) + 1
                if net < 0:
                    cooldown_until = bar.timestamp + timedelta(minutes=20)
                if day_start > 0 and ((day_start - balance) / day_start * 100.0) >= 2.5:
                    halted = True
                open_pos = None

        if open_pos is None and not halted and i in signals and (i + 1) < len(candles):
            nb = candles[i + 1]
            if cooldown_until is not None and nb.timestamp < cooldown_until:
                continue
            spr_pips = nb.spread_points / 10.0
            if spr_pips > 3.5:
                continue
            sig = signals[i]
            half_spr = (spr_pips * pip_px) / 2.0
            entry = (nb.open + half_spr + 0.3 * pip_px) if sig.direction == "BUY" else (nb.open - half_spr - 0.3 * pip_px)
            r0 = (entry - sig.stop_loss) if sig.direction == "BUY" else (sig.stop_loss - entry)
            if r0 <= 0.30:
                continue
            raw_lots = (balance * 0.01) / (r0 * 100.0)
            lots = max(0.01, math.floor(min(10.0, raw_lots) * 100.0) / 100.0)
            open_pos = {
                "dir": sig.direction,
                "entry": entry,
                "sl": sig.stop_loss,
                "tp": sig.take_profit,
                "r0": r0,
                "lots": lots,
                "peak": entry,
                "sl_tag": "SL",
            }

    wins = [p for p in trades_pnl if p > 0]
    losses = [p for p in trades_pnl if p < 0]
    gp = sum(wins)
    gl = abs(sum(losses))
    pf = (gp / gl) if gl > 0 else 0.0
    wr = (len(wins) / len(trades_pnl) * 100.0) if trades_pnl else 0.0
    net_pct = (balance - initial_balance) / initial_balance * 100.0
    exp_r = (sum(trades_r) / len(trades_r)) if trades_r else 0.0
    return {
        "trades": len(trades_pnl),
        "wr": wr,
        "pf": pf,
        "exp_r": exp_r,
        "net_pct": net_pct,
        "max_dd": max_dd,
        "exits": exit_counts,
    }


def main() -> None:
    candles = load_candles_csv("data/XAUUSD_M15.csv")
    split = int(len(candles) * 0.60)
    ins_bars, oos_bars = candles[:split], candles[split:]

    policies = [
        ExitPolicy("1. Baseline (BE@0.8R, TP=1.8R)", tp_r=1.8, be_r=0.8),
        ExitPolicy("2. Stepped Shield (+0.5R->-0.5R, BE@0.8R, TP=1.8R)", tp_r=1.8, step_half_r=0.5, be_r=0.8),
        ExitPolicy("3. Stepped + EMA20 Lock (>1.2R, TP=1.8R)", tp_r=1.8, step_half_r=0.5, be_r=0.8, ema_exit_after_r=1.2),
        ExitPolicy("4. ATR Trend Runner (BE@0.8R, Trail>1.2R, TP=2.8R)", tp_r=2.8, be_r=0.8, atr_trail_after_r=1.2, atr_trail_mult=1.2),
        ExitPolicy(
            "5. Profit-Ladder Staircase (TP=2.5R)",
            tp_r=2.5,
            step_half_r=0.5,
            be_r=0.8,
            ladder_locks=((1.2, 0.6), (1.6, 1.1)),
        ),
    ]

    print(f"Real XAUUSD M15 Data: {len(candles)} bars | In-Sample: {len(ins_bars)} | Out-of-Sample: {len(oos_bars)}\n")
    for p in policies:
        f = simulate_policy(candles, p)
        i_res = simulate_policy(ins_bars, p)
        o_res = simulate_policy(oos_bars, p)
        print(f"=== {p.name} ===")
        print(f"  FULL (8mo) : {f['trades']:>3} trds | Win%={f['wr']:5.1f}% | PF={f['pf']:4.2f} | Exp={f['exp_r']:+.3f}R | Net={f['net_pct']:+6.1f}% | MaxDD={f['max_dd']:4.1f}%")
        print(f"  IN-SAMPLE  : {i_res['trades']:>3} trds | PF={i_res['pf']:4.2f} | Net={i_res['net_pct']:+6.1f}% | MaxDD={i_res['max_dd']:4.1f}%")
        print(f"  OUT-SAMPLE : {o_res['trades']:>3} trds | PF={o_res['pf']:4.2f} | Net={o_res['net_pct']:+6.1f}% | MaxDD={o_res['max_dd']:4.1f}%")
        print(f"  Exits      : {f['exits']}\n")


if __name__ == "__main__":
    main()
