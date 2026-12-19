"""Async Deriv 2026 Options API Client (PAT + Scoped OTP WebSocket) for Gold (frxXAUUSD).

Works 100% free ($0/month) on BOTH Demo and Live accounts:
1. GET  https://api.derivws.com/trading/v1/options/accounts        (Authorization: Bearer <PAT>)
2. POST https://api.derivws.com/trading/v1/options/accounts/{id}/otp -> pre-authenticated WS URL
3. Connects directly to wss://api.derivws.com/trading/v1/options/ws/{demo|real}?otp=...
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from aurum.alchemist.data import Candle

DERIV_API_BASE = "https://api.derivws.com/trading/v1/options"
DERIV_PUBLIC_WS = "wss://api.derivws.com/trading/v1/options/ws/public"

_MIN_LIMIT_RE = re.compile(r"equal to or higher than\s+([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)


def parse_min_limit_amount(error_text: str) -> float | None:
    """Extract Deriv's required minimum limit_order amount from a LimitOrderAmountTooLow error."""
    if "LimitOrderAmountTooLow" not in error_text:
        return None
    match = _MIN_LIMIT_RE.search(error_text)
    if not match:
        return None
    try:
        return round(float(match.group(1)), 2)
    except ValueError:
        return None


@dataclass(frozen=True)
class DerivAccount:
    account_id: str
    balance: float
    currency: str
    account_type: str  # "demo" | "real"

    @property
    def is_virtual(self) -> bool:
        return self.account_type.lower() == "demo"


@dataclass(frozen=True)
class DerivOpenContract:
    contract_id: int
    symbol: str
    contract_type: str
    buy_price: float
    profit: float
    stop_loss: float | None
    take_profit: float | None
    min_stop_loss: float | None = None


def _rest_request(
    method: str,
    url: str,
    *,
    token: str,
    app_id: str,
    timeout: int = 15,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Project-AURUM/0.1",
    }
    if app_id:
        headers["Deriv-App-ID"] = str(app_id)
    data = b"{}" if method.upper() == "POST" else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Deriv REST HTTP {err.code} on {url}: {body[:400]}") from err


def select_deriv_account(raw_accounts: list[dict[str, Any]], *, allow_live: bool = False) -> DerivAccount:
    """Strictly select Demo account unless DERIV_ALLOW_LIVE=true explicitly requests Real."""
    active = [a for a in raw_accounts if str(a.get("status", "active")).lower() == "active"]
    candidates = active or raw_accounts

    target_type = "real" if allow_live else "demo"
    for item in candidates:
        acct_type = str(item.get("account_type", "")).lower()
        if acct_type == target_type:
            return DerivAccount(
                account_id=str(item["account_id"]),
                balance=float(item.get("balance", 0.0)),
                currency=str(item.get("currency", "USD")),
                account_type=acct_type,
            )

    if not allow_live:
        raise RuntimeError(
            "SAFETY LOCK: No active 'demo' Options account found on Deriv. "
            "Refusing to fall back to a 'real' account while DERIV_ALLOW_LIVE=false."
        )
    raise RuntimeError(
        "DERIV_ALLOW_LIVE=true, but no active 'real' Options account was found on Deriv."
    )


