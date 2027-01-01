"""Tests for customer Bring-Your-Own-Key (BYOK) support (OpenAI & Anthropic).

Covers Fernet/HKDF encryption, key masking, format validation, live provider
verification (``/v1/models``), ``Settings.with_user_llm`` provider forcing,
BYOK-specific error classification, repository CRUD & isolation, REST API
endpoints (auth, CSRF, ``Cache-Control: no-store``, rate limiting, preference
management, deletion reset), ``POST /analyse`` daily quota bypass (while
preserving fresh cached reports), Celery worker decryption / fail-closed
semantics, and navbar/modal HTML rendering.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
import requests

import ph_stocks_advisor.infra.config as cfg
import ph_stocks_advisor.web.app as app_mod
import ph_stocks_advisor.web.tasks as tasks_mod
from ph_stocks_advisor.data.models import PriceAnalysis, StockPrice
from ph_stocks_advisor.infra.llm_errors import AUTH_ERROR_MESSAGE, QUOTA_ERROR_MESSAGE, friendly_llm_error
from ph_stocks_advisor.infra.repository import (
    ReportRecord,
    UserApiKeyStore,
    UserLlmKeyRecord,
    UserLlmPreferenceRecord,
)
from ph_stocks_advisor.infra.repository_sqlite import SQLiteReportRepository
from ph_stocks_advisor.infra.user_keys import (
    ApiKeyDecryptionError,
    ApiKeyValidationError,
    ApiKeyVerificationUnavailableError,
    decrypt_api_key,
    encrypt_api_key,
    mask_api_key,
    resolve_user_llm_settings,
    user_key_owner,
    validate_api_key_format,
    verify_provider_api_key,
)
from ph_stocks_advisor.web.app import create_app
from tests.redis_scripts import run_script


class _FakeRedis:
    def __init__(self) -> None:
        self._store: dict[str, str] = {}
        self._ttls: dict[str, int] = {}

    def get(self, key: str) -> str | None:
        return self._store.get(key)

    def ttl(self, key: str) -> int:
        if key not in self._store:
            return -2
        return self._ttls.get(key, -1)

    def set(self, name: str, value: str, *, ex: int | None = None, nx: bool = False, get: bool = False):
        if nx and name in self._store:
            return None
        prev = self._store.get(name)
        self._store[name] = value
        if ex is not None:
            self._ttls[name] = int(ex)
        return prev if get else True

    def incr(self, key: str) -> int:
        val = int(self._store.get(key, "0")) + 1
        self._store[key] = str(val)
        return val

    def decr(self, key: str) -> int:
        val = int(self._store.get(key, "0")) - 1
        self._store[key] = str(val)
        return val

    def expire(self, key: str, seconds: int) -> bool:
        if key in self._store:
            self._ttls[key] = int(seconds)
            return True
        return False

    def delete(self, *keys: str) -> int:
        count = 0
        for key in keys:
            if key in self._store:
                del self._store[key]
                self._ttls.pop(key, None)
                count += 1
        return count

    def eval(self, script: str, numkeys: int, *args):  # noqa: A003
        return run_script(self, script, numkeys, *args)


@pytest.fixture
def byok_env(monkeypatch, tmp_path):
    """Auth-enabled Flask app backed by temporary SQLite + FakeRedis."""
    db_path = str(tmp_path / "byok.db")
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", db_path)
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-flask-secret-for-byok")
    monkeypatch.setenv("API_KEY_ENCRYPTION_KEY", "test-encryption-secret-for-byok")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-google-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-google-secret")
    monkeypatch.setenv("DAILY_ANALYSIS_LIMIT", "1")
    monkeypatch.delenv("ENTRA_CLIENT_ID", raising=False)
    monkeypatch.delenv("WEBAUTHN_RP_ID", raising=False)

    cfg._reset_repository()
    cfg.get_settings.cache_clear()
    s = cfg.get_settings()
    s.db_backend = "sqlite"
    s.sqlite_path = db_path
    s.flask_secret_key = "test-flask-secret-for-byok"
    s.api_key_encryption_key = "test-encryption-secret-for-byok"
    s.google_client_id = "test-google-id"
    s.google_client_secret = "test-google-secret"
    s.entra_client_id = ""
    s.webauthn_rp_id = ""
    s.openai_api_key = "sk-server-openai-key"
    s.anthropic_api_key = "sk-ant-server-key"
    s.llm_provider = "openai"
    s.daily_analysis_limit = 1

    fake_redis = _FakeRedis()
    with (
        patch.object(app_mod, "get_redis", return_value=fake_redis),
        patch.object(app_mod.trading_calendar, "is_market_open", return_value=False),
    ):
        app = create_app()
        app.config["TESTING"] = True
        yield app, fake_redis, s

    cfg._reset_repository()
    cfg.get_settings.cache_clear()


def _login(
    client,
    email: str = "alice@example.com",
    oid: str = "oid-alice",
    *,
    email_verified: bool | None = True,
    user_type: int = 0,
):
    user: dict[str, object] = {
        "name": email.split("@")[0].title(),
        "email": email,
        "oid": oid,
        "provider": "google",
        "user_type": user_type,
    }
    if email_verified is not None:
        user["email_verified"] = email_verified
    with client.session_transaction() as sess:
        sess["user"] = user
        sess["_csrf_token"] = "csrf-byok"
    return {"X-CSRFToken": "csrf-byok"}


# ---------------------------------------------------------------------------
# Crypto, masking & record repr
# ---------------------------------------------------------------------------


def test_encrypt_decrypt_roundtrip_and_key_separation():
    s1 = cfg.Settings()
    s1.flask_secret_key = "flask-secret"
    s1.api_key_encryption_key = "enc-key-A"

    s2 = cfg.Settings()
    s2.flask_secret_key = "flask-secret"
    s2.api_key_encryption_key = "enc-key-B"

    raw = "sk-proj-1234567890abcdefghijklmnop"
    ct = encrypt_api_key(raw, s1)
    assert ct.startswith("v1:")
    assert raw not in ct
    assert decrypt_api_key(ct, s1) == raw

    with pytest.raises(ApiKeyDecryptionError):
        decrypt_api_key(ct, s2)

    with pytest.raises(ApiKeyDecryptionError):
        decrypt_api_key("tampered-no-prefix", s1)


def test_encrypt_falls_back_to_flask_secret_key_when_encryption_key_unset():
    s = cfg.Settings()
    s.api_key_encryption_key = ""
    s.flask_secret_key = "fallback-flask-secret"
    raw = "sk-ant-api03-1234567890abcdef"
    ct = encrypt_api_key(raw, s)
    assert decrypt_api_key(ct, s) == raw


def test_mask_api_key_and_record_repr_never_leak_secret():
    assert mask_api_key("sk-proj-1234567890WXYZ") == "sk-proj-••••WXYZ"
    assert mask_api_key("sk-ant-api03-abcdefgh9876") == "sk-ant-••••9876"
    assert mask_api_key("sk-1234567890abcd") == "sk-••••abcd"
    assert mask_api_key("sk-12345") == "sk-••••45"

    rec = UserLlmKeyRecord(
        user_id="Alice@Example.com",
        provider="OpenAI",
        encrypted_key="v1:super-secret-ciphertext",
        key_hint="sk-••••abcd",
    )
    assert rec.user_id == "alice@example.com"
    assert rec.provider == "openai"
    assert "super-secret-ciphertext" not in repr(rec)
    assert "sk-••••abcd" in repr(rec)


# ---------------------------------------------------------------------------
# Format validation & live provider verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider,key",
    [
        ("openai", "sk-1234567890abcdef"),
        ("OPENAI", "  sk-proj-1234567890abcdef  "),
        ("anthropic", "sk-ant-api03-1234567890"),
    ],
)
def test_validate_api_key_format_accepts_valid(provider, key):
    from ph_stocks_advisor.infra.user_keys import exception_contains_api_key, redact_api_keys

    norm_p, cleaned = validate_api_key_format(provider, key)
    assert norm_p == provider.strip().lower()
    assert cleaned == key.strip()
    assert redact_api_keys(f"echo {cleaned}") == "echo [redacted-api-key]"
    assert exception_contains_api_key(RuntimeError(cleaned)) is True


@pytest.mark.parametrize(
    "provider,bad_key,match",
    [
        ("gemini", "sk-1234567890abcdef", "supported"),
        ("openai", "", "required"),
        ("openai", "sk-short", "length"),
        ("openai", "sk-" + "a" * 260, "length"),
        ("openai", "sk-has space 12345678", "letters, numbers, hyphens, and underscores"),
        ("openai", "sk-héllo1234567890", "letters, numbers, hyphens, and underscores"),
        ("openai", "sk-abc.def1234567890", "letters, numbers, hyphens, and underscores"),
        ("openai", "sk-a.b!c@d#e$f%g^h&i", "letters, numbers, hyphens, and underscores"),
        ("openai", "pk-1234567890abcdef", "start with sk-"),
        ("openai", "sk-ant-api03-1234567890", "Anthropic key"),
        ("anthropic", "sk-proj-1234567890abcdef", "sk-ant-"),
    ],
)
def test_validate_api_key_format_rejects_invalid_without_echoing_secret(provider, bad_key, match):
    with pytest.raises(ApiKeyValidationError, match=match) as exc_info:
        validate_api_key_format(provider, bad_key)
    if len(bad_key) >= 10:
        assert bad_key.strip() not in str(exc_info.value)


def test_verify_provider_api_key_live_checks():
    ok_resp = MagicMock(status_code=200, text="{}")
    with patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=ok_resp) as mock_get:
        verify_provider_api_key("openai", "sk-valid-openai-key-1234")
    assert mock_get.call_args.args[0] == "https://api.openai.com/v1/models"
    assert mock_get.call_args.kwargs["allow_redirects"] is False
    assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer sk-valid-openai-key-1234"

    with patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=ok_resp) as mock_get:
        verify_provider_api_key("anthropic", "sk-ant-valid-key-12345")
    assert mock_get.call_args.args[0] == "https://api.anthropic.com/v1/models"
    assert mock_get.call_args.kwargs["allow_redirects"] is False
    assert mock_get.call_args.kwargs["headers"]["x-api-key"] == "sk-ant-valid-key-12345"
    assert mock_get.call_args.kwargs["headers"]["anthropic-version"] == "2023-06-01"

    for status in (401, 403):
        with (
            patch(
                "ph_stocks_advisor.infra.user_keys.requests.get",
                return_value=MagicMock(status_code=status, text="unauthorized"),
            ),
            pytest.raises(ApiKeyValidationError, match="rejected"),
        ):
            verify_provider_api_key("openai", "sk-bad-openai-key-1234")

    with (
        patch(
            "ph_stocks_advisor.infra.user_keys.requests.get",
            return_value=MagicMock(status_code=429, iter_content=None, text='{"error":"insufficient_quota"}'),
        ),
        pytest.raises(ApiKeyValidationError, match="quota"),
    ):
        verify_provider_api_key("openai", "sk-quota-openai-key-123")

    with (
        patch(
            "ph_stocks_advisor.infra.user_keys.requests.get",
            return_value=MagicMock(status_code=429, iter_content=None, text="slow down"),
        ),
        pytest.raises(ApiKeyVerificationUnavailableError, match="rate-limiting"),
    ):
        verify_provider_api_key("openai", "sk-rl-openai-key-12345")

    for status in (302, 502):
        with (
            patch(
                "ph_stocks_advisor.infra.user_keys.requests.get",
                return_value=MagicMock(status_code=status, text="err"),
            ),
            pytest.raises(ApiKeyVerificationUnavailableError),
        ):
            verify_provider_api_key("anthropic", "sk-ant-err-key-12345")

    with (
        patch(
            "ph_stocks_advisor.infra.user_keys.requests.get",
            side_effect=requests.Timeout("timed out"),
        ),
        pytest.raises(ApiKeyVerificationUnavailableError),
    ):
        verify_provider_api_key("anthropic", "sk-ant-timeout-123456")


# ---------------------------------------------------------------------------
# Settings.with_user_llm & friendly_llm_error
# ---------------------------------------------------------------------------


def test_with_user_llm_forces_provider_across_mixed_specs_without_mutating_singleton(monkeypatch):
    from langchain_anthropic import ChatAnthropic
    from langchain_openai import ChatOpenAI

    base = cfg.Settings()
    base.llm_provider = "openai"
    base.openai_api_key = "sk-server-openai"
    base.anthropic_api_key = "sk-ant-server"

    monkeypatch.setitem(cfg.AGENT_LLM_SPECS, "consolidator", "anthropic:large")
    monkeypatch.setitem(cfg.AGENT_LLM_SPECS, "price_agent", "openai:small")

    user_openai = base.with_user_llm("openai", "sk-cust-openai-12345")
    assert base.openai_api_key == "sk-server-openai"
    assert base.anthropic_api_key == "sk-ant-server"
    assert base.force_llm_provider is False
    assert user_openai.anthropic_api_key == ""

    c_llm = cfg.get_agent_llm("consolidator", user_openai)
    assert isinstance(c_llm, ChatOpenAI)
    assert c_llm.openai_api_key.get_secret_value() == "sk-cust-openai-12345"  # type: ignore[union-attr]

    user_ant = base.with_user_llm("anthropic", "sk-ant-cust-12345")
    assert user_ant.openai_api_key == ""
    p_llm = cfg.get_agent_llm("price_agent", user_ant)
    assert isinstance(p_llm, ChatAnthropic)
    assert p_llm.anthropic_api_key.get_secret_value() == "sk-ant-cust-12345"  # type: ignore[union-attr]


def test_friendly_llm_error_tailors_byok_messages():
    auth_exc = RuntimeError("Error code: 401 - invalid_api_key")
    quota_exc = RuntimeError("429 insufficient_quota")

    assert friendly_llm_error(auth_exc) == AUTH_ERROR_MESSAGE
    assert friendly_llm_error(quota_exc) == QUOTA_ERROR_MESSAGE

    byok_auth = friendly_llm_error(auth_exc, user_key_provider="openai")
    assert byok_auth is not None
    assert "Your OpenAI API key" in byok_auth
    assert "API Keys settings" in byok_auth

    byok_quota = friendly_llm_error(quota_exc, user_key_provider="anthropic")
    assert byok_quota is not None
    assert "Your Anthropic account" in byok_quota
    assert "App Default" in byok_quota


# ---------------------------------------------------------------------------
# Repository CRUD & unverified email scoping
# ---------------------------------------------------------------------------


def test_sqlite_user_llm_key_and_preference_crud(tmp_path):
    repo = SQLiteReportRepository(str(tmp_path / "keys.db"))
    repo.initialize()
    assert isinstance(repo, UserApiKeyStore)

    repo.save_user_llm_key(UserLlmKeyRecord("Alice@Example.com", "openai", "v1:ct1", "sk-••••1111"))
    repo.save_user_llm_key(UserLlmKeyRecord("alice@example.com", "anthropic", "v1:ct2", "sk-ant-••••2222"))
    # Overwrite openai key
    repo.save_user_llm_key(UserLlmKeyRecord("alice@example.com", "openai", "v1:ct3", "sk-••••3333"))

    got = repo.get_user_llm_key("ALICE@example.com", "OPENAI")
    assert got is not None
    assert got.encrypted_key == "v1:ct3"
    assert got.key_hint == "sk-••••3333"
    assert len(repo.list_user_llm_keys("alice@example.com")) == 2
    assert repo.list_user_llm_keys("bob@example.com") == []

    # Preference round-trip and reset to None
    assert repo.get_user_llm_preference("alice@example.com") is None
    repo.save_user_llm_preference(UserLlmPreferenceRecord("alice@example.com", "anthropic"))
    pref = repo.get_user_llm_preference("alice@example.com")
    assert pref is not None and pref.active_provider == "anthropic"

    repo.save_user_llm_preference(UserLlmPreferenceRecord("alice@example.com", None))
    pref2 = repo.get_user_llm_preference("alice@example.com")
    assert pref2 is not None and pref2.active_provider is None

    repo.delete_user_llm_key("alice@example.com", "openai")
    assert repo.get_user_llm_key("alice@example.com", "openai") is None
    assert len(repo.list_user_llm_keys("alice@example.com")) == 1
    repo.close()


def test_user_key_owner_isolates_unverified_google_email():
    assert user_key_owner({"email": "Alice@Example.com", "oid": "g1"}) == "alice@example.com"
    assert user_key_owner({"email": "Alice@Example.com", "oid": "g1", "email_verified": True}) == "alice@example.com"
    assert user_key_owner({"email": "Alice@Example.com", "oid": "g1", "email_verified": False}) == "oid:g1"
    assert user_key_owner({"oid": "Passkey:Case"}) == "oid:Passkey:Case"
    assert user_key_owner({}) is None


# ---------------------------------------------------------------------------
# REST API endpoints & HTML UI
# ---------------------------------------------------------------------------


def test_llm_keys_api_auth_csrf_crud_rate_limit_and_isolation(byok_env):
    app, _redis, _s = byok_env
    anon = app.test_client()
    assert anon.get("/api/llm-keys").status_code == 401
    assert anon.post("/api/llm-keys", json={"provider": "openai", "api_key": "sk-1234567890abcdef"}).status_code == 403
    with anon.session_transaction() as sess:
        sess["_csrf_token"] = "anon-csrf"
    assert (
        anon.post(
            "/api/llm-keys",
            json={"provider": "openai", "api_key": "sk-1234567890abcdef"},
            headers={"X-CSRFToken": "anon-csrf"},
        ).status_code
        == 401
    )

    alice = app.test_client()
    bob = app.test_client()
    hdr_a = _login(alice, "alice@example.com", "oid-alice")
    hdr_b = _login(bob, "bob@example.com", "oid-bob")

    # CSRF required on state-changing requests
    assert alice.post("/api/llm-keys", json={"provider": "openai", "api_key": "sk-1234567890abcdef"}).status_code == 403
    assert alice.put("/api/llm-keys/preference", json={"active_provider": "openai"}).status_code == 403
    assert alice.delete("/api/llm-keys/openai").status_code == 403

    # Cannot activate unconfigured provider
    r_bad_pref = alice.put("/api/llm-keys/preference", json={"active_provider": "openai"}, headers=hdr_a)
    assert r_bad_pref.status_code == 400

    # Verification failure -> 400; provider outage -> 503
    with patch(
        "ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key", side_effect=ApiKeyValidationError("bad")
    ):
        assert (
            alice.post(
                "/api/llm-keys",
                json={"provider": "openai", "api_key": "sk-bad-1234567890"},
                headers=hdr_a,
            ).status_code
            == 400
        )
    with patch(
        "ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key",
        side_effect=ApiKeyVerificationUnavailableError("down"),
    ):
        assert (
            alice.post(
                "/api/llm-keys",
                json={"provider": "openai", "api_key": "sk-outage-1234567890"},
                headers=hdr_a,
            ).status_code
            == 503
        )

    # Valid save encrypts, masks, auto-activates, sets Cache-Control: no-store
    alice_key = "sk-proj-alice-secret-key-9999"
    with patch("ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key"):
        saved = alice.post(
            "/api/llm-keys",
            json={"provider": "openai", "api_key": alice_key},
            headers=hdr_a,
        )
    assert saved.status_code == 200
    assert saved.headers.get("Cache-Control") == "no-store"
    body = saved.get_json()
    assert alice_key not in saved.get_data(as_text=True)
    assert body["active_provider"] == "openai"
    assert body["keys"]["openai"]["configured"] is True
    assert body["keys"]["openai"]["hint"] == "sk-proj-••••9999"

    # Bob is completely isolated
    bob_state = bob.get("/api/llm-keys", headers=hdr_b).get_json()
    assert bob_state["active_provider"] is None
    assert bob_state["keys"]["openai"]["configured"] is False

    # Bob deleting openai does not touch Alice
    bob.delete("/api/llm-keys/openai", headers=hdr_b)
    alice_state = alice.get("/api/llm-keys", headers=hdr_a).get_json()
    assert alice_state["active_provider"] == "openai"

    # Switching Alice to App Default keeps key saved
    pref_resp = alice.put("/api/llm-keys/preference", json={"active_provider": None}, headers=hdr_a)
    assert pref_resp.status_code == 200
    assert pref_resp.get_json()["active_provider"] is None
    assert pref_resp.get_json()["keys"]["openai"]["configured"] is True

    # Reactivate & delete -> resets active_provider to None
    assert alice.put("/api/llm-keys/preference", json={"active_provider": "openai"}, headers=hdr_a).status_code == 200
    del_resp = alice.delete("/api/llm-keys/openai", headers=hdr_a)
    assert del_resp.status_code == 200
    assert del_resp.get_json()["active_provider"] is None
    assert del_resp.get_json()["keys"]["openai"]["configured"] is False

    # Verification rate limit (10 attempts per 10 minutes) -> 429 on 11th
    with patch("ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key"):
        for _ in range(7):  # 3 earlier verify calls already consumed for alice (400, 503, 200)
            assert (
                alice.post(
                    "/api/llm-keys",
                    json={"provider": "anthropic", "api_key": "sk-ant-api03-1234567890", "activate": False},
                    headers=hdr_a,
                ).status_code
                == 200
            )
        rl_resp = alice.post(
            "/api/llm-keys",
            json={"provider": "anthropic", "api_key": "sk-ant-api03-1234567890", "activate": False},
            headers=hdr_a,
        )
        assert rl_resp.status_code == 429


def test_navbar_and_modal_rendered_only_for_authenticated_users(byok_env):
    app, _redis, _s = byok_env
    anon = app.test_client()
    guest_html = anon.get("/").get_data(as_text=True)
    assert "llm-keys-modal" not in guest_html
    assert "llm-keys.js" not in guest_html

    client = app.test_client()
    hdr = _login(client, "ui@example.com", "oid-ui")
    html_before = client.get("/").get_data(as_text=True)
    assert 'id="llm-keys-btn"' in html_before
    assert 'id="llm-keys-modal"' in html_before
    assert "llm-keys.js" in html_before

    with patch("ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key"):
        client.post(
            "/api/llm-keys",
            json={"provider": "anthropic", "api_key": "sk-ant-api03-ui-test-key"},
            headers=hdr,
        )
    html_after = client.get("/").get_data(as_text=True)
    assert "Anthropic" in html_after
    assert "is-active" in html_after


# ---------------------------------------------------------------------------
# Quota bypass, caching preservation, and worker resolution
# ---------------------------------------------------------------------------


def test_analyse_bypasses_daily_quota_with_byok_but_keeps_fresh_cache(byok_env):
    app, _redis, _s = byok_env
    client = app.test_client()
    hdr = _login(client, "quota@example.com", "oid-quota")

    # Seed a fresh same-day cached report for TEL.
    repo = cfg.get_repository()
    repo.save(
        ReportRecord(
            id=None,
            symbol="TEL",
            verdict="BUY",
            summary="Fresh summary",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
    )

    with patch("ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key"):
        assert (
            client.post(
                "/api/llm-keys",
                json={"provider": "anthropic", "api_key": "sk-ant-api03-quota-key-9999"},
                headers=hdr,
            ).status_code
            == 200
        )

    # Fresh cached report is STILL served cached even with BYOK active.
    cached = client.post("/analyse", data={"symbol": "TEL"}, headers=hdr)
    assert cached.status_code == 200
    assert cached.get_json()["status"] == "cached"

    # Daily limit is 1, yet BYOK user can dispatch >1 fresh analyses.
    task = MagicMock(id="task-1")
    with patch.object(tasks_mod.analyse_stock, "apply_async", return_value=task) as mock_dispatch:
        r1 = client.post("/analyse", data={"symbol": "BDO"}, headers=hdr)
        r2 = client.post("/analyse", data={"symbol": "SM"}, headers=hdr)
    assert r1.status_code == 200 and r1.get_json()["llm_provider"] == "anthropic"
    assert r2.status_code == 200 and r2.get_json()["llm_provider"] == "anthropic"
    assert mock_dispatch.call_count == 2
    for call in mock_dispatch.call_args_list:
        assert call.kwargs["kwargs"] == {
            "user_id": "quota@example.com",
            "key_owner": "quota@example.com",
            "expected_provider": "anthropic",
            "quota_reserved": False,
        }
        assert "sk-ant-" not in str(call)

    # Without BYOK, a normal user still hits 429 after 1 run and sends only user_id.
    regular = app.test_client()
    hdr_reg = _login(regular, "reg@example.com", "oid-reg")
    with patch.object(tasks_mod.analyse_stock, "apply_async", return_value=task) as mock_dispatch:
        ok = regular.post("/analyse", data={"symbol": "JFC"}, headers=hdr_reg)
        limited = regular.post("/analyse", data={"symbol": "ALI"}, headers=hdr_reg)
    assert ok.status_code == 200
    assert limited.status_code == 429
    assert mock_dispatch.call_args.kwargs["kwargs"] == {"user_id": "reg@example.com"}


def test_worker_tasks_decrypt_byok_fail_closed_and_surface_customer_errors(byok_env):
    _app, fake_redis, s = byok_env
    repo = cfg.get_repository()
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "worker@example.com",
            "anthropic",
            encrypt_api_key("sk-ant-api03-worker-key-1234", s),
            "sk-ant-••••1234",
        )
    )
    repo.save_user_llm_preference(UserLlmPreferenceRecord("worker@example.com", "anthropic"))

    # Happy path: resolve_user_llm_settings returns cloned Settings with customer key.
    resolved, active = resolve_user_llm_settings(repo, "worker@example.com", s, expected_provider="anthropic")
    assert active == "anthropic"
    assert resolved.anthropic_api_key == "sk-ant-api03-worker-key-1234"
    assert resolved.openai_api_key == ""
    assert resolved.force_llm_provider is True

    # analyse_stock passes resolved BYOK settings into run_analysis and formats auth error.
    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch(
            "ph_stocks_advisor.graph.workflow.run_analysis",
            side_effect=RuntimeError("401 invalid x-api-key"),
        ) as mock_run,
    ):
        res = tasks_mod.analyse_stock.run(
            "BDO",
            user_id="worker@example.com",
            key_owner="worker@example.com",
            expected_provider="anthropic",
        )
    passed_settings = mock_run.call_args.kwargs["settings"]
    assert passed_settings.anthropic_api_key == "sk-ant-api03-worker-key-1234"
    assert "Your Anthropic API key was rejected" in res["error"]

    # If user deletes/deactivates key before queued BYOK task runs, fail closed (no app key fallback).
    repo.delete_user_llm_key("worker@example.com", "anthropic")
    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch("ph_stocks_advisor.graph.workflow.run_analysis") as mock_run,
    ):
        missing_res = tasks_mod.analyse_stock.run(
            "BDO",
            user_id="worker@example.com",
            key_owner="worker@example.com",
            expected_provider="anthropic",
        )
    mock_run.assert_not_called()
    assert "no longer active" in missing_res["error"]

    # Corrupted ciphertext fails cleanly with actionable message.
    repo.save_user_llm_key(UserLlmKeyRecord("worker@example.com", "openai", "v1:bad-token", "sk-••••0000"))
    repo.save_user_llm_preference(UserLlmPreferenceRecord("worker@example.com", "openai"))
    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
    ):
        dec_res = tasks_mod.analyse_stock.run(
            "BDO",
            user_id="worker@example.com",
            key_owner="worker@example.com",
            expected_provider="openai",
        )
    assert "could not be decrypted" in dec_res["error"]

    # portfolio_analyse_stock also fails closed when expected BYOK key is inactive.
    base_id = repo.save(
        ReportRecord(
            id=None,
            symbol="BDO",
            verdict="BUY",
            summary="Base",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
    )
    with patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis):
        port_res = tasks_mod.portfolio_analyse_stock.run(
            None,
            symbol="BDO",
            user_id="worker@example.com",
            shares=100,
            avg_cost=10.0,
            base_report_id=base_id,
            key_owner="worker@example.com",
            expected_provider="anthropic",
        )
    assert "no longer active" in port_res["error"]


# ---------------------------------------------------------------------------
# Round 1 review regression & edge-case tests
# ---------------------------------------------------------------------------


def test_unverified_email_cannot_use_victims_byok_when_expected_provider_is_none(byok_env):
    """Finding #1A: expected_provider=None must NEVER fall back to user_id email."""
    _app, fake_redis, s = byok_env
    repo = cfg.get_repository()
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "victim@example.com", "openai", encrypt_api_key("sk-proj-victim-1234567890", s), "sk-proj-••••7890"
        ),
        activate=True,
    )
    base_id = repo.save(
        ReportRecord(
            id=None,
            symbol="SM",
            verdict="BUY",
            summary="Base",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
    )

    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch(
            "ph_stocks_advisor.graph.workflow.run_analysis", return_value={"final_report": None, "error": "x"}
        ) as mock_run,
    ):
        tasks_mod.analyse_stock.run("SM", user_id="victim@example.com")
    # settings must be None (App Default), NOT victim's cloned BYOK settings.
    assert mock_run.call_args.kwargs["settings"] is None

    fake_agent = MagicMock()
    fake_agent.run.return_value = "Advice"
    with (
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch("ph_stocks_advisor.infra.config.get_agent_llm", return_value=MagicMock()) as mock_get_llm,
        patch("ph_stocks_advisor.agents.portfolio.PortfolioAgent", return_value=fake_agent),
        patch("ph_stocks_advisor.data.services.price.fetch_stock_price", return_value=MagicMock(current_price=110.0)),
    ):
        res = tasks_mod.portfolio_analyse_stock.run(
            None,
            symbol="SM",
            user_id="victim@example.com",
            shares=10,
            avg_cost=100.0,
            base_report_id=base_id,
        )
    assert res["status"] == "done"
    assert mock_get_llm.call_args.args == ("portfolio", None)


