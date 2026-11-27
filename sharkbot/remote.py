"""Remote relay: bridges a web-hosted dashboard (GCP/AWS) to the local bot.

Design (credentials never leave this PC):
  * The Shark Exchange API key/secret stay here.  The local dashboard
    (127.0.0.1:8777) is the ONLY thing that talks to the exchange.
  * The cloud hosts only the web UI + a small command queue.  It cannot
    reach this PC, so THIS process polls the cloud for pending commands
    (outbound HTTPS), forwards each to the local dashboard's API, and
    posts the result back to the cloud.

Transport: HTTPS long-poll against a REST endpoint.  Pure stdlib, no
 extra dependencies, works behind NAT/firewalls.  The endpoint contract is
 backend-agnostic (works against GCP Cloud Run/Firestore, AWS API Gateway,
 etc.):
    GET  {RELAY_URL}/commands                -> JSON list of pending commands
    POST {RELAY_URL}/commands/{id}/result   -> post one command's outcome

Env / config:
  SHARKBOT_RELAY_URL   base URL, e.g. https://sharkbot-relay-<hash>.run.app
  SHARKBOT_RELAY_TOKEN optional bearer token (if the endpoint requires auth)
  SHARKBOT_DASH_URL    local dashboard base (default http://127.0.0.1:8777)
  SHARKBOT_RELAY_INTERVAL  poll seconds (default 2)
Run:
  python -m sharkbot.remote
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

RELAY_URL = os.environ.get("SHARKBOT_RELAY_URL", "").rstrip("/")
RELAY_TOKEN = os.environ.get("SHARKBOT_RELAY_TOKEN", "")
DASH_URL = os.environ.get("SHARKBOT_DASH_URL", "http://127.0.0.1:8777").rstrip("/")
POLL_INTERVAL = float(os.environ.get("SHARKBOT_RELAY_INTERVAL", "2"))
REQUEST_TIMEOUT = 15.0
HEADERS = {"Content-Type": "application/json"}


def _auth_headers() -> dict[str, str]:
    if RELAY_TOKEN:
        return {**HEADERS, "Authorization": f"Bearer {RELAY_TOKEN}"}
    return HEADERS


def _call(url: str, *, method: str = "GET", payload: object = None) -> object:
    data = None
    headers = _auth_headers()
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        method = "POST"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    if not raw.strip():
        return None
    return json.loads(raw)


def _dispatch(command: dict) -> dict:
    """Forward one AWS command to the local dashboard API."""
    action = str(command.get("action") or "").strip()
    if not action:
        return {"ok": False, "message": "missing action"}
    body = command.get("body") if isinstance(command.get("body"), dict) else {}
    # local dashboard requires the X-Sharkbot header on state-changing POSTs
    url = f"{DASH_URL}/api/{urllib.parse.quote(action)}"
    headers = {"Content-Type": "application/json", "X-Sharkbot": "1"}
    try:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers
        )
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        result = json.loads(raw) if raw.strip() else {"ok": True}
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        result = {"ok": False, "message": f"HTTP {exc.code}: {text}"}
    except Exception as exc:  # noqa: BLE001 - report, never crash the relay
        result = {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
    return {"id": command.get("id"), "result": result}


def run_once() -> int:
    if not RELAY_URL:
        raise RuntimeError("SHARKBOT_RELAY_URL is not set")
    pending = _call(f"{RELAY_URL}/commands", method="GET")
    if not isinstance(pending, list):
        return 0
    for command in pending:
        if not isinstance(command, dict):
            continue
        outcome = _dispatch(command)
        cid = outcome.get("id")
        if cid is None:
            continue
        try:
            _call(f"{RELAY_URL}/commands/{urllib.parse.quote(str(cid))}/result",
                  method="POST", payload=outcome)
        except Exception as exc:  # noqa: BLE001
            pass  # next poll can retry
    return len(pending)


def main() -> int:
    if not RELAY_URL:
        print("SHARKBOT_RELAY_URL is not set — set it to your cloud relay base URL.")
        return 2
    print(f"relay -> cloud: {RELAY_URL}")
    print(f"relay -> dash: {DASH_URL}")
    print(f"poll interval : {POLL_INTERVAL}s")
    while True:
        try:
            handled = run_once()
            if handled > 0:
                print(f"relay: dispatched {handled} command(s)")
        except KeyboardInterrupt:
            print("\nrelay stopped.")
            return 0
        except Exception as exc:  # noqa: BLE001 - reconnect/retry forever
            print(f"relay: poll error: {exc}")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())
