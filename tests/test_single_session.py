"""Tests for single-active-session enforcement (last-login-wins).

Verifies that a user can hold at most one active authenticated session across
devices and login providers (Passkey/Email OTP, Google OAuth2, Microsoft Entra
ID), that signing in on a second device immediately invalidates the first
device's session (both in Redis-backed Flask-Session and signed-cookie fallback
mode), that SID rotation prevents session fixation and cross-user eviction,
that SSE streams terminate cleanly on eviction, that transient Redis outages
return HTTP 503 without clearing valid sessions, and that revoked sessions
cannot be resurrected via cookie replay or log out the newly active device.
"""

from __future__ import annotations

import json
import re
from unittest.mock import MagicMock, patch

import pytest

from ph_stocks_advisor.infra.repository import UserRecord, WebAuthnCredentialRecord
from ph_stocks_advisor.web.app import create_app
from ph_stocks_advisor.web.session_guard import (
    SESSION_REVOKED_MESSAGE,
    SESSION_TOKEN_KEY,
    _reset_session_guard_store,
    canonical_user_key,
    is_session_active,
)


class _RecordingSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send(self, *, to: str, subject: str, html: str) -> None:
        self.sent.append((to, subject, html))


class _FakeRedis:
    """In-memory Redis double supporting get, set(ex, get), delete, getdel, expire, eval."""

    def __init__(self) -> None:
        self.store: dict[str, str | bytes] = {}
        self.ttls: dict[str, int] = {}
        self.get_calls: list[str] = []
        self.expire_calls: list[tuple[str, int]] = []
        self.eval_calls: int = 0
        self.fail_on_ops: bool = False

    def _check_fail(self) -> None:
        if self.fail_on_ops:
            raise ConnectionError("Simulated Redis outage")

    def get(self, key: str):
        self._check_fail()
        self.get_calls.append(key)
        return self.store.get(key)

    def set(self, name: str, value: str | bytes, *, ex: int | None = None, get: bool = False, nx: bool = False):
        self._check_fail()
        prev = self.store.get(name)
        if nx and prev is not None:
            return None
        self.store[name] = value
        if ex is not None:
            self.ttls[name] = ex
        return prev if get else True

    def expire(self, key: str, time_secs: int) -> bool:
        self._check_fail()
        self.expire_calls.append((key, time_secs))
        if key in self.store:
            self.ttls[key] = time_secs
            return True
        return False

    def delete(self, *keys: str) -> int:
        self._check_fail()
        deleted = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                self.ttls.pop(key, None)
                deleted += 1
        return deleted

    def getdel(self, key: str):
        self._check_fail()
        self.ttls.pop(key, None)
        return self.store.pop(key, None)

    def eval(self, _script: str, numkeys: int, *keys_and_args):
        """Emulate _CLEAR_IF_MATCH_LUA atomically."""
        self._check_fail()
        self.eval_calls += 1
        assert numkeys == 1
        key = keys_and_args[0]
        expected_token = keys_and_args[1]
        raw = self.store.get(key)
        if not raw:
            return 0
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        try:
            decoded = json.loads(raw)
        except Exception:
            return 0
        if isinstance(decoded, dict) and decoded.get("token") == expected_token:
            del self.store[key]
            self.ttls.pop(key, None)
            return 1
        return 0


def _attach_redis_sessions(app, fake_redis: _FakeRedis, *, use_signer: bool = False) -> None:
    """Attach a real Flask-Session ``RedisSessionInterface`` backed by *fake_redis*."""
    from flask_session.base import ServerSideSessionInterface
    from flask_session.redis import RedisSessionInterface

    iface = object.__new__(RedisSessionInterface)
    iface.client = fake_redis  # type: ignore[assignment]
    ServerSideSessionInterface.__init__(
        iface,
        app,
        key_prefix="session:",
        use_signer=use_signer,
        permanent=False,
        sid_length=32,
        serialization_format="msgpack",
    )
    app.config["SESSION_TYPE"] = "redis"
    app.session_interface = iface


