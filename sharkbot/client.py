"""Thin, dependency-free REST client for the Shark Exchange API.

Uses only the standard library (``urllib``), because this machine has no
``requests``.  Every call:
  * carries a millisecond ``timestamp`` in its signed payload,
  * is signed with HMAC-SHA256 (query string for GET, compact JSON for the
    body of POST/PATCH/PUT/DELETE),
  * has a hard socket timeout,
  * is rate limited per bucket so the documented limits are never exceeded,
  * never puts the api-key or signature into a log line.
"""

from __future__ import annotations

import email.utils
import json
import logging
import os
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .signing import compact_json, query_string, sign

LOGGER = logging.getLogger("sharkbot.client")

PUBLIC_PREFIX = "/v1/market"

# ``exchangeInfo`` is fully public and REJECTS a timestamp in the query
# (HTTP 400 "property timestamp should not exist"), so it is listed explicitly
# rather than relying on the ``/v1/market`` prefix.
PUBLIC_PATHS = frozenset({"/v1/exchange/exchangeInfo"})

# Cloudflare in front of api.sharkexchange.in rejects the default
# ``Python-urllib/3.x`` User-Agent with a 403 "Access denied" page, so every
# request identifies itself as a normal HTTP client instead.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

_SSL_CONTEXT = None