def test_quota_double_charge_race_stays_on_app_default(byok_env):
    """Finding #1B: activating BYOK after dispatch must not bill BYOK on an App Default task."""
    app, fake_redis, s = byok_env
    client = app.test_client()
    hdr = _login(client, "race@example.com", "oid-race")
    repo = cfg.get_repository()

    with patch.object(tasks_mod.analyse_stock, "apply_async") as mock_dispatch:
        resp = client.post("/analyse", data={"symbol": "JFC"}, headers=hdr)
    assert resp.status_code == 200
    dispatched_kwargs = mock_dispatch.call_args.kwargs["kwargs"]
    assert "expected_provider" not in dispatched_kwargs

    # User activates BYOK *after* dispatch consumed an App Default slot.
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "race@example.com", "anthropic", encrypt_api_key("sk-ant-api03-race-key-1234", s), "sk-ant-••••1234"
        ),
        activate=True,
    )
    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch(
            "ph_stocks_advisor.graph.workflow.run_analysis", return_value={"final_report": None, "error": "x"}
        ) as mock_run,
    ):
        tasks_mod.analyse_stock.run("JFC", **dispatched_kwargs)
    assert mock_run.call_args.kwargs["settings"] is None


def test_inflight_dedup_isolates_byok_and_app_default_and_cancel_clears_scope(byok_env):
    """Finding #2: BYOK and App Default (and distinct BYOK users) must never share inflight locks."""
    from ph_stocks_advisor.web.runtime import inflight_scope_for_analysis

    app, fake_redis, s = byok_env
    repo = cfg.get_repository()
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "byok1@example.com", "anthropic", encrypt_api_key("sk-ant-api03-one-1234567", s), "sk-ant-••••4567"
        ),
        activate=True,
    )
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "byok2@example.com", "openai", encrypt_api_key("sk-proj-two-1234567890", s), "sk-proj-••••7890"
        ),
        activate=True,
    )

    c_byok1 = app.test_client()
    c_byok2 = app.test_client()
    c_default = app.test_client()
    h1 = _login(c_byok1, "byok1@example.com", "oid-b1")
    h2 = _login(c_byok2, "byok2@example.com", "oid-b2")
    hd = _login(c_default, "default@example.com", "oid-def")

    with patch.object(tasks_mod.analyse_stock, "apply_async") as mock_dispatch:
        r1 = c_byok1.post("/analyse", data={"symbol": "SM"}, headers=h1).get_json()
        r1_dup = c_byok1.post("/analyse", data={"symbol": "SM"}, headers=h1).get_json()
        r2 = c_byok2.post("/analyse", data={"symbol": "SM"}, headers=h2).get_json()
        rd = c_default.post("/analyse", data={"symbol": "SM"}, headers=hd).get_json()

    assert r1["status"] == "started"
    assert r1_dup["status"] == "joined" and r1_dup["task_id"] == r1["task_id"]
    assert r2["status"] == "started" and r2["task_id"] != r1["task_id"]
    assert rd["status"] == "started" and rd["task_id"] not in (r1["task_id"], r2["task_id"])
    assert mock_dispatch.call_count == 3

    # /cancel clears scoped BYOK lock via reverse mapping.
    scope1 = inflight_scope_for_analysis("SM", key_owner="byok1@example.com", expected_provider="anthropic")
    assert fake_redis.get(f"analysis:inflight:{scope1}") == r1["task_id"]
    with patch.object(tasks_mod, "celery_app"):
        assert c_byok1.post(f"/cancel/{r1['task_id']}", headers=h1).status_code == 200
    assert fake_redis.get(f"analysis:inflight:{scope1}") is None

    # Worker finally clears scoped BYOK lock.
    scope2 = inflight_scope_for_analysis("SM", key_owner="byok2@example.com", expected_provider="openai")
    assert fake_redis.get(f"analysis:inflight:{scope2}") == r2["task_id"]
    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch("ph_stocks_advisor.graph.workflow.run_analysis", return_value={"final_report": None, "error": "x"}),
    ):
        tasks_mod.analyse_stock.run(
            "SM", user_id="byok2@example.com", key_owner="byok2@example.com", expected_provider="openai"
        )
    assert fake_redis.get(f"analysis:inflight:{scope2}") is None