@pytest.fixture
def auth_app(monkeypatch, tmp_path):
    """Flask app with Passkey/Email OTP + Google + Entra enabled on SQLite."""
    db_path = str(tmp_path / "single_session.db")
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", db_path)
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("WEBAUTHN_RP_ID", "localhost")
    monkeypatch.setenv("WEBAUTHN_ORIGIN", "http://localhost:5180")
    monkeypatch.setenv("ENTRA_CLIENT_ID", "test-entra-id")
    monkeypatch.setenv("ENTRA_CLIENT_SECRET", "test-entra-secret")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-google-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-google-secret")

    import ph_stocks_advisor.infra.config as cfg
    from ph_stocks_advisor.web.passkey import _reset_login_code_guards

    _reset_login_code_guards()
    _reset_session_guard_store()
    cfg._reset_repository()
    cfg.get_settings.cache_clear()
    s = cfg.get_settings()
    s.db_backend = "sqlite"
    s.sqlite_path = db_path
    s.flask_secret_key = "test-secret-key"
    s.webauthn_rp_id = "localhost"
    s.webauthn_origin = "http://localhost:5180"
    s.entra_client_id = "test-entra-id"
    s.entra_client_secret = "test-entra-secret"
    s.google_client_id = "test-google-id"
    s.google_client_secret = "test-google-secret"

    app = create_app()
    app.config["TESTING"] = True
    yield app

    _reset_login_code_guards()
    _reset_session_guard_store()
    cfg._reset_repository()
    cfg.get_settings.cache_clear()


@pytest.fixture
def mail(monkeypatch) -> _RecordingSender:
    sender = _RecordingSender()
    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_email_sender", lambda: sender)
    return sender


def _csrf(client) -> dict[str, str]:
    with client.session_transaction() as sess:
        sess["_csrf_token"] = "csrf-tok"
    return {"X-CSRFToken": "csrf-tok"}


def _sign_in_via_email_otp(client, mail: _RecordingSender, email: str) -> None:
    """Complete a real Email OTP login for an existing account on *client*."""
    from ph_stocks_advisor.infra.config import get_repository
    from ph_stocks_advisor.web.passkey import _LOGIN_CODE, _release_email_cooldown

    repo = get_repository()
    if repo.get_user_by_email(email) is None:
        repo.save_user(UserRecord(oid=f"email:{email}", name="User", email=email, provider="email"))

    with client.session_transaction() as sess:
        sess.pop("pk_lc_sent_at", None)
    _release_email_cooldown(_LOGIN_CODE, email.strip().lower())

    hdr = _csrf(client)
    begin = client.post("/auth/passkey/login/begin", json={"email": email}, headers=hdr)
    assert begin.status_code == 200, begin.get_json()
    code = re.search(r"\b(\d{6})\b", mail.sent[-1][2]).group(1)  # type: ignore[union-attr]
    verify = client.post("/auth/passkey/login/verify-code", json={"email": email, "code": code}, headers=hdr)
    assert verify.status_code == 200, verify.get_json()


def _sign_in_via_google(
    client,
    email: str,
    sub: str = "google-sub-1",
    name: str = "Google User",
    *,
    email_verified: bool | None = None,
) -> None:
    """Complete a real Google OAuth2 callback login on *client*."""
    with client.session_transaction() as sess:
        sess["google_state"] = "g-state"

    mock_token = MagicMock(status_code=200)
    mock_token.json.return_value = {"access_token": "tok"}
    userinfo: dict[str, object] = {"sub": sub, "email": email, "name": name}
    if email_verified is not None:
        userinfo["email_verified"] = email_verified
    mock_userinfo = MagicMock(status_code=200)
    mock_userinfo.json.return_value = userinfo

    with (
        patch("ph_stocks_advisor.web.auth.http_requests.post", return_value=mock_token),
        patch("ph_stocks_advisor.web.auth.http_requests.get", return_value=mock_userinfo),
    ):
        resp = client.get("/auth/google/callback?state=g-state&code=auth-code")
        assert resp.status_code == 302


def _sign_in_via_entra(client, email: str, oid: str = "entra-oid-1", name: str = "Entra User") -> None:
    """Complete a real Microsoft Entra ID callback login on *client*."""
    with client.session_transaction() as sess:
        sess["auth_state"] = "m-state"

    fake_msal = MagicMock()
    fake_msal.acquire_token_by_authorization_code.return_value = {
        "id_token_claims": {"oid": oid, "preferred_username": email, "name": name}
    }
    with patch("ph_stocks_advisor.web.auth._build_msal_app", return_value=fake_msal):
        resp = client.get("/auth/callback?state=m-state&code=auth-code")
        assert resp.status_code == 302


# ---------------------------------------------------------------------------
# Core single-session behaviour (signed-cookie / fallback mode)
# ---------------------------------------------------------------------------


