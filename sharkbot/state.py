"""Durable bot state.

A restart must not lose the Base Line, the ladder rung or the belief about
which position is open.  The file is written atomically (temp file + replace)
and a corrupt file is moved aside as ``.bak`` instead of being silently
discarded, so the operator can inspect what happened.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .engine import EngineState

LOGGER = logging.getLogger("sharkbot.state")


@dataclass
class BotState:
    engine: EngineState = field(default_factory=EngineState)
    engine_params: dict[str, Any] | None = None
    order_params: dict[str, Any] | None = None
    ladder_params: dict[str, Any] | None = None
    round_params: dict[str, Any] | None = None
    symbol_params: dict[str, Any] | None = None
    api_params: dict[str, Any] | None = None
    ladders_rung: float | None = None
    believed_open_side: str | None = None
    believed_quantity: float | None = None
    realised_pnl: float = 0.0
    day: str | None = None
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "engine": self.engine.as_dict(),
            "engine_params": self.engine_params,
            "order_params": self.order_params,
            "ladder_params": self.ladder_params,
            "round_params": self.round_params,
            "symbol_params": self.symbol_params,
            "api_params": self.api_params,
            "ladder_rung": self.ladders_rung,
            "believed_open_side": self.believed_open_side,
            "believed_quantity": self.believed_quantity,
            "realised_pnl": self.realised_pnl,
            "day": self.day,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "BotState":
        engine_raw = payload.get("engine") or {}
        engine = EngineState(
            baseline=_opt_float(engine_raw.get("baseline")),
            side=str(engine_raw.get("side") or "none"),
            highest=_opt_float(engine_raw.get("highest")),
            lowest=_opt_float(engine_raw.get("lowest")),
            lowest_flat=_opt_float(engine_raw.get("lowest_flat")),
            distinct=int(engine_raw.get("distinct") or 0),
            last_price=_opt_float(engine_raw.get("last_price")),
        )
        return cls(
            engine=engine,
            engine_params=_opt_dict(payload.get("engine_params")),
            order_params=_opt_dict(payload.get("order_params")),
            ladder_params=_opt_dict(payload.get("ladder_params")),
            round_params=_opt_dict(payload.get("round_params")),
            symbol_params=_opt_dict(payload.get("symbol_params")),
            api_params=_opt_dict(payload.get("api_params")),
            ladders_rung=_opt_float(payload.get("ladder_rung")),
            believed_open_side=payload.get("believed_open_side"),
            believed_quantity=_opt_float(payload.get("believed_quantity")),
            realised_pnl=float(payload.get("realised_pnl") or 0.0),
            day=payload.get("day"),
            updated_at=float(payload.get("updated_at") or 0.0),
        )


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_dict(value: Any) -> dict[str, Any] | None:
    """A saved strategy-input block; anything else means "not set"."""
    return value if isinstance(value, dict) and value else None


class StateStore:
    """Load/save :class:`BotState` in a single JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> BotState:
        if not self.path.exists():
            return BotState()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            backup = self.path.with_suffix(self.path.suffix + ".bak")
            LOGGER.error("state file unreadable (%s); moved to %s", exc, backup)
            try:
                self.path.replace(backup)
            except OSError:
                LOGGER.exception("could not move the corrupt state file aside")
            return BotState()
        if not isinstance(payload, dict):
            LOGGER.error("state file is not an object; starting fresh")
            return BotState()
        try:
            return BotState.from_dict(payload)
        except (TypeError, ValueError) as exc:
            LOGGER.error("state file has the wrong shape (%s); starting fresh", exc)
            return BotState()

    def save(self, state: BotState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True)
        handle, temp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=self.path.name, suffix=".tmp"
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
        except OSError:
            LOGGER.exception("could not write the state file")
            try:
                os.unlink(temp_name)
            except OSError:
                pass