def _ssl_context() -> "ssl.SSLContext":
    """Build the TLS context used for every connection.

    Resolution order:
      1. An explicit operator override via ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``
         is honoured as-is.
      2. Otherwise the default OpenSSL store is used and *augmented* (not
         replaced) with the ``certifi`` CA bundle when installed.  Merging is
         strictly safer than ``create_default_context(cafile=...)``, which
         discards the OS trust store: it still verifies corporate/AV roots
         that certifi lacks, and an incomplete server chain that one bundle
         cannot close may still resolve against the OS store.
    """
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not None:
        return _SSL_CONTEXT
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        _SSL_CONTEXT = ssl.create_default_context()
        return _SSL_CONTEXT
    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(cafile=certifi.where())
        LOGGER.debug("TLS: default store + certifi (%s)", certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        # certifi missing, unreadable, or its bundle failed to load — the
        # already-valid default store is still fine; just say so.
        LOGGER.warning("TLS: certifi unavailable/unreadable; using default store only")
    _SSL_CONTEXT = ctx
    return _SSL_CONTEXT


def _server_epoch_from_headers(headers: object) -> float | None:
    """Read the exchange's clock out of the HTTP ``Date`` response header."""
    if not headers:
        return None
    try:
        raw = headers.get("Date")  # type: ignore[attr-defined]
    except AttributeError:
        return None
    if not raw:
        return None
    try:
        return email.utils.parsedate_to_datetime(raw).timestamp()
    except (TypeError, ValueError):
        return None


class ClockSync:
    """Keeps timestamps aligned with the EXCHANGE clock, not the local one.

    The API rejects a request whose ``timestamp`` is more than 5 seconds away
    from its own clock (error 4008, "Timestamp older than 5 seconds").  A local
    machine that drifts - even by a minute - therefore cannot trade at all, and
    no amount of correct signing helps.  The offset is measured from the HTTP
    ``Date`` header of a cheap request and added to every timestamp.

    ``Date`` has one-second granularity and the offset is measured from the
    moment the request was sent, so the resulting timestamp can sit slightly
    AHEAD of the server.  That is the safe direction: the server only complains
    about timestamps that are too old.
    """

    def __init__(
        self,
        fetch_server_epoch,
        *,
        refresh_s: float = 120.0,
        clock=time.time,
        warn_above_s: float = 5.0,
    ) -> None:
        self._fetch = fetch_server_epoch
        self._refresh_s = refresh_s
        self._clock = clock
        self._offset = 0.0
        self._synced_at: float | None = None
        self._warn_above_s = warn_above_s
        self.last_skew = 0.0
        self.ever_synced = False

    @property
    def offset(self) -> float:
        return self._offset

    def now(self) -> float:
        """Server-corrected epoch seconds."""
        if self._needs_sync():
            self.sync()
        return self._clock() + self._offset

    def _needs_sync(self) -> bool:
        if self._synced_at is None:
            return True
        return self._clock() - self._synced_at >= self._refresh_s

    def invalidate(self) -> None:
        """Force a re-measurement on the next timestamp (used after error 4008)."""
        self._synced_at = None

    def sync(self) -> float:
        local = self._clock()
        try:
            server = self._fetch()
        except Exception as exc:  # noqa: BLE001 - a clock probe must never break a request
            LOGGER.debug("clock probe failed: %s", exc)
            server = None
        # remember the attempt either way, so a broken probe cannot cause a
        # probe storm on every single request
        self._synced_at = local
        if server is None:
            return self._offset
        self._offset = server - local
        self.last_skew = self._offset
        self.ever_synced = True
        if abs(self._offset) >= self._warn_above_s:
            LOGGER.warning(
                "local clock is %+.1fs away from the exchange clock - timestamps "
                "are being corrected automatically (consider fixing the system time)",
                self._offset,
            )
        else:
            LOGGER.debug("clock offset %+.2fs", self._offset)
        return self._offset


def _coerce_code(value: Any) -> Any:
    """Normalise an exchange error code to an int when possible.

    The exchange sends the code as a number OR as a string depending on the
    endpoint.  The router compares codes against sets of ints (2305, 2306,
    2312, 2313, 2314), so a string ``"2314"`` fails every comparison and turns
    a tolerated "preference locked, keep the existing setting" into a fatal
    error that stops the bot before it can place a single order.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return value


class SharkError(RuntimeError):
    """An error the exchange returned, or a transport failure."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: Any = None,
        payload: Any = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = _coerce_code(code)
        self.payload = payload
        self.retryable = retryable


@dataclass
class _Bucket:
    """Token bucket: ``calls`` requests per ``period`` seconds."""

    calls: int
    period: float
    tokens: float = 0.0
    updated: float = 0.0

    def configure(self, now: float) -> None:
        if self.updated == 0.0:
            self.tokens = float(self.calls)
            self.updated = now

    def take(self, now: float) -> float:
        """Consume a token; return the number of seconds to wait first."""
        self.configure(now)
        self.tokens = min(
            float(self.calls), self.tokens + (now - self.updated) * (self.calls / self.period)
        )
        self.updated = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return 0.0
        return (1.0 - self.tokens) * (self.period / self.calls)


class RateLimiter:
    """Buckets documented in the API reference."""

    def __init__(self) -> None:
        self._buckets = {
            "place-order": _Bucket(calls=20, period=1.0),
            "delete-order": _Bucket(calls=30, period=60.0),
            "default": _Bucket(calls=60, period=60.0),
        }

    def bucket_for(self, method: str, path: str) -> str:
        if "/order/place-order" in path:
            return "place-order"
        if method == "DELETE" and "/order/" in path:
            return "delete-order"
        return "default"

    def acquire(self, method: str, path: str) -> float:
        name = self.bucket_for(method, path)
        waited = 0.0
        while True:
            now = time.monotonic()
            delay = self._buckets[name].take(now)
            if delay <= 0:
                return waited
            sleep_for = min(delay, 2.0)
            LOGGER.debug("rate limit %s: sleeping %.2fs", name, sleep_for)
            time.sleep(sleep_for)
            waited += sleep_for


class SharkClient:
    """Signed REST access to the futures API."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = "https://api.sharkexchange.in",
        *,
        timeout: float = 15.0,
        max_retries: int = 3,
        limiter: RateLimiter | None = None,
        clock=time.time,
        clock_sync: ClockSync | None = None,
    ) -> None:
        self.api_key = api_key
        self._secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.limiter = limiter or RateLimiter()
        self._clock = clock
        self.clock_sync = clock_sync or ClockSync(
            self._read_server_epoch, clock=clock
        )

    # ------------------------------------------------------------- helpers
    def _read_server_epoch(self) -> float | None:
        """The exchange's current time, read from a response ``Date`` header."""
        request = urllib.request.Request(self.base_url + "/", method="HEAD")
        for key, value in DEFAULT_HEADERS.items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(
                request, timeout=min(self.timeout, 10.0), context=_ssl_context()
            ) as response:
                return _server_epoch_from_headers(response.headers)
        except urllib.error.HTTPError as exc:
            # a 404 still carries the Date header - that is all we need
            return _server_epoch_from_headers(exc.headers)
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
            return None

    def _timestamp(self) -> str:
        return str(int(self.clock_sync.now() * 1000))

    def _url(self, path: str, query: str = "") -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base_url}{path}" + (f"?{query}" if query else "")

    @staticmethod
    def _is_public(path: str) -> bool:
        clean = path.split("?", 1)[0]
        return clean.startswith(PUBLIC_PREFIX) or clean.rstrip("/") in PUBLIC_PATHS

    def _execute(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        request = urllib.request.Request(url, data=body, method=method)
        merged = dict(DEFAULT_HEADERS)
        merged.update(headers or {})
        for key, value in merged.items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout, context=_ssl_context()
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:  # 4xx / 5xx
            raw = exc.read()
            text = raw.decode("utf-8", errors="replace") if raw else ""
            raise self._api_error(exc.code, text) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
            # A certificate-verification failure is deterministic: retrying
            # will always fail, so do not mark it retryable.
            retryable = True
            if isinstance(exc, urllib.error.URLError) and isinstance(
                exc.reason, ssl.SSLCertVerificationError
            ):
                retryable = False
            raise SharkError(
                f"network error calling {url}: {exc}", retryable=retryable
            ) from exc
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise SharkError(
                f"unreadable response from {url}: {raw[:200]!r}", retryable=True
            ) from exc

    @staticmethod
    def _api_error(status: int, text: str) -> SharkError:
        code: Any = None
        message = _clean_message(text)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        else:
            if isinstance(payload, dict):
                code = _coerce_code(
                    payload.get("code") or payload.get("errorCode") or payload.get("error")
                )
                message = str(
                    payload.get("message")
                    or payload.get("error")
                    or payload.get("msg")
                    or message
                )
        return SharkError(
            f"HTTP {status}: {code if code is not None else ''} {message}".strip(),
            status=status,
            code=code,
            payload=payload,
            retryable=status >= 500 or status == 429,
        )

    def _with_retries(self, call):
        delay = 0.5
        last: SharkError | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return call()
            except SharkError as exc:
                last = exc
                if not exc.retryable or attempt == self.max_retries:
                    raise
                LOGGER.warning(
                    "attempt %d/%d failed (%s); retrying in %.1fs",
                    attempt,
                    self.max_retries,
                    exc,
                    delay,
                )
                time.sleep(delay + random.uniform(0, 0.25))
                delay = min(delay * 2, 8.0)
        raise last or SharkError("request failed")

    # -------------------------------------------------------------- public
    def request(self, method: str, path: str, params: dict[str, Any] | None = None) -> Any:
        """One API call.  ``params`` are query parameters for GET, body otherwise."""
        method = method.upper()
        public = self._is_public(path) and method == "GET"

        def call() -> Any:
            self.limiter.acquire(method, path)
            if method == "GET":
                query_params = dict(params or {})
                if not public:
                    # _timestamp() goes through ClockSync.now(), which measures
                    # and applies the exchange-clock offset before answering
                    query_params["timestamp"] = self._timestamp()
                query = query_string(query_params)
                headers: dict[str, str] = {}
                if not public:
                    headers = {
                        "api-key": self.api_key,
                        "signature": sign(self._secret, query),
                        "accept": "*/*",
                    }
                return self._execute(method, self._url(path, query), headers=headers)

            payload = dict(params or {})
            payload.setdefault("timestamp", self._timestamp())
            body_text = compact_json(payload)
            signature = sign(self._secret, body_text)
            headers = {
                "api-key": self.api_key,
                "signature": signature,
                "Content-Type": "application/json",
                "accept": "*/*",
            }
            return self._execute(
                method,
                self._url(path),
                body=body_text.encode("utf-8"),
                headers=headers,
            )

        return self._with_retries(call)

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params)

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("POST", path, payload)

    def delete(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        return self.request("DELETE", path, payload or {})

    # ------------------------------------------------------- typed helpers
    def exchange_info(self, market: str | None = None) -> dict[str, Any]:
        params = {"market": market} if market else {}
        data = self.get("/v1/exchange/exchangeInfo", params)
        return data if isinstance(data, dict) else {}

    def ticker(self, symbol: str) -> dict[str, Any]:
        data = self.get(f"/v1/market/ticker24Hr/{symbol}")
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            return data["data"]
        return data if isinstance(data, dict) else {}

    def depth(self, symbol: str) -> dict[str, Any]:
        data = self.get(f"/v1/market/depth/{symbol}")
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            return data["data"]
        return data if isinstance(data, dict) else {}

    def positions(self, status: str = "OPEN", symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"sortOrder": "desc", "pageSize": "100"}
        if symbol:
            params["symbol"] = symbol
        data = self.get(f"/v1/positions/{status.upper()}", params)
        return _as_list(data)

    def closed_positions(
        self,
        symbol: str | None = None,
        *,
        page_size: int = 100,
    ) -> list[dict[str, Any]]:
        """Positions the exchange has already settled, newest first.

        This is the only place a *realised* result exists: an OPEN record has
        ``realizedProfit: null``, a CLOSED one carries the number the exchange
        actually booked.  Trading off anything else (a balance delta, a price
        move) is a guess, which is exactly what produced wrong P&L.
        """
        params: dict[str, Any] = {"sortOrder": "desc", "pageSize": str(page_size)}
        if symbol:
            params["symbol"] = symbol
        return _as_list(self.get("/v1/positions/CLOSED", params))

    def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"sortOrder": "desc", "pageSize": "100"}
        if symbol:
            params["symbol"] = symbol
        return _as_list(self.get("/v1/order/open-orders", params))

    def futures_wallet(self, margin_asset: str = "INR") -> dict[str, Any]:
        data = self.get(
            "/v1/wallet/futures-wallet/details", {"marginAsset": margin_asset}
        )
        return data if isinstance(data, dict) else {}

    def update_leverage(self, contract: str, leverage: int) -> dict[str, Any]:
        data = self.post(
            "/v1/exchange/update/leverage",
            {"leverage": int(leverage), "contractName": contract},
        )
        return data if isinstance(data, dict) else {"raw": data}

    def update_preference(
        self, contract: str, leverage: int, margin_mode: str
    ) -> dict[str, Any]:
        data = self.post(
            "/v1/exchange/update/preference",
            {
                "leverage": int(leverage),
                "marginMode": margin_mode.upper(),
                "contractName": contract,
            },
        )
        return data if isinstance(data, dict) else {"raw": data}

    def place_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = self.post("/v1/order/place-order", payload)
        return data if isinstance(data, dict) else {"raw": data}

    def cancel_all_orders(self) -> dict[str, Any]:
        data = self.delete("/v1/order/cancel-all-orders", {})
        return data if isinstance(data, dict) else {"raw": data}

    def close_all_positions(self) -> dict[str, Any]:
        data = self.delete("/v1/positions/close-all-positions", {})
        return data if isinstance(data, dict) else {"raw": data}


def _clean_message(text: str, limit: int = 300) -> str:
    """Turn an error body into one readable line.

    Cloudflare answers with a full HTML page; quoting the first 400 characters
    of it buries the actual cause, so the title (or the first non-tag text) is
    extracted instead.
    """
    if not text:
        return ""
    if "<html" in text.lower() or "<!doctype" in text.lower():
        title = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
        if title:
            return f"HTML error page: {' '.join(title.group(1).split())}"[:limit]
        body = re.sub(r"<[^>]+>", " ", text)
        return f"HTML error page: {' '.join(body.split())}"[:limit]
    return " ".join(text.split())[:limit]


def _as_list(data: Any) -> list[dict[str, Any]]:
    """Positions/orders come back either as a bare array or wrapped in 'data'."""
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("data", "positions", "orders", "result"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def redact(value: str, keep: int = 4) -> str:
    """Show only the tail of a secret so it can appear in a log line."""
    if not value:
        return ""
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * (len(value) - keep) + value[-keep:]


def unquote_pairs(encoded: str) -> dict[str, str]:
    """Inverse of ``query_string`` — handy for tests and debugging."""
    pairs = urllib.parse.parse_qsl(encoded, keep_blank_values=True)
    return dict(pairs)