def test_second_device_login_evicts_first_device_and_shows_banner(auth_app, mail):
    """Signing in on Device B invalidates Device A; Device A's next HTML
    request redirects to /auth/login?revoked=1 with Clear-Site-Data storage
    header and preserves a safe relative next_url."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "alice@example.com")
    assert device_a.get("/auth/passkey/list").status_code == 200

    # Device B signs in as the same user.
    _sign_in_via_email_otp(device_b, mail, "alice@example.com")
    assert device_b.get("/auth/passkey/list").status_code == 200

    # Device A's next page navigation is redirected to /auth/login?revoked=1.
    evicted = device_a.get("/report/TEL?tab=1")
    assert evicted.status_code == 302
    assert evicted.headers["Location"] == "/auth/login?revoked=1"
    assert evicted.headers.get("Clear-Site-Data") == '"storage"'

    # Relative next_url is preserved for post-relogin redirect (accepted by _safe_redirect_url).
    with device_a.session_transaction() as sess:
        assert sess.get("next_url") == "/report/TEL?tab=1"
        assert "user" not in sess
        assert SESSION_TOKEN_KEY not in sess

    # Following the redirect displays the clear signed-out-on-another-device banner.
    login_page = device_a.get(evicted.headers["Location"])
    assert login_page.status_code == 200
    assert SESSION_REVOKED_MESSAGE in login_page.get_data(as_text=True)

    # Device B remains active.
    assert device_b.get("/auth/passkey/list").status_code == 200


def test_evicted_device_api_and_post_requests_return_401_session_revoked(auth_app, mail):
    """An evicted device hitting JSON/API/POST endpoints (including /analyse,
    /api/holdings, /cancel, and /auth/passkey/login/begin) gets 401 JSON with
    ``session_revoked: true``, ``login_url: /auth/login?revoked=1``, and
    ``Clear-Site-Data: "storage"`` (before CSRF 403)."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "api@example.com")
    _sign_in_via_email_otp(device_b, mail, "api@example.com")

    # Capture Device A's evicted session so we can test each endpoint cleanly.
    with device_a.session_transaction() as sess:
        evicted_snapshot = dict(sess)

    endpoints = [
        ("GET", "/auth/passkey/list", {}),
        ("POST", "/analyse", {"data": {"symbol": "TEL"}}),
        ("POST", "/api/holdings/TEL", {"json": {"shares": 100, "avg_cost": 10.0}}),
        ("POST", "/cancel/task-123", {}),
        ("POST", "/auth/passkey/login/begin", {"json": {"email": "api@example.com"}}),
        ("GET", "/stream/task-123", {}),
    ]

    for method, path, kwargs in endpoints:
        c = auth_app.test_client()
        with c.session_transaction() as sess:
            sess.update(evicted_snapshot)
        resp = c.open(path, method=method, **kwargs)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"
        data = resp.get_json()
        assert data["session_revoked"] is True
        assert data["status"] == "login_required"
        assert data["login_url"] == "/auth/login?revoked=1"
        assert SESSION_REVOKED_MESSAGE in data["error"]
        assert resp.headers.get("Clear-Site-Data") == '"storage"'

    # Device B still works normally.
    assert device_b.get("/auth/passkey/list").status_code == 200


def test_cross_provider_login_evicts_previous_device_by_email(auth_app, mail):
    """Signing in via Google on Device A, then Entra ID on Device B (and then
    Email OTP on Device C) for the same email enforces a single active session
    and rotates CSRF tokens on OAuth callbacks."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()
    device_c = auth_app.test_client()

    with device_a.session_transaction() as sess:
        sess["_csrf_token"] = "pre-login-csrf"
    _sign_in_via_google(device_a, "Multi@Example.com", sub="google:1", email_verified=True)
    with device_a.session_transaction() as sess:
        assert sess["_csrf_token"] != "pre-login-csrf"
    assert device_a.get("/auth/passkey/list").status_code == 200

    _sign_in_via_entra(device_b, "multi@example.com", oid="entra:1")
    assert device_b.get("/auth/passkey/list").status_code == 200
    assert device_a.get("/auth/passkey/list").status_code == 401

    _sign_in_via_email_otp(device_c, mail, "multi@example.com")
    assert device_c.get("/auth/passkey/list").status_code == 200
    assert device_b.get("/auth/passkey/list").status_code == 401


def test_unverified_google_email_does_not_evict_verified_email_account(auth_app, mail):
    """When Google reports ``email_verified: false``, canonical_user_key falls
    back to ``oid`` so an unverified email cannot collide with or evict a
    verified account."""
    verified_dev = auth_app.test_client()
    unverified_dev = auth_app.test_client()

    _sign_in_via_email_otp(verified_dev, mail, "victim@example.com")
    _sign_in_via_google(unverified_dev, "victim@example.com", sub="unverified-sub", email_verified=False)

    # Verified account remains active; both have distinct canonical keys.
    assert verified_dev.get("/auth/passkey/list").status_code == 200
    assert unverified_dev.get("/auth/passkey/list").status_code == 200


def test_different_users_can_remain_logged_in_simultaneously(auth_app, mail):
    """Single-session enforcement is scoped per user — Alice and Bob stay
    independently signed in."""
    alice = auth_app.test_client()
    bob = auth_app.test_client()

    _sign_in_via_email_otp(alice, mail, "alice@example.com")
    _sign_in_via_email_otp(bob, mail, "bob@example.com")

    assert alice.get("/auth/passkey/list").status_code == 200
    assert bob.get("/auth/passkey/list").status_code == 200


def test_evicted_device_logout_cannot_log_out_active_device(auth_app, mail):
    """If evicted Device A clicks Sign Out, Device B's active session must stay intact."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "protect@example.com")
    _sign_in_via_email_otp(device_b, mail, "protect@example.com")

    # Device A hits /auth/logout — must not clear Device B's active session.
    logout_resp = device_a.get("/auth/logout")
    assert logout_resp.status_code == 302
    assert device_b.get("/auth/passkey/list").status_code == 200


