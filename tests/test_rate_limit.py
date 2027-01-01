"""
Tests for the per-user daily analysis rate limiting.

Verifies that users are limited to ``DAILY_ANALYSIS_LIMIT`` new analyses
per 3 PM-to-3 PM PHT day, that cached and in-flight results bypass the limit, that
the counter resets at the 3:00 PM PHT close, and that the atomic reserve/release
mechanism prevents race-condition over-counts.
"""

from __future__ import annotations

import contextlib
import fnmatch
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

import ph_stocks_advisor.web.app as _app_mod
import ph_stocks_advisor.web.rate_limit as _rl_mod
import ph_stocks_advisor.web.tasks as _tasks_mod
from tests.redis_scripts import run_script

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeRedis:
    """In-memory dict that mimics a Redis client for rate-limit tests.

    Supports ``eval`` for Lua scripts by executing the atomic
    reserve logic directly in Python (matching the Lua semantics).
    """

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._store.get(key)

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:  # noqa: A003
        if nx and key in self._store:
            return None
        self._store[key] = value
        return True

    def incr(self, key: str) -> int:
        val = int(self._store.get(key, 0)) + 1
        self._store[key] = str(val)
        return val

    def decr(self, key: str) -> int:
        val = int(self._store.get(key, 0)) - 1
        self._store[key] = str(val)
        return val

    def expire(self, key: str, seconds: int) -> None:
        pass  # no-op for tests

    def delete(self, *keys: str) -> None:
        for key in keys:
            self._store.pop(key, None)

    def scan_iter(self, pattern: str) -> list[str]:
        return [k for k in self._store if fnmatch.fnmatch(k, pattern)]

    def ping(self) -> bool:
        return True

    def eval(self, script: str, numkeys: int, *args):  # noqa: A003
        return run_script(self, script, numkeys, *args)


def _seed_counter(fake_redis: FakeRedis, user_id: str, count: int) -> None:
    """Pre-set the daily rate-limit counter for *user_id*.

    Simulates *count* successful analyses having already occurred today.
    """
    key = _rl_mod._daily_key(user_id)
    fake_redis.set(key, str(count))


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def _rate_limit_env(monkeypatch):
    """Ensure settings are configured for rate-limit tests."""
    monkeypatch.delenv("ENTRA_CLIENT_ID", raising=False)
    monkeypatch.delenv("ENTRA_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", ":memory:")
    monkeypatch.setenv("DAILY_ANALYSIS_LIMIT", "3")


@pytest.fixture
def client(fake_redis, _rate_limit_env):
    """Flask test client with external deps mocked and limit set to 3."""
    from ph_stocks_advisor.infra.config import get_settings

    get_settings.cache_clear()
    s = get_settings()
    s.daily_analysis_limit = 3
    # Ensure auth is disabled so login_required passes through.
    s.entra_client_id = ""
    s.entra_client_secret = ""
    s.google_client_id = ""
    s.google_client_secret = ""

    mock_repo = MagicMock()
    mock_repo.get_latest_by_symbol.return_value = None
    mock_repo.list_recent_symbols.return_value = []

    with (
        patch.object(_app_mod, "get_repository", return_value=mock_repo),
        patch.object(_app_mod, "get_redis", return_value=fake_redis),
        # Pin the market closed so dispatch paths are deterministic
        # regardless of when the suite runs (the /analyse market-hours
        # gate reads the real clock).
        patch.object(_app_mod.trading_calendar, "is_market_open", return_value=False),
    ):
        app = _app_mod.create_app()
        app.config["TESTING"] = True
        with app.test_client() as c:
            yield c

    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Unit tests — atomic reserve (primary API)
# ---------------------------------------------------------------------------


