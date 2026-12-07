"""Add XAUUSD to MT5 Market Watch and auto-attach Midas_XAUUSD via MT5 startup config."""

from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from pathlib import Path

import MetaTrader5 as mt5  # type: ignore


def main() -> None:
    # 1. Confirm AURELIUS server is reachable
    with urllib.request.urlopen("http://127.0.0.1:8787/health", timeout=5) as resp:
        health = json.loads(resp.read().decode("utf-8"))
        print("[OK] AURELIUS health:", health)

    # 2. Ensure XAUUSD is active in MT5 Market Watch and discover terminal path
    if not mt5.initialize():
        raise SystemExit(f"MT5 initialize failed: {mt5.last_error()}")
    try:
        term = mt5.terminal_info()
        terminal_exe = Path(term.path) / "terminal64.exe"
        data_path = Path(term.data_path)
        selected = mt5.symbol_select("XAUUSD", True)
        print(f"[OK] XAUUSD selected in Market Watch: {selected}")
    finally:
        mt5.shutdown()

    # 3. Write official MT5 [StartUp] INI file (preserves all existing WebRequest & Expert settings)
    ini_path = data_path / "config" / "aurum_midas_startup.ini"
    ini_content = (
        "[StartUp]\n"
        "Expert=Midas_XAUUSD\n"
        "Symbol=XAUUSD\n"
        "Period=M15\n"
    )
    ini_path.write_text(ini_content, encoding="utf-8")
    print(f"[OK] Wrote MT5 startup config: {ini_path}")

    # 4. Gracefully close current terminal64.exe and relaunch with /config: so Midas auto-attaches
    subprocess.run(["taskkill", "/IM", "terminal64.exe"], check=False, capture_output=True)
    time.sleep(3)
    subprocess.Popen([str(terminal_exe), f"/config:{ini_path}"])
    print("[OK] Relaunched MetaTrader 5 with Midas_XAUUSD attached to XAUUSD M15.")


if __name__ == "__main__":
    main()