def test_logged_out_or_evicted_cookie_cannot_resurrect_after_active_logout(auth_app, mail):
    """Replaying a copied session cookie after explicit logout (or replaying
    Device A's evicted cookie after Device B logs out) must fail closed."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "resurrect@example.com")
    with device_a.session_transaction() as sess:
        cookie_a = dict(sess)

    _sign_in_via_email_otp(device_b, mail, "resurrect@example.com")
    with device_b.session_transaction() as sess:
        cookie_b = dict(sess)

    # Device B logs out cleanly.
    assert device_b.get("/auth/logout").status_code == 302

    # Replaying Device B's logged-out cookie fails closed.
    replay_b = auth_app.test_client()
    with replay_b.session_transaction() as sess:
        sess.update(cookie_b)
    assert replay_b.get("/auth/passkey/list").status_code == 401

    # Replaying Device A's older evicted cookie also fails closed.
    replay_a = auth_app.test_client()
    with replay_a.session_transaction() as sess:
        sess.update(cookie_a)
    assert replay_a.get("/auth/passkey/list").status_code == 401


def test_evicted_device_visiting_login_page_directly_shows_notice_without_loop(auth_app, mail):
    """Navigating directly to /auth/login on an evicted device clears the stale
    session and renders the notice with 200 (no redirect loop) once."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "direct@example.com")
    _sign_in_via_email_otp(device_b, mail, "direct@example.com")

    resp = device_a.get("/auth/login")
    assert resp.status_code == 200
    assert SESSION_REVOKED_MESSAGE in resp.get_data(as_text=True)
    assert resp.headers.get("Clear-Site-Data") == '"storage"'

    # Subsequent visit does not repeat the notice.
    resp2 = device_a.get("/auth/login")
    assert resp2.status_code == 200
    assert SESSION_REVOKED_MESSAGE not in resp2.get_data(as_text=True)


