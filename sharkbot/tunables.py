"""Strategy inputs the operator may change from the dashboard.

The engine's tunables live in :class:`sharkbot.engine.EngineParams`.  This
module is the single place that decides *which* of them the dashboard may edit,
what each one is called in plain words, and what counts as a usable value.

Putting the descriptor here — rather than in the page or the HTTP layer — means
the bounds and the validation are enforced once, no matter which entry point an
update arrives through.  A bad number is rejected before it can reach a live
Base Line.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from typing import Any

from .engine import EngineParams


@dataclass(frozen=True)
class Tunable:
    """One editable strategy input."""

    name: str
    label: str
    unit: str
    minimum: float
    maximum: float
    step: float
    is_int: bool = False
    help: str = ""


# The four inputs that decide where the line sits and how it trails.  Bounds are
# deliberately generous — they exist to catch a slipped decimal point, not to
# second-guess a deliberate calibration.
TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        name="offset_pct",
        label="Breakout distance",
        unit="%",
        minimum=0.0001,
        maximum=100.0,
        step=0.001,
        help=(
            "How far price must move past the Base Line to enter. "
            "Upper = base x (1 + d), lower = base x (1 - d)."
        ),
    ),
    Tunable(
        name="trail_pct",
        label="Trailing distance",
        unit="%",
        minimum=0.0,
        maximum=100.0,
        step=0.001,
        help=(
            "How far the Base Line follows the best price once in a trade. "
            "The line sits (breakout + trailing) away from it."
        ),
    ),
    Tunable(
        name="bottom_trail_pct",
        label="Bottom trail",
        unit="%",
        minimum=0.0,
        maximum=100.0,
        step=0.001,
        help=(
            "How close the line may sit to the adverse extreme while a position is "
            "open: never more than this far from the lowest (LONG) / highest "
            "(SHORT) price of the trade. When flat the line freezes. "
            "Set 0 to switch it off."
        ),
    ),
    Tunable(
        name="seed_ticks",
        label="Seed ticks",
        unit="ticks",
        minimum=1,
        maximum=1000,
        step=1,
        is_int=True,
        help="Distinct prices needed before the Base Line forms.",
    ),
    Tunable(
        name="entry_zone_pct",
        label="Entry zone",
        unit="%",
        minimum=0.0,
        maximum=100.0,
        step=0.001,
        help=(
            "How far past the line an entry may be chased. Price further out "
            "waits for a pullback. This GATES entries: too small and no entry "
            "can ever fire."
        ),
    ),
)

_BY_NAME: dict[str, Tunable] = {spec.name: spec for spec in TUNABLES}


def tunables_view() -> list[dict[str, Any]]:
    """The descriptor as plain JSON, so the page can build its own inputs."""
    return [
        {
            "name": spec.name,
            "label": spec.label,
            "unit": spec.unit,
            "min": spec.minimum,
            "max": spec.maximum,
            "step": spec.step,
            "is_int": spec.is_int,
            "help": spec.help,
        }
        for spec in TUNABLES
    ]


def params_dict(params: EngineParams) -> dict[str, Any]:
    """Just the editable values of ``params``."""
    return {spec.name: getattr(params, spec.name) for spec in TUNABLES}


def _coerce(spec: Tunable, raw: object) -> float | int:
    if isinstance(raw, bool):
        raise ValueError(f"{spec.label} must be a number, not a yes/no value")
    if isinstance(raw, str):
        text = raw.strip().replace(",", "")
        if not text:
            raise ValueError(f"{spec.label} cannot be empty")
        raw = text
    try:
        number = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{spec.label} must be a number, got {raw!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{spec.label} must be a finite number, got {raw!r}")
    if spec.is_int:
        if abs(number - round(number)) > 1e-9:
            raise ValueError(f"{spec.label} must be a whole number, got {raw!r}")
        number = int(round(number))
    if number < spec.minimum:
        raise ValueError(
            f"{spec.label} must be at least {spec.minimum:g} {spec.unit}, got {number:g}"
        )
    if number > spec.maximum:
        raise ValueError(
            f"{spec.label} must be at most {spec.maximum:g} {spec.unit}, got {number:g}"
        )
    return number


def apply_tunables(
    params: EngineParams,
    updates: object,
    *,
    price: float | None = None,
    tick: float | None = None,
) -> EngineParams:
    """Return a NEW validated ``EngineParams``; never mutates the live one.

    Building the replacement first and validating it means a rejected edit
    leaves the engine exactly as it was.  When ``price`` and ``tick`` are known,
    a setting that could never trigger a trade is refused too, instead of being
    accepted and then silently doing nothing.
    """
    if not isinstance(updates, dict):
        raise ValueError("expected an object of strategy input values")
    if not updates:
        raise ValueError("no strategy input values were sent")

    unknown = sorted(name for name in updates if name not in _BY_NAME)
    if unknown:
        raise ValueError(
            "unknown strategy input(s): "
            + ", ".join(unknown)
            + " — editable: "
            + ", ".join(_BY_NAME)
        )

    coerced = {name: _coerce(_BY_NAME[name], raw) for name, raw in updates.items()}
    candidate = dataclasses.replace(params, **coerced)
    candidate.validate()
    assert_feasible(candidate, price=price, tick=tick)
    return candidate


def describe_params(params: EngineParams) -> str:
    """One line for the log: what the line is now tuned to."""
    trail = params.offset_pct + params.trail_pct
    return (
        f"breakout {params.offset_pct:g}% · trailing {params.trail_pct:g}% "
        f"(line sits {trail:g}% back) · flat trail {params.bottom_trail_pct:g}% "
        f"· seed {params.seed_ticks} tick(s) · zone {params.entry_zone_pct:g}%"
    )


# --------------------------------------------------------------- feasibility
# A percentage is meaningless until it is compared with the smallest move the
# contract can actually make.  SOLINR quotes with pricePrecision=0, so its
# price steps by a whole 1 INR.  A 0.005% band on a 6635 price is 0.33 INR --
# narrower than a single step -- and an entry zone that small can never contain
# a real price either.  The bot would then sit flat forever with no error to
# explain it, which is exactly the failure this check exists to catch.


def tick_size(price_precision: int) -> float:
    """The smallest price increment the contract allows."""
    try:
        precision = int(price_precision)
    except (TypeError, ValueError):
        precision = 0
    return 10.0 ** (-max(0, precision))


def _first_price_beyond(level: float, tick: float, upward: bool) -> float:
    """The nearest real price past ``level``, snapped to the price grid."""
    if tick <= 0:
        return level
    steps = level / tick
    if upward:
        return math.ceil(steps - 1e-9) * tick
    return math.floor(steps + 1e-9) * tick


def minimum_workable_pct(price: float, tick: float) -> float | None:
    """The smallest band, in percent, that spans at least one price step."""
    if not math.isfinite(price) or price <= 0 or tick <= 0:
        return None
    return tick / price * 100.0


def feasibility_problems(
    params: EngineParams,
    *,
    price: float | None,
    tick: float | None,
) -> list[str]:
    """Explain, in plain words, why no trade could ever trigger.

    Returns an empty list when the settings can fire.  This is a *diagnostic*:
    it never changes a decision, it only refuses to let the bot fail silently.
    """
    if price is None or tick is None:
        return []
    if not math.isfinite(price) or price <= 0 or tick <= 0:
        return []

    problems: list[str] = []
    band = price * params.offset_pct / 100.0
    if band < tick:
        minimum = minimum_workable_pct(price, tick)
        problems.append(
            f"breakout distance {params.offset_pct:g}% is {band:.3f} INR at price "
            f"{price:,.0f}, but the price only moves in {tick:g} INR steps — the "
            f"two entry lines sit inside one step, so no breakout can ever be seen"
            + (f" (use at least {minimum:.3f}%)" if minimum else "")
        )

    # The entry zone must be able to contain the first real price past the line.
    zone = params.entry_zone_pct
    if zone > 0:
        for label, level, upward in (
            ("upper", price * (1 + params.offset_pct / 100.0), True),
            ("lower", price * (1 - params.offset_pct / 100.0), False),
        ):
            entry_price = _first_price_beyond(level, tick, upward)
            limit = level * (1 + zone / 100.0) if upward else level * (1 - zone / 100.0)
            outside = entry_price > limit if upward else entry_price < limit
            if outside:
                minimum = minimum_workable_pct(price, tick)
                problems.append(
                    f"entry zone {zone:g}% is too narrow: the nearest {label} price "
                    f"past the line is {entry_price:,.2f}, outside the zone limit "
                    f"{limit:,.2f} — every breakout is skipped as 'too far'"
                    + (f" (use at least {minimum:.3f}%)" if minimum else "")
                )
                break
    return problems


def assert_feasible(
    params: EngineParams,
    *,
    price: float | None,
    tick: float | None,
) -> None:
    """Refuse settings that could never place a single order."""
    problems = feasibility_problems(params, price=price, tick=tick)
    if problems:
        raise ValueError(problems[0])
