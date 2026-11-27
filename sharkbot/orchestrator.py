"""The bot itself: feed -> engine -> guards -> broker.

Responsibilities, in the order they run on every loop:

1. read a price; a failed read arms the outage tracker (no decisions are made
   from a price that does not exist);
2. when the feed returns after a gap, reconcile the engine against the broker's
   position book and only then resume;
3. ask the guards whether anything must override the strategy (frozen price,
   adverse stop, target ladder);
4. feed the price to the pure engine and act on its decision;
5. persist state so a restart keeps the Base Line and the ladder rung.

Only ENTRIES pass through the session gate -- an exit always fires.
"""

from __future__ import annotations

import contextlib
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from .broker import BrokerError, Position
from .config import BotConfig
from .engine import Decision, IndexCrossEngine, Side
from .feed import PriceFeed, Tick
from .guards import GuardSet
from .state import BotState, StateStore
from .tunables import (
    apply_tunables,
    describe_params,
    feasibility_problems,
    params_dict,
    tick_size,
)

LOGGER = logging.getLogger("sharkbot.orchestrator")

# how long to wait before retrying a failed square-off
CLOSE_RETRY_BACKOFF_S = (0.0, 1.0, 2.0, 5.0, 10.0)

# a Stop must never turn into an unbounded close loop; the exchange allows one
# position per pair, so this is already generous headroom for stray legs
MAX_POSITIONS_TO_CLOSE = 5


def _money(value: float) -> str:
    return f"{value:+.2f}"


@dataclass
class CycleResult:
    """What one loop iteration did — used by ``--once`` and the tests."""

    tick: Tick | None
    decision: Decision
    action: str | None = None
    error: str | None = None