def test_ping_pong_relogin_evicts_other_device_each_time(auth_app, mail):
    """Device A -> Device B (evicts A) -> Device A signs back in (evicts B)."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "pingpong@example.com")
    _sign_in_via_email_otp(device_b, mail, "pingpong@example.com")
    assert device_a.get("/auth/passkey/list").status_code == 401

    # Device A signs back in -> Device B is now evicted.
    _sign_in_via_email_otp(device_a, mail, "pingpong@example.com")
    assert device_a.get("/auth/passkey/list").status_code == 200
    assert device_b.get("/auth/passkey/list").status_code == 401


def test_production_mode_fails_closed_for_keyless_or_tokenless_sessions(auth_app):
    """Outside ``TESTING``, sessions missing ``_session_token`` or carrying a
    keyless user dict fail closed in ``is_session_active``."""
    with auth_app.app_context():
        assert canonical_user_key({}) is None
        assert is_session_active({}, "tok") is False
        assert is_session_active(None, "tok") is False

        auth_app.config["TESTING"] = False
        try:
            assert is_session_active({"email": "prod@example.com"}, None) is False
            assert is_session_active({"email": "prod@example.com"}, "") is False
        finally:
            auth_app.config["TESTING"] = True


def test_login_required_returns_401_json_for_unauthenticated_api_paths(auth_app):
    """Unauthenticated callers hitting @login_required JSON/API routes receive
    HTTP 401 JSON instead of a 302 HTML redirect."""
    anon = auth_app.test_client()
    for path in ("/status/task-1", "/stream/task-1", "/api/holdings/TEL"):
        resp = anon.get(path)
        assert resp.status_code == 401
        data = resp.get_json()
        assert data["status"] == "login_required"
        assert data["login_url"] == "/auth/login"


# ---------------------------------------------------------------------------
# Passkey WebAuthn login & registration completion
# ---------------------------------------------------------------------------


def test_passkey_login_complete_and_register_complete_evict_prior_device(auth_app, mail, monkeypatch):
    """WebAuthn passkey login/complete and register/complete both go through
    ``begin_authenticated_session`` and evict any prior device."""
    from ph_stocks_advisor.infra.config import get_repository

    repo = get_repository()
    repo.save_user(UserRecord(oid="pk-oid-1", name="PK User", email="pk@example.com", provider="passkey"))
    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-1",
            user_oid="pk-oid-1",
            public_key="cHVibGljLWtleQ",
            sign_count=1,
            transports=["internal"],
        )
    )

    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_google(device_a, "pk@example.com", sub="google-pk")
    assert device_a.get("/auth/passkey/list").status_code == 200

    # Device B completes a WebAuthn passkey login -> evicts Device A.
    hdr = _csrf(device_b)
    with device_b.session_transaction() as sess:
        sess["pk_auth_chal"] = "Y2hhbGxlbmdl"
    fake_auth_ver = MagicMock(new_sign_count=2)
    monkeypatch.setattr("ph_stocks_advisor.web.passkey.verify_authentication_response", lambda **_kw: fake_auth_ver)
    resp = device_b.post("/auth/passkey/login/complete", json={"id": "cred-1"}, headers=hdr)
    assert resp.status_code == 200
    assert device_b.get("/auth/passkey/list").status_code == 200
    assert device_a.get("/auth/passkey/list").status_code == 401

    # New registration via register/complete also mints a valid active session.
    device_c = auth_app.test_client()
    hdr_c = _csrf(device_c)
    with device_c.session_transaction() as sess:
        sess["pk_reg_chal"] = "Y2hhbGxlbmdl"
        sess["pk_reg_oid"] = "pk-oid-new"
        sess["pk_reg_new"] = True
        sess["pk_reg_name"] = "New PK"
        sess["pk_reg_email"] = "newpk@example.com"
        sess["pk_reg_consent"] = True
    fake_reg_ver = MagicMock(credential_id=b"new-cred", credential_public_key=b"pub", sign_count=0, aaguid=None)
    monkeypatch.setattr("ph_stocks_advisor.web.passkey.verify_registration_response", lambda **_kw: fake_reg_ver)
    reg_resp = device_c.post("/auth/passkey/register/complete", json={"response": {}}, headers=hdr_c)
    assert reg_resp.status_code == 200
    assert device_c.get("/auth/passkey/list").status_code == 200


def _passkey_login(client, monkeypatch, credential_id: str) -> None:
    hdr = _csrf(client)
    with client.session_transaction() as sess:
        sess["pk_auth_chal"] = "Y2hhbGxlbmdl"
    monkeypatch.setattr(
        "ph_stocks_advisor.web.passkey.verify_authentication_response", lambda **_kw: MagicMock(new_sign_count=2)
    )
    assert client.post("/auth/passkey/login/complete", json={"id": credential_id}, headers=hdr).status_code == 200


@pytest.mark.parametrize("provider", ["google-unverified", "google-verified", "microsoft"])
def test_passkey_added_to_an_oauth_account_shares_its_single_session(auth_app, monkeypatch, provider):
    """The two sign-in methods of ONE account disagree on whether its email is
    verified; they must still evict each other."""
    from ph_stocks_advisor.infra.config import get_repository

    def _oauth(client) -> None:
        if provider == "microsoft":
            _sign_in_via_entra(client, "both@example.com", oid="acct-1")
        else:
            _sign_in_via_google(client, "both@example.com", sub="acct-1", email_verified=provider == "google-verified")

    oauth_device = auth_app.test_client()
    _oauth(oauth_device)
    get_repository().add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-both", user_oid="acct-1", public_key="cHVibGljLWtleQ", sign_count=1, transports=[]
        )
    )

    passkey_device = auth_app.test_client()
    _passkey_login(passkey_device, monkeypatch, "cred-both")
    assert passkey_device.get("/auth/passkey/list").status_code == 200
    assert oauth_device.get("/auth/passkey/list").status_code == 401

    _oauth(oauth_device)
    assert oauth_device.get("/auth/passkey/list").status_code == 200
    assert passkey_device.get("/auth/passkey/list").status_code == 401


def test_keys_saved_under_the_old_owner_id_follow_the_account(auth_app, monkeypatch):
    """Before the verified flag was stored, a Google account's passkey sessions filed keys under ``oid:<sub>``."""
    from ph_stocks_advisor.infra.config import get_repository
    from ph_stocks_advisor.infra.repository import UserLlmKeyRecord

    repo = get_repository()
    repo.save_user_llm_key(UserLlmKeyRecord("oid:acct-3", "openai", "v1:ciphertext", "sk-…abcd"), activate=True)

    _sign_in_via_google(auth_app.test_client(), "moved@example.com", sub="acct-3", email_verified=True)

    assert repo.get_active_user_llm_provider("moved@example.com") == "openai"
    assert repo.get_user_llm_key("moved@example.com", "openai").encrypted_key == "v1:ciphertext"  # type: ignore[union-attr]
    assert repo.list_user_llm_keys("oid:acct-3") == []


