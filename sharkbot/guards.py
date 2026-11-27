"""The safety layer that sits ON TOP of the strategy.

Nothing in this module changes an entry or exit rule.  Each guard only answers
one question: "should the bot be allowed to keep doing what it is doing?"

Every guard follows the same refusal rule from the playbook: **unreadable input
never fires a guard**.  A dead feed, a failed balance read or a ``None``
quantity is *unknown*, not zero, and unknown must never close a live position.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime

LOGGER = logging.getLogger("sharkbot.guards")


def _readable(value: object) -> bool:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return math.isfinite(number)


def clock_seconds(text: str | None) -> float | None:
    """``"HH:MM"`` / ``"HH:MM:SS"`` as seconds past midnight; ``None`` if unset."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw or raw.lower() in {"off", "none"}:
        return None
    parts = raw.split(":")
    if len(parts) not in {2, 3}:
        return None
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None
    hours, minutes = numbers[0], numbers[1]
    seconds = numbers[2] if len(numbers) == 3 else 0
    if not (0 <= hours < 24 and 0 <= minutes < 60 and 0 <= seconds < 60):
        return None
    return hours * 3600 + minutes * 60 + seconds


@dataclass
class FeedWatchdog:
    """Detects a feed that is alive but frozen (the same price forever)."""

    freeze_after_s: float = 60.0
    last_price: float | None = None
    last_change_at: float = 0.0
    started_at: float | None = None
    fired: bool = False

    def observe(self, price: float, now: float) -> bool:
        """Return True when the price has not moved for ``freeze_after_s``."""
        if not _readable(price) or not math.isfinite(now):
            # unreadable tick => never fire
            return False
        price = float(price)
        if self.started_at is None:
            self.started_at = now
            self.last_change_at = now
            self.last_price = price
            return False
        if self.last_price is None or price != self.last_price:
            self.last_price = price
            self.last_change_at = now
            if self.fired:
                LOGGER.info("price feed started moving again (%.8g)", price)
            self.fired = False
            return False
        if self.freeze_after_s <= 0:
            return False
        if now - self.last_change_at >= self.freeze_after_s:
            if not self.fired:
                self.fired = True
                LOGGER.error(
                    "price frozen at %.8g for %.0fs — square-off required",
                    price,
                    now - self.last_change_at,
                )
            return True
        return False

    def reset_motion(self, now: float) -> None:
        self.last_change_at = now
        self.fired = False


@dataclass
class OutageTracker:
    """Feed-gap detection and the post-outage reconcile decision.

    ``gap_s`` 3 s marks an outage; after ``giveup_s`` 15 s without the book the
    bot changes nothing.  A reconciled book decides the rest: believed-open but
    actually flat means the engine must be reset, an unknown quantity always
    means "do nothing".
    """

    gap_s: float = 3.0
    giveup_s: float = 15.0
    last_tick_at: float | None = None
    outage_started_at: float | None = None
    ever_received: bool = False

    def observe_tick(self, now: float) -> bool:
        """Called on every successful price read.  True = outage just ended."""
        if not math.isfinite(now):
            return False
        ended = False
        if self.last_tick_at is not None and now - self.last_tick_at >= self.gap_s:
            if self.outage_started_at is None:
                self.outage_started_at = self.last_tick_at
                LOGGER.warning(
                    "price feed gap of %.1fs — treating as an outage", now - self.last_tick_at
                )
            ended = True
        self.last_tick_at = now
        self.ever_received = True
        return ended

    def note_miss(self, now: float) -> None:
        """Called when a price read fails."""
        if not math.isfinite(now):
            return
        if self.outage_started_at is None and self.last_tick_at is not None:
            if now - self.last_tick_at >= self.gap_s:
                self.outage_started_at = self.last_tick_at
                LOGGER.warning("price feed silent for %.1fs — outage armed", now - self.last_tick_at)

    @property
    def in_outage(self) -> bool:
        return self.outage_started_at is not None

    def clear(self) -> None:
        self.outage_started_at = None

    def give_up(self, now: float) -> bool:
        """True when the outage has lasted longer than the give-up window."""
        if self.outage_started_at is None:
            return False
        return now - self.outage_started_at >= self.giveup_s

    def decide(
        self,
        *,
        believed_open: bool,
        book_quantity: float | None,
        book_read_ok: bool,
    ) -> str:
        """What to do after the feed returns.

        Returns one of ``"none"``, ``"reset"``, ``"retain"``.
        """
        if not book_read_ok or book_quantity is None:
            LOGGER.warning(
                "position book unreadable after the outage — leaving the engine "
                "untouched (a later exit/start will repair it)"
            )
            return "retain"
        actually_open = book_quantity > 0
        if believed_open and not actually_open:
            LOGGER.warning(
                "engine believed a position was open but the broker book is flat — "
                "resetting the line so trading can resume"
            )
            return "reset"
        if not believed_open and actually_open:
            LOGGER.warning(
                "broker holds %s but the engine is flat — adopting the live position",
                book_quantity,
            )
            return "adopt"
        return "none"


