"""
Passkey (WebAuthn / FIDO2) sign-in blueprint.

Model: **passkey-first, open self-signup, email-first login.** Google/MS
OAuth remains available (via ``auth.py``) as an account-recovery fallback.

Ceremonies use py_webauthn. Registration/authentication challenges are held
in the Flask session between the two round-trips. Verification is always done
against the *configured* origin/RP ID (``settings.webauthn_*``), never values
inferred from the request — safe behind the cloudflared tunnel.

Emailed one-time code: when the typed email has no passkey (an OAuth-only
account, an account whose passkeys were removed, or no account at all),
``login/begin`` emails a 6-digit code instead of starting a WebAuthn
ceremony. When an account DOES have a passkey registered on the server but
the passkey cannot be found or completed on the current device, the client
falls back to ``login/send-code`` to email a 6-digit code. Login codes expire
after 1 minute (60 seconds), only the newest login code stays active, and
each code is single-use (consumed atomically server-side and cleared from the
session so it cannot be replayed or reused).

Enumeration trade-off (deliberate, product decision): because ``login/begin``
and ``login/send-code`` answer differently for "has a passkey" vs "gets a
code" (and flag ``new_account`` so the UI can collect consent), they reveal
whether an email is registered and whether it has a passkey. Probing for a
code-path email costs a real email send and is throttled both per session and
per email address by the 60-second cooldown.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, Response, jsonify, request, session
from flask.typing import ResponseReturnValue
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from ph_stocks_advisor.infra.config import get_email_sender, get_redis, get_repository, get_settings
from ph_stocks_advisor.infra.email import (
    EmailSendError,
    build_login_code_email,
    build_verification_email,
    email_failure_is_quota,
)
from ph_stocks_advisor.infra.repository import (
    CredentialStore,
    UserRecord,
    UserStore,
    WebAuthnCredentialRecord,
)
from ph_stocks_advisor.web.auth import _safe_redirect_url
from ph_stocks_advisor.web.session_guard import (
    SESSION_TOKEN_KEY,
    begin_authenticated_session,
    is_session_active,
)

logger = logging.getLogger(__name__)

passkey_bp = Blueprint("passkey", __name__, url_prefix="/auth/passkey")

# One generic message for every failure — never reveal *why* (anti-enumeration).
_GENERIC_LOGIN_ERR = "Couldn't sign you in with a passkey. Check the email and try again."
_GENERIC_REG_ERR = "Couldn't set up a passkey for that email. If you already have an account, sign in instead."
# Version of the terms a user accepts at sign-up — keep in step with
# ``web.app._DISCLAIMER_UPDATED`` whenever the disclaimer text changes.
_DISCLAIMER_VERSION = "2026-07-26"

_INVALID_EMAIL_ERR = "Enter a valid email address."
_NO_CONSENT_ERR = "You must read and accept the Disclaimer & Terms of Use to create an account."

# Email verification: a 6-digit code emailed at sign-up, required before the
# WebAuthn ceremony may start. One message for missing/wrong/expired/exhausted
# so ``register/begin`` stays uniform whether or not the email is registered
# (the exists-check lives in ``send-code``, where probing costs a real email
# send and is throttled by the cooldown).
_BAD_CODE_ERR = "That verification code is incorrect or has expired. Request a new one."
_BAD_LOGIN_CODE_ERR = "That sign-in code is incorrect, expired, or has already been used. Request a new one."
_EXPIRED_LOGIN_CODE_ERR = "That sign-in code has expired. Request a new one."
_CODE_COOLDOWN_ERR = "A code was just sent. Wait a minute before requesting another."
_CODE_SEND_ERR = "Couldn't send the verification code right now. Try again in a moment."
# The provider ran out of send credit/quota — retrying won't help, so say so
# plainly and point at the operator instead of the user.
_CODE_UNAVAILABLE_ERR = (
    "Sign-up email is temporarily unavailable. Please try again later or contact the site administrator."
)
_LOGIN_CODE_UNAVAILABLE_ERR = (
    "Sign-in email is temporarily unavailable. Please try again later or contact the site administrator."
)
_LOGIN_CODE_SEND_ERR = "Couldn't send the sign-in code right now. Try again in a moment."
_SIGNUP_CODE_TTL_SECONDS = 10 * 60
_LOGIN_CODE_TTL_SECONDS = 60
_CODE_MAX_ATTEMPTS = 5
_CODE_RESEND_COOLDOWN_SECONDS = 60
# Sign-up keeps the newest 2 codes (10 min TTL) so a resend doesn't strand an
# older email while the user is reading the disclaimer. Login codes last 1
# minute and are strictly single-use: only the single newest code stays valid.
_SIGNUP_CODE_KEEP = 2
_LOGIN_CODE_KEEP = 1

# Server-side guards for emailed codes:
#  - Replay guard for single-use login codes (consumed token IDs)
#  - Atomic attempt counter per token ID, for login and sign-up codes (defeats
#    cookie-replay & race brute-force: each guess takes its slot *before* it
#    is compared, so parallel requests cannot share one)
#  - Per-email send cooldown, for login and sign-up codes (defeats
#    cross-session mail-bombing & quota DoS)
# All three use Redis when available and write through to lock-guarded
# in-process maps so a transient Redis blip cannot fail open on the same worker.
_USED_LOGIN_CODE_PREFIX = "auth:login_code:used:"
_LOGIN_CODE_ATTEMPTS_PREFIX = "auth:login_code:attempts:"
_LOGIN_CODE_STORE_LOCK = threading.Lock()
_USED_LOGIN_CODES: dict[str, float] = {}
_LOGIN_CODE_ATTEMPTS: dict[str, tuple[int, float]] = {}
_EMAIL_COOLDOWNS: dict[str, float] = {}

# Session-key prefixes for the two independent code flows, so a pending
# sign-up code and a pending sign-in code never overwrite each other.
_SIGNUP_CODE = "pk_vc"
_LOGIN_CODE = "pk_lc"

# Per-flow Redis key prefixes for the per-email send cooldown.
_EMAIL_COOLDOWN_PREFIXES = {
    _SIGNUP_CODE: "auth:signup_code:cooldown:",
    _LOGIN_CODE: "auth:login_code:cooldown:",
}

# This regex only rejects malformed input (local@domain.tld, no spaces, a dot
# in the domain); deliverability is proven by the verification code itself.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _json_body() -> dict[str, Any]:
    """Return the parsed JSON request body when it is a JSON object, else ``{}``."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _str_field(data: dict[str, Any], key: str) -> str:
    """Safely extract a stripped string field from *data* (non-strings → ``""``)."""
    val = data.get(key)
    return val.strip() if isinstance(val, str) else ""


