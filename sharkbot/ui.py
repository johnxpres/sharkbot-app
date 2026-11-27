"""Local web dashboard for the bot.

Security decisions, made deliberately:

* the server binds to **127.0.0.1 by default** — this process can place real
  orders, so it must not be reachable from the network;
* every state-changing request (start / stop / square-off) must carry the
  ``X-Sharkbot: 1`` header. A browser will not attach a custom header to a
  cross-site form post without a CORS preflight, so a random web page cannot
  drive the bot behind the operator's back.
"""

from __future__ import annotations

import json
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .service import BotService, MemoryLogHandler

LOGGER = logging.getLogger("sharkbot.ui")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8777
ACTION_HEADER = "X-Sharkbot"
PAGE_PATH = Path(__file__).resolve().parent / "web" / "index.html"


class UiServer:
    """Serves the dashboard page and its small JSON API."""

    def __init__(
        self,
        service: BotService,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        page_path: Path | None = None,
        log_handler: MemoryLogHandler | None = None,
    ) -> None:
        self.service = service
        self.page_path = page_path or PAGE_PATH
        self.log_handler = log_handler
        self._httpd = ThreadingHTTPServer((host, port), _make_handler(self))
        self._thread: threading.Thread | None = None
        LOGGER.info(
            "dashboard listening on http://%s:%d/", host, self._httpd.server_address[1]
        )

    # ----------------------------------------------------------------- info
    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def host(self) -> str:
        return str(self._httpd.server_address[0])

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    # ------------------------------------------------------------ lifecycle
    def serve_forever(self) -> None:
        try:
            self._httpd.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def start_background(self) -> threading.Thread:
        """Run the server on its own daemon thread (used by tests and the CLI)."""
        thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="sharkbot-ui",
            daemon=True,
        )
        thread.start()
        self._thread = thread
        return thread

    def shutdown(self) -> None:
        try:
            self._httpd.shutdown()
        except Exception:  # noqa: BLE001 - shutdown must be idempotent
            pass
        try:
            self._httpd.server_close()
        except Exception:  # noqa: BLE001
            pass

    # ----------------------------------------------------------- operations
    def do_state(self) -> dict[str, Any]:
        return self.service.snapshot()

    def export_settings(self) -> dict[str, Any]:
        """The complete settings document for the export endpoint."""
        return self.service.export_settings()

    def do_action(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        if name == "start":
            return self.service.start(live=bool(body.get("live", False)))
        if name == "stop":
            # the dashboard's Stop squares off first; the caller may opt out
            return self.service.stop(square_off=bool(body.get("square_off", False)))
        if name == "square-off":
            return self.service.square_off()
        if name == "reset-pnl":
            return self.service.reset_pnl()
        if name == "params":
            # accept either a flat body or {"params": {...}}
            values = body.get("params") if isinstance(body.get("params"), dict) else body
            return self.service.update_params(values)
        if name == "order-settings":
            values = (
                body.get("order_settings")
                if isinstance(body.get("order_settings"), dict)
                else body
            )
            return self.service.update_order_settings(values)
        if name == "ladder-settings":
            values = (
                body.get("ladder_settings")
                if isinstance(body.get("ladder_settings"), dict)
                else body
            )
            return self.service.update_ladder_settings(values)
        if name == "round-settings":
            values = (
                body.get("round_settings")
                if isinstance(body.get("round_settings"), dict)
                else body
            )
            return self.service.update_round_settings(values)
        if name == "symbol-settings":
            if "symbol_settings" in body and not isinstance(
                body["symbol_settings"], dict
            ):
                return {"ok": False, "message": "symbol_settings must be an object"}
            values = body.get("symbol_settings", body)
            return self.service.update_symbol_settings(values)
        if name == "api-settings":
            values = (
                body.get("api_settings")
                if isinstance(body.get("api_settings"), dict)
                else body
            )
            return self.service.update_api_settings(values)
        if name == "clear-api-settings":
            return self.service.clear_api_settings()
        if name == "import":
            return self.service.import_settings(body)
        return {"ok": False, "message": f"unknown action {name!r}"}

    def read_page(self) -> bytes:
        try:
            return self.page_path.read_bytes()
        except OSError as exc:
            LOGGER.error("dashboard page missing at %s: %s", self.page_path, exc)
            return (
                b"<!doctype html><title>sharkbot</title>"
                b"<h1>dashboard page missing</h1>"
                b"<p>Expected sharkbot/web/index.html next to the package.</p>"
            )


def _make_handler(ui: UiServer):
    """Build a request handler bound to one :class:`UiServer`."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "sharkbot-ui/1.0"

        # -------------------------------------------------------- utilities
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            # keep the dashboard's own polling out of the bot log
            LOGGER.debug("ui %s - %s", self.address_string(), fmt % args)

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the browser navigated away; nothing to do

        def _send_page(self) -> None:
            body = ui.read_page()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                return {}
            if length <= 0 or length > 64_000:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                return {}
            return payload if isinstance(payload, dict) else {}

        def _action_allowed(self) -> bool:
            """Block cross-site form posts: a custom header is required."""
            if self.headers.get(ACTION_HEADER) != "1":
                self._send_json(
                    {
                        "ok": False,
                        "message": (
                            f"missing the {ACTION_HEADER} header — this action is "
                            "only accepted from the dashboard page"
                        ),
                    },
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        # ------------------------------------------------------------ routes
        def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send_page()
                return
            if path == "/api/state":
                self._send_json(ui.do_state())
                return
            if path == "/api/health":
                self._send_json({"ok": True, "running": ui.service.running})
                return
            if path == "/api/settings/export":
                self._send_json(ui.export_settings())
                return
            self._send_json(
                {"ok": False, "message": f"no route {path!r}"},
                status=HTTPStatus.NOT_FOUND,
            )

        def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            path = self.path.split("?", 1)[0]
            if not path.startswith("/api/"):
                self._send_json(
                    {"ok": False, "message": f"no route {path!r}"},
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            # Read the body BEFORE any early return.  Answering while the request
            # body is still unread leaves bytes in the socket, so on Windows the
            # close turns into an RST and the caller sees ConnectionAbortedError
            # instead of the intended 403 JSON — the rejection becomes invisible.
            body = self._read_body()
            if not self._action_allowed():
                return
            name = path[len("/api/"):]
            try:
                result = ui.do_action(name, body)
            except Exception as exc:  # noqa: BLE001 - never crash the server
                LOGGER.exception("dashboard action %s failed", name)
                self._send_json(
                    {"ok": False, "message": f"{type(exc).__name__}: {exc}"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            self._send_json(result)

    return Handler
