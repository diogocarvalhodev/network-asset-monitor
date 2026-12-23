import json
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, event, insert, select, update
from sqlalchemy.orm import Session
from starlette.routing import Route

from app.api.main import PUBLIC_PATHS, app
from app.checks.result import CheckError, CheckOutcome
from app.db.models import Asset, CheckResult, Incident
from app.db.queue import ApplyResult, apply_result, claim_due
from tests.integration.locks import wait_for_lock_waiters

KEY = "synthetic-test-key-0123456789"
AUTH = {"X-API-Key": KEY}
PAST = datetime(2000, 1, 1, tzinfo=UTC)
FUTURE = datetime(2099, 1, 1, tzinfo=UTC)
FAILURE = CheckOutcome(False, error=CheckError.TIMEOUT)
NEW_ASSET = {
    "name": "synthetic asset",
    "kind": "http",
    "target": "https://example.invalid",
    "interval_s": 60,
    "timeout_ms": 1000,
}


@pytest.fixture(autouse=True)
def clean_assets(database: Engine) -> None:
    with database.begin() as conn:
        conn.execute(delete(Asset))


@pytest.fixture
def client(database: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("API_KEY", KEY)
    monkeypatch.delenv("ALLOWED_PRIVATE_NETWORKS", raising=False)
    with TestClient(app, headers=AUTH) as client:
        yield client


def add_asset(database: Engine, **overrides: object) -> int:
    values = NEW_ASSET | {"next_check_at": PAST} | overrides
    with database.begin() as conn:
        return conn.execute(insert(Asset).values(**values).returning(Asset.id)).scalar_one()


def row(database: Engine, asset_id: int):
    with database.connect() as conn:
        return conn.execute(select(Asset).where(Asset.id == asset_id)).one()


def incidents(database: Engine):
    with database.connect() as conn:
        return conn.execute(select(Incident).order_by(Incident.id)).all()


def results(database: Engine):
    with database.connect() as conn:
        return conn.execute(select(CheckResult).order_by(CheckResult.id)).all()


def down_asset_with_claim(database: Engine, client: TestClient):
    """A down asset with an open incident and a check in flight."""
    asset_id = add_asset(database, fail_threshold=1)
    (claim,) = claim_due(database, 1)
    assert apply_result(database, claim, FAILURE).opened_incident
    with database.begin() as conn:
        conn.execute(update(Asset).where(Asset.id == asset_id).values(next_check_at=PAST))
    (claim,) = claim_due(database, 1)
    return asset_id, claim


def test_every_route_requires_the_key(client: TestClient) -> None:
    routes = [route for route in app.routes if isinstance(route, Route)]
    assert {route.path for route in routes} >= PUBLIC_PATHS
    assert PUBLIC_PATHS == {
        "/health",
        "/metrics",
        "/docs",
        "/docs/oauth2-redirect",
        "/openapi.json",
    }
    checked = set()
    client.headers.clear()
    for route in routes:
        path = re.sub(r"\{[^}]+\}", "1", route.path)
        for method in route.methods - {"HEAD"}:
            if route.path in PUBLIC_PATHS:
                assert client.request(method, path).status_code == 200
                continue
            for headers in ({}, {"X-API-Key": "wrong-key-0123456789"}, {"X-API-Key": KEY[:-1]}):
                response = client.request(method, path, headers=headers)
                assert response.status_code == 401, (method, path)
                assert response.json() == {"detail": "Chave de API ausente ou inválida."}
            assert client.request(method, path, headers=AUTH).status_code != 401
            checked.add((method, route.path))
    assert checked == {
        ("POST", "/assets"),
        ("GET", "/assets"),
        ("GET", "/assets/{asset_id}"),
        ("PATCH", "/assets/{asset_id}"),
        ("DELETE", "/assets/{asset_id}"),
        ("GET", "/assets/{asset_id}/checks"),
        ("GET", "/incidents"),
    }


@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/assets"), ("GET", "/unknown"), ("GET", "/redoc")]
)
def test_nothing_is_revealed_without_the_key(client: TestClient, method: str, path: str) -> None:
    client.headers.clear()
    response = client.request(
        method, path, content=b"{broken", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 401


def test_non_ascii_key_is_refused(client: TestClient) -> None:
    client.headers.clear()
    response = client.get("/assets", headers={"X-API-Key": "chave-inválida-000".encode("latin-1")})
    assert response.status_code == 401


@pytest.mark.parametrize("value", [None, "", "short", "x" * 15, " " * 20])
def test_api_does_not_start_without_a_strong_key(
    database: Engine, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.delenv("API_KEY", raising=False)
    if value is not None:
        monkeypatch.setenv("API_KEY", value)
    with pytest.raises(ValueError, match="API_KEY"), TestClient(app):
        pass


def test_create_read_and_delete(database: Engine, client: TestClient) -> None:
    created = client.post("/assets", json=NEW_ASSET)
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {
        "id",
        "name",
        "kind",
        "target",
        "interval_s",
        "timeout_ms",
        "fail_threshold",
        "recover_threshold",
        "enabled",
        "state",
        "fail_streak",
        "success_streak",
        "next_check_at",
    }
    assert (body["state"], body["fail_threshold"], body["recover_threshold"]) == ("unknown", 2, 2)
    assert body["enabled"] is True
    assert datetime.fromisoformat(body["next_check_at"]).utcoffset() == timedelta(0)
    assert client.get(f"/assets/{body['id']}").json() == body
    (claim,) = claim_due(database, 1)
    claimed = client.get(f"/assets/{body['id']}").text
    assert str(claim.token) not in claimed and "lease" not in claimed

    assert client.delete(f"/assets/{body['id']}").status_code == 204
    assert client.get(f"/assets/{body['id']}").status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        {"name": ""},
        {"name": "x" * 201},
        {"name": "a\x00b"},
        {"name": "\ud800"},
        {"kind": "udp"},
        {"target": ""},
        {"target": "https://example.invalid/" + "x" * 2048},
        {"interval_s": 0},
        {"interval_s": 2**31},
        {"interval_s": "60"},
        {"timeout_ms": 0},
        {"timeout_ms": 10_001},
        {"fail_threshold": 0},
        {"recover_threshold": 0},
        {"enabled": 1},
        {"state": "ok"},
        {"claim_token": None},
        {"\ud800": 1},
    ],
)
def test_invalid_input(client: TestClient, database: Engine, change: dict) -> None:
    asset_id = add_asset(database)
    before = row(database, asset_id)
    # json.dumps escapes surrogates, which httpx's own encoder cannot send.
    for method, path, payload in (
        ("POST", "/assets", NEW_ASSET | change),
        ("PATCH", f"/assets/{asset_id}", change),
    ):
        response = client.request(
            method,
            path,
            content=json.dumps(payload),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422, (method, response.text)
        assert all(set(item) == {"loc", "type", "msg"} for item in response.json()["detail"])
    assert row(database, asset_id) == before
    assert client.get("/assets").json()["total"] == 1


@pytest.mark.parametrize("marker", [KEY, "https://synthetic-marker.invalid/private"])
def test_errors_never_repeat_the_input(client: TestClient, database: Engine, marker: str) -> None:
    asset_id = add_asset(database)
    path = f"/assets/{asset_id}"
    unknown_field = ["body", "<unknown>"]
    for method, url, payload, loc in (
        ("POST", "/assets", NEW_ASSET | {marker: 1}, unknown_field),
        ("PATCH", path, {marker: 1}, unknown_field),
        ("POST", "/assets", NEW_ASSET | {"kind": marker}, ["body", "kind"]),
        ("PATCH", path, {"interval_s": marker}, ["body", "interval_s"]),
        ("GET", f"/incidents?status={marker}", None, ["query", "status"]),
        ("GET", f"/assets?page={marker}", None, ["query", "page"]),
    ):
        response = client.request(method, url, json=payload)
        assert response.status_code == 422, (method, url)
        assert marker not in response.text
        assert [item["loc"] for item in response.json()["detail"]] == [loc]


@pytest.mark.parametrize("field", list(NEW_ASSET))
def test_missing_and_null_fields(client: TestClient, database: Engine, field: str) -> None:
    asset_id = add_asset(database)
    missing = {key: value for key, value in NEW_ASSET.items() if key != field}
    assert client.post("/assets", json=missing).status_code == 422
    assert client.patch(f"/assets/{asset_id}", json={field: None}).status_code == 422


def test_limits_are_accepted(client: TestClient) -> None:
    edges = {
        "name": "x" * 200,
        "interval_s": 2**31 - 1,
        "timeout_ms": 10_000,
        "fail_threshold": 1,
        "recover_threshold": 2**31 - 1,
    }
    assert client.post("/assets", json=NEW_ASSET | edges).status_code == 201


@pytest.mark.parametrize(
    ("kind", "target", "code"),
    [
        ("http", "ftp://secret.example.invalid", "invalid_target"),
        ("http", "http://user:secret@example.invalid", "invalid_target"),
        ("http", "http://127.0.0.1/secret", "blocked_address"),
        ("tcp", "10.1.2.3:5432", "blocked_address"),
        ("tcp", "secret.example.invalid", "invalid_target"),
        ("ping", "169.254.169.254", "blocked_address"),
    ],
)
def test_refused_target(
    client: TestClient, database: Engine, kind: str, target: str, code: str
) -> None:
    response = client.post("/assets", json=NEW_ASSET | {"kind": kind, "target": target})
    assert (response.status_code, response.json()) == (422, {"detail": code})

    asset_id, claim = down_asset_with_claim(database, client)
    before = row(database, asset_id), incidents(database)
    change = {"kind": kind, "target": target, "name": "changed", "enabled": False}
    response = client.patch(f"/assets/{asset_id}", json=change)
    assert (response.status_code, response.json()) == (422, {"detail": code})
    assert (row(database, asset_id), incidents(database)) == before


def test_kind_and_target_are_validated_together(client: TestClient, database: Engine) -> None:
    asset_id = add_asset(database)
    path = f"/assets/{asset_id}"
    assert client.patch(path, json={"kind": "tcp"}).json() == {"detail": "invalid_target"}
    assert client.patch(path, json={"target": "example.invalid:80"}).status_code == 422
    changed = client.patch(path, json={"kind": "tcp", "target": "example.invalid:80"})
    assert changed.status_code == 200
    assert (changed.json()["kind"], changed.json()["target"]) == ("tcp", "example.invalid:80")


def test_pagination(client: TestClient, database: Engine) -> None:
    ids = [add_asset(database) for _ in range(3)]
    first = client.get("/assets", params={"size": 2}).json()
    second = client.get("/assets", params={"size": 2, "page": 2}).json()
    assert [item["id"] for item in first["items"] + second["items"]] == ids
    assert (second["page"], second["size"], second["total"]) == (2, 2, 3)
    assert client.get("/assets").json()["size"] == 20
    assert client.get("/assets", params={"size": 100}).status_code == 200
    assert client.get("/assets", params={"page": 9}).json()["items"] == []
    for path in ("/assets", f"/assets/{ids[0]}/checks", "/incidents"):
        for params in ({"size": 101}, {"size": 0}, {"page": 0}, {"page": 1_000_001}):
            assert client.get(path, params=params).status_code == 422


def test_history_and_incident_filters(client: TestClient, database: Engine) -> None:
    first = add_asset(database)
    second = add_asset(database)
    tokens = [uuid4() for _ in range(3)]
    with database.begin() as conn:
        # Two results share an instant, so the id breaks the tie.
        for token, minutes in zip(tokens, (1, 0, 1), strict=True):
            conn.execute(
                insert(CheckResult).values(
                    asset_id=first,
                    attempt_id=token,
                    at=PAST + timedelta(minutes=minutes),
                    success=False,
                    error="timeout",
                )
            )
        for asset_id, closed_at in ((first, PAST), (first, None), (second, None)):
            conn.execute(
                insert(Incident).values(
                    asset_id=asset_id, opened_at=PAST, closed_at=closed_at, reason="timeout"
                )
            )
    stored = [result.id for result in results(database)]
    response = client.get(f"/assets/{first}/checks")
    assert [item["id"] for item in response.json()["items"]] == [stored[2], stored[0], stored[1]]
    assert response.json()["total"] == 3
    assert set(response.json()["items"][0]) == {"id", "at", "success", "latency_ms", "error"}
    assert not any(str(token) in response.text for token in tokens)
    assert response.json()["items"][0]["at"] == "2000-01-01T00:01:00Z"
    assert client.get(f"/assets/{second}/checks").json()["total"] == 0

    ids = [incident.id for incident in incidents(database)]
    for status, expected in (
        (None, ids[::-1]),
        ("open", [ids[2], ids[1]]),
        ("closed", [ids[0]]),
    ):
        body = client.get("/incidents", params={"status": status} if status else {}).json()
        assert [item["id"] for item in body["items"]] == expected
        assert body["total"] == len(expected)
    assert client.get("/incidents", params={"status": "other"}).status_code == 422


@pytest.mark.parametrize(
    ("method", "suffix"), [("GET", ""), ("PATCH", ""), ("DELETE", ""), ("GET", "/checks")]
)
def test_missing_asset(client: TestClient, method: str, suffix: str) -> None:
    body = {"name": "x"} if method == "PATCH" else None
    response = client.request(method, f"/assets/2147483647{suffix}", json=body)
    assert (response.status_code, response.json()) == (404, {"detail": "Ativo não encontrado."})
    assert client.request(method, f"/assets/2147483648{suffix}", json=body).status_code == 422


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"enabled": False}, "asset_disabled"),
        ({"target": "https://other.example.invalid"}, "target_changed"),
        ({"kind": "tcp", "target": "example.invalid:80"}, "target_changed"),
        ({"enabled": False, "target": "https://other.example.invalid"}, "asset_disabled"),
    ],
)
def test_reset_discards_the_check_in_flight(
    client: TestClient, database: Engine, change: dict, reason: str
) -> None:
    asset_id, claim = down_asset_with_claim(database, client)
    assert client.patch(f"/assets/{asset_id}", json=change).status_code == 200
    asset = row(database, asset_id)
    assert (asset.state, asset.fail_streak, asset.success_streak) == ("unknown", 0, 0)
    assert asset.claim_token is None and asset.lease_until is None
    (incident,) = incidents(database)
    assert incident.close_reason == reason and incident.closed_at >= incident.opened_at
    # A new target is due now; disabling alone leaves the schedule as it was.
    if "target" in change:
        assert asset.next_check_at == incident.closed_at
    else:
        assert asset.next_check_at == PAST

    before = row(database, asset_id), results(database), incidents(database)
    assert apply_result(database, claim, FAILURE) == ApplyResult(False)
    assert (row(database, asset_id), results(database), incidents(database)) == before