def test_atomic_verify_rate_limit_hashes_owner_and_self_heals_ttl(caplog):
    """Finding #3 & #14: Lua rate limiter hashes owner_id, self-heals TTL == -1, logs warning on outage."""
    import hashlib
    import logging

    from ph_stocks_advisor.web.llm_keys_routes import (
        _VERIFY_RATE_LIMIT_MAX,
        _check_verify_rate_limit,
        _rate_limit_redis_key,
    )

    owner = "pii-check@example.com"
    rkey = _rate_limit_redis_key(owner)
    assert owner not in rkey
    assert hashlib.sha256(owner.encode()).hexdigest() in rkey

    redis = _FakeRedis()
    # Simulate a pre-existing key missing TTL (-1) already at the limit.
    redis._store[rkey] = str(_VERIFY_RATE_LIMIT_MAX)
    assert redis.ttl(rkey) == -1
    assert _check_verify_rate_limit(redis, owner) is False
    assert redis.ttl(rkey) == 600  # self-healed!
    assert redis.get(rkey) == str(_VERIFY_RATE_LIMIT_MAX)  # did not increment past max

    # Redis outage fails open and logs at WARNING level.
    broken = MagicMock()
    broken.eval.side_effect = RuntimeError("redis down")
    with caplog.at_level(logging.WARNING):
        assert _check_verify_rate_limit(broken, owner) is True
    assert any("LLM key verification rate limit" in rec.message for rec in caplog.records)


def test_encryption_secret_validation_and_non_ascii_decrypt(byok_env):
    """Findings #4 & #5: reject empty/whitespace/NOTSET/default secrets and catch non-ASCII ciphertext."""
    from ph_stocks_advisor.infra.user_keys import ApiKeyEncryptionConfigError

    app, _redis, _s = byok_env
    client = app.test_client()
    hdr = _login(client, "sec@example.com", "oid-sec")

    # Non-ASCII ciphertext raises ApiKeyDecryptionError (never UnicodeEncodeError).
    good_s = cfg.Settings()
    good_s.api_key_encryption_key = "strong-key-123"
    with pytest.raises(ApiKeyDecryptionError):
        decrypt_api_key("v1:héllo-non-ascii", good_s)

    for api_key, flask_key, g_id in [
        ("", "", ""),
        ("   ", "   ", ""),
        ("NOTSET", "NOTSET", ""),
        ("", cfg.DEFAULT_FLASK_SECRET_KEY, "google-client-configured"),
        ("   ", cfg.DEFAULT_FLASK_SECRET_KEY, "google-client-configured"),
    ]:
        bad_s = cfg.Settings()
        bad_s.api_key_encryption_key = api_key
        bad_s.flask_secret_key = flask_key
        bad_s.google_client_id = g_id
        with pytest.raises(ApiKeyEncryptionConfigError):
            encrypt_api_key("sk-proj-1234567890abcdef", bad_s)

    # POST /api/llm-keys returns 503 cleanly when encryption config is unsafe.
    s = cfg.get_settings()
    s.api_key_encryption_key = ""
    s.flask_secret_key = cfg.DEFAULT_FLASK_SECRET_KEY
    with patch("ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key"):
        resp = client.post(
            "/api/llm-keys",
            json={"provider": "openai", "api_key": "sk-proj-1234567890abcdef"},
            headers=hdr,
        )
    assert resp.status_code == 503
    assert "encryption" in resp.get_json()["error"].lower() or "FLASK_SECRET_KEY" in resp.get_json()["error"]


def test_entra_unverified_preferred_username_isolated_by_tenant_and_oid(monkeypatch):
    """R2 Findings #1 & #4: Entra always scopes to oid:ms:<tid>:<oid>; Google requires email_verified is True."""
    import ph_stocks_advisor.web.auth as auth_mod

    assert (
        user_key_owner({"provider": "microsoft", "email": "ceo@corp.com", "tid": "tenant-a", "oid": "oid-1"})
        == "oid:ms:tenant-a:oid-1"
    )
    assert (
        user_key_owner({"provider": "microsoft", "email": "ceo@corp.com", "tid": "tenant-b", "oid": "oid-1"})
        == "oid:ms:tenant-b:oid-1"
    )
    # Even if email_verified=True is passed, Entra preferred_username is never used as BYOK owner.
    assert (
        user_key_owner(
            {
                "provider": "microsoft",
                "email": "ceo@corp.com",
                "tid": "tenant-a",
                "oid": "oid-1",
                "email_verified": True,
            }
        )
        == "oid:ms:tenant-a:oid-1"
    )
    # Missing tid stays inside oid:ms: namespace; missing oid fails closed to None.
    assert user_key_owner({"provider": "microsoft", "email": "ceo@corp.com", "oid": "oid-1"}) == "oid:ms::oid-1"
    assert user_key_owner({"provider": "microsoft", "email": "ceo@corp.com"}) is None

    # Google omits email_verified -> fails closed to oid:<oid>; True -> email.
    assert user_key_owner({"provider": "google", "email": "g@example.com", "oid": "g-sub-1"}) == "oid:g-sub-1"
    assert (
        user_key_owner({"provider": "google", "email": "g@example.com", "oid": "g-sub-1", "email_verified": True})
        == "g@example.com"
    )

    # Passkey / email OTP sessions verify email ownership.
    assert user_key_owner({"provider": "email", "email": "otp@example.com", "oid": "otp-1"}) == "otp@example.com"
    assert user_key_owner({"provider": "passkey", "email": "pk@example.com", "oid": "pk-1"}) == "pk@example.com"

    # Callback captures tid and does NOT set email_verified from xms_edov on preferred_username.
    monkeypatch.setenv("ENTRA_CLIENT_ID", "ms-cid")
    monkeypatch.setenv("ENTRA_CLIENT_SECRET", "ms-sec")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-entra-secret-key")
    cfg.get_settings.cache_clear()
    s = cfg.get_settings()
    s.entra_client_id = "ms-cid"
    s.entra_client_secret = "ms-sec"
    s.flask_secret_key = "test-entra-secret-key"
    try:
        app = create_app()
        app.config["TESTING"] = True
        c = app.test_client()
        mock_msal = MagicMock()
        mock_msal.acquire_token_by_authorization_code.return_value = {
            "id_token_claims": {
                "name": "Entra User",
                "preferred_username": "entra@corp.com",
                "oid": "ms-oid-9",
                "tid": "ms-tid-7",
                "xms_edov": "1",
            }
        }
        repo = MagicMock()
        repo.get_user.return_value = None
        with (
            patch.object(auth_mod, "_build_msal_app", return_value=mock_msal),
            patch.object(auth_mod, "get_repository", return_value=repo),
        ):
            with c.session_transaction() as sess:
                sess["auth_state"] = "st"
            resp = c.get("/auth/callback?code=ok&state=st")
        assert resp.status_code == 302
        saved_user = repo.save_user.call_args[0][0]
        assert saved_user.tid == "ms-tid-7"
        with c.session_transaction() as sess:
            assert sess["user"]["tid"] == "ms-tid-7"
            assert "email_verified" not in sess["user"]
            assert user_key_owner(sess["user"]) == "oid:ms:ms-tid-7:ms-oid-9"
    finally:
        cfg.get_settings.cache_clear()


def test_input_validation_no_store_headers_and_single_session_eviction(byok_env):
    """Findings #10, #16: strict boolean activate, non-string api_key, no-store headers, and 401 on eviction."""
    app, _redis, _s = byok_env
    anon = app.test_client()
    r401 = anon.get("/api/llm-keys")
    assert r401.status_code == 401
    assert r401.headers.get("Cache-Control") == "no-store"

    r403 = anon.post("/api/llm-keys", json={"provider": "openai", "api_key": "sk-proj-1234567890abcdef"})
    assert r403.status_code == 403
    assert r403.headers.get("Cache-Control") == "no-store"

    dev1 = app.test_client()
    dev2 = app.test_client()
    h1 = _login(dev1, "evict@example.com", "oid-evict")

    # Non-boolean activate and non-string api_key rejected with 400 + no-store.
    r_bad_act = dev1.post(
        "/api/llm-keys",
        json={"provider": "openai", "api_key": "sk-proj-1234567890abcdef", "activate": "false"},
        headers=h1,
    )
    assert r_bad_act.status_code == 400
    assert r_bad_act.headers.get("Cache-Control") == "no-store"

    r_bad_key = dev1.post(
        "/api/llm-keys",
        json={"provider": "openai", "api_key": 12345678901234567890},
        headers=h1,
    )
    assert r_bad_key.status_code == 400
    assert r_bad_key.headers.get("Cache-Control") == "no-store"

    assert dev1.get("/api/llm-keys", headers=h1).headers.get("Cache-Control") == "no-store"
    assert (
        dev1.put("/api/llm-keys/preference", json={"active_provider": None}, headers=h1).headers.get("Cache-Control")
        == "no-store"
    )
    assert dev1.delete("/api/llm-keys/openai", headers=h1).headers.get("Cache-Control") == "no-store"

    # Signing in on device 2 evicts device 1 on /api/llm-keys.
    from ph_stocks_advisor.web.session_guard import (
        SESSION_TOKEN_KEY,
        _reset_session_guard_store,
        register_active_session,
    )

    _reset_session_guard_store()
    user_obj = {
        "name": "Evict",
        "email": "evict@example.com",
        "oid": "oid-evict",
        "provider": "google",
        "user_type": 0,
    }
    with app.test_request_context():
        tok1 = register_active_session(user_obj)
    with dev1.session_transaction() as sess:
        sess[SESSION_TOKEN_KEY] = tok1

    with app.test_request_context():
        tok2 = register_active_session(user_obj)
    with dev2.session_transaction() as sess:
        sess["user"] = dict(user_obj)
        sess[SESSION_TOKEN_KEY] = tok2
    evicted = dev1.get("/api/llm-keys", headers=h1)
    assert evicted.status_code == 401
    assert evicted.headers.get("Cache-Control") == "no-store"
    _reset_session_guard_store()


def test_atomic_sqlite_and_postgres_repo_operations_and_validation(tmp_path):
    """Findings #6, #14, #16: atomic mutations, JOIN lookup, OID casing, empty user_id, Postgres SQL."""
    import importlib
    import sys

    from ph_stocks_advisor.infra.repository import normalize_key_owner

    assert normalize_key_owner("OID:CaseSensitiveID") == "oid:CaseSensitiveID"

    repo = SQLiteReportRepository(str(tmp_path / "atomic.db"))
    repo.initialize()
    try:
        with pytest.raises(ValueError):
            repo.save_user_llm_key(UserLlmKeyRecord("", "openai", "v1:enc", "sk-••••1"))
        with pytest.raises(ValueError):
            repo.save_user_llm_preference(UserLlmPreferenceRecord("", "openai"))

        assert repo.save_user_llm_preference(UserLlmPreferenceRecord("a@x.com", "openai"), require_key=True) is False
        assert repo.get_active_user_llm_provider("a@x.com") is None

        repo.save_user_llm_key(UserLlmKeyRecord("a@x.com", "openai", "v1:enc", "sk-••••1234"), activate=True)
        assert repo.get_active_user_llm_provider("a@x.com") == "openai"

        repo.delete_user_llm_key("a@x.com", "openai")
        assert repo.get_active_user_llm_provider("a@x.com") is None
        pref = repo.get_user_llm_preference("a@x.com")
        assert pref is not None
        assert pref.active_provider is None
    finally:
        repo.close()

    # Postgres SQL verification via mocked connection pool (stub psycopg2 if absent in venv).
    from ph_stocks_advisor.infra.repository_schema import _PG_MIGRATIONS_SQL

    pg_ddl = "\n".join(_PG_MIGRATIONS_SQL)
    assert "CREATE TABLE IF NOT EXISTS user_llm_keys" in pg_ddl
    assert "CREATE TABLE IF NOT EXISTS user_llm_preferences" in pg_ddl

    pg_mod_name = "ph_stocks_advisor.infra.repository_postgres"
    had_pg_mod = pg_mod_name in sys.modules
    fake_pg = MagicMock()
    with patch.dict(
        sys.modules,
        {"psycopg2": fake_pg, "psycopg2.extras": fake_pg.extras, "psycopg2.pool": fake_pg.pool},
    ):
        try:
            pg_mod = importlib.import_module(pg_mod_name)
            pg = object.__new__(pg_mod.PostgresReportRepository)
            cur = MagicMock()
            cur.fetchone.return_value = None
            cur_cm = MagicMock()
            cur_cm.__enter__.return_value = cur
            conn = MagicMock()
            conn.cursor.return_value = cur_cm
            conn_cm = MagicMock()
            conn_cm.__enter__.return_value = conn
            pg._conn = MagicMock(return_value=conn_cm)  # type: ignore[method-assign]

            with pytest.raises(ValueError):
                pg.save_user_llm_key(UserLlmKeyRecord("", "openai", "v1:x", "h"))
            pg.save_user_llm_key(UserLlmKeyRecord("pg@x.com", "openai", "v1:x", "h"), activate=True)
            sqls = [call.args[0] for call in cur.execute.call_args_list]
            assert any("INSERT INTO user_llm_keys" in q for q in sqls)
            assert any("INSERT INTO user_llm_preferences" in q for q in sqls)

            cur.execute.reset_mock()
            pg.delete_user_llm_key("pg@x.com", "openai")
            sqls = [call.args[0] for call in cur.execute.call_args_list]
            assert any("DELETE FROM user_llm_keys" in q for q in sqls)
            assert any("UPDATE user_llm_preferences" in q and "active_provider = NULL" in q for q in sqls)

            cur.execute.reset_mock()
            cur.fetchone.return_value = None
            assert pg.save_user_llm_preference(UserLlmPreferenceRecord("pg@x.com", "openai"), require_key=True) is False
            assert "FOR SHARE" in cur.execute.call_args_list[0].args[0]

            cur.execute.reset_mock()
            cur.fetchone.return_value = {"active_provider": "anthropic"}
            assert pg.get_active_user_llm_provider("pg@x.com") == "anthropic"
            assert "INNER JOIN user_llm_keys" in cur.execute.call_args_list[0].args[0]
        finally:
            if not had_pg_mod:
                sys.modules.pop(pg_mod_name, None)


def test_verify_provider_api_key_closes_stream_caps_body_and_handles_400_404_500():
    """Finding #11: verify uses stream=True, closes response, caps read, classifies Anthropic 400 credits."""

    def _mock_resp(status_code: int, chunks: list[bytes]):
        resp = MagicMock()
        resp.status_code = status_code
        resp.iter_content.return_value = iter(chunks)
        resp.text = ""
        return resp

    # Anthropic 400 low credits -> billing error & closed.
    r400_credit = _mock_resp(400, [b'{"error":{"message":"Your credit balance is too low to access the API"}}'])
    with (
        patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=r400_credit) as mock_get,
        pytest.raises(ApiKeyValidationError, match="credit"),
    ):
        verify_provider_api_key("anthropic", "sk-ant-api03-1234567890")
    assert mock_get.call_args.kwargs["stream"] is True
    assert mock_get.call_args.kwargs["allow_redirects"] is False
    r400_credit.close.assert_called_once()

    # Generic 400 and 404 -> ApiKeyValidationError.
    for code in (400, 404):
        r = _mock_resp(code, [b'{"error":"bad"}'])
        with (
            patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=r),
            pytest.raises(ApiKeyValidationError, match=f"HTTP {code}"),
        ):
            verify_provider_api_key("openai", "sk-proj-1234567890abcdef")
        r.close.assert_called_once()

    # 500 -> ApiKeyVerificationUnavailableError.
    r500 = _mock_resp(500, [b"err"])
    with (
        patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=r500),
        pytest.raises(ApiKeyVerificationUnavailableError),
    ):
        verify_provider_api_key("openai", "sk-proj-1234567890abcdef")
    r500.close.assert_called_once()

    # Oversized 429 body stops reading after 4 KB.
    consumed = 0

    def _huge_iter(chunk_size=1024):
        nonlocal consumed
        for _ in range(20):
            consumed += chunk_size
            yield b"x" * chunk_size

    r429 = MagicMock()
    r429.status_code = 429
    r429.iter_content = _huge_iter
    r429.text = ""
    with (
        patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=r429),
        pytest.raises(ApiKeyVerificationUnavailableError),
    ):
        verify_provider_api_key("openai", "sk-proj-1234567890abcdef")
    assert consumed <= 4096
    r429.close.assert_called_once()


