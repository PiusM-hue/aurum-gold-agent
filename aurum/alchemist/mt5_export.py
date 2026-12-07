"""Export historical XAUUSD candles from a local MetaTrader 5 terminal into CSV."""

from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

from aurum.alchemist.data import Candle, save_candles_csv
from aurum.config import load_dotenv


def export_from_mt5(
    symbol: str = "XAUUSD",
    timeframe: str = "M15",
    bars: int = 10000,
    output_path: str | Path | None = None,
) -> Path:
    load_dotenv()
    try:
        import MetaTrader5 as mt5  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "MetaTrader5 package is not installed. Run: pip install MetaTrader5"
        ) from exc

    tf_map = {
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
        "M30": mt5.TIMEFRAME_M30,
        "H1": mt5.TIMEFRAME_H1,
        "H4": mt5.TIMEFRAME_H4,
    }
    if timeframe.upper() not in tf_map:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Choose from {list(tf_map)}")

    terminal_path = os.environ.get("MT5_TERMINAL_PATH", "").strip() or None
    login = os.environ.get("MT5_LOGIN", "").strip()
    password = os.environ.get("MT5_PASSWORD", "").strip()
    server = os.environ.get("MT5_SERVER", "").strip()

    init_kwargs = {}
    if terminal_path:
        init_kwargs["path"] = terminal_path
    if login and password and server:
        init_kwargs.update({"login": int(login), "password": password, "server": server})

    if not mt5.initialize(**init_kwargs):
        raise RuntimeError(f"MT5 initialize() failed: {mt5.last_error()}")

    try:
        if not mt5.symbol_select(symbol, True):
            raise RuntimeError(f"Failed to select symbol {symbol}: {mt5.last_error()}")

        rates = mt5.copy_rates_from_pos(symbol, tf_map[timeframe.upper()], 0, bars)
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"No rates returned for {symbol} {timeframe}: {mt5.last_error()}")

        candles = [
            Candle(
                timestamp=datetime.fromtimestamp(int(r["time"]), tz=timezone.utc),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r["tick_volume"]),
                spread_points=float(r["spread"]),
            )
            for r in rates
        ]
    finally:
        mt5.shutdown()

    out = Path(output_path or f"data/{symbol}_{timeframe.upper()}.csv")
    save_candles_csv(candles, out)
    print(f"[ALCHEMIST] Exported {len(candles)} {symbol} {timeframe} bars -> {out}")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Export historical candles from MetaTrader 5")
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--timeframe", default="M15")
    parser.add_argument("--bars", type=int, default=10000)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    export_from_mt5(args.symbol, args.timeframe, args.bars, args.out)


if __name__ == "__main__":
    main()