def test_reenabling_makes_the_check_due(client: TestClient, database: Engine) -> None:
    asset_id = add_asset(database, enabled=False, next_check_at=FUTURE)
    assert client.patch(f"/assets/{asset_id}", json={"enabled": True}).status_code == 200
    assert [claim.asset_id for claim in claim_due(database, 1)] == [asset_id]


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"enabled": True, "kind": "http", "target": NEW_ASSET["target"]},
        {"name": "renamed"},
        {"interval_s": 5, "timeout_ms": 5, "fail_threshold": 5, "recover_threshold": 5},
    ],
)
def test_other_changes_keep_state_and_claim(
    client: TestClient, database: Engine, change: dict
) -> None:
    asset_id, claim = down_asset_with_claim(database, client)
    before = row(database, asset_id)._asdict()
    opened = incidents(database)
    assert client.patch(f"/assets/{asset_id}", json=change).status_code == 200
    assert row(database, asset_id)._asdict() == before | change
    assert incidents(database) == opened
    assert apply_result(database, claim, FAILURE) == ApplyResult(True)


@pytest.mark.parametrize("opens", [True, False])
@pytest.mark.parametrize("first", ["apply", "patch"])
def test_patch_and_apply_at_the_same_time(
    client: TestClient, database: Engine, first: str, opens: bool
) -> None:
    asset_id = add_asset(database, fail_threshold=1 if opens else 5)
    (claim,) = claim_due(database, 1)
    flushed, release = Event(), Event()

    def hold_first_transaction(session, flush_context):
        # The row is locked and the writes are pending a commit.
        if not flushed.is_set():
            flushed.set()
            assert release.wait(5)

    operations = {
        "apply": lambda: apply_result(database, claim, FAILURE),
        "patch": lambda: client.patch(f"/assets/{asset_id}", json={"enabled": False}),
    }
    second = "patch" if first == "apply" else "apply"
    event.listen(Session, "after_flush", hold_first_transaction)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = {first: workers.submit(operations[first])}
            try:
                assert flushed.wait(5)
                futures[second] = workers.submit(operations[second])
                wait_for_lock_waiters(database, 1)
            finally:
                release.set()
            outcomes = {name: future.result(timeout=5) for name, future in futures.items()}
    finally:
        event.remove(Session, "after_flush", hold_first_transaction)

    assert outcomes["patch"].status_code == 200
    asset = row(database, asset_id)
    assert (asset.state, asset.fail_streak, asset.claim_token) == ("unknown", 0, None)
    stored = incidents(database)
    assert all(incident.closed_at is not None for incident in stored)
    if first == "apply":
        assert outcomes["apply"].applied and outcomes["apply"].opened_incident == opens
        assert len(results(database)) == 1 and len(stored) == int(opens)
    else:
        assert outcomes["apply"] == ApplyResult(False)
        assert not results(database) and not stored


