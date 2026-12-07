"""Quick live status checker for AURELIUS + MIDAS on MetaTrader 5."""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timedelta, timezone

import MetaTrader5 as mt5  # type: ignore

from aurum.config import AurumConfig
from aurum.storage import AuditStore


def main() -> None:
    cfg = AurumConfig.load()
    url = f"http://{cfg.aurelius_host}:{cfg.aurelius_port}/health"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            h = json.loads(resp.read().decode("utf-8"))
        print(f"AURELIUS: {h['status']} | {h['provider']} / {h['model']}")
    except Exception as exc:
        print(f"AURELIUS: OFFLINE ({exc})")

    rows = AuditStore(cfg.db_path).fetch_recent_decisions(3)
    for r in rows:
        print(
            f"DECISION #{r['id']} {r['timestamp_utc'][:19]}Z | {r['provider']} | "
            f"{r['regime']} / {r['allowed_direction']} (x{r['risk_multiplier']}) | {r['reason']}"
        )

    if not mt5.initialize():
        print(f"MT5: OFFLINE ({mt5.last_error()})")
        return
    try:
        acct = mt5.account_info()
        tick = mt5.symbol_info_tick(cfg.symbol)
        pos = mt5.positions_get(symbol=cfg.symbol) or []
        now = datetime.now(timezone.utc)
        deals = mt5.history_deals_get(now - timedelta(hours=18), now + timedelta(hours=12)) or []
        midas_deals = [d for d in deals if d.magic == 770796]
        if acct and tick:
            spr = (tick.ask - tick.bid) / 0.10
            print(
                f"MT5: Bal=${acct.balance:.2f} Eq=${acct.equity:.2f} | "
                f"{cfg.symbol}={tick.bid:.2f}/{tick.ask:.2f} (spr={spr:.1f}p) | "
                f"OpenPos={len(pos)} | MidasDeals={len(midas_deals)}"
            )
        for p in pos:
            side = "BUY" if p.type == 0 else "SELL"
            print(
                f"  OPEN #{p.ticket}: {side} {p.volume} lots @ {p.price_open:.2f} "
                f"SL={p.sl:.2f} TP={p.tp:.2f} PnL=${p.profit:.2f}"
            )
        for d in midas_deals:
            print(
                f"  DEAL #{d.ticket}: {d.symbol} vol={d.volume} price={d.price:.2f} "
                f"pnl=${d.profit:.2f} comment={d.comment}"
            )
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()
