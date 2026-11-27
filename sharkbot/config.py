"""Configuration for the Shark Exchange SOL/INR Index Cross bot.

Every value can be overridden from the environment (``.env`` is loaded when
present).  Defaults come from two places and nowhere else:

* the Index Cross playbook in ``copy stetegy/index-cross-bot-skill.md``
* the shipped calibration export
  ``copy stetegy/qwantonomous-index-cross-NIFTY-2026-11-25T11-52-38.073331.json``
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .engine import EngineParams, SideMode

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_API_BASE = "https://api.sharkexchange.in"


class ConfigError(RuntimeError):
    """Raised when the configuration cannot produce a safe trading setup."""


def _load_dotenv(path: Path) -> dict[str, str]:
    """Read ``KEY=value`` pairs; real environment variables always win."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def _as_float(env: dict[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number, got {raw!r}") from exc


def _as_int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(float(raw))
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc


def _as_bool(env: dict[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass
class BotConfig:
    # --- exchange -----------------------------------------------------
    api_key: str
    api_secret: str
    api_base: str = DEFAULT_API_BASE
    symbol: str = "XAUINR"
    margin_asset: str = "INR"

    # --- leverage / sizing (the "20x margin" requirement) -------------
    leverage: int = 20
    margin_mode: str = "ISOLATED"
    margin_per_trade_inr: float = 100.0
    fixed_quantity: float | None = None

    # --- exchange message shape (verified against the live API) -------
    device_type: str = "WEB"
    user_category: str = "EXTERNAL"

    # --- feed / timing ------------------------------------------------
    poll_interval_s: float = 0.5
    feed_gap_s: float = 3.0
    feed_giveup_s: float = 15.0
    price_freeze_s: float = 60.0
    request_timeout_s: float = 15.0
    feed_transport: str = "websocket"  # "websocket" | "rest"
    feed_url: str = "https://fawss.sharkexchange.in/"

    # --- strategy -----------------------------------------------------
    # The Index Cross playbook was written for an index with fractional
    # precision.  SOLINR quotes with pricePrecision=0, so its price moves in
    # whole 1 INR steps: at ~6635 one step is 0.0151%, which makes the playbook's
    # 0.005% breakout band WIDER THAN NOTHING but still inside a single step —
    # the two entry lines land between two tradeable prices and no breakout can
    # ever be observed.  These defaults are therefore the smallest 3-tick band,
    # with the entry zone sized to contain a real post-breakout price.
    # ``sharkbot.tunables.feasibility_problems`` re-checks this every tick.
    engine: EngineParams = field(
        default_factory=lambda: EngineParams(offset_pct=0.05, entry_zone_pct=0.1)
    )

    # --- guards -------------------------------------------------------
    adverse_stop_enabled: bool = False
    adverse_stop_pct: float = 10.0
    ladder_enabled: bool = True
    ladder_step: float = 200.0
    ladder_max_gap_enabled: bool = True
    ladder_max_gap: float = 400.0
    ladder_seed_ticks: int = 3

    # --- auto rounds (periodic start / stop) --------------------------
    # One round = one trading stretch.  It ends when the time limit or the
    # profit target is reached (mode "either" = whichever comes first), the
    # book is squared off, the bot rests, and the next round starts with a
    # fresh Base Line.
    rounds_enabled: bool = False
    round_limit_mode: str = "either"  # "either" | "time" | "profit"
    round_seconds: float = 0.0
    round_profit_inr: float = 0.0
    round_pause_seconds: float = 0.0
    round_start_at: str = ""  # "HH:MM" the FIRST round waits for; "" = now

    # --- operating mode ----------------------------------------------
    live: bool = False
    trading_window: tuple[str, str] | None = None  # e.g. ("09:15:00", "15:30:00")
    state_file: Path = PROJECT_ROOT / "state" / "bot-state.json"
    log_file: Path = PROJECT_ROOT / "state" / "bot.log"

    def validate(self, *, require_credentials: bool = True) -> None:
        if require_credentials and (not self.api_key or not self.api_secret):
            raise ConfigError(
                "API credentials are not configured — open the dashboard, use the "
                "Config button to add your Shark Exchange API key and secret"
            )
        if self.leverage < 1 or self.leverage > 100:
            raise ConfigError(f"leverage must be between 1 and 100, got {self.leverage}")
        if self.margin_mode.upper() not in {"ISOLATED", "CROSS"}:
            raise ConfigError(
                f"margin_mode must be ISOLATED or CROSS, got {self.margin_mode!r}"
            )
        if self.margin_per_trade_inr <= 0 and self.fixed_quantity is None:
            raise ConfigError(
                "set either MARGIN_PER_TRADE_INR (> 0) or FIXED_QUANTITY"
            )
        if self.poll_interval_s < 0.5:
            raise ConfigError(
                "POLL_INTERVAL_S below 0.5 s would break the 60 requests/minute "
                "public endpoint limit"
            )
        if self.feed_transport not in {"websocket", "rest"}:
            raise ConfigError(
                f"FEED_TRANSPORT must be websocket or rest, got {self.feed_transport!r}"
            )
        if self.feed_gap_s <= 0 or self.feed_giveup_s <= 0:
            raise ConfigError("feed gap / give-up windows must be > 0")
        if self.ladder_enabled and self.ladder_step <= 0:
            raise ConfigError("LADDER_STEP must be > 0 when the ladder is enabled")
        mode = str(self.round_limit_mode).lower()
        if mode not in {"either", "time", "profit"}:
            raise ConfigError(
                f"AUTO_ROUNDS_MODE must be either/time/profit, got {self.round_limit_mode!r}"
            )
        if self.rounds_enabled:
            if mode == "time" and self.round_seconds <= 0:
                raise ConfigError("AUTO_ROUNDS_SECONDS must be > 0 for a time-limited round")
            if mode == "profit" and self.round_profit_inr <= 0:
                raise ConfigError(
                    "AUTO_ROUNDS_PROFIT_INR must be > 0 for a profit-limited round"
                )
            if mode == "either" and self.round_seconds <= 0 and self.round_profit_inr <= 0:
                raise ConfigError(
                    "set AUTO_ROUNDS_SECONDS and/or AUTO_ROUNDS_PROFIT_INR when auto "
                    "rounds are on"
                )
        self.engine.validate()
        if self.trading_window is not None:
            start, end = self.trading_window
            if not (_valid_clock(start) and _valid_clock(end)):
                raise ConfigError(
                    f"TRADING_WINDOW must look like 09:15:00-15:30:00, got "
                    f"{start}-{end}"
                )


def _valid_clock(text: str) -> bool:
    parts = text.split(":")
    if len(parts) != 3:
        return False
    try:
        h, m, s = (int(p) for p in parts)
    except ValueError:
        return False
    return 0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60


def _parse_window(raw: str | None) -> tuple[str, str] | None:
    if not raw:
        return None
    text = raw.strip()
    if not text or text.lower() in {"off", "none", "24x7"}:
        return None
    for sep in ("-", ".."):
        if sep in text:
            start, _, end = text.partition(sep)
            return start.strip(), end.strip()
    raise ConfigError(
        f"TRADING_WINDOW must look like 09:15:00-15:30:00, got {raw!r}"
    )


def _api_base(env: dict[str, str]) -> str:
    """Prefer an explicit API base; fall back to the documented one.

    ``EXCHANGE_URL`` in ``.env`` points at the marketing site, not the REST
    host, so it is only used when it really names the API host.
    """
    explicit = env.get("API_BASE_URL") or env.get("SHARK_API_BASE")
    if explicit:
        return explicit.rstrip("/")
    exchange_url = (env.get("EXCHANGE_URL") or "").rstrip("/")
    if "api." in exchange_url:
        return exchange_url
    return DEFAULT_API_BASE


def load_config(
    env_file: Path | None = None,
    live_override: bool | None = None,
    *,
    require_credentials: bool = True,
) -> BotConfig:
    """Build the config from ``.env`` + the process environment."""
    file_values = _load_dotenv(env_file or (PROJECT_ROOT / ".env"))
    env: dict[str, str] = {**file_values, **{k: v for k, v in os.environ.items() if v}}

    engine = EngineParams(
        offset_pct=_as_float(env, "INDEX_CROSS_OFFSET_PCT", 0.05),
        trail_pct=_as_float(env, "INDEX_CROSS_TRAIL_PCT", 0.05),
        bottom_trail_pct=_as_float(env, "INDEX_CROSS_BOTTOM_TRAIL_PCT", 0.05),
        bottom_offset_pct=_as_float(env, "INDEX_CROSS_BOTTOM_OFFSET_PCT", 0.005),
        seed_ticks=_as_int(env, "INDEX_CROSS_SEED_TICKS", 1),
        entry_zone_pct=_as_float(env, "INDEX_CROSS_ENTRY_ZONE_PCT", 0.1),
        entry_zone_timeout_s=_as_float(env, "INDEX_CROSS_ENTRY_ZONE_TIMEOUT_SECONDS", 5.0),
        entry_delay_s=_as_float(env, "STRATEGY_DELAY_ICX_ENTRY_MS", 100.0) / 1000.0
        if _as_bool(env, "STRATEGY_DELAY_ICX_ENTRY_ENABLED", True)
        else 0.0,
        exit_delay_s=_as_float(env, "STRATEGY_DELAY_ICX_EXIT_MS", 100.0) / 1000.0
        if _as_bool(env, "STRATEGY_DELAY_ICX_EXIT_ENABLED", True)
        else 0.0,
        flip_on_opposite=_as_bool(env, "INDEX_CROSS_FLIP_ON_OPPOSITE_ENABLED", False),
        side_mode=SideMode.parse(env.get("INDEX_CROSS_SIDE_MODE", "both")),
    )

    fixed_qty_raw = env.get("FIXED_QUANTITY", "").strip()
    config = BotConfig(
        api_key="",
        api_secret="",
        api_base=_api_base(env),
        symbol=(env.get("SYMBOL") or "XAUINR").strip().upper(),
        margin_asset=(env.get("MARGIN_ASSET") or "INR").strip().upper(),
        leverage=_as_int(env, "LEVERAGE", 20),
        margin_mode=(env.get("MARGIN_MODE") or "ISOLATED").strip().upper(),
        margin_per_trade_inr=_as_float(env, "MARGIN_PER_TRADE_INR", 100.0),
        fixed_quantity=float(fixed_qty_raw) if fixed_qty_raw else None,
        device_type=(env.get("DEVICE_TYPE") or "WEB").strip(),
        user_category=(env.get("USER_CATEGORY") or "EXTERNAL").strip(),
        poll_interval_s=_as_float(env, "POLL_INTERVAL_S", 0.5),
        feed_gap_s=_as_float(env, "FEED_GAP_S", 3.0),
        feed_giveup_s=_as_float(env, "FEED_GIVEUP_S", 15.0),
        price_freeze_s=_as_float(env, "PRICE_FREEZE_S", 60.0),
        request_timeout_s=_as_float(env, "REQUEST_TIMEOUT_S", 15.0),
        feed_transport=(env.get("FEED_TRANSPORT") or "websocket").strip().lower(),
        feed_url=(env.get("FEED_URL") or "https://fawss.sharkexchange.in/").strip(),
        engine=engine,
        adverse_stop_enabled=_as_bool(env, "ADVERSE_STOP_ENABLED", False),
        adverse_stop_pct=_as_float(env, "ADVERSE_STOP_PCT", 10.0),
        ladder_enabled=_as_bool(env, "INDEX_CROSS_TARGET_LADDER_ENABLED", True),
        ladder_step=_as_float(env, "INDEX_CROSS_TARGET_LADDER_STEP", 200.0),
        ladder_max_gap_enabled=_as_bool(
            env, "INDEX_CROSS_TARGET_LADDER_MAX_GAP_ENABLED", True
        ),
        ladder_max_gap=_as_float(env, "INDEX_CROSS_TARGET_LADDER_MAX_GAP", 400.0),
        ladder_seed_ticks=_as_int(env, "INDEX_CROSS_TARGET_LADDER_SEED_TICKS", 3),
        rounds_enabled=_as_bool(env, "AUTO_ROUNDS_ENABLED", False),
        round_limit_mode=(env.get("AUTO_ROUNDS_MODE") or "either").strip().lower(),
        round_seconds=_as_float(env, "AUTO_ROUNDS_SECONDS", 0.0),
        round_profit_inr=_as_float(env, "AUTO_ROUNDS_PROFIT_INR", 0.0),
        round_pause_seconds=_as_float(env, "AUTO_ROUNDS_PAUSE_SECONDS", 0.0),
        round_start_at=(env.get("AUTO_ROUNDS_START_AT") or "").strip(),
        live=bool(live_override) if live_override is not None else _as_bool(env, "LIVE", False),
        trading_window=_parse_window(env.get("TRADING_WINDOW")),
    )
    # API credentials come ONLY from the dashboard's Config button (saved state),
    # never from the environment — so a deleted .env cannot silently swap in old
    # keys.  Unsaved => empty => non-UI commands refuse with a clear message.
    saved_credentials = _saved_api_credentials(config.state_file)
    if saved_credentials.get("api_key"):
        config.api_key = saved_credentials["api_key"]
    if saved_credentials.get("api_secret"):
        config.api_secret = saved_credentials["api_secret"]

    config.validate(require_credentials=require_credentials)
    return config


def _saved_api_credentials(state_file: Path) -> dict[str, str]:
    """The credentials saved via the dashboard's Config button, if any."""
    try:
        from .state import StateStore
        state = StateStore(state_file).load()
    except Exception:  # noqa: BLE001 - a broken state file means "not saved"
        return {}
    return dict(state.api_params or {})
