"""The Grafana check of the automated scenario, without Docker."""

import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest

from app.checks.policy import CheckKind
from app.domain.state import State
from app.worker.metrics import WorkerMetrics
from scripts.scenario import verify_grafana

ROOT = Path(__file__).resolve().parents[2]


def dashboard() -> dict[str, Any]:
    text = (ROOT / "grafana/dashboards/monitor.json").read_text(encoding="utf-8")
    result: dict[str, Any] = json.loads(text)
    return result


def frames(*values: float | None) -> dict[str, Any]:
    fields = [{"type": "time"}, {"type": "number"}]
    data = {"values": [list(range(len(values))), list(values)]}
    return {"schema": {"fields": fields}, "data": data}


class FakeGrafana:
    def __init__(self, board: dict[str, Any], *answer: dict[str, Any]) -> None:
        self.board = board
        self.answer = list(answer)
        self.queries: list[dict[str, Any]] = []

    def __call__(self, path: str, body: dict[str, Any] | None) -> Any:
        if path == "/api/datasources/uid/prometheus":
            return {"type": "prometheus", "url": "http://nowhere.invalid"}
        if path == "/api/dashboards/uid/netmon":
            return {"dashboard": self.board}
        assert path == "/api/ds/query" and body is not None
        (query,) = body["queries"]
        self.queries.append(query)
        return {"results": {query["refId"]: {"status": 200, "frames": self.answer}}}


def test_provisioned_dashboard_with_data_passes() -> None:
    grafana = FakeGrafana(dashboard(), frames(None, 0.0))
    verify_grafana(grafana, 0)
    assert len(grafana.queries) == 6


@pytest.mark.parametrize(
    "answer",
    [(), (frames(),), (frames(None, None),), (frames(float("nan"), float("inf")),)],
    ids=["no frames", "empty series", "nulls", "not finite"],
)
def test_answer_without_a_finite_sample_fails(answer: tuple[dict[str, Any], ...]) -> None:
    with pytest.raises(TimeoutError):
        verify_grafana(FakeGrafana(dashboard(), *answer), 0)


def test_broken_data_source_fails() -> None:
    class Broken(FakeGrafana):
        def __call__(self, path: str, body: dict[str, Any] | None) -> Any:
            if path == "/api/ds/query":
                raise HTTPError(path, 502, "Bad Gateway", None, None)  # type: ignore[arg-type]
            return super().__call__(path, body)

    with pytest.raises(TimeoutError):
        verify_grafana(Broken(dashboard()), 0)


@pytest.mark.parametrize("damage", ["no panels", "missing panel", "no targets", "other source"])
def test_damaged_dashboard_fails(damage: str) -> None:
    board = dashboard()
    if damage == "no panels":
        board["panels"] = []
    elif damage == "missing panel":
        board["panels"].pop()
    elif damage == "no targets":
        board["panels"][0]["targets"] = []
    else:
        board["panels"][0]["targets"][0]["datasource"] = {"uid": "other"}
    with pytest.raises(AssertionError):
        verify_grafana(FakeGrafana(board, frames(1.0)), 0)


def overrides(panel_id: int) -> dict[str, dict[str, Any]]:
    panel = next(panel for panel in dashboard()["panels"] if panel["id"] == panel_id)
    return {
        item["matcher"]["options"]: {prop["id"]: prop["value"] for prop in item["properties"]}
        for item in panel["fieldConfig"]["overrides"]
    }


def test_every_webhook_result_has_its_own_color_and_only_success_is_green() -> None:
    metrics = WorkerMetrics().webhooks.collect()
    results = {sample.labels["result"] for metric in metrics for sample in metric.samples}
    colors = {name: value["color"]["fixedColor"] for name, value in overrides(6).items()}
    assert colors.keys() == results
    assert [name for name, color in colors.items() if "green" in color] == ["success"]
    assert len(set(colors.values())) == len(colors)


def metric_results(name: str) -> set[str]:
    metrics = getattr(WorkerMetrics(), name).collect()
    return {sample.labels["result"] for metric in metrics for sample in metric.samples}


@pytest.mark.parametrize(
    "panel_id,values",
    [
        (1, {state.value for state in State}),
        (3, metric_results("checks")),
        (4, {kind.value for kind in CheckKind}),
        (6, metric_results("webhooks")),
    ],
    ids=["states", "check results", "check kinds", "webhook results"],
)
def test_every_series_has_its_own_display_name(panel_id: int, values: set[str]) -> None:
    names = {series: props.get("displayName") for series, props in overrides(panel_id).items()}
    assert names.keys() == values
    assert all(names.values())
    assert len(set(names.values())) == len(names)


def test_current_state_panels_use_instant_queries() -> None:
    for panel in dashboard()["panels"]:
        current = panel["type"] == "stat"
        for target in panel["targets"]:
            assert (target["instant"], target["range"]) == (current, not current)
