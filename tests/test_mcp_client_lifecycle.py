"""Connection lifecycle of the synchronous MCP client, against a fake SDK client."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from ph_stocks_advisor.data.mcp_client import MCPClientError, _SyncMCPClient

pytestmark = pytest.mark.no_mcp_stub


class FakeServer:
    """Scripted stand-in for ``mcp.Client``."""

    def __init__(self) -> None:
        self.connect_delays: list[float] = []
        self.opened = 0
        self.closed = 0
        self.failures = 0

    def __call__(self, _url: str):
        server = self

        class Session:
            async def __aenter__(self):
                server.opened += 1
                delay = server.connect_delays.pop(0) if server.connect_delays else 0
                await asyncio.sleep(delay)
                return self

            async def __aexit__(self, *_exc):
                server.closed += 1

            async def call_tool(self, name, arguments):
                if name == "slow":
                    await asyncio.sleep(arguments["seconds"])
                if name == "flaky" and server.failures:
                    server.failures -= 1
                    raise ConnectionError("transport closed")
                return SimpleNamespace(is_error=False, structured_content={"result": name})

        return Session()


@pytest.fixture
def server(monkeypatch) -> FakeServer:
    import mcp

    fake = FakeServer()
    monkeypatch.setattr(mcp, "Client", fake)
    return fake


@pytest.fixture
def make_client():
    clients: list[_SyncMCPClient] = []

    def _make(**timeouts) -> _SyncMCPClient:
        # A unique URL names this test's threads.
        client = _SyncMCPClient(f"http://fake-{id(clients)}/", **timeouts)
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.close()


def _live_threads(client: _SyncMCPClient) -> int:
    return sum(t.name == f"mcp-client-{client._url}" for t in threading.enumerate())


def _wait_for(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def test_attempt_that_connects_late_cannot_poison_the_next_one(server, make_client):
    server.connect_delays = [0.3]
    client = make_client(connect_timeout=0.05)
    with pytest.raises(MCPClientError, match="Timed out"):
        client.call("ok", {})
    client._connect_timeout = 5
    time.sleep(0.4)  # the abandoned attempt would have connected by now
    assert client.call("ok", {}) == "ok"
    assert _live_threads(client) == 1


def test_timed_out_requests_do_not_leak_threads(server, make_client):
    client = make_client(connect_timeout=5, request_timeout=0.05)
    with pytest.raises(MCPClientError, match="failed after retry"):
        client.call("slow", {"seconds": 60})
    _wait_for(lambda: _live_threads(client) == 0)
    assert server.opened == server.closed == 2


def test_transport_failure_is_retried_on_a_new_session(server, make_client):
    server.failures = 1
    client = make_client(connect_timeout=5, request_timeout=5)
    assert client.call("flaky", {}) == "flaky"
    assert server.opened == 2


def test_failure_of_one_caller_leaves_other_calls_running(server, make_client):
    """Six specialists share the session; one bad call must not abort the rest."""
    client = make_client(connect_timeout=5, request_timeout=5)
    client.call("ok", {})
    results: list[str] = []
    other = threading.Thread(target=lambda: results.append(client.call("slow", {"seconds": 0.3})))
    other.start()
    time.sleep(0.1)
    server.failures = 1
    assert client.call("flaky", {}) == "flaky"
    other.join(timeout=5)
    assert results == ["slow"]
    assert server.opened == 2  # the slow call finished on its original session


def test_parallel_callers_share_one_connection(server, make_client):
    server.connect_delays = [0.1]
    client = make_client(connect_timeout=5, request_timeout=5)
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(client.call("ok", {}))) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert results == ["ok"] * 6
    assert server.opened == 1


def test_closed_client_reconnects_on_next_use(server, make_client):
    client = make_client(connect_timeout=5, request_timeout=5)
    client.call("ok", {})
    client.close()
    assert _live_threads(client) == 0
    assert client.call("ok", {}) == "ok"


def test_timeout_error_names_its_cause(server, make_client):
    """``str(TimeoutError())`` is empty, which used to leave the reason blank."""
    client = make_client(connect_timeout=5, request_timeout=0.05)
    with pytest.raises(MCPClientError, match="failed after retry: .*Timeout"):
        client.call("slow", {"seconds": 60})


def test_late_joiner_keeps_its_own_connect_timeout(server, make_client):
    server.connect_delays = [0.6]
    client = make_client(connect_timeout=0.4, request_timeout=5)
    outcome: list[object] = []

    def _first() -> None:
        try:
            outcome.append(client.call("ok", {}))
        except MCPClientError as exc:
            outcome.append(exc)

    first = threading.Thread(target=_first)
    first.start()
    time.sleep(0.25)
    assert client.call("ok", {}) == "ok"  # joined the attempt the first caller then gave up on
    first.join(timeout=5)
    assert "Timed out" in str(outcome[0])