@dataclass
class AdverseStop:
    """Close a losing position once it gives back ``pct`` of its margin.

    Disabled by default: the shipped calibration does not configure a premium
    stop, so switching it on is a deliberate choice by the operator.
    """

    enabled: bool = False
    pct: float = 10.0
    fired: bool = False

    def should_fire(self, *, margin: float | None, unrealised_pnl: float | None) -> bool:
        if not self.enabled or self.pct <= 0:
            return False
        if not _readable(margin) or not _readable(unrealised_pnl):
            return False  # unreadable => never fire
        margin = float(margin)  # type: ignore[arg-type]
        if margin <= 0:
            return False
        loss_pct = (-float(unrealised_pnl)) / margin * 100.0  # type: ignore[arg-type]
        if loss_pct >= self.pct:
            self.fired = True
            LOGGER.error(
                "adverse stop: position is down %.2f%% of its margin (limit %.2f%%)",
                loss_pct,
                self.pct,
            )
            return True
        return False

    def reset(self) -> None:
        self.fired = False


@dataclass
class TargetLadder:
    """Book the profit, then restart the hunt one step higher.

    The rules are the reference Index Cross ladder's, so both projects behave
    identically:

    * **next rung = money in hand + step.**  The level is measured FROM the
      money actually banked, so every rung has to earn a fresh step and a rung
      can never already be beaten.  The Global Target is never read here.
    * **max gap is a CEILING measured from the money in hand** -- the rung is
      pulled down to at most ``pnl + max_gap``.  It is re-applied on every poll
      and only ever moves the rung DOWN, so it shortens a runaway target and
      can never make one fire earlier than the step alone would.

    Reported case this exists for: PnL -266.50 with a 500 max gap gives a next
    rung of 233.50 -- not 500 (an absolute cap) and not 1491 (a frozen high).
    """

    enabled: bool = True
    step: float = 200.0
    max_gap_enabled: bool = True
    max_gap: float = 400.0
    rung: float | None = None
    pending_restart: bool = False
    seed_ticks: int = 3
    _seeded: int = 0

    def ensure_started(self, pnl: float | None) -> float | None:
        """Arm the first rung at ``money in hand + step``.

        Arming from the money in hand (not from an absolute ``step``) is what
        makes "a rung is already beaten" impossible by construction.
        """
        if not self.enabled or not math.isfinite(self.step) or self.step <= 0:
            return None
        if self.rung is None:
            if not _readable(pnl):
                return None
            self.rung = float(pnl) + self.step
        return self.rung

    def cap_gap(self, pnl: float | None) -> float | None:
        """Pull the rung down so it never sits more than ``max_gap`` above the
        money in hand.

        Mirrors the reference ``capGap`` rule: it only ever moves the rung
        DOWN (a rung already inside the ceiling is left byte-for-byte alone),
        so a cap can never fire a target earlier than the step would.  Returns
        ``None`` when nothing had to change.
        """
        if not self.enabled or not self.max_gap_enabled:
            return None
        if not math.isfinite(self.max_gap) or self.max_gap <= 0:
            return None  # a blank / 0 amount is "not configured": nothing to cap by
        if self.rung is None or not _readable(pnl):
            return None
        ceiling = float(pnl) + self.max_gap
        if self.rung <= ceiling:
            return None
        LOGGER.info(
            "ladder rung capped at %.2f (money in hand %.2f + max gap %.0f); was %.2f",
            ceiling,
            float(pnl),
            self.max_gap,
            self.rung,
        )
        self.rung = ceiling
        return ceiling

    def reached(self, pnl: float | None) -> bool:
        if not self.enabled or self.step <= 0 or self.rung is None:
            return False
        if not _readable(pnl):
            return False
        pnl = float(pnl)  # type: ignore[arg-type]
        return pnl >= self.rung

    def on_square_off(self, pnl: float | None) -> float | None:
        """Called ONLY after a confirmed flat book."""
        if self.rung is None or not self.enabled:
            return self.rung
        if not _readable(pnl):
            # unknown PnL is not zero and not a loss: never advance the rung
            LOGGER.warning(
                "target ladder: unreadable pnl=%r; keeping rung %.2f", pnl, self.rung
            )
            return self.rung
        base = float(pnl)
        # EVERY rung is measured from the money actually in hand -- a winning
        # cycle and a losing one are armed the same way, so a loss never leaves
        # the next target stranded far above the account (the max-gap ceiling
        # below trims whatever is left of that) and a rung that is already
        # beaten is impossible by construction.
        nxt = base + self.step
        if not math.isfinite(nxt) or nxt <= base:
            LOGGER.warning(
                "target ladder: step %.2f did not move the rung; keeping %.2f",
                self.step,
                self.rung,
            )
            return self.rung
        self.rung = nxt
        self.cap_gap(base)
        self.pending_restart = True
        self._seeded = 0
        LOGGER.info("target ladder: next rung at %.2f", self.rung)
        return self.rung

    def note_seed_tick(self) -> bool:
        """Count ticks after a rung; True once the line may form again."""
        if not self.pending_restart:
            return False
        self._seeded += 1
        if self._seeded >= max(1, self.seed_ticks):
            self.pending_restart = False
            return True
        return False


