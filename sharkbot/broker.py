"""Order routing for the Index Cross bot.

This is the only module that talks to the exchange about orders, and it is
kept separate from the engine on purpose: the engine decides ``CALL``/``PUT``,
this module decides which *future* to trade and at what size.

Facts it relies on (verified against ``/v1/exchange/exchangeInfo``):

* SOLINR is a PERPETUAL contract quoted in INR, ``pricePrecision = 0``,
  ``quantityPrecision = 2``, market ``minQty = 0.01`` / ``maxQty = 1500``,
  ``MIN_NOTIONAL = 554.9325`` INR, ``maxLeverage = 100``.
* The exchange refuses a second position on the same contract pair
  (error 3014) and a second open order (error 3013), so opening a new side
  always closes the old one first.
* Leverage/margin mode cannot be changed while a position or an order exists
  (errors 2305, 2306, 2312, 2313).
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any, Callable

from .client import SharkClient, SharkError

LOGGER = logging.getLogger("sharkbot.broker")

# exchange error codes the router understands
ERR_OPEN_POSITION = 3014
ERR_OPEN_ORDER = 3013
ERR_MIN_NOTIONAL = 3010
ERR_INSUFFICIENT_MARGIN = 3018
ERR_LEVERAGE_LOCKED = {2305, 2306, 2312, 2313, 2314}

# "The exchange will not change my preference" — refused, not broken.  The
# account keeps whatever leverage / margin mode it already has and the bot
# carries on, because placing an order never required this call to succeed.
ERR_PREFERENCE_DENIED = {4002}


class BrokerError(RuntimeError):
    """A trading action could not be completed safely."""


def _is_access_denied(exc: SharkError) -> bool:
    """True when the exchange DENIED access to the API key (403 + 4002).

    This is a permission refusal, not a transient failure: the key is valid
    and the signature is accepted, but the key is not authorized for the
    endpoint.  Retrying cannot help, so it must never be treated as retryable.
    """
    # A server failure is a real problem, whatever code it carries.
    if exc.status is not None and exc.status >= 500:
        return False
    return exc.status == 403 and exc.code == 4002


def _is_refused_preference(exc: SharkError) -> bool:
    """True when the exchange REFUSED the preference rather than failing.

    Two shapes mean "you may not change this":
      * the locked/dependency codes in ``ERR_LEVERAGE_LOCKED`` (a position or an
        order exists, cross margin is not enabled, …);
      * an access refusal — ``403`` with ``4002`` — which is what the live
        exchange answered for ``update/preference`` on an API key that is not
        allowed to change contract preferences.

    Anything else (a 5xx, a bad signature, a network failure) is a real problem
    and must keep raising.
    """
    code = exc.code
    # A server failure is a real problem, whatever code it carries: never
    # tolerate it, or a broken exchange would look like a refused preference.
    if exc.status is not None and exc.status >= 500:
        return False
    if isinstance(code, int) and code in ERR_LEVERAGE_LOCKED:
        return True
    if isinstance(code, int) and code in ERR_PREFERENCE_DENIED:
        return True
    # 403 = the key may not change contract preferences.  That is still only a
    # refusal: the account keeps its current leverage and margin mode, and a
    # genuinely unusable key fails loudly later on the order itself.
    return exc.status == 403


@dataclass(frozen=True)
class ContractRules:
    symbol: str
    price_precision: int
    quantity_precision: int
    min_qty: float
    max_qty: float
    min_notional: float
    max_leverage: int
    taker_fee_pct: float

    @classmethod
    def from_exchange_info(cls, info: dict[str, Any], symbol: str) -> "ContractRules":
        contracts = info.get("contracts") if isinstance(info, dict) else None
        if not isinstance(contracts, list):
            raise BrokerError("exchangeInfo did not contain a contracts array")
        contract = None
        for item in contracts:
            if isinstance(item, dict) and str(item.get("name", "")).upper() == symbol.upper():
                contract = item
                break
        if contract is None:
            names = [
                str(item.get("name"))
                for item in contracts
                if isinstance(item, dict) and item.get("name")
            ]
            raise BrokerError(
                f"contract {symbol} is not listed on this exchange "
                f"(known symbols include: {', '.join(names[:8])} ...)"
            )

        min_qty = 0.0
        max_qty = math.inf
        min_notional = 0.0
        for rule in contract.get("filters") or []:
            if not isinstance(rule, dict):
                continue
            kind = str(rule.get("filterType", ""))
            if kind.endswith("QTY_SIZE"):
                min_qty = max(min_qty, _to_float(rule.get("minQty"), 0.0))
                max_qty = min(max_qty, _to_float(rule.get("maxQty"), math.inf))
            elif kind == "MIN_NOTIONAL":
                min_notional = max(min_notional, _to_float(rule.get("notional"), 0.0))

        return cls(
            symbol=str(contract.get("name", symbol)).upper(),
            price_precision=_to_int(contract.get("pricePrecision"), 0),
            quantity_precision=_to_int(contract.get("quantityPrecision"), 2),
            min_qty=min_qty,
            max_qty=max_qty,
            min_notional=min_notional,
            max_leverage=_to_int(contract.get("maxLeverage"), 1),
            taker_fee_pct=_to_float(contract.get("takerFee"), 0.0),
        )


def _to_float(value: Any, default: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _to_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _record_epoch(record: dict[str, Any]) -> float | None:
    """When a position record settled, in epoch seconds (``None`` = unknown).

    The exchange answers epoch milliseconds in some builds and an ISO-8601
    string in others, so both shapes are accepted and anything unreadable
    stays ``None`` instead of being guessed into the current time.
    """
    for key in ("updatedTime", "closeTime", "closedTime", "createdTime"):
        raw = record.get(key)
        if raw is None:
            continue
        if isinstance(raw, (int, float)):
            number = float(raw)
        else:
            text = str(raw).strip()
            if not text:
                continue
            try:
                number = float(text)
            except ValueError:
                number = math.nan
            if not math.isfinite(number):
                try:
                    return datetime.fromisoformat(
                        text.replace("Z", "+00:00")
                    ).timestamp()
                except ValueError:
                    continue
        if not math.isfinite(number):
            continue
        # milliseconds since the epoch are ~1e12; seconds are ~1e9
        return number / 1000.0 if abs(number) > 1e11 else number
    return None


def floor_to_step(value: float, precision: int) -> float:
    """Round a quantity DOWN to the contract's precision (never over-size)."""
    if precision < 0:
        precision = 0
    quant = Decimal(1).scaleb(-precision)
    return float(Decimal(str(value)).quantize(quant, rounding=ROUND_DOWN))


