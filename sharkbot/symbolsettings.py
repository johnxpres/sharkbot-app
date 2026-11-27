"""Editable trading-pair (symbol) settings for the dashboard.

The broker, feed and orchestrator are built around one contract at start time,
so a symbol change cannot be applied to a running bot — it is validated and
persisted here, and takes effect from the next start.  When the live list of
contracts is available it is used to reject pairs the exchange does not list.
"""

from __future__ import annotations

import re
from typing import Any

SYMBOL_SETTING_KEYS = ("symbol",)
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]*$")


def symbol_settings_view(config: Any) -> dict[str, Any]:
    """The current pair as plain JSON for the page."""
    return {"symbol": str(config.symbol).upper()}


def _symbol(raw: Any, label: str, known: list[str] | None = None) -> str:
    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError(f"{label} must be a pair name, not {type(raw).__name__}")
    text = raw.strip().upper()
    if not text:
        raise ValueError(f"{label} cannot be empty")
    if not _SYMBOL_RE.match(text):
        raise ValueError(
            f"{label} must look like a pair, e.g. SOLINR — got {raw!r}"
        )
    if known:
        normalized_known = sorted(
            {
                item.strip().upper()
                for item in known
                if isinstance(item, str) and item.strip()
            }
        )
        if normalized_known and text not in normalized_known:
            listed = ", ".join(normalized_known[:12])
            raise ValueError(
                f"{text} is not a listed pair on this exchange (known: {listed})"
            )
    return text


def validate_symbol_updates(
    updates: object, known: list[str] | None = None
) -> dict[str, Any]:
    """Coerce + validate a symbol update; raise ValueError on bad input."""
    if not isinstance(updates, dict):
        raise ValueError("expected an object of symbol values")
    if not updates:
        raise ValueError("no symbol value was sent")

    unknown = sorted(name for name in updates if name not in SYMBOL_SETTING_KEYS)
    if unknown:
        raise ValueError(
            "unknown symbol setting(s): "
            + ", ".join(unknown)
            + f" — editable: {', '.join(SYMBOL_SETTING_KEYS)}"
        )
    missing = [name for name in SYMBOL_SETTING_KEYS if name not in updates]
    if missing:
        raise ValueError("missing symbol setting(s): " + ", ".join(missing))

    return {"symbol": _symbol(updates["symbol"], "Symbol", known=known)}


def apply_to_config(config: Any, values: dict[str, Any]) -> None:
    """Write a validated symbol update onto a ``BotConfig``."""
    config.symbol = values["symbol"]
