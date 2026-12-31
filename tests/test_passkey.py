"""Tests for passkey (WebAuthn) sign-in.

Covers repository CRUD and route *behaviour* — anti-enumeration uniformity,
the account-takeover guard, auth-required endpoints, and the disabled path.
The full cryptographic register→login happy path is exercised end-to-end in
Docker via a Playwright CDP virtual authenticator (not unit-testable without
a software authenticator).
"""

from __future__ import annotations

import pytest

from ph_stocks_advisor.web.app import create_app

# ---------------------------------------------------------------------------
# Repository CRUD (backend-agnostic contract, exercised on SQLite)
# ---------------------------------------------------------------------------


def test_repo_webauthn_crud():
    from ph_stocks_advisor.infra.repository import WebAuthnCredentialRecord
    from ph_stocks_advisor.infra.repository_sqlite import SQLiteReportRepository

    repo = SQLiteReportRepository(":memory:")
    repo.initialize()
    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id="cred-a",
            user_oid="passkey:u",
            public_key="pk",
            transports=["internal", "hybrid"],
            nickname="Laptop",
        )
    )
    got = repo.get_webauthn_credential("cred-a")
    assert got is not None
    assert got.user_oid == "passkey:u"
    assert got.transports == ["internal", "hybrid"]
    assert got.nickname == "Laptop"

    repo.update_webauthn_sign_count("cred-a", 9)
    got = repo.get_webauthn_credential("cred-a")
    assert got is not None
    assert got.sign_count == 9 and got.last_used_at is not None

    assert len(repo.list_webauthn_credentials("passkey:u")) == 1
    # Deletion is scoped to the owner — wrong owner is a no-op.
    repo.delete_webauthn_credential("cred-a", "passkey:someone-else")
    assert repo.get_webauthn_credential("cred-a") is not None
    repo.delete_webauthn_credential("cred-a", "passkey:u")
    assert repo.get_webauthn_credential("cred-a") is None


# ---------------------------------------------------------------------------
# Route fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def passkey_app(monkeypatch, tmp_path):
    # A per-test file DB avoids the shared-cache ":memory:" schema leaking
    # between tests in the same process.
    db_path = str(tmp_path / "passkey.db")
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", db_path)
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("WEBAUTHN_RP_ID", "localhost")
    monkeypatch.setenv("WEBAUTHN_ORIGIN", "http://localhost:5180")
    monkeypatch.delenv("ENTRA_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)

    import ph_stocks_advisor.infra.config as cfg
    from ph_stocks_advisor.web.passkey import _reset_login_code_guards

    _reset_login_code_guards()
    cfg._reset_repository()
    cfg.get_settings.cache_clear()
    s = cfg.get_settings()
    s.db_backend = "sqlite"
    s.sqlite_path = db_path
    s.entra_client_id = ""
    s.google_client_id = ""
    s.webauthn_rp_id = "localhost"
    s.webauthn_origin = "http://localhost:5180"
    s.flask_secret_key = "test-secret-key"

    app = create_app()
    app.config["TESTING"] = True
    yield app

    _reset_login_code_guards()
    cfg._reset_repository()
    cfg.get_settings.cache_clear()


@pytest.fixture
def pk_client(passkey_app):
    return passkey_app.test_client()


def _csrf(client) -> dict[str, str]:
    """Seed a CSRF token into the session and return the matching header."""
    with client.session_transaction() as sess:
        sess["_csrf_token"] = "tok"
    return {"X-CSRFToken": "tok"}


def _seed_user_with_credential(email: str, oid: str = "passkey:seed") -> None:
    from webauthn.helpers import bytes_to_base64url

    from ph_stocks_advisor.infra.config import get_repository
    from ph_stocks_advisor.infra.repository import UserRecord, WebAuthnCredentialRecord

    repo = get_repository()
    repo.save_user(UserRecord(oid=oid, name="Seed", email=email, provider="passkey"))
    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id=bytes_to_base64url(b"seed-credential-id"),
            user_oid=oid,
            public_key=bytes_to_base64url(b"seed-public-key"),
        )
    )


