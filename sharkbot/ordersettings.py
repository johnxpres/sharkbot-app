"""Editable order-level settings (sizing / risk) for the dashboard.

These are the account/trade parameters that decide HOW an order is sized —
leverage, margin mode, margin per trade and the optional fixed-quantity
override.  They live on ``BotConfig`` and are consumed by the broker when it
sizes an order; unlike the engine tunables they are not part of the strategy's
line logic.

The dashboard edits them exactly like it edits strategy inputs: a validated
update is applied to the live config (and the running broker where possible),
then persisted to state so the next start keeps it.
"""

from __future__ import annotations

import math
from typing import Any

MIN_LEVERAGE = 1
MAX_LEVERAGE = 100
MAX_FIXED_QUANTITY = 1500.0
MAX_MARGIN_INR = 1e9
MARGIN_MODES = {"ISOLATED", "CROSS"}

ORDER_SETTING_KEYS = (
    "leverage",
    "margin_mode",
    "margin_per_trade_inr",
    "fixed_quantity",
)


def order_settings_view(config: Any) -> dict[str, Any]:
    """The current values as plain JSON for the page."""
    return {
        "leverage": config.leverage,
        "margin_mode": str(config.margin_mode).upper(),
        "margin_per_trade_inr": config.margin_per_trade_inr,
        "fixed_quantity": config.fixed_quantity,
    }


def validate_order_updates(updates: object) -> dict[str, Any]:
    """Coerce + validate a full order-setting update; raise ValueError on bad input."""
    if not isinstance(updates, dict):
        raise ValueError("expected an object of order-setting values")
    if not updates:
        raise ValueError("no order-setting values were sent")

    unknown = sorted(name for name in updates if name not in ORDER_SETTING_KEYS)
    if unknown:
        raise ValueError(
            "unknown order setting(s): "
            + ", ".join(unknown)
            + " — editable: "
            + ", ".join(ORDER_SETTING_KEYS)
        )
    missing = [name for name in ORDER_SETTING_KEYS if name not in updates]
    if missing:
        raise ValueError("missing order setting(s): " + ", ".join(missing))

    def _number(raw, label, *, minimum=None, maximum=None, integer=False):
        if isinstance(raw, bool):
            raise ValueError(f"{label} must be a number, not a yes/no value")
        if isinstance(raw, str):
            text = raw.strip().replace(",", "")
            if not text:
                raise ValueError(f"{label} cannot be empty")
            raw = text
        try:
            number = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} must be a number, got {raw!r}") from exc
        if not math.isfinite(number):
            raise ValueError(f"{label} must be a finite number, got {raw!r}")
        if integer:
            if abs(number - round(number)) > 1e-9:
                raise ValueError(f"{label} must be a whole number, got {raw!r}")
            number = int(round(number))
        if minimum is not None and number < minimum:
            raise ValueError(f"{label} must be at least {minimum:g}, got {number:g}")
        if maximum is not None and number > maximum:
            raise ValueError(f"{label} must be at most {maximum:g}, got {number:g}")
        return number

    leverage = _number(
        updates["leverage"],
        "Leverage",
        minimum=MIN_LEVERAGE,
        maximum=MAX_LEVERAGE,
        integer=True,
    )
    margin_mode = str(updates["margin_mode"]).strip().upper()
    if margin_mode not in MARGIN_MODES:
        raise ValueError(
            f"Margin mode must be ISOLATED or CROSS, got {updates['margin_mode']!r}"
        )

    # fixed_quantity may be blank/0 = auto (size by margin); otherwise positive
    fixed_raw = updates["fixed_quantity"]
    fixed_quantity = None
    if fixed_raw is not None and not (isinstance(fixed_raw, str) and not fixed_raw.strip()):
        fixed_quantity = _number(
            fixed_raw, "Fixed quantity", minimum=0.0, maximum=MAX_FIXED_QUANTITY
        )
        if fixed_quantity == 0.0:
            fixed_quantity = None

    margin = _number(
        updates["margin_per_trade_inr"],
        "Margin per trade",
        minimum=0.0,
        maximum=MAX_MARGIN_INR,
    )
    if margin <= 0 and fixed_quantity is None:
        raise ValueError("set either a Margin per trade (> 0) or a Fixed quantity")

    return {
        "leverage": leverage,
        "margin_mode": margin_mode,
        "margin_per_trade_inr": margin,
        "fixed_quantity": fixed_quantity,
    }


def apply_to_config(config: Any, values: dict[str, Any]) -> None:
    """Write a validated order-setting update onto a ``BotConfig``."""
    config.leverage = values["leverage"]
    config.margin_mode = values["margin_mode"]
    config.margin_per_trade_inr = values["margin_per_trade_inr"]
    config.fixed_quantity = values["fixed_quantity"]
