"""Local HTTP JSON Server for AURELIUS (called directly by MIDAS MQL5 EA via WebRequest)."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from aurum.aurelius.advisor import AureliusAdvisor
from aurum.config import AurumConfig
from aurum.storage import AuditStore


def create_server(cfg: AurumConfig | None = None, advisor: AureliusAdvisor | None = None) -> ThreadingHTTPServer:
    cfg = cfg or AurumConfig.load()
    store = AuditStore(cfg.db_path)
    advisor = advisor or AureliusAdvisor(cfg, store=store)

    class AureliusHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _authorized(self) -> bool:
            if not cfg.aurelius_shared_secret:
                return True
            return self.headers.get("X-Aurum-Secret", "") == cfg.aurelius_shared_secret

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "project": cfg.project_name,
                        "advisor": cfg.advisor_name,
                        "provider": cfg.llm_provider,
                        "model": cfg.llm_model,
                        "symbol": cfg.symbol,
                        "cache_minutes": cfg.aurelius_cache_minutes,
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid X-Aurum-Secret"})
                return

            path = self.path.rstrip("/")
            try:
                payload = self._read_json_body()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                return

            if path == "/advise":
                force = bool(payload.pop("force_refresh", False))
                verdict = advisor.advise(payload, force_refresh=force)
                self._send_json(HTTPStatus.OK, verdict.to_dict())
                return

            if path == "/log_trade":
                required = {"ticket", "symbol", "direction", "open_time_utc", "entry_price", "stop_loss", "take_profit", "lots"}
                missing = required - set(payload.keys())
                if missing:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Missing fields: {sorted(missing)}"})
                    return
                store.log_trade(payload)
                self._send_json(HTTPStatus.OK, {"status": "logged", "ticket": str(payload["ticket"])})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            print(f"[{cfg.advisor_name}] {self.address_string()} - {format % args}")

    return ThreadingHTTPServer((cfg.aurelius_host, cfg.aurelius_port), AureliusHandler)


def main() -> None:
    cfg = AurumConfig.load()
    server = create_server(cfg)
    print(
        f"[{cfg.project_name} :: {cfg.advisor_name}] Listening on "
        f"http://{cfg.aurelius_host}:{cfg.aurelius_port} "
        f"(provider={cfg.llm_provider}, model={cfg.llm_model})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[{cfg.advisor_name}] Shutting down cleanly.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