def _valid_email(email: str) -> bool:
    return bool(email) and len(email) <= 254 and _EMAIL_RE.match(email) is not None


def _user_handle(oid: str) -> bytes:
    """Stable, opaque 16-byte WebAuthn user handle derived from the account oid."""
    return hashlib.sha256(f"wauh:{oid}".encode()).digest()[:16]


def _session_user() -> dict | None:
    """The genuinely authenticated user (ignores the auth-disabled dev user)."""
    user = session.get("user")
    if not user:
        return None
    if get_settings().auth_enabled and not is_session_active(user, session.get(SESSION_TOKEN_KEY)):
        session.pop("user", None)
        session.pop(SESSION_TOKEN_KEY, None)
        return None
    return user


def _complete_login(
    oid: str,
    name: str,
    email: str,
    provider: str = "passkey",
    *,
    email_verified: bool = False,
    tid: str | None = None,
) -> None:
    """Set the session user exactly like the OAuth flow, incl. DB user_type.

    *provider* records the effective auth provider for this session.
    *email_verified* must only be ``True`` when email ownership was actually
    verified (OTP signup/login, or returning ``passkey``/``email`` accounts),
    never when an Entra ID or unverified Google account signs in with an
    added passkey. *tid* restores the Microsoft Entra tenant identifier so
    passkey logins stay in the exact same ``oid:ms:<tid>:<oid>`` namespace.
    """
    repo: UserStore = get_repository()
    user_dict: dict[str, Any] = {
        "name": name,
        "email": email,
        "oid": oid,
        "provider": provider,
        "email_verified": email_verified,
        "user_type": 0,
    }
    clean_tid = (tid or "").strip()
    if clean_tid:
        user_dict["tid"] = clean_tid
    db_user = repo.get_user(oid)
    if db_user:
        user_dict["user_type"] = db_user.user_type
    if provider == "google":
        from ph_stocks_advisor.infra.user_keys import carry_over_saved_keys

        carry_over_saved_keys(get_repository(), user_dict)
    begin_authenticated_session(user_dict, rotate_csrf=False)
    logger.info("%s sign-in: %s", provider.capitalize(), email)


def _transports_from(raw_json: str) -> list[str]:
    try:
        return list(json.loads(raw_json).get("response", {}).get("transports", []) or [])
    except Exception:
        return []


def _login_transports(stored: list[str]) -> list[AuthenticatorTransport] | None:
    """Stored transports plus ``hybrid``, so a passkey held on another device
    can still be offered via the cross-device (QR/Bluetooth) sign-in flow."""
    names = list(dict.fromkeys([*(t for t in stored if t), "hybrid"]))
    out: list[AuthenticatorTransport] = []
    for name in names:
        try:
            out.append(AuthenticatorTransport(name))
        except ValueError:
            continue
    return out or None


# ---------------------------------------------------------------------------
# Emailed codes (sign-up verification and passkey-fallback sign-in)
# ---------------------------------------------------------------------------


def _code_hash(prefix: str, code: str, email: str) -> str:
    """HMAC the code (keyed by the app secret, bound to flow *prefix* and
    *email*) so the session never holds the plaintext code and codes from
    different flows have distinct cryptographic domains."""
    secret = get_settings().flask_secret_key.encode()
    return hmac.new(secret, f"vcode:{prefix}:{email}:{code}".encode(), hashlib.sha256).hexdigest()


def _now_ts() -> float:
    return datetime.now(tz=UTC).timestamp()


def _in_cooldown(prefix: str) -> bool:
    return _now_ts() - (session.get(f"{prefix}_sent_at") or 0) < _CODE_RESEND_COOLDOWN_SECONDS


def _cooldown_remaining(prefix: str) -> int:
    elapsed = _now_ts() - (session.get(f"{prefix}_sent_at") or 0)
    return max(1, math.ceil(_CODE_RESEND_COOLDOWN_SECONDS - elapsed))