class Orchestrator:
    """Wires every piece together.  No strategy logic lives here."""

    def __init__(
        self,
        config: BotConfig,
        *,
        client: Any,
        broker: Any,
        feed: PriceFeed,
        engine: IndexCrossEngine | None = None,
        guards: GuardSet | None = None,
        store: StateStore | None = None,
        state: BotState | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] = LOGGER.info,
        live: bool | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.broker = broker
        self.feed = feed
        self.engine = engine or IndexCrossEngine(config.engine)
        self.guards = guards or GuardSet()
        self.store = store or StateStore(config.state_file)
        self.state = state or BotState()
        self.clock = clock
        self.sleep = sleep
        self.log = log

        # the dashboard can start the bot in a mode that differs from the
        # configured default — the mode the BROKER was built for must be the
        # mode we report, never the config default
        self.live = config.live if live is None else live
        self.realised_pnl = 0.0
        self.trades = 0
        # how many entry orders were actually sent and accepted — "trades"
        # below counts CLOSED round trips, so it stays 0 while a position is
        # open even though an order was placed
        self.orders_placed = 0
        self._busy = False
        self._close_attempts = 0
        self._close_not_before = 0.0
        self._started_at = self.clock()
        self._last_save = 0.0
        self._pending_restart = False
        # whole minutes already reported while waiting for a scheduled start,
        # so the log says it once a minute instead of on every tick
        self._schedule_logged: int | None = None
        self._halted_reason: str | None = None
        self._mark_price: float | None = None

        # --- cooperative control + telemetry (used by the web UI) ---------
        self._stop_requested = False
        self._square_off_on_stop = False
        self._stop_square_off_result: str | None = None
        self._force_square_off = False
        self._cycles = 0
        self.last_action: str | None = None
        self.last_error: str | None = None
        self.last_price: float | None = None
        self.last_price_at: float | None = None
        self._cached_position: dict[str, Any] | None = None

        # The price grid, learned from the contract: a band narrower than one
        # step can never trigger, and that must be reported, never silent.
        self._tick_size: float | None = None
        self._price_precision: int | None = None
        # the parameter set already warned about, so the log says it once
        self._feasibility_warned_for: tuple[float, ...] | None = None

    # ------------------------------------------------------------------ boot
    def bootstrap(self) -> None:
        """Load the saved state and reconcile it with the live broker book."""
        self.state = self.store.load()
        # learn the contract's price grid FIRST, so saved inputs can be judged
        self.broker.ensure_preferences()
        self._load_contract_resolution()
        self._apply_saved_params()
        if self.state.engine.baseline is not None:
            self.engine.restore(self.state.engine)
            LOGGER.info(
                "resumed the saved line: base=%.8g side=%s",
                self.state.engine.baseline,
                self.state.engine.side,
            )
        self.realised_pnl = self.state.realised_pnl
        if self.state.ladders_rung is not None:
            self.guards.ladder.rung = self.state.ladders_rung
        self._apply_daily_reset()
        # the saved counter can be stale or zero (a restart, a day boundary, a
        # trade the Stop sweep closed) — the exchange's settled history wins
        self._reconcile_realised()

        position = self.broker.open_position()
        believed_open = self.engine.side is not Side.NONE
        if position is None and believed_open:
            LOGGER.warning(
                "saved state says a position is open but the broker book is flat — "
                "resetting the line"
            )
            self.engine.reset()
            self.state.believed_open_side = None
            self.state.believed_quantity = None
        elif position is not None:
            expected = Side.CALL if position.side == "LONG" else Side.PUT
            LOGGER.info(
                "broker holds %s %s qty=%s @ %s — adopting it",
                position.side,
                position.symbol,
                position.quantity,
                position.entry_price,
            )
            if self.engine.side is not expected:
                self.engine.reset()
                self.engine.seed(position.entry_price, expected, position.entry_price)
            self.state.believed_open_side = expected.value
            self.state.believed_quantity = position.quantity
            self._cache_position(position)
        self._save(force=True)

    def _load_contract_resolution(self) -> None:
        """Learn the smallest price step this contract can make."""
        try:
            rules = self.broker.rules
            self._price_precision = int(rules.price_precision)
            self._tick_size = tick_size(self._price_precision)
            LOGGER.info(
                "%s price grid: %g (pricePrecision=%d)",
                self.config.symbol,
                self._tick_size,
                self._price_precision,
            )
        except Exception as exc:  # noqa: BLE001 - a diagnostic, never fatal
            LOGGER.debug("could not read the price grid: %s", exc)

    def feasibility(self) -> list[str]:
        """Reasons no trade could trigger with the current inputs (empty = fine)."""
        return feasibility_problems(
            self.engine.params, price=self._mark_price, tick=self._tick_size
        )

    def _warn_if_infeasible(self) -> None:
        """Say it loudly ONCE per parameter set, instead of never trading.

        Keyed on the settings, not on the message: the message quotes the live
        price, so comparing text would re-log on every single tick.
        """
        problems = self.feasibility()
        if not problems:
            self._feasibility_warned_for = None
            return
        params = self.engine.params
        signature = (params.offset_pct, params.entry_zone_pct, self._tick_size or 0.0)
        if signature == self._feasibility_warned_for:
            return
        self._feasibility_warned_for = signature
        for problem in problems:
            LOGGER.error("NO TRADE CAN TRIGGER — %s", problem)

    def _apply_saved_params(self) -> None:
        """Restart on the strategy inputs the operator last saved."""
        saved = self.state.engine_params
        if not saved:
            return
        try:
            params = apply_tunables(
                self.engine.params,
                saved,
                price=self._mark_price,
                tick=self._tick_size,
            )
        except (ValueError, TypeError) as exc:
            LOGGER.error(
                "saved strategy inputs are unusable (%s) — keeping the configured ones",
                exc,
            )
            return
        self.engine.params = params
        LOGGER.info("restored saved strategy inputs: %s", describe_params(params))

    def _apply_daily_reset(self) -> None:
        today = datetime.fromtimestamp(self.clock()).date().isoformat()
        if self.state.day and self.state.day != today:
            LOGGER.info("new trading day (%s) — resetting the realised PnL", today)
            self.realised_pnl = 0.0
            self.guards.ladder.rung = None
        self.state.day = today

    # ------------------------------------------------------------------- run
    def run(self, *, max_cycles: int | None = None) -> int:
        """The main loop.  Returns a process exit code."""
        self.bootstrap()
        LOGGER.info(
            "starting %s mode on %s (%sx %s, margin %.2f %s/trade)",
            "LIVE" if self.live else "PAPER",
            self.config.symbol,
            self.config.leverage,
            self.config.margin_mode,
            self.config.margin_per_trade_inr,
            self.config.margin_asset,
        )
        cycles = 0
        try:
            while self._halted_reason is None and not self._stop_requested:
                self.cycle()
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                self._sleep_interruptible(self.config.poll_interval_s)
            if self._stop_requested:
                LOGGER.warning("stop requested — leaving the loop")
                # The Stop flow: every open position is squared off ON THIS
                # THREAD first, and only then does the loop exit.  Ctrl+C does
                # NOT take this path (it reports the position instead), so the
                # documented interrupt behaviour is unchanged.
                if self._square_off_on_stop:
                    self._stop_square_off_result = self._square_off_before_stop()
        except KeyboardInterrupt:
            LOGGER.warning("interrupted — saving state and shutting down")
            print()
            return 130
        finally:
            self._save(force=True)
            self._shutdown_report()
        return 0

    def cycle(self) -> CycleResult:
        """One iteration, with telemetry recorded for the UI."""
        try:
            result = self._cycle_inner()
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI, then re-raised
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise
        self._cycles += 1
        self.last_action = result.action
        if result.error:
            self.last_error = result.error
        elif result.action:
            self.last_error = None
        return result

    def _cycle_inner(self) -> CycleResult:
        """One iteration: read, reconcile, guard, decide, act."""
        now = self.clock()
        tick = self.feed.read()

        if tick is None:
            self.guards.outage.note_miss(now)
            if self.guards.outage.give_up(now) and self._open_side() is not None:
                self._halted_reason = "feed outage exceeded the give-up window"
                LOGGER.error(
                    "no price for %.0fs — halting new decisions; the position is "
                    "left untouched so a dead feed can never close a trade",
                    now - (self.guards.outage.outage_started_at or now),
                )
            return CycleResult(tick=None, decision=Decision.NONE, error="feed")

        price = tick.price
        now = tick.at
        self.last_price = price
        self.last_price_at = now
        self._mark(price)
        self._warn_if_infeasible()

        if self._force_square_off:
            self._force_square_off = False
            LOGGER.warning("square-off requested from the dashboard")
            action = self._close_position("manual square-off", price=price)
            self.engine.reset()
            return CycleResult(tick=tick, decision=Decision.NONE, action=action)

        if self.guards.outage.observe_tick(now):
            self._reconcile()

        # Auto rounds: one trading stretch, then square off, rest, repeat.
        # Checked BEFORE the strategy so a finished round can never open a new
        # position on the same tick it is being closed.
        round_action = self._round_step(price, now)
        if round_action is not None:
            self._save()
            return CycleResult(tick=tick, decision=Decision.NONE, action=round_action)

        if self.guards.feed.observe(price, now):
            LOGGER.error("price-frozen watchdog fired — squaring off")
            self._close_position("price-frozen watchdog")
            self.engine.reset()
            self.guards.feed.reset_motion(now)
            return CycleResult(tick=tick, decision=Decision.NONE, action="freeze-square-off")

        stop = self._adverse_stop_triggered(price)
        if stop:
            self._close_position("adverse stop")
            self.engine.reset()
            self.guards.adverse.reset()
            return CycleResult(tick=tick, decision=Decision.NONE, action="adverse-stop")

        if self._ladder_triggered(price):
            self._close_position("target ladder")
            self._restart_after_ladder(price)
            return CycleResult(tick=tick, decision=Decision.NONE, action="ladder-restart")

        if self._pending_restart:
            if self.guards.ladder.note_seed_tick():
                self._pending_restart = False
                LOGGER.info("target ladder: line may form again from %.8g", price)
            self._save()
            return CycleResult(tick=tick, decision=Decision.NONE, action="ladder-seeding")

        if self._close_not_before > now and self.engine.side is Side.NONE:
            # a square-off is still settling: keep the watermark frozen
            self.engine.set_flat_suppressed(True)

        decision = self.engine.on_tick(price, now)
        result = CycleResult(tick=tick, decision=decision)

        if decision in (Decision.ENTER_CALL, Decision.ENTER_PUT):
            reason = self.guards.blocked_entry_reason(self._clock_text(now))
            if reason is not None:
                LOGGER.info("entry blocked: %s", reason)
                # go back to flat but KEEP the line: only the entry is gated
                self.engine.abort_entry(price)
                result.action = f"entry-blocked ({reason})"
                self._save()
                return result
            side = "LONG" if decision is Decision.ENTER_CALL else "SHORT"
            result.action = self._enter(side, price)
        elif decision is Decision.EXIT:
            result.action = self._exit(price)
        elif self._close_not_before > now and self.engine.side is Side.NONE:
            self.engine.set_flat_suppressed(False)

        self._save()
        return result

    # ------------------------------------------------------------- actions
    def _enter(self, side: str, price: float) -> str:
        if self._busy:
            LOGGER.debug("entry skipped: another action is in flight")
            return "busy-skip"
        self._busy = True
        try:
            existing = self.broker.open_position()
            if existing is not None:
                if existing.side == side:
                    LOGGER.info("already holding %s — no second position opened", side)
                    return "already-open"
                LOGGER.warning(
                    "refusing to stack %s on top of %s — closing the old leg first",
                    side,
                    existing.side,
                )
                if not self.broker.close("switching side"):
                    self.engine.reset()
                    return "close-failed"
            position = self.broker.open(side, price)
            self.state.believed_open_side = (
                Side.CALL.value if side == "LONG" else Side.PUT.value
            )
            self.state.believed_quantity = position.quantity
            self._cache_position(position)
            self.orders_placed += 1
            self.log(
                f"ENTER {side} {position.quantity} {self.config.symbol} @ {price} "
                f"(margin {position.margin:.2f} {self.config.margin_asset})"
            )
            return f"entered-{side.lower()}"
        except BrokerError as exc:
            LOGGER.error("entry failed: %s — resetting the line", exc)
            self.engine.reset()
            return f"entry-failed: {exc}"
        finally:
            self._busy = False

    def _exit(self, price: float) -> str:
        if self._busy:
            LOGGER.debug("exit skipped: another action is in flight")
            return "busy-skip"
        self._busy = True
        try:
            return self._close_position("strategy exit", price=price)
        finally:
            self._busy = False

    def _close_position(self, reason: str, price: float | None = None) -> str:
        """Close with suppression on, so the line cannot drift under a live leg."""
        self.engine.set_flat_suppressed(True)
        self._close_not_before = self.clock() + 6.0
        position = self.broker.open_position()
        if position is None:
            self.engine.set_flat_suppressed(False)
            self._close_not_before = 0.0
            return "already-flat"
        try:
            settled = self.broker.close(reason)
        except BrokerError as exc:
            LOGGER.error("square-off failed: %s — will retry", exc)
            self._close_attempts += 1
            self.engine.set_flat_suppressed(False)
            return f"close-failed: {exc}"
        if not settled:
            LOGGER.error("square-off did not settle — keeping the engine suppressed")
            self._close_attempts += 1
            return "close-unsettled"

        self._close_attempts = 0
        self._close_not_before = 0.0
        self.engine.set_flat_suppressed(False)
        self.state.believed_open_side = None
        self.state.believed_quantity = None
        self._cache_position(None)
        self._record_result(position, price, reason)
        return f"closed ({reason})"

    def _record_result(self, position: Position, price: float | None, reason: str) -> None:
        pnl = self._settle_pnl(position, price)
        if pnl is None:
            LOGGER.error(
                "the exchange has not settled the result of %s %s yet — realised P&L "
                "keeps its last known value instead of a guessed one",
                position.side,
                position.position_id or "(no id)",
            )
        else:
            self.realised_pnl += pnl
            self.trades += 1
            self.state.realised_pnl = self.realised_pnl
            self.log(
                f"CLOSE {position.side} {position.quantity} ({reason}) "
                f"pnl {_money(pnl)} — total {_money(self.realised_pnl)}"
            )
        self._reconcile_realised()
        self._apply_daily_reset()

    def _settle_pnl(self, position: Position, price: float | None) -> float | None:
        """One closed trade's result.

        LIVE: the exchange's own ``realizedProfit`` for that position — the only
        figure that is a realised result rather than an estimate.  PAPER: the
        simulated fill's price move, which is exact for a paper account.
        """
        if self.live:
            reader = getattr(self.broker, "realised_pnl_for", None)
            if callable(reader):
                return reader(position.position_id, symbol=position.symbol)
            LOGGER.warning(
                "this broker cannot report a settled result — the P&L for %s stays "
                "unknown",
                position.position_id or "(no id)",
            )
            return None
        return self._price_move_pnl(position, price)

    def _price_move_pnl(self, position: Position, price: float | None) -> float | None:
        """PAPER result from the simulated fill, never used for a live trade."""
        mark = price if price is not None else self._last_mark
        if mark is None or not math.isfinite(mark) or mark <= 0:
            return None
        notional = position.quantity * position.entry_price
        if position.side == "LONG":
            return (mark - position.entry_price) / position.entry_price * notional
        return (position.entry_price - mark) / position.entry_price * notional

    def _reconcile_realised(self) -> None:
        """Replace the running tally with the exchange's own settled total.

        A counter kept only in memory drifts: a restart zeroes it, a trade
        closed by the Stop sweep never reaches it, and a day boundary cuts it.
        Reading the exchange's closed-position history makes the dashboard show
        what the account actually banked.  An unreadable history leaves the
        current figure exactly as it is — unknown is never zero.
        """
        if not self.live:
            return
        reader = getattr(self.broker, "closed_realised_pnl", None)
        if not callable(reader):
            return
        try:
            settled = reader(since_ts=self._day_start_epoch())
        except Exception as exc:  # noqa: BLE001 - reporting must never stop trading
            LOGGER.warning("could not reconcile realised P&L with the exchange: %s", exc)
            return
        if settled is None:
            return
        total, count = settled
        if abs(total - self.realised_pnl) > 0.01 or count != self.trades:
            LOGGER.info(
                "realised P&L taken from the exchange: %s over %d trade(s) "
                "(the local tally said %s over %d)",
                _money(total),
                count,
                _money(self.realised_pnl),
                self.trades,
            )
        self.realised_pnl = total
        self.trades = count
        self.state.realised_pnl = total

    def _day_start_epoch(self) -> float:
        """Local midnight of the current trading day, in epoch seconds."""
        start = datetime.fromtimestamp(self.clock()).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return start.timestamp()

    # -------------------------------------------------------------- rounds
    def _money_in_hand(self, price: float) -> float | None:
        """Realised + this open leg's unrealised result, in account money."""
        position = self.broker.open_position()
        if position is None:
            return self.realised_pnl
        unrealised = self._position_pnl(position, price)
        if unrealised is None:
            return None
        return self.realised_pnl + unrealised

    def _round_step(self, price: float, now: float) -> str | None:
        """One step of the periodic start/stop.  ``None`` = keep trading.

        The cycle is: trade a round -> the round's time or profit limit is hit
        -> square off every position -> rest -> start the next round with a
        fresh Base Line.  The profit limit is measured from the money in hand
        at the round's own start, so an earlier round's loss can never make the
        next round's target unreachable, and a banked profit can never be
        counted twice.
        """
        rounds = self.guards.rounds
        if not rounds.enabled:
            return None

        # Scheduled first start: nothing trades until the chosen clock time.
        if rounds.waiting_to_start(now):
            if self.engine.baseline is not None or self.engine.side is not Side.NONE:
                self.engine.reset()
            remaining = int(rounds.start_wait_remaining(now))
            minutes_left = max(0, remaining // 60)
            if self._schedule_logged != minutes_left:
                self._schedule_logged = minutes_left
                LOGGER.info(
                    "auto rounds: waiting for the scheduled start at %s (%d min to go)",
                    rounds.start_at,
                    minutes_left,
                )
            return "round-scheduled-wait"

        if rounds.in_rest(now):
            # the line must not survive the rest: the next round starts clean
            if self.engine.baseline is not None or self.engine.side is not Side.NONE:
                self.engine.reset()
            return "round-rest"

        total = self._money_in_hand(price)
        if rounds.started_at is None:
            self.engine.reset()
            rounds.begin(now, total)
            LOGGER.info(
                "auto round %d started (time limit %s, profit target %s)",
                rounds.index,
                f"{rounds.seconds:.0f}s" if rounds.time_limit_on else "off",
                f"{rounds.profit:.2f}" if rounds.profit_limit_on else "off",
            )
            return "round-start"

        reason = rounds.limit_reason(now, total)
        if reason is None:
            return None

        LOGGER.warning(
            "auto round %d ended — %s reached; squaring off every position",
            rounds.index,
            reason,
        )
        outcome = self._close_every_position(f"auto round — {reason}")
        # The round may only end on a book that is READABLY flat: an unsettled
        # close must not let the bot walk into a rest with a live leg open and
        # its line forgotten.  Retry on the next tick instead.
        if not self._stop_flow_flat():
            LOGGER.error(
                "auto round %d: square-off did not settle (%s) — retrying on the "
                "next tick; the position stays tracked",
                rounds.index,
                outcome,
            )
            return "round-close-retry"
        self.engine.reset()
        rounds.finish(now, reason)
        LOGGER.info(
            "auto round %d closed (%s); pause %s, then round %d starts fresh",
            rounds.index,
            outcome,
            f"{rounds.pause_seconds:.0f}s" if rounds.pause_seconds > 0 else "none",
            rounds.index + 1,
        )
        return f"round-stop ({reason})"

    # -------------------------------------------------------------- guards
    def _adverse_stop_triggered(self, price: float) -> bool:
        guard = self.guards.adverse
        if not guard.enabled:
            return False
        position = self.broker.open_position()
        if position is None:
            return False
        pnl = self._position_pnl(position, price)
        margin = position.margin if position.margin > 0 else None
        return guard.should_fire(margin=margin, unrealised_pnl=pnl)

    def _position_pnl(self, position: Position, price: float) -> float | None:
        if not math.isfinite(price) or price <= 0:
            return None
        if position.entry_price <= 0 or not math.isfinite(position.entry_price):
            return None
        notional = position.quantity * position.entry_price
        if position.side == "LONG":
            return (price - position.entry_price) / position.entry_price * notional
        return (position.entry_price - price) / position.entry_price * notional

    def _ladder_triggered(self, price: float) -> bool:
        """Fire when money in hand (realised + unrealised) reaches the rung.

        The rung is armed from the money in hand and the max-gap ceiling is
        re-applied on EVERY poll, before the comparison -- exactly like the
        reference ladder's ``capGap`` in ``refreshPnl``.  A losing cycle that
        left the rung frozen at an old high is therefore pulled back down to
        ``money in hand + max gap`` instead of asking for fresh profit that
        covers the whole loss.
        """
        ladder = self.guards.ladder
        if not ladder.enabled:
            return False
        position = self.broker.open_position()
        unrealised = None if position is None else self._position_pnl(position, price)
        total = self.realised_pnl + (unrealised or 0.0)
        ladder.ensure_started(total)
        ladder.cap_gap(total)
        if position is None or not ladder.reached(total):
            return False
        LOGGER.info(
            "target ladder rung %.2f reached (total %.2f, realised %.2f) — squaring off",
            ladder.rung or 0.0,
            total,
            self.realised_pnl,
        )
        return True

    def _restart_after_ladder(self, price: float) -> None:
        """Square-off must be confirmed flat before the ladder advances."""
        if self.broker.flat_quantity() != 0.0:
            LOGGER.error("ladder restart deferred: the position has not settled flat")
            return
        # the rung counts FIRST, then the engine is reset again: ticks that
        # arrive during the square-off window must be thrown away
        self.engine.reset()
        self.guards.ladder.on_square_off(self.realised_pnl)
        self.state.ladders_rung = self.guards.ladder.rung
        self._pending_restart = True
        LOGGER.info(
            "ladder restarted near %.8g; waiting %d tick(s), next rung %.2f",
            price,
            max(1, self.guards.ladder.seed_ticks),
            self.guards.ladder.rung or 0.0,
        )

    def _reconcile(self) -> None:
        believed_open = self.engine.side is not Side.NONE
        try:
            position = self.broker.open_position()
            book_ok = True
            quantity = 0.0 if position is None else position.quantity
        except Exception as exc:  # noqa: BLE001 - any read failure means "unknown"
            LOGGER.warning("position book unreadable during reconcile: %s", exc)
            book_ok = False
            quantity = None
        verdict = self.guards.outage.decide(
            believed_open=believed_open, book_quantity=quantity, book_read_ok=book_ok
        )
        self.guards.outage.clear()
        if verdict == "reset":
            self.engine.reset()
            self.state.believed_open_side = None
            self.state.believed_quantity = None
        elif verdict == "adopt" and position is not None:
            side = Side.CALL if position.side == "LONG" else Side.PUT
            self.engine.reset()
            self.engine.seed(position.entry_price, side, position.entry_price)
            self._cache_position(position)
        self._save(force=True)

    # -------------------------------------------------------------- helpers
    @property
    def _last_mark(self) -> float | None:
        return self._mark_price

    def _mark(self, price: float) -> None:
        self._mark_price = price
        if hasattr(self.broker, "update_mark"):
            with contextlib.suppress(Exception):
                self.broker.update_mark(price)

    def _open_side(self) -> str | None:
        return None if self.engine.side is Side.NONE else self.engine.side.value

    def _clock_text(self, now: float) -> str:
        return datetime.fromtimestamp(now).strftime("%H:%M:%S")

    def _save(self, *, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._last_save < 5.0:
            return
        self.state.engine = self.engine.snapshot()
        self.state.ladders_rung = self.guards.ladder.rung
        self.state.realised_pnl = self.realised_pnl
        self.state.updated_at = now
        try:
            self.store.save(self.state)
        except OSError as exc:
            LOGGER.error("could not persist state: %s", exc)
        self._last_save = now

    def _shutdown_report(self) -> None:
        position = None
        with contextlib.suppress(Exception):
            position = self.broker.open_position()
        LOGGER.info(
            "stopped after %.0fs: %d trade(s), realised %s, position %s",
            self.clock() - self._started_at,
            self.trades,
            _money(self.realised_pnl),
            "none" if position is None else f"{position.side} {position.quantity}",
        )
        if position is not None:
            LOGGER.warning(
                "a %s position of %s %s is still open — the bot did not close it on "
                "shutdown; run with --close-all to square off",
                position.side,
                position.quantity,
                position.symbol,
            )

    def _rounds_view(self, *, now: float, total: float | None) -> dict[str, Any]:
        """The auto-round state for the dashboard (no side effects)."""
        rounds = self.guards.rounds
        gained = rounds.round_pnl(total)
        waiting = rounds.waiting_to_start(now)
        return {
            "enabled": rounds.enabled,
            "mode": rounds.mode,
            "seconds": rounds.seconds,
            "profit": rounds.profit,
            "pause_seconds": rounds.pause_seconds,
            "start_at": rounds.start_at,
            "scheduled": waiting,
            "start_in_s": round(rounds.start_wait_remaining(now), 1) if waiting else None,
            "index": rounds.index,
            "trading": rounds.started_at is not None,
            "time_left_s": (
                None if rounds.time_left(now) is None else round(rounds.time_left(now) or 0.0, 1)
            ),
            "round_pnl": None if gained is None else round(gained, 2),
            "resting": rounds.in_rest(now),
            "rest_left_s": round(rounds.rest_remaining(now), 1),
            "last_reason": rounds.last_reason,
        }

    def describe(self) -> dict[str, Any]:        return {
            "mode": "LIVE" if self.live else "PAPER",
            "symbol": self.config.symbol,
            "leverage": self.config.leverage,
            "margin_mode": self.config.margin_mode,
            "margin_per_trade": self.config.margin_per_trade_inr,
            "realised_pnl": round(self.realised_pnl, 2),
            "trades": self.trades,
            "ladder_rung": self.guards.ladder.rung,
            "halted": self._halted_reason,
            "stop_square_off": self._stop_square_off_result,
            "engine": self.engine.describe(),
        }

    # ------------------------------------------------------- UI control API
    def update_params(self, updates: object) -> dict[str, Any]:
        """Apply validated strategy inputs to the live line.

        The replacement ``EngineParams`` is built and validated first, then
        swapped in with a single attribute assignment — so the bot thread sees
        either the old set or the new one, never a half-applied mix, and a
        rejected value leaves the engine untouched.
        """
        params = apply_tunables(
            self.engine.params, updates, price=self._mark_price, tick=self._tick_size
        )
        self.engine.params = params
        self.state.engine_params = params_dict(params)
        self._save(force=True)
        self._feasibility_warned_for = None
        self._warn_if_infeasible()
        self.log(f"strategy inputs updated: {describe_params(params)}")
        return params_dict(params)

    def request_stop(self, *, square_off: bool = False) -> None:
        """Ask the loop to finish the current cycle and exit (thread-safe).

        With ``square_off=True`` (the dashboard's Stop button) the loop first
        closes every open position and only then stops.  The default keeps the
        old behaviour — stop and REPORT the position — so an interrupt can
        never surprise-close a live leg.
        """
        self._square_off_on_stop = bool(square_off)
        self._stop_requested = True

    # -------------------------------------------------- stop: square off first
    def _stop_flow_flat(self) -> bool:
        """True only when the book is READABLY flat.  Unknown is not flat.

        The Stop flow must leave the ACCOUNT flat, so the check asks for every
        open position (all pairs), not just the one this bot trades.  A broker
        without the sweep falls back to the single-leg quantity.
        """
        try:
            lister = getattr(self.broker, "scan_positions", None)
            if callable(lister):
                readable, unreadable = lister()
                return not readable and not unreadable
            lister = getattr(self.broker, "open_positions", None)
            if callable(lister):
                return not lister()
            return self.broker.flat_quantity() == 0.0
        except Exception as exc:  # noqa: BLE001 - an unreadable book is unknown
            LOGGER.warning("stop flow: position book unreadable (%s)", exc)
            return False

    def _close_every_position(self, reason: str) -> str:
        """Close EVERY open position, then record each close in the PnL book.

        The sweep itself belongs to the broker (it can see legs on other pairs
        that this bot's engine knows nothing about); the orchestrator's job is
        to keep the strategy book honest afterwards — the tracked leg is flat,
        the engine is reset, and the state stops believing a position is open.
        """
        closer = getattr(self.broker, "close_all", None)
        if not callable(closer):
            last = self._close_position(reason)
            self.engine.reset()
            return last

        position = None
        try:
            position = self.broker.open_position()
        except Exception as exc:  # noqa: BLE001 - best-effort PnL bookkeeping
            LOGGER.warning("stop flow: could not read the tracked position (%s)", exc)

        try:
            sent, still_open = closer(reason)
        except BrokerError as exc:
            LOGGER.error("stop flow: the close-all sweep failed (%s)", exc)
            return f"close-failed: {exc}"

        if sent:
            # book the tracked leg's result exactly once, so realised PnL and the
            # trade count stay correct after a stop
            self.engine.set_flat_suppressed(True)
            if position is not None:
                self._record_result(position, self._last_mark, reason)
            self._close_attempts = 0
            self._close_not_before = 0.0
            self.state.believed_open_side = None
            self.state.believed_quantity = None
            self._cache_position(None)
            self.engine.reset()

        if still_open == 0:
            return f"closed {sent} position(s)" if sent != 1 else "closed 1 position"
        if still_open < 0:
            return f"closing {sent} position(s) — the book could not be re-read"
        return f"close-unsettled ({still_open} still open)"

    def _square_off_before_stop(self) -> str:
        """Close the position(s) BEFORE the process stops, then report.

        Bounded retries (the same backoff a failed square-off already uses): a
        rejected or unsettled close must not be silently abandoned, and it must
        not spin forever either — after the last attempt the bot says plainly
        that the position is still open.
        """
        LOGGER.warning("stop flow: squaring off EVERY open position before stopping")
        self.engine.set_flat_suppressed(True)
        outcome = "nothing to close"
        for attempt, delay in enumerate(CLOSE_RETRY_BACKOFF_S[:3]):
            if delay:
                self.sleep(delay)
            if self._stop_flow_flat():
                outcome = "flat"
                break
            last = self._close_every_position("stop — square off before shutdown")
            LOGGER.info("stop flow: square-off attempt %d -> %s", attempt + 1, last)
            outcome = last
        self.engine.reset()
        self.engine.set_flat_suppressed(False)
        self.state.believed_open_side = None
        self.state.believed_quantity = None
        self._cache_position(None)
        if self._stop_flow_flat():
            LOGGER.warning("stop flow: every position is closed — stopping now")
            return "squared off"
        LOGGER.error(
            "stop flow: the position could NOT be closed — stopping anyway. "
            "Check the exchange UI; run close-all if a leg is still open."
        )
        return f"square-off failed ({outcome})"

    def request_square_off(self) -> None:
        """Queue a square-off on the bot's own thread (never on the UI's)."""
        self._force_square_off = True

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    def _sleep_interruptible(self, seconds: float) -> None:
        """Sleep between cycles, but wake the moment a stop is requested."""
        deadline = time.monotonic() + max(0.0, seconds)
        while not self._stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self.sleep(min(0.1, remaining))

    def _cache_position(self, position: Position | None) -> None:
        """Remember the last known position so the UI needs no broker call."""
        if position is None:
            self._cached_position = None
            return
        self._cached_position = {
            "symbol": position.symbol,
            "side": position.side,
            "quantity": position.quantity,
            "entry_price": position.entry_price,
            "margin": round(position.margin, 2),
        }

    def _position_view(self) -> dict[str, Any] | None:
        cached = self._cached_position
        if cached is None:
            return None
        view = dict(cached)
        view["notional"] = round(cached["quantity"] * cached["entry_price"], 2)
        view["mark"] = self._mark_price
        view["unrealised_pnl"] = None
        if (
            self._mark_price
            and cached["entry_price"] > 0
            and math.isfinite(cached["entry_price"])
        ):
            notional = cached["quantity"] * cached["entry_price"]
            move = (self._mark_price - cached["entry_price"]) / cached["entry_price"]
            if cached["side"] != "LONG":
                move = -move
            view["unrealised_pnl"] = round(move * notional, 2)
        return view

    def snapshot(self) -> dict[str, Any]:
        """A complete, side-effect-free view for the dashboard.

        It reads only cached values: no network call is made from the UI thread,
        so polling the page can never race the trading loop.
        """
        position = self._position_view()
        unrealised = None if position is None else position.get("unrealised_pnl")
        total = self.realised_pnl + (unrealised or 0.0)
        return {
            "mode": "LIVE" if self.live else "PAPER",
            "running": not self._stop_requested,
            "symbol": self.config.symbol,
            "margin_asset": self.config.margin_asset,
            "leverage": self.config.leverage,
            "margin_mode": self.config.margin_mode,
            "margin_per_trade": self.config.margin_per_trade_inr,
            "poll_interval_s": self.config.poll_interval_s,
            "price": self._mark_price,
            "price_at": self.last_price_at,
            "engine": self.engine.describe(),
            "position": position,
            "realised_pnl": round(self.realised_pnl, 2),
            "unrealised_pnl": unrealised,
            "total_pnl": round(total, 2),
            "trades": self.trades,
            "orders_placed": self.orders_placed,
            "cycles": self._cycles,
            "ladder": {
                "enabled": self.guards.ladder.enabled,
                "rung": self.guards.ladder.rung,
                "step": self.guards.ladder.step,
                "pending_restart": self._pending_restart,
            },
            "rounds": self._rounds_view(now=self.clock(), total=total),
            "guards": {
                "price_frozen": self.guards.feed.fired,
                "outage": self.guards.outage.in_outage,
                "adverse_stop": self.guards.adverse.enabled,
                "entry_blocked_reason": self.guards.blocked_entry_reason(
                    self._clock_text(self.clock())
                ),
            },
            "params": params_dict(self.engine.params),
            "tick_size": self._tick_size,
            "price_precision": self._price_precision,
            "feasibility": self.feasibility(),
            "halted": self._halted_reason,
            "stop_square_off": self._stop_square_off_result,
            "last_action": self.last_action,
            "last_error": self.last_error,
            "started_at": self._started_at,
            "uptime_s": round(self.clock() - self._started_at, 1),
        }
