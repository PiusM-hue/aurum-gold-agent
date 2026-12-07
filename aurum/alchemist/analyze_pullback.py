"""Out-of-sample walk-forward check & Win/BE/Loss breakdown for TrendPullback on real XAUUSD."""

from __future__ import annotations

from aurum.alchemist.backtester import BacktestConfig, run_backtest
from aurum.alchemist.data import load_candles_csv
from aurum.alchemist.strategies import TrendPullbackStrategy


def main() -> None:
    candles = load_candles_csv("data/XAUUSD_M15.csv")
    split = int(len(candles) * 0.60)
    is_bars = candles[:split]
    oos_bars = candles[split:]

    print(f"Total bars: {len(candles)} | In-Sample: {is_bars[0].timestamp.date()} -> {is_bars[-1].timestamp.date()} ({len(is_bars)})")
    print(f"Out-of-Sample (UNSEEN): {oos_bars[0].timestamp.date()} -> {oos_bars[-1].timestamp.date()} ({len(oos_bars)})\n")

    configs = [
        ("BE@0.8R, RR=1.8 (current)", 1.8, 0.8),
        ("BE@1.0R, RR=1.5 (higher WR)", 1.5, 1.0),
        ("BE@1.2R, RR=1.8 (let win run)", 1.8, 1.2),
        ("No BE,   RR=1.3 (50%+ WR)", 1.3, 99.0),
        ("No BE,   RR=1.5 (balanced)", 1.5, 99.0),
    ]

    for label, rr, be_r in configs:
        strat = TrendPullbackStrategy(rr_ratio=rr)
        bt_cfg = BacktestConfig(initial_balance=3000.0, auto_breakeven_r=be_r)
        full = run_backtest(candles, strat, bt_cfg)
        ins = run_backtest(is_bars, strat, bt_cfg)
        oos = run_backtest(oos_bars, strat, bt_cfg)

        tp_n = sum(1 for t in full.trades if t.exit_reason == "TP")
        be_n = sum(1 for t in full.trades if t.exit_reason == "BE")
        sl_n = sum(1 for t in full.trades if t.exit_reason == "SL")
        non_be = tp_n + sl_n
        decisive_wr = (tp_n / non_be * 100.0) if non_be > 0 else 0.0

        print(f"--- {label} ---")
        print(
            f"  FULL (8mo): {full.metrics['total_trades']:>3} trds | TP={tp_n} BE={be_n} SL={sl_n} | "
            f"Decisive WR={decisive_wr:5.1f}% | PF={full.metrics['profit_factor']:4.2f} | "
            f"Net={full.metrics['net_return_pct']:+6.1f}% | MaxDD={full.metrics['max_drawdown_pct']:4.1f}%"
        )
        print(
            f"  IN-SAMPLE : {ins.metrics['total_trades']:>3} trds | PF={ins.metrics['profit_factor']:4.2f} | "
            f"Net={ins.metrics['net_return_pct']:+6.1f}% | MaxDD={ins.metrics['max_drawdown_pct']:4.1f}%"
        )
        print(
            f"  OUT-SAMPLE: {oos.metrics['total_trades']:>3} trds | PF={oos.metrics['profit_factor']:4.2f} | "
            f"Net={oos.metrics['net_return_pct']:+6.1f}% | MaxDD={oos.metrics['max_drawdown_pct']:4.1f}%\n"
        )


if __name__ == "__main__":
    main()