def test_account_record_written_by_the_same_kind_of_session_never_evicts(auth_app, mail):
    """After a rollback the account-id record can be older than the email record; it must be ignored."""
    from ph_stocks_advisor.web import session_guard

    device = auth_app.test_client()
    _sign_in_via_email_otp(device, mail, "rollback@example.com")
    with device.session_transaction() as sess:
        user = dict(sess["user"])
    primary = session_guard.canonical_user_key(user)
    account = session_guard._account_key(user, primary)
    assert account is not None
    with auth_app.test_request_context():
        stale = {"token": "older-token", "sid": None, "store_id": None, "key": primary}
        session_guard._swap_active_record(account, stale)
    assert device.get("/auth/passkey/list").status_code == 200
    # … and the stale record is brought back in step with the live session.
    with device.session_transaction() as sess:
        live_token = sess[session_guard.SESSION_TOKEN_KEY]
    with auth_app.test_request_context():
        repaired = session_guard._read_active_record(account, None, 0.0)
    assert repaired is not None
    assert repaired["token"] == live_token


def test_account_record_lives_as_long_as_the_session(auth_app, mail, monkeypatch):
    """If it expired first, a later passkey sign-in could not find (and evict) this session."""
    fake_redis = _FakeRedis()
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: fake_redis)
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis_raw", lambda: fake_redis)
    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_redis", lambda: fake_redis)
    _attach_redis_sessions(auth_app, fake_redis, use_signer=False)

    device = auth_app.test_client()
    _sign_in_via_email_otp(device, mail, "longlived@example.com")
    records = [key for key in fake_redis.store if key.startswith("auth:active_session:")]
    account = next(key for key in records if ":oid:" in key)
    assert len(records) == 2

    fake_redis.expire_calls.clear()
    assert device.get("/auth/passkey/list").status_code == 200
    assert {key for key, _ttl in fake_redis.expire_calls} >= set(records)  # both slide together

    fake_redis.delete(account)  # expired, or a session from before the record existed
    assert device.get("/auth/passkey/list").status_code == 200
    assert account in fake_redis.store


def test_session_evicted_by_another_sign_in_method_does_not_come_back(auth_app, monkeypatch):
    from ph_stocks_advisor.infra.config import get_repository

    oauth_device = auth_app.test_client()
    _sign_in_via_entra(oauth_device, "back@example.com", oid="acct-4")
    get_repository().add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-back", user_oid="acct-4", public_key="cHVibGljLWtleQ", sign_count=1, transports=[]
        )
    )
    passkey_device = auth_app.test_client()
    _passkey_login(passkey_device, monkeypatch, "cred-back")
    assert passkey_device.get("/auth/logout").status_code in (200, 302)
    assert oauth_device.get("/auth/passkey/list").status_code == 401


def test_google_account_keeps_its_saved_keys_when_signing_in_by_passkey(auth_app, monkeypatch):
    """Saved BYOK keys are filed under the key owner, which must not depend on the sign-in method."""
    from ph_stocks_advisor.infra.config import get_repository
    from ph_stocks_advisor.infra.user_keys import user_key_owner

    def _owner(client) -> str | None:
        with client.session_transaction() as sess:
            return user_key_owner(sess["user"])

    google_device = auth_app.test_client()
    _sign_in_via_google(google_device, "keys@example.com", sub="acct-2", email_verified=True)
    assert get_repository().get_user("acct-2").email_verified is True  # type: ignore[union-attr]
    get_repository().add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-keys", user_oid="acct-2", public_key="cHVibGljLWtleQ", sign_count=1, transports=[]
        )
    )
    owner = _owner(google_device)

    passkey_device = auth_app.test_client()
    _passkey_login(passkey_device, monkeypatch, "cred-keys")
    assert _owner(passkey_device) == owner == "keys@example.com"


# ---------------------------------------------------------------------------
# SSE /stream/<task_id> mid-stream eviction
# ---------------------------------------------------------------------------


