"""Shark Exchange Index Cross trading bot.

Package layout:

* :mod:`sharkbot.engine`   -- pure strategy engine (``on_tick`` -> decision)
* :mod:`sharkbot.signing`  -- HMAC-SHA256 request signing
* :mod:`sharkbot.client`   -- signed REST client with rate limiting
* :mod:`sharkbot.broker`   -- order routing and position handling
* :mod:`sharkbot.paper`    -- dry-run broker (the default)
* :mod:`sharkbot.feed`     -- last-price feed
* :mod:`sharkbot.guards`   -- safety layer around the strategy
* :mod:`sharkbot.orchestrator` -- wiring: feed -> engine -> guards -> broker
* :mod:`sharkbot.state`    -- durable state so a restart keeps the Base Line
"""

from __future__ import annotations

__version__ = "1.0.32-preview"
__all__ = ["__version__"]