class RecordingSender:
    """Captures outgoing mail so tests can read the verification code."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def send(self, *, to: str, subject: str, html: str) -> None:
        self.sent.append((to, subject, html))


@pytest.fixture
def mail(monkeypatch) -> RecordingSender:
    sender = RecordingSender()
    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_email_sender", lambda: sender)
    return sender


def _request_code(client, mail: RecordingSender, email: str, hdr: dict[str, str]) -> str:
    """Go through send-code and return the 6-digit code that was emailed.

    Clears the per-session and per-email resend cooldowns first so tests can
    request codes back-to-back.
    """
    import re

    from ph_stocks_advisor.web.passkey import _SIGNUP_CODE, _release_email_cooldown

    with client.session_transaction() as sess:
        sess.pop("pk_vc_sent_at", None)
    _release_email_cooldown(_SIGNUP_CODE, email.strip().lower())
    resp = client.post(
        "/auth/passkey/register/send-code",
        json={"email": email, "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 200, resp.get_json()
    to, _subject, html = mail.sent[-1]
    assert to == email
    match = re.search(r"\b(\d{6})\b", html)
    assert match, "verification email must contain a 6-digit code"
    return match.group(1)


def _login_code(client, mail: RecordingSender, email: str, hdr: dict[str, str]) -> dict:
    """Run ``login/begin`` for a passkey-less email; return its JSON plus the
    emailed ``code``. Clears session and per-email resend cooldowns first."""
    import re

    from ph_stocks_advisor.web.passkey import _LOGIN_CODE, _release_email_cooldown

    with client.session_transaction() as sess:
        sess.pop("pk_lc_sent_at", None)
    _release_email_cooldown(_LOGIN_CODE, email.strip().lower())
    resp = client.post("/auth/passkey/login/begin", json={"email": email}, headers=hdr)
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["otp"] is True
    to, subject, html = mail.sent[-1]
    assert to == email
    assert "sign-in code" in subject
    match = re.search(r"\b(\d{6})\b", html)
    assert match, "sign-in email must contain a 6-digit code"
    return {**data, "code": match.group(1)}


def _seed_user_without_passkey(email: str, oid: str = "google:seed") -> None:
    from ph_stocks_advisor.infra.config import get_repository
    from ph_stocks_advisor.infra.repository import UserRecord

    get_repository().save_user(UserRecord(oid=oid, name="Oauth Only", email=email, provider="google"))


# ---------------------------------------------------------------------------
# Behaviour
# ---------------------------------------------------------------------------


def test_disabled_returns_404(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "off.db"))
    monkeypatch.setenv("WEBAUTHN_RP_ID", "")
    monkeypatch.delenv("ENTRA_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)

    import ph_stocks_advisor.infra.config as cfg

    cfg._reset_repository()
    cfg.get_settings.cache_clear()
    s = cfg.get_settings()
    s.db_backend = "sqlite"
    s.sqlite_path = str(tmp_path / "off.db")
    s.webauthn_rp_id = ""
    s.entra_client_id = ""
    s.google_client_id = ""
    client = create_app().test_client()

    for url in ("/auth/passkey/login/begin", "/auth/passkey/login/send-code", "/auth/passkey/login/verify-code"):
        resp = client.post(url, json={"email": "x@y.com", "code": "123456"})
        assert resp.status_code == 404, url

    cfg._reset_repository()
    cfg.get_settings.cache_clear()


def test_login_begin_with_passkey_returns_webauthn_options(pk_client, mail):
    _seed_user_with_credential("known@example.com")
    hdr = _csrf(pk_client)
    resp = pk_client.post("/auth/passkey/login/begin", json={"email": "known@example.com"}, headers=hdr)
    assert resp.status_code == 200
    data = resp.get_json()
    assert "challenge" in data and data["allowCredentials"]
    assert "otp" not in data
    assert mail.sent == [], "a passkey account must not be emailed a code"


def test_login_begin_unknown_email_emails_a_code_for_a_new_account(pk_client, mail):
    hdr = _csrf(pk_client)
    data = _login_code(pk_client, mail, "nobody@example.com", hdr)
    assert data["new_account"] is True
    assert data["sent"] is True
    assert "challenge" not in data


def test_login_begin_account_without_passkey_emails_a_code(pk_client, mail):
    _seed_user_without_passkey("oauth@example.com")
    hdr = _csrf(pk_client)
    data = _login_code(pk_client, mail, "oauth@example.com", hdr)
    assert data["new_account"] is False


def test_login_begin_offers_hybrid_for_cross_device(pk_client):
    # A passkey stored with only "internal" transport must still be offered
    # via "hybrid" so it can be used to sign in from another device.
    _seed_user_with_credential("cross@example.com")
    hdr = _csrf(pk_client)
    data = pk_client.post("/auth/passkey/login/begin", json={"email": "cross@example.com"}, headers=hdr).get_json()
    transports = data["allowCredentials"][0].get("transports") or []
    assert "hybrid" in transports


def test_login_complete_unknown_credential_is_generic_401(pk_client):
    _seed_user_with_credential("known@example.com")
    hdr = _csrf(pk_client)
    pk_client.post("/auth/passkey/login/begin", json={"email": "known@example.com"}, headers=hdr)
    resp = pk_client.post(
        "/auth/passkey/login/complete",
        json={"id": "bm90LXJlYWw", "type": "public-key", "response": {}},
        headers=hdr,
    )
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "Couldn't sign you in with a passkey. Check the email and try again."


# ---------------------------------------------------------------------------
# Sign-in by emailed 1-minute single-use code (no passkey / fallback)
# ---------------------------------------------------------------------------


def test_login_code_signs_in_an_existing_account(pk_client, mail):
    _seed_user_without_passkey("oauth@example.com", oid="google:abc")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "oauth@example.com", hdr)["code"]
    resp = pk_client.post(
        "/auth/passkey/login/verify-code", json={"email": "oauth@example.com", "code": code}, headers=hdr
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["ok"] is True
    with pk_client.session_transaction() as sess:
        assert sess["user"]["oid"] == "google:abc"
        assert sess["user"]["provider"] == "email"
        assert "pk_lc_codes" not in sess


def test_login_code_creates_a_new_account_only_with_consent(pk_client, mail):
    from ph_stocks_advisor.infra.config import get_repository

    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "fresh@example.com", hdr)["code"]
    payload = {"email": "fresh@example.com", "code": code, "name": "Fresh User"}

    # No consent → refused, and the attempt is NOT burned.
    resp = pk_client.post("/auth/passkey/login/verify-code", json=payload, headers=hdr)
    assert resp.status_code == 400
    assert "accept" in resp.get_json()["error"].lower()
    with pk_client.session_transaction() as sess:
        assert sess.get("pk_lc_attempts") == 0

    resp = pk_client.post("/auth/passkey/login/verify-code", json={**payload, "accept_disclaimer": True}, headers=hdr)
    assert resp.status_code == 200, resp.get_json()
    user = get_repository().get_user_by_email("fresh@example.com")
    assert user is not None
    assert user.name == "Fresh User" and user.provider == "email"
    assert user.oid.startswith("email:")
    assert user.disclaimer_version and user.disclaimer_accepted_at


def test_login_code_is_single_use(pk_client, mail):
    _seed_user_without_passkey("oauth@example.com")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "oauth@example.com", hdr)["code"]
    payload = {"email": "oauth@example.com", "code": code}
    assert pk_client.post("/auth/passkey/login/verify-code", json=payload, headers=hdr).status_code == 200
    assert pk_client.post("/auth/passkey/login/verify-code", json=payload, headers=hdr).status_code == 400


def test_login_code_wrong_guesses_lock_out(pk_client, mail):
    _seed_user_without_passkey("oauth@example.com")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "oauth@example.com", hdr)["code"]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        resp = pk_client.post(
            "/auth/passkey/login/verify-code", json={"email": "oauth@example.com", "code": wrong}, headers=hdr
        )
        assert resp.status_code == 400
    resp = pk_client.post(
        "/auth/passkey/login/verify-code", json={"email": "oauth@example.com", "code": code}, headers=hdr
    )
    assert resp.status_code == 400


def test_login_code_is_bound_to_its_email(pk_client, mail):
    _seed_user_without_passkey("alice@example.com", oid="google:alice")
    _seed_user_without_passkey("mallory@example.com", oid="google:mallory")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "alice@example.com", hdr)["code"]
    resp = pk_client.post(
        "/auth/passkey/login/verify-code", json={"email": "mallory@example.com", "code": code}, headers=hdr
    )
    assert resp.status_code == 400


def test_login_begin_reuses_a_recent_code_instead_of_resending(pk_client, mail):
    hdr = _csrf(pk_client)
    _login_code(pk_client, mail, "nobody@example.com", hdr)
    again = pk_client.post("/auth/passkey/login/begin", json={"email": "nobody@example.com"}, headers=hdr)
    assert again.status_code == 200
    assert again.get_json()["otp"] is True and again.get_json()["sent"] is False
    assert len(mail.sent) == 1
    # A DIFFERENT address inside the cooldown is throttled (no mail-bombing).
    other = pk_client.post("/auth/passkey/login/begin", json={"email": "other@example.com"}, headers=hdr)
    assert other.status_code == 429
    assert len(mail.sent) == 1


def test_login_resend_is_throttled(pk_client, mail):
    hdr = _csrf(pk_client)
    _login_code(pk_client, mail, "nobody@example.com", hdr)
    resp = pk_client.post("/auth/passkey/login/send-code", json={"email": "nobody@example.com"}, headers=hdr)
    assert resp.status_code == 429
    assert resp.get_json()["retry_after"] >= 1
    assert len(mail.sent) == 1


def test_login_send_code_fallback_allows_passkey_accounts(pk_client, mail):
    """When a passkey-enabled account cannot find its passkey on the current
    device, ``login/send-code`` emails a 1-minute single-use fallback code,
    clears the pending WebAuthn challenge, and signs the user into their
    existing account."""
    import re

    _seed_user_with_credential("known@example.com", oid="passkey:known")
    hdr = _csrf(pk_client)

    # First, login/begin still tries WebAuthn first and sets pk_auth_chal.
    begin = pk_client.post("/auth/passkey/login/begin", json={"email": "known@example.com"}, headers=hdr)
    assert begin.status_code == 200
    assert "challenge" in begin.get_json()
    assert mail.sent == []

    # Device has no passkey -> client falls back to login/send-code.
    fallback = pk_client.post(
        "/auth/passkey/login/send-code",
        json={"email": "known@example.com", "fallback": True},
        headers=hdr,
    )
    assert fallback.status_code == 200, fallback.get_json()
    body = fallback.get_json()
    assert body["ok"] is True and body["otp"] is True and body["sent"] is True
    assert body["new_account"] is False
    assert body["expires_in"] == 60
    with pk_client.session_transaction() as sess:
        assert "pk_auth_chal" not in sess

    to, subject, html = mail.sent[-1]
    assert to == "known@example.com"
    assert "sign-in code" in subject
    assert "1 minute" in html and "1 minutes" not in html
    match = re.search(r"\b(\d{6})\b", html)
    assert match
    code = match.group(1)

    # Repeating fallback within cooldown reuses the live code without re-sending.
    repeat = pk_client.post(
        "/auth/passkey/login/send-code",
        json={"email": "known@example.com", "fallback": True},
        headers=hdr,
    )
    assert repeat.status_code == 200
    assert repeat.get_json()["sent"] is False
    assert 1 <= repeat.get_json()["expires_in"] <= 60
    assert len(mail.sent) == 1

    # Completing login with the emailed code signs into the existing passkey account.
    verify = pk_client.post(
        "/auth/passkey/login/verify-code",
        json={"email": "known@example.com", "code": code},
        headers=hdr,
    )
    assert verify.status_code == 200, verify.get_json()
    with pk_client.session_transaction() as sess:
        assert sess["user"]["oid"] == "passkey:known"
        assert sess["user"]["provider"] == "email"
        assert "pk_lc_codes" not in sess


def test_login_code_expires_at_exact_one_minute_boundary(pk_client, mail, monkeypatch):
    """Login passcodes are valid strictly under 60 seconds and expire at 60.0s."""
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr("ph_stocks_advisor.web.passkey._now_ts", lambda: clock["now"])

    _seed_user_without_passkey("timed@example.com")
    hdr = _csrf(pk_client)
    data = _login_code(pk_client, mail, "timed@example.com", hdr)
    assert data["expires_in"] == 60
    assert "1 minute" in mail.sent[-1][2]
    assert "1 minutes" not in mail.sent[-1][2]

    # Exactly 60.0 seconds later -> expired!
    clock["now"] += 60.0
    resp = pk_client.post(
        "/auth/passkey/login/verify-code",
        json={"email": "timed@example.com", "code": data["code"]},
        headers=hdr,
    )
    assert resp.status_code == 400
    err = resp.get_json()
    assert err.get("expired") is True
    assert "expired" in err["error"].lower()


def test_login_code_valid_within_one_minute(pk_client, mail, monkeypatch):
    """A login passcode submitted at 59.9 seconds still succeeds."""
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr("ph_stocks_advisor.web.passkey._now_ts", lambda: clock["now"])

    _seed_user_without_passkey("ontime@example.com")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "ontime@example.com", hdr)["code"]

    clock["now"] += 59.9
    resp = pk_client.post(
        "/auth/passkey/login/verify-code",
        json={"email": "ontime@example.com", "code": code},
        headers=hdr,
    )
    assert resp.status_code == 200, resp.get_json()


def test_login_code_resend_after_expiry_succeeds_for_passkey_and_passkeyless(pk_client, mail, monkeypatch):
    """Once the 60-second window expires, requesting a fresh code succeeds and
    verifies cleanly for both passkeyless and passkey-enabled accounts."""
    import re

    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr("ph_stocks_advisor.web.passkey._now_ts", lambda: clock["now"])

    _seed_user_with_credential("passkeyuser@example.com", oid="passkey:u1")
    hdr = _csrf(pk_client)

    first = pk_client.post(
        "/auth/passkey/login/send-code",
        json={"email": "passkeyuser@example.com", "fallback": True},
        headers=hdr,
    )
    assert first.status_code == 200
    first_code = re.search(r"\b(\d{6})\b", mail.sent[-1][2]).group(1)  # type: ignore[union-attr]

    # Wait 60 seconds -> first code expired and cooldown elapsed.
    clock["now"] += 60.0
    resend = pk_client.post(
        "/auth/passkey/login/send-code",
        json={"email": "passkeyuser@example.com"},
        headers=hdr,
    )
    assert resend.status_code == 200, resend.get_json()
    assert resend.get_json()["sent"] is True
    assert resend.get_json()["expires_in"] == 60
    second_code = re.search(r"\b(\d{6})\b", mail.sent[-1][2]).group(1)  # type: ignore[union-attr]

    # Expired first code fails; fresh second code succeeds.
    assert (
        pk_client.post(
            "/auth/passkey/login/verify-code",
            json={"email": "passkeyuser@example.com", "code": first_code},
            headers=hdr,
        ).status_code
        == 400
    )
    assert (
        pk_client.post(
            "/auth/passkey/login/verify-code",
            json={"email": "passkeyuser@example.com", "code": second_code},
            headers=hdr,
        ).status_code
        == 200
    )


def test_login_code_cannot_be_reused_even_via_cookie_replay(pk_client, mail):
    """Replaying an older signed session cookie containing an already-used
    login code must be rejected by the server-side single-use guard."""
    _seed_user_without_passkey("replay@example.com")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "replay@example.com", hdr)["code"]

    # Snapshot the pre-verification session state (simulates copying the cookie).
    with pk_client.session_transaction() as sess:
        snapshot = {k: sess[k] for k in list(sess.keys()) if k.startswith("pk_lc_")}

    payload = {"email": "replay@example.com", "code": code}
    assert pk_client.post("/auth/passkey/login/verify-code", json=payload, headers=hdr).status_code == 200

    # Restore the old cookie state (as if an attacker replayed the cookie before expiry).
    with pk_client.session_transaction() as sess:
        sess.pop("user", None)
        sess.update(snapshot)

    replay = pk_client.post("/auth/passkey/login/verify-code", json=payload, headers=hdr)
    assert replay.status_code == 400
    with pk_client.session_transaction() as sess:
        assert "user" not in sess


def test_login_code_attempt_limit_defeats_cookie_replay(pk_client, mail):
    """Replaying a snapshot cookie with ``pk_lc_attempts=0`` cannot bypass the
    5-attempt lockout because failed guesses are counted server-side."""
    _seed_user_without_passkey("brute@example.com")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "brute@example.com", hdr)["code"]
    wrong = "000000" if code != "000000" else "111111"

    with pk_client.session_transaction() as sess:
        snapshot = {k: sess[k] for k in list(sess.keys()) if k.startswith("pk_lc_")}

    for _ in range(5):
        # Reset session cookie to attempts=0 before every guess.
        with pk_client.session_transaction() as sess:
            sess.update(snapshot)
        assert (
            pk_client.post(
                "/auth/passkey/login/verify-code",
                json={"email": "brute@example.com", "code": wrong},
                headers=hdr,
            ).status_code
            == 400
        )

    # Even restoring attempts=0 and supplying the REAL code is now locked out!
    with pk_client.session_transaction() as sess:
        sess.update(snapshot)
    resp = pk_client.post(
        "/auth/passkey/login/verify-code",
        json={"email": "brute@example.com", "code": code},
        headers=hdr,
    )
    assert resp.status_code == 400


def test_login_email_cooldown_blocks_cross_session_mail_bombing(passkey_app, mail):
    """A fresh session cannot bypass the 60-second per-email cooldown to
    mail-bomb a passkey account or exhaust the email provider quota."""
    _seed_user_with_credential("target@example.com", oid="passkey:target")
    client_a = passkey_app.test_client()
    client_b = passkey_app.test_client()
    hdr_a = _csrf(client_a)
    hdr_b = _csrf(client_b)

    first = client_a.post("/auth/passkey/login/send-code", json={"email": "target@example.com"}, headers=hdr_a)
    assert first.status_code == 200
    assert len(mail.sent) == 1

    # Brand-new session targeting the same email within 60s -> 429!
    second = client_b.post(
        "/auth/passkey/login/send-code",
        json={"email": "target@example.com", "fallback": True},
        headers=hdr_b,
    )
    assert second.status_code == 429
    assert second.get_json()["retry_after"] >= 1
    assert len(mail.sent) == 1


def test_login_lockout_inside_cooldown_returns_429_instead_of_reusing(pk_client, mail):
    """Exhausting attempts inside cooldown must return 429 on login/begin and
    fallback send-code rather than pretending the exhausted code is still live."""
    _seed_user_without_passkey("locked@example.com")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "locked@example.com", hdr)["code"]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        pk_client.post(
            "/auth/passkey/login/verify-code", json={"email": "locked@example.com", "code": wrong}, headers=hdr
        )

    assert (
        pk_client.post("/auth/passkey/login/begin", json={"email": "locked@example.com"}, headers=hdr).status_code
        == 429
    )
    assert (
        pk_client.post(
            "/auth/passkey/login/send-code",
            json={"email": "locked@example.com", "fallback": True},
            headers=hdr,
        ).status_code
        == 429
    )


def test_login_send_code_fallback_different_email_inside_cooldown_is_429(pk_client, mail):
    """Fallback send-code for a different email inside session cooldown returns 429."""
    hdr = _csrf(pk_client)
    _login_code(pk_client, mail, "first@example.com", hdr)
    other = pk_client.post(
        "/auth/passkey/login/send-code",
        json={"email": "second@example.com", "fallback": True},
        headers=hdr,
    )
    assert other.status_code == 429
    assert len(mail.sent) == 1


def test_login_code_uses_redis_atomic_guards(pk_client, mail, monkeypatch):
    """When Redis is available, replay, attempt, and cooldown guards use Redis."""

    class FakeRedis:
        def __init__(self) -> None:
            self.store: dict[str, tuple[str, int]] = {}

        def get(self, key: str):
            entry = self.store.get(key)
            return entry[0] if entry else None

        def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
            if nx and key in self.store:
                return False
            self.store[key] = (str(value), ex or 0)
            return True

        def incr(self, key: str) -> int:
            cur = int(self.store[key][0]) if key in self.store else 0
            nxt = cur + 1
            ttl = self.store[key][1] if key in self.store else 0
            self.store[key] = (str(nxt), ttl)
            return nxt

        def expire(self, key: str, ttl: int) -> bool:
            if key in self.store:
                self.store[key] = (self.store[key][0], ttl)
                return True
            return False

    fake = FakeRedis()
    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_redis", lambda: fake)

    _seed_user_without_passkey("redis@example.com")
    hdr = _csrf(pk_client)
    code = _login_code(pk_client, mail, "redis@example.com", hdr)["code"]

    with pk_client.session_transaction() as sess:
        snapshot = {k: sess[k] for k in list(sess.keys()) if k.startswith("pk_lc_")}

    payload = {"email": "redis@example.com", "code": code}
    assert pk_client.post("/auth/passkey/login/verify-code", json=payload, headers=hdr).status_code == 200
    used_keys = {k: ttl for k, (_, ttl) in fake.store.items() if k.startswith("auth:login_code:used:")}
    cooldown_keys = {k: ttl for k, (_, ttl) in fake.store.items() if k.startswith("auth:login_code:cooldown:")}
    assert len(used_keys) == 1 and next(iter(used_keys.values())) >= 60
    assert len(cooldown_keys) == 1 and next(iter(cooldown_keys.values())) == 60

    with pk_client.session_transaction() as sess:
        sess.pop("user", None)
        sess.update(snapshot)

    assert pk_client.post("/auth/passkey/login/verify-code", json=payload, headers=hdr).status_code == 400


def test_login_code_resend_invalidates_previous_code_even_on_cookie_replay(pk_client, mail):
    """Requesting a fresh login code immediately retires any earlier code —
    including if an attacker replays the pre-resend session cookie."""
    _seed_user_without_passkey("freshcode@example.com")
    hdr = _csrf(pk_client)
    code_a = _login_code(pk_client, mail, "freshcode@example.com", hdr)["code"]
    with pk_client.session_transaction() as sess:
        snapshot_a = {k: sess[k] for k in list(sess.keys()) if k.startswith("pk_lc_")}

    code_b = _login_code(pk_client, mail, "freshcode@example.com", hdr)["code"]
    assert code_a != code_b

    # Earlier code must fail even with the restored pre-resend session cookie.
    with pk_client.session_transaction() as sess:
        snapshot_b = {k: sess[k] for k in list(sess.keys()) if k.startswith("pk_lc_")}
        sess.update(snapshot_a)
    assert (
        pk_client.post(
            "/auth/passkey/login/verify-code",
            json={"email": "freshcode@example.com", "code": code_a},
            headers=hdr,
        ).status_code
        == 400
    )

    # Newest code still succeeds.
    with pk_client.session_transaction() as sess:
        sess.update(snapshot_b)
    assert (
        pk_client.post(
            "/auth/passkey/login/verify-code",
            json={"email": "freshcode@example.com", "code": code_b},
            headers=hdr,
        ).status_code
        == 200
    )


def test_login_code_concurrent_verify_allows_only_one_winner(passkey_app, mail):
    """Two concurrent verify-code requests for the same code must yield
    exactly one 200 success and one 400 rejection."""
    from concurrent.futures import ThreadPoolExecutor

    _seed_user_without_passkey("race@example.com")
    seed_client = passkey_app.test_client()
    hdr = _csrf(seed_client)
    code = _login_code(seed_client, mail, "race@example.com", hdr)["code"]
    with seed_client.session_transaction() as sess:
        snapshot = dict(sess)

    def attempt() -> int:
        c = passkey_app.test_client()
        with c.session_transaction() as s:
            s.update(snapshot)
        resp = c.post(
            "/auth/passkey/login/verify-code",
            json={"email": "race@example.com", "code": code},
            headers=hdr,
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(results) == [200, 400]


def test_login_code_endpoints_tolerate_malformed_json_types(pk_client, mail):
    """Non-dict JSON bodies or non-string fields return 400 cleanly (never 500)
    and do not crash after consuming a valid single-use code."""
    hdr = _csrf(pk_client)
    for url in ("/auth/passkey/login/begin", "/auth/passkey/login/send-code", "/auth/passkey/login/verify-code"):
        assert pk_client.post(url, json=["not", "a", "dict"], headers=hdr).status_code == 400
        assert pk_client.post(url, json={"email": 12345}, headers=hdr).status_code == 400

    code = _login_code(pk_client, mail, "typed@example.com", hdr)["code"]
    # Non-string name must not crash after consuming the code (falls back to email).
    resp = pk_client.post(
        "/auth/passkey/login/verify-code",
        json={"email": "typed@example.com", "code": code, "name": 12345, "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 200, resp.get_json()


def test_signup_code_remains_ten_minutes(pk_client, mail, monkeypatch):
    """Registration verification codes still expire after 10 minutes (not 1)."""
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr("ph_stocks_advisor.web.passkey._now_ts", lambda: clock["now"])

    hdr = _csrf(pk_client)
    code = _request_code(pk_client, mail, "signup10@example.com", hdr)
    assert "10 minutes" in mail.sent[-1][2]

    # After 2 minutes (past login TTL, well within signup TTL) -> still valid.
    clock["now"] += 120.0
    resp = pk_client.post(
        "/auth/passkey/register/begin",
        json={"email": "signup10@example.com", "name": "User", "accept_disclaimer": True, "code": code},
        headers=hdr,
    )
    assert resp.status_code == 200


def test_signup_and_login_codes_do_not_cross(pk_client, mail):
    """A sign-up verification code must not work as a sign-in code."""
    hdr = _csrf(pk_client)
    signup_code = _request_code(pk_client, mail, "new@example.com", hdr)
    resp = pk_client.post(
        "/auth/passkey/login/verify-code",
        json={"email": "new@example.com", "code": signup_code, "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 400


def test_login_send_failure_is_a_502_and_leaves_no_code_state(pk_client, monkeypatch):
    from ph_stocks_advisor.infra.email import EmailSendError

    class BrokenSender:
        def send(self, **_kw) -> None:
            raise EmailSendError("provider down")

    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_email_sender", lambda: BrokenSender())
    hdr = _csrf(pk_client)
    resp = pk_client.post("/auth/passkey/login/begin", json={"email": "nobody@example.com"}, headers=hdr)
    assert resp.status_code == 502
    assert "sign-in code" in resp.get_json()["error"]
    with pk_client.session_transaction() as sess:
        assert "pk_lc_codes" not in sess
        assert "pk_lc_sent_at" not in sess


def test_register_begin_new_email_with_code_returns_options(pk_client, mail):
    hdr = _csrf(pk_client)
    code = _request_code(pk_client, mail, "new@example.com", hdr)
    resp = pk_client.post(
        "/auth/passkey/register/begin",
        json={"email": "new@example.com", "name": "New User", "accept_disclaimer": True, "code": code},
        headers=hdr,
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert "challenge" in data
    assert data["user"]["id"]
    assert data["rp"]["id"] == "localhost"


def test_send_code_existing_email_is_generic(pk_client, mail):
    """The exists-check lives at send-code; probing costs an email + cooldown."""
    _seed_user_with_credential("taken@example.com")
    hdr = _csrf(pk_client)
    resp = pk_client.post(
        "/auth/passkey/register/send-code",
        json={"email": "taken@example.com", "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 400
    # The generic message must NOT reveal that the email is already registered.
    assert (
        resp.get_json()["error"]
        == "Couldn't set up a passkey for that email. If you already have an account, sign in instead."
    )
    assert mail.sent == []


def test_register_begin_without_code_is_uniform(pk_client, mail):
    """No valid code → the same error whether or not the email is registered,
    so ``register/begin`` itself leaks nothing."""
    _seed_user_with_credential("taken@example.com")
    hdr = _csrf(pk_client)
    responses = []
    for email in ("taken@example.com", "ghost@example.com"):
        resp = pk_client.post(
            "/auth/passkey/register/begin",
            json={"email": email, "name": "X", "accept_disclaimer": True, "code": "123456"},
            headers=hdr,
        )
        responses.append((resp.status_code, resp.get_json()["error"]))
    expected = (400, "That verification code is incorrect or has expired. Request a new one.")
    assert responses[0] == responses[1] == expected


def test_manage_endpoints_require_auth(pk_client):
    assert pk_client.get("/auth/passkey/list").status_code == 401
    hdr = _csrf(pk_client)
    assert pk_client.post("/auth/passkey/delete", json={"credential_id": "x"}, headers=hdr).status_code == 401


def test_csrf_failure_on_json_request_returns_actionable_json(pk_client):
    # A fetch/JSON POST without a valid CSRF token (e.g. a dropped session
    # cookie) must get a JSON error the UI can show — not an HTML 403 that
    # the front-end misreports as a generic "couldn't send" failure.
    resp = pk_client.post(
        "/auth/passkey/register/send-code",
        json={"email": "new@example.com", "accept_disclaimer": True},
    )
    assert resp.status_code == 403
    assert resp.is_json
    assert "session expired" in resp.get_json()["error"].lower()


@pytest.mark.parametrize(
    "bad_email",
    ["", "nope", "a@b", "a b@c.com", "@example.com", "x@", "x@y.", "two@@at.com"],
)
def test_register_and_login_reject_malformed_email(pk_client, bad_email):
    hdr = _csrf(pk_client)
    for url in ("/auth/passkey/register/begin", "/auth/passkey/register/send-code"):
        reg = pk_client.post(url, json={"email": bad_email, "name": "X", "accept_disclaimer": True}, headers=hdr)
        assert reg.status_code == 400, url
        assert reg.get_json()["error"] == "Enter a valid email address."

    login = pk_client.post("/auth/passkey/login/begin", json={"email": bad_email}, headers=hdr)
    assert login.status_code == 400
    assert login.get_json()["error"] == "Enter a valid email address."


def test_valid_email_forms_are_accepted(pk_client, mail):
    hdr = _csrf(pk_client)
    for ok in ["a@b.co", "first.last@sub.example.com", "user+tag@example.io"]:
        code = _request_code(pk_client, mail, ok, hdr)
        reg = pk_client.post(
            "/auth/passkey/register/begin",
            json={"email": ok, "name": "X", "accept_disclaimer": True, "code": code},
            headers=hdr,
        )
        assert reg.status_code == 200, ok


# ---------------------------------------------------------------------------
# Sign-up consent — the disclaimer must be accepted to create an account
# ---------------------------------------------------------------------------


def test_registration_requires_disclaimer_consent(pk_client):
    """The checkbox in the UI is convenience; the server is the real gate."""
    hdr = _csrf(pk_client)
    resp = pk_client.post(
        "/auth/passkey/register/begin",
        json={"email": "newuser@example.com", "name": "New User"},  # no consent
        headers=hdr,
    )
    assert resp.status_code == 400
    assert "accept" in resp.get_json()["error"].lower()


@pytest.mark.parametrize("value", [False, "true", 1, None, "yes"])
def test_consent_must_be_boolean_true(pk_client, value):
    """Only an explicit boolean True counts — no truthy coercion."""
    hdr = _csrf(pk_client)
    resp = pk_client.post(
        "/auth/passkey/register/begin",
        json={"email": "newuser@example.com", "name": "N", "accept_disclaimer": value},
        headers=hdr,
    )
    assert resp.status_code == 400


def test_adding_a_device_to_an_existing_account_needs_no_consent(pk_client):
    """An authenticated user adding a second passkey already accepted the
    terms at sign-up — don't re-gate them."""
    _seed_user_with_credential("member@example.com", oid="passkey:member")
    with pk_client.session_transaction() as sess:
        sess["user"] = {
            "name": "Member",
            "email": "member@example.com",
            "oid": "passkey:member",
            "provider": "passkey",
            "user_type": 0,
        }
    resp = pk_client.post("/auth/passkey/register/begin", json={}, headers=_csrf(pk_client))
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Email verification — the code emailed at sign-up
# ---------------------------------------------------------------------------


