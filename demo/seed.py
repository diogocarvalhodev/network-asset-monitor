"""Register the demo assets through the API. Running it again creates nothing."""

import json
import os
from collections.abc import Callable
from typing import Any
from urllib.request import Request, urlopen

ASSETS = (
    {"name": "demo-web", "kind": "http", "target": "http://fake:8080/health"},
    {"name": "demo-port", "kind": "tcp", "target": "fake:8080"},
    {"name": "demo-ping", "kind": "ping", "target": "fake"},
)
PAGE_SIZE = 100

type Call = Callable[[str, str, dict[str, Any] | None], Any]


def seed(call: Call, interval_s: int) -> list[str]:
    """Create the assets whose name is not registered yet and return those names."""
    existing: set[str] = set()
    page = 1
    while True:
        listed = call("GET", f"/assets?page={page}&size={PAGE_SIZE}", None)
        existing.update(item["name"] for item in listed["items"])
        if page * PAGE_SIZE >= listed["total"]:
            break
        page += 1

    created = []
    for asset in ASSETS:
        if asset["name"] not in existing:
            call("POST", "/assets", {**asset, "interval_s": interval_s, "timeout_ms": 2000})
            created.append(asset["name"])
    return created


def http_call(base_url: str, key: str) -> Call:
    def call(method: str, path: str, body: dict[str, Any] | None) -> Any:
        request = Request(
            base_url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"X-API-Key": key, "Content-Type": "application/json"},
            method=method,
        )
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    return call


def main() -> None:
    call = http_call("http://api:8000", os.environ["API_KEY"])
    created = seed(call, int(os.environ.get("DEMO_INTERVAL_S", "5")))
    print(f"demo assets created: {', '.join(created) or 'none (already registered)'}")


if __name__ == "__main__":
    main()
