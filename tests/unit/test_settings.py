import os
import subprocess
import sys
from ipaddress import ip_network

import pytest

from app.settings import (
    allowed_private_networks,
    api_key,
    worker_concurrency,
    worker_metrics_port,
    worker_poll_interval_s,
)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_private_network_by_default(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    monkeypatch.delenv("ALLOWED_PRIVATE_NETWORKS", raising=False)
    if value is not None:
        monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", value)

    assert allowed_private_networks() == ()


def test_reads_private_subnets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", "10.20.0.0/24, fd12:3456:789a::/64")

    assert allowed_private_networks() == (
        ip_network("10.20.0.0/24"),
        ip_network("fd12:3456:789a::/64"),
    )


@pytest.mark.parametrize(
    "value",
    [
        "invalid",
        "10.0.0.0/8,",
        "10.0.0.1/8",
        "0.0.0.0/0",
        "::/0",
        "172.16.0.0/11",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "8.8.8.0/24",
        "::1/128",
        "fe80::/10",
        "::ffff:10.0.0.0/104",
    ],
)
def test_rejects_anything_but_private_subnets(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", value)

    with pytest.raises(ValueError, match="ALLOWED_PRIVATE_NETWORKS"):
        allowed_private_networks()


def test_invalid_value_prevents_startup() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import app.api.main"],
        env=os.environ | {"ALLOWED_PRIVATE_NETWORKS": "0.0.0.0/0"},
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "ALLOWED_PRIVATE_NETWORKS" in result.stderr


@pytest.mark.parametrize(
    ("name", "read", "default", "maximum"),
    [
        ("WORKER_CONCURRENCY", worker_concurrency, 8, 32),
        ("WORKER_POLL_INTERVAL_S", worker_poll_interval_s, 1, 60),
        ("WORKER_METRICS_PORT", worker_metrics_port, 9100, 65535),
    ],
)
def test_worker_settings(monkeypatch, name, read, default, maximum):
    monkeypatch.delenv(name, raising=False)
    assert read() == default
    for value in (1, maximum):
        monkeypatch.setenv(name, str(value))
        assert read() == value
    for value in ("0", "-1", str(maximum + 1), "1.5", "nan", ""):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError, match=name):
            read()


def test_worker_prevents_startup_with_invalid_network_policy() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "app.worker"],
        env=os.environ
        | {
            "ALLOWED_PRIVATE_NETWORKS": "0.0.0.0/0",
            "WORKER_CONCURRENCY": "8",
            "WORKER_POLL_INTERVAL_S": "1",
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "ALLOWED_PRIVATE_NETWORKS" in result.stderr


@pytest.mark.parametrize(
    "value", ["", "x" * 15, " " + "x" * 16, "x" * 16 + "\n", "chave-inválida-000000"]
)
def test_refuses_weak_api_key_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("API_KEY", value)

    with pytest.raises(ValueError) as error:
        api_key()

    assert not value or value not in str(error.value)


def test_reads_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_KEY", "x" * 16)

    assert api_key() == "x" * 16