def test_send_code_requires_consent(pk_client, mail):
    hdr = _csrf(pk_client)
    resp = pk_client.post("/auth/passkey/register/send-code", json={"email": "new@example.com"}, headers=hdr)
    assert resp.status_code == 400
    assert "accept" in resp.get_json()["error"].lower()
    assert mail.sent == []


def test_code_is_bound_to_the_email_it_was_sent_to(pk_client, mail):
    hdr = _csrf(pk_client)
    code = _request_code(pk_client, mail, "alice@example.com", hdr)
    resp = pk_client.post(
        "/auth/passkey/register/begin",
        json={"email": "mallory@example.com", "name": "M", "accept_disclaimer": True, "code": code},
        headers=hdr,
    )
    assert resp.status_code == 400


def test_wrong_code_burns_attempts_until_lockout(pk_client, mail):
    hdr = _csrf(pk_client)
    code = _request_code(pk_client, mail, "new@example.com", hdr)
    wrong = "000000" if code != "000000" else "111111"
    payload = {"email": "new@example.com", "name": "N", "accept_disclaimer": True}

    for _ in range(5):
        resp = pk_client.post("/auth/passkey/register/begin", json={**payload, "code": wrong}, headers=hdr)
        assert resp.status_code == 400
    # Attempts exhausted — even the REAL code is now refused.
    resp = pk_client.post("/auth/passkey/register/begin", json={**payload, "code": code}, headers=hdr)
    assert resp.status_code == 400


