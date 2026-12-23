"""A service for the local demo: it alternates between healthy and failing, and logs webhooks."""

import json
import os
import signal
import sys
import time
from collections.abc import Callable
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PORT = 8080
MAX_BODY = 4096
# The payload sent by app/notify/webhook.py.
EVENTS = ("incident.opened", "incident.recovered")
ID_FIELDS = ("incident_id", "asset_id")
TEXT_FIELDS = ("asset_name", "at", "reason")


def healthy(elapsed_s: float, cycle_s: int) -> bool:
    """Healthy during the first cycle, failing during the second, and so on."""
    return int(elapsed_s // cycle_s) % 2 == 0


def parse_event(raw: bytes) -> dict[str, Any]:
    """Return the event of a webhook, raising if it does not follow the contract."""
    body = json.loads(raw)
    event = {field: body[field] for field in ("event", *ID_FIELDS, *TEXT_FIELDS)}
    if (
        event["event"] not in EVENTS
        # bool is a subclass of int, so compare the exact type.
        or any(type(event[field]) is not int for field in ID_FIELDS)
        or any(not isinstance(event[field], str) for field in TEXT_FIELDS)
        or datetime.fromisoformat(event["at"]).tzinfo is None
    ):
        raise ValueError
    return event


def log(message: str) -> None:
    print(message, flush=True)


def make_server(
    address: tuple[str, int],
    cycle_s: int,
    clock: Callable[[], float] = time.monotonic,
) -> ThreadingHTTPServer:
    started = clock()

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self) -> None:
            if self.path == "/ready":  # the container's own healthcheck
                self._reply(204)
            elif self.path == "/health":
                self._reply(204 if healthy(clock() - started, cycle_s) else 503)
            else:
                self._reply(404)

        def do_POST(self) -> None:
            if self.path != "/webhook":
                self._reply(404)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 < length <= MAX_BODY:
                    raise ValueError
                event = parse_event(self.rfile.read(length))
            # RecursionError: deeply nested JSON fits within the size limit.
            except (ValueError, KeyError, TypeError, RecursionError):
                self._reply(400)
                return
            log(f"webhook received {json.dumps(event)}")
            self._reply(204)

        def _reply(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass  # only the webhooks are worth a line

    return ThreadingHTTPServer(address, Handler)


def main() -> None:
    cycle_s = int(os.environ.get("DEMO_CYCLE_S", "60"))
    if cycle_s < 1:
        raise ValueError("DEMO_CYCLE_S must be a positive integer")
    # As PID 1 the process ignores SIGTERM unless it installs a handler.
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    with make_server(("0.0.0.0", PORT), cycle_s) as server:
        log(f"fake service listening, alternating every {cycle_s}s")
        server.serve_forever()


if __name__ == "__main__":
    main()