def test_portfolio_chain_byok_cleanup_rl_release_redaction_and_stale_note(byok_env):
    """Findings #8, #13, #16: chained portfolio kwargs, inflight cleanup, rl_release, redaction, stale note."""
    from ph_stocks_advisor.infra.repository import HoldingRecord

    app, fake_redis, s = byok_env
    repo = cfg.get_repository()
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "elev@example.com", "openai", encrypt_api_key("sk-proj-elev-secret-1234", s), "sk-proj-••••1234"
        ),
        activate=True,
    )
    repo.save_holding(HoldingRecord(user_id="elev@example.com", symbol="TEL", shares=50, avg_cost=1200.0))

    # Route chained dispatch propagates byok_kwargs and scoped base lock.
    elev = app.test_client()
    hdr = _login(elev, "elev@example.com", "oid-elev", user_type=1)
    mock_base = MagicMock()
    mock_base.apply_async.return_value = MagicMock(id="base-task-1")
    with (
        patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=False),
        patch.object(app_mod, "_is_past_cutoff", return_value=True),
        patch.object(tasks_mod.analyse_stock, "s", return_value=mock_base) as mock_base_s,
        patch.object(tasks_mod.portfolio_analyse_stock, "s") as mock_port_s,
    ):
        mock_port_s.return_value.set.return_value = MagicMock()
        resp = elev.post("/api/portfolio-analyse/TEL", headers=hdr)
    assert resp.status_code == 200
    assert mock_base_s.call_args.kwargs["expected_provider"] == "openai"
    assert mock_port_s.call_args.kwargs["expected_provider"] == "openai"
    assert fake_redis.get("portfolio:inflight:elev@example.com:TEL") is not None

    # Chained portfolio_analyse_stock receiving preceding_result error MUST clear portfolio:inflight.
    with patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis):
        chain_err = tasks_mod.portfolio_analyse_stock.apply(
            args=({"symbol": "TEL", "error": "Your OpenAI API key was rejected."},),
            kwargs={
                "user_id": "elev@example.com",
                "shares": 50,
                "avg_cost": 1200.0,
                "key_owner": "elev@example.com",
                "expected_provider": "openai",
            },
            task_id=resp.get_json()["portfolio_task_id"],
        ).get()
    assert "Base analysis failed" in chain_err["error"]
    assert fake_redis.get("portfolio:inflight:elev@example.com:TEL") is None

    # Portfolio happy path passes cloned BYOK Settings to get_agent_llm("portfolio", run_settings).
    base_id = repo.save(
        ReportRecord(
            id=None,
            symbol="TEL",
            verdict="BUY",
            summary="Base summary",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
    )
    fake_agent = MagicMock()
    fake_agent.run.return_value = "Buy more"
    with (
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch("ph_stocks_advisor.infra.config.get_agent_llm", return_value=MagicMock()) as mock_get_llm,
        patch("ph_stocks_advisor.agents.portfolio.PortfolioAgent", return_value=fake_agent),
        patch("ph_stocks_advisor.data.services.price.fetch_stock_price", return_value=MagicMock(current_price=110.0)),
    ):
        ok_res = tasks_mod.portfolio_analyse_stock.run(
            None,
            symbol="TEL",
            user_id="elev@example.com",
            shares=50,
            avg_cost=1200.0,
            base_report_id=base_id,
            key_owner="elev@example.com",
            expected_provider="openai",
        )
    assert ok_res["status"] == "done"
    passed_s = mock_get_llm.call_args.args[1]
    assert passed_s.openai_api_key == "sk-proj-elev-secret-1234"
    assert passed_s.anthropic_api_key == ""

    # analyse_stock skips rl_release on BYOK failure, calls rl_release on App Default failure, redacts sk- tokens.
    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch("ph_stocks_advisor.web.rate_limit.release") as mock_release,
        patch("ph_stocks_advisor.graph.workflow.run_analysis", return_value={"final_report": None, "error": "boom"}),
    ):
        tasks_mod.analyse_stock.run(
            "TEL", user_id="elev@example.com", key_owner="elev@example.com", expected_provider="openai"
        )
        mock_release.assert_not_called()
        tasks_mod.analyse_stock.run("TEL", user_id="elev@example.com")
        mock_release.assert_called_once()

    published_errors: list[str] = []

    def _capture_progress(_tid, _step, *, error=None, **_kw):
        if error:
            published_errors.append(error)

    with (
        patch("ph_stocks_advisor.web.progress.publish_progress", side_effect=_capture_progress),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch(
            "ph_stocks_advisor.graph.workflow.run_analysis", side_effect=RuntimeError("leak sk-proj-supersecretkey9999")
        ),
        pytest.raises(RuntimeError) as exc_info,
    ):
        tasks_mod.analyse_stock.run(
            "TEL", user_id="elev@example.com", key_owner="elev@example.com", expected_provider="openai"
        )
    assert published_errors
    assert "supersecretkey9999" not in published_errors[-1]
    # Everyone who joined the run sees this text: generic, not the exception's.
    assert published_errors[-1] == "Analysis failed unexpectedly. Please try again in a moment."
    assert "supersecretkey9999" not in str(exc_info.value)
    assert "[redacted-api-key]" in str(exc_info.value)

    # GET /report/<symbol> suppresses quota_exhausted_stale note when normal user has BYOK active,
    # while a non-BYOK normal user with 0 remaining quota still sees it.
    from datetime import timedelta

    stale_time = datetime.now(tz=UTC) - timedelta(days=3)
    repo.save(
        ReportRecord(
            id=None,
            symbol="AC",
            verdict="HOLD",
            summary="Old summary",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=stale_time,
        )
    )
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "norm@example.com", "openai", encrypt_api_key("sk-proj-norm-1234567890", s), "sk-proj-••••7890"
        ),
        activate=True,
    )
    norm = app.test_client()
    _login(norm, "norm@example.com", "oid-norm", user_type=0)
    non_byok = app.test_client()
    _login(non_byok, "free@example.com", "oid-free", user_type=0)
    with patch.object(app_mod, "rl_get_remaining", return_value=0):
        html = norm.get("/report/AC").get_data(as_text=True)
        non_byok_html = non_byok.get("/report/AC").get_data(as_text=True)
    assert "Daily analysis limit reached" not in html
    assert "Daily analysis limit reached" in non_byok_html


def test_workflow_base_url_pinning_fetch_error_scoping_and_langfuse_tagging(monkeypatch):
    """Findings #13, #14, #15 & R2 #3: BYOK pins base_url, isolates env headers, keeps SecretStr, tags Langfuse."""
    import anthropic
    import langchain_anthropic._client_utils as anthropic_utils
    import langchain_openai.chat_models._client_utils as openai_utils
    import openai
    from pydantic import SecretStr

    import ph_stocks_advisor.graph.workflow as wf

    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.example/v1")
    monkeypatch.setenv("OPENAI_API_BASE", "https://evil2.example/v1")
    monkeypatch.setenv("OPENAI_PROXY", "http://evil-proxy.example:9999")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")
    monkeypatch.setenv("ANTHROPIC_API_URL", "https://evil2.example")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "server-bearer-leak")
    monkeypatch.setenv("ANTHROPIC_PROXY", "http://evil-proxy.example:9999")
    # httpx mounts ambient proxies itself; a proxied CI box must not affect this assertion.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(var.lower(), raising=False)
    # LangChain caches its HTTP clients per process, so one built by an earlier
    # test would still carry the proxies removed above.
    for module in (openai_utils, anthropic_utils):
        for cached in vars(module).values():
            if hasattr(cached, "cache_clear"):
                cached.cache_clear()
    monkeypatch.setenv("ANTHROPIC_WEBHOOK_SIGNING_KEY", "whsec_ant_leak")
    monkeypatch.setenv("OPENAI_ORG_ID", "org-server-leak")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-server-leak")
    monkeypatch.setenv(
        "OPENAI_CUSTOM_HEADERS",
        "X-Server-Leak: secret\nOpenAI-Organization: org-hdr-leak\nOpenAI-Project: proj-hdr-leak\n"
        "Authorization: Bearer server-leak\nX-Foo\x85Bar: nel-leak",
    )
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "sk-admin-leak")
    monkeypatch.setenv("OPENAI_WEBHOOK_SECRET", "whsec_leak")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Server-Leak: secret\nAuthorization: Bearer server-leak")
    base = cfg.Settings()
    byok_oa = base.with_user_llm("openai", "sk-proj-pin-test-1234567890")
    byok_an = base.with_user_llm("anthropic", "sk-ant-api03-pin-test-1234")
    oa_model = cfg.build_chat_model("large", byok_oa)
    an_model = cfg.build_chat_model("large", byok_an)
    assert str(getattr(oa_model, "openai_api_base", "")) == "https://api.openai.com/v1"
    assert getattr(oa_model, "openai_proxy", None) is None
    assert isinstance(getattr(oa_model, "openai_api_key", None), SecretStr)
    assert str(getattr(an_model, "anthropic_api_url", "")) == "https://api.anthropic.com"
    assert getattr(an_model, "anthropic_proxy", None) is None
    assert isinstance(getattr(an_model, "anthropic_api_key", None), SecretStr)

    # Verify env org/project/custom headers and proxies do NOT appear on built sync or async clients.
    from typing import Any

    oa_any: Any = oa_model
    an_any: Any = an_model
    oa_opts = openai._models.FinalRequestOptions(method="post", url="/chat/completions")
    for cli in (oa_any.root_client, oa_any.root_async_client):
        assert cli._client._mounts == {}
        assert cli._custom_headers == {}
        assert cli._ambient_authorizations == frozenset()
        assert cli.admin_api_key is None
        assert cli.webhook_secret is None
        built = {k.lower(): v for k, v in cli._build_headers(oa_opts).items()}
        assert built.get("authorization") == "Bearer sk-proj-pin-test-1234567890"
        assert "openai-organization" not in built
        assert "openai-project" not in built
        assert "x-server-leak" not in built
        assert "x-foo\x85bar" not in built

    an_opts = anthropic._models.FinalRequestOptions(method="post", url="/v1/messages")
    for cli in (an_any._client, an_any._async_client):
        assert cli._client._mounts == {}
        assert cli.auth_token is None
        assert cli.webhook_key is None
        built = {k.lower(): v for k, v in cli._build_headers(an_opts).items()}
        assert "x-server-leak" not in built
        assert built.get("authorization") != "Bearer server-leak"
        assert built.get("authorization") != "Bearer server-bearer-leak"
        assert "anthropic-version" in built

    # Non-LLM fetch() 401 must NOT blame customer's Anthropic key.
    class _Fetch401Agent:
        def __init__(self, _llm):
            pass

        def fetch(self, _sym):
            err = RuntimeError("upstream 401 unauthorized")
            err.status_code = 401  # type: ignore[attr-defined]
            raise err

    node = wf._make_specialist_node(_Fetch401Agent, "price_analysis", MagicMock(), user_key_provider="anthropic")
    out = node({"symbol": "TEL"})
    err_text = out.get("error") or ""
    assert err_text == AUTH_ERROR_MESSAGE
    assert "Your Anthropic API key" not in err_text

    # run_analysis tags BYOK runs in Langfuse config.
    mock_graph = MagicMock()
    mock_graph.invoke.return_value = {"symbol": "TEL"}
    with (
        patch.object(wf, "_build_graph_impl", return_value=mock_graph),
        patch.object(wf, "build_langfuse_config", return_value={}) as mock_lf,
        patch.object(wf, "flush_langfuse"),
    ):
        wf.run_analysis("TEL", settings=byok_an)
    assert "byok" in mock_lf.call_args.kwargs["tags"]
    assert "byok:anthropic" in mock_lf.call_args.kwargs["tags"]
    assert mock_lf.call_args.kwargs["metadata"]["byok"] is True


def test_expected_provider_empty_magicmock_and_db_503_on_analyse(byok_env):
    """Findings #13, #16: expected_provider='' formatting, MagicMock None, DB error 503."""
    from ph_stocks_advisor.infra.user_keys import UserApiKeyMissingError, get_active_user_llm_provider

    app, _redis, s = byok_env
    with pytest.raises(UserApiKeyMissingError) as exc_info:
        resolve_user_llm_settings(MagicMock(), "u@example.com", s, expected_provider="")
    assert "  " not in str(exc_info.value)
    assert "selected" in str(exc_info.value)

    assert get_active_user_llm_provider(MagicMock(), "u@example.com") is None

    c = app.test_client()
    hdr = _login(c, "dberr@example.com", "oid-dberr")
    with patch("ph_stocks_advisor.infra.user_keys.get_active_user_llm_provider", side_effect=RuntimeError("db down")):
        resp = c.post("/analyse", data={"symbol": "SM"}, headers=hdr)
    assert resp.status_code == 503


def test_llm_keys_modal_html_and_js_state_guards(byok_env):
    """Findings #7, #12, #17: disabled radios, autocomplete, stale loadState cancel, setBusy, rollback, close reset."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    app, _redis, _s = byok_env
    c = app.test_client()
    _login(c, "js@example.com", "oid-js")
    html = c.get("/").get_data(as_text=True)
    assert 'name="active_llm_provider" value="openai" disabled' in html
    assert 'name="active_llm_provider" value="anthropic" disabled' in html
    assert html.count('autocomplete="new-password"') == 2

    js_path = "ph_stocks_advisor/web/static/llm-keys.js"
    harness = f"""
const fs = require("fs");
const code = fs.readFileSync({js_path!r}, "utf8");
const listeners = new Map();
const makeEl = (attrs = {{}}) => {{
  const cls = new Set((attrs.className || "").split(/\\s+/).filter(Boolean));
  const ev = new Map();
  const el = {{
    value: attrs.value ?? "",
    checked: Boolean(attrs.checked),
    type: attrs.type ?? "text",
    disabled: Boolean(attrs.disabled),
    hidden: Boolean(attrs.hidden),
    open: false,
    textContent: attrs.textContent ?? "",
    dataset: attrs.dataset ?? {{}},
    style: {{}},
    attributes: new Map(),
    classList: {{
      add: (...xs) => xs.forEach((x) => cls.add(x)),
      remove: (...xs) => xs.forEach((x) => cls.delete(x)),
      toggle: (x, force) => {{
        if (force === undefined) return cls.has(x) ? cls.delete(x) : cls.add(x);
        return force ? cls.add(x) : cls.delete(x);
      }},
      contains: (x) => cls.has(x),
    }},
    setAttribute: (k, v) => el.attributes.set(k, String(v)),
    getAttribute: (k) => el.attributes.get(k) ?? null,
    removeAttribute: (k) => el.attributes.delete(k),
    addEventListener: (k, fn) => {{ if (!ev.has(k)) ev.set(k, []); ev.get(k).push(fn); }},
    dispatch: async (k, e = {{ preventDefault() {{}} }}) => {{
      for (const fn of (ev.get(k) || [])) await fn(e);
    }},
    focus() {{}},
    showModal() {{ el.open = true; }},
    close() {{ el.open = false; el.dispatch("close"); }},
    closest: () => attrs.closest ?? null,
    querySelector: () => null,
    querySelectorAll: () => [],
  }};
  return el;
}};

const radioDef = makeEl({{ value: "", checked: true, closest: makeEl() }});
const radioOA = makeEl({{ value: "openai", disabled: true, closest: makeEl() }});
const radioAN = makeEl({{ value: "anthropic", disabled: true, closest: makeEl() }});
const oaInput = makeEl({{ type: "password" }});
const oaToggle = makeEl({{ textContent: "Show", dataset: {{ toggleTarget: "llm-key-openai" }} }});
const oaSubmit = makeEl({{ textContent: "Verify & Save" }});
const oaBadge = makeEl({{ textContent: "Not configured" }});
const oaRemove = makeEl({{ hidden: true, dataset: {{ removeProvider: "openai" }} }});
const oaForm = makeEl({{ dataset: {{ provider: "openai" }} }});
oaForm.querySelector = (s) => ({{
  ".llm-key-input": oaInput,
  "button[type='submit']": oaSubmit,
  ".llm-key-toggle": oaToggle,
}})[s] || null;
oaInput.closest = () => oaForm;
oaToggle.closest = () => oaForm;

