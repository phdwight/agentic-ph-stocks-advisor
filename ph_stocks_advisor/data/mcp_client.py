"""
Synchronous client for the PH Stocks Advisor MCP server.

The official ``mcp`` Python SDK is async-only. The advisor codebase calls its
data tools synchronously (e.g. inside LangGraph nodes that run in a thread
pool), so this module wraps an async ``ClientSession`` running on a
dedicated background event-loop thread, exposing a simple sync ``call``
method.

A single persistent session is kept open for the lifetime of the process to
avoid the MCP initialisation handshake overhead on every call.

Single Responsibility: protocol/transport details only — knows nothing about
which tools exist or what they return. Callers (``data/tools.py``) are
responsible for deserialising the structured-content payload back into the
appropriate Pydantic model.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import threading
import time
from typing import Any

from ph_stocks_advisor.data.clients.dragonfi import SymbolNotFoundError

logger = logging.getLogger(__name__)


# Marker prefix the server attaches to ``SymbolNotFoundError`` messages so we
# can re-raise the original exception type on the client side.
_SYMBOL_NOT_FOUND_PREFIX = "SymbolNotFoundError: "


def _env_float(name: str, default: float) -> float:
    """Read a positive float from the environment, falling back on errors."""
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid float for %s=%r, using default %s", name, raw, default)
        return default
    return value if value > 0 else default


class MCPClientError(RuntimeError):
    """Raised when an MCP tool call fails for a non-business reason."""


def _describe(exc: BaseException | None) -> str:
    """Text for an error; timeouts and cancellations have no message of their own."""
    return "" if exc is None else str(exc) or type(exc).__name__


class _Connection:
    """One connection attempt: a native thread owning its loop and session.

    Everything belonging to an attempt lives here rather than on the client,
    so an attempt that finishes connecting after its caller gave up can only
    affect itself — never the attempt that replaced it.

    Needs real OS threads: do not use it in a process whose ``threading`` is
    monkey-patched by gevent (the web workers never call the MCP server).
    """

    def __init__(self, url: str) -> None:
        self._url = url
        self.pid = os.getpid()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.session: Any = None
        self.error: BaseException | None = None
        self.ready = threading.Event()  # connected, or failed to
        self._stop: asyncio.Event | None = None
        self._main_task: asyncio.Task | None = None
        self._calls: set[asyncio.Task] = set()
        self._retired = False
        self._drain_seconds = 0.0
        self.thread = threading.Thread(target=self._run, name=f"mcp-client-{url}", daemon=True)
        self.thread.start()

    @property
    def retired(self) -> bool:
        """True once some caller asked this connection to shut down."""
        return self._retired

    @property
    def finished(self) -> bool:
        """True once the session is gone and this connection cannot serve calls."""
        return self.ready.is_set() and self.session is None

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except BaseException as exc:  # thread-level guard: report, never print a traceback
            self.error = exc
        finally:
            self.session = None
            self.ready.set()

    async def _serve(self) -> None:
        """Hold the session open until retired.

        Entering and leaving the client context in this single task matters:
        its transport uses cancel scopes that must be exited by the task that
        entered them.
        """
        from mcp import Client

        self._stop = asyncio.Event()
        self._main_task = asyncio.current_task()
        self.loop = asyncio.get_running_loop()
        if self._retired:
            return
        async with Client(self._url) as session:
            self.session = session
            self.ready.set()
            logger.info("MCP client session initialised against %s", self._url)
            await self._stop.wait()
            if self._calls and self._drain_seconds > 0:
                await asyncio.wait(set(self._calls), timeout=self._drain_seconds)

    async def track(self, coro: Any) -> Any:
        """Await *coro* while recording it, so retirement can let it finish."""
        task = asyncio.current_task()
        assert task is not None
        self._calls.add(task)
        try:
            return await coro
        finally:
            self._calls.discard(task)

    def retire(self, *, drain_seconds: float = 0.0) -> None:
        """Ask the owning thread to shut down; calls in flight get *drain_seconds* to finish."""
        self._drain_seconds = drain_seconds
        self._retired = True
        loop = self.loop
        if loop is None or self.pid != os.getpid():
            return  # not running yet (``_serve`` sees ``_retired``), or owned by a parent process

        def _signal() -> None:
            if self.session is not None and self._stop is not None:
                self._stop.set()
            elif self._main_task is not None:
                self._main_task.cancel()

        try:
            loop.call_soon_threadsafe(_signal)
        except RuntimeError:  # loop already closed
            logger.debug("MCP connection to %s was already closed", self._url)


class _SyncMCPClient:
    """Thread-safe synchronous façade over an async MCP client session.

    Concurrent callers share one :class:`_Connection`. ``call`` blocks the
    caller until the coroutine completes on that connection's loop.
    """

    def __init__(self, url: str, *, request_timeout: float | None = None, connect_timeout: float | None = None) -> None:
        self._url = url
        self._request_timeout = (
            request_timeout if request_timeout is not None else _env_float("MCP_REQUEST_TIMEOUT", 60.0)
        )
        self._connect_timeout = (
            connect_timeout if connect_timeout is not None else _env_float("MCP_CONNECT_TIMEOUT", 60.0)
        )
        self._conn: _Connection | None = None
        self._lock = threading.Lock()
        self._atexit_registered = False
        self._owner_pid = os.getpid()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def _thread(self) -> threading.Thread | None:
        return self._conn.thread if self._conn else None

    @property
    def _loop(self) -> asyncio.AbstractEventLoop | None:
        return self._conn.loop if self._conn else None

    @property
    def _session(self) -> Any:
        return self._conn.session if self._conn else None

    def _discard(self, conn: _Connection) -> None:
        """Retire *conn*, unless another caller has already replaced it.

        Other callers may still be waiting on answers over *conn*, so they get
        a full request timeout to finish.
        """
        with self._lock:
            if self._conn is not conn:
                return
            self._conn = None
        conn.retire(drain_seconds=self._request_timeout)

    def _ensure_started(self) -> _Connection:
        """Return a connected :class:`_Connection`, opening one if needed."""
        deadline = time.monotonic() + self._connect_timeout
        while True:
            conn = self._join_or_open()
            # Wait outside the lock so parallel callers share this one attempt
            # instead of queueing up a full connect timeout each.
            if not conn.ready.wait(timeout=max(0.0, deadline - time.monotonic())):
                self._discard(conn)
                raise MCPClientError(
                    f"Timed out after {self._connect_timeout}s waiting for MCP session to initialise "
                    f"against {self._url}"
                )
            if conn.session is not None:
                return conn
            if conn.retired and time.monotonic() < deadline:
                continue  # another caller ran out of time on this attempt; this one has some left
            self._discard(conn)
            raise MCPClientError(
                f"Failed to connect to MCP server at {self._url}: {_describe(conn.error) or 'connection closed'}"
            )

    def _join_or_open(self) -> _Connection:
        """Return the current connection attempt, starting one if there is none."""
        with self._lock:
            # Detect fork (e.g. Celery prefork worker): the inherited loop
            # thread does not survive ``os.fork()`` so any prior session
            # state in this process is dead. Discard and rebuild.
            if self._owner_pid != os.getpid():
                logger.info(
                    "MCP client detected fork (owner_pid=%s, current_pid=%s); rebuilding session",
                    self._owner_pid,
                    os.getpid(),
                )
                self._conn = None
                self._owner_pid = os.getpid()
            if self._conn is not None and self._conn.finished:
                self._conn = None
            if self._conn is None:
                self._conn = _Connection(self._url)
            conn = self._conn
            if not self._atexit_registered:
                atexit.register(self.close)
                self._atexit_registered = True
            return conn

    def close(self) -> None:
        """Shut the connection down and wait briefly for its thread to exit."""
        with self._lock:
            conn, self._conn = self._conn, None
            if self._atexit_registered:
                atexit.unregister(self.close)
                self._atexit_registered = False
        if conn is None or conn.pid != os.getpid():
            return
        conn.retire()
        conn.thread.join(timeout=5)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def call(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """Invoke an MCP tool and return its structured payload.

        Returns the tool's structured content (``dict`` for Pydantic-model
        tools, ``str`` / primitive for scalar tools). Raises
        :class:`SymbolNotFoundError` when the server reports a missing
        symbol, or :class:`MCPClientError` for any other failure.

        Transparently rebuilds the underlying session once if the previous
        one was torn down (e.g. server restart, transport error).
        """
        last_error: BaseException | None = None
        for attempt in range(2):
            conn = self._ensure_started()
            request = conn.track(self._call_async(conn.session, tool_name, arguments))
            future = None
            try:
                assert conn.loop is not None
                future = asyncio.run_coroutine_threadsafe(request, conn.loop)
                return future.result(timeout=self._request_timeout)
            except SymbolNotFoundError:
                raise
            except MCPClientError:
                raise
            except Exception as exc:
                if future is None:
                    request.close()  # the loop closed before the request was scheduled
                else:
                    future.cancel()  # stop a timed-out request instead of leaving it running
                last_error = exc
                logger.warning(
                    "MCP tool %r failed on attempt %d (%s); rebuilding session",
                    tool_name,
                    attempt + 1,
                    _describe(exc),
                )
                self._discard(conn)
        raise MCPClientError(f"MCP tool {tool_name!r} failed after retry: {_describe(last_error)}")

    @staticmethod
    async def _call_async(session: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        result = await session.call_tool(tool_name, arguments)

        is_error = bool(getattr(result, "is_error", getattr(result, "isError", False)))
        if is_error:
            message = _extract_text(result)
            # The marker may not be at position 0: the MCP framework wraps
            # tool errors (mcp>=1.28 prefixes "Error executing tool <name>: "),
            # so search for the marker anywhere. A startswith() check here
            # silently broke not-found handling after the 1.28 upgrade —
            # rejections crashed the worker instead of raising
            # SymbolNotFoundError.
            if _SYMBOL_NOT_FOUND_PREFIX in message:
                raise SymbolNotFoundError(message.split(_SYMBOL_NOT_FOUND_PREFIX, 1)[1])
            raise MCPClientError(f"MCP tool {tool_name!r} failed: {message}")

        # MCPServer returns Pydantic models / dicts as ``structured_content``.
        structured = getattr(result, "structured_content", None)
        if structured is None:
            structured = getattr(result, "structuredContent", None)
        if structured is not None:
            # MCPServer wraps non-object return types under a ``result`` key.
            if isinstance(structured, dict) and set(structured.keys()) == {"result"}:
                return structured["result"]
            return structured

        # Fallback: text content (scalar tools).
        return _extract_text(result)


def _extract_text(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Module-level singleton accessor
# ---------------------------------------------------------------------------

_client: _SyncMCPClient | None = None
_client_lock = threading.Lock()


class MCPNotConfiguredError(RuntimeError):
    """Raised when ``MCP_SERVER_URL`` is not configured.

    The advisor depends entirely on the MCP server for market data — there
    is no in-process fallback. A missing ``MCP_SERVER_URL`` is therefore a
    hard configuration error, not a recoverable condition.
    """


def get_client(url: str | None = None) -> _SyncMCPClient:
    """Return the shared MCP client.

    The URL is read from ``settings.mcp_server_url`` when not supplied.
    Raises :class:`MCPNotConfiguredError` when the URL is empty so callers
    fail fast with a clear, actionable message instead of silently doing
    the wrong thing.
    """
    if url is None:
        from ph_stocks_advisor.infra.config import get_settings

        url = get_settings().mcp_server_url

    if not url:
        raise MCPNotConfiguredError(
            "MCP_SERVER_URL is not set. The advisor requires the PH Stocks "
            "Advisor MCP server for all market-data calls. Start the MCP "
            "service (e.g. via docker compose) and set "
            "MCP_SERVER_URL=http://mcp:8000/mcp/ (or the appropriate URL)."
        )

    global _client
    with _client_lock:
        # Detect fork: a singleton inherited from a parent process has a
        # dead loop thread and must be discarded.
        if _client is not None and _client._owner_pid != os.getpid():
            logger.info(
                "Discarding MCP client inherited from parent process (owner_pid=%s, current_pid=%s)",
                _client._owner_pid,
                os.getpid(),
            )
            _client = None
        if _client is None or _client._url != url:
            if _client is not None:
                _client.close()
            _client = _SyncMCPClient(url)
        return _client


def reset_client() -> None:
    """Reset the singleton — primarily for tests."""
    global _client
    with _client_lock:
        if _client is not None:
            _client.close()
        _client = None
