"""HMAC-SHA256 request signing for the Shark Exchange API.

Signature rules (from docs.sharkexchange.in):
  * GET  -> the signed payload is the QUERY STRING (timestamp included).
  * POST / PATCH / PUT / DELETE -> the signed payload is the JSON BODY,
    serialised compactly (no spaces) with the timestamp included.
  * The signature is sent as a header named ``signature`` next to ``api-key``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from urllib.parse import urlencode


def compact_json(payload: Mapping[str, object]) -> str:
    """Serialise the body exactly the way it is sent to the exchange."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def query_string(params: Mapping[str, object]) -> str:
    """Build the query string and keep the caller's insertion order."""
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        if isinstance(value, bool):
            pairs.append((key, "true" if value else "false"))
        else:
            pairs.append((key, str(value)))
    return urlencode(pairs)


def sign(secret: str, payload: str) -> str:
    """HMAC-SHA256 hex digest of ``payload`` keyed with ``secret``."""
    return hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