def test_expired_code_is_rejected(pk_client, mail):
    hdr = _csrf(pk_client)
    code = _request_code(pk_client, mail, "new@example.com", hdr)
    with pk_client.session_transaction() as sess:
        sess["pk_vc_codes"] = [{**c, "e": 1.0} for c in sess["pk_vc_codes"]]  # long past
    resp = pk_client.post(
        "/auth/passkey/register/begin",
        json={"email": "new@example.com", "name": "N", "accept_disclaimer": True, "code": code},
        headers=hdr,
    )
    assert resp.status_code == 400


def test_resend_keeps_the_previous_code_valid(pk_client, mail):
    """A resend must not retire the code already in the user's inbox — the
    emails look identical and the newest may not have arrived yet, so the
    user may well type the older one. The newest two codes both work."""
    hdr = _csrf(pk_client)
    code_a = _request_code(pk_client, mail, "new@example.com", hdr)
    code_b = _request_code(pk_client, mail, "new@example.com", hdr)
    assert code_a != code_b
    payload = {"email": "new@example.com", "name": "N", "accept_disclaimer": True}
    assert (
        pk_client.post("/auth/passkey/register/begin", json={**payload, "code": code_a}, headers=hdr).status_code == 200
    )
    assert (
        pk_client.post("/auth/passkey/register/begin", json={**payload, "code": code_b}, headers=hdr).status_code == 200
    )