class TestReserve:
    """Direct tests for the atomic reserve function."""

    def test_allowed_when_no_usage(self, fake_redis):
        allowed, count = _rl_mod.reserve(fake_redis, "user@test.com", 5)
        assert allowed is True
        assert count == 1

    def test_reserves_slot_atomically(self, fake_redis):
        """Each reserve call increments the counter."""
        for expected in range(1, 4):
            allowed, count = _rl_mod.reserve(fake_redis, "user@test.com", 5)
            assert allowed is True
            assert count == expected

    def test_blocked_when_at_limit(self, fake_redis):
        for _ in range(5):
            _rl_mod.reserve(fake_redis, "user@test.com", 5)
        allowed, count = _rl_mod.reserve(fake_redis, "user@test.com", 5)
        assert allowed is False
        assert count == 5

    def test_blocked_when_pre_seeded_at_limit(self, fake_redis):
        _seed_counter(fake_redis, "user@test.com", 5)
        allowed, count = _rl_mod.reserve(fake_redis, "user@test.com", 5)
        assert allowed is False
        assert count == 5

    def test_different_users_separate(self, fake_redis):
        for _ in range(3):
            _rl_mod.reserve(fake_redis, "alice@test.com", 3)
        allowed_a, _ = _rl_mod.reserve(fake_redis, "alice@test.com", 3)
        allowed_b, _ = _rl_mod.reserve(fake_redis, "bob@test.com", 3)
        assert allowed_a is False
        assert allowed_b is True


class TestRelease:
    """Direct tests for the release function."""

    def test_release_decrements_counter(self, fake_redis):
        _rl_mod.reserve(fake_redis, "user@test.com", 5)
        _rl_mod.reserve(fake_redis, "user@test.com", 5)
        new_count = _rl_mod.release(fake_redis, "user@test.com")
        assert new_count == 1

    def test_release_clamps_at_zero(self, fake_redis):
        """Releasing when counter is 0 should not go negative."""
        new_count = _rl_mod.release(fake_redis, "user@test.com")
        assert new_count == 0

    def test_release_restores_quota(self, fake_redis):
        """After release, a previously exhausted user can reserve again."""
        for _ in range(3):
            _rl_mod.reserve(fake_redis, "user@test.com", 3)
        allowed, _ = _rl_mod.reserve(fake_redis, "user@test.com", 3)
        assert allowed is False

        _rl_mod.release(fake_redis, "user@test.com")
        allowed, _ = _rl_mod.reserve(fake_redis, "user@test.com", 3)
        assert allowed is True


# ---------------------------------------------------------------------------
# Unit tests — check_limit (legacy read-only gate)
# ---------------------------------------------------------------------------


class TestCheckLimit:
    """Direct tests for the read-only check_limit function."""

    @pytest.mark.parametrize(
        "user,seed_count,expected_allowed,expected_count",
        [
            ("user@test.com", 0, True, 0),
            ("user@test.com", 3, True, 3),
            ("user@test.com", 5, False, 5),
            ("over@test.com", 7, False, 7),
        ],
        ids=["no-usage", "under-limit", "at-limit", "over-limit"],
    )
    def test_check_limit_result(self, fake_redis, user, seed_count, expected_allowed, expected_count):
        if seed_count:
            _seed_counter(fake_redis, user, seed_count)
        allowed, count = _rl_mod.check_limit(fake_redis, user, 5)
        assert allowed is expected_allowed
        assert count == expected_count

    def test_does_not_increment(self, fake_redis):
        """check_limit must never change the counter."""
        _rl_mod.check_limit(fake_redis, "user@test.com", 5)
        _rl_mod.check_limit(fake_redis, "user@test.com", 5)
        _rl_mod.check_limit(fake_redis, "user@test.com", 5)
        remaining = _rl_mod.get_remaining(fake_redis, "user@test.com", 5)
        assert remaining == 5  # untouched

    def test_different_users_separate(self, fake_redis):
        _seed_counter(fake_redis, "alice@test.com", 3)
        allowed_a, _ = _rl_mod.check_limit(fake_redis, "alice@test.com", 3)
        allowed_b, _ = _rl_mod.check_limit(fake_redis, "bob@test.com", 3)
        assert allowed_a is False
        assert allowed_b is True


# ---------------------------------------------------------------------------
# Unit tests — increment (called only on success)
# ---------------------------------------------------------------------------


class TestIncrement:
    """Direct tests for the increment function."""

    def test_first_increment_returns_one(self, fake_redis):
        new_count = _rl_mod.increment(fake_redis, "user@test.com")
        assert new_count == 1

    def test_successive_increments(self, fake_redis):
        for expected in range(1, 4):
            assert _rl_mod.increment(fake_redis, "user@test.com") == expected


