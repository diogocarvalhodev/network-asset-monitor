"""Run the demo stack in its own Compose project and watch the fake service fall and come back.

Uses a short cycle, ephemeral host ports and its own subnet, so it can run next to
`docker compose up`. Removes only what it created.
"""

import json
import math
import os
import subprocess
import sys
import time
from base64 import b64encode
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
CYCLE_S = 10
PANELS = {
    "Ativos por estado",
    "Incidentes abertos",
    "Checagens por resultado (por segundo)",
    "Duração das checagens (p95)",
    "Resultados descartados (aprox., últimos 5 min)",
    "Webhooks por resultado (aprox., últimos 5 min)",
}
API_KEY = "local-scenario-key-not-a-secret"
GRAFANA_PASSWORD = "local-example-password"
ENVIRONMENT = {
    "API_KEY": API_KEY,
    "API_PORT": "0",
    "PROMETHEUS_PORT": "0",
    "GRAFANA_PORT": "0",
    "GRAFANA_PASSWORD": GRAFANA_PASSWORD,
    "DEMO_SUBNET": os.environ.get("SCENARIO_SUBNET", "10.231.58.0/24"),
    "DEMO_CYCLE_S": str(CYCLE_S),
    "DEMO_INTERVAL_S": "1",
    # Set even when empty, so that a local .env file cannot change the scenario.
    "ALLOWED_PRIVATE_NETWORKS": "",
    "WEBHOOK_URL": "http://fake:8080/webhook",
    "WORKER_CONCURRENCY": "8",
    "WORKER_POLL_INTERVAL_S": "1",
}