def test_delete_with_a_check_in_flight(client: TestClient, database: Engine) -> None:
    asset_id, claim = down_asset_with_claim(database, client)
    assert client.delete(f"/assets/{asset_id}").status_code == 204
    assert apply_result(database, claim, FAILURE) == ApplyResult(False)
    assert not results(database) and not incidents(database)
    assert client.get("/incidents").json()["total"] == 0


def test_internal_errors_have_no_detail(
    client: TestClient, database: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(session, flush_context):
        raise RuntimeError("synthetic secret detail")

    event.listen(Session, "after_flush", fail)
    try:
        response = client.post("/assets", json=NEW_ASSET)
    finally:
        event.remove(Session, "after_flush", fail)
    assert (response.status_code, response.json()) == (500, {"detail": "Erro interno."})
    assert "secret" not in caplog.text
    assert client.get("/assets").json()["total"] == 0


def test_database_outage(database: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_KEY", KEY)
    missing = database.url.set(database=f"missing_{uuid4().hex}")
    monkeypatch.setenv("DATABASE_URL", missing.render_as_string(hide_password=False))
    with TestClient(app, headers=AUTH) as client:
        response = client.get("/assets")
        client.headers.clear()
        scrape = client.get("/metrics")
        assert scrape.status_code == 503
        assert scrape.json() == response.json()
        assert client.get("/health").status_code == 200
    assert (response.status_code, response.json()) == (
        503,
        {"detail": "Banco de dados indisponível."},
    )


def test_metrics_are_public_and_read_current_database_state(client: TestClient, database: Engine):
    from prometheus_client.parser import text_string_to_metric_families

    client.headers.clear()

    def scrape():
        response = client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert "synthetic" not in response.text and "example.invalid" not in response.text
        return {
            (sample.name, tuple(sample.labels.items())): sample.value
            for family in text_string_to_metric_families(response.text)
            for sample in family.samples
        }

    expected = {
        ("netmon_assets", (("state", state),)): 0 for state in ("unknown", "ok", "degraded", "down")
    } | {("netmon_open_incidents", ()): 0}
    assert scrape() == expected
    asset_id = add_asset(database, fail_threshold=1)
    add_asset(database, state="ok", next_check_at=FUTURE)
    add_asset(database, state="degraded", next_check_at=FUTURE)
    add_asset(database, enabled=False)
    (claim,) = claim_due(database, 1)
    assert claim.asset_id == asset_id
    assert apply_result(database, claim, FAILURE).opened_incident
    expected.update(
        {
            ("netmon_assets", (("state", state),)): 1
            for state in ("unknown", "ok", "degraded", "down")
        }
    )
    expected[("netmon_open_incidents", ())] = 1
    assert scrape() == expected
    assert scrape() == expected

    response = client.patch(f"/assets/{asset_id}", json={"enabled": False}, headers=AUTH)
    assert response.status_code == 200
    expected[("netmon_assets", (("state", "down"),))] = 0
    expected[("netmon_assets", (("state", "unknown"),))] = 2
    expected[("netmon_open_incidents", ())] = 0
    assert scrape() == expected