def test_only_the_newest_two_codes_survive(pk_client, mail):
    hdr = _csrf(pk_client)
    code_a = _request_code(pk_client, mail, "new@example.com", hdr)
    _request_code(pk_client, mail, "new@example.com", hdr)
    code_c = _request_code(pk_client, mail, "new@example.com", hdr)
    payload = {"email": "new@example.com", "name": "N", "accept_disclaimer": True}
    resp = pk_client.post("/auth/passkey/register/begin", json={**payload, "code": code_a}, headers=hdr)
    assert resp.status_code == 400  # pushed out by the two later sends
    assert (
        pk_client.post("/auth/passkey/register/begin", json={**payload, "code": code_c}, headers=hdr).status_code == 200
    )


def test_a_different_email_starts_the_code_state_fresh(pk_client, mail):
    hdr = _csrf(pk_client)
    code_a = _request_code(pk_client, mail, "first@example.com", hdr)
    _request_code(pk_client, mail, "second@example.com", hdr)
    resp = pk_client.post(
        "/auth/passkey/register/begin",
        json={"email": "first@example.com", "name": "N", "accept_disclaimer": True, "code": code_a},
        headers=hdr,
    )
    assert resp.status_code == 400


def test_code_survives_a_retried_ceremony(pk_client, mail):
    """A dismissed passkey prompt re-runs register/begin — the same code must
    still work (it is retired only when registration completes)."""
    hdr = _csrf(pk_client)
    code = _request_code(pk_client, mail, "new@example.com", hdr)
    payload = {"email": "new@example.com", "name": "N", "accept_disclaimer": True, "code": code}
    assert pk_client.post("/auth/passkey/register/begin", json=payload, headers=hdr).status_code == 200
    assert pk_client.post("/auth/passkey/register/begin", json=payload, headers=hdr).status_code == 200


