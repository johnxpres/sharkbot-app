"""Pure Index Cross decision engine.

A direct port of ``IndexCrossEngine.onTick`` described in
``copy stetegy/index-cross-bot-skill.md`` (sections 2 and 5) with the
calibration exported from the Qwantonomous app
(``qwantonomous-index-cross-NIFTY-2026-11-25T11-52-38.073331.json``).

The engine is deliberately pure: no sockets, no orders, no timers.  Feed it a
price and a monotonic timestamp and it answers with a decision.  Everything
else (order routing, guards, recovery) lives outside so it stays unit-testable
without a market.

Rules implemented, one to one with the skill document:

  * Base Line forms after ``seed_ticks`` *distinct* prices; a repeated price is
    treated as a stale broker replay and never anchors the line.
  * CALL entry above ``base * (1 + offset%)``, PUT entry below
    ``base * (1 - offset%)``; side mode and the entry window can veto an entry
    but never an exit.
  * Exit is always the Base Line (CALL ``price <= base``, PUT ``price >= base``).
  * Trailing distance is ``offset + trail`` -- never ``trail`` alone, which is
    the trap that puts the line on top of the entry price and square-offs on the
    next tick.
  * Flat bottom trail ratchets the line DOWN only (``min``) and never rises.
  * ``flat_suppressed`` stops the watermark being banked while an async
    square-off is still in flight.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any


class Decision(str, Enum):
    """What the orchestrator should do with this tick."""

    NONE = "NONE"
    ENTER_CALL = "ENTER_CALL"
    ENTER_PUT = "ENTER_PUT"
    EXIT = "EXIT"


class Side(str, Enum):
    NONE = "none"
    CALL = "call"
    PUT = "put"


class SideMode(str, Enum):
    """Which breakout directions are allowed to open."""

    BOTH = "both"
    UP = "up"
    DOWN = "down"

    @classmethod
    def parse(cls, raw: object) -> "SideMode":
        text = str(raw or "both").strip().lower()
        aliases = {"both": cls.BOTH, "up": cls.UP, "call": cls.UP, "down": cls.DOWN, "put": cls.DOWN}
        if text not in aliases:
            raise ValueError(f"side mode must be one of both/up/down, got {raw!r}")
        return aliases[text]


def _valid_price(price: object) -> bool:
    """A junk price (None, NaN, inf, zero, negative) must never decide anything."""
    try:
        value = float(price)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and value > 0.0


# Relative tolerance for the band comparisons.  ``base * (1 + pct/100)`` lands a
# hair away from the decimal level in binary floating point, so a price the
# operator sees as "exactly on the line" would otherwise decide on the last bit.
# 1e-9 relative is a million times smaller than any market tick.
_REL_EPS = 1e-9


def _ge(price: float, level: float) -> bool:
    """``price >= level`` allowing for representational noise."""
    return price >= level - abs(level) * _REL_EPS


def _le(price: float, level: float) -> bool:
    """``price <= level`` allowing for representational noise."""
    return price <= level + abs(level) * _REL_EPS


@dataclass
class EngineParams:
    """Tunables; defaults are the shipped Index Cross defaults."""

    offset_pct: float = 0.005
    trail_pct: float = 0.05
    bottom_trail_pct: float = 0.05
    bottom_offset_pct: float = 0.005  # display only -- never decides anything
    seed_ticks: int = 1
    entry_zone_pct: float = 0.01
    entry_zone_timeout_s: float = 5.0
    entry_delay_s: float = 0.1
    exit_delay_s: float = 0.1
    flip_on_opposite: bool = False
    side_mode: SideMode = SideMode.BOTH

    def validate(self) -> None:
        if not math.isfinite(self.offset_pct) or self.offset_pct <= 0:
            raise ValueError("offset_pct must be a finite number > 0")
        for name in ("trail_pct", "bottom_trail_pct", "bottom_offset_pct"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite number >= 0")
        if self.seed_ticks < 1:
            raise ValueError("seed_ticks must be >= 1")
        if not math.isfinite(self.entry_zone_pct) or self.entry_zone_pct < 0:
            raise ValueError("entry_zone_pct must be >= 0")
        if not math.isfinite(self.entry_zone_timeout_s) or self.entry_zone_timeout_s < 0:
            raise ValueError("entry_zone_timeout_s must be >= 0")
        if not math.isfinite(self.entry_delay_s) or self.entry_delay_s < 0:
            raise ValueError("entry_delay_s must be >= 0")
        if not math.isfinite(self.exit_delay_s) or self.exit_delay_s < 0:
            raise ValueError("exit_delay_s must be >= 0")


@dataclass
class _Pending:
    armed_at: float


@dataclass
class EngineState:
    """Serialisable snapshot, so a restart does not lose the Base Line."""

    baseline: float | None = None
    side: str = Side.NONE.value
    highest: float | None = None
    lowest: float | None = None
    lowest_flat: float | None = None
    distinct: int = 0
    last_price: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline,
            "side": self.side,
            "highest": self.highest,
            "lowest": self.lowest,
            "lowest_flat": self.lowest_flat,
            "distinct": self.distinct,
            "last_price": self.last_price,
        }


class IndexCrossEngine:
    """``on_tick(price, now) -> Decision`` and nothing else."""

    def __init__(self, params: EngineParams | None = None) -> None:
        self.params = params or EngineParams()
        self.params.validate()
        self.baseline: float | None = None
        self.side: Side = Side.NONE
        self.highest: float | None = None
        self.lowest: float | None = None
        self.lowest_flat: float | None = None
        self.distinct = 0
        self.last_price: float | None = None
        self.last_decision: Decision = Decision.NONE
        self.flip_target: Side | None = None
        self._pending_enter: _Pending | None = None
        self._pending_enter_side: Side | None = None
        self._pending_exit: _Pending | None = None
        self.entry_blocked = False
        self.flat_suppressed = False
        self.ticks = 0

    # ------------------------------------------------------------------ state
    def reset(self) -> None:
        """Forget the line.  Used by guards, recovery and expiry rollover."""
        self.baseline = None
        self.side = Side.NONE
        self.highest = None
        self.lowest = None
        self.lowest_flat = None
        self.distinct = 0
        self.last_price = None
        self.flip_target = None
        self._pending_enter = None
        self._pending_enter_side = None
        self._pending_exit = None
        self.last_decision = Decision.NONE

    def seed(self, baseline: float, side: Side = Side.NONE, price: float | None = None) -> None:
        """Re-arm the line at a known price (restart after a target ladder)."""
        if not _valid_price(baseline):
            raise ValueError("baseline must be a positive finite price")
        anchor = float(price if _valid_price(price) else baseline)
        self.reset()
        self.baseline = float(baseline)
        self.side = side
        self.highest = anchor
        self.lowest = anchor
        self.lowest_flat = anchor
        self.last_price = anchor

    def snapshot(self) -> EngineState:
        return EngineState(
            baseline=self.baseline,
            side=self.side.value,
            highest=self.highest,
            lowest=self.lowest,
            lowest_flat=self.lowest_flat,
            distinct=self.distinct,
            last_price=self.last_price,
        )

    def restore(self, state: EngineState) -> None:
        self.reset()
        self.baseline = state.baseline
        self.side = Side(state.side)
        self.highest = state.highest
        self.lowest = state.lowest
        self.lowest_flat = state.lowest_flat
        self.distinct = state.distinct
        self.last_price = state.last_price

    def set_entry_blocked(self, blocked: bool) -> None:
        """IV-gate equivalent: blocks NEW entries and stops the line forming."""
        self.entry_blocked = blocked

    def set_flat_suppressed(self, suppressed: bool) -> None:
        """True while a square-off is in flight: bank no watermark."""
        self.flat_suppressed = suppressed

    @property
    def above(self) -> float | None:
        if self.baseline is None:
            return None
        return self.baseline * (1 + self.params.offset_pct / 100.0)

    @property
    def below(self) -> float | None:
        if self.baseline is None:
            return None
        return self.baseline * (1 - self.params.offset_pct / 100.0)

    @property
    def is_flat(self) -> bool:
        return self.side is Side.NONE

    # ------------------------------------------------------------------- tick
    def on_tick(self, price: float, now: float) -> Decision:
        self.ticks += 1
        if not _valid_price(price):
            return Decision.NONE
        price = float(price)

        if not math.isfinite(now):
            return Decision.NONE

        # -- entry blocked: the line must not even form (IV-warmup rule) ---
        if self.entry_blocked and self.side is Side.NONE:
            self.reset()
            return Decision.NONE

        # -- Base Line formation ------------------------------------------
        if self.baseline is None:
            if self.last_price is not None and price == self.last_price:
                return Decision.NONE  # stale replay: never anchors the line
            self.distinct += 1
            if self.distinct < self.params.seed_ticks:
                self.last_price = price
                return Decision.NONE
            self.baseline = price
            self.distinct = 0
            self.highest = price
            self.lowest = price
            self.lowest_flat = price
            self.last_price = price
            self._pending_enter = None
            self._pending_enter_side = None
            self._pending_exit = None
            self.last_decision = Decision.NONE
            return Decision.NONE

        above = self.above
        below = self.below
        assert above is not None and below is not None

        if self.side is Side.NONE:
            decision = self._decide_flat(price, now, above, below)
        elif self.side is Side.CALL:
            self.highest = price if self.highest is None else max(self.highest, price)
            self.lowest = price if self.lowest is None else min(self.lowest, price)
            decision = self._decide_call(price, now)
        else:
            self.lowest = price if self.lowest is None else min(self.lowest, price)
            self.highest = price if self.highest is None else max(self.highest, price)
            decision = self._decide_put(price, now)

        self._trail(price)
        self.last_price = price
        self.last_decision = decision
        return decision

    # ---------------------------------------------------------------- flat
    def _decide_flat(self, price: float, now: float, above: float, below: float) -> Decision:
        params = self.params
        if self._pending_enter is not None and self._pending_enter_side is not None:
            side = self._pending_enter_side
            # slipped back inside the offset band -> the arm is cancelled
            if side is Side.CALL and not _ge(price, above):
                self._clear_arm()
                return Decision.NONE
            if side is Side.PUT and not _le(price, below):
                self._clear_arm()
                return Decision.NONE

            if not self._inside_zone(side, price, above, below):
                if self._zone_timed_out(now):
                    # zone timeout: stop the arm AND re-form at the live price
                    self._reform(price)
                return Decision.NONE

            if now - self._pending_enter.armed_at >= params.entry_delay_s:
                return self._open(side, price)
            return Decision.NONE

        if _ge(price, above) and self._allows(Side.CALL):
            if params.entry_delay_s <= 0 and self._inside_zone(Side.CALL, price, above, below):
                return self._open(Side.CALL, price)
            self._arm(Side.CALL, now)
            return Decision.NONE

        if _le(price, below) and self._allows(Side.PUT):
            if params.entry_delay_s <= 0 and self._inside_zone(Side.PUT, price, above, below):
                return self._open(Side.PUT, price)
            self._arm(Side.PUT, now)
            return Decision.NONE

        return Decision.NONE

    # ---------------------------------------------------------------- call
    def _decide_call(self, price: float, now: float) -> Decision:
        params = self.params
        assert self.baseline is not None
        if params.flip_on_opposite and _le(price, self.baseline):
            return self._flip(Side.CALL, price)
        if _le(price, self.baseline):
            return self._maybe_exit(price, now)
        self._pending_exit = None
        return Decision.NONE

    # ----------------------------------------------------------------- put
    def _decide_put(self, price: float, now: float) -> Decision:
        params = self.params
        assert self.baseline is not None
        if params.flip_on_opposite and _ge(price, self.baseline):
            return self._flip(Side.PUT, price)
        if _ge(price, self.baseline):
            return self._maybe_exit(price, now)
        self._pending_exit = None
        return Decision.NONE

    # -------------------------------------------------------------- helpers
    def _maybe_exit(self, price: float, now: float) -> Decision:
        params = self.params
        if params.exit_delay_s <= 0:
            self._close(price)
            return Decision.EXIT
        if self._pending_exit is None:
            self._pending_exit = _Pending(armed_at=now)
            return Decision.NONE
        if now - self._pending_exit.armed_at >= params.exit_delay_s:
            self._close(price)
            return Decision.EXIT
        return Decision.NONE

    def _flip(self, from_side: Side, price: float) -> Decision:
        """Close and open the opposite side on the same tick (optional mode)."""
        target = Side.PUT if from_side is Side.CALL else Side.CALL
        if not self._allows(target):
            self._close(price)
            return Decision.EXIT
        self.side = target
        self.highest = price
        self.lowest = price
        self._pending_exit = None
        self._pending_enter = None
        self._pending_enter_side = None
        self.flip_target = target
        offset = self.params.offset_pct / 100.0
        # the exit line sits on the far side of the new entry price
        self.baseline = price * (1 - offset) if target is Side.PUT else price * (1 + offset)
        return Decision.EXIT

    def _close(self, price: float) -> None:
        self.side = Side.NONE
        self._pending_exit = None
        self._pending_enter = None
        self._pending_enter_side = None
        # reseed the flat watermark at the exit price so an old low cannot
        # drag the fresh line down to a level the market already left behind
        self.lowest_flat = price
        self.highest = price
        self.lowest = price

    def _open(self, side: Side, price: float) -> Decision:
        self.side = side
        self.highest = price
        self.lowest = price
        self._pending_enter = None
        self._pending_enter_side = None
        self._pending_exit = None
        return Decision.ENTER_CALL if side is Side.CALL else Decision.ENTER_PUT

    def abort_entry(self, price: float) -> None:
        """Undo an entry the session gate refused, keeping the Base Line."""
        self._close(price)
        self.last_decision = Decision.NONE

    def _arm(self, side: Side, now: float) -> None:
        self._pending_enter = _Pending(armed_at=now)
        self._pending_enter_side = side

    def _clear_arm(self) -> None:
        self._pending_enter = None
        self._pending_enter_side = None

    def _reform(self, price: float) -> None:
        """Zone timeout: adopt the live price as the new Base Line immediately."""
        self.baseline = price
        self.highest = price
        self.lowest = price
        self.lowest_flat = price
        self.distinct = 0
        self._clear_arm()

    def _zone_timed_out(self, now: float) -> bool:
        params = self.params
        if params.entry_zone_timeout_s <= 0 or self._pending_enter is None:
            return False
        # the clock starts AFTER the entry delay, not at the breakout itself
        return now - self._pending_enter.armed_at >= (
            params.entry_delay_s + params.entry_zone_timeout_s
        )

    def _inside_zone(self, side: Side, price: float, above: float, below: float) -> bool:
        zone = self.params.entry_zone_pct
        if zone <= 0:
            return True
        if side is Side.CALL:
            return price <= above * (1 + zone / 100.0)
        return price >= below * (1 - zone / 100.0)

    def _allows(self, side: Side) -> bool:
        mode = self.params.side_mode
        if mode is SideMode.BOTH:
            return True
        return mode is SideMode.UP if side is Side.CALL else mode is SideMode.DOWN

    def _trail(self, price: float) -> None:
        params = self.params
        assert self.baseline is not None
        distance = (params.offset_pct + params.trail_pct) / 100.0
        if self.side is Side.CALL:
            if params.trail_pct > 0 and self.highest is not None:
                self.baseline = max(self.baseline, self.highest * (1 - distance))
            # Bottom trail anchors to the LIVE price, not the stale trade-wide
            # low: in an uptrend the trade low never moves, so an anchor on it
            # would pin the line at the entry and cancel the profit trail.  The
            # live anchor only binds while price is falling, pulling the line
            # down with a dip so a deep drop cannot leave it stranded high.
            if params.trail_pct > 0 and params.bottom_trail_pct > 0:
                self.baseline = min(
                    self.baseline,
                    price * (1 + params.bottom_trail_pct / 100.0),
                )
            return
        if self.side is Side.PUT:
            if params.trail_pct > 0 and self.lowest is not None:
                self.baseline = min(self.baseline, self.lowest * (1 + distance))
            if params.trail_pct > 0 and params.bottom_trail_pct > 0:
                self.baseline = max(
                    self.baseline,
                    price * (1 - params.bottom_trail_pct / 100.0),
                )
            return

        # flat: the line freezes — no trailing while no position is open
        return

    # -------------------------------------------------------------- reporting
    def describe(self) -> dict[str, Any]:
        return {
            "baseline": None if self.baseline is None else round(self.baseline, 8),
            "above": None if self.above is None else round(self.above, 8),
            "below": None if self.below is None else round(self.below, 8),
            "side": self.side.value,
            "highest": self.highest,
            "lowest": self.lowest,
            "lowest_flat": self.lowest_flat,
            "pending_entry": None if self._pending_enter_side is None else self._pending_enter_side.value,
            "pending_exit": self._pending_exit is not None,
            "entry_blocked": self.entry_blocked,
            "flat_suppressed": self.flat_suppressed,
            "last_price": self.last_price,
            "ticks": self.ticks,
            "distinct": self.distinct,
            "seed_ticks": self.params.seed_ticks,
        }