@dataclass
class TradingWindow:
    """Session gate.  It blocks ENTRIES only -- an exit must always fire."""

    start: str | None = None
    end: str | None = None
    enabled: bool = True

    def allows_entry(self, clock_text: str) -> bool:
        if not self.enabled or not self.start or not self.end:
            return True
        return self.start <= clock_text <= self.end


@dataclass
class AutoRounds:
    """Periodic start/stop: trade one round, stop, rest, start the next.

    A round is one trading stretch.  It ends when the operator's limit is hit —
    ``seconds`` of trading time, ``profit`` of money-in-hand gained during the
    round, or (mode ``either``) whichever comes first.  Ending a round closes
    every position and rests for ``pause_seconds``; the next round then begins
    with a fresh Base Line, so a stale line never leaks across rounds.

    Nothing here touches the feed or the broker: the orchestrator asks the
    question and acts on the answer, exactly like the other guards.
    """

    enabled: bool = False
    mode: str = "either"  # "either" | "time" | "profit"
    seconds: float = 0.0
    profit: float = 0.0
    pause_seconds: float = 0.0
    # Wall-clock time ("HH:MM") the VERY FIRST round waits for.  Later rounds
    # are chained by the pause only, so this is a start gate, not a recurring
    # daily timer.
    start_at: str = ""

    index: int = 0
    started_at: float | None = None
    start_total: float = 0.0
    resting_until: float | None = None
    last_reason: str | None = None
    _schedule_done: bool = False

    @property
    def time_limit_on(self) -> bool:
        return self.enabled and self.mode in {"time", "either"} and self.seconds > 0

    @property
    def profit_limit_on(self) -> bool:
        return self.enabled and self.mode in {"profit", "either"} and self.profit > 0

    def in_rest(self, now: float) -> bool:
        if self.resting_until is None or not math.isfinite(now):
            return False
        return now < self.resting_until

    def rest_remaining(self, now: float) -> float:
        if self.resting_until is None or not math.isfinite(now):
            return 0.0
        return max(0.0, self.resting_until - now)

    def begin(self, now: float, total: float | None) -> None:
        """Start a fresh round, anchored on the money in hand right now."""
        self.index += 1
        self.started_at = float(now) if math.isfinite(now) else None
        self.start_total = float(total) if _readable(total) else 0.0
        self.resting_until = None
        self.last_reason = None
        self._schedule_done = True

    # ------------------------------------------------------- start schedule
    @property
    def start_at_seconds(self) -> float | None:
        return clock_seconds(self.start_at)

    def schedule_wait_until(self, now: float) -> float | None:
        """The moment the FIRST round may begin, or ``None`` to start now.

        Only the first round is gated: once a round has run, later rounds are
        chained by the pause alone.  A time that has already passed today
        starts the round immediately instead of idling for a whole day — an
        operator who presses Start at 11:00 with a 09:15 schedule means "trade
        now", not "wait until tomorrow".
        """
        target = self.start_at_seconds
        if not self.enabled or target is None or self._schedule_done:
            return None
        if not math.isfinite(now):
            return None
        moment = datetime.fromtimestamp(now)
        due = moment.replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp() + float(target)
        if now >= due:
            return None
        return due

    def waiting_to_start(self, now: float) -> bool:
        return self.schedule_wait_until(now) is not None

    def start_wait_remaining(self, now: float) -> float:
        due = self.schedule_wait_until(now)
        if due is None or not math.isfinite(now):
            return 0.0
        return max(0.0, due - now)

    def rearm_schedule(self) -> None:
        """Forget that a round ever ran, so the start time gates again."""
        self.started_at = None
        self.resting_until = None
        self._schedule_done = False
        self.last_reason = None

    def round_pnl(self, total: float | None) -> float | None:
        if not _readable(total):
            return None
        return float(total) - self.start_total

    def time_left(self, now: float) -> float | None:
        if not self.time_limit_on or self.started_at is None or not math.isfinite(now):
            return None
        return max(0.0, self.started_at + self.seconds - now)

    def limit_reason(self, now: float, total: float | None) -> str | None:
        """The limit this round has reached, or ``None``."""
        if not self.enabled:
            return None
        if self.started_at is None or not math.isfinite(now):
            return None
        if self.time_limit_on and now - self.started_at >= self.seconds:
            return "round time limit"
        if self.profit_limit_on:
            gained = self.round_pnl(total)
            if gained is not None and gained >= self.profit:
                return "round profit target"
        return None

    def finish(self, now: float, reason: str) -> None:
        """Close the round and rest before the next one starts."""
        self.last_reason = reason
        self.started_at = None
        if math.isfinite(now) and self.pause_seconds > 0:
            self.resting_until = float(now) + float(self.pause_seconds)
        else:
            self.resting_until = None


@dataclass
class GuardSet:
    """Bundle so the orchestrator can hold one object."""

    feed: FeedWatchdog = field(default_factory=FeedWatchdog)
    outage: OutageTracker = field(default_factory=OutageTracker)
    adverse: AdverseStop = field(default_factory=AdverseStop)
    ladder: TargetLadder = field(default_factory=TargetLadder)
    window: TradingWindow = field(default_factory=TradingWindow)
    rounds: AutoRounds = field(default_factory=AutoRounds)

    def blocked_entry_reason(self, clock_text: str) -> str | None:
        if not self.window.allows_entry(clock_text):
            return "outside the trading window"
        return None
