"""Paper (dry-run) broker.

Behaves like :class:`sharkbot.broker.Broker` but never sends an order.  It uses
the exchange's real contract rules for sizing, so a paper run reports exactly
the quantity, notional and margin the live run would have used.

The default is paper: live trading has to be asked for explicitly.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Callable

from .broker import BrokerError, ContractRules, Position, floor_to_step
from .client import SharkClient

LOGGER = logging.getLogger("sharkbot.paper")


class PaperBroker:
    """Simulated fills at the observed price."""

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
        rules: ContractRules | None = None,
        clock: Callable[[], float] | None = None,
        starting_balance: float = 10_000.0,
    ) -> None:
        self.client = client
        self.symbol = symbol.upper()
        self.margin_asset = margin_asset.upper()
        self.leverage = int(leverage)
        self.margin_mode = margin_mode.upper()
        self.margin_per_trade = float(margin_per_trade)
        self.fixed_quantity = fixed_quantity
        self._rules = rules
        self._position: Position | None = None
        self._balance = float(starting_balance)
        self._seq = 0
        self.clock = clock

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

    def ensure_preferences(self) -> dict[str, Any]:
        self.rules
        return {"paper": True, "leverage": self.leverage, "marginMode": self.margin_mode}

    def ensure_leverage(self) -> dict[str, Any]:
        return {"paper": True}

    # --------------------------------------------------------------- sizing
    def quantity_for_price(self, price: float, available: float | None = None) -> float:
        if not math.isfinite(price) or price <= 0:
            raise BrokerError(f"cannot size an order at price {price!r}")
        rules = self.rules
        if self.fixed_quantity is not None:
            qty = self.fixed_quantity
        else:
            margin = self.margin_per_trade
            if available is not None and available > 0:
                budget = available * 0.98
                if budget < margin:
                    LOGGER.warning(
                        "configured margin %.2f exceeds the available balance %.2f; "
                        "using %.2f instead",
                        margin,
                        available,
                        budget,
                    )
                    margin = budget
            qty = (margin * self.leverage) / price
        qty = floor_to_step(qty, rules.quantity_precision)
        if qty <= 0:
            raise BrokerError("computed quantity is zero")
        if rules.min_qty and qty < rules.min_qty:
            raise BrokerError(f"quantity {qty} below contract minimum {rules.min_qty}")
        if qty > rules.max_qty:
            qty = floor_to_step(rules.max_qty, rules.quantity_precision)
        notional = qty * price
        if rules.min_notional and notional < rules.min_notional:
            raise BrokerError(
                f"notional {notional:.2f} below the exchange minimum "
                f"{rules.min_notional} (needs at least "
                f"{rules.min_notional / max(1, self.leverage):.2f} of margin at "
                f"{self.leverage}x)"
            )
        return qty

    # ------------------------------------------------------------- position
    def open_position(self, symbol: str | None = None) -> Position | None:
        return self._position

    def flat_quantity(self) -> float | None:
        return 0.0 if self._position is None else self._position.quantity

    def open(self, side: str, price: float) -> Position:
        side = side.upper()
        if side not in {"LONG", "SHORT"}:
            raise BrokerError(f"side must be LONG or SHORT, got {side!r}")
        if self._position is not None:
            raise BrokerError("a paper position is already open")
        quantity = self.quantity_for_price(price, available=self.available_balance())
        self._seq += 1
        self._position = Position(
            position_id=f"paper-{self._seq}",
            symbol=self.symbol,
            side=side,
            quantity=quantity,
            entry_price=price,
            margin=quantity * price / max(1, self.leverage),
            leverage=self.leverage,
            unrealised_pnl=0.0,
        )
        LOGGER.info(
            "PAPER open %s %s qty=%s @ %s (margin %.2f)",
            side,
            self.symbol,
            quantity,
            price,
            self._position.margin,
        )
        return self._position

    def close(self, reason: str = "strategy exit") -> bool:
        position = self._position
        if position is None:
            return True
        price = getattr(self, "last_price", None)
        if price is None:
            price = position.entry_price
        pnl = self.pnl_at(position, price)
        self._balance += pnl
        LOGGER.info(
            "PAPER close %s qty=%s @ %s pnl=%+.2f (%s)",
            position.side,
            position.quantity,
            price,
            pnl,
            reason,
        )
        self._position = None
        return True

    def open_positions(self) -> list[Position]:
        """The paper account holds at most one simulated leg."""
        return [] if self._position is None else [self._position]

    def scan_positions(self) -> tuple[list[Position], int]:
        """Paper records are always readable, so the unreadable count is 0."""
        return self.open_positions(), 0

    def close_all(self, reason: str = "square off every position") -> tuple[int, int]:
        """Close the simulated leg, mirroring the live sweep's (sent, open)."""
        if self._position is None:
            return 0, 0
        self.close(reason)
        return 1, 0

    # ------------------------------------------------------------------ pnl
    @staticmethod
    def pnl_at(position: Position, price: float) -> float:
        if not math.isfinite(price) or price <= 0:
            return 0.0
        notional = position.quantity * position.entry_price
        if position.side == "LONG":
            return (price - position.entry_price) / position.entry_price * notional
        return (position.entry_price - price) / position.entry_price * notional

    def unrealised(self, price: float) -> float | None:
        if self._position is None:
            return 0.0
        return self.pnl_at(self._position, price)

    def update_mark(self, price: float) -> None:
        """Remember the last price so a simulated close has something to fill at."""
        self.last_price = price

    # --------------------------------------------------------------- wallet
    def wallet(self) -> dict[str, Any]:
        return {
            "walletBalance": f"{self._balance:.2f}",
            "maxWithdrawableBalance": f"{self._balance:.2f}",
            "marginAsset": self.margin_asset,
            "paper": True,
        }

    def available_balance(self) -> float | None:
        return self._balance
