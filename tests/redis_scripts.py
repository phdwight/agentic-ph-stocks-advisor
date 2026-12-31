"""Emulation of the application's Lua scripts for in-memory Redis doubles.

Dispatching on the real script constants (rather than guessing from the
argument count) means a new script fails loudly here instead of silently
behaving like the quota reservation.
"""

from __future__ import annotations

from typing import Any


def run_script(fake: Any, script: str, numkeys: int, *args: Any) -> Any:
    """Execute *script* against *fake* (a double exposing ``get``/``set``/``delete``/``incr``/``decr``)."""
    from ph_stocks_advisor.web import llm_keys_routes, rate_limit, runtime

    assert numkeys == 1
    key = args[0]
    if script in (rate_limit._RESERVE_LUA, llm_keys_routes._VERIFY_RATE_LIMIT_LUA):
        limit = int(args[1])
        current = int(fake._store.get(key, 0))
        ttls = getattr(fake, "_ttls", None)
        if current >= limit:
            if ttls is not None:
                ttls.setdefault(key, int(args[2]))
            return [0, current]
        new = fake.incr(key)
        if ttls is not None:
            ttls.setdefault(key, int(args[2]))
        return [1, new]
    if script == rate_limit._RELEASE_LUA:
        current = int(fake._store.get(key, 0))
        return fake.decr(key) if current > 0 else 0
    if script == runtime._CLEAR_IF_OWNER_LUA:
        if str(fake._store.get(key)) != str(args[1]):
            return 0
        fake.delete(key)
        return 1
    raise AssertionError(f"Unexpected Lua script: {script[:80]!r}")
