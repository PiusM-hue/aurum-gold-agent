"""Inspect connected MetaTrader 5 terminal, account, Gold symbols, and MQL5 path."""

from __future__ import annotations

import MetaTrader5 as mt5  # type: ignore


def main() -> None:
    if not mt5.initialize():
        raise SystemExit(f"MT5 initialize() failed: {mt5.last_error()}")
    try:
        term = mt5.terminal_info()
        acct = mt5.account_info()
        print("MT5 Terminal Connected:", term.name if term else "Unknown")
        print("MT5 Data Path         :", term.data_path if term else "Unknown")
        print("MT5 Path              :", term.path if term else "Unknown")
        if acct:
            print(f"Account               : {acct.login} | {acct.server} | Balance=${acct.balance:.2f} | Leverage=1:{acct.leverage}")
        symbols = mt5.symbols_get() or []
        gold_syms = [
            s.name
            for s in symbols
            if "XAU" in s.name.upper() or "GOLD" in s.name.upper()
        ]
        print("Gold Symbols Found    :", gold_syms[:20])
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()
