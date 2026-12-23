"""A real Uvicorn: what it logs, and raw request paths that test clients would normalize."""

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Event, Thread

import pytest

KEY = "synthetic-test-key-0123456789"
MARKER = "synthetic-url-marker"
COMMANDS = {
    "command line": ["-m", "uvicorn", "app.api.main:app", "--port", "0"],
    # Here the application is imported before Uvicorn configures logging.
    "programmatic": [
        "-c",
        "import uvicorn; from app.api.main import app; uvicorn.run(app, port=0)",
    ],
}


@contextmanager
def server(command: list[str]) -> Iterator[tuple[HTTPConnection, list[str]]]:
    """Run the API on a free loopback port; the list holds all its output after exit."""
    env = os.environ | {
        "API_KEY": KEY,
        # Never reached: the requests here stop before the database.
        "DATABASE_URL": "postgresql+psycopg://demo:demo_password@127.0.0.1:1/netmon",
        "ALLOWED_PRIVATE_NETWORKS": "",
        "PYTHONUNBUFFERED": "1",
    }
    process = subprocess.Popen(
        [sys.executable, *command],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    output: list[str] = []
    ready = Event()

    def drain() -> None:
        # Read all along: a full pipe would block the server.
        assert process.stdout is not None
        for line in process.stdout:
            output.append(line)
            if "Uvicorn running on" in line:
                ready.set()
        ready.set()  # the process ended

    reader = Thread(target=drain)
    reader.start()
    try:
        assert ready.wait(30), "".join(output)
        started = next((line for line in output if "Uvicorn running on" in line), None)
        assert started is not None, "".join(output)
        port = int(started.split("http://127.0.0.1:")[1].split()[0])
        connection = HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            yield connection, output
        finally:
            connection.close()
    finally:
        process.terminate()
        process.wait(timeout=10)
        reader.join(timeout=10)


def status(
    connection: HTTPConnection, method: str, path: str, headers: dict[str, str] | None = None
) -> int:
    connection.request(method, path, headers=headers or {})
    response = connection.getresponse()
    response.read()
    return response.status


@pytest.mark.parametrize("command", COMMANDS.values(), ids=COMMANDS.keys())
def test_urls_are_not_logged(command: list[str]) -> None:
    with server(command) as (connection, output):
        query = f"?X-API-Key={KEY}&target=https%3A%2F%2F{MARKER}.invalid"
        assert status(connection, "GET", f"/assets{query}") == 401
        assert status(connection, "GET", f"/{MARKER}/{KEY}") == 401
        assert status(connection, "GET", f"/health{query}") == 200
        assert status(connection, "POST", f"/assets{query}", {"X-API-Key": KEY}) == 422

    log = "".join(output)
    assert "Uvicorn running on" in log
    assert KEY not in log and MARKER not in log
    assert "/assets" not in log and "/health" not in log


def test_path_and_method_variants_require_the_key() -> None:
    paths = [
        "/assets",
        "/assets/",
        "//assets",
        "/%61ssets",
        "/ASSETS",
        "/assets/1",
        "/assets/1/",
        "/assets/../assets",
        "/health/",
        "//health",
        "/health/../assets",
        "/docs/../assets",
        "/openapi.json/../incidents",
        "/incidents?status=/health",
    ]
    with server(COMMANDS["command line"]) as (connection, _):
        for method in ("GET", "POST", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            for path in paths:
                assert status(connection, method, path) == 401, (method, path)
