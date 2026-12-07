"""CLI runner for ALCHEMIST — benchmarks all 3 A+ Gold strategies side-by-side."""

from __future__ import annotations

import argparse

from aurum.alchemist.backtester import BacktestConfig, run_backtest
from aurum.alchemist.data import generate_synthetic_xauusd, load_candles_csv
from aurum.alchemist.strategies import get_all_strategies
from aurum.config import AurumConfig
from aurum.storage import AuditStore


def run_benchmark(
    *,
    csv_path: str | None = None,
    demo_synthetic: bool = False,
    bars: int = 8000,
    balance: float = 1000.0,
) -> None:
    cfg = AurumConfig.load()
    store = AuditStore(cfg.db_path)

    if csv_path:
        candles = load_candles_csv(csv_path)
        source_label = f"CSV ({csv_path})"
    elif demo_synthetic:
        candles = generate_synthetic_xauusd(bars=bars, timeframe_minutes=15)
        source_label = f"SYNTHETIC XAUUSD M15 ({bars} bars — pipeline dry-run only)"
    else:
        raise SystemExit("Provide either --csv <path> or --demo-synthetic")

    bt_cfg = BacktestConfig(
        initial_balance=balance,
        risk_per_trade_pct=cfg.risk_per_trade_pct,
        daily_max_drawdown_pct=cfg.daily_max_drawdown_pct,
        max_spread_pips=cfg.max_spread_pips,
        cooldown_after_loss_min=cfg.cooldown_after_loss_min,
        auto_breakeven_r=cfg.auto_breakeven_r,
        breakeven_lock_pips=cfg.breakeven_lock_pips,
    )

    print(f"\n=== {cfg.project_name} :: {cfg.lab_name} Strategy Benchmark ===")
    print(f"Data Source : {source_label}")
    print(f"Date Span   : {candles[0].timestamp.date()} -> {candles[-1].timestamp.date()} ({len(candles)} bars)")
    print(
        f"Risk Shield : {bt_cfg.risk_per_trade_pct}% risk/trade | "
        f"{bt_cfg.daily_max_drawdown_pct}% daily DD halt | "
        f"BE @ {bt_cfg.auto_breakeven_r}R | Max Spread {bt_cfg.max_spread_pips} pips\n"
    )

    header = (
        f"{'Strategy':<18} {'Trades':>6} {'Win%':>7} {'PF':>6} "
        f"{'Exp(R)':>7} {'Net%':>8} {'MaxDD%':>7} {'MaxLossStrk':>11} {'Trd/Day':>8}"
    )
    print(header)
    print("-" * len(header))

    for strat in get_all_strategies():
        res = run_backtest(candles, strat, bt_cfg)
        m = res.metrics
        store.log_backtest(
            strategy=strat.name,
            symbol=cfg.symbol,
            timeframe="M15",
            bars=len(candles),
            metrics=m,
        )
        print(
            f"{strat.name:<18} {m['total_trades']:>6} {m['win_rate_pct']:>6.1f}% "
            f"{m['profit_factor']:>6.2f} {m['expectancy_r']:>7.3f} "
            f"{m['net_return_pct']:>7.1f}% {m['max_drawdown_pct']:>6.1f}% "
            f"{m['max_consec_losses']:>11} {m['avg_trades_per_day']:>8.2f}"
        )

    print("\nSaved benchmark runs to:", cfg.db_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="ALCHEMIST — Gold Strategy Benchmark Lab")
    parser.add_argument("--csv", help="Path to exported MT5 XAUUSD CSV")
    parser.add_argument("--demo-synthetic", action="store_true", help="Run on synthetic XAUUSD data")
    parser.add_argument("--bars", type=int, default=8000, help="Synthetic bar count")
    parser.add_argument("--balance", type=float, default=1000.0, help="Starting test balance (USD)")
    args = parser.parse_args()
    run_benchmark(
        csv_path=args.csv,
        demo_synthetic=args.demo_synthetic,
        bars=args.bars,
        balance=args.balance,
    )


if __name__ == "__main__":
    main()