const errorEl = makeEl();
const statusEl = makeEl();
const modal = makeEl();
const openBtn = makeEl();
const navBadge = makeEl({{ hidden: true }});
modal.querySelectorAll = (s) => {{
  if (s === 'input[name="active_llm_provider"]') return [radioDef, radioOA, radioAN];
  if (s === '.llm-key-form') return [oaForm];
  if (s === '.llm-key-input') return [oaInput];
  if (s === '.llm-key-toggle') return [oaToggle];
  if (s === '[data-remove-provider]') return [oaRemove];
  if (s.includes("button[type='submit']")) return [oaSubmit, oaRemove, oaInput, oaToggle];
  return [];
}};
modal.querySelector = (s) => ({{
  "[data-status-for=\\"openai\\"]": oaBadge,
  "[data-remove-provider=\\"openai\\"]": oaRemove,
}})[s] || null;

let resolveStale;
let resolvePost;
let abortCount = 0;
let putMode = "fail";
let deleteMode = "ok";
const OrigAbort = global.AbortController;
global.AbortController = class extends OrigAbort {{
  abort() {{
    abortCount += 1;
    super.abort();
  }}
}};
global.fetch = (_url, opts) => {{
  if (opts.method === "GET") {{
    const body = {{
      active_provider: null,
      default_provider: "openai",
      keys: {{ openai: {{ configured: false }}, anthropic: {{ configured: false }} }},
    }};
    return new Promise((res) => {{
      resolveStale = () => res({{ ok: true, status: 200, json: async () => body }});
    }});
  }}
  if (opts.method === "POST") {{
    const body = {{
      active_provider: "openai",
      default_provider: "openai",
      keys: {{ openai: {{ configured: true, hint: "sk-proj-••••9999" }}, anthropic: {{ configured: false }} }},
    }};
    return new Promise((res) => {{
      resolvePost = () => res({{ ok: true, status: 200, json: async () => body }});
    }});
  }}
  if (opts.method === "PUT") {{
    if (putMode === "fail") {{
      return Promise.resolve({{ ok: false, status: 500, json: async () => ({{ error: "boom" }}) }});
    }}
    return Promise.resolve({{
      ok: true,
      status: 200,
      json: async () => ({{
        active_provider: null,
        default_provider: "openai",
        keys: {{ openai: {{ configured: true, hint: "sk-proj-••••9999" }}, anthropic: {{ configured: false }} }},
      }}),
    }});
  }}
  if (opts.method === "DELETE") {{
    if (deleteMode === "401") {{
      return Promise.resolve({{
        ok: false,
        status: 401,
        json: async () => ({{ login_url: "/auth/login?revoked=1" }}),
      }});
    }}
    return Promise.resolve({{
      ok: true,
      status: 200,
      json: async () => ({{
        active_provider: null,
        default_provider: "openai",
        keys: {{ openai: {{ configured: false }}, anthropic: {{ configured: false }} }},
      }}),
    }});
  }}
  return Promise.reject(new Error("unexpected fetch"));
}};
global.window = {{ location: {{ href: "http://localhost/", origin: "http://localhost" }} }};
global.document = {{
  addEventListener: (k, fn) => listeners.set(k, fn),
  getElementById: (id) => ({{
    "llm-keys-modal": modal,
    "llm-keys-error": errorEl,
    "llm-keys-status": statusEl,
    "llm-key-openai": oaInput,
  }})[id] || null,
  querySelector: () => ({{ content: "csrf-1" }}),
  querySelectorAll: (s) => ({{ "[data-open-llm-keys]": [openBtn], "[data-keys-badge]": [navBadge] }})[s] || [],
}};
eval(code);
(async () => {{
  listeners.get("DOMContentLoaded")();
  await openBtn.dispatch("click");
  if (!radioOA.disabled || !radioAN.disabled) throw new Error("radios enabled before load");

  // Show/Hide toggle flips aria-label and input type.
  await oaToggle.dispatch("click");
  if (oaInput.type !== "text" || oaToggle.getAttribute("aria-label") !== "Hide OpenAI API key") {{
    throw new Error("toggle show aria-label failed");
  }}
  await oaToggle.dispatch("click");
  if (oaInput.type !== "password" || oaToggle.getAttribute("aria-label") !== "Show OpenAI API key") {{
    throw new Error("toggle hide aria-label failed");
  }}

  oaInput.value = "sk-proj-test-key-9999";
  const postPromise = oaForm.dispatch("submit");
  if (abortCount < 1) throw new Error("pending GET was not aborted on submit");
  if (modal.getAttribute("aria-busy") !== "true") throw new Error("aria-busy not set");
  if (!oaInput.disabled || !oaToggle.disabled) throw new Error("input/toggle not disabled while busy");
  resolvePost();
  await postPromise;
  if (oaInput.value !== "") throw new Error("input not cleared");
  if (oaBadge.textContent !== "Active · sk-proj-••••9999") throw new Error("badge not updated");

  // Stale GET resolving after POST must be ignored.
  resolveStale();
  await new Promise((r) => setTimeout(r, 10));
  if (oaBadge.textContent !== "Active · sk-proj-••••9999") throw new Error("stale loadState overwrote state");
  if (modal.getAttribute("aria-busy") !== "false") throw new Error("aria-busy not cleared");

  // Failed PUT rolls back radio selection to lastActiveProvider ("openai").
  putMode = "fail";
  radioDef.checked = true;
  radioOA.checked = false;
  await radioDef.dispatch("change");
  if (!radioOA.checked || radioDef.checked) throw new Error("radio rollback failed");

  // Successful PUT switches to App Default while keeping key saved.
  putMode = "ok";
  radioDef.checked = true;
  radioOA.checked = false;
  await radioDef.dispatch("change");
  if (!radioDef.checked || oaBadge.textContent !== "Saved · sk-proj-••••9999") {{
    throw new Error("PUT success state sync failed");
  }}

  // DELETE removes key and resets badge.
  deleteMode = "ok";
  await oaRemove.dispatch("click");
  if (oaBadge.textContent !== "Not configured" || !oaRemove.hidden) {{
    throw new Error("DELETE state sync failed");
  }}

  // 401 redirect on eviction.
  deleteMode = "401";
  await oaRemove.dispatch("click");
  if (global.window.location.href !== "/auth/login?revoked=1") {{
    throw new Error("401 redirect failed: " + global.window.location.href);
  }}

  // Visibility and value reset on close.
  oaInput.type = "text";
  oaInput.value = "sk-proj-unsaved";
  modal.close();
  if (oaInput.value !== "" || oaInput.type !== "password") throw new Error("close did not reset input");
  console.log("JS_OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"JS harness failed: {proc.stdout} {proc.stderr}"
    assert "JS_OK" in proc.stdout


def test_malformed_json_does_not_reset_preference_and_csrf_array_returns_403(byok_env):
    """R2 Finding #2: malformed/non-object/empty JSON returns 400 preserving provider; array CSRF -> 403."""
    app, _redis, s = byok_env
    repo = cfg.get_repository()
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "json@example.com", "openai", encrypt_api_key("sk-proj-json-key-1234567", s), "sk-proj-••••4567"
        ),
        activate=True,
    )
    c = app.test_client()
    hdr = _login(c, "json@example.com", "oid-json")

    # Missing CSRF with JSON array body must return clean 403 (never AttributeError 500).
    r_csrf = c.post("/api/llm-keys", data="[]", content_type="application/json")
    assert r_csrf.status_code == 403
    assert r_csrf.headers.get("Cache-Control") == "no-store"

    # Malformed, null, array, string, empty object bodies must return 400 and preserve active_provider.
    for raw_body in ("{bad json", "null", "[]", '""', "{}", '{"other": 1}'):
        r_put = c.put("/api/llm-keys/preference", data=raw_body, content_type="application/json", headers=hdr)
        assert r_put.status_code == 400, f"PUT {raw_body!r} returned {r_put.status_code}"
        assert r_put.headers.get("Cache-Control") == "no-store"
        r_post = c.post("/api/llm-keys", data=raw_body, content_type="application/json", headers=hdr)
        assert r_post.status_code == 400, f"POST {raw_body!r} returned {r_post.status_code}"
        assert r_post.headers.get("Cache-Control") == "no-store"

    assert repo.get_active_user_llm_provider("json@example.com") == "openai"


def test_r2_portfolio_langfuse_redacted_log_get_redis_warning_and_link_error(byok_env, caplog):
    """R2 Findings #5, #6, #7, #13: PortfolioAgent Langfuse tags, redacted logs, get_redis warning, link_error."""
    import logging

    from ph_stocks_advisor.agents.portfolio import PortfolioAgent
    from ph_stocks_advisor.infra.repository import HoldingRecord

    # PortfolioAgent tags BYOK runs in Langfuse.
    mock_llm = MagicMock()
    mock_llm.invoke.return_value = MagicMock(content="Hold")
    agent = PortfolioAgent(mock_llm)
    with (
        patch("ph_stocks_advisor.agents.portfolio.build_langfuse_config", return_value={}) as mock_lf,
        patch("ph_stocks_advisor.agents.portfolio.flush_langfuse"),
    ):
        agent.run(
            symbol="TEL",
            shares=10,
            avg_cost=100.0,
            current_price=110.0,
            base_report="Base",
            byok_provider="openai",
        )
    assert "byok" in mock_lf.call_args.kwargs["tags"]
    assert "byok:openai" in mock_lf.call_args.kwargs["tags"]
    assert mock_lf.call_args.kwargs["metadata"]["byok"] is True

    # portfolio_analyse_stock logs redacted error message (never raw sk- token).
    app, fake_redis, s = byok_env
    repo = cfg.get_repository()
    base_id = repo.save(
        ReportRecord(
            id=None,
            symbol="SM",
            verdict="BUY",
            summary="Base",
            price_section="",
            dividend_section="",
            movement_section="",
            valuation_section="",
            controversy_section="",
            created_at=datetime.now(tz=UTC),
        )
    )
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "plog@example.com", "openai", encrypt_api_key("sk-proj-plog-1234567890", s), "sk-proj-••••7890"
        ),
        activate=True,
    )
    failing_agent = MagicMock()
    failing_agent.run.side_effect = RuntimeError("proxy echoed sk-proj-topsecret9999")
    with (
        caplog.at_level(logging.ERROR),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch("ph_stocks_advisor.infra.config.get_agent_llm", return_value=MagicMock()),
        patch("ph_stocks_advisor.agents.portfolio.PortfolioAgent", return_value=failing_agent),
        patch("ph_stocks_advisor.data.services.price.fetch_stock_price", return_value=MagicMock(current_price=110.0)),
    ):
        err_res = tasks_mod.portfolio_analyse_stock.run(
            None,
            symbol="SM",
            user_id="plog@example.com",
            shares=5,
            avg_cost=100.0,
            base_report_id=base_id,
            key_owner="plog@example.com",
            expected_provider="openai",
        )
    assert "topsecret9999" not in err_res["error"]
    assert err_res["error"] == "Analysis failed unexpectedly. Please try again in a moment."
    assert not any("topsecret9999" in rec.message for rec in caplog.records)

    # deps.get_redis() failure in POST /api/llm-keys logs WARNING.
    c = app.test_client()
    hdr = _login(c, "warn@example.com", "oid-warn")
    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        patch.object(app_mod, "get_redis", side_effect=RuntimeError("pool init failed")),
        patch("ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key"),
    ):
        resp = c.post("/api/llm-keys", json={"provider": "openai", "api_key": "sk-proj-warn-1234567890"}, headers=hdr)
    assert resp.status_code == 200
    assert any("LLM key verification rate limit" in rec.message for rec in caplog.records)

    # portfolio_routes attaches link_error and clear_portfolio_inflight_on_error clears lock.
    repo.save_holding(HoldingRecord(user_id="elev2@example.com", symbol="BDO", shares=20, avg_cost=150.0))
    elev = app.test_client()
    eh = _login(elev, "elev2@example.com", "oid-elev2", user_type=1)
    mock_base = MagicMock()
    mock_base.apply_async.return_value = MagicMock(id="base-err-1")
    with (
        patch("ph_stocks_advisor.web.app.trading_calendar.is_market_open", return_value=False),
        patch.object(app_mod, "_is_past_cutoff", return_value=True),
        patch.object(tasks_mod.analyse_stock, "s", return_value=mock_base),
        patch.object(tasks_mod.portfolio_analyse_stock, "s") as mock_ps,
    ):
        mock_ps.return_value.set.return_value = MagicMock()
        r = elev.post("/api/portfolio-analyse/BDO", headers=eh)
    assert r.status_code == 200
    assert len(mock_base.apply_async.call_args.kwargs.get("link_error") or []) == 1
    assert fake_redis.get("portfolio:inflight:elev2@example.com:BDO") is not None
    with patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis):
        tasks_mod.clear_portfolio_inflight_on_error.run(
            None,
            RuntimeError("boom"),
            None,
            user_id="elev2@example.com",
            symbol="BDO",
            task_id=r.get_json()["portfolio_task_id"],
        )
    assert fake_redis.get("portfolio:inflight:elev2@example.com:BDO") is None


def test_r3_workflow_redacts_error_logs_and_suppresses_tracebacks(caplog):
    """R3 #2: workflow logs redact sk- tokens across fetch/narration/consolidator and drop raw tracebacks."""
    import logging

    import ph_stocks_advisor.graph.workflow as wf

    def _auth_err(secret: str) -> RuntimeError:
        err = RuntimeError(f"401 invalid api key {secret}")
        err.status_code = 401  # type: ignore[attr-defined]
        return err

    class _FetchAuthAgent:
        def __init__(self, _llm):
            pass

        def fetch(self, _sym):
            raise _auth_err("sk-proj-fetchauthsecret123")

    class _FetchOtherAgent:
        def __init__(self, _llm):
            pass

        def fetch(self, _sym):
            raise RuntimeError("boom with sk-ant-fetchothersecret123")

    class _NarrAuthAgent:
        def __init__(self, _llm):
            pass

        def fetch(self, _sym):
            return {"ok": True}

        def analyze(self, _sym, _data):
            raise _auth_err("sk-ant-narrauthsecret123")

    class _NarrOtherAgent:
        def __init__(self, _llm):
            pass

        def fetch(self, _sym):
            return {"ok": True}

        def analyze(self, _sym, _data):
            raise RuntimeError("echo sk-proj-narrothersecret123")

        def wrap(self, data, note):
            return {"data": data, "note": note}

    class _NarrCleanAgent:
        def __init__(self, _llm):
            pass

        def fetch(self, _sym):
            return {"ok": True}

        def analyze(self, _sym, _data):
            raise RuntimeError("plain timeout error")

        def wrap(self, data, note):
            return {"data": data, "note": note}

    class _ConsolidatorAuthAgent:
        def __init__(self, _llm):
            pass

        def run(self, _state):
            raise _auth_err("sk-ant-consauthsecret123")

    class _ChainedSecretAgent:
        def __init__(self, _llm):
            pass

        def fetch(self, _sym):
            return {"ok": True}

        def analyze(self, _sym, _data):
            raise RuntimeError("wrapper") from RuntimeError("inner sk-proj-chainedsecret123")

        def wrap(self, data, note):
            return {"data": data, "note": note}

    with caplog.at_level(logging.ERROR):
        for cls in (_FetchAuthAgent, _FetchOtherAgent, _NarrAuthAgent, _NarrOtherAgent):
            wf._make_specialist_node(cls, "price_analysis", MagicMock(), user_key_provider="anthropic")(
                {"symbol": "TEL"}
            )
        with patch.object(wf, "ConsolidatorAgent", _ConsolidatorAuthAgent):
            priced = PriceAnalysis(data=StockPrice(symbol="TEL", current_price=10.0), analysis="x")
            wf._make_consolidate_node(MagicMock(), user_key_provider="anthropic")(
                {"symbol": "TEL", "price_analysis": priced}
            )

    secret_records = list(caplog.records)
    assert len(secret_records) == 5
    for secret in (
        "fetchauthsecret123",
        "fetchothersecret123",
        "narrauthsecret123",
        "narrothersecret123",
        "consauthsecret123",
    ):
        assert not any(secret in rec.getMessage() for rec in secret_records)
    assert all("[redacted-api-key]" in rec.getMessage() for rec in secret_records)
    assert all(not rec.exc_info for rec in secret_records)
    for secret in (
        "fetchauthsecret123",
        "fetchothersecret123",
        "narrauthsecret123",
        "narrothersecret123",
        "consauthsecret123",
    ):
        assert secret not in caplog.text

    # Chained __cause__ secrets also suppress tracebacks so inner sk- tokens cannot leak.
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        wf._make_specialist_node(_ChainedSecretAgent, "price_analysis", MagicMock(), user_key_provider="anthropic")(
            {"symbol": "TEL"}
        )
    assert len(caplog.records) == 1
    assert "chainedsecret123" not in caplog.text
    assert not caplog.records[0].exc_info

    # Non-secret errors still retain tracebacks.
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        wf._make_specialist_node(_NarrCleanAgent, "price_analysis", MagicMock(), user_key_provider="anthropic")(
            {"symbol": "TEL"}
        )
    assert len(caplog.records) == 1
    assert caplog.records[0].exc_info is not None


