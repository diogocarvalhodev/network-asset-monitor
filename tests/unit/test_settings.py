import os
import subprocess
import sys
from ipaddress import ip_network

import pytest

from app.settings import allowed_private_networks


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
