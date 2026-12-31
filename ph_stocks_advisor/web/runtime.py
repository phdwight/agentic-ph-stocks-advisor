"""Shared web runtime dependency container and Redis inflight-lock helpers.

Keeping these definitions in a flat leaf module breaks circular imports
between ``web.app`` and the route modules (``meta_routes``, ``analysis_routes``,
``portfolio_routes``) and gives Celery tasks and web routes one source of truth
for Redis inflight-lock keys.
"""

from __future__ import annotations

import hashlib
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
INFLIGHT_TTL = 10 * 60  # 10 minutes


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


def set_chained_base_inflight(r: Any, symbol: str, task_id: str) -> None:
    """Record a chained base analysis task and its reverse cancel lookup."""
    r.set(f"{INFLIGHT_PREFIX}{symbol}", task_id, ex=INFLIGHT_TTL)
    register_base_inflight_task(r, symbol, task_id)


def clear_base_inflight(r: Any, symbol: str, task_id: str | None = None) -> None:
    """Delete the per-symbol inflight lock and optional reverse task mapping."""
    keys = [f"{INFLIGHT_PREFIX}{symbol}"]
    if task_id:
        keys.append(f"{INFLIGHT_TASK_PREFIX}{task_id}")
    r.delete(*keys)


def clear_base_inflight_by_task(r: Any, task_id: str) -> None:
    """Clear the inflight lock associated with *task_id* via reverse lookup."""
    reverse_key = f"{INFLIGHT_TASK_PREFIX}{task_id}"
    symbol = r.get(reverse_key)
    if symbol:
        r.delete(f"{INFLIGHT_PREFIX}{symbol}", reverse_key)


def set_portfolio_inflight(r: Any, user_id: str, symbol: str, task_id: str) -> None:
    """Mark a user's portfolio analysis for *symbol* as in flight."""
    r.set(f"{PORTFOLIO_INFLIGHT_PREFIX}{user_id}:{symbol}", task_id, ex=INFLIGHT_TTL)


def get_portfolio_inflight(r: Any, user_id: str, symbol: str) -> str | None:
    """Return the active portfolio task ID for ``(user_id, symbol)``, if any."""
    val = r.get(f"{PORTFOLIO_INFLIGHT_PREFIX}{user_id}:{symbol}")
    return str(val) if val else None


def clear_portfolio_inflight(r: Any, user_id: str, symbol: str) -> None:
    """Clear the in-flight portfolio marker for ``(user_id, symbol)``."""
    r.delete(f"{PORTFOLIO_INFLIGHT_PREFIX}{user_id}:{symbol}")