class TestGetRemaining:
    """Tests for the get_remaining helper."""

    @pytest.mark.parametrize(
        "increments,expected_remaining",
        [
            (0, 5),
            (2, 3),
            (5, 0),
        ],
        ids=["no-usage", "partial-usage", "exhausted"],
    )
    def test_remaining_quota(self, fake_redis, increments, expected_remaining):
        for _ in range(increments):
            _rl_mod.increment(fake_redis, "user@test.com")
        remaining = _rl_mod.get_remaining(fake_redis, "user@test.com", 5)
        assert remaining == expected_remaining


# ---------------------------------------------------------------------------
# Integration tests — /analyse endpoint respects rate limit
# ---------------------------------------------------------------------------


class TestAnalyseRateLimit:
    """The /analyse endpoint enforces the daily per-user limit.

    The counter is atomically reserved at dispatch time via ``reserve()``.
    If the analysis later fails, the worker calls ``release()`` to
    return the slot.
    """

    def test_request_blocked_when_quota_exhausted(self, client, fake_redis):
        """When the counter already equals the limit, HTTP 429 is returned."""
        _seed_counter(fake_redis, "dev@localhost", 3)  # limit is 3

        resp = client.post("/analyse", data={"symbol": "EXTRA"})
        assert resp.status_code == 429
        data = resp.get_json()
        assert "limit" in data["error"].lower()

    def test_refused_request_never_holds_the_shared_lock(self, client, fake_redis):
        """Another user arriving in that instant would "join" a task that is never dispatched."""
        _seed_counter(fake_redis, "dev@localhost", 3)
        claimed: list[str] = []
        original_set = fake_redis.set

        def _recording_set(key, *args, **kwargs):
            claimed.append(key)
            return original_set(key, *args, **kwargs)

        with patch.object(fake_redis, "set", side_effect=_recording_set):
            assert client.post("/analyse", data={"symbol": "EXTRA"}).status_code == 429
        assert not [key for key in claimed if key.startswith("analysis:inflight:")]

    def test_joining_a_running_analysis_is_free_even_over_quota(self, client, fake_redis):
        _seed_counter(fake_redis, "dev@localhost", 3)
        fake_redis.set("analysis:inflight:EXTRA", "their-task")
        data = client.post("/analyse", data={"symbol": "EXTRA"}).get_json()
        assert (data["status"], data["task_id"]) == ("joined", "their-task")

    def test_losing_the_claim_race_gives_the_slot_back_and_joins(self, client, fake_redis):
        def _someone_else_wins(r, scope, _task_id):
            r.set(f"analysis:inflight:{scope}", "their-task")
            return False

        with (
            patch("ph_stocks_advisor.web.analysis_routes.claim_base_inflight", side_effect=_someone_else_wins),
            patch.object(_tasks_mod.analyse_stock, "apply_async") as dispatch,
        ):
            data = client.post("/analyse", data={"symbol": "ABC"}).get_json()
        assert (data["status"], data["task_id"]) == ("joined", "their-task")
        dispatch.assert_not_called()
        assert _rl_mod.get_remaining(fake_redis, "dev@localhost", 3) == 3

    def test_symbol_that_cannot_be_a_ticker_is_rejected(self, client):
        for bad in ("A\x00B", "TEL; DROP", "X" * 21):
            resp = client.post("/analyse", data={"symbol": bad})
            assert resp.status_code == 400
            assert "valid stock symbol" in resp.get_json()["error"]

    def test_submission_reserves_a_slot(self, client, fake_redis):
        """Dispatching a task atomically reserves a rate-limit slot."""
        task = MagicMock()
        task.id = "task-001"

        with patch.object(_tasks_mod.analyse_stock, "apply_async", return_value=task):
            client.post("/analyse", data={"symbol": "ABC"})

        remaining = _rl_mod.get_remaining(fake_redis, "dev@localhost", 3)
        assert remaining == 2  # one slot consumed

    def test_fourth_request_blocked_after_three(self, client, fake_redis):
        """After 3 successful dispatches (limit=3), 4th is rejected."""
        task = MagicMock()
        task.id = "task-001"

        with patch.object(_tasks_mod.analyse_stock, "apply_async", return_value=task):
            for i in range(3):
                task.id = f"task-{i}"
                resp = client.post("/analyse", data={"symbol": f"SYM{i}"})
                assert resp.status_code == 200

            resp = client.post("/analyse", data={"symbol": "EXTRA"})
            assert resp.status_code == 429

    def test_cached_report_does_not_count(self, client, fake_redis):
        """Serving a cached report should not consume a rate-limit slot."""
        from datetime import UTC, datetime

        cached_record = MagicMock()
        cached_record.id = 42
        cached_record.created_at = datetime.now(tz=UTC)

        mock_repo = MagicMock()
        mock_repo.get_latest_by_symbol.return_value = cached_record
        mock_repo.list_recent_symbols.return_value = []

        task = MagicMock()
        task.id = "task-new"

        with (
            patch.object(_app_mod, "get_repository", return_value=mock_repo),
            patch.object(_tasks_mod.analyse_stock, "apply_async", return_value=task),
        ):
            # Cached request — should not count
            resp = client.post("/analyse", data={"symbol": "TEL"})
            assert resp.status_code == 200
            assert resp.get_json()["status"] == "cached"

        remaining = _rl_mod.get_remaining(fake_redis, "dev@localhost", 3)
        assert remaining == 3

    def test_joined_inflight_does_not_count(self, client, fake_redis):
        """Joining an in-flight analysis should not consume a slot."""
        fake_redis.set("analysis:inflight:TEL", "task-existing", ex=600)

        task = MagicMock()
        task.id = "task-new"

        with patch.object(_tasks_mod.analyse_stock, "apply_async", return_value=task):
            # Join — should not count
            resp = client.post("/analyse", data={"symbol": "TEL"})
            assert resp.status_code == 200
            assert resp.get_json()["status"] == "joined"

        remaining = _rl_mod.get_remaining(fake_redis, "dev@localhost", 3)
        assert remaining == 3

    def test_error_message_mentions_reset(self, client, fake_redis):
        """The 429 response includes reset_at ISO timestamp at next 3 PM PHT (7 AM UTC)."""
        _seed_counter(fake_redis, "dev@localhost", 3)

        resp = client.post("/analyse", data={"symbol": "OVER"})

        data = resp.get_json()
        assert "quota resets" in data["error"]
        assert "reset_at" in data
        from datetime import datetime

        reset_dt = datetime.fromisoformat(data["reset_at"])
        # 3:00 PM PHT = 7:00 AM UTC
        assert reset_dt.hour == 7 and reset_dt.minute == 0

    def test_user_id_passed_to_celery_task(self, client, fake_redis):
        """The /analyse endpoint sends user_id to the Celery task."""
        task = MagicMock()
        task.id = "task-001"

        with patch.object(_tasks_mod.analyse_stock, "apply_async", return_value=task) as mock_dispatch:
            client.post("/analyse", data={"symbol": "ABC"})

        assert mock_dispatch.call_count == 1
        call = mock_dispatch.call_args
        assert call.kwargs["args"] == ["ABC"]
        assert call.kwargs["kwargs"] == {"user_id": "dev@localhost"}


