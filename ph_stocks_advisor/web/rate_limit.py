"""
Per-user daily analysis rate limiting.

Single Responsibility: this module only manages the daily counter
for analysis requests per user.  It uses Redis for atomic counting
with automatic expiry at the next 3:00 PM PHT cutoff.

Dependency Inversion: callers pass in a Redis client and limit value
rather than importing concrete settings directly.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import redis as redis_lib

logger = logging.getLogger(__name__)

# Philippine Stock Exchange timezone (UTC+8).
_PHT = timezone(timedelta(hours=8))
# Daily cutoff hour in PHT — counters reset at this hour.
_CUTOFF_HOUR_PHT = 15  # 3:00 PM

# Redis key prefix for daily analysis counters.
_RATE_LIMIT_PREFIX = "ratelimit:analyse:"

# Lua script: atomically check the counter and conditionally INCR.
# Returns {1, new_count} when allowed (incremented),
# or     {0, current_count} when the limit is reached (unchanged).
# This eliminates the race between a separate GET and INCR.
_RESERVE_LUA = """
local key   = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl   = tonumber(ARGV[2])

local current = tonumber(redis.call('GET', key) or '0')
if current >= limit then
    return {0, current}
end

local new = redis.call('INCR', key)
if new == 1 then
    redis.call('EXPIRE', key, ttl)
end
return {1, new}
"""


# Lua script: atomically give a slot back, never going below zero and never
# creating a key (a bare DECR on an expired counter would leave one behind
# without a TTL).
_RELEASE_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
if current <= 0 then
    return 0
end
return redis.call('DECR', KEYS[1])
"""


def next_quota_reset(now: datetime | None = None) -> datetime:
    """Next 3:00 PM PHT — when every daily counter rolls over.

    Unlike report freshness, the quota resets *every* calendar day, weekends
    included, so this is deliberately not trading-day aware.
    """
    now_pht = (now or datetime.now(tz=_PHT)).astimezone(_PHT)
    cutoff_pht = now_pht.replace(hour=_CUTOFF_HOUR_PHT, minute=0, second=0, microsecond=0)
    if now_pht >= cutoff_pht:
        cutoff_pht += timedelta(days=1)
    return cutoff_pht


def quota_reset_label(now: datetime | None = None) -> str:
    """Human label for :func:`next_quota_reset`, e.g. ``"tomorrow at 3:00 PM PHT"``."""
    now_pht = (now or datetime.now(tz=_PHT)).astimezone(_PHT)
    day = "today" if next_quota_reset(now_pht).date() == now_pht.date() else "tomorrow"
    return f"{day} at 3:00 PM PHT"


def _seconds_until_next_cutoff() -> int:
    """Seconds from now until the next 3:00 PM PHT (UTC+8), at least 1."""
    return max(1, int((next_quota_reset() - datetime.now(tz=_PHT)).total_seconds()))


def _daily_key(user_id: str) -> str:
    """Build the Redis key for the current trading-day counter.

    The trading day rolls over at 3:00 PM PHT, so before that hour
    the key still belongs to the previous calendar date.
    """
    now_pht = datetime.now(tz=_PHT)
    if now_pht.hour < _CUTOFF_HOUR_PHT:
        day = (now_pht - timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        day = now_pht.strftime("%Y-%m-%d")
    return f"{_RATE_LIMIT_PREFIX}{user_id}:{day}"


# ---------------------------------------------------------------------------
# Atomic reserve / release API  (preferred)
# ---------------------------------------------------------------------------


def reserve(
    r: redis_lib.Redis,
    user_id: str,
    limit: int,
) -> tuple[bool, int]:
    """Atomically check the daily quota and reserve a slot if available.

    Uses a server-side Lua script so the check-then-increment is a
    single atomic Redis operation — no race window between concurrent
    requests from the same user.

    Returns
    -------
    tuple[bool, int]
        ``(allowed, count)`` — *allowed* is ``True`` and *count* is the
        new total after reservation, or ``False`` and the current total
        when the limit has been reached.
    """
    key = _daily_key(user_id)
    ttl = _seconds_until_next_cutoff()

    allowed_int, count = r.eval(_RESERVE_LUA, 1, key, limit, ttl)  # type: ignore[misc]
    allowed = bool(int(allowed_int))  # type: ignore[arg-type]

    if not allowed:
        logger.info("Rate limit reached for %s (%d/%d)", user_id, count, limit)

    return allowed, int(count)  # type: ignore[arg-type]


def release(
    r: redis_lib.Redis,
    user_id: str,
) -> int:
    """Release a previously reserved slot (e.g. after a failed analysis).

    Decrements the counter, clamping at zero so a spurious release
    can never produce a negative count.

    Returns the count after the release.
    """
    return int(r.eval(_RELEASE_LUA, 1, _daily_key(user_id)))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Legacy helpers (kept for backward compatibility)
# ---------------------------------------------------------------------------


def check_limit(
    r: redis_lib.Redis,
    user_id: str,
    limit: int,
) -> tuple[bool, int]:
    """Read-only check — does *not* reserve a slot.

    .. deprecated::
        Use :func:`reserve` instead for race-free limiting.
    """
    key = _daily_key(user_id)
    current = r.get(key)
    current_count = int(current) if current is not None else 0  # type: ignore[arg-type]

    if current_count >= limit:
        logger.info("Rate limit reached for %s (%d/%d)", user_id, current_count, limit)
        return False, current_count

    return True, current_count


def increment(
    r: redis_lib.Redis,
    user_id: str,
) -> int:
    """Increment the daily counter (non-atomic with check_limit).

    .. deprecated::
        Use :func:`reserve` instead for race-free limiting.
    """
    key = _daily_key(user_id)
    new_count = r.incr(key)

    if new_count == 1:
        ttl = _seconds_until_next_cutoff()
        r.expire(key, ttl)

    return new_count  # type: ignore[return-value]


def check_and_increment(
    r: redis_lib.Redis,
    user_id: str,
    limit: int,
) -> tuple[bool, int]:
    """Legacy non-atomic check + increment.

    .. deprecated::
        Use :func:`reserve` instead for race-free limiting.
    """
    allowed, current_count = check_limit(r, user_id, limit)
    if not allowed:
        return False, current_count

    new_count = increment(r, user_id)
    return True, new_count


def get_remaining(
    r: redis_lib.Redis,
    user_id: str,
    limit: int,
) -> int:
    """Return how many analyses the user has left today."""
    key = _daily_key(user_id)
    current = r.get(key)
    used = int(current) if current is not None else 0  # type: ignore[arg-type]
    return max(limit - used, 0)
