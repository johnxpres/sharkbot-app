"""Threaded bot service that the web dashboard controls.

The dashboard must never touch the exchange directly.  Everything goes through
one of two paths:

* a **queued request** (start/stop/square-off) picked up by the bot's own loop,
  so all order traffic happens on a single thread;
* a **cached snapshot** for display, so polling the page performs no I/O.

That split is what makes the UI safe to hammer with refreshes while a position
is live.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from typing import Any, Callable

from .config import BotConfig
from .feed import PriceFeed, SocketPriceFeed
from .orchestrator import Orchestrator
from .ordersettings import apply_to_config, order_settings_view, validate_order_updates
from .laddersettings import (
    apply_to_config as apply_ladder_to_config,
    ladder_settings_view,
    validate_ladder_updates,
)
from .roundsettings import (
    apply_to_config as apply_round_to_config,
    round_settings_view,
    validate_round_updates,
)
from .symbolsettings import (
    apply_to_config as apply_symbol_to_config,
    symbol_settings_view,
    validate_symbol_updates,
)
from .apisettings import (
    apply_to_config as apply_api_to_config,
    api_settings_view,
    validate_api_updates,
)
from . import __version__
from .state import StateStore
from .tunables import apply_tunables, params_dict, tunables_view

LOGGER = logging.getLogger("sharkbot.service")


class MemoryLogHandler(logging.Handler):
    """Keeps the most recent log lines so the dashboard can show them."""

    def __init__(self, capacity: int = 300) -> None:
        super().__init__()
        self._records: deque[dict[str, str]] = deque(maxlen=capacity)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "time": time.strftime("%H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "logger": record.name.replace("sharkbot.", ""),
                "message": record.getMessage(),
            }
        except Exception:  # noqa: BLE001 - logging must never raise
            return
        with self._lock:
            self._records.append(entry)

    def entries(self, limit: int | None = None) -> list[dict[str, str]]:
        with self._lock:
            items = list(self._records)
        if limit is None or limit >= len(items):
            return items
        return items[-limit:]

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


class BotService:
    """Owns the bot thread and exposes start / stop / square-off."""

    def __init__(
        self,
        config: BotConfig,
        *,
        builder: Callable[[bool], tuple[Any, Any]],
        guards_factory: Callable[[], Any],
        log_handler: MemoryLogHandler | None = None,
        clock: Callable[[], float] = time.time,
        join_timeout: float = 15.0,
        orders_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
        orders_interval: float = 10.0,
        wallet_fetcher: Callable[[], dict[str, Any]] | None = None,
        wallet_interval: float = 5.0,
        symbols_fetcher: Callable[[], list[str]] | None = None,
        contracts_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
        contracts_interval: float = 60.0,
    ) -> None:
        self.config = config
        self._builder = builder
        self._guards_factory = guards_factory
        self.log_handler = log_handler
        self._clock = clock
        self._join_timeout = join_timeout
        # A stop that squares off waits for the exchange to settle each close and
        # retries with backoff, so it needs a longer window than a plain stop.
        # Bounded: the loop's own close attempts are capped, never endless.
        self._square_off_join_timeout = max(float(join_timeout), 60.0)

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._orchestrator: Orchestrator | None = None
        self.started_at: float | None = None
        self.started_live = False
        self.last_error: str | None = None
        self.last_start_error: str | None = None
        self.start_count = 0
        # remembered so an edit made while stopped can still be tick-checked
        self.last_known_price: float | None = None
        self.tick_size: float | None = None

        # Orders as the EXCHANGE recorded them.  A MARKET order fills at once,
        # so it never appears in "open orders" — which makes a working bot look
        # idle.  Reading the order history makes the fills visible instead.
        self._orders_fetcher = orders_fetcher
        self._orders_interval = max(2.0, float(orders_interval))
        self._recent_orders: list[dict[str, Any]] = []
        self._orders_error: str | None = None
        self._orders_thread: threading.Thread | None = None
        self._orders_stop = threading.Event()
        self._orders_lock = threading.Lock()

        # Wallet snapshot as the EXCHANGE reports it, cached by a background poll
        # so a read of /api/state never blocks on a network call.
        self._wallet_fetcher = wallet_fetcher
        self._wallet_interval = max(2.0, float(wallet_interval))
        self._wallet: dict[str, Any] | None = None
        self._wallet_error: str | None = None
        self._wallet_thread: threading.Thread | None = None
        self._wallet_stop = threading.Event()
        self._wallet_lock = threading.Lock()

        # Listed contracts for the pair dropdown.  Populated from the exchange
        # (best-effort, never blocking the bot loop); used to validate a symbol
        # edit when it is available.
        self._symbols_fetcher = symbols_fetcher
        # None = never fetched yet; [] = fetched, exchange listed nothing.  The
        # distinction matters: an empty result is a real answer, not a signal
        # to re-fetch on every edit.
        self._available_symbols: list[str] | None = None
        self._symbols_error: str | None = None

        # The contract list the trading-pair picker shows: symbol, display name,
        # max leverage, last price and 24h change — the same facts the exchange's
        # own contract list puts on screen, so a pair is chosen by looking at it
        # rather than by remembering a ticker name.  Refreshed slowly in the
        # background: the picker must never cost the bot's price-feed budget.
        self._contracts_fetcher = contracts_fetcher
        self._contracts_interval = max(15.0, float(contracts_interval))
        self._contracts: list[dict[str, Any]] = []
        self._contracts_at: float | None = None
        self._contracts_error: str | None = None
        self._contracts_thread: threading.Thread | None = None
        self._contracts_stop = threading.Event()
        self._contracts_lock = threading.Lock()

        # The operator's saved settings must come back after a RESTART of the
        # dashboard process, not only on the next Start: otherwise the page
        # shows the .env defaults and the next edit would quietly overwrite the
        # preferences with those defaults.
        self.restore_saved_settings()

    # ---------------------------------------------------------------- restore
    def restore_saved_settings(self) -> dict[str, Any]:
        """Re-apply every setting the operator saved, from the state file.

        Called once when the service is built (so a restarted dashboard serves
        the user's own values) and again on every start.  Each block is
        re-validated first — a corrupt or out-of-range state file must never
        write junk onto the live config — and a bad block is skipped with a
        warning while the others still apply.
        """
        restored: dict[str, Any] = {}
        try:
            state = StateStore(self.config.state_file).load()
        except Exception as exc:  # noqa: BLE001 - a broken state file is not fatal
            LOGGER.warning("could not read the saved settings: %s", exc)
            return restored

        if state.order_params:
            try:
                apply_to_config(self.config, validate_order_updates(state.order_params))
                restored["order_settings"] = order_settings_view(self.config)
            except (ValueError, TypeError) as exc:
                LOGGER.warning("saved order settings are unusable (%s) — keeping env defaults", exc)

        if state.ladder_params:
            try:
                apply_ladder_to_config(
                    self.config, validate_ladder_updates(state.ladder_params)
                )
                restored["ladder_settings"] = ladder_settings_view(self.config)
            except (ValueError, TypeError) as exc:
                LOGGER.warning("saved ladder settings are unusable (%s) — keeping env defaults", exc)

        if state.symbol_params:
            try:
                apply_symbol_to_config(
                    self.config, validate_symbol_updates(state.symbol_params)
                )
                restored["symbol_settings"] = symbol_settings_view(self.config)
            except (ValueError, TypeError) as exc:
                LOGGER.warning("saved symbol is unusable (%s) — keeping env default", exc)

        if state.api_params:
            try:
                apply_api_to_config(
                    self.config, validate_api_updates(state.api_params)
                )
                restored["api_settings"] = api_settings_view(self.config)
            except (ValueError, TypeError) as exc:
                LOGGER.warning(
                    "saved API credentials are unusable (%s) — keeping env defaults", exc
                )

        if state.round_params:
            try:
                apply_round_to_config(
                    self.config, validate_round_updates(state.round_params)
                )
                restored["round_settings"] = round_settings_view(self.config)
            except (ValueError, TypeError) as exc:
                LOGGER.warning("saved auto-round settings are unusable (%s) — keeping env defaults", exc)

        if state.engine_params:
            try:
                self.config.engine = apply_tunables(
                    self.config.engine, state.engine_params
                )
                restored["params"] = params_dict(self.config.engine)
            except (ValueError, TypeError) as exc:
                LOGGER.warning("saved strategy inputs are unusable (%s) — keeping env defaults", exc)

        if restored:
            LOGGER.info(
                "restored the saved settings after a restart: %s",
                ", ".join(sorted(restored)),
            )
        return restored

    # ------------------------------------------------------------- lifecycle
    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def orchestrator(self) -> Orchestrator | None:
        return self._orchestrator

    def start(self, *, live: bool | None = None) -> dict[str, Any]:
        """Start the bot loop in a background thread."""
        want_live = self.config.live if live is None else bool(live)
        if not self.config.api_key or not self.config.api_secret:
            self.last_start_error = (
                "API credentials are not configured — use the Config button in "
                "the dashboard first"
            )
            return {"ok": False, "message": self.last_start_error}
        with self._lock:
            if self.running:
                return {"ok": False, "message": "the bot is already running"}
            self.last_error = None
            self.last_start_error = None
            # a saved order-setting edit wins over the environment defaults, but
            # only after re-validation — a corrupt/out-of-range state file must
            # never write junk onto the live config
            saved_order = StateStore(self.config.state_file).load().order_params
            if saved_order:
                try:
                    apply_to_config(self.config, validate_order_updates(saved_order))
                except (ValueError, TypeError):
                    LOGGER.warning(
                        "saved order settings are unusable — keeping env defaults"
                    )
            saved_ladder = StateStore(self.config.state_file).load().ladder_params
            if saved_ladder:
                try:
                    apply_ladder_to_config(
                        self.config, validate_ladder_updates(saved_ladder)
                    )
                except (ValueError, TypeError):
                    LOGGER.warning(
                        "saved ladder settings are unusable — keeping env defaults"
                    )
            saved_symbol = StateStore(self.config.state_file).load().symbol_params
            if saved_symbol:
                try:
                    apply_symbol_to_config(
                        self.config, validate_symbol_updates(saved_symbol)
                    )
                except (ValueError, TypeError):
                    LOGGER.warning(
                        "saved symbol is unusable — keeping env default"
                    )
            saved_api = StateStore(self.config.state_file).load().api_params
            if saved_api:
                try:
                    apply_api_to_config(
                        self.config, validate_api_updates(saved_api)
                    )
                except (ValueError, TypeError):
                    LOGGER.warning(
                        "saved API credentials are unusable — keeping env defaults"
                    )
            saved_round = StateStore(self.config.state_file).load().round_params
            if saved_round:
                try:
                    apply_round_to_config(
                        self.config, validate_round_updates(saved_round)
                    )
                except (ValueError, TypeError):
                    LOGGER.warning(
                        "saved auto-round settings are unusable — keeping env defaults"
                    )
            try:
                client, broker = self._builder(want_live)
                if self.config.feed_transport == "websocket":
                    feed = SocketPriceFeed(self.config.symbol, clock=self._clock)
                    feed.start()
                else:
                    feed = PriceFeed(client, self.config.symbol, clock=self._clock)
                orchestrator = Orchestrator(
                    self.config,
                    client=client,
                    broker=broker,
                    feed=feed,
                    guards=self._guards_factory(),
                    clock=self._clock,
                    live=want_live,
                )
            except Exception as exc:  # noqa: BLE001 - reported to the dashboard
                self.last_start_error = f"{type(exc).__name__}: {exc}"
                LOGGER.error("could not start the bot: %s", exc)
                return {"ok": False, "message": self.last_start_error}

            self._orchestrator = orchestrator
            self.started_at = self._clock()
            self.started_live = want_live
            self.start_count += 1
            thread = threading.Thread(
                target=self._run_loop,
                args=(orchestrator,),
                name="sharkbot-loop",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        mode = "LIVE" if want_live else "PAPER"
        LOGGER.info("bot started in %s mode from the dashboard", mode)
        return {"ok": True, "message": f"started in {mode} mode"}

    def _run_loop(self, orchestrator: Orchestrator) -> None:
        try:
            orchestrator.run()
        except Exception as exc:  # noqa: BLE001 - a crash must be visible, not silent
            self.last_error = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("the bot loop stopped with an error")
        finally:
            LOGGER.info("bot loop finished")

    def stop(self, *, square_off: bool = False) -> dict[str, Any]:
        """Stop the bot.  With ``square_off=True`` every position is closed FIRST.

        The dashboard's Stop button asks for that flow: the loop squares off
        every open position on its own thread, and only then unwinds.  The
        default (no square-off) is the old behaviour and is what the idle
        cleanup paths use, so nothing else silently changes.
        """
        orchestrator = self._orchestrator
        thread = self._thread
        if orchestrator is None or thread is None:
            return {"ok": True, "message": "the bot is not running"}
        if not thread.is_alive():
            return {"ok": True, "message": "the bot is not running"}
        orchestrator.request_stop(square_off=square_off)
        # a square-off waits for the exchange to settle the book and retries with
        # backoff, so give it its own, longer window — otherwise a healthy close
        # would be reported as "the loop is still finishing"
        thread.join(self._square_off_join_timeout if square_off else self._join_timeout)
        if thread.is_alive():
            LOGGER.error("the bot did not stop within %.0fs", self._join_timeout)
            return {
                "ok": False,
                "message": (
                    f"stop requested, but the loop is still finishing after "
                    f"{self._join_timeout:.0f}s — check the log"
                ),
            }
        LOGGER.info("bot stopped from the dashboard")
        outcome = None
        if square_off:
            try:
                outcome = orchestrator.describe().get("stop_square_off")
            except Exception as exc:  # noqa: BLE001 - the report is best-effort
                LOGGER.warning("could not read the stop square-off result: %s", exc)
        if outcome:
            return {"ok": True, "message": f"stopped — {outcome}", "square_off": outcome}
        return {"ok": True, "message": "stopped"}

    def square_off(self) -> dict[str, Any]:
        """Square off the open position."""
        orchestrator = self._orchestrator
        if self.running and orchestrator is not None:
            orchestrator.request_square_off()
            return {
                "ok": True,
                "queued": True,
                "message": "square-off queued — it runs on the next price tick",
            }
        # Not running: no loop thread exists, so it is safe to act directly.
        try:
            _client, broker = self._builder(self.started_live or self.config.live)
            position = broker.open_position()
            if position is None:
                return {"ok": True, "message": "already flat — nothing to close"}
            settled = broker.close("manual square-off from the dashboard")
        except Exception as exc:  # noqa: BLE001 - reported to the dashboard
            LOGGER.error("square-off failed: %s", exc)
            return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        return {
            "ok": bool(settled),
            "message": "position closed" if settled else "close did not settle",
        }

    def reset_pnl(self) -> dict[str, Any]:
        """Zero the realised PnL, trade count and ladder rung — PAPER mode only."""
        orchestrator = self._orchestrator
        live = (
            orchestrator.live
            if orchestrator is not None
            else (self.started_live or self.config.live)
        )
        if live:
            return {"ok": False, "message": "reset is only available in PAPER mode"}
        store = StateStore(self.config.state_file)
        state = store.load()
        state.realised_pnl = 0.0
        state.ladders_rung = None
        try:
            store.save(state)
        except OSError as exc:
            return {"ok": False, "message": f"could not save the P&L reset: {exc}"}
        if orchestrator is not None:
            orchestrator.realised_pnl = 0.0
            orchestrator.trades = 0
            orchestrator.state.realised_pnl = 0.0
            orchestrator.state.ladders_rung = None
            orchestrator.guards.ladder.rung = None
            orchestrator.log("P&L reset in PAPER mode")
        LOGGER.info("P&L reset in PAPER mode")
        return {"ok": True, "message": "P&L reset to 0"}

    def update_params(self, updates: object) -> dict[str, Any]:
        """Change the breakout / trailing inputs, live or for the next start."""
        orchestrator = self._orchestrator
        if orchestrator is not None:
            try:
                applied = orchestrator.update_params(updates)
            except (ValueError, TypeError) as exc:
                return {"ok": False, "message": str(exc)}
            return {
                "ok": True,
                "message": "applied — the live line uses them from the next tick",
                "params": applied,
            }

        # Never started: validate, then persist so the next start picks them up.
        try:
            params = apply_tunables(
                self.config.engine,
                updates,
                price=self.last_known_price,
                tick=self.tick_size,
            )
        except (ValueError, TypeError) as exc:
            return {"ok": False, "message": str(exc)}

        store = StateStore(self.config.state_file)
        state = store.load()
        state.engine_params = params_dict(params)
        try:
            store.save(state)
        except OSError as exc:
            return {"ok": False, "message": f"could not save the inputs: {exc}"}
        self.config.engine = params
        LOGGER.info("strategy inputs saved for the next start: %s", params_dict(params))
        return {
            "ok": True,
            "message": "saved — the next start uses them",
            "params": params_dict(params),
        }

    def update_order_settings(self, updates: object) -> dict[str, Any]:
        """Validate, apply to config/broker and persist order-level settings."""
        try:
            values = validate_order_updates(updates)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "message": str(exc)}

        apply_to_config(self.config, values)

        note = None
        orchestrator = self._orchestrator
        if self.running and orchestrator is not None:
            broker = orchestrator.broker
            if hasattr(broker, "margin_per_trade"):
                broker.leverage = values["leverage"]
                broker.margin_mode = values["margin_mode"]
                broker.margin_per_trade = values["margin_per_trade_inr"]
                broker.fixed_quantity = values["fixed_quantity"]
            try:
                result = broker.ensure_preferences()
                if isinstance(result, dict) and result.get("skipped"):
                    note = "leverage/margin mode may apply once no position is open"
            except Exception as exc:  # noqa: BLE001 - defer, never crash the dashboard
                note = f"leverage/margin mode update deferred ({exc})"

        store = StateStore(self.config.state_file)
        state = store.load()
        state.order_params = values
        try:
            store.save(state)
        except OSError as exc:
            return {"ok": False, "message": f"could not save the order settings: {exc}"}
        LOGGER.info("order settings updated: %s", values)
        message = "applied — the next order uses them"
        if note:
            message += f"; {note}"
        return {"ok": True, "message": message, "order_settings": values}

    def update_ladder_settings(self, updates: object) -> dict[str, Any]:
        """Validate, apply to config/live ladder and persist ladder settings."""
        try:
            values = validate_ladder_updates(updates)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "message": str(exc)}

        apply_ladder_to_config(self.config, values)

        # a live round may only be capped by a fresh ladder: nudge the guard too
        orchestrator = self._orchestrator
        if self.running and orchestrator is not None:
            guards = getattr(orchestrator, "guards", None)
            ladder = getattr(guards, "ladder", None)
            if ladder is not None:
                ladder.enabled = values["enabled"]
                ladder.step = values["step"]
                ladder.max_gap_enabled = values["max_gap_enabled"]
                ladder.max_gap = values["max_gap"]
                ladder.seed_ticks = values["seed_ticks"]

        store = StateStore(self.config.state_file)
        state = store.load()
        state.ladder_params = values
        try:
            store.save(state)
        except OSError as exc:
            return {"ok": False, "message": f"could not save the ladder settings: {exc}"}
        LOGGER.info("ladder settings updated: %s", values)
        return {
            "ok": True,
            "message": "applied — the ladder uses them from the next rung",
            "ladder_settings": values,
        }

    def update_round_settings(self, updates: object) -> dict[str, Any]:
        """Validate, apply to config/live rounds and persist auto-round settings.

        The running guard is updated in place, so switching auto rounds on (or
        changing a limit) takes effect from the next price tick — no restart.
        """
        try:
            values = validate_round_updates(updates)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "message": str(exc)}

        apply_round_to_config(self.config, values)

        orchestrator = self._orchestrator
        if self.running and orchestrator is not None:
            rounds = getattr(getattr(orchestrator, "guards", None), "rounds", None)
            if rounds is not None:
                was_enabled = rounds.enabled
                was_start_at = rounds.start_at
                rounds.enabled = values["enabled"]
                rounds.mode = values["mode"]
                rounds.seconds = values["seconds"]
                rounds.profit = values["profit"]
                rounds.pause_seconds = values["pause_seconds"]
                rounds.start_at = values.get("start_at") or ""
                if not values["enabled"]:
                    # switching it off must leave the loop trading normally, not
                    # stuck inside a rest that no longer has an owner
                    rounds.started_at = None
                    rounds.resting_until = None
                elif not was_enabled or rounds.start_at != was_start_at:
                    # re-armed, or the start time was edited: the schedule must
                    # be able to gate again on a fresh line
                    rounds.rearm_schedule()

        store = StateStore(self.config.state_file)
        state = store.load()
        state.round_params = values
        try:
            store.save(state)
        except OSError as exc:
            return {"ok": False, "message": f"could not save the auto-round settings: {exc}"}
        LOGGER.info("auto-round settings updated: %s", values)
        return {
            "ok": True,
            "message": (
                "applied — auto rounds use them from the next tick"
                if self.running
                else "saved — auto rounds use them from the next start"
            ),
            "round_settings": values,
        }

    def update_symbol_settings(
        self, updates: object, *, from_import: bool = False
    ) -> dict[str, Any]:
        """Validate + persist the traded pair; it binds at the next start.

        An imported settings file always carries the pair it was exported with,
        so ``from_import=True`` saves it for the next start even while the bot
        is running — refusing there would fail the whole import over one block
        that is simply queued for later.  The running bot keeps trading its
        CURRENT pair: only the saved value changes, so the dashboard never
        claims a pair the live loop is not actually using.
        """
        if self.running and not from_import:
            return {
                "ok": False,
                "message": (
                    "stop the bot first — the symbol binds when the bot starts"
                ),
            }
        with self._lock:
            cache_missing = self._available_symbols is None
        if cache_missing:
            if self._contracts_fetcher is not None:
                self.refresh_contracts()
            elif self._symbols_fetcher is not None:
                self.refresh_symbols()
        with self._lock:
            cached = self._available_symbols
            known = list(cached) if cached is not None else None
        try:
            values = validate_symbol_updates(updates, known=known)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "message": str(exc)}

        store = StateStore(self.config.state_file)
        state = store.load()
        previous_symbol = state.symbol_params
        state.symbol_params = values
        try:
            store.save(state)
        except OSError as exc:
            state.symbol_params = previous_symbol
            return {"ok": False, "message": f"could not save the symbol: {exc}"}

        if self.running:
            # the live loop, its feed and its broker were all built around the
            # current pair, so only the SAVED value changes here
            LOGGER.info(
                "trading pair saved as %s — it applies from the next start "
                "(the running bot keeps %s)",
                values["symbol"],
                self.config.symbol,
            )
            return {
                "ok": True,
                "message": (
                    f"saved — the next start trades {values['symbol']} "
                    f"(the bot keeps {self.config.symbol} until it is restarted)"
                ),
                "symbol_settings": values,
                "pending": True,
            }

        apply_symbol_to_config(self.config, values)

        LOGGER.info("trading pair set to %s (next start)", values["symbol"])
        return {
            "ok": True,
            "message": f"saved — the next start trades {values['symbol']}",
            "symbol_settings": values,
        }

    def update_api_settings(self, updates: object) -> dict[str, Any]:
        """Validate, apply to config and persist exchange API credentials.

        A partial edit: blank/absent fields keep the current value, so saving a
        new key never forces re-typing the secret.  The credentials bind when
        the client is built (a start), so this is saved for the next start; the
        live config is updated so a stop → start uses it at once.
        """
        try:
            values = validate_api_updates(updates)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "message": str(exc)}

        apply_api_to_config(self.config, values)

        store = StateStore(self.config.state_file)
        state = store.load()
        saved = dict(state.api_params or {})
        saved.update(values)
        state.api_params = saved
        try:
            store.save(state)
        except OSError as exc:
            return {
                "ok": False,
                "message": f"could not save the API credentials: {exc}",
            }
        LOGGER.info("API credentials saved (next start)")
        return {
            "ok": True,
            "message": "saved — the next start uses these credentials",
            "api_settings": api_settings_view(self.config),
        }

    def clear_api_settings(self) -> dict[str, Any]:
        """Remove the saved API credentials.

        The bot then refuses to start until new credentials are added via the
        Config button.  Nothing is logged; the secrets are simply dropped.
        """
        store = StateStore(self.config.state_file)
        state = store.load()
        state.api_params = None
        try:
            store.save(state)
        except OSError as exc:
            return {
                "ok": False,
                "message": f"could not clear the API credentials: {exc}",
            }
        self.config.api_key = ""
        self.config.api_secret = ""
        LOGGER.info("API credentials cleared")
        return {
            "ok": True,
            "message": (
                "credentials cleared — the bot will refuse to start until new "
                "ones are added via Config"
            ),
            "api_settings": api_settings_view(self.config),
        }

    def refresh_symbols(self) -> None:
        """Refresh the listed-pair cache.  Never raises, never blocks the loop."""
        if self._symbols_fetcher is None:
            return
        try:
            names = self._symbols_fetcher()
        except Exception as exc:  # noqa: BLE001 - reported on the dashboard
            with self._lock:
                self._symbols_error = f"{type(exc).__name__}: {exc}"
            return
        cleaned = sorted(
            {
                str(name).upper()
                for name in (names or [])
                if isinstance(name, str) and name.strip()
            }
        )
        with self._lock:
            self._available_symbols = cleaned
            self._symbols_error = None

    # --------------------------------------------------------- contracts list
    def start_contracts_refresh(self) -> None:
        """Begin refreshing the contract list in the background."""
        if self._contracts_fetcher is None or self._contracts_thread is not None:
            return
        thread = threading.Thread(
            target=self._contracts_loop, name="sharkbot-contracts", daemon=True
        )
        self._contracts_thread = thread
        thread.start()

    def stop_contracts_refresh(self) -> None:
        self._contracts_stop.set()

    def _contracts_loop(self) -> None:
        self.refresh_contracts()
        while not self._contracts_stop.wait(self._contracts_interval):
            self.refresh_contracts()

    def refresh_contracts(self) -> list[dict[str, Any]]:
        """Read the listed contracts with their live numbers.  Never raises."""
        fetcher = self._contracts_fetcher
        if fetcher is None:
            return []
        try:
            rows = fetcher()
        except Exception as exc:  # noqa: BLE001 - reported on the dashboard
            with self._contracts_lock:
                self._contracts_error = f"{type(exc).__name__}: {exc}"
            return []

        cleaned: list[dict[str, Any]] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            try:
                normalised = self._normalise_contract(row)
            except Exception:  # noqa: BLE001 - one odd row must not blank the list
                continue
            if normalised is not None:
                cleaned.append(normalised)
        cleaned.sort(key=lambda item: item["symbol"])

        with self._contracts_lock:
            self._contracts = cleaned
            self._contracts_at = self._clock()
            self._contracts_error = None
        # the pair picker and the symbol validator must never disagree about
        # which contracts exist, so one fetch feeds both
        if cleaned:
            with self._lock:
                self._available_symbols = [row["symbol"] for row in cleaned]
                self._symbols_error = None
        return cleaned

    @staticmethod
    def _normalise_contract(row: dict[str, Any]) -> dict[str, Any] | None:
        """One picker row; ``None`` when the record names no contract."""

        def text(*keys: str) -> str | None:
            for key in keys:
                value = row.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return None

        def number(*keys: str) -> float | None:
            for key in keys:
                value = row.get(key)
                if value is None or isinstance(value, bool):
                    continue
                try:
                    parsed = float(value)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(parsed):
                    return parsed
            return None

        symbol = text("symbol", "contractPair", "name")
        if symbol is None:
            return None
        symbol = symbol.upper()
        # ``name`` is the TICKER on the real payload ("BTCINR"), while
        # ``contractName`` is the display name ("Bitcoin"); a name that differs
        # from the ticker is therefore a display name, not a symbol.
        display = text("contractName", "nameLong", "displayName")
        if display is None:
            candidate = text("name")
            if candidate is not None and candidate.upper() != symbol:
                display = candidate
        return {
            "symbol": symbol,
            "name": display or symbol,
            "leverage": number("max_leverage", "maxLeverage", "leverage"),
            "last_price": number("last_price", "lastPrice", "price", "c"),
            "change_pct": number("change_pct", "priceChangePercent", "P"),
        }

    # ------------------------------------------------- import / export
    def export_settings(self) -> dict[str, Any]:
        """A complete, self-contained snapshot of every editable setting."""
        snap = self.snapshot()
        return {
            "version": 1,
            "exported_at": self._clock(),
            "settings": {
                "params": snap["params"],
                "order_settings": snap["order_settings"],
                "ladder_settings": snap["ladder_settings"],
                "round_settings": snap["round_settings"],
                "symbol_settings": snap["symbol_settings"],
            },
        }

    def import_settings(self, payload: object) -> dict[str, Any]:
        """Apply a previously exported settings object.

        Accepts either the full export document (with a ``settings`` block) or a
        bare ``{"params": ..., "order_settings": ..., "ladder_settings": ...}``
        object. Each present block is validated and applied through the normal
        update paths, so a live bot picks it up on the next tick and a stopped
        one has it saved for the next start. Stops at the first bad block.
        """
        if not isinstance(payload, dict):
            return {"ok": False, "message": "expected an object of settings"}
        source = (
            payload.get("settings")
            if isinstance(payload.get("settings"), dict)
            else payload
        )

        applied: dict[str, Any] = {}
        for key, applier in (
            ("params", self.update_params),
            ("order_settings", self.update_order_settings),
            ("ladder_settings", self.update_ladder_settings),
            ("round_settings", self.update_round_settings),
            ("symbol_settings", self.update_symbol_settings),
        ):
            if key not in source:
                continue
            # the file's pair is SAVED for the next start, never a reason to
            # reject the whole import while the bot is running
            if key == "symbol_settings":
                result = self.update_symbol_settings(
                    source[key], from_import=True
                )
            else:
                result = applier(source[key])
            if not result.get("ok"):
                label = "strategy inputs" if key == "params" else key.replace("_", " ")
                return {
                    "ok": False,
                    "message": f"{label}: {result.get('message')}",
                }
            applied[key] = result.get(key)
        if not applied:
            return {"ok": False, "message": "no settings were found to import"}
        return {"ok": True, "message": "settings imported", **applied}

    # ------------------------------------------------------------- orders
    def start_orders_refresh(self) -> None:
        """Begin polling the exchange's order history in the background."""
        if self._orders_fetcher is None or self._orders_thread is not None:
            return
        thread = threading.Thread(
            target=self._orders_loop, name="sharkbot-orders", daemon=True
        )
        self._orders_thread = thread
        thread.start()

    def stop_orders_refresh(self) -> None:
        self._orders_stop.set()

    def start_wallet_refresh(self) -> None:
        """Begin polling the exchange's wallet snapshot in the background."""
        if self._wallet_fetcher is None or self._wallet_thread is not None:
            return
        thread = threading.Thread(
            target=self._wallet_loop, name="sharkbot-wallet", daemon=True
        )
        self._wallet_thread = thread
        thread.start()

    def stop_wallet_refresh(self) -> None:
        self._wallet_stop.set()

    def _wallet_loop(self) -> None:
        self._refresh_wallet()
        while not self._wallet_stop.wait(self._wallet_interval):
            self._refresh_wallet()

    def _refresh_wallet(self) -> None:
        """Read-only wallet poll. Never raises, never blocks the bot loop."""
        if self._wallet_fetcher is None:
            return
        try:
            wallet = self._wallet_fetcher()
        except Exception as exc:  # noqa: BLE001 - reported on the dashboard
            with self._wallet_lock:
                self._wallet_error = f"{type(exc).__name__}: {exc}"
            return
        with self._wallet_lock:
            self._wallet = wallet
            self._wallet_error = None

    def _orders_loop(self) -> None:
        self._refresh_orders()
        while not self._orders_stop.wait(self._orders_interval):
            self._refresh_orders()

    def _refresh_orders(self) -> None:
        """Read-only history poll.  Never raises, never blocks the bot loop."""
        if self._orders_fetcher is None:
            return
        try:
            rows = self._orders_fetcher()
        except Exception as exc:  # noqa: BLE001 - reported on the dashboard
            with self._orders_lock:
                self._orders_error = f"{type(exc).__name__}: {exc}"
            return
        normalised: list[dict[str, Any]] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            try:
                normalised.append(self._normalise_order(row))
            except Exception:  # noqa: BLE001 - one odd row must not blank the table
                continue
        with self._orders_lock:
            self._recent_orders = normalised
            self._orders_error = None

    @staticmethod
    def _normalise_order(row: dict[str, Any]) -> dict[str, Any]:
        """Trim an order-history record to what the dashboard shows."""

        def text(key: str) -> str | None:
            value = row.get(key)
            return None if value is None else str(value)

        stamp = text("updatedAt") or text("createdAt") or ""
        return {
            "time": stamp[:19].replace("T", " "),
            "symbol": text("symbol"),
            "side": text("side"),
            "type": text("type"),
            "status": text("status"),
            "quantity": text("executedQty"),
            "avg_price": text("avgPrice"),
            "leverage": text("leverage"),
            "reduce_only": bool(row.get("reduceOnly")),
            # "API" means the bot sent it; "WEB" means a manual trade in the
            # browser.  Counting both together would credit the bot with orders
            # the operator placed by hand.
            "device_type": text("deviceType"),
            "by_bot": text("deviceType") == "API",
        }

    # ---------------------------------------------------------------- views
    def snapshot(self, *, log_limit: int = 80) -> dict[str, Any]:
        orchestrator = self._orchestrator
        payload: dict[str, Any] = {
            "server_time": self._clock(),
            "version": __version__,
            "running": self.running,
            "config": {
                "symbol": self.config.symbol,
                "margin_asset": self.config.margin_asset,
                "leverage": self.config.leverage,
                "margin_mode": self.config.margin_mode,
                "margin_per_trade": self.config.margin_per_trade_inr,
                "api_base": self.config.api_base,
            },
            "order_settings": order_settings_view(self.config),
            "api_settings": api_settings_view(self.config),
            "ladder_settings": ladder_settings_view(self.config),
            "round_settings": round_settings_view(self.config),
            "symbol_settings": symbol_settings_view(self.config),
            "service": {
                "started_at": self.started_at,
                "started_live": self.started_live,
                "start_count": self.start_count,
                "last_error": self.last_error,
                "last_start_error": self.last_start_error,
                "uptime_s": (
                    None
                    if self.started_at is None
                    else round(self._clock() - self.started_at, 1)
                ),
            },
            "log": self.log_handler.entries(log_limit) if self.log_handler else [],
        }
        if orchestrator is not None:
            payload["bot"] = orchestrator.snapshot()
            if payload["bot"].get("price") is not None:
                self.last_known_price = payload["bot"]["price"]
            if payload["bot"].get("tick_size") is not None:
                self.tick_size = payload["bot"]["tick_size"]
        else:
            payload["bot"] = None
        payload["tunables"] = tunables_view()
        payload["params"] = (
            payload["bot"]["params"]
            if payload["bot"] is not None
            else params_dict(self.config.engine)
        )
        with self._orders_lock:
            payload["recent_orders"] = list(self._recent_orders)
            payload["orders_error"] = self._orders_error
        with self._wallet_lock:
            payload["wallet"] = self._wallet
            payload["wallet_error"] = self._wallet_error
        with self._lock:
            payload["available_symbols"] = list(self._available_symbols or [])
            payload["symbols_error"] = self._symbols_error
        with self._contracts_lock:
            payload["available_contracts"] = [dict(row) for row in self._contracts]
            payload["contracts_at"] = self._contracts_at
            payload["contracts_error"] = self._contracts_error
        return payload