def _email_digest(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


def _reset_login_code_guards() -> None:
    """Clear in-process login-code guard tables (used by test fixtures)."""
    with _LOGIN_CODE_STORE_LOCK:
        _USED_LOGIN_CODES.clear()
        _LOGIN_CODE_ATTEMPTS.clear()
        _EMAIL_COOLDOWNS.clear()


def _consume_login_code_token(token_id: str, expires_at: float) -> bool:
    """Atomically mark *token_id* as used so a login code can never be reused.

    Returns ``True`` if this call was the first to consume *token_id*, or
    ``False`` if it was already consumed (e.g. a concurrent verify race or a
    replayed signed session cookie within the 1-minute TTL window).
    """
    now = _now_ts()
    ttl = max(int(math.ceil(expires_at - now)) + 5, _LOGIN_CODE_TTL_SECONDS)
    local_exp = max(expires_at, now) + 5.0
    try:
        acquired = bool(get_redis().set(f"{_USED_LOGIN_CODE_PREFIX}{token_id}", "1", nx=True, ex=ttl))
        if acquired:
            with _LOGIN_CODE_STORE_LOCK:
                for k in [k for k, exp in _USED_LOGIN_CODES.items() if exp < now]:
                    _USED_LOGIN_CODES.pop(k, None)
                _USED_LOGIN_CODES[token_id] = local_exp
        return acquired
    except Exception:
        logger.warning("Redis unavailable for login-code replay guard; using in-process store.")
        with _LOGIN_CODE_STORE_LOCK:
            for k in [k for k, exp in _USED_LOGIN_CODES.items() if exp < now]:
                _USED_LOGIN_CODES.pop(k, None)
            if token_id in _USED_LOGIN_CODES:
                return False
            _USED_LOGIN_CODES[token_id] = local_exp
            return True


def _get_login_code_attempts(token_id: str) -> int:
    """Return the current server-side failed-attempt count for *token_id*."""
    now = _now_ts()
    with _LOGIN_CODE_STORE_LOCK:
        entry = _LOGIN_CODE_ATTEMPTS.get(token_id)
        local_count = entry[0] if entry and entry[1] >= now else 0
    try:
        raw = get_redis().get(f"{_LOGIN_CODE_ATTEMPTS_PREFIX}{token_id}")
        redis_count = int(raw) if raw is not None else 0  # type: ignore[arg-type]
        return max(redis_count, local_count)
    except Exception:
        return local_count


def _record_login_code_attempt(token_id: str, expires_at: float) -> int:
    """Atomically increment the server-side failed-attempt counter for *token_id*."""
    now = _now_ts()
    ttl = max(int(math.ceil(expires_at - now)) + 5, _LOGIN_CODE_TTL_SECONDS)
    local_exp = max(expires_at, now) + 5.0
    try:
        key = f"{_LOGIN_CODE_ATTEMPTS_PREFIX}{token_id}"
        r = get_redis()
        count = int(r.incr(key))  # type: ignore[arg-type]
        if count == 1:
            r.expire(key, ttl)
        with _LOGIN_CODE_STORE_LOCK:
            for k in [k for k, (_, exp) in _LOGIN_CODE_ATTEMPTS.items() if exp < now]:
                _LOGIN_CODE_ATTEMPTS.pop(k, None)
            prev = _LOGIN_CODE_ATTEMPTS.get(token_id)
            prev_n = prev[0] if prev and prev[1] >= now else 0
            count = max(count, prev_n + 1)
            _LOGIN_CODE_ATTEMPTS[token_id] = (count, local_exp)
        return count
    except Exception:
        logger.warning("Redis unavailable for login-code attempt counter; using in-process store.")
        with _LOGIN_CODE_STORE_LOCK:
            for k in [k for k, (_, exp) in _LOGIN_CODE_ATTEMPTS.items() if exp < now]:
                _LOGIN_CODE_ATTEMPTS.pop(k, None)
            prev = _LOGIN_CODE_ATTEMPTS.get(token_id)
            count = (prev[0] if prev else 0) + 1
            _LOGIN_CODE_ATTEMPTS[token_id] = (count, local_exp)
            return count


def _refund_login_code_attempt(token_id: str) -> None:
    """Give back the attempt taken for a guess that turned out to be correct."""
    with _LOGIN_CODE_STORE_LOCK:
        prev = _LOGIN_CODE_ATTEMPTS.get(token_id)
        if prev:
            _LOGIN_CODE_ATTEMPTS[token_id] = (max(0, prev[0] - 1), prev[1])
    try:
        get_redis().decr(f"{_LOGIN_CODE_ATTEMPTS_PREFIX}{token_id}")
    except Exception:
        logger.warning("Redis unavailable while refunding an email-code attempt.")


def _reserve_email_cooldown(prefix: str, email: str) -> int | None:
    """Atomically start the 60-second per-email send cooldown for flow *prefix*.

    Returns ``None`` when the caller may send, or the remaining seconds when a
    code was already sent (or is being sent) to *email* from any session.
    Reserving *before* the send closes the gap in which parallel requests all
    see "no cooldown" and each send an email; ``_release_email_cooldown``
    undoes the reservation when the send fails.
    """
    now = _now_ts()
    key = f"{_EMAIL_COOLDOWN_PREFIXES[prefix]}{_email_digest(email)}"
    until = now + _CODE_RESEND_COOLDOWN_SECONDS
    with _LOGIN_CODE_STORE_LOCK:
        for k in [k for k, exp in _EMAIL_COOLDOWNS.items() if exp <= now]:
            _EMAIL_COOLDOWNS.pop(k, None)
        local_until = _EMAIL_COOLDOWNS.get(key, 0.0)
        if local_until > now:
            return max(1, math.ceil(local_until - now))
        _EMAIL_COOLDOWNS[key] = until
    try:
        r = get_redis()
        if r.set(key, str(until), nx=True, ex=_CODE_RESEND_COOLDOWN_SECONDS):
            return None
        raw = r.get(key)
        other_until = float(raw) if raw is not None else now  # type: ignore[arg-type]
    except Exception:
        logger.warning("Redis unavailable for email-code cooldown; using in-process store.")
        return None
    with _LOGIN_CODE_STORE_LOCK:
        _EMAIL_COOLDOWNS[key] = other_until  # mirror the reservation another process made
    return max(1, math.ceil(other_until - now))


def _release_email_cooldown(prefix: str, email: str) -> None:
    """Undo a reservation made by :func:`_reserve_email_cooldown`."""
    key = f"{_EMAIL_COOLDOWN_PREFIXES[prefix]}{_email_digest(email)}"
    with _LOGIN_CODE_STORE_LOCK:
        _EMAIL_COOLDOWNS.pop(key, None)
    try:
        get_redis().delete(key)
    except Exception:
        logger.warning("Redis unavailable while releasing the email-code cooldown.")


def _active_login_code_window(email: str) -> tuple[int, float] | None:
    """Return ``(remaining_seconds, expires_at)`` when *email* already has an
    unexpired, unexhausted login code in the current session, else ``None``."""
    if session.get(f"{_LOGIN_CODE}_email") != email:
        return None
    if (session.get(f"{_LOGIN_CODE}_attempts") or 0) >= _CODE_MAX_ATTEMPTS:
        return None
    now = _now_ts()
    codes = session.get(f"{_LOGIN_CODE}_codes") or []
    live = [c for c in codes if now < c["e"]]
    if not live:
        return None
    for c in live:
        token_id = c.get("j") or c["h"]
        if _get_login_code_attempts(token_id) >= _CODE_MAX_ATTEMPTS:
            return None
    expires_at = max(float(c["e"]) for c in live)
    return max(1, math.ceil(expires_at - now)), expires_at


def _send_code(
    prefix: str,
    email: str,
    *,
    build: Callable[..., tuple[str, str]],
    send_err: str,
    unavailable_err: str,
    ttl_seconds: int = _SIGNUP_CODE_TTL_SECONDS,
    keep: int = _SIGNUP_CODE_KEEP,
) -> ResponseReturnValue | None:
    """Generate, email and store a fresh code under *prefix*.

    Returns ``None`` on success, or the error response to hand back. The
    caller holds the per-email cooldown reservation; it is released again on
    failure, and session state is only touched after a successful send, so a
    failed send neither leaves a code behind nor blocks a retry.
    """
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires_minutes = max(1, ttl_seconds // 60)
    try:
        subject, html = build(code=code, expires_minutes=expires_minutes)
        get_email_sender().send(to=email, subject=subject, html=html)
    except EmailSendError as exc:
        _release_email_cooldown(prefix, email)
        # Provider quota/credit exhausted retries can't fix this, so tell the
        # user plainly and log the real cause (not a generic "send failed").
        if email_failure_is_quota(exc):
            logger.error("Email code blocked — email provider quota/credit exhausted (to=%s): %s", email, exc)
            return jsonify({"error": unavailable_err}), 503
        logger.error("Failed to send email code to %s: %s", email, exc, exc_info=True)
        return jsonify({"error": send_err}), 502
    except Exception:
        _release_email_cooldown(prefix, email)
        # An unexpected bug in the mail path — never a raw 500 to the user, and
        # the traceback names the real fault in the log.
        logger.error("Unexpected error sending email code to %s", email, exc_info=True)
        return jsonify({"error": send_err}), 502

    # Keep earlier still-live codes for the same email when ``keep > 1`` (signup);
    # for login codes (``keep == 1``), invalidate any superseded live code so only
    # the freshly emailed passcode is valid. A different email always starts fresh.
    now = _now_ts()
    prev_codes = session.get(f"{prefix}_codes") or []
    if prefix == _LOGIN_CODE:
        for old in prev_codes:
            if now < old.get("e", 0):
                old_id = old.get("j") or old.get("h")
                if old_id:
                    _consume_login_code_token(old_id, float(old["e"]))
        codes = []
    else:
        codes = prev_codes if session.get(f"{prefix}_email") == email else []
        codes = [c for c in codes if now < c["e"]]
    codes.append({"h": _code_hash(prefix, code, email), "e": now + ttl_seconds, "j": secrets.token_hex(16)})
    session[f"{prefix}_codes"] = codes[-keep:]
    session[f"{prefix}_email"] = email
    session[f"{prefix}_attempts"] = 0
    session[f"{prefix}_sent_at"] = now
    return None


def _verify_code(prefix: str, email: str, code: str) -> bool:
    """Check *code* against the session state under *prefix*; wrong guesses
    burn an attempt (``_CODE_MAX_ATTEMPTS`` per issued batch)."""
    codes = session.get(f"{prefix}_codes") or []
    sent_email = session.get(f"{prefix}_email")
    attempts = session.get(f"{prefix}_attempts") or 0

    if not codes or sent_email != email:
        return False
    if attempts >= _CODE_MAX_ATTEMPTS:
        return False
    now = _now_ts()
    live = [c for c in codes if now < c["e"]]
    if not live:
        return False
    # The session lives in a client-side cookie, so replaying an old cookie
    # would reset the session counter; the server-side one cannot be rewound.
    token_id = live[-1].get("j") or live[-1]["h"]
    if _get_login_code_attempts(token_id) >= _CODE_MAX_ATTEMPTS:
        return False
    if _record_login_code_attempt(token_id, float(live[-1]["e"])) > _CODE_MAX_ATTEMPTS:
        return False
    if code:
        guess = _code_hash(prefix, code, email)
        # Compare against every live hash (no early exit) to keep timing flat.
        if sum(hmac.compare_digest(guess, c["h"]) for c in live) > 0:
            _refund_login_code_attempt(token_id)
            return True
    session[f"{prefix}_attempts"] = attempts + 1
    return False


def _verify_login_code(email: str, code: str) -> tuple[bool, str | None, bool]:
    """Verify and atomically consume a 1-minute single-use login code.

    Returns ``(ok, error_message, expired)``. Enforces both session and
    server-side atomic attempt limits (so signed-cookie replay or concurrent
    requests cannot brute-force past ``_CODE_MAX_ATTEMPTS``). On success the
    code token is consumed server-side and the session code state is cleared.
    """
    codes = session.get(f"{_LOGIN_CODE}_codes") or []
    sent_email = session.get(f"{_LOGIN_CODE}_email")
    attempts = session.get(f"{_LOGIN_CODE}_attempts") or 0

    if not codes or sent_email != email:
        return False, _BAD_LOGIN_CODE_ERR, False
    if attempts >= _CODE_MAX_ATTEMPTS:
        return False, _BAD_LOGIN_CODE_ERR, False
    now = _now_ts()
    live = [c for c in codes if now < c["e"]]
    if not live:
        return False, _EXPIRED_LOGIN_CODE_ERR, True

    # Enforce server-side attempt limit before comparing hashes (defeats
    # signed-cookie replay and concurrent verify races).
    primary = live[-1]
    primary_id = primary.get("j") or primary["h"]
    server_attempts = _get_login_code_attempts(primary_id)
    if server_attempts >= _CODE_MAX_ATTEMPTS:
        session[f"{_LOGIN_CODE}_attempts"] = max(attempts, server_attempts)
        return False, _BAD_LOGIN_CODE_ERR, False

    server_attempts = _record_login_code_attempt(primary_id, float(primary["e"]))
    if server_attempts > _CODE_MAX_ATTEMPTS:
        session[f"{_LOGIN_CODE}_attempts"] = max(attempts, server_attempts)
        return False, _BAD_LOGIN_CODE_ERR, False

    matched: dict | None = None
    if code:
        guess = _code_hash(_LOGIN_CODE, code, email)
        # Compare against every live hash (no early exit) to keep timing flat.
        for entry in live:
            if hmac.compare_digest(guess, entry["h"]):
                matched = entry

    if matched is None:
        session[f"{_LOGIN_CODE}_attempts"] = max(attempts + 1, server_attempts)
        if server_attempts >= _CODE_MAX_ATTEMPTS:
            _consume_login_code_token(primary_id, float(primary["e"]))
        return False, _BAD_LOGIN_CODE_ERR, False

    token_id = matched.get("j") or matched["h"]
    if not _consume_login_code_token(token_id, float(matched["e"])):
        _clear_code_state(_LOGIN_CODE)
        return False, _BAD_LOGIN_CODE_ERR, False

    _clear_code_state(_LOGIN_CODE)
    return True, None, False


def _clear_code_state(prefix: str) -> None:
    for suffix in ("codes", "email", "attempts", "sent_at"):
        session.pop(f"{prefix}_{suffix}", None)


def _verify_signup_code(email: str, code: str) -> bool:
    """Check *code* against the session state; wrong guesses burn an attempt.

    Deliberately NOT single-use: a dismissed/timed-out passkey prompt makes the
    browser re-run ``register/begin``, and forcing a fresh code there would
    punish the common retry. The newest ``_SIGNUP_CODE_KEEP`` codes are all
    accepted (each within its own TTL) so a resend doesn't strand the email
    the user is reading. The state is session-bound and short-lived; it is
    cleared when registration actually completes (``register/complete``).
    """
    return _verify_code(_SIGNUP_CODE, email, code)


def _clear_signup_code_state() -> None:
    _clear_code_state(_SIGNUP_CODE)


@passkey_bp.route("/register/send-code", methods=["POST"])
def register_send_code() -> ResponseReturnValue:
    """Email a verification code for a new-account registration.

    Runs the same gates as ``register/begin`` (valid email, consent, email not
    already registered) so a user can't pass this step and then trip over
    those errors after typing the code.
    """
    settings = get_settings()
    if not settings.passkey_enabled:
        return jsonify({"error": "Passkeys are not enabled."}), 404
    data = _json_body()
    email = _str_field(data, "email").lower()
    if not _valid_email(email):
        return jsonify({"error": _INVALID_EMAIL_ERR}), 400
    if data.get("accept_disclaimer") is not True:
        return jsonify({"error": _NO_CONSENT_ERR}), 400
    if get_repository().get_user_by_email(email) is not None:
        return jsonify({"error": _GENERIC_REG_ERR}), 400

    if _in_cooldown(_SIGNUP_CODE):
        return jsonify({"error": _CODE_COOLDOWN_ERR}), 429
    if _reserve_email_cooldown(_SIGNUP_CODE, email) is not None:
        return jsonify({"error": _CODE_COOLDOWN_ERR}), 429

    err = _send_code(
        _SIGNUP_CODE,
        email,
        build=build_verification_email,
        send_err=_CODE_SEND_ERR,
        unavailable_err=_CODE_UNAVAILABLE_ERR,
        ttl_seconds=_SIGNUP_CODE_TTL_SECONDS,
        keep=_SIGNUP_CODE_KEEP,
    )
    return err or jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Registration (self-signup, or add-a-device when already signed in)
# ---------------------------------------------------------------------------


@passkey_bp.route("/register/begin", methods=["POST"])
def register_begin() -> ResponseReturnValue:
    settings = get_settings()
    if not settings.passkey_enabled:
        return jsonify({"error": "Passkeys are not enabled."}), 404
    repo = get_repository()
    current = _session_user()
    data = _json_body()

    if current:
        # Authenticated → adding another passkey to the existing account.
        oid, name, email, is_new = current["oid"], current["name"], current["email"], False
        existing = repo.list_webauthn_credentials(oid)
    else:
        email = _str_field(data, "email").lower()
        name = _str_field(data, "name")[:200] or email
        if not _valid_email(email):
            return jsonify({"error": _INVALID_EMAIL_ERR}), 400
        # Creating a NEW account requires accepting the disclaimer. Enforced
        # here, server-side: the checkbox in the UI is convenience only and
        # must never be the sole gate.
        if data.get("accept_disclaimer") is not True:
            return jsonify({"error": _NO_CONSENT_ERR}), 400
        # The emailed code proves the address is real and reachable. Checked
        # BEFORE the exists-check so this endpoint answers uniformly whether
        # or not the email is registered (enumeration lives only behind
        # send-code, where probing costs an actual email + cooldown).
        if not _verify_signup_code(email, _str_field(data, "code")):
            return jsonify({"error": _BAD_CODE_ERR}), 400
        # Existing account: don't let an anonymous caller attach a passkey
        # (account-takeover guard). Generic message — no "email taken" leak.
        if repo.get_user_by_email(email) is not None:
            return jsonify({"error": _GENERIC_REG_ERR}), 400
        oid, is_new, existing = f"passkey:{uuid.uuid4().hex}", True, []

    options = generate_registration_options(
        rp_id=settings.webauthn_rp_id,
        rp_name=settings.webauthn_rp_name,
        user_id=_user_handle(oid),
        user_name=email,
        user_display_name=name,
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id)) for c in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(
            # PREFERRED makes this a discoverable passkey, so it syncs across
            # the user's devices (iCloud Keychain / Google Password Manager)
            # and can be used to sign in from another device. DISCOURAGED
            # would bind it to one authenticator and block cross-device login.
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
    )
    session["pk_reg_chal"] = bytes_to_base64url(options.challenge)
    session["pk_reg_oid"] = oid
    session["pk_reg_new"] = is_new
    session["pk_reg_name"] = name
    session["pk_reg_email"] = email
    session["pk_reg_consent"] = is_new  # only new accounts gave consent just now
    return Response(options_to_json(options), mimetype="application/json")


@passkey_bp.route("/register/complete", methods=["POST"])
def register_complete() -> ResponseReturnValue:
    settings = get_settings()
    if not settings.passkey_enabled:
        return jsonify({"error": "Passkeys are not enabled."}), 404
    repo = get_repository()

    chal = session.pop("pk_reg_chal", None)
    oid = session.pop("pk_reg_oid", None)
    is_new = session.pop("pk_reg_new", False)
    name = session.pop("pk_reg_name", "")
    email = session.pop("pk_reg_email", "")
    consented = session.pop("pk_reg_consent", False)
    if not chal or not oid:
        return jsonify({"error": _GENERIC_REG_ERR}), 400

    raw = request.get_data(as_text=True)
    try:
        verification = verify_registration_response(
            credential=raw,
            expected_challenge=base64url_to_bytes(chal),
            expected_rp_id=settings.webauthn_rp_id,
            expected_origin=settings.webauthn_origin,
            require_user_verification=False,
        )
    except Exception:
        logger.warning("Passkey registration verification failed", exc_info=True)
        return jsonify({"error": _GENERIC_REG_ERR}), 400

    if is_new:
        # The email was proven reachable at register/begin — retire the code.
        _clear_signup_code_state()
        # The prompt can stay open for minutes; the same person may have signed
        # up on another device meanwhile. A second account would hide the first.
        if repo.get_user_by_email(email) is not None:
            return jsonify({"error": _GENERIC_REG_ERR}), 409
        # Persist proof of consent: which version of the terms, and when.
        repo.save_user(
            UserRecord(
                oid=oid,
                name=name,
                email=email,
                provider="passkey",
                disclaimer_version=_DISCLAIMER_VERSION if consented else None,
                disclaimer_accepted_at=datetime.now(tz=UTC) if consented else None,
            )
        )

    repo.add_webauthn_credential(
        WebAuthnCredentialRecord(
            credential_id=bytes_to_base64url(verification.credential_id),
            user_oid=oid,
            public_key=bytes_to_base64url(verification.credential_public_key),
            sign_count=verification.sign_count,
            transports=_transports_from(raw),
            aaguid=str(verification.aaguid) if verification.aaguid else None,
            nickname=(request.args.get("nickname") or "Passkey"),
        )
    )

    # New signup (email verified via signup code) logs the user in;
    # add-a-device keeps the existing session and never promotes an
    # unverified OAuth account if the user signed out mid-ceremony.
    if not _session_user():
        if is_new:
            _complete_login(oid, name, email, provider="passkey", email_verified=True)
        else:
            session.pop("next_url", None)
            return jsonify({"ok": True, "redirect": "/auth/login"})
    return jsonify({"ok": True, "redirect": _safe_redirect_url(session.pop("next_url", None))})


# ---------------------------------------------------------------------------
# Authentication (email-first)
# ---------------------------------------------------------------------------


def _passkeys_for(email: str) -> tuple[UserRecord | None, list[WebAuthnCredentialRecord]]:
    users: UserStore = get_repository()
    creds: CredentialStore = get_repository()
    user = users.get_user_by_email(email)
    return user, (creds.list_webauthn_credentials(user.oid) if user else [])


def _issue_login_code_response(
    email: str,
    user: UserRecord | None,
    *,
    allow_reuse: bool,
    include_ok: bool = False,
) -> ResponseReturnValue:
    """Issue a 1-minute single-use login code (or reuse a still-live one in
    the same session when *allow_reuse* is True), enforcing both per-session
    and server-side per-email 60-second cooldowns."""
    session.pop("pk_auth_chal", None)

    body: dict[str, Any] = {"otp": True, "email": email, "new_account": user is None}
    if include_ok:
        body["ok"] = True

    session_cooling = _in_cooldown(_LOGIN_CODE)
    retry_after = _cooldown_remaining(_LOGIN_CODE) if session_cooling else _reserve_email_cooldown(_LOGIN_CODE, email)
    if retry_after is not None:
        if allow_reuse:
            window = _active_login_code_window(email)
            if window is not None:
                expires_in, expires_at = window
                return jsonify({**body, "sent": False, "expires_in": expires_in, "expires_at": expires_at})
        return jsonify({"error": _CODE_COOLDOWN_ERR, "retry_after": retry_after}), 429

    err = _send_code(
        _LOGIN_CODE,
        email,
        build=build_login_code_email,
        send_err=_LOGIN_CODE_SEND_ERR,
        unavailable_err=_LOGIN_CODE_UNAVAILABLE_ERR,
        ttl_seconds=_LOGIN_CODE_TTL_SECONDS,
        keep=_LOGIN_CODE_KEEP,
    )
    if err is not None:
        return err
    expires_at = float(session[f"{_LOGIN_CODE}_codes"][-1]["e"])
    return jsonify({**body, "sent": True, "expires_in": _LOGIN_CODE_TTL_SECONDS, "expires_at": expires_at})


@passkey_bp.route("/login/begin", methods=["POST"])
def login_begin() -> ResponseReturnValue:
    """Start sign-in for the typed email.

    Has a passkey → WebAuthn authentication options (if the passkey isn't
    found on the current device, the client falls back to ``login/send-code``).
    No passkey / no account → email a 1-minute single-use code and answer
    ``{"otp": true, "new_account": bool, "sent": bool, "expires_in": int,
    "expires_at": float}`` so the UI switches to the code field (and, for a
    new account, the name + consent fields).
    """
    settings = get_settings()
    if not settings.passkey_enabled:
        return jsonify({"error": "Passkeys are not enabled."}), 404
    email = _str_field(_json_body(), "email").lower()
    if not _valid_email(email):
        return jsonify({"error": _INVALID_EMAIL_ERR}), 400

    user, creds = _passkeys_for(email)
    if not creds:
        return _issue_login_code_response(email, user, allow_reuse=True)

    allow = [
        PublicKeyCredentialDescriptor(
            id=base64url_to_bytes(c.credential_id),
            # Always offer "hybrid" alongside the stored transports so the
            # browser surfaces the cross-device (phone → this device via
            # QR/Bluetooth) flow when the passkey lives on another device.
            transports=_login_transports(c.transports),
        )
        for c in creds
    ]

    options = generate_authentication_options(
        rp_id=settings.webauthn_rp_id,
        allow_credentials=allow,
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    session["pk_auth_chal"] = bytes_to_base64url(options.challenge)
    return Response(options_to_json(options), mimetype="application/json")


@passkey_bp.route("/login/complete", methods=["POST"])
def login_complete() -> ResponseReturnValue:
    settings = get_settings()
    if not settings.passkey_enabled:
        return jsonify({"error": "Passkeys are not enabled."}), 404
    repo = get_repository()

    chal = session.pop("pk_auth_chal", None)
    if not chal:
        return jsonify({"error": _GENERIC_LOGIN_ERR}), 401

    raw = request.get_data(as_text=True)
    try:
        parsed = json.loads(raw)
        cred_id = parsed.get("id") if isinstance(parsed, dict) else None
    except Exception:
        return jsonify({"error": _GENERIC_LOGIN_ERR}), 401

    stored = repo.get_webauthn_credential(cred_id) if isinstance(cred_id, str) and cred_id else None
    if stored is None:
        # Unknown credential or tampering — answered like any other failure.
        return jsonify({"error": _GENERIC_LOGIN_ERR}), 401

    try:
        verification = verify_authentication_response(
            credential=raw,
            expected_challenge=base64url_to_bytes(chal),
            expected_rp_id=settings.webauthn_rp_id,
            expected_origin=settings.webauthn_origin,
            credential_public_key=base64url_to_bytes(stored.public_key),
            credential_current_sign_count=stored.sign_count,
            require_user_verification=False,
        )
    except Exception:
        logger.warning("Passkey authentication verification failed", exc_info=True)
        return jsonify({"error": _GENERIC_LOGIN_ERR}), 401

    repo.update_webauthn_sign_count(stored.credential_id, verification.new_sign_count)
    user = repo.get_user(stored.user_oid)
    if user is None:
        return jsonify({"error": _GENERIC_LOGIN_ERR}), 401

    # Accounts created via email-verified flows ("passkey" or "email") keep
    # email_verified=True on passkey login. A Google account carries over what
    # Google last said about the address, so it stays the same identity (same
    # BYOK keys, same single session) whichever way its owner signs in. Entra
    # ID accounts stay unverified: ``preferred_username`` proves nothing, and
    # their identity is the tenant-scoped ``oid`` on both paths.
    db_provider = (user.provider or "").strip().lower()
    if db_provider in ("passkey", "email"):
        _complete_login(user.oid, user.name, user.email, provider="passkey", email_verified=True)
    else:
        _complete_login(
            user.oid,
            user.name,
            user.email,
            provider=db_provider or "passkey",
            email_verified=db_provider == "google" and user.email_verified is True,
            tid=user.tid if db_provider == "microsoft" else None,
        )
    return jsonify({"ok": True, "redirect": _safe_redirect_url(session.pop("next_url", None))})


@passkey_bp.route("/login/send-code", methods=["POST"])
def login_send_code() -> ResponseReturnValue:
    """Send or resend a 1-minute single-use sign-in code.

    Used both when a passkey-enabled account cannot find/complete its passkey
    on the current device (``fallback: true``) and when the user explicitly
    requests a fresh code after expiry. Explicit resends inside the cooldown
    return 429; automatic fallbacks reuse an already-live code for the same
    email so the UI shows its remaining countdown without failing.
    """
    settings = get_settings()
    if not settings.passkey_enabled:
        return jsonify({"error": "Passkeys are not enabled."}), 404
    data = _json_body()
    email = _str_field(data, "email").lower()
    if not _valid_email(email):
        return jsonify({"error": _INVALID_EMAIL_ERR}), 400

    user, _creds = _passkeys_for(email)
    return _issue_login_code_response(
        email,
        user,
        allow_reuse=data.get("fallback") is True,
        include_ok=True,
    )


@passkey_bp.route("/login/verify-code", methods=["POST"])
def login_verify_code() -> ResponseReturnValue:
    """Sign in with the emailed 1-minute single-use code.

    Existing account (with or without passkeys) → signed in. Unknown email →
    a new account is created, which (like passkey sign-up) requires
    ``accept_disclaimer: true``; consent is checked BEFORE the code so a
    missing tick doesn't burn an attempt or consume the code. Strictly
    single-use: the code is atomically consumed server-side and cleared from
    the session on success.
    """
    settings = get_settings()
    if not settings.passkey_enabled:
        return jsonify({"error": "Passkeys are not enabled."}), 404
    repo = get_repository()
    data = _json_body()
    email = _str_field(data, "email").lower()
    if not _valid_email(email):
        return jsonify({"error": _INVALID_EMAIL_ERR}), 400

    user, _creds = _passkeys_for(email)
    if user is None and data.get("accept_disclaimer") is not True:
        return jsonify({"error": _NO_CONSENT_ERR}), 400

    # Parse display name safely BEFORE consuming the single-use code.
    display_name = _str_field(data, "name")[:200] or email
    code = _str_field(data, "code")

    ok, err_msg, expired = _verify_login_code(email, code)
    if not ok:
        payload: dict[str, object] = {"error": err_msg or _BAD_LOGIN_CODE_ERR}
        if expired:
            payload["expired"] = True
        return jsonify(payload), 400

    session.pop("pk_auth_chal", None)
    if user is None:
        user = UserRecord(
            oid=f"email:{uuid.uuid4().hex}",
            name=display_name,
            email=email,
            provider="email",
            disclaimer_version=_DISCLAIMER_VERSION,
            disclaimer_accepted_at=datetime.now(tz=UTC),
        )
        repo.save_user(user)

    _complete_login(user.oid, user.name, user.email, provider="email", email_verified=True)
    return jsonify({"ok": True, "redirect": _safe_redirect_url(session.pop("next_url", None))})


# ---------------------------------------------------------------------------
# Manage passkeys (authenticated)
# ---------------------------------------------------------------------------


@passkey_bp.route("/list", methods=["GET"])
def list_passkeys() -> ResponseReturnValue:
    current = _session_user()
    if not current:
        return jsonify({"error": "Not signed in."}), 401
    repo: CredentialStore = get_repository()
    creds = repo.list_webauthn_credentials(current["oid"])
    return jsonify(
        [
            {
                "id": c.credential_id,
                "nickname": c.nickname or "Passkey",
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "last_used_at": c.last_used_at.isoformat() if c.last_used_at else None,
            }
            for c in creds
        ]
    )


@passkey_bp.route("/delete", methods=["POST"])
def delete_passkey() -> ResponseReturnValue:
    current = _session_user()
    if not current:
        return jsonify({"error": "Not signed in."}), 401
    cred_id = _str_field(_json_body(), "credential_id")
    if not cred_id:
        return jsonify({"error": "Missing credential id."}), 400
    repo: CredentialStore = get_repository()
    repo.delete_webauthn_credential(cred_id, current["oid"])
    return jsonify({"ok": True})