def test_active_sse_stream_emits_session_revoked_event_when_evicted(auth_app, mail, monkeypatch):
    """An already-open SSE stream detects mid-stream session eviction via
    ``subscribe_progress(..., should_stop=...)`` and emits a terminal
    ``session_revoked`` JSON event."""
    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "sse@example.com")

    def _fake_subscribe(_task_id: str, *, should_stop=None):
        yield {"step": 1, "label": "Fetching", "done": False}
        # Simulate Device B signing in while Device A's SSE stream is open.
        _sign_in_via_email_otp(device_b, mail, "sse@example.com")
        if should_stop is not None and should_stop():
            return
        yield {"step": 2, "label": "Should not be emitted", "done": True}

    monkeypatch.setattr("ph_stocks_advisor.web.progress.subscribe_progress", _fake_subscribe)

    resp = device_a.get("/stream/task-sse-evict")
    assert resp.status_code == 200
    lines = [line[len("data: ") :] for line in resp.get_data(as_text=True).splitlines() if line.startswith("data: ")]
    events = [json.loads(line) for line in lines]
    assert len(events) == 2
    assert events[0]["step"] == 1
    assert events[1]["done"] is True
    assert events[1]["session_revoked"] is True
    assert events[1]["login_url"] == "/auth/login?revoked=1"
    assert SESSION_REVOKED_MESSAGE in events[1]["error"]


# ---------------------------------------------------------------------------
# Redis-backed Flask-Session: immediate deletion, SID rotation, signer, Lua,
# background skip, sliding TTL, per-request caching, and 503 outage handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_signer", [False, True])
def test_redis_flask_session_eviction_and_optimistic_nav_flow(auth_app, mail, monkeypatch, use_signer):
    """With Redis-backed Flask-Session (both unsigned and ``use_signer=True``),
    signing in on Device B immediately deletes Device A's ``session:<sid>`` key
    in Redis, plants a revoked-SID tombstone, preserves the tombstone across
    404/background requests, and delivers the notice via ``nav.js`` preflight
    following ``resp.url`` (``/auth/login?revoked=1``) without cookie hacks."""
    fake_redis = _FakeRedis()
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: fake_redis)
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis_raw", lambda: fake_redis)
    _attach_redis_sessions(auth_app, fake_redis, use_signer=use_signer)

    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "redisuser@example.com")
    cookie_a = device_a.get_cookie("session").value
    raw_sid_a = (
        auth_app.session_interface._unsign(auth_app, cookie_a) if use_signer else cookie_a  # type: ignore[attr-defined]
    )
    assert f"session:{raw_sid_a}" in fake_redis.store

    # Device B signs in -> Device A's Redis session key is deleted immediately!
    _sign_in_via_email_otp(device_b, mail, "redisuser@example.com")
    cookie_b = device_b.get_cookie("session").value
    raw_sid_b = (
        auth_app.session_interface._unsign(auth_app, cookie_b) if use_signer else cookie_b  # type: ignore[attr-defined]
    )
    assert raw_sid_a != raw_sid_b
    assert f"session:{raw_sid_a}" not in fake_redis.store
    assert f"session:{raw_sid_b}" in fake_redis.store

    # Background / 404 requests (/favicon.ico, /version.json) must NOT burn the tombstone.
    assert device_a.get("/favicon.ico").status_code == 404
    assert device_a.get("/version.json").status_code == 200

    # Optimistic preflight redirects to /auth/login?revoked=1; fetch follows it,
    # then nav.js navigates directly to resp.url (/auth/login?revoked=1).
    preflight = device_a.get("/report/TEL", headers={"X-Optimistic-Nav": "1"})
    assert preflight.status_code == 302
    assert preflight.headers["Location"] == "/auth/login?revoked=1"

    preflight_login = device_a.get(preflight.headers["Location"], headers={"X-Optimistic-Nav": "1"})
    assert preflight_login.status_code == 200
    assert SESSION_REVOKED_MESSAGE in preflight_login.get_data(as_text=True)

    real_login = device_a.get(preflight.headers["Location"])
    assert real_login.status_code == 200
    assert SESSION_REVOKED_MESSAGE in real_login.get_data(as_text=True)

    # Subsequent plain visit does not repeat the revoked banner once consumed.
    second_login = device_a.get("/auth/login")
    assert SESSION_REVOKED_MESSAGE not in second_login.get_data(as_text=True)

    # Device B remains active and unaffected; explicit logout invokes atomic Lua eval.
    assert device_b.get("/auth/passkey/list").status_code == 200
    assert len(fake_redis.expire_calls) >= 1  # sliding TTL refreshed
    assert device_b.get("/auth/logout").status_code == 302
    assert fake_redis.eval_calls >= 1