class DerivClient:
    """Minimal, auditable Deriv 2026 Options API client (REST OTP + Scoped WebSocket)."""

    def __init__(
        self,
        *,
        token: str = "",
        app_id: str = "1089",
        allow_live: bool = False,
        ws_url: str | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.token = token
        self.app_id = app_id
        self.allow_live = allow_live
        self._explicit_ws_url = ws_url
        self.timeout_s = timeout_s
        self.account: DerivAccount | None = None
        self._ws: Any = None
        self._req_id = 0

    def _provision_authenticated_ws(self) -> tuple[DerivAccount, str]:
        if not self.token:
            raise RuntimeError("DERIV_API_TOKEN is required for authenticated Deriv sessions.")

        last_err: Exception | None = None
        account: DerivAccount | None = None
        for attempt in range(1, 4):
            try:
                acct_resp = _rest_request(
                    "GET",
                    f"{DERIV_API_BASE}/accounts",
                    token=self.token,
                    app_id=self.app_id,
                )
                raw_accounts = acct_resp.get("data") or []
                account = select_deriv_account(raw_accounts, allow_live=self.allow_live)
                break
            except Exception as err:
                last_err = err
                if attempt < 3:
                    print(f"[DERIV RETRY {attempt}/3] Account check blip: {err}. Retrying in 4s...")
                    time.sleep(4)

        if account is None:
            raise last_err or RuntimeError("Could not provision Deriv account after 3 attempts.")

        otp_resp = _rest_request(
            "POST",
            f"{DERIV_API_BASE}/accounts/{account.account_id}/otp",
            token=self.token,
            app_id=self.app_id,
        )
        otp_data = otp_resp.get("data") or {}
        ws_url = str(otp_data.get("url", "")).strip()
        if not ws_url:
            otp_code = str(otp_data.get("otp", "")).strip()
            if not otp_code:
                raise RuntimeError(f"Deriv OTP response missing 'url' and 'otp': {otp_resp}")
            ws_url = f"wss://api.derivws.com/trading/v1/options/ws/{account.account_type}?otp={otp_code}"

        if not self.allow_live and "/ws/real" in ws_url:
            raise RuntimeError("SAFETY LOCK: Refusing to connect to /ws/real while DERIV_ALLOW_LIVE=false.")
        return account, ws_url

    async def __aenter__(self) -> "DerivClient":
        try:
            import websockets  # type: ignore
        except ImportError as exc:
            raise RuntimeError("Install websockets: pip install -r requirements-cloud.txt") from exc

        if self._explicit_ws_url:
            target_url = self._explicit_ws_url
        elif self.token:
            self.account, target_url = self._provision_authenticated_ws()
        else:
            target_url = DERIV_PUBLIC_WS

        self._ws = await websockets.connect(target_url, open_timeout=self.timeout_s, close_timeout=5)
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    async def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("DerivClient must be used inside 'async with DerivClient()'")
        self._req_id += 1
        req = dict(payload)
        req["req_id"] = self._req_id
        await self._ws.send(json.dumps(req))
        raw = await self._ws.recv()
        data = json.loads(raw)
        if "error" in data:
            err = data["error"]
            raise RuntimeError(f"Deriv API error [{err.get('code')}]: {err.get('message')}")
        return data

    async def refresh_balance(self) -> float:
        resp = await self._call({"balance": 1})
        bal = float(resp["balance"]["balance"])
        if self.account is not None:
            self.account = DerivAccount(
                account_id=self.account.account_id,
                balance=bal,
                currency=str(resp["balance"].get("currency", self.account.currency)),
                account_type=self.account.account_type,
            )
        return bal

    async def fetch_candles(
        self,
        symbol: str = "frxXAUUSD",
        granularity: int = 900,
        count: int = 260,
    ) -> list[Candle]:
        resp = await self._call(
            {
                "ticks_history": symbol,
                "adjust_start_time": 1,
                "count": count,
                "end": "latest",
                "granularity": granularity,
                "style": "candles",
            }
        )
        raw_candles = resp.get("candles") or []
        candles = [
            Candle(
                timestamp=datetime.fromtimestamp(int(c["epoch"]), tz=timezone.utc),
                open=float(c["open"]),
                high=float(c["high"]),
                low=float(c["low"]),
                close=float(c["close"]),
                volume=0.0,
                spread_points=20.0,
            )
            for c in raw_candles
        ]
        candles.sort(key=lambda c: c.timestamp)
        return candles

    async def get_open_contracts(self, symbol: str | None = None) -> list[DerivOpenContract]:
        port = await self._call({"portfolio": 1})
        contracts = port.get("portfolio", {}).get("contracts") or []
        result: list[DerivOpenContract] = []
        for item in contracts:
            item_sym = str(item.get("underlying_symbol") or item.get("symbol") or "")
            if symbol and item_sym != symbol:
                continue
            cid = int(item["contract_id"])
            poc_resp = await self._call({"proposal_open_contract": 1, "contract_id": cid})
            poc = poc_resp.get("proposal_open_contract", {})
            lo = poc.get("limit_order") or {}
            sl_val = lo.get("stop_loss", {}).get("order_amount") if isinstance(lo.get("stop_loss"), dict) else None
            tp_val = lo.get("take_profit", {}).get("order_amount") if isinstance(lo.get("take_profit"), dict) else None
            vp = poc.get("validation_params") or {}
            min_sl_raw = vp.get("stop_loss", {}).get("min") if isinstance(vp.get("stop_loss"), dict) else None
            min_sl: float | None = None
            if min_sl_raw is not None:
                try:
                    min_sl = round(abs(float(min_sl_raw)), 2)
                except (TypeError, ValueError):
                    min_sl = None
            if min_sl is None and poc.get("commission") is not None:
                try:
                    comm_val = abs(float(poc["commission"]))
                    if comm_val > 0:
                        min_sl = round(comm_val + 0.01, 2)
                except (TypeError, ValueError):
                    min_sl = None
            result.append(
                DerivOpenContract(
                    contract_id=cid,
                    symbol=item_sym,
                    contract_type=str(poc.get("contract_type", "")),
                    buy_price=float(poc.get("buy_price", 0.0)),
                    profit=float(poc.get("profit", 0.0)),
                    stop_loss=abs(float(sl_val)) if sl_val is not None else None,
                    take_profit=abs(float(tp_val)) if tp_val is not None else None,
                    min_stop_loss=min_sl,
                )
            )
        return result

    async def get_recent_closed_trades(
        self,
        *,
        days: int = 7,
        symbol: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return recent closed UTC transactions from Deriv profit_table (newest first)."""
        now = datetime.now(timezone.utc)
        start_ts = int(now.timestamp()) - max(1, days) * 86400
        resp = await self._call(
            {
                "profit_table": 1,
                "date_from": start_ts,
                "limit": limit,
                "sort": "DESC",
            }
        )
        txs = resp.get("profit_table", {}).get("transactions") or []
        closed: list[dict[str, Any]] = []
        for tx in txs:
            shortcode = str(tx.get("shortcode", ""))
            if symbol and symbol not in shortcode:
                continue
            buy_p = float(tx.get("buy_price", 0.0))
            sell_p = float(tx.get("sell_price", 0.0))
            sell_epoch = int(tx["sell_time"]) if tx.get("sell_time") else 0
            closed.append(
                {
                    "contract_id": tx.get("contract_id"),
                    "shortcode": shortcode,
                    "buy_price": buy_p,
                    "sell_price": sell_p,
                    "pnl_usd": round(sell_p - buy_p, 2),
                    "sell_time_utc": datetime.fromtimestamp(sell_epoch, tz=timezone.utc) if sell_epoch else None,
                }
            )
        return closed

    async def get_today_closed_trades(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return today's closed UTC transactions from Deriv profit_table (newest first)."""
        now = datetime.now(timezone.utc)
        day_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        recent = await self.get_recent_closed_trades(days=2, symbol=symbol, limit=50)
        return [t for t in recent if t["sell_time_utc"] is not None and t["sell_time_utc"] >= day_start]

    async def get_today_pnl_and_last_loss(self, symbol: str | None = None) -> tuple[float, datetime | None]:
        """Return (today_realized_pnl_usd, last_loss_close_utc) across a symbol or full account."""
        closed = await self.get_today_closed_trades(symbol=symbol)
        today_pnl = sum(float(t["pnl_usd"]) for t in closed)
        last_loss_utc = next((t["sell_time_utc"] for t in closed if float(t["pnl_usd"]) < 0 and t["sell_time_utc"]), None)
        return round(today_pnl, 2), last_loss_utc

    async def choose_multiplier(self, symbol: str, desired: int = 100) -> int:
        resp = await self._call({"contracts_for": symbol})
        available = resp.get("contracts_for", {}).get("available") or []
        valid_mults: set[int] = set()
        for item in available:
            if item.get("contract_type") in {"MULTUP", "MULTDOWN"}:
                for m in item.get("multiplier_range") or []:
                    valid_mults.add(int(m))
        if not valid_mults:
            return desired
        return min(valid_mults, key=lambda m: abs(m - desired))

    async def open_multiplier_trade(
        self,
        *,
        symbol: str,
        direction: str,
        stake_usd: float,
        multiplier: int,
        stop_loss_usd: float,
        take_profit_usd: float,
        currency: str = "USD",
    ) -> dict[str, Any]:
        contract_type = "MULTUP" if direction.upper() == "BUY" else "MULTDOWN"
        stake = round(max(1.0, stake_usd), 2)
        sl = round(max(0.5, min(stake, stop_loss_usd)), 2)
        tp = round(max(1.0, take_profit_usd), 2)

        prop_resp = await self._call(
            {
                "proposal": 1,
                "amount": stake,
                "basis": "stake",
                "currency": currency,
                "underlying_symbol": symbol,
                "contract_type": contract_type,
                "multiplier": multiplier,
                "limit_order": {
                    "stop_loss": sl,
                    "take_profit": tp,
                },
            }
        )
        prop_id = prop_resp["proposal"]["id"]
        buy_resp = await self._call({"buy": prop_id, "price": stake})
        return buy_resp["buy"]

    async def tighten_stop_loss(
        self,
        *,
        contract_id: int,
        new_stop_loss_usd: float,
        take_profit_usd: float | None = None,
        current_stop_loss_usd: float | None = None,
    ) -> dict[str, Any]:
        target_sl = round(max(0.01, new_stop_loss_usd), 2)
        limit_order: dict[str, Any] = {"stop_loss": target_sl}
        if take_profit_usd is not None:
            limit_order["take_profit"] = round(take_profit_usd, 2)
        try:
            resp = await self._call(
                {
                    "contract_update": 1,
                    "contract_id": contract_id,
                    "limit_order": limit_order,
                }
            )
            resp["_applied_stop_loss_usd"] = target_sl
            return resp
        except RuntimeError as exc:
            required_min = parse_min_limit_amount(str(exc))
            if required_min is None or required_min <= target_sl:
                raise
            # Never widen or re-apply if the open contract's SL is already at/below Deriv's floor
            if current_stop_loss_usd is not None and current_stop_loss_usd <= required_min + 0.05:
                return {
                    "_skipped_already_at_min": True,
                    "_applied_stop_loss_usd": round(current_stop_loss_usd, 2),
                }
            retry_limit = dict(limit_order)
            retry_limit["stop_loss"] = required_min
            resp = await self._call(
                {
                    "contract_update": 1,
                    "contract_id": contract_id,
                    "limit_order": retry_limit,
                }
            )
            resp["_applied_stop_loss_usd"] = required_min
            return resp