def compose(project: str, *args: str, timeout: float = 120) -> str:
    result = subprocess.run(
        ["docker", "compose", "--project-name", project, *args],
        cwd=ROOT,
        env={**os.environ, **ENVIRONMENT},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if result.returncode:
        output = result.stdout + result.stderr
        print("\n".join(output.splitlines()[-50:]), file=sys.stderr)
        result.check_returncode()
    return result.stdout.strip()


def get(url: str, headers: dict[str, str] | None = None, data: bytes | None = None) -> Any:
    with urlopen(Request(url, data=data, headers=headers or {}), timeout=5) as response:
        return json.load(response)


def wait_for[T](what: str, probe: Callable[[], T | None], timeout_s: float) -> T:
    """Poll until the probe returns something, failing at the deadline."""
    deadline = time.monotonic() + timeout_s
    last_error = ""
    while True:
        try:
            value = probe()
        except OSError as error:
            value, last_error = None, f" (last error: {error})"
        if value:
            return value
        if time.monotonic() >= deadline:
            raise TimeoutError(f"timed out after {timeout_s:.0f}s waiting for {what}{last_error}")
        time.sleep(0.25)


def step(message: str, started: float) -> None:
    print(f"[{time.monotonic() - started:5.1f}s] {message}", flush=True)


type GrafanaCall = Callable[[str, dict[str, Any] | None], Any]


def has_finite_sample(answer: dict[str, Any]) -> bool:
    """Whether a /api/ds/query answer holds a number; NaN and empty series do not count."""
    return any(
        isinstance(value, int | float) and math.isfinite(value)
        for result in answer["results"].values()
        for frame in result.get("frames", [])
        for field, values in zip(frame["schema"]["fields"], frame["data"]["values"], strict=True)
        if field["type"] == "number"
        for value in values
    )


def verify_grafana(call: GrafanaCall, timeout_s: float) -> None:
    """Every expected panel gets data by querying through Grafana and its data source."""
    dashboard = call("/api/dashboards/uid/netmon", None)["dashboard"]
    titles = [panel["title"] for panel in dashboard["panels"]]
    assert sorted(titles) == sorted(PANELS), f"unexpected panels: {titles}"

    def sample(query: dict[str, Any]) -> bool:
        body = {"queries": [query], "from": "now-5m", "to": "now"}
        return has_finite_sample(call("/api/ds/query", body))

    for panel in dashboard["panels"]:
        assert panel["targets"], f"panel {panel['title']!r} has no query"
        for target in panel["targets"]:
            assert target["datasource"]["uid"] == "prometheus", "unexpected data source"
            query = {**target, "intervalMs": 5000, "maxDataPoints": 100}
            wait_for(f"data for panel {panel['title']!r}", partial(sample, query), timeout_s)


def scenario(project: str, started: float) -> None:
    def url(service: str, port: int) -> str:
        return "http://" + compose(project, "port", service, str(port))

    api, prometheus, grafana = url("api", 8000), url("prometheus", 9090), url("grafana", 3000)
    key = {"X-API-Key": API_KEY}

    def assets() -> dict[str, Any]:
        return {item["name"]: item for item in get(f"{api}/assets?size=100", key)["items"]}

    names = {"demo-web", "demo-port", "demo-ping"}
    registered = assets()
    assert set(registered) == names, f"unexpected assets: {sorted(registered)}"
    compose(project, "run", "--rm", "--no-deps", "seed")
    assert get(f"{api}/assets", key)["total"] == len(names), "running the seed again duplicated"
    web_id = registered["demo-web"]["id"]
    step("assets registered once", started)

    def incidents(status: str) -> list[dict[str, Any]]:
        listed = get(f"{api}/incidents?status={status}&size=100", key)["items"]
        return [item for item in listed if item["asset_id"] == web_id]

    def down() -> dict[str, Any] | None:
        opened = incidents("open")
        return opened[0] if opened and assets()["demo-web"]["state"] == "down" else None

    incident_id = wait_for("demo-web down with an open incident", down, 4 * CYCLE_S)["id"]
    step("demo-web is down, incident open", started)

    def recovered() -> bool:
        closed = any(item["id"] == incident_id for item in incidents("closed"))
        return closed and assets()["demo-web"]["state"] == "ok"

    wait_for("demo-web ok with the incident closed", recovered, 4 * CYCLE_S)
    step("demo-web is ok, incident closed", started)

    others = assets()
    for name in ("demo-port", "demo-ping"):
        assert others[name]["state"] == "ok", f"{name} is {others[name]['state']}"

    def webhooks() -> bool:
        received = set()
        for line in compose(project, "logs", "--no-log-prefix", "fake").splitlines():
            _, marker, body = line.partition("webhook received ")
            if marker:
                event = json.loads(body)
                if event["incident_id"] == incident_id:
                    received.add(event["event"])
        return received == {"incident.opened", "incident.recovered"}

    wait_for("both webhooks in the fake service log", webhooks, CYCLE_S)
    step("webhooks of both events received", started)

    def query(expression: str) -> list[dict[str, Any]]:
        answer = get(f"{prometheus}/api/v1/query?{urlencode({'query': expression})}")
        result: list[dict[str, Any]] = answer["data"]["result"]
        return result

    def value(expression: str) -> float:
        result = query(expression)
        return float(result[0]["value"][1]) if result else 0.0

    def scraped() -> bool:
        return (
            value('sum(up{job="api"})') == 1
            and value('sum(up{job="worker"})') == 2
            and value('sum(netmon_checks_total{result="failure"})') > 0
            and value('sum(netmon_webhooks_total{result="success"})') >= 2
        )

    wait_for("Prometheus values from the API and both workers", scraped, 30)
    step("Prometheus scrapes the API and 2 workers", started)

    token = b64encode(f"admin:{GRAFANA_PASSWORD}".encode()).decode()
    auth = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}

    def grafana_call(path: str, body: dict[str, Any] | None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        return get(f"{grafana}{path}", auth, data)

    verify_grafana(grafana_call, 30)
    step("Grafana returns data for the six panels through its data source", started)


def main() -> None:
    project = f"netmon-scenario-{uuid4().hex[:12]}"
    started = time.monotonic()
    failed = False
    try:
        step(f"starting project {project}", started)
        compose(
            project,
            *("up", "--detach", "--build", "--quiet-pull", "--wait", "--wait-timeout", "180"),
            *("--scale", "worker=2"),
            timeout=600,
        )
        step("stack is up", started)
        scenario(project, started)
    except BaseException:
        failed = True
        try:
            print(compose(project, "logs", "--tail", "15"), file=sys.stderr)
        except (OSError, subprocess.SubprocessError):
            pass
        raise
    finally:
        try:
            # "local" removes only the images built for this project.
            compose(project, "down", "--volumes", "--remove-orphans", "--rmi", "local")
            step("removed", started)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Failed to remove project {project}: {error}", file=sys.stderr)
            if not failed:
                raise


if __name__ == "__main__":
    main()
