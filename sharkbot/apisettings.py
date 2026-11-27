"""Editable exchange API credentials for the dashboard.

The API key and API secret identify the operator's trading account.  They are
read from ``.env`` at startup, and the dashboard can override them here — the
same pattern as the pair / order / ladder settings: a validated update is
applied to the config and persisted to state, so the next start (and the next
dashboard restart) keeps them.

Secrets are handled deliberately:

* the **view** never returns the raw value — only a masked tail, plus a
  ``configured`` flag, so the page can show whether credentials exist without
  echoing the secret into the snapshot / log;
* an **update** is a partial edit: a blank or missing field means "keep the
  current value", so saving the key never forces re-typing the secret (and
  vice versa);
* nothing logs the raw values.
"""

from __future__ import annotations

from typing import Any

API_SETTING_KEYS = ("api_key", "api_secret")


def _mask(value: str) -> str:
    """A display-safe rendering: only the last 4 chars survive."""
    if not value:
        return ""
    text = str(value)
    if len(text) <= 4:
        return "•" * len(text)
    return "•••" + text[-4:]


def api_settings_view(config: Any) -> dict[str, Any]:
    """The current credential state, masked, as plain JSON for the page."""
    return {
        "api_key": _mask(config.api_key),
        "api_secret": _mask(config.api_secret),
        "configured": bool(config.api_key and config.api_secret),
    }


def validate_api_updates(updates: object) -> dict[str, Any]:
    """Coerce + validate a partial API-credential update; raise ValueError."""
    if not isinstance(updates, dict):
        raise ValueError("expected an object of API credential values")

    unknown = sorted(name for name in updates if name not in API_SETTING_KEYS)
    if unknown:
        raise ValueError(
            "unknown API setting(s): "
            + ", ".join(unknown)
            + f" — editable: {', '.join(API_SETTING_KEYS)}"
        )

    values: dict[str, str] = {}
    for key in API_SETTING_KEYS:
        raw = updates.get(key)
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, str):
            raise ValueError(f"{key} must be text, not {type(raw).__name__}")
        text = raw.strip()
        if not text:
            # blank = "keep the current value" (partial edit)
            continue
        values[key] = text

    if not values:
        raise ValueError("provide an API key or an API secret to save")
    return values


def apply_to_config(config: Any, values: dict[str, Any]) -> None:
    """Write a validated API-credential update onto a ``BotConfig``."""
    if "api_key" in values:
        config.api_key = values["api_key"]
    if "api_secret" in values:
        config.api_secret = values["api_secret"]
