"""WSGI entry point for hosting the sharkbot dashboard on PythonAnywhere.

The local dashboard runs a ThreadingHTTPServer; on PythonAnywhere the web app
must be a WSGI callable.  This module exposes ``application`` which serves the
same routes as ``sharkbot.ui`` (the page + /api/*), reusing ``BotService``.

Note: the operator's Shark Exchange credentials stay in the local state file;
this hosted shell never stores them unless the user enters them via Config.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

# Ensure the project root (this file's parent) is importable.
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sharkbot.config import load_config  # noqa: E402
from sharkbot.service import BotService, MemoryLogHandler  # noqa: E402

_APP = None


def _get_app() -> "BotService":
    global _APP
    if _APP is not None:
        return _APP
    try:
        config = load_config(require_credentials=False)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("sharkbot.wsgi").exception("config load failed: %s", exc)
        config = None

    # A permissive fallback config if no .env/state exists on the host.
    if config is None:
        import dataclasses

        from sharkbot.config import BotConfig

        config = BotConfig()
        # If any field is required and missing, fill a blank default.
        try:
            dataclasses.replace(config)
        except Exception:  # noqa: BLE001
            pass

    handler = MemoryLogHandler()
    handler.setLevel(logging.DEBUG)
    logging.getLogger().addHandler(handler)

    def _empty_orders() -> list[dict]:
        return []

    def _empty_wallet() -> dict:
        return {}

    def _empty_symbols() -> list[str]:
        return []

    def _empty_contracts() -> list[dict]:
        return []

    _APP = BotService(
        config,
        builder=lambda want_live: _make_clients(config, want_live),
        guards_factory=_make_guards,
        log_handler=handler,
        orders_fetcher=_empty_orders,
        wallet_fetcher=_empty_wallet,
        symbols_fetcher=_empty_symbols,
        contracts_fetcher=_empty_contracts,
    )
    return _APP


def _make_clients(config, want_live: bool):
    from sharkbot.broker import Broker
    from sharkbot.client import SharkClient
    from sharkbot.paper import PaperBroker

    client = SharkClient(
        api_key=config.api_key,
        api_secret=config.api_secret,
        base_url=config.api_base,
        timeout=config.request_timeout_s,
    )
    common = dict(
        symbol=config.symbol,
        margin_asset=config.margin_asset,
        leverage=config.leverage,
        margin_mode=config.margin_mode,
        margin_per_trade=config.margin_per_trade_inr,
        fixed_quantity=config.fixed_quantity,
    )
    if want_live:
        broker = Broker(
            client,
            device_type=config.device_type,
            user_category=config.user_category,
            **common,
        )
    else:
        broker = PaperBroker(client, **common)
    return client, broker


def _make_guards(config):
    from sharkbot.guards import (
        AdverseStop,
        AutoRounds,
        FeedWatchdog,
        GuardSet,
        OutageTracker,
        TargetLadder,
        TradingWindow,
    )

    window = TradingWindow()
    if config.trading_window:
        window = TradingWindow(
            start=config.trading_window[0], end=config.trading_window[1]
        )
    return GuardSet(
        feed=FeedWatchdog(freeze_after_s=config.price_freeze_s),
        outage=OutageTracker(
            gap_s=config.feed_gap_s, giveup_s=config.feed_giveup_s
        ),
        adverse=AdverseStop(
            enabled=config.adverse_stop_enabled, pct=config.adverse_stop_pct
        ),
        ladder=TargetLadder(
            enabled=config.ladder_enabled,
            step=config.ladder_step,
            max_gap_enabled=config.ladder_max_gap_enabled,
            max_gap=config.ladder_max_gap,
            seed_ticks=config.ladder_seed_ticks,
        ),
        window=window,
        rounds=AutoRounds(
            enabled=config.rounds_enabled,
            mode=config.round_limit_mode,
            seconds=config.round_seconds,
            profit=config.round_profit_inr,
            pause_seconds=config.round_pause_seconds,
            start_at=config.round_start_at,
        ),
    )


def _send_json(start_response, payload, status=200, headers=None):
    body = json.dumps(payload, default=str).encode("utf-8")
    start_response(
        f"{status} OK",
        [("Content-Type", "application/json; charset=utf-8"),
         ("Content-Length", str(len(body))),
         ("Cache-Control", "no-store")] + (headers or []),
    )
    return [body]


def _read_body(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        return {}
    if length <= 0 or length > 64_000:
        return {}
    raw = environ["wsgi.input"].read(length)
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _page_bytes(environ):
    page = _ROOT / "sharkbot" / "web" / "index.html"
    if page.exists():
        return page.read_bytes()
    return b"<!doctype html><title>sharkbot</title><h1>missing page</h1>"


def application(environ, start_response):
    path = environ.get("PATH_INFO", "").split("?", 1)[0]
    method = environ.get("REQUEST_METHOD", "GET").upper()

    service = _get_app()

    if method == "GET":
        if path in ("/", "/index.html"):
            body = _page_bytes(environ)
            start_response(
                "200 OK",
                [("Content-Type", "text/html; charset=utf-8"),
                 ("Content-Length", str(len(body))),
                 ("Cache-Control", "no-store")],
            )
            return [body]
        if path == "/api/state":
            return _send_json(start_response, service.snapshot())
        if path == "/api/health":
            return _send_json(start_response, {"ok": True, "running": service.running})
        if path == "/api/settings/export":
            return _send_json(start_response, service.export_settings())
        return _send_json(start_response, {"ok": False, "message": f"no route {path}"}, 404)

    if method == "POST":
        if not path.startswith("/api/"):
            return _send_json(start_response, {"ok": False, "message": f"no route {path}"}, 404)
        if environ.get("HTTP_X_SHARKBOT") != "1":
            return _send_json(
                start_response,
                {"ok": False, "message": "missing the X-Sharkbot header"},
                403,
            )
        body = _read_body(environ)
        name = path[len("/api/"):]
        try:
            result = service.do_action(name, body) if hasattr(service, "do_action") else _do_action(service, name, body)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("sharkbot.wsgi").exception("action %s failed", name)
            return _send_json(
                start_response,
                {"ok": False, "message": f"{type(exc).__name__}: {exc}"},
                500,
            )
        return _send_json(start_response, result)

    return _send_json(start_response, {"ok": False, "message": f"method {method} not allowed"}, 405)


def _do_action(service, name: str, body: dict) -> dict:
    if name == "start":
        return service.start(live=bool(body.get("live", False)))
    if name == "stop":
        return service.stop(square_off=bool(body.get("square_off", False)))
    if name == "square-off":
        return service.square_off()
    if name == "reset-pnl":
        return service.reset_pnl()
    if name == "params":
        values = body.get("params") if isinstance(body.get("params"), dict) else body
        return service.update_params(values)
    if name == "order-settings":
        values = body.get("order_settings") if isinstance(body.get("order_settings"), dict) else body
        return service.update_order_settings(values)
    if name == "ladder-settings":
        values = body.get("ladder_settings") if isinstance(body.get("ladder_settings"), dict) else body
        return service.update_ladder_settings(values)
    if name == "round-settings":
        values = body.get("round_settings") if isinstance(body.get("round_settings"), dict) else body
        return service.update_round_settings(values)
    if name == "symbol-settings":
        values = body.get("symbol_settings", body)
        return service.update_symbol_settings(values)
    if name == "api-settings":
        values = body.get("api_settings") if isinstance(body.get("api_settings"), dict) else body
        return service.update_api_settings(values)
    if name == "clear-api-settings":
        return service.clear_api_settings()
    if name == "import":
        return service.import_settings(body)
    return {"ok": False, "message": f"unknown action {name!r}"}