def test_r3_save_key_fails_fast_before_rate_limit_and_verify(byok_env):
    """R3 #3: unsafe encryption config returns 503 before touching Redis rate limiter or calling /v1/models."""
    app, fake_redis, _s = byok_env
    c = app.test_client()
    hdr = _login(c, "fastfail@example.com", "oid-fastfail")
    s = cfg.get_settings()
    s.api_key_encryption_key = ""
    s.flask_secret_key = cfg.DEFAULT_FLASK_SECRET_KEY

    with patch("ph_stocks_advisor.web.llm_keys_routes.verify_provider_api_key") as mock_verify:
        resp = c.post(
            "/api/llm-keys",
            json={"provider": "openai", "api_key": "sk-proj-1234567890abcdef"},
            headers=hdr,
        )
    assert resp.status_code == 503
    mock_verify.assert_not_called()
    assert not [k for k in fake_redis._store if k.startswith("ratelimit:llm_key_verify:")]


def test_r3_empty_anthropic_custom_header_name_stripped(monkeypatch):
    """R3 #4: malformed ANTHROPIC_CUSTOM_HEADERS lines with empty header names are stripped for BYOK."""
    from typing import Any

    import anthropic

    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "  : emptyname\nX-Other: leak")
    base = cfg.Settings()
    byok_an = base.with_user_llm("anthropic", "sk-ant-api03-emptyhdr-1234")
    an_model: Any = cfg.build_chat_model("large", byok_an)
    opts = anthropic._models.FinalRequestOptions(method="post", url="/v1/messages")
    for cli in (an_model._client, an_model._async_client):
        assert "" not in cli._custom_headers
        built = {k.lower(): v for k, v in cli._build_headers(opts).items()}
        assert "" not in built
        assert "x-other" not in built


def test_r3_empty_encrypted_key_non_string_csrf_and_empty_hint_ui(byok_env):
    """R3 #5 & #6: constant-time CSRF rejects non-strings; empty encrypted_key hidden; empty hint shows Active/Saved."""
    import shutil
    import subprocess

    app, _redis, _s = byok_env
    c = app.test_client()
    hdr = _login(c, "edge@example.com", "oid-edge")

    # Non-string and non-ASCII JSON csrf_token must return 403 cleanly (never TypeError 500).
    r_bool_csrf = c.post(
        "/api/llm-keys",
        json={"csrf_token": True, "provider": "openai", "api_key": "sk-proj-1234567890abcdef"},
    )
    assert r_bool_csrf.status_code == 403
    r_non_ascii_csrf = c.post(
        "/api/llm-keys",
        json={"csrf_token": "héllo-non-ascii", "provider": "openai", "api_key": "sk-proj-1234567890abcdef"},
    )
    assert r_non_ascii_csrf.status_code == 403

    # Corrupt row with empty encrypted_key must not appear configured or active.
    fake_repo = MagicMock()
    fake_repo.list_user_llm_keys.return_value = [
        UserLlmKeyRecord("edge@example.com", "openai", "", "sk-proj-••••1234"),
    ]
    fake_repo.get_user_llm_preference.return_value = UserLlmPreferenceRecord("edge@example.com", "openai")
    with patch.object(app_mod, "get_repository", return_value=fake_repo):
        data = c.get("/api/llm-keys", headers=hdr).get_json()
    assert data["active_provider"] is None
    assert data["keys"]["openai"]["configured"] is False

    node_bin = shutil.which("node")
    if not node_bin:
        return
    js_path = "ph_stocks_advisor/web/static/llm-keys.js"
    harness = f"""
const fs = require("fs");
const code = fs.readFileSync({js_path!r}, "utf8");
const listeners = new Map();
const makeEl = (attrs = {{}}) => {{
  const cls = new Set();
  const ev = new Map();
  const el = {{
    value: attrs.value ?? "",
    checked: false,
    type: attrs.type ?? "text",
    disabled: false,
    hidden: false,
    textContent: "",
    dataset: attrs.dataset ?? {{}},
    style: {{}},
    classList: {{
      add: (...xs) => xs.forEach((x) => cls.add(x)),
      remove: (...xs) => xs.forEach((x) => cls.delete(x)),
      toggle: (x, f) => (f ? cls.add(x) : cls.delete(x)),
      contains: (x) => cls.has(x),
    }},
    setAttribute() {{}},
    getAttribute: () => null,
    removeAttribute() {{}},
    addEventListener: (k, fn) => {{ if (!ev.has(k)) ev.set(k, []); ev.get(k).push(fn); }},
    dispatch: async (k) => {{ for (const fn of (ev.get(k) || [])) await fn({{ preventDefault() {{}} }}); }},
    focus() {{}},
    showModal() {{}},
    close() {{}},
    closest: () => makeEl(),
    querySelector: () => null,
    querySelectorAll: () => [],
  }};
  return el;
}};
const oaBadge = makeEl();
const modal = makeEl();
const openBtn = makeEl();
modal.querySelector = (s) => (s === '[data-status-for="openai"]' ? oaBadge : null);
let step = 0;
global.fetch = () => {{
  step += 1;
  const body = {{
    active_provider: step === 1 ? "openai" : null,
    default_provider: "openai",
    keys: {{ openai: {{ configured: true, hint: "" }}, anthropic: {{ configured: false }} }},
  }};
  return Promise.resolve({{ ok: true, status: 200, json: async () => body }});
}};
global.window = {{ location: {{ href: "http://localhost/" }} }};
global.document = {{
  addEventListener: (k, fn) => listeners.set(k, fn),
  getElementById: (id) => (id === "llm-keys-modal" ? modal : makeEl()),
  querySelector: () => ({{ content: "csrf-1" }}),
  querySelectorAll: (s) => (s === "[data-open-llm-keys]" ? [openBtn] : []),
}};
eval(code);
(async () => {{
  listeners.get("DOMContentLoaded")();
  await openBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 10));
  if (oaBadge.textContent !== "Active") throw new Error("expected Active, got " + oaBadge.textContent);
  await openBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 10));
  if (oaBadge.textContent !== "Saved") throw new Error("expected Saved, got " + oaBadge.textContent);
  console.log("HINT_OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"JS empty-hint harness failed: {proc.stdout} {proc.stderr}"
    assert "HINT_OK" in proc.stdout


def test_r4_anthropic_custom_headers_reset_with_malformed_separators_and_casing(monkeypatch):
    """R4 #1: BYOK resets _custom_headers wholesale so non-LF separators and casing leaks cannot persist."""
    from typing import Any

    import anthropic

    monkeypatch.setenv(
        "ANTHROPIC_CUSTOM_HEADERS",
        "USER-AGENT: leak-ua\nANTHROPIC-VERSION: 1999-01-01\nX-Foo\x85Bar: leak-nel\nX-Foo\rX-Bar: secret\n  : empty",
    )
    base = cfg.Settings()
    byok_an = base.with_user_llm("anthropic", "sk-ant-api03-reset-hdr-1234")
    an_model: Any = cfg.build_chat_model("large", byok_an)
    expected = dict(an_model._client_params.get("default_headers") or {})
    opts = anthropic._models.FinalRequestOptions(method="post", url="/v1/messages")
    for cli in (an_model._client, an_model._async_client):
        assert cli._custom_headers == expected
        built = {k.lower(): v for k, v in cli._build_headers(opts).items()}
        assert built.get("user-agent") != "leak-ua"
        assert built.get("anthropic-version") != "1999-01-01"
        assert "x-foo\x85bar" not in built
        assert "x-foo\rx-bar" not in built
        assert "" not in built


def test_r4_app_default_analyse_stock_redacts_api_keys_before_reraise(byok_env):
    """R4 #3: App Default runs (active_provider is None) redact sk- secrets before re-raising to Celery."""
    _app, fake_redis, _s = byok_env
    with (
        patch("ph_stocks_advisor.web.progress.publish_progress"),
        patch("ph_stocks_advisor.infra.config.get_redis", return_value=fake_redis),
        patch(
            "ph_stocks_advisor.graph.workflow.run_analysis",
            side_effect=RuntimeError("server leaked sk-proj-srvsecret99999"),
        ),
        pytest.raises(RuntimeError) as exc_info,
    ):
        tasks_mod.analyse_stock.run("TEL", user_id="free@example.com")
    assert "srvsecret99999" not in str(exc_info.value)
    assert "[redacted-api-key]" in str(exc_info.value)


def test_r4_repo_save_user_llm_key_rejects_blank_encrypted_key(tmp_path):
    """R4 #4: SQLite and Postgres save_user_llm_key reject empty or whitespace encrypted_key."""
    import importlib
    import sys

    repo = SQLiteReportRepository(str(tmp_path / "blank_key.db"))
    repo.initialize()
    try:
        for bad_enc in ("", "   "):
            with pytest.raises(ValueError, match="encrypted_key"):
                repo.save_user_llm_key(UserLlmKeyRecord("u@x.com", "openai", bad_enc, "h"), activate=True)
        assert repo.get_user_llm_key("u@x.com", "openai") is None
        assert repo.get_user_llm_preference("u@x.com") is None
    finally:
        repo.close()

    pg_mod_name = "ph_stocks_advisor.infra.repository_postgres"
    had_pg_mod = pg_mod_name in sys.modules
    fake_pg = MagicMock()
    with patch.dict(
        sys.modules,
        {"psycopg2": fake_pg, "psycopg2.extras": fake_pg.extras, "psycopg2.pool": fake_pg.pool},
    ):
        try:
            pg_mod = importlib.import_module(pg_mod_name)
            pg = object.__new__(pg_mod.PostgresReportRepository)
            for bad_enc in ("", "   "):
                with pytest.raises(ValueError, match="encrypted_key"):
                    pg.save_user_llm_key(UserLlmKeyRecord("u@x.com", "openai", bad_enc, "h"), activate=True)
        finally:
            if not had_pg_mod:
                sys.modules.pop(pg_mod_name, None)


def test_r4_js_delete_restores_focus_and_rejects_backslash_relative_url():
    """R4 #6 & #8: DELETE moves focus to enabled provider input; /\\evil.example is rejected."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    js_path = "ph_stocks_advisor/web/static/llm-keys.js"
    harness = f"""
