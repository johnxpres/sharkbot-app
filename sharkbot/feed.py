"""Price feed for the bot.

The public market endpoints need no signature.  ``/v1/market/ticker24Hr/{pair}``
returns a ``data`` object whose ``c`` field is the last traded price.

Polling is used instead of the Socket.IO stream on purpose: the stream speaks
the Socket.IO protocol (not plain websockets), and a poller that respects the
documented 60 requests/minute budget is far easier to verify and to recover
from than a hand-rolled Socket.IO client.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .client import SharkClient, SharkError

LOGGER = logging.getLogger("sharkbot.feed")


@dataclass
class Tick:
    price: float
    at: float
    symbol: str
    raw: dict[str, Any]


class PriceFeed:
    """Reads the last price for one contract pair."""

    def __init__(
        self,
        client: SharkClient,
        symbol: str,
        *,
        clock: Callable[[], float],
    ) -> None:
        self.client = client
        self.symbol = symbol.upper()
        self.clock = clock
        self.last_error: str | None = None
        self.reads = 0
        self.failures = 0

    def read(self) -> Tick | None:
        """One last-price read, or ``None`` when the price is unreadable."""
        self.reads += 1
        try:
            payload = self.client.ticker(self.symbol)
        except SharkError as exc:
            self.failures += 1
            self.last_error = str(exc)
            LOGGER.warning("ticker read failed: %s", exc)
            return None
        price = _last_price(payload)
        if price is None:
            self.failures += 1
            self.last_error = f"no usable last price in {payload!r}"[:300]
            LOGGER.warning("ticker payload had no usable last price")
            return None
        self.last_error = None
        return Tick(price=price, at=self.clock(), symbol=self.symbol, raw=payload)

    def last_price(self) -> float | None:
        tick = self.read()
        return None if tick is None else tick.price


def _last_price(payload: dict[str, Any]) -> float | None:
    """Extract the last traded price, refusing anything non-numeric."""
    if not isinstance(payload, dict):
        return None
    for key in ("c", "lastPrice", "last", "close", "price"):
        if key in payload:
            try:
                value = float(payload[key])
            except (TypeError, ValueError):
                continue
            if value > 0 and value == value and value not in (float("inf"), float("-inf")):
                return value
    data = payload.get("data")
    if isinstance(data, dict):
        return _last_price(data)
    return None


def _socket_tick(
    data: Any, symbol: str, clock: Callable[[], float]
) -> Tick | None:
    """Turn one Socket.IO ``24hrTicker`` payload into a :class:`Tick`.

    The public stream sends the same 24-hour ticker object as the REST
    endpoint, so the last traded price is the ``c`` field (the shared
    ``_last_price`` parser already recognises it).
    """
    if not isinstance(data, dict):
        return None
    price = _last_price(data)
    if price is None:
        return None
    sym = str(data.get("s") or symbol).upper() or symbol
    return Tick(price=price, at=clock(), symbol=sym, raw=data)


class SocketPriceFeed:
    """Real-time last-price feed over the exchange's public Socket.IO stream.

    A Socket.IO client runs in a background daemon thread, subscribes to the
    ``<symbol>@ticker`` topic and caches the newest ``24hrTicker`` payload.
    The :meth:`read` contract matches :class:`PriceFeed` — it returns the
    latest tick immediately (no HTTP polling, no 60 req/min limit), or
    ``None`` until a price has arrived.
    """

    DEFAULT_URL = "https://fawss.sharkexchange.in/"

    def __init__(
        self,
        symbol: str,
        *,
        url: str = DEFAULT_URL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.symbol = symbol.upper()
        self.url = url.rstrip("/") + "/"
        self.clock = clock
        self.last_error: str | None = None
        self.reads = 0
        self.failures = 0
        self._latest: Tick | None = None
        self._lock = threading.Lock()
        self._sio: Any = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Open the socket connection on a background daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="sharkbot-feed-socket", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Close the socket connection (best effort)."""
        sio = self._sio
        if sio is not None:
            try:
                sio.disconnect()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass

    # ------------------------------------------------------------- feed API
    def read(self) -> Tick | None:
        """Return the newest cached tick, or ``None`` before the first one."""
        self.reads += 1
        with self._lock:
            return self._latest

    def last_price(self) -> float | None:
        tick = self.read()
        return None if tick is None else tick.price

    # ------------------------------------------------------------- socket
    def _run(self) -> None:
        try:
            import socketio
            import ssl
        except ImportError as exc:
            self.last_error = f"socket.io unavailable: {exc}"
            LOGGER.warning(self.last_error)
            return

        ca_certs = None
        try:
            import certifi

            ca_certs = certifi.where()
        except Exception:  # noqa: BLE001 - TLS fallback is fine
            pass
        sslopt = {"cert_reqs": ssl.CERT_REQUIRED}
        if ca_certs:
            sslopt["ca_certs"] = ca_certs

        sio = socketio.Client(
            reconnection=True,
            websocket_extra_options={"sslopt": sslopt},
        )
        self._sio = sio

        @sio.event
        def connect():  # type: ignore[no-redef]
            topic = f"{self.symbol.lower()}@ticker"
            sio.emit("subscribe", {"params": [topic]})
            LOGGER.info("feed socket connected; subscribed to %s", topic)

        @sio.event
        def connect_error(data):  # type: ignore[no-redef]
            self.last_error = f"socket connect error: {data}"
            LOGGER.warning(self.last_error)

        @sio.on("24hrTicker")
        def on_ticker(data):
            tick = _socket_tick(data, self.symbol, self.clock)
            if tick is not None:
                with self._lock:
                    self._latest = tick

        try:
            sio.connect(self.url, transports=["websocket"], wait_timeout=10)
            sio.wait()
        except Exception as exc:  # noqa: BLE001 - surfaced on read()/logs
            self.last_error = f"socket error: {exc}"
            LOGGER.warning(self.last_error)