def test_same_browser_user_switch_rotates_sid_and_prevents_cross_user_eviction(auth_app, mail, monkeypatch):
    """If Alice signs in on Browser 1 (S1), then Bob signs in on the SAME
    Browser 1 without Alice logging out first, Browser 1 rotates to S2 and
    clears Alice's record. When Alice later signs in on Device 2, Bob on
    Browser 1 must stay logged in."""
    fake_redis = _FakeRedis()
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: fake_redis)
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis_raw", lambda: fake_redis)
    _attach_redis_sessions(auth_app, fake_redis, use_signer=False)

    shared_browser = auth_app.test_client()
    alice_device2 = auth_app.test_client()

    _sign_in_via_email_otp(shared_browser, mail, "alice-switch@example.com")
    sid_alice = shared_browser.get_cookie("session").value
    assert f"session:{sid_alice}" in fake_redis.store

    # Bob signs in on the exact same browser -> SID rotates, Alice's S1 is deleted.
    _sign_in_via_email_otp(shared_browser, mail, "bob-switch@example.com")
    sid_bob = shared_browser.get_cookie("session").value
    assert sid_bob != sid_alice
    assert f"session:{sid_alice}" not in fake_redis.store
    assert f"session:{sid_bob}" in fake_redis.store

    # Now Alice signs in on Device 2 -> must NOT evict Bob on shared_browser!
    _sign_in_via_email_otp(alice_device2, mail, "alice-switch@example.com")
    assert shared_browser.get("/auth/passkey/list").status_code == 200
    assert alice_device2.get("/auth/passkey/list").status_code == 200


def test_redis_outage_returns_503_without_clearing_valid_session(auth_app, mail, monkeypatch):
    """When Redis-backed sessions are configured and Redis is temporarily
    unreachable during session validation, return HTTP 503 without falling back
    to a stale per-worker dict or clearing the user's session."""
    fake_redis = _FakeRedis()
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: fake_redis)
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis_raw", lambda: fake_redis)
    _attach_redis_sessions(auth_app, fake_redis, use_signer=False)

    device = auth_app.test_client()
    _sign_in_via_email_otp(device, mail, "outage@example.com")
    sid = device.get_cookie("session").value

    # Simulate transient Redis failure ONLY on session_guard's Redis client
    # (while Flask-Session already loaded the session).
    guard_redis = _FakeRedis()
    guard_redis.fail_on_ops = True
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: guard_redis)

    api_resp = device.get("/auth/passkey/list")
    assert api_resp.status_code == 503
    assert "temporarily unavailable" in api_resp.get_json()["error"].lower()

    html_resp = device.get("/report/TEL")
    assert html_resp.status_code == 503

    # Once Redis recovers, the user's session is still intact and valid!
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: fake_redis)
    assert f"session:{sid}" in fake_redis.store
    assert device.get("/auth/passkey/list").status_code == 200


def test_evicted_json_401_does_not_create_new_redis_session(auth_app, mail, monkeypatch):
    """Headless/API clients hitting a JSON route with a revoked cookie get 401
    JSON with ``/auth/login?revoked=1`` without writing a new 31-day Redis
    session entry."""
    fake_redis = _FakeRedis()
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: fake_redis)
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis_raw", lambda: fake_redis)
    _attach_redis_sessions(auth_app, fake_redis, use_signer=False)

    device_a = auth_app.test_client()
    device_b = auth_app.test_client()

    _sign_in_via_email_otp(device_a, mail, "headless@example.com")
    _sign_in_via_email_otp(device_b, mail, "headless@example.com")

    session_keys_before = {k for k in fake_redis.store if k.startswith("session:")}
    resp = device_a.get("/auth/passkey/list")
    assert resp.status_code == 401
    assert resp.get_json()["login_url"] == "/auth/login?revoked=1"
    session_keys_after = {k for k in fake_redis.store if k.startswith("session:")}
    assert session_keys_after == session_keys_before


def test_per_request_cache_avoids_duplicate_redis_gets(auth_app, mail, monkeypatch):
    """Multiple ``get_current_user()`` calls within a single request hit Redis
    at most once thanks to ``flask.g`` memoization."""
    fake_redis = _FakeRedis()
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis", lambda: fake_redis)
    monkeypatch.setattr("ph_stocks_advisor.web.session_guard.get_redis_raw", lambda: fake_redis)
    _attach_redis_sessions(auth_app, fake_redis, use_signer=False)

    device = auth_app.test_client()
    _sign_in_via_email_otp(device, mail, "cache@example.com")

    fake_redis.get_calls.clear()
    resp = device.get("/")
    assert resp.status_code == 200
    active_gets = [k for k in fake_redis.get_calls if k.startswith("auth:active_session:")]
    # One read per record (email key and account key), however often the user is looked up.
    assert len(active_gets) == len(set(active_gets)) == 2