@dataclass
class Position:
    """The slice of a position record the bot actually needs."""

    position_id: str
    symbol: str
    side: str  # LONG / SHORT
    quantity: float
    entry_price: float
    margin: float
    leverage: int
    unrealised_pnl: float

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Position | None":
        """Return ``None`` when the record is unreadable — never guess a size."""
        symbol = payload.get("contractPair") or payload.get("symbol")
        quantity = _to_float(payload.get("quantity"), math.nan)
        if not isinstance(symbol, str) or not math.isfinite(quantity):
            return None
        if quantity <= 0:
            return None
        side = str(payload.get("positionType") or "").upper()
        if side not in {"LONG", "SHORT"}:
            # a position with an unknown direction cannot be closed safely
            return None
        return cls(
            position_id=str(payload.get("positionId") or payload.get("id") or ""),
            symbol=symbol.upper(),
            side=side,
            quantity=quantity,
            entry_price=_to_float(payload.get("entryPrice"), math.nan),
            margin=_to_float(payload.get("marginInMarginAsset"), _to_float(payload.get("margin"), 0.0)),
            leverage=_to_int(payload.get("leverage"), 0),
            unrealised_pnl=_to_float(payload.get("unrealisedPnl"), 0.0),
        )


class Broker:
    """Places and closes futures positions for one contract pair."""

    def __init__(
        self,
        client: SharkClient,
        *,
        symbol: str,
        margin_asset: str = "INR",
        leverage: int = 20,
        margin_mode: str = "ISOLATED",
        margin_per_trade: float = 100.0,
        fixed_quantity: float | None = None,
        device_type: str = "WEB",
        user_category: str = "EXTERNAL",
        rules: ContractRules | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.client = client
        self.symbol = symbol.upper()
        self.margin_asset = margin_asset.upper()
        self.leverage = int(leverage)
        self.margin_mode = margin_mode.upper()
        self.margin_per_trade = float(margin_per_trade)
        self.fixed_quantity = fixed_quantity
        self.device_type = device_type
        self.user_category = user_category
        self.sleep = sleep
        self.clock = clock
        self._rules = rules

    # ------------------------------------------------------------- contract
    @property
    def rules(self) -> ContractRules:
        if self._rules is None:
            self._rules = ContractRules.from_exchange_info(
                self.client.exchange_info(market=self.margin_asset), self.symbol
            )
        return self._rules

    def load_rules(self) -> ContractRules:
        self._rules = None
        return self.rules

    # --------------------------------------------------------------- sizing
    def notional_for_trade(self) -> float:
        return self.margin_per_trade * self.leverage

    def margin_that_fits(self, available: float | None) -> tuple[float, str | None]:
        """Clamp the per-trade margin to what the wallet can actually cover.

        A configured margin larger than the free balance would make the very
        first order fail with "Insufficient margin" (error 3018).  Rather than
        sitting idle, the bot spends at most ``available`` minus a small buffer
        and says so out loud.  Returns ``(margin, note)``.
        """
        if self.fixed_quantity is not None:
            return self.margin_per_trade, None
        if available is None or not math.isfinite(available) or available <= 0:
            return self.margin_per_trade, None
        budget = available * 0.98  # keep a hair back for fees
        if budget >= self.margin_per_trade:
            return self.margin_per_trade, None
        note = (
            f"configured margin {self.margin_per_trade:.2f} {self.margin_asset} exceeds "
            f"the available balance {available:.2f}; using {budget:.2f} instead"
        )
        return budget, note

    def minimum_margin_required(self, price: float) -> float:
        """The smallest margin that still clears the exchange's notional floor."""
        rules = self.rules
        if rules.min_notional <= 0:
            return 0.0
        return rules.min_notional / max(1, self.leverage)

    def quantity_for_price(self, price: float, available: float | None = None) -> float:
        """Size the order so the position carries the configured margin."""
        if not math.isfinite(price) or price <= 0:
            raise BrokerError(f"cannot size an order at price {price!r}")
        rules = self.rules
        if self.fixed_quantity is not None:
            qty = self.fixed_quantity
        else:
            margin, note = self.margin_that_fits(available)
            if note:
                LOGGER.warning(note)
            qty = (margin * self.leverage) / price
        qty = floor_to_step(qty, rules.quantity_precision)
        if qty <= 0:
            raise BrokerError(
                f"computed quantity is zero at price {price}: raise "
                f"MARGIN_PER_TRADE_INR (currently {self.margin_per_trade})"
            )
        if rules.min_qty and qty < rules.min_qty:
            raise BrokerError(
                f"quantity {qty} is below the contract minimum {rules.min_qty}"
            )
        if qty > rules.max_qty:
            qty = floor_to_step(rules.max_qty, rules.quantity_precision)
            LOGGER.warning("order size clamped to the contract maximum %s", rules.max_qty)
        notional = qty * price
        if rules.min_notional and notional < rules.min_notional:
            needed = self.minimum_margin_required(price)
            raise BrokerError(
                f"order notional {notional:.2f} {self.margin_asset} is below the "
                f"exchange minimum {rules.min_notional} {self.margin_asset} "
                f"(that needs at least {needed:.2f} {self.margin_asset} of margin at "
                f"{self.leverage}x); raise MARGIN_PER_TRADE_INR, LEVERAGE or the balance"
            )
        return qty

    # ----------------------------------------------------------- preference
    def ensure_preferences(self) -> dict[str, Any]:
        """Apply leverage and margin mode, tolerating a REFUSED preference.

        Placing an order never depends on this call succeeding: if the exchange
        will not change the preference, the account simply keeps the leverage
        and margin mode it already has.  Refusals are therefore tolerated by
        CODE (``2305``/``2306``/``2312``/``2313``/``2314`` locked) and by the
        access-denied pair the exchange actually returns — ``403`` with
        ``4002``.  Leaving 4002 fatal stopped the whole bot loop at startup in
        LIVE mode before a single order could be placed.

        A genuinely unrelated failure still raises, so a real problem is never
        hidden.
        """
        self.rules  # fail early if the symbol is not listed
        try:
            return self.client.update_preference(
                self.symbol, self.leverage, self.margin_mode
            )
        except SharkError as exc:
            if _is_refused_preference(exc):
                LOGGER.warning(
                    "leverage/margin mode could not be applied (%s) — keeping the "
                    "account's existing setting and carrying on",
                    exc,
                )
                return {"skipped": True, "reason": str(exc)}
            raise

    def ensure_leverage(self) -> dict[str, Any]:
        try:
            return self.client.update_leverage(self.symbol, self.leverage)
        except SharkError as exc:
            if exc.code in {2305, 2306}:
                LOGGER.warning("leverage update refused (%s); keeping current", exc)
                return {"skipped": True, "reason": str(exc)}
            raise

    # ------------------------------------------------------------- position
    def open_position(self, symbol: str | None = None) -> Position | None:
        """The single open position for this symbol, or ``None`` when flat."""
        symbol = (symbol or self.symbol).upper()
        try:
            records = self.client.positions("OPEN", symbol)
        except SharkError as exc:
            if _is_access_denied(exc):
                raise BrokerError(
                    f"the API key is not authorized to read positions ({exc}) — "
                    "regenerate it in the Shark Exchange account with the "
                    "required permissions; without the book the bot cannot trade"
                ) from exc
            raise
        for record in records:
            position = Position.from_payload(record)
            if position is None:
                # unreadable record: refuse to pretend the book is flat
                raise BrokerError(f"unreadable open position record: {record!r}")
            if position.symbol == symbol:
                return position
        return None

    def flat_quantity(self) -> float | None:
        """``None`` = unknown (read failed), ``0.0`` = flat, ``>0`` = open."""
        try:
            position = self.open_position()
        except (SharkError, BrokerError) as exc:
            LOGGER.warning("position book unreadable: %s", exc)
            return None
        return 0.0 if position is None else position.quantity

    # ---------------------------------------------------------------- entry
    def open(self, side: str, price: float) -> Position:
        """Open a LONG (``CALL``) or SHORT (``PUT``) position."""
        side = side.upper()
        if side not in {"LONG", "SHORT"}:
            raise BrokerError(f"side must be LONG or SHORT, got {side!r}")

        existing = self.open_position()
        if existing is not None:
            raise BrokerError(
                f"refusing to open {side}: a {existing.side} position of "
                f"{existing.quantity} {self.symbol} is still open"
            )
        available = self.available_balance()
        quantity = self.quantity_for_price(price, available=available)
        self._cancel_open_orders()

        payload = {
            "placeType": "ORDER_FORM",
            "quantity": quantity,
            "side": "BUY" if side == "LONG" else "SELL",
            "symbol": self.symbol,
            "type": "MARKET",
            "reduceOnly": False,
            "marginAsset": self.margin_asset,
            "deviceType": self.device_type,
            "userCategory": self.user_category,
        }
        LOGGER.info(
            "opening %s %s qty=%s (~%.2f %s notional at %s)",
            side,
            self.symbol,
            quantity,
            quantity * price,
            self.margin_asset,
            price,
        )
        try:
            response = self.client.place_order(payload)
        except SharkError as exc:
            raise BrokerError(f"exchange rejected the {side} order: {exc}") from exc

        position = self._await_position(expect_open=True)
        if position is None:
            raise BrokerError(
                f"{side} order was accepted but no position appeared — check the "
                f"exchange UI before trading again (response: {response!r})"
            )
        return position

    # ---------------------------------------------------------------- close
    def _reduce_payload(self, position: Position) -> dict[str, Any]:
        """The order that REDUCES one existing position.

        The exchange only reduces an EXISTING position when the order names it:
        ``placeType: POSITION`` plus ``positionId`` (documented on
        /v1/order/place-order).  Sending ``ORDER_FORM`` + ``reduceOnly``
        instead makes the exchange read it as a brand-new opening order for
        the full notional, which the wallet cannot margin — error 3018
        "Insufficient margin" on every square-off, so the position stays open
        forever and the bot can never take another trade.
        """
        return {
            "placeType": "POSITION",
            "positionId": position.position_id,
            "quantity": position.quantity,
            "side": "SELL" if position.side == "LONG" else "BUY",
            "symbol": position.symbol,
            "type": "MARKET",
            "reduceOnly": True,
            "marginAsset": self.margin_asset,
            "deviceType": self.device_type,
            "userCategory": self.user_category,
        }

    def close(self, reason: str = "strategy exit") -> bool:
        """Square off the open position.  Returns True when the book is flat."""
        position = self.open_position()
        if position is None:
            return True
        if not position.position_id:
            raise BrokerError(
                "the open position has no positionId, so it cannot be reduced "
                "safely — check the exchange UI"
            )
        self._cancel_open_orders()
        LOGGER.info(
            "closing %s %s qty=%s (%s)",
            position.side,
            position.symbol,
            position.quantity,
            reason,
        )
        try:
            self.client.place_order(self._reduce_payload(position))
        except SharkError as exc:
            raise BrokerError(f"exchange rejected the closing order: {exc}") from exc
        return self._await_flat()

    # ------------------------------------------------------------ realised
    @staticmethod
    def _realised_of(record: dict[str, Any]) -> float | None:
        """The settled result the exchange booked for one closed position."""
        for key in ("realizedProfit", "realisedProfit", "realizedPnl", "realisedPnl"):
            value = _to_float(record.get(key), math.nan)
            if math.isfinite(value):
                return value
        return None

    def realised_pnl_for(
        self,
        position_id: str,
        *,
        symbol: str | None = None,
        timeout: float = 8.0,
        interval: float = 0.5,
    ) -> float | None:
        """The exchange's own realised P&L for a position we just closed.

        A CLOSED record appears only once the exchange has settled the close,
        so this polls briefly instead of accepting the empty list it gets in
        the first moment.  ``None`` means "not known yet" — never zero, and
        never a number derived from a price or a balance.
        """
        if not position_id:
            return None
        symbol = (symbol or self.symbol).upper()
        deadline = self.clock() + timeout
        while True:
            try:
                records = self.client.positions("CLOSED", symbol)
            except SharkError as exc:
                LOGGER.warning("closed-position history unavailable: %s", exc)
                return None
            for record in records:
                if not isinstance(record, dict):
                    continue
                record_id = str(
                    record.get("positionId") or record.get("id") or ""
                )
                if record_id != position_id:
                    continue
                realised = self._realised_of(record)
                if realised is not None:
                    return realised
            if self.clock() >= deadline:
                LOGGER.warning(
                    "no settled result for position %s after %.1fs — the P&L for "
                    "this trade stays unknown rather than guessed",
                    position_id,
                    timeout,
                )
                return None
            self.sleep(interval)

    def closed_realised_pnl(
        self, *, since_ts: float | None = None, symbol: str | None = None
    ) -> tuple[float, int] | None:
        """Sum of the exchange's realised results, plus how many trades.

        ``None`` means the history could not be read — the caller must keep
        its current figure instead of treating an unreadable book as zero.
        """
        symbol = (symbol or self.symbol).upper()
        try:
            records = self.client.closed_positions(symbol)
        except SharkError as exc:
            LOGGER.warning("closed-position history unavailable: %s", exc)
            return None
        total = 0.0
        counted = 0
        for record in records:
            if not isinstance(record, dict):
                continue
            if since_ts is not None:
                settled_at = _record_epoch(record)
                if settled_at is not None and settled_at < since_ts:
                    continue
            realised = self._realised_of(record)
            if realised is None:
                continue
            total += realised
            counted += 1
        return total, counted

    def scan_positions(self) -> tuple[list[Position], int]:
        """Every open position the account holds, plus how many were unreadable.

        The second number is the whole point: a record the bot cannot parse is
        **unknown**, not flat.  Silently dropping it would let the Stop flow
        report a clean square-off while a real position is still open.
        """
        readable: list[Position] = []
        unreadable = 0
        for record in self.client.positions("OPEN"):
            position = Position.from_payload(record)
            if position is None:
                unreadable += 1
                LOGGER.warning("unreadable open position record: %r", record)
                continue
            readable.append(position)
        return readable, unreadable

    def open_positions(self) -> list[Position]:
        """EVERY readable open position, across all pairs."""
        readable, _unreadable = self.scan_positions()
        return readable

    def close_all(self, reason: str = "square off every position") -> tuple[int, int]:
        """Send a reduce order for EVERY open position.  Returns (sent, still open).

        Used by the Stop flow, which must leave the account flat before the
        process exits.  It is deliberately separate from :meth:`close` (which is
        the single tracked leg, with its PnL bookkeeping): this one sweeps
        whatever the account still holds, including legs the bot did not open.

        ``still_open`` is ``-1`` when the book could not be fully read — unknown
        is never reported as "nothing left".
        """
        positions, unreadable = self.scan_positions()
        if unreadable:
            LOGGER.error(
                "%d open position record(s) could not be read — they will NOT be "
                "closed automatically; check the exchange UI",
                unreadable,
            )
        if not positions:
            return 0, (-1 if unreadable else 0)
        self._cancel_open_orders()
        sent = 0
        for position in positions:
            if not position.position_id:
                LOGGER.error(
                    "cannot reduce %s %s: no positionId (check the exchange UI)",
                    position.side,
                    position.symbol,
                )
                continue
            LOGGER.info(
                "closing %s %s qty=%s (%s)",
                position.side,
                position.symbol,
                position.quantity,
                reason,
            )
            try:
                self.client.place_order(self._reduce_payload(position))
            except SharkError as exc:
                LOGGER.error(
                    "exchange rejected the closing order for %s: %s",
                    position.symbol,
                    exc,
                )
                continue
            sent += 1
        self._await_flat_all()
        try:
            remaining, still_unreadable = self.scan_positions()
        except SharkError as exc:
            LOGGER.warning("could not re-read the position book: %s", exc)
            return sent, -1
        if still_unreadable:
            return sent, -1
        return sent, len(remaining)

    def _await_flat_all(self, timeout: float = 8.0, interval: float = 0.5) -> bool:
        """Wait until the WHOLE account is flat.  Unknown is not flat."""
        deadline = self.clock() + timeout
        while True:
            try:
                remaining, unreadable = self.scan_positions()
                if not remaining and not unreadable:
                    return True
            except SharkError as exc:
                LOGGER.warning("position book unreadable while waiting: %s", exc)
            if self.clock() >= deadline:
                return False
            self.sleep(interval)

    def _cancel_open_orders(self) -> None:
        try:
            orders = self.client.open_orders(self.symbol)
        except SharkError as exc:
            LOGGER.warning("could not list open orders: %s", exc)
            return
        if not orders:
            return
        try:
            self.client.cancel_all_orders()
            LOGGER.info("cancelled %d stale open order(s)", len(orders))
        except SharkError as exc:
            LOGGER.warning("could not cancel open orders: %s", exc)

    # --------------------------------------------------------------- waiters
    def _await_position(
        self, *, expect_open: bool, timeout: float = 6.0, interval: float = 0.4
    ) -> Position | None:
        deadline = self.clock() + timeout
        while True:
            position = self.open_position()
            if expect_open and position is not None:
                return position
            if not expect_open and position is None:
                return None
            if self.clock() >= deadline:
                return position
            self.sleep(interval)

    def _await_flat(self, timeout: float = 8.0, interval: float = 0.5) -> bool:
        """A positive quantity still counts as 'close in flight'."""
        deadline = self.clock() + timeout
        while True:
            quantity = self.flat_quantity()
            if quantity == 0.0:
                return True
            if self.clock() >= deadline:
                LOGGER.error(
                    "position is still %s after %.1fs — close did not settle",
                    "unknown" if quantity is None else f"{quantity}",
                    timeout,
                )
                return False
            self.sleep(interval)

    # --------------------------------------------------------------- wallet
    def wallet(self) -> dict[str, Any]:
        return self.client.futures_wallet(self.margin_asset)

    def available_balance(self) -> float | None:
        try:
            wallet = self.wallet()
        except SharkError as exc:
            LOGGER.warning("wallet unavailable: %s", exc)
            return None
        for key in ("maxWithdrawableBalance", "withdrawableBalance", "walletBalance"):
            value = _to_float(wallet.get(key), math.nan)
            if math.isfinite(value):
                return value
        return None