@pytest.mark.parametrize(
    ("now", "label"),
    [
        ("2026-07-03T09:00+08:00", "today at 3:00 PM PHT"),
        ("2026-07-03T15:00+08:00", "tomorrow at 3:00 PM PHT"),  # Friday evening → Saturday, not Monday
        ("2026-07-04T10:00+08:00", "today at 3:00 PM PHT"),
    ],
)
def test_quota_resets_every_calendar_day(now, label):
    assert _rl_mod.quota_reset_label(datetime.fromisoformat(now)) == label


def test_release_after_expiry_leaves_no_counter_behind(fake_redis):
    """A stray key without a TTL would skew the user's quota forever."""
    _rl_mod.release(fake_redis, "user@test.com")
    assert list(fake_redis.scan_iter("*")) == []


class TestTaskQuotaRelease:
    """A failed analysis refunds only the slot that its own request reserved."""

    @pytest.mark.parametrize(("quota_reserved", "releases"), [(True, 1), (False, 0)])
    def test_failed_run_refunds_only_a_reserved_slot(self, quota_reserved, releases):
        from ph_stocks_advisor.web import tasks

        with (
            patch("ph_stocks_advisor.web.progress.publish_progress"),
            patch("ph_stocks_advisor.graph.workflow.run_analysis", side_effect=RuntimeError("boom")),
            patch("ph_stocks_advisor.infra.config.get_redis"),
            patch("ph_stocks_advisor.web.rate_limit.release") as release,
            contextlib.suppress(RuntimeError),
        ):
            tasks.analyse_stock.run("TEL", user_id="u@x", quota_reserved=quota_reserved)
        assert release.call_count == releases
