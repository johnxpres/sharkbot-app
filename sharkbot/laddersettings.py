"""Editable target-ladder settings for the dashboard.

These decide how the profit-taking ladder behaves: whether it is on, how big
each rung step is, whether the max-gap ceiling applies, the ceiling value, and
how many distinct ticks must arrive before a new Base Line may form after a
rung.  They live on ``BotConfig`` and are consumed by the guards.  Like the
order settings, a validated update is applied to the live config (and to
the running ladder where possible), then persisted to state so the next start
keeps them.
"""

from __future__ import annotations

import math
from typing import Any

MIN_LADDER_STEP = 1.0
MAX_LADDER_STEP = 1e9
MAX_LADDER_GAP = 1e9
MIN_LADDER_SEED_TICKS = 1
MAX_LADDER_SEED_TICKS = 1000

LADDER_SETTING_KEYS = (
    "enabled",
    "step",
    "max_gap_enabled",
    "max_gap",
    "seed_ticks",
)


def ladder_settings_view(config: Any) -> dict[str, Any]:
    """The current values as plain JSON for the page."""
    return {
        "enabled": config.ladder_enabled,
        "step": config.ladder_step,
        "max_gap_enabled": config.ladder_max_gap_enabled,
        "max_gap": config.ladder_max_gap,
        "seed_ticks": config.ladder_seed_ticks,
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
    integer: bool = False,
) -> float | int:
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
    if number < minimum:
        raise ValueError(f"{label} must be at least {minimum:g}, got {number:g}")
    if number > maximum:
        raise ValueError(f"{label} must be at most {maximum:g}, got {number:g}")
    return number


def validate_ladder_updates(updates: object) -> dict[str, Any]:
    """Coerce + validate a full ladder-setting update; raise ValueError on bad input."""
    if not isinstance(updates, dict):
        raise ValueError("expected an object of ladder-setting values")
    if not updates:
        raise ValueError("no ladder-setting values were sent")

    unknown = sorted(name for name in updates if name not in LADDER_SETTING_KEYS)
    if unknown:
        raise ValueError(
            "unknown ladder setting(s): "
            + ", ".join(unknown)
            + " — editable: "
            + ", ".join(LADDER_SETTING_KEYS)
        )
    missing = [name for name in LADDER_SETTING_KEYS if name not in updates]
    if missing:
        raise ValueError("missing ladder setting(s): " + ", ".join(missing))

    return {
        "enabled": _bool(updates["enabled"], "Target ladder"),
        "step": _number(
            updates["step"], "Ladder step", minimum=MIN_LADDER_STEP, maximum=MAX_LADDER_STEP
        ),
        "max_gap_enabled": _bool(updates["max_gap_enabled"], "Max gap"),
        "max_gap": _number(
            updates["max_gap"], "Max gap", minimum=0.0, maximum=MAX_LADDER_GAP
        ),
        "seed_ticks": _number(
            updates["seed_ticks"],
            "Seed ticks",
            minimum=MIN_LADDER_SEED_TICKS,
            maximum=MAX_LADDER_SEED_TICKS,
            integer=True,
        ),
    }


def apply_to_config(config: Any, values: dict[str, Any]) -> None:
    """Write a validated ladder-setting update onto a ``BotConfig``."""
    config.ladder_enabled = values["enabled"]
    config.ladder_step = values["step"]
    config.ladder_max_gap_enabled = values["max_gap_enabled"]
    config.ladder_max_gap = values["max_gap"]
    config.ladder_seed_ticks = values["seed_ticks"]