const fs = require("fs");
const code = fs.readFileSync({js_path!r}, "utf8");
const listeners = new Map();
let focused = null;
const makeEl = (name, attrs = {{}}) => {{
  const cls = new Set();
  const ev = new Map();
  const el = {{
    name,
    value: "",
    checked: false,
    type: attrs.type ?? "text",
    disabled: false,
    hidden: false,
    open: Boolean(attrs.open),
    textContent: "",
    dataset: attrs.dataset ?? {{}},
    style: {{}},
    classList: {{
      add: (...xs) => xs.forEach((x) => cls.add(x)),
      remove: (...xs) => xs.forEach((x) => cls.delete(x)),
      toggle: (x, f) => (f ? cls.add(x) : cls.delete(x)),
      contains: (x) => cls.has(x),
    }},
    setAttribute() {{}},
    getAttribute: () => null,
    removeAttribute() {{}},
    addEventListener: (k, fn) => {{ if (!ev.has(k)) ev.set(k, []); ev.get(k).push(fn); }},
    dispatch: async (k) => {{ for (const fn of (ev.get(k) || [])) await fn({{ preventDefault() {{}} }}); }},
    focus() {{ if (!el.disabled) focused = name; }},
    showModal() {{}},
    close() {{}},
    closest: () => makeEl("closest"),
    querySelector: () => null,
    querySelectorAll: () => [],
  }};
  return el;
}};
const oaRemove = makeEl("oaRemove", {{ dataset: {{ removeProvider: "openai" }} }});
const oaInput = makeEl("oaInput");
const closeBtn = makeEl("closeBtn");
const modal = makeEl("modal", {{ open: true }});
modal.querySelectorAll = (s) => {{
  if (s === "[data-remove-provider]") return [oaRemove];
  if (s.includes("button[type='submit']")) return [oaRemove, oaInput];
  return [];
}};
modal.querySelector = (s) => (s === '.llm-key-form[data-provider="openai"] .llm-key-input' ? oaInput : null);
let mode = "delete_ok";
global.fetch = () => {{
  if (mode === "delete_ok") {{
    return Promise.resolve({{
      ok: true,
      status: 200,
      json: async () => ({{
        active_provider: null,
        default_provider: "openai",
        keys: {{ openai: {{ configured: false }}, anthropic: {{ configured: false }} }},
      }}),
    }});
  }}
  return Promise.resolve({{
    ok: false,
    status: 401,
    json: async () => ({{ login_url: "/\\\\evil.example" }}),
  }});
}};
global.window = {{ location: {{ href: "http://localhost/", origin: "http://localhost" }} }};
global.document = {{
  addEventListener: (k, fn) => listeners.set(k, fn),
  getElementById: (id) => ({{ "llm-keys-modal": modal, "llm-keys-close": closeBtn }})[id] || makeEl(id),
  querySelector: () => ({{ content: "csrf-1" }}),
  querySelectorAll: (s) => (s === "[data-open-llm-keys]" ? [makeEl("openBtn")] : []),
}};
eval(code);
(async () => {{
  listeners.get("DOMContentLoaded")();
  await oaRemove.dispatch("click");
  if (focused !== "oaInput") throw new Error("expected focus on oaInput, got " + focused);
  mode = "401_backslash";
  await oaRemove.dispatch("click");
  if (global.window.location.href !== "/auth/login") {{
    throw new Error("expected safe /auth/login fallback, got " + global.window.location.href);
  }}
  console.log("R4_JS_OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"R4 JS harness failed: {proc.stdout} {proc.stderr}"
    assert "R4_JS_OK" in proc.stdout


def test_r5_empty_429_real_response_and_mid_stream_read_timeout():
    """R5 #1: real empty 400/429 streamed responses and mid-stream ReadTimeout never raise HTTP 500."""
    import io

    import requests

    for status, exc_cls in (
        (429, ApiKeyVerificationUnavailableError),
        (400, ApiKeyValidationError),
    ):
        real_resp = requests.Response()
        real_resp.status_code = status
        real_resp.raw = io.BytesIO(b"")
        real_resp.headers["Content-Length"] = "0"
        with (
            patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=real_resp),
            pytest.raises(exc_cls),
        ):
            verify_provider_api_key("openai", "sk-proj-1234567890abcdef")

    for status in (429, 400):
        slow = MagicMock()
        slow.status_code = status
        slow.iter_content.side_effect = requests.ReadTimeout("stalled body")
        with (
            patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=slow),
            pytest.raises(ApiKeyVerificationUnavailableError),
        ):
            verify_provider_api_key("openai", "sk-proj-1234567890abcdef")
        slow.close.assert_called_once()


def test_r5_csrf_lone_surrogate_returns_403_no_store(byok_env):
    """R5 #2: lone UTF-16 surrogate in JSON csrf_token returns 403 JSON with Cache-Control: no-store."""
    app, _redis, _s = byok_env
    prev = app.config.get("PROPAGATE_EXCEPTIONS")
    app.config["PROPAGATE_EXCEPTIONS"] = False
    try:
        c = app.test_client()
        _login(c, "surr@example.com", "oid-surr")
        resp = c.post(
            "/api/llm-keys",
            data='{"csrf_token": "\\ud800", "provider": "openai", "api_key": "sk-proj-1234567890abcdef"}',
            content_type="application/json",
        )
        assert resp.status_code == 403
        assert resp.headers.get("Cache-Control") == "no-store"
        assert "error" in (resp.get_json() or {})
    finally:
        app.config["PROPAGATE_EXCEPTIONS"] = prev


def test_r5_exception_group_whitespace_encrypted_key_and_google_email_verified(byok_env, tmp_path, monkeypatch):
    """R5 #5, #7, #8: ExceptionGroup detection, whitespace SQL/API filtering, and strict Google email_verified."""
    from ph_stocks_advisor.infra.user_keys import exception_contains_api_key, get_active_user_llm_provider
    from ph_stocks_advisor.web import auth as auth_mod

    assert exception_contains_api_key(ExceptionGroup("wrap", [RuntimeError("leaked sk-proj-groupsecret123")])) is True

    repo = SQLiteReportRepository(str(tmp_path / "ws.db"))
    repo.initialize()
    try:
        conn = repo._get_conn()
        conn.execute(
            "INSERT INTO user_llm_keys (user_id, provider, encrypted_key, key_hint, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("ws@x.com", "openai", "   ", "h", "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO user_llm_preferences (user_id, active_provider, updated_at) VALUES (?, ?, ?)",
            ("ws@x.com", "openai", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
        assert repo.get_active_user_llm_provider("ws@x.com") is None
        assert repo.save_user_llm_preference(UserLlmPreferenceRecord("ws@x.com", "openai"), require_key=True) is False
        assert get_active_user_llm_provider(repo, "ws@x.com") is None
    finally:
        repo.close()

    app, _redis, _s = byok_env
    c = app.test_client()
    hdr = _login(c, "ws@example.com", "oid-ws")
    fake_repo = MagicMock()
    fake_repo.list_user_llm_keys.return_value = [UserLlmKeyRecord("ws@example.com", "openai", "   ", "h")]
    fake_repo.get_user_llm_preference.return_value = UserLlmPreferenceRecord("ws@example.com", "openai")
    with patch.object(app_mod, "get_repository", return_value=fake_repo):
        data = c.get("/api/llm-keys", headers=hdr).get_json()
    assert data["active_provider"] is None
    assert data["keys"]["openai"]["configured"] is False

    # Google callback treats non-boolean truthy "false" as False (not True).
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-sec")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-google-secret-key")
    cfg.get_settings.cache_clear()
    gs = cfg.get_settings()
    gs.google_client_id = "g-cid"
    gs.google_client_secret = "g-sec"
    gs.flask_secret_key = "test-google-secret-key"
    try:
        g_app = create_app()
        g_app.config["TESTING"] = True
        gc = g_app.test_client()
        tok_resp = MagicMock(status_code=200)
        tok_resp.json.return_value = {"access_token": "tok"}
        ui_resp = MagicMock(status_code=200)
        ui_resp.json.return_value = {
            "name": "G User",
            "email": "g@example.com",
            "sub": "g-sub-9",
            "email_verified": "false",
        }
        g_repo = MagicMock()
        g_repo.get_user.return_value = None
        with (
            patch.object(auth_mod.http_requests, "post", return_value=tok_resp),
            patch.object(auth_mod.http_requests, "get", return_value=ui_resp),
            patch.object(auth_mod, "get_repository", return_value=g_repo),
        ):
            with gc.session_transaction() as sess:
                sess["google_state"] = "gst"
            resp = gc.get("/auth/google/callback?code=ok&state=gst")
        assert resp.status_code == 302
        with gc.session_transaction() as sess:
            assert sess["user"]["email_verified"] is False
    finally:
        cfg.get_settings.cache_clear()


def test_r5_js_control_char_redirects_and_deferred_post_error_focus():
    """R5 #3 & #4: tab/CR/LF login_url redirects fall back to /auth/login; POST error focuses enabled input."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    js_path = "ph_stocks_advisor/web/static/llm-keys.js"
    harness = f"""
const fs = require("fs");
const code = fs.readFileSync({js_path!r}, "utf8");
const listeners = new Map();
let focused = null;
const makeEl = (name, attrs = {{}}) => {{
  const cls = new Set();
  const ev = new Map();
  const el = {{
    name,
    value: attrs.value ?? "",
    checked: false,
    type: attrs.type ?? "text",
    disabled: false,
    hidden: false,
    open: Boolean(attrs.open),
    textContent: attrs.textContent ?? "",
    dataset: attrs.dataset ?? {{}},
    style: {{}},
    classList: {{
      add: (...xs) => xs.forEach((x) => cls.add(x)),
      remove: (...xs) => xs.forEach((x) => cls.delete(x)),
      toggle: (x, f) => (f ? cls.add(x) : cls.delete(x)),
      contains: (x) => cls.has(x),
    }},
    setAttribute() {{}},
    getAttribute: () => null,
    removeAttribute() {{}},
    addEventListener: (k, fn) => {{ if (!ev.has(k)) ev.set(k, []); ev.get(k).push(fn); }},
    dispatch: async (k) => {{ for (const fn of (ev.get(k) || [])) await fn({{ preventDefault() {{}} }}); }},
    focus() {{ if (!el.disabled) focused = name; }},
    showModal() {{}},
    close() {{}},
    closest: () => makeEl("closest"),
    querySelector: () => null,
    querySelectorAll: () => [],
  }};
  return el;
}};
const oaInput = makeEl("oaInput", {{ value: "sk-proj-bad-1234567890" }});
const oaSubmit = makeEl("oaSubmit", {{ textContent: "Verify & Save" }});
const oaForm = makeEl("oaForm", {{ dataset: {{ provider: "openai" }} }});
oaForm.querySelector = (s) => ({{ ".llm-key-input": oaInput, "button[type='submit']": oaSubmit }})[s] || null;
const modal = makeEl("modal", {{ open: true }});
modal.querySelectorAll = (s) => {{
  if (s === ".llm-key-form") return [oaForm];
  if (s.includes("button[type='submit']")) return [oaSubmit, oaInput];
  return [];
}};
let redirectUrl = "";
global.fetch = () => {{
  if (redirectUrl) {{
    return Promise.resolve({{ ok: false, status: 401, json: async () => ({{ login_url: redirectUrl }}) }});
  }}
  return Promise.resolve({{ ok: false, status: 400, json: async () => ({{ error: "rejected" }}) }});
}};
global.window = {{ location: {{ href: "http://localhost/", origin: "http://localhost" }} }};
global.document = {{
  addEventListener: (k, fn) => listeners.set(k, fn),
  getElementById: (id) => (id === "llm-keys-modal" ? modal : makeEl(id)),
  querySelector: () => ({{ content: "csrf-1" }}),
  querySelectorAll: (s) => (s === "[data-open-llm-keys]" ? [makeEl("openBtn")] : []),
}};
eval(code);
(async () => {{
  listeners.get("DOMContentLoaded")();
  await oaForm.dispatch("submit");
  if (focused !== "oaInput") throw new Error("expected deferred focus on oaInput, got " + focused);
  for (const bad of ["/\\t/evil.example", "/\\n/evil.example", "/\\r/evil.example"]) {{
    global.window.location.href = "http://localhost/";
    redirectUrl = bad;
    await oaForm.dispatch("submit");
    if (global.window.location.href !== "/auth/login") {{
      throw new Error("control-char URL bypassed guard: " + JSON.stringify(bad));
    }}
  }}
  console.log("R5_JS_OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"R5 JS harness failed: {proc.stdout} {proc.stderr}"
    assert "R5_JS_OK" in proc.stdout


def test_r6_exception_notes_tab_newline_sql_whitespace_and_radio_focus_a11y(tmp_path):
    """R6 #2, #3, #4, #5, #6: __notes__ detection, tab/newline SQL trim, Postgres btrim, radio/DELETE focus & ARIA."""
    import importlib
    import shutil
    import subprocess
    import sys

    from ph_stocks_advisor.infra.user_keys import exception_contains_api_key

    noted = RuntimeError("clean error")
    noted.add_note("leaked sk-proj-notesecret123")
    assert exception_contains_api_key(noted) is True
    clean_note = RuntimeError("clean error")
    clean_note.add_note("no secret here")
    assert exception_contains_api_key(clean_note) is False

    # SQLite treats \t\n\r\v\f + space as blank (matching Python str.strip()).
    repo = SQLiteReportRepository(str(tmp_path / "tabws.db"))
    repo.initialize()
    try:
        conn = repo._get_conn()
        conn.execute(
            "INSERT INTO user_llm_keys (user_id, provider, encrypted_key, key_hint, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("tab@x.com", "openai", "\t\n\r\v\f ", "h", "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO user_llm_preferences (user_id, active_provider, updated_at) VALUES (?, ?, ?)",
            ("tab@x.com", "openai", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
        assert repo.get_active_user_llm_provider("tab@x.com") is None
        assert repo.save_user_llm_preference(UserLlmPreferenceRecord("tab@x.com", "openai"), require_key=True) is False
    finally:
        repo.close()

    # Postgres SQL uses btrim with all ASCII whitespace characters.
    pg_mod_name = "ph_stocks_advisor.infra.repository_postgres"
    had_pg_mod = pg_mod_name in sys.modules
    fake_pg = MagicMock()
    with patch.dict(
        sys.modules,
        {"psycopg2": fake_pg, "psycopg2.extras": fake_pg.extras, "psycopg2.pool": fake_pg.pool},
    ):
        try:
            pg_mod = importlib.import_module(pg_mod_name)
            pg = object.__new__(pg_mod.PostgresReportRepository)
            cur = MagicMock()
            cur.fetchone.return_value = None
            cur_cm = MagicMock()
            cur_cm.__enter__.return_value = cur
            conn_mock = MagicMock()
            conn_mock.cursor.return_value = cur_cm
            conn_cm = MagicMock()
            conn_cm.__enter__.return_value = conn_mock
            pg._conn = MagicMock(return_value=conn_cm)  # type: ignore[method-assign]
            expected_btrim = "' ' || chr(9) || chr(10) || chr(13) || chr(11) || chr(12)"
            pg.save_user_llm_preference(UserLlmPreferenceRecord("tab@x.com", "openai"), require_key=True)
            pref_sql = cur.execute.call_args_list[0].args[0]
            assert "btrim(" in pref_sql and expected_btrim in pref_sql
            cur.execute.reset_mock()
            pg.get_active_user_llm_provider("tab@x.com")
            active_sql = cur.execute.call_args_list[0].args[0]
            assert "btrim(" in active_sql and expected_btrim in active_sql
        finally:
            if not had_pg_mod:
                sys.modules.pop(pg_mod_name, None)

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    js_path = "ph_stocks_advisor/web/static/llm-keys.js"
    harness = f"""
const fs = require("fs");
const code = fs.readFileSync({js_path!r}, "utf8");
const listeners = new Map();
let focused = null;
const makeEl = (name, attrs = {{}}) => {{
  const cls = new Set();
  const ev = new Map();
  const attrsMap = new Map();
  const el = {{
    name,
    value: attrs.value ?? "",
    checked: Boolean(attrs.checked),
    type: attrs.type ?? "text",
    disabled: Boolean(attrs.disabled),
    hidden: Boolean(attrs.hidden),
    open: Boolean(attrs.open),
    textContent: attrs.textContent ?? "",
    dataset: attrs.dataset ?? {{}},
    style: {{}},
    classList: {{
      add: (...xs) => xs.forEach((x) => cls.add(x)),
      remove: (...xs) => xs.forEach((x) => cls.delete(x)),
      toggle: (x, f) => (f ? cls.add(x) : cls.delete(x)),
      contains: (x) => cls.has(x),
    }},
    setAttribute: (k, v) => attrsMap.set(k, String(v)),
    getAttribute: (k) => attrsMap.get(k) ?? null,
    removeAttribute: (k) => attrsMap.delete(k),
    addEventListener: (k, fn) => {{ if (!ev.has(k)) ev.set(k, []); ev.get(k).push(fn); }},
    dispatch: async (k) => {{ for (const fn of (ev.get(k) || [])) await fn({{ preventDefault() {{}} }}); }},
    focus() {{ if (!el.disabled) focused = name; }},
    showModal() {{ el.open = true; }},
    close() {{ el.open = false; }},
    closest: () => makeEl("closest"),
    querySelector: () => null,
    querySelectorAll: () => [],
  }};
  return el;
}};
const radioDef = makeEl("radioDef", {{ value: "", checked: true }});
const radioOA = makeEl("radioOA", {{ value: "openai", disabled: false }});
const oaRemove = makeEl("oaRemove", {{ dataset: {{ removeProvider: "openai" }} }});
const oaInput = makeEl("oaInput", {{ value: "sk-proj-bad-1234567890" }});
const oaSubmit = makeEl("oaSubmit", {{ textContent: "Verify & Save" }});
const oaForm = makeEl("oaForm", {{ dataset: {{ provider: "openai" }} }});
oaForm.querySelector = (s) => ({{ ".llm-key-input": oaInput, "button[type='submit']": oaSubmit }})[s] || null;
const modal = makeEl("modal", {{ open: true }});
const openBtn = makeEl("openBtn");
modal.querySelectorAll = (s) => {{
  if (s === 'input[name="active_llm_provider"]') return [radioDef, radioOA];
  if (s === ".llm-key-form") return [oaForm];
  if (s === "[data-remove-provider]") return [oaRemove];
  if (s.includes("button[type='submit']")) return [oaRemove, oaSubmit, oaInput];
  return [];
}};
let mode = "get_init";
global.fetch = () => {{
  if (mode === "get_init") {{
    return Promise.resolve({{
      ok: true,
      status: 200,
      json: async () => ({{
        active_provider: "openai",
        default_provider: "openai",
        keys: {{ openai: {{ configured: true, hint: "sk-proj-••••1234" }}, anthropic: {{ configured: false }} }},
      }}),
    }});
  }}
  if (mode === "put_fail") {{
    return Promise.resolve({{ ok: false, status: 500, json: async () => ({{ error: "put failed" }}) }});
  }}
  if (mode === "put_ok") {{
    return Promise.resolve({{
      ok: true,
      status: 200,
      json: async () => ({{
        active_provider: null,
        default_provider: "openai",
        keys: {{ openai: {{ configured: true, hint: "sk-proj-••••1234" }}, anthropic: {{ configured: false }} }},
      }}),
    }});
  }}
  return Promise.resolve({{ ok: false, status: 500, json: async () => ({{ error: "action failed" }}) }});
}};
global.window = {{ location: {{ href: "http://localhost/", origin: "http://localhost" }} }};
global.document = {{
  addEventListener: (k, fn) => listeners.set(k, fn),
  getElementById: (id) => (id === "llm-keys-modal" ? modal : makeEl(id)),
  querySelector: () => ({{ content: "csrf-1" }}),
  querySelectorAll: (s) => (s === "[data-open-llm-keys]" ? [openBtn] : []),
}};
eval(code);
(async () => {{
  listeners.get("DOMContentLoaded")();
  await openBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 10));

  // PUT failure rolls back to radioOA, restores focus to radioOA, and sets aria-describedby.
  mode = "put_fail";
  radioDef.checked = true;
  radioOA.checked = false;
  focused = null;
  await radioDef.dispatch("change");
  if (focused !== "radioOA") throw new Error("expected rollback focus on radioOA, got " + focused);
  if (radioOA.getAttribute("aria-describedby") !== "llm-keys-error") {{
    throw new Error("expected aria-describedby on radioOA");
  }}

  // PUT success keeps focus on newly selected radioDef.
  mode = "put_ok";
  radioDef.checked = true;
  radioOA.checked = false;
  focused = null;
  await radioDef.dispatch("change");
  if (focused !== "radioDef") throw new Error("expected focus on radioDef, got " + focused);

  // Closed modal skips restoring focus and aria-describedby on PUT/POST/DELETE.
  modal.open = false;
  focused = null;
  radioDef.checked = true;
  await radioDef.dispatch("change");
  if (focused !== null) throw new Error("expected no focus when modal closed (PUT), got " + focused);

  mode = "post_fail";
  oaInput.value = "sk-proj-bad-1234567890";
  oaInput.removeAttribute("aria-describedby");
  focused = null;
  await oaForm.dispatch("submit");
  if (focused !== null) throw new Error("expected no focus when modal closed (POST), got " + focused);
  if (oaInput.getAttribute("aria-describedby") !== null) {{
    throw new Error("expected no aria-describedby when modal closed (POST)");
  }}

  mode = "del_fail";
  oaRemove.removeAttribute("aria-describedby");
  focused = null;
  await oaRemove.dispatch("click");
  if (focused !== null) throw new Error("expected no focus when modal closed (DELETE), got " + focused);
  if (oaRemove.getAttribute("aria-describedby") !== null) {{
    throw new Error("expected no aria-describedby when modal closed (DELETE)");
  }}
  modal.open = true;

  // DELETE failure on open modal restores focus to oaRemove and attaches aria-describedby.
  focused = null;
  await oaRemove.dispatch("click");
  if (focused !== "oaRemove") throw new Error("expected focus on oaRemove, got " + focused);
  if (oaRemove.getAttribute("aria-describedby") !== "llm-keys-error") {{
    throw new Error("expected aria-describedby on oaRemove");
  }}
  console.log("R6_JS_OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"R6 JS harness failed: {proc.stdout} {proc.stderr}"
    assert "R6_JS_OK" in proc.stdout


def test_r8_passkey_add_device_and_login_preserve_entra_and_google_isolation(byok_env, monkeypatch):
    """R8 #1: passkey enrollment/login must not escalate Entra or unverified Google to victim email BYOK owner."""
    from ph_stocks_advisor.infra.repository import UserRecord, WebAuthnCredentialRecord

    app, _redis, s = byok_env
    monkeypatch.setattr(s, "webauthn_rp_id", "localhost")
    monkeypatch.setattr(s, "webauthn_origin", "http://localhost")
    repo = cfg.get_repository()

    # Seed victim's BYOK key under verified email.
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "victim@corp.com", "openai", encrypt_api_key("sk-proj-victim-key-12345", s), "sk-proj-••••2345"
        ),
        activate=True,
    )

    # Seed attacker accounts created via Entra ID (with tid and legacy tid=None) and unverified Google OAuth.
    repo.save_user(
        UserRecord(oid="att-ms-oid", name="Att MS", email="victim@corp.com", provider="microsoft", tid="att-tid")
    )
    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-ms",
            user_oid="att-ms-oid",
            public_key="cHVibGljLWtleQ",
            sign_count=1,
            transports=["internal"],
        )
    )
    repo.save_user_llm_key(
        UserLlmKeyRecord(
            "oid:ms:att-tid:att-ms-oid",
            "anthropic",
            encrypt_api_key("sk-ant-api03-att-own-key-12", s),
            "sk-ant-••••y-12",
        ),
        activate=True,
    )
    repo.save_user(UserRecord(oid="legacy-ms-oid", name="Legacy MS", email="victim@corp.com", provider="microsoft"))
    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-legacy-ms",
            user_oid="legacy-ms-oid",
            public_key="cHVibGljLWtleQ",
            sign_count=1,
            transports=["internal"],
        )
    )
    repo.save_user(UserRecord(oid="att-g-oid", name="Att G", email="victim@corp.com", provider="google"))
    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-g",
            user_oid="att-g-oid",
            public_key="cHVibGljLWtleQ",
            sign_count=1,
            transports=["internal"],
        )
    )
    repo.save_user(UserRecord(oid="pk-alice", name="Alice", email="alice@example.com", provider="passkey"))
    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-alice",
            user_oid="pk-alice",
            public_key="cHVibGljLWtleQ",
            sign_count=1,
            transports=["internal"],
        )
    )

    monkeypatch.setattr(
        "ph_stocks_advisor.web.passkey.verify_authentication_response",
        lambda **_kw: MagicMock(new_sign_count=2),
    )
    monkeypatch.setattr(
        "ph_stocks_advisor.web.passkey.verify_registration_response",
        lambda **_kw: MagicMock(credential_id=b"new-cred-ms", credential_public_key=b"pub", sign_count=0, aaguid=None),
    )

    # 1. Logout mid add-a-device (is_new=False) must NOT mint a promoted session.
    c_reg = app.test_client()
    hdr_reg = _login(c_reg, "victim@corp.com", "att-ms-oid", email_verified=None)
    # Simulate signing out between register/begin and register/complete.
    with c_reg.session_transaction() as sess:
        sess.pop("user", None)
        sess["pk_reg_chal"] = "Y2hhbGxlbmdl"
        sess["pk_reg_oid"] = "att-ms-oid"
        sess["pk_reg_new"] = False
        sess["pk_reg_name"] = "Att MS"
        sess["pk_reg_email"] = "victim@corp.com"
        sess["pk_reg_consent"] = False
    r_reg = c_reg.post("/auth/passkey/register/complete", json={"response": {}}, headers=hdr_reg)
    assert r_reg.status_code == 200
    assert r_reg.get_json()["redirect"] == "/auth/login"
    with c_reg.session_transaction() as sess:
        assert "user" not in sess

    # 2. Passkey login for Entra account preserves provider="microsoft", tid="att-tid", email_verified=False.
    c_ms = app.test_client()
    hdr_ms = _login(c_ms, "tmp@example.com", "tmp-oid")
    with c_ms.session_transaction() as sess:
        sess.pop("user", None)
        sess["pk_auth_chal"] = "Y2hhbGxlbmdl"
    r_ms = c_ms.post("/auth/passkey/login/complete", json={"id": "cred-ms"}, headers=hdr_ms)
    assert r_ms.status_code == 200
    with c_ms.session_transaction() as sess:
        assert sess["user"]["provider"] == "microsoft"
        assert sess["user"]["tid"] == "att-tid"
        assert sess["user"]["email_verified"] is False
        assert user_key_owner(sess["user"]) == "oid:ms:att-tid:att-ms-oid"
    keys_ms = c_ms.get("/api/llm-keys", headers=hdr_ms).get_json()
    assert keys_ms["keys"]["openai"]["configured"] is False
    assert keys_ms["keys"]["anthropic"]["configured"] is True
    assert keys_ms["active_provider"] == "anthropic"

    # 2b. Legacy Entra account with tid=None stays in oid:ms::<oid>.
    c_leg = app.test_client()
    hdr_leg = _login(c_leg, "tmpl@example.com", "tmpl-oid")
    with c_leg.session_transaction() as sess:
        sess.pop("user", None)
        sess["pk_auth_chal"] = "Y2hhbGxlbmdl"
    r_leg = c_leg.post("/auth/passkey/login/complete", json={"id": "cred-legacy-ms"}, headers=hdr_leg)
    assert r_leg.status_code == 200
    with c_leg.session_transaction() as sess:
        assert sess["user"]["provider"] == "microsoft"
        assert "tid" not in sess["user"]
        assert sess["user"]["email_verified"] is False
        assert user_key_owner(sess["user"]) == "oid:ms::legacy-ms-oid"

    # 3. Passkey login for Google account preserves provider="google" and email_verified=False.
    c_g = app.test_client()
    hdr_g = _login(c_g, "tmp2@example.com", "tmp2-oid")
    with c_g.session_transaction() as sess:
        sess.pop("user", None)
        sess["pk_auth_chal"] = "Y2hhbGxlbmdl"
    r_g = c_g.post("/auth/passkey/login/complete", json={"id": "cred-g"}, headers=hdr_g)
    assert r_g.status_code == 200
    with c_g.session_transaction() as sess:
        assert sess["user"]["provider"] == "google"
        assert sess["user"]["email_verified"] is False
        assert user_key_owner(sess["user"]) == "oid:att-g-oid"

    # 4. Legitimate passkey-created account retains provider="passkey" and email_verified=True.
    c_ok = app.test_client()
    hdr_ok = _login(c_ok, "tmp3@example.com", "tmp3-oid")
    with c_ok.session_transaction() as sess:
        sess.pop("user", None)
        sess["pk_auth_chal"] = "Y2hhbGxlbmdl"
    r_ok = c_ok.post("/auth/passkey/login/complete", json={"id": "cred-alice"}, headers=hdr_ok)
    assert r_ok.status_code == 200
    with c_ok.session_transaction() as sess:
        assert sess["user"]["provider"] == "passkey"
        assert sess["user"]["email_verified"] is True
        assert user_key_owner(sess["user"]) == "alice@example.com"


