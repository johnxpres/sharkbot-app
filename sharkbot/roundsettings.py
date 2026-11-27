"""Editable auto-round (periodic start / stop) settings for the dashboard.

A **round** is one trading stretch.  It ends when the operator's limit is hit —
a time limit, a profit target, or (mode ``either``) whichever comes first — and
the bot then squares off, rests for the configured pause, and starts the next
round with a fresh Base Line.

These values live on ``BotConfig`` and are consumed by
:class:`sharkbot.guards.AutoRounds`.  Like the ladder and order settings, a
validated update is applied to the live config (and to the running guard where
possible), then persisted to the state file so the next start keeps it.
"""

from __future__ import annotations

import math
from typing import Any

ROUND_MODES = ("either", "time", "profit")

MIN_ROUND_SECONDS = 1.0
MAX_ROUND_SECONDS = 7 * 24 * 3600.0
MAX_ROUND_PROFIT = 1e9
MAX_ROUND_PAUSE = 7 * 24 * 3600.0

ROUND_SETTING_KEYS = (
    "enabled",
    "mode",
    "seconds",
    "profit",
    "pause_seconds",
    "start_at",
)

# ``start_at`` arrived after the first release, so a state file written by that
# release has no such key.  It is therefore OPTIONAL on input: a missing (or
# blank) value means "start immediately", which is exactly what those settings
# meant before the schedules existed.
REQUIRED_ROUND_SETTING_KEYS = (
    "enabled",
    "mode",
    "seconds",
    "profit",
    "pause_seconds",
)


def round_settings_view(config: Any) -> dict[str, Any]:
    """The current values as plain JSON for the page."""
    return {
        "enabled": config.rounds_enabled,
        "mode": str(config.round_limit_mode).lower(),
        "seconds": config.round_seconds,
        "profit": config.round_profit_inr,
        "pause_seconds": config.round_pause_seconds,
        "start_at": config.round_start_at,
    }


def _bool(raw: Any, label: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in {"1", "true", "yes", "y", "on"}:
            return True
        if text in {"0", "false", "no", "n", "off", ""}:
            return False
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    raise ValueError(f"{label} must be ON or OFF, got {raw!r}")


def _number(
    raw: Any,
    label: str,
    *,
    minimum: float,
    maximum: float,
) -> float:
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
    if number < minimum:
        raise ValueError(f"{label} must be at least {minimum:g}, got {number:g}")
    if number > maximum:
        raise ValueError(f"{label} must be at most {maximum:g}, got {number:g}")
    return number


def _clock(raw: Any, label: str) -> str:
    """``HH:MM`` / ``HH:MM:SS``, or blank for "start immediately"."""
    if raw is None:
        return ""
    if isinstance(raw, bool) or isinstance(raw, (int, float)):
        raise ValueError(f"{label} must look like HH:MM, got {raw!r}")
    text = str(raw).strip()
    if not text or text.lower() in {"off", "none"}:
        return ""
    parts = text.split(":")
    if len(parts) not in {2, 3}:
        raise ValueError(f"{label} must look like HH:MM, got {raw!r}")
    try:
        numbers = [int(part) for part in parts]
    except ValueError as exc:
        raise ValueError(f"{label} must look like HH:MM, got {raw!r}") from exc
    hours, minutes = numbers[0], numbers[1]
    seconds = numbers[2] if len(numbers) == 3 else 0
    if not (0 <= hours < 24 and 0 <= minutes < 60 and 0 <= seconds < 60):
        raise ValueError(f"{label} must be a real time of day, got {raw!r}")
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def validate_round_updates(updates: object) -> dict[str, Any]:
    """Coerce + validate a full round-setting update; raise ValueError on bad input."""
    if not isinstance(updates, dict):
        raise ValueError("expected an object of auto-round values")
    if not updates:
        raise ValueError("no auto-round values were sent")

    unknown = sorted(name for name in updates if name not in ROUND_SETTING_KEYS)
    if unknown:
        raise ValueError(
            "unknown auto-round setting(s): "
            + ", ".join(unknown)
            + " — editable: "
            + ", ".join(ROUND_SETTING_KEYS)
        )
    missing = [name for name in REQUIRED_ROUND_SETTING_KEYS if name not in updates]
    if missing:
        raise ValueError("missing auto-round setting(s): " + ", ".join(missing))

    enabled = _bool(updates["enabled"], "Auto rounds")
    mode = str(updates["mode"] or "").strip().lower()
    if mode not in ROUND_MODES:
        raise ValueError(
            f"Round limit must be one of {', '.join(ROUND_MODES)}, got {updates['mode']!r}"
        )
    seconds = _number(
        updates["seconds"],
        "Round time",
        minimum=0.0,
        maximum=MAX_ROUND_SECONDS,
    )
    profit = _number(
        updates["profit"],
        "Round profit",
        minimum=0.0,
        maximum=MAX_ROUND_PROFIT,
    )
    pause = _number(
        updates["pause_seconds"],
        "Rest between rounds",
        minimum=0.0,
        maximum=MAX_ROUND_PAUSE,
    )
    start_at = _clock(updates.get("start_at"), "First start time")

    # A round with no usable limit would simply never stop — refuse it plainly
    # instead of accepting a switch that silently does nothing.
    if enabled:
        if mode == "time" and seconds <= 0:
            raise ValueError("a time-limited round needs Round time above 0")
        if mode == "profit" and profit <= 0:
            raise ValueError("a profit-limited round needs Round profit above 0")
        if mode == "either" and seconds <= 0 and profit <= 0:
            raise ValueError(
                "set at least one limit — Round time, Round profit, or both"
            )

    return {
        "enabled": enabled,
        "mode": mode,
        "seconds": seconds,
        "profit": profit,
        "pause_seconds": pause,
        "start_at": start_at,
    }


def apply_to_config(config: Any, values: dict[str, Any]) -> None:
    """Write a validated auto-round update onto a ``BotConfig``."""
    config.rounds_enabled = values["enabled"]
    config.round_limit_mode = values["mode"]
    config.round_seconds = values["seconds"]
    config.round_profit_inr = values["profit"]
    config.round_pause_seconds = values["pause_seconds"]
    config.round_start_at = values.get("start_at") or ""
