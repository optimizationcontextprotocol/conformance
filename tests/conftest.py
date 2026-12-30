from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVERS = ROOT / "examples" / "servers"
ROUTING_VEHICLES = ROOT / "problems" / "routing.vehicles" / "0.3.0"
sys.path.insert(0, str(SERVERS))

import http_server  # noqa: E402

from ocp_conformance import package  # noqa: E402


@contextmanager
def running_http(fault: str | None = None, jobs: str = "optional") -> Iterator[str]:
    """Run the HTTP test server on a free loopback port and yield its base URL."""
    server = http_server.make_server(fault, jobs=jobs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def running_mcp_http(fault: str | None = None, jobs: str = "optional") -> Iterator[str]:
    """Run the MCP test server over Streamable HTTP on a free loopback port and yield its endpoint's URL."""
    import socket

    import mcp_server
    import uvicorn

    sock = socket.create_server(("127.0.0.1", 0))
    app = mcp_server.streamable_http_app(mcp_server.make_server(fault, jobs))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        while not server.started:
            assert thread.is_alive(), "the MCP test server did not start"
            threading.Event().wait(0.01)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


def mcp_command(fault: str | None = None, jobs: str = "optional") -> list[str]:
    """The command that starts the MCP test server on stdio."""
    return [sys.executable, str(SERVERS / "mcp_server.py"), "--jobs", jobs, *(["--fault", fault] if fault else [])]


@pytest.fixture(scope="session")
def routing_vehicles() -> package.Package:
    return package.load(ROUTING_VEHICLES)