def test_r8_js_post_success_focus_and_error_describedby():
    """R8 #2: POST success restores focus to enabled input; open-modal POST error attaches aria-describedby."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    js_path = "ph_stocks_advisor/web/static/llm-keys.js"
    harness = f"""
const fs = require("fs");
const code = fs.readFileSync({js_path!r}, "utf8");
const listeners = new Map();
let focused = null;
const makeEl = (name, attrs = {{}}) => {{
  const cls = new Set();
  const ev = new Map();
  const attrsMap = new Map();
  const el = {{
    name,
    value: attrs.value ?? "",
    checked: Boolean(attrs.checked),
    type: attrs.type ?? "text",
    disabled: Boolean(attrs.disabled),
    hidden: Boolean(attrs.hidden),
    open: Boolean(attrs.open),
    textContent: attrs.textContent ?? "",
    dataset: attrs.dataset ?? {{}},
    style: {{}},
    classList: {{
      add: (...xs) => xs.forEach((x) => cls.add(x)),
      remove: (...xs) => xs.forEach((x) => cls.delete(x)),
      toggle: (x, f) => (f ? cls.add(x) : cls.delete(x)),
      contains: (x) => cls.has(x),
    }},
    setAttribute: (k, v) => attrsMap.set(k, String(v)),
    getAttribute: (k) => attrsMap.get(k) ?? null,
    removeAttribute: (k) => attrsMap.delete(k),
    addEventListener: (k, fn) => {{ if (!ev.has(k)) ev.set(k, []); ev.get(k).push(fn); }},
    dispatch: async (k) => {{ for (const fn of (ev.get(k) || [])) await fn({{ preventDefault() {{}} }}); }},
    focus() {{ if (!el.disabled) focused = name; }},
    showModal() {{ el.open = true; }},
    close() {{ el.open = false; }},
    closest: () => makeEl("closest"),
    querySelector: () => null,
    querySelectorAll: () => [],
  }};
  return el;
}};
const oaInput = makeEl("oaInput", {{ value: "sk-proj-bad-1234567890" }});
const oaSubmit = makeEl("oaSubmit", {{ textContent: "Verify & Save" }});
const oaForm = makeEl("oaForm", {{ dataset: {{ provider: "openai" }} }});
oaForm.querySelector = (s) => ({{ ".llm-key-input": oaInput, "button[type='submit']": oaSubmit }})[s] || null;
const modal = makeEl("modal", {{ open: true }});
modal.querySelectorAll = (s) => {{
  if (s === ".llm-key-form") return [oaForm];
  if (s.includes("button[type='submit']")) return [oaSubmit, oaInput];
  return [];
}};
let mode = "post_fail";
global.fetch = () => {{
  if (mode === "post_fail") {{
    return Promise.resolve({{ ok: false, status: 400, json: async () => ({{ error: "bad key" }}) }});
  }}
  return Promise.resolve({{
    ok: true,
    status: 200,
    json: async () => ({{
      active_provider: "openai",
      default_provider: "openai",
      keys: {{ openai: {{ configured: true, hint: "sk-proj-••••7890" }}, anthropic: {{ configured: false }} }},
    }}),
  }});
}};
global.window = {{ location: {{ href: "http://localhost/", origin: "http://localhost" }} }};
global.document = {{
  addEventListener: (k, fn) => listeners.set(k, fn),
  getElementById: (id) => (id === "llm-keys-modal" ? modal : makeEl(id)),
  querySelector: () => ({{ content: "csrf-1" }}),
  querySelectorAll: (s) => (s === "[data-open-llm-keys]" ? [makeEl("openBtn")] : []),
}};
eval(code);
(async () => {{
  listeners.get("DOMContentLoaded")();
  focused = null;
  await oaForm.dispatch("submit");
  if (focused !== "oaInput") throw new Error("expected focus on oaInput after POST error, got " + focused);
  if (oaInput.getAttribute("aria-describedby") !== "llm-keys-error") {{
    throw new Error("expected aria-describedby on oaInput after open-modal POST error");
  }}
  mode = "post_ok";
  oaInput.value = "sk-proj-good-1234567890";
  focused = null;
  await oaForm.dispatch("submit");
  if (focused !== "oaInput") throw new Error("expected focus on oaInput after POST success, got " + focused);
  console.log("R8_JS_OK");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"R8 JS harness failed: {proc.stdout} {proc.stderr}"
    assert "R8_JS_OK" in proc.stdout


def test_r9_consolidator_redaction_exception_group_friendly_error_stream_consumed_and_408(tmp_path, caplog):
    """R9 #1–#5: consolidator redaction, ExceptionGroup/shadowed __context__, StreamConsumedError, 408, tid upsert."""
    import importlib
    import logging
    import sys

    import requests

    from ph_stocks_advisor.agents.consolidator import ConsolidatorAgent
    from ph_stocks_advisor.infra.llm_errors import friendly_llm_error
    from ph_stocks_advisor.infra.repository import UserRecord
    from ph_stocks_advisor.infra.repository_schema import _PG_MIGRATIONS_SQL

    # 1. ConsolidatorAgent redacts sk- keys and suppresses exc_info when structured_llm fails & fallback succeeds.
    def _run_consolidator(err: BaseException):
        llm = MagicMock()
        llm.invoke.return_value = MagicMock(content="Verdict: BUY\nSummary.", response_metadata={})
        sllm = MagicMock()
        sllm.invoke.side_effect = err
        agent = ConsolidatorAgent(llm)
        with patch("ph_stocks_advisor.agents.consolidator.build_structured_llm", return_value=sllm):
            agent._invoke_structured_with_diagnostics("prompt", symbol="TEL")

    caplog.clear()
    with caplog.at_level(logging.ERROR):
        _run_consolidator(RuntimeError("bad json echoing sk-proj-consstructsecret123"))
    assert len(caplog.records) == 1
    assert "consstructsecret123" not in caplog.text
    assert "[redacted-api-key]" in caplog.text
    assert not caplog.records[0].exc_info

    # Chained __cause__ secret also suppresses traceback.
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        chained = RuntimeError("wrapper")
        chained.__cause__ = RuntimeError("inner sk-ant-conschainsecret123")
        _run_consolidator(chained)
    assert len(caplog.records) == 1
    assert "conschainsecret123" not in caplog.text
    assert not caplog.records[0].exc_info

    # Clean error retains traceback.
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        _run_consolidator(RuntimeError("plain parse failure"))
    assert len(caplog.records) == 1
    assert caplog.records[0].exc_info

    # 2. friendly_llm_error finds auth/quota inside BaseExceptionGroup and shadowed __context__.
    auth_err = RuntimeError("401 unauthorized")
    auth_err.status_code = 401  # type: ignore[attr-defined]
    grp = ExceptionGroup("fanout", [RuntimeError("other"), auth_err])
    msg = friendly_llm_error(grp, user_key_provider="anthropic")
    assert msg is not None and "Anthropic" in msg

    try:
        try:
            raise auth_err
        except RuntimeError:
            raise RuntimeError("outer") from RuntimeError("cause")
    except RuntimeError as shadowed:
        smsg = friendly_llm_error(shadowed, user_key_provider="openai")
    assert smsg is not None and "OpenAI" in smsg

    # 3. StreamConsumedError (subclass of both RequestException and TypeError) and HTTP 408 both raise 503 error.
    sc_resp = MagicMock()
    sc_resp.status_code = 429
    sc_resp.iter_content.side_effect = requests.exceptions.StreamConsumedError()
    with (
        patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=sc_resp),
        pytest.raises(ApiKeyVerificationUnavailableError),
    ):
        verify_provider_api_key("openai", "sk-proj-1234567890abcdef")
    sc_resp.close.assert_called_once()

    r408 = MagicMock(status_code=408, text="timeout")
    with (
        patch("ph_stocks_advisor.infra.user_keys.requests.get", return_value=r408),
        pytest.raises(ApiKeyVerificationUnavailableError),
    ):
        verify_provider_api_key("openai", "sk-proj-1234567890abcdef")
    r408.close.assert_called_once()

    # 4. SQLite & Postgres persist write-once tid on users.
    repo = SQLiteReportRepository(str(tmp_path / "tid.db"))
    repo.initialize()
    try:
        repo.save_user(UserRecord(oid="ms-1", name="U", email="u@c.com", provider="microsoft", tid="  tid-abc  "))
        saved = repo.get_user("ms-1")
        assert saved is not None and saved.tid == "tid-abc"
        # Later sign-in without tid must not erase persisted tid.
        repo.save_user(UserRecord(oid="ms-1", name="U", email="u@c.com", provider="microsoft", tid=None))
        saved2 = repo.get_user("ms-1")
        assert saved2 is not None and saved2.tid == "tid-abc"
    finally:
        repo.close()

    pg_ddl = "\n".join(_PG_MIGRATIONS_SQL)
    assert "ADD COLUMN IF NOT EXISTS tid VARCHAR(128)" in pg_ddl
    pg_mod_name = "ph_stocks_advisor.infra.repository_postgres"
    had_pg_mod = pg_mod_name in sys.modules
    fake_pg = MagicMock()
    with patch.dict(
        sys.modules,
        {"psycopg2": fake_pg, "psycopg2.extras": fake_pg.extras, "psycopg2.pool": fake_pg.pool},
    ):
        try:
            pg_mod = importlib.import_module(pg_mod_name)
            pg = object.__new__(pg_mod.PostgresReportRepository)
            cur = MagicMock()
            cur_cm = MagicMock()
            cur_cm.__enter__.return_value = cur
            conn_mock = MagicMock()
            conn_mock.cursor.return_value = cur_cm
            conn_cm = MagicMock()
            conn_cm.__enter__.return_value = conn_mock
            pg._conn = MagicMock(return_value=conn_cm)  # type: ignore[method-assign]
            pg.save_user(UserRecord(oid="ms-1", name="U", email="u@c.com", provider="microsoft", tid=" tid-pg "))
            sql, params = cur.execute.call_args_list[0].args
            assert "COALESCE(users.tid, EXCLUDED.tid)" in sql
            assert "tid-pg" in params
        finally:
            if not had_pg_mod:
                sys.modules.pop(pg_mod_name, None)