def test_resend_is_throttled(pk_client, mail):
    hdr = _csrf(pk_client)
    _request_code(pk_client, mail, "new@example.com", hdr)  # clears + sets cooldown
    resp = pk_client.post(
        "/auth/passkey/register/send-code",
        json={"email": "new@example.com", "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 429
    assert len(mail.sent) == 1


def test_send_failure_is_a_502_and_leaves_no_code_state(pk_client, monkeypatch):
    from ph_stocks_advisor.infra.email import EmailSendError

    class BrokenSender:
        def send(self, **_kw) -> None:
            raise EmailSendError("provider down")

    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_email_sender", lambda: BrokenSender())
    hdr = _csrf(pk_client)
    resp = pk_client.post(
        "/auth/passkey/register/send-code",
        json={"email": "new@example.com", "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 502
    with pk_client.session_transaction() as sess:
        assert "pk_vc_codes" not in sess
        assert "pk_vc_sent_at" not in sess  # a failed send must not start the cooldown


def test_unexpected_send_error_is_also_a_502_not_a_500(pk_client, monkeypatch):
    """Any exception in the mail path — not just EmailSendError — must come
    back as the same actionable 502, never an unhandled 500."""

    class BuggySender:
        def send(self, **_kw) -> None:
            raise TypeError("unexpected bug")

    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_email_sender", lambda: BuggySender())
    hdr = _csrf(pk_client)
    resp = pk_client.post(
        "/auth/passkey/register/send-code",
        json={"email": "new@example.com", "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 502
    assert "verification code" in resp.get_json()["error"]
    with pk_client.session_transaction() as sess:
        assert "pk_vc_codes" not in sess


def test_quota_exhausted_send_is_a_503_with_actionable_message(pk_client, monkeypatch):
    """When the mail provider is out of credit, a retry can't help — the user
    gets a distinct, actionable message (not the generic "try again")."""
    from ph_stocks_advisor.infra.email import EmailSendError

    class QuotaSender:
        def send(self, **_kw) -> None:
            raise EmailSendError(
                "ZeptoMail rejected the send (429) from='x@y.com': Credit exhausted",
                status_code=429,
                provider_body='{"error":{"code":"TM_5001","details":[{"code":"LE_102","message":"Credit exhausted"}]}}',
            )

    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_email_sender", lambda: QuotaSender())
    hdr = _csrf(pk_client)
    resp = pk_client.post(
        "/auth/passkey/register/send-code",
        json={"email": "new@example.com", "accept_disclaimer": True},
        headers=hdr,
    )
    assert resp.status_code == 503
    assert "administrator" in resp.get_json()["error"].lower()
    with pk_client.session_transaction() as sess:
        assert "pk_vc_codes" not in sess
        assert "pk_vc_sent_at" not in sess


def test_login_page_renders_code_ui_elements(pk_client):
    """The login page includes the code input, countdown timer, screen-reader
    milestone status region, resend link, and button loading spinner."""
    html = pk_client.get("/auth/login").get_data(as_text=True)
    assert 'id="pk-code"' in html
    assert 'id="pk-code-timer"' in html
    assert 'id="pk-code-status"' in html
    assert 'id="pk-resend"' in html
    assert 'class="loading-spinner pk-btn-spinner"' in html


def test_login_page_shows_the_full_disclaimer_and_consent_box(pk_client):
    """The full terms must be present on the sign-up page itself — not just a
    link — and the acceptance checkbox must exist."""
    html = pk_client.get("/auth/login").get_data(as_text=True)
    assert 'id="pk-accept"' in html
    body = " ".join(html.lower().split())
    for phrase in ("not financial advice", "at your own risk", "past performance", "as is"):
        assert phrase in body, f"login page is missing disclaimer text: {phrase!r}"


def test_signup_code_cooldown_applies_across_sessions(passkey_app, mail):
    """A fresh session must not be able to mail-bomb an address with sign-up codes."""
    payload = {"email": "new@example.com", "accept_disclaimer": True}
    statuses = []
    for _ in range(2):
        client = passkey_app.test_client()
        statuses.append(client.post("/auth/passkey/register/send-code", json=payload, headers=_csrf(client)))
    assert [r.status_code for r in statuses] == [200, 429]
    assert len(mail.sent) == 1


def test_simultaneous_login_code_requests_send_one_email(passkey_app, monkeypatch):
    """The cooldown is reserved before the (slow) send, not recorded after it."""
    responses = []

    class ReentrantSender:
        sent = 0

        def send(self, **_kwargs) -> None:
            ReentrantSender.sent += 1
            if ReentrantSender.sent == 1:  # a second request arrives while the first is sending
                responses.append(request_code())

    monkeypatch.setattr("ph_stocks_advisor.web.passkey.get_email_sender", ReentrantSender)

    def request_code():
        client = passkey_app.test_client()
        return client.post("/auth/passkey/login/send-code", json={"email": "race@example.com"}, headers=_csrf(client))

    responses.append(request_code())
    assert [r.status_code for r in responses] == [429, 200]
    assert ReentrantSender.sent == 1


@pytest.mark.parametrize("path", ["login/send-code", "register/send-code"])
def test_failed_send_does_not_start_the_cooldown(passkey_app, mail, monkeypatch, path):
    from ph_stocks_advisor.infra.email import EmailSendError

    payload = {"email": "retry@example.com", "accept_disclaimer": True}
    client = passkey_app.test_client()
    with monkeypatch.context() as broken:
        failing = type("Failing", (), {"send": lambda self, **_k: (_ for _ in ()).throw(EmailSendError("down"))})
        broken.setattr("ph_stocks_advisor.web.passkey.get_email_sender", failing)
        assert client.post(f"/auth/passkey/{path}", json=payload, headers=_csrf(client)).status_code == 502
    assert client.post(f"/auth/passkey/{path}", json=payload, headers=_csrf(client)).status_code == 200


def test_signup_code_cannot_be_brute_forced_by_replaying_the_cookie(pk_client, mail):
    hdr = _csrf(pk_client)
    code = _request_code(pk_client, mail, "replay@example.com", hdr)
    with pk_client.session_transaction() as sess:
        snapshot = dict(sess)
    wrong = "000000" if code != "000000" else "111111"
    payload = {"email": "replay@example.com", "accept_disclaimer": True}
    for _ in range(5):
        pk_client.post("/auth/passkey/register/begin", json={**payload, "code": wrong}, headers=hdr)
        with pk_client.session_transaction() as sess:
            sess.clear()
            sess.update(snapshot)  # attacker rewinds the session's attempt counter
    resp = pk_client.post("/auth/passkey/register/begin", json={**payload, "code": code}, headers=hdr)
    assert resp.status_code == 400


def test_login_finds_accounts_whose_email_was_stored_with_capitals(pk_client):
    """Google/Entra keep the address as typed; the form lower-cases it."""
    _seed_user_with_credential("Mixed.Case@Example.com")
    resp = pk_client.post(
        "/auth/passkey/login/begin", json={"email": "mixed.case@example.com"}, headers=_csrf(pk_client)
    )
    assert resp.status_code == 200
    assert "challenge" in resp.get_json()


@pytest.mark.parametrize("flow", ["login", "signup"])
def test_parallel_guesses_cannot_exceed_the_attempt_limit(pk_client, mail, monkeypatch, flow):
    """Requests arriving together all read "0 attempts so far"; the limit must still hold."""
    from ph_stocks_advisor.web import passkey

    hdr = _csrf(pk_client)
    email = f"{flow}@example.com"
    if flow == "login":
        _seed_user_without_passkey(email)
        code = _login_code(pk_client, mail, email, hdr)["code"]
        url, extra = "/auth/passkey/login/verify-code", {}
    else:
        code = _request_code(pk_client, mail, email, hdr)
        url, extra = "/auth/passkey/register/begin", {"accept_disclaimer": True}
    monkeypatch.setattr(passkey, "_get_login_code_attempts", lambda _token: 0)
    with pk_client.session_transaction() as sess:
        snapshot = dict(sess)
    wrong = "000000" if code != "000000" else "111111"
    for guess in [wrong] * 5 + [code]:
        with pk_client.session_transaction() as sess:
            sess.clear()
            sess.update(snapshot)
        resp = pk_client.post(url, json={"email": email, "code": guess, **extra}, headers=hdr)
        assert resp.status_code == 400


def test_correct_signup_code_does_not_use_up_attempts(pk_client, mail):
    """A dismissed passkey prompt re-runs ``register/begin`` with the same code."""
    hdr = _csrf(pk_client)
    payload = {"email": "retry@example.com", "accept_disclaimer": True}
    payload["code"] = _request_code(pk_client, mail, "retry@example.com", hdr)
    for _ in range(7):
        assert pk_client.post("/auth/passkey/register/begin", json=payload, headers=hdr).status_code == 200


def test_stale_passkey_prompt_cannot_create_a_second_account(pk_client, mail, monkeypatch):
    from types import SimpleNamespace

    from ph_stocks_advisor.infra.config import get_repository
    from ph_stocks_advisor.web import passkey

    hdr = _csrf(pk_client)
    email = "twice@example.com"
    code = _request_code(pk_client, mail, email, hdr)
    payload = {"email": email, "accept_disclaimer": True, "code": code}
    assert pk_client.post("/auth/passkey/register/begin", json=payload, headers=hdr).status_code == 200
    _seed_user_without_passkey(email, oid="email:other-device")
    monkeypatch.setattr(
        passkey,
        "verify_registration_response",
        lambda **_k: SimpleNamespace(credential_id=b"c", credential_public_key=b"k", sign_count=0, aaguid=""),
    )
    resp = pk_client.post("/auth/passkey/register/complete", json={}, headers=hdr)
    assert resp.status_code == 409
    user = get_repository().get_user_by_email(email)
    assert user is not None
    assert user.oid == "email:other-device"
    assert get_repository().list_webauthn_credentials("email:other-device") == []
