"""Shared web runtime dependency container and Redis inflight-lock helpers.

Keeping these definitions in a flat leaf module breaks circular imports
between ``web.app`` and the route modules (``meta_routes``, ``analysis_routes``,
``portfolio_routes``) and gives Celery tasks and web routes one source of truth
for Redis inflight-lock keys.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ph_stocks_advisor.infra.config import Settings
    from ph_stocks_advisor.infra.repository import AbstractReportRepository

# Philippine Stock Exchange timezone (UTC+8).
PHT = timezone(timedelta(hours=8))
# Daily cutoff hour in PHT — reports generated before this are stale.
CUTOFF_HOUR_PHT = 15  # 3:00 PM

# Redis key prefixes and TTL for in-flight analysis dedup locks.
INFLIGHT_PREFIX = "analysis:inflight:"
INFLIGHT_TASK_PREFIX = "analysis:task:"
PORTFOLIO_INFLIGHT_PREFIX = "portfolio:inflight:"
PORTFOLIO_CHAIN_PREFIX = "portfolio:chain:"
INFLIGHT_TTL = 10 * 60  # 10 minutes

# Shown for failures that are not the user's to fix. The exception text itself
# (host names, SQL, file paths) belongs in the log, not in a browser.
UNEXPECTED_FAILURE_MESSAGE = "Analysis failed unexpectedly. Please try again in a moment."


@dataclass(frozen=True)
class WebDeps:
    """Explicit runtime dependencies injected into web route modules."""

    get_settings: Callable[[], Settings]
    get_repository: Callable[[], AbstractReportRepository]
    get_redis: Callable[[], Any]
    is_market_open: Callable[[], bool]
    next_close_label: Callable[[], str]
    next_trading_close: Callable[[], datetime]
    is_past_cutoff: Callable[[], bool]
    last_cutoff: Callable[[], datetime]
    next_cutoff: Callable[[], datetime]
    cutoff_label: Callable[[], str]
    is_report_fresh: Callable[..., bool]
    app_version: Callable[[], str]
    asset_rev: Callable[[], str]
    render_markdown_html: Callable[[str], str]
    reserve_quota: Callable[[Any, str, int], tuple[bool, int]]
    release_quota: Callable[[Any, str], Any]
    get_remaining_quota: Callable[[Any, str, int], int]


def inflight_scope_for_analysis(
    symbol: str,
    *,
    key_owner: str | None = None,
    expected_provider: str | None = None,
) -> str:
    """Return the Redis inflight-lock scope key for an analysis request.

    App Default runs share ``symbol`` so concurrent requests coalesce. BYOK
    runs are scoped by hashed owner + provider so private-key failures or
    provider choices never leak across users or mix with App Default runs.
    """
    if expected_provider is not None and key_owner:
        from ph_stocks_advisor.infra.repository import normalize_key_owner

        owner_norm = normalize_key_owner(key_owner)
        owner_hash = hashlib.sha256(owner_norm.encode("utf-8")).hexdigest()[:16]
        prov = expected_provider.strip().lower()
        return f"{symbol}:byok:{owner_hash}:{prov}"
    return symbol


# Delete the lock only while it still belongs to the caller's task. Without the
# ownership check a slow task whose lock expired would delete the lock of the
# newer task that replaced it, letting a third duplicate run start.
_CLEAR_IF_OWNER_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def _clear_if_owner(r: Any, key: str, task_id: str) -> None:
    """Atomically delete *key* only when it still holds *task_id*."""
    r.eval(_CLEAR_IF_OWNER_LUA, 1, key, task_id)


def claim_base_inflight(r: Any, symbol: str, task_id: str) -> bool:
    """Atomically claim the per-symbol inflight analysis lock via ``SET NX``."""
    return bool(r.set(f"{INFLIGHT_PREFIX}{symbol}", task_id, nx=True, ex=INFLIGHT_TTL))


def get_base_inflight(r: Any, symbol: str) -> str | None:
    """Return the active task ID for *symbol*, if an analysis is in flight."""
    val = r.get(f"{INFLIGHT_PREFIX}{symbol}")
    return str(val) if val else None


def register_base_inflight_task(r: Any, symbol: str, task_id: str) -> None:
    """Store the reverse ``task_id -> symbol`` mapping for O(1) cancellation."""
    r.set(f"{INFLIGHT_TASK_PREFIX}{task_id}", symbol, ex=INFLIGHT_TTL)


def clear_base_inflight(r: Any, symbol: str, task_id: str | None = None) -> None:
    """Release the inflight lock, and the reverse mapping when *task_id* is given.

    With a *task_id* the lock is only released if that task still owns it.
    """
    lock_key = f"{INFLIGHT_PREFIX}{symbol}"
    if task_id is None:
        r.delete(lock_key)
        return
    _clear_if_owner(r, lock_key, task_id)
    r.delete(f"{INFLIGHT_TASK_PREFIX}{task_id}")


def clear_base_inflight_by_task(r: Any, task_id: str) -> None:
    """Clear the inflight lock associated with *task_id* via reverse lookup."""
    reverse_key = f"{INFLIGHT_TASK_PREFIX}{task_id}"
    symbol = r.get(reverse_key)
    if symbol:
        clear_base_inflight(r, str(symbol), task_id)


def claim_portfolio_inflight(r: Any, user_id: str, symbol: str, task_id: str) -> bool:
    """Atomically mark a user's portfolio analysis for *symbol* as in flight.

    Returns ``False`` when one is already running (e.g. a double click).
    """
    return bool(r.set(f"{PORTFOLIO_INFLIGHT_PREFIX}{user_id}:{symbol}", task_id, nx=True, ex=INFLIGHT_TTL))


def register_portfolio_chain(r: Any, base_task_id: str, user_id: str, symbol: str, portfolio_task_id: str) -> None:
    """Remember which portfolio marker depends on *base_task_id*.

    Cancelling the base run also stops the linked portfolio task from ever
    starting, so nothing else would remove its marker before the TTL.
    """
    r.set(
        f"{PORTFOLIO_CHAIN_PREFIX}{base_task_id}",
        json.dumps([user_id, symbol, portfolio_task_id]),
        ex=INFLIGHT_TTL,
    )


def clear_portfolio_chain(r: Any, base_task_id: str) -> tuple[str, str] | None:
    """Drop the portfolio marker that was waiting on a cancelled *base_task_id*.

    Returns ``(symbol, portfolio_task_id)`` of the run that will never start.
    """
    key = f"{PORTFOLIO_CHAIN_PREFIX}{base_task_id}"
    raw = r.get(key)
    if not raw:
        return None
    user_id, symbol, portfolio_task_id = json.loads(raw)
    clear_portfolio_inflight(r, user_id, symbol, portfolio_task_id)
    r.delete(key)
    return symbol, portfolio_task_id


def get_portfolio_inflight(r: Any, user_id: str, symbol: str) -> str | None:
    """Return the active portfolio task ID for ``(user_id, symbol)``, if any."""
    val = r.get(f"{PORTFOLIO_INFLIGHT_PREFIX}{user_id}:{symbol}")
    return str(val) if val else None


def clear_portfolio_inflight(r: Any, user_id: str, symbol: str, task_id: str) -> None:
    """Clear the in-flight portfolio marker while *task_id* still owns it."""
    _clear_if_owner(r, f"{PORTFOLIO_INFLIGHT_PREFIX}{user_id}:{symbol}", task_id)
