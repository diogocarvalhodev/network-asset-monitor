"""A service for the local demo: it alternates between healthy and failing, and logs webhooks."""

import json
import os
import signal
import sys
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8080
MAX_BODY = 4096
EVENT_FIELDS = ("event", "incident_id", "asset_id", "asset_name", "reason")


def healthy(elapsed_s: float, cycle_s: int) -> bool:
    """Healthy during the first cycle, failing during the second, and so on."""
    return int(elapsed_s // cycle_s) % 2 == 0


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
                body = json.loads(self.rfile.read(length))
                event = {field: body[field] for field in EVENT_FIELDS}
            except (ValueError, KeyError, TypeError):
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
