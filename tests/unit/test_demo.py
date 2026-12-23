import json
from collections.abc import Iterator
from threading import Thread
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from app.api.schemas import AssetCreate
from app.checks.policy import CheckKind, TargetPolicy
from demo.fake_service import healthy, make_server
from demo.seed import ASSETS, seed


class Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def base_url(clock: Clock) -> Iterator[str]:
    server = make_server(("127.0.0.1", 0), 60, clock)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def status(url: str, data: bytes | None = None) -> int:
    try:
        with urlopen(Request(url, data=data), timeout=5) as response:
            return int(response.status)
    except HTTPError as error:
        error.close()
        return error.code


@pytest.mark.parametrize(
    ("elapsed", "expected"), [(0, True), (59.9, True), (60, False), (119.9, False), (120, True)]
)
def test_cycle_alternates(elapsed: float, expected: bool) -> None:
    assert healthy(elapsed, 60) is expected


def test_health_follows_the_cycle_and_ready_does_not(base_url: str, clock: Clock) -> None:
    assert status(f"{base_url}/health") == 204
    clock.now += 60
    assert status(f"{base_url}/health") == 503
    assert status(f"{base_url}/ready") == 204
    assert status(f"{base_url}/other") == 404


def test_webhook_is_logged(base_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    event = {
        "event": "incident.opened",
        "incident_id": 1,
        "asset_id": 2,
        "asset_name": "demo-web",
        "reason": "http_status",
    }
    assert status(f"{base_url}/webhook", json.dumps(event).encode()) == 204
    assert capsys.readouterr().out == f"webhook received {json.dumps(event)}\n"


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b"{}", b"x" * 5000])
def test_invalid_webhook_is_refused_without_a_log(
    base_url: str, body: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    # A body over the limit is not read, so the connection may be reset instead of answered.
    try:
        assert status(f"{base_url}/webhook", body) == 400
    except ConnectionError:
        assert len(body) > 4096
    assert capsys.readouterr().out == ""


class FakeApi:
    def __init__(self, names: list[str]) -> None:
        self.names = names

    def __call__(self, method: str, path: str, body: dict[str, Any] | None) -> Any:
        if method == "POST":
            assert body is not None
            self.names.append(body["name"])
            return body
        page = int(path.partition("page=")[2].partition("&")[0])
        items = [{"name": name} for name in self.names[(page - 1) * 100 : page * 100]]
        return {"items": items, "total": len(self.names)}


def test_seed_creates_only_what_is_missing() -> None:
    # The demo name sits on the second page.
    api = FakeApi([f"other-{number}" for number in range(100)] + ["demo-web"])
    assert seed(api, 5) == ["demo-port", "demo-ping"]
    assert seed(api, 5) == []
    assert len(api.names) == 103


def test_seed_assets_are_accepted_by_the_api_rules() -> None:
    for asset in ASSETS:
        body = AssetCreate.model_validate({**asset, "interval_s": 5, "timeout_ms": 2000})
        TargetPolicy().parse(CheckKind(body.kind), body.target)
