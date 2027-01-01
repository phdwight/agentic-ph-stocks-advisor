"""
Single-active-session enforcement (last-login-wins).

Single Responsibility: tracks at most one active authenticated session per user
across all login providers (Microsoft Entra ID, Google OAuth2, Passkey, and
emailed 1-minute OTP). When a user signs in on a new device, any previous
active session is immediately invalidated:

* On every authentication boundary (:func:`begin_authenticated_session`), any
  prior different user's active record on the same browser is cleared, the
  server-side ``Flask-Session`` SID is rotated (preventing CWE-384 session
  fixation and cross-user eviction), and a fresh ``_session_token`` is minted.
* With Redis-backed ``Flask-Session``, the previous device's server-side
  session key (``session:<sid>``) is deleted immediately and a short-lived
  revoked-SID tombstone is recorded so the evicted device sees a clear notice
  on its next request.
* With signed-cookie sessions (or as defense-in-depth alongside Redis), each
  login mints a fresh ``_session_token`` stored both in the Flask session and
  in ``auth:active_session:<user_key>``. Any request carrying a superseded
  token is immediately logged out and notified.
* When Redis sessions are configured, transient Redis errors raise
  :class:`SessionStoreUnavailableError` (HTTP 503) rather than falling back to
  a stale per-worker in-process map or clearing the user's session cookie.
* An email-keyed session is also recorded under its account id, so signing in
  to the same account by a method that does not vouch for the email (a
  passkey added to a Google or Microsoft account) still evicts it, and is
  evicted by it.
* Explicit logout clears ``auth:active_session:<user_key>`` atomically *only*
  when the caller's token matches the currently active token, so an already
  evicted device can never log out the newly signed-in device.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from typing import Any

from flask import current_app, g, has_request_context, request, session

from ph_stocks_advisor.infra.config import get_redis, get_redis_raw

logger = logging.getLogger(__name__)

SESSION_TOKEN_KEY = "_session_token"
SESSION_REVOKED_MESSAGE = "You were signed out because your account was signed in on another device."

_ACTIVE_SESSION_PREFIX = "auth:active_session:"
_REVOKED_SID_PREFIX = "auth:revoked_sid:"
# Default fallback TTL (matches Flask's default 31-day PERMANENT_SESSION_LIFETIME)
# when app config lifetime cannot be read.
_DEFAULT_ACTIVE_SESSION_TTL = 31 * 24 * 3600
_REVOKED_SID_TTL = 24 * 3600

# Auth-ceremony and prompt keys cleared when transitioning to a newly
# authenticated session so stale state cannot leak across logins.
_TRANSIENT_AUTH_KEYS = (
    "auth_state",
    "google_state",
    "login_prompt",
    "pk_auth_chal",
    "pk_reg_chal",
    "pk_reg_oid",
    "pk_reg_new",
    "pk_reg_name",
    "pk_reg_email",
    "pk_reg_consent",
)

# Atomic compare-and-delete Lua script for explicit logout: only deletes the
# active-session record if its stored JSON ``token`` matches ARGV[1].
_CLEAR_IF_MATCH_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local ok, decoded = pcall(cjson.decode, raw)
if ok and type(decoded) == 'table' and decoded['token'] == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# Lock-guarded in-process fallback (used ONLY when Redis sessions are not
# configured, e.g. single-process local dev without Redis or unit tests) with
# expiration pruning so memory stays bounded.
_STORE_LOCK = threading.Lock()
_ACTIVE_SESSIONS: dict[str, tuple[dict[str, str | None], float]] = {}
_REVOKED_SIDS: dict[str, float] = {}


class SessionStoreUnavailableError(RuntimeError):
    """Raised when the authoritative Redis session store is temporarily unreachable."""


def _reset_session_guard_store() -> None:
    """Clear in-process session-guard maps (used by test fixtures)."""
    with _STORE_LOCK:
        _ACTIVE_SESSIONS.clear()
        _REVOKED_SIDS.clear()


def wants_json_response() -> bool:
    """Return ``True`` if the current request expects a JSON or non-HTML
    error response (API, polling, SSE stream, passkey JSON, or ``/analyse``)."""
    if request.is_json:
        return True
    accept = request.headers.get("Accept") or ""
    if "application/json" in accept and "text/html" not in accept:
        return True
    return (
        request.path.startswith(("/api/", "/status/", "/stream/", "/cancel/", "/auth/passkey/"))
        or request.path == "/analyse"
    )


def _is_redis_backed() -> bool:
    """Return ``True`` when the application is running with Redis-backed
    server-side sessions (authoritative multi-worker store)."""
    if current_app.config.get("SESSION_TYPE") == "redis":
        return True
    return getattr(current_app.session_interface, "client", None) is not None


def _active_session_ttl() -> int:
    """Return the sliding TTL (seconds) for active-session registry records,
    derived from Flask's ``PERMANENT_SESSION_LIFETIME``."""
    try:
        secs = int(current_app.permanent_session_lifetime.total_seconds())
        if secs >= 60:
            return secs
    except Exception:
        logger.debug("Could not read permanent_session_lifetime; using default TTL.")
    return _DEFAULT_ACTIVE_SESSION_TTL


def _invalidate_request_cache() -> None:
    if has_request_context():
        g._active_session_cache_key = None
        g._active_session_cache_val = None


def canonical_user_key(user: dict[str, Any] | None) -> str | None:
    """Return a deterministic, provider-agnostic identity key for *user*.

    Prefers normalized email so signing in with a different provider (e.g.
    Google recovery vs Passkey/Email OTP for the same email) still enforces a
    single active session for that person — unless ``email_verified`` is
    explicitly ``False``, in which case it falls back to ``oid`` so unverified
    emails cannot collide across providers.
    """
    if not isinstance(user, dict):
        return None
    raw_email = user.get("email")
    email = raw_email.strip().lower() if isinstance(raw_email, str) else ""
    if email and user.get("email_verified") is not False:
        return f"email:{hashlib.sha256(email.encode()).hexdigest()}"
    raw_oid = user.get("oid")
    oid = raw_oid.strip() if isinstance(raw_oid, str) else ""
    if oid:
        return f"oid:{hashlib.sha256(oid.encode()).hexdigest()}"
    return None


def _account_key(user: dict[str, Any] | None, primary: str | None) -> str | None:
    """Return the ``oid`` key that an email-keyed session is also tracked under.

    One account can be signed in to in ways that do not agree on whether its
    email is verified (Google versus a passkey added to that account), which
    gives its sessions different primary keys. The account id is the same on
    every path, so a record under it lets each of them evict the other.
    """
    if not primary or not primary.startswith("email:") or not isinstance(user, dict):
        return None
    raw_oid = user.get("oid")
    oid = raw_oid.strip() if isinstance(raw_oid, str) else ""
    return f"oid:{hashlib.sha256(oid.encode()).hexdigest()}" if oid else None


def _sid_digest(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def _current_flask_session_ids() -> tuple[str | None, str | None]:
    """Return ``(sid, store_id)`` when ``Flask-Session`` server-side storage is
    active, or ``(None, None)`` under default signed-cookie sessions."""
    sid = getattr(session, "sid", None)
    if not isinstance(sid, str) or not sid:
        return None, None
    iface = current_app.session_interface
    get_store_id = getattr(iface, "_get_store_id", None)
    if callable(get_store_id):
        store_id = get_store_id(sid)
        return sid, store_id if isinstance(store_id, str) else None
    prefix = getattr(iface, "key_prefix", "session:")
    return sid, f"{prefix}{sid}"


def _incoming_cookie_sid() -> str | None:
    """Extract and unsign the incoming ``Flask-Session`` SID from the request
    cookie (returns ``None`` if absent, invalid, or using signed-cookie sessions)."""
    iface = current_app.session_interface
    if not hasattr(iface, "_get_store_id"):
        return None
    cookie_name = current_app.config.get("SESSION_COOKIE_NAME", "session")
    raw = request.cookies.get(cookie_name)
    if not raw:
        return None
    if getattr(iface, "use_signer", False):
        unsign = getattr(iface, "_unsign", None)
        if not callable(unsign):
            return None
        try:
            unsigned = unsign(current_app._get_current_object(), raw)  # type: ignore[attr-defined]
            return unsigned if isinstance(unsigned, str) else None
        except Exception:
            return None
    return raw


def _parse_record(raw: Any) -> dict[str, str | None] | None:
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return None
        if isinstance(data, dict) and isinstance(data.get("token"), str):
            return {
                "token": data["token"],
                "sid": data.get("sid") if isinstance(data.get("sid"), str) else None,
                "store_id": data.get("store_id") if isinstance(data.get("store_id"), str) else None,
                # Primary key of the session that wrote the record (absent on older records).
                "key": data.get("key") if isinstance(data.get("key"), str) else None,
            }
    return None


def _prune_local(now: float) -> None:
    """Must be called with ``_STORE_LOCK`` held."""
    for k in [k for k, (_, exp) in _ACTIVE_SESSIONS.items() if exp <= now]:
        _ACTIVE_SESSIONS.pop(k, None)
    for k in [k for k, exp in _REVOKED_SIDS.items() if exp <= now]:
        _REVOKED_SIDS.pop(k, None)


def _evict_previous_session(prev: dict[str, str | None], cur_store_id: str | None) -> None:
    """Delete the superseded device's server-side Redis session (when distinct
    from the current session) and plant a revoked-SID tombstone."""
    prev_sid = prev.get("sid")
    prev_store_id = prev.get("store_id")
    if not prev_store_id or prev_store_id == cur_store_id:
        return

    # Delete the previous Flask-Session payload from Redis immediately.
    try:
        iface = current_app.session_interface
        session_client = getattr(iface, "client", None)
        if session_client is not None:
            session_client.delete(prev_store_id)
        else:
            get_redis_raw().delete(prev_store_id)
    except Exception:
        logger.warning("Failed to delete superseded Redis session %s", prev_store_id)

    # Plant a revoked-SID tombstone so the evicted device gets a clear notice
    # on its next request (even though its Redis session payload is gone).
    if prev_sid:
        digest = _sid_digest(prev_sid)
        try:
            get_redis().set(f"{_REVOKED_SID_PREFIX}{digest}", "1", ex=_REVOKED_SID_TTL)
        except Exception:
            if _is_redis_backed():
                logger.warning("Redis unavailable for revoked-SID tombstone.")
            else:
                now = time.time()
                with _STORE_LOCK:
                    _prune_local(now)
                    _REVOKED_SIDS[digest] = now + _REVOKED_SID_TTL
                logger.warning("Redis unavailable for revoked-SID tombstone; using in-process store.")


def begin_authenticated_session(user: dict[str, Any], *, rotate_csrf: bool = False) -> str:
    """Transition the current Flask session to an authenticated session for *user*.

    1. If a *different* user was previously signed in on the same browser,
       clears that user's active-session record so it never points at this
       browser's session.
    2. Strips stale auth-ceremony keys while preserving ``next_url`` (and
       ``_csrf_token`` unless *rotate_csrf* is ``True``).
    3. Rotates the server-side ``Flask-Session`` SID via ``regenerate(session)``
       to prevent session fixation (CWE-384) and cross-user eviction.
    4. Registers the new active session and evicts any prior device for *user*.
    """
    prev_user = session.get("user")
    prev_token = session.get(SESSION_TOKEN_KEY)
    new_key = canonical_user_key(user)
    prev_key = canonical_user_key(prev_user) if isinstance(prev_user, dict) else None
    if prev_key is not None and prev_key != new_key and isinstance(prev_token, str) and prev_token:
        clear_active_session(prev_user, prev_token)

    for key in _TRANSIENT_AUTH_KEYS:
        session.pop(key, None)

    if rotate_csrf:
        session["_csrf_token"] = secrets.token_hex(32)

    # Populate session["user"] before calling regenerate() because Flask-Session's
    # ServerSideSessionInterface.regenerate() is a no-op when ``bool(session)`` is False.
    session["user"] = user
    _invalidate_request_cache()

    iface = current_app.session_interface
    regenerate = getattr(iface, "regenerate", None)
    if callable(regenerate):
        try:
            regenerate(session)
        except Exception as exc:
            if _is_redis_backed():
                logger.warning("Redis unavailable while rotating session ID: %s", exc)
                raise SessionStoreUnavailableError("Session store temporarily unavailable") from exc
            logger.warning("Failed to rotate server-side session ID: %s", exc)

    return register_active_session(user)


def register_active_session(user: dict[str, Any]) -> str:
    """Register the current Flask session as the sole active session for *user*.

    Any previously active session for the same user is immediately evicted:
    its Redis session key is deleted (when using Redis ``Flask-Session``) and
    its ``_session_token`` is superseded so subsequent requests fail validation.
    """
    token = secrets.token_hex(32)
    session[SESSION_TOKEN_KEY] = token
    _invalidate_request_cache()

    user_key = canonical_user_key(user)
    if not user_key:
        return token

    cur_sid, cur_store_id = _current_flask_session_ids()
    record: dict[str, str | None] = {"token": token, "sid": cur_sid, "store_id": cur_store_id, "key": user_key}
    for key in filter(None, (user_key, _account_key(user, user_key))):
        prev = _swap_active_record(key, record)
        prev_token = prev.get("token") if prev else None
        if not prev_token or prev_token == token:
            continue
        logger.info("Evicted previous active session for user %s on new sign-in.", user.get("email") or user.get("oid"))
        _evict_previous_session(prev, cur_store_id)  # type: ignore[arg-type]
        # The displaced session may have its primary record under another key
        # (it was email-keyed, this sign-in is not). Remove that one as well,
        # or the session would come back once this record is gone.
        prev_key = prev.get("key") if prev else None
        if prev_key and prev_key not in (key, user_key):
            _clear_active_record(prev_key, prev_token)

    if has_request_context():
        g._active_session_cache_key = (user_key, token)
        g._active_session_cache_val = True

    return token


def _swap_active_record(user_key: str, record: dict[str, str | None]) -> dict[str, str | None] | None:
    """Store *record* as the active session under *user_key*; return the one it replaced."""
    payload = json.dumps(record)
    redis_key = f"{_ACTIVE_SESSION_PREFIX}{user_key}"
    ttl = _active_session_ttl()
    now = time.time()

    prev: dict[str, str | None] | None = None
    try:
        r = get_redis()
        try:
            prev_raw = r.set(redis_key, payload, ex=ttl, get=True)
        except TypeError:
            # Fallback for simplified Redis mocks that don't support ``get=True``.
            prev_raw = r.get(redis_key)
            r.set(redis_key, payload, ex=ttl)
        prev = _parse_record(prev_raw)
    except Exception as exc:
        if _is_redis_backed():
            session.pop("user", None)
            session.pop(SESSION_TOKEN_KEY, None)
            logger.warning("Redis unavailable while registering active session: %s", exc)
            raise SessionStoreUnavailableError("Session store temporarily unavailable") from exc
        logger.warning("Redis unavailable for active-session registry; using in-process store.")
        with _STORE_LOCK:
            _prune_local(now)
            existing = _ACTIVE_SESSIONS.get(user_key)
            prev = existing[0] if existing else None
            _ACTIVE_SESSIONS[user_key] = (record, now + ttl)
    return prev


def is_session_active(
    user: dict[str, Any] | None,
    token: str | None,
    *,
    use_request_cache: bool = True,
) -> bool:
    """Return ``True`` if *token* matches the user's current active session.

    Fails closed when *user* has no canonical key, when a minted token has no
    matching active record, or (outside ``current_app.testing``) when a session
    carries ``user`` without a ``_session_token``.

    When *use_request_cache* is ``True`` (default), the verdict is memoized on
    ``flask.g`` for the remainder of the current request so repeated
    ``get_current_user()`` calls avoid redundant Redis round-trips and mid-request
    TOCTOU races. Pass ``use_request_cache=False`` inside long-lived SSE loops.
    """
    user_key = canonical_user_key(user)
    if not user_key:
        return False

    cache_key = (user_key, token)
    if use_request_cache and has_request_context() and getattr(g, "_active_session_cache_key", None) == cache_key:
        return bool(g._active_session_cache_val)

    redis_key = f"{_ACTIVE_SESSION_PREFIX}{user_key}"
    ttl = _active_session_ttl()
    now = time.time()
    active: dict[str, str | None] | None = None
    redis_client: Any = None
    try:
        r = get_redis()
        raw = r.get(redis_key)
        active = _parse_record(raw)
        redis_client = r
    except Exception as exc:
        if _is_redis_backed():
            logger.warning("Redis unavailable while validating active session: %s", exc)
            raise SessionStoreUnavailableError("Session store temporarily unavailable") from exc
        with _STORE_LOCK:
            _prune_local(now)
            entry = _ACTIVE_SESSIONS.get(user_key)
            active = entry[0] if entry else None

    result: bool
    if active is None:
        # Sessions that carry a minted ``_session_token`` must match a live
        # server-side active record; if it was cleared on logout (or flushed),
        # reject them so logged-out / evicted signed cookies cannot resurrect.
        # Tokenless sessions are only permitted in test mode (for unit tests
        # that seed ``session["user"]`` directly) while no active login record
        # exists for that user.
        result = False if isinstance(token, str) and bool(token) else bool(current_app.testing)
    else:
        active_token = active.get("token")
        if not active_token or not isinstance(token, str) or not token:
            result = False
        else:
            result = hmac.compare_digest(token, active_token)

    # Slide the active-session TTL forward on valid Redis-backed requests.
    if result and redis_client is not None and active is not None:
        expire = getattr(redis_client, "expire", None)
        if callable(expire):
            try:
                expire(redis_key, ttl)
            except Exception:
                logger.debug("Failed to refresh active-session TTL for %s", redis_key)

    # A newer sign-in to the same account through another method replaces the
    # record under the account id. No record there (older session, expired
    # key) is not evidence of anything, and a record written by a session with
    # this same primary key says nothing the primary record has not already
    # said (it may simply be older, e.g. written before a rollback) — so only
    # a different token from a differently-keyed session evicts.
    #
    # The record is kept alive with the session (and re-created when it has
    # expired or predates this scheme): a later sign-in by the other method
    # finds this session through it, and must be able to for as long as the
    # session itself lasts.
    account_key = _account_key(user, user_key)
    if result and account_key and active is not None:
        other = _read_active_record(account_key, redis_client, now)
        if other is None:
            _store_account_record(account_key, {**active, "key": user_key}, redis_client, ttl, now)
        elif hmac.compare_digest(token or "", other.get("token") or ""):
            if redis_client is not None:
                with contextlib.suppress(Exception):
                    redis_client.expire(f"{_ACTIVE_SESSION_PREFIX}{account_key}", ttl)
        elif other.get("key") != user_key:
            result = False
        else:
            # Same kind of session, older token: the primary record is the
            # authority, so bring this one back in step with it.
            _store_account_record(account_key, {**active, "key": user_key}, redis_client, ttl, now, replace=True)

    if use_request_cache and has_request_context():
        g._active_session_cache_key = cache_key
        g._active_session_cache_val = result

    return result


def _store_account_record(
    account_key: str,
    record: dict[str, str | None],
    redis_client: Any,
    ttl: int,
    now: float,
    *,
    replace: bool = False,
) -> None:
    """Put a missing account-id record back (unless another sign-in has just
    written one), or with *replace* overwrite a stale one."""
    if redis_client is not None:
        with contextlib.suppress(Exception):
            redis_client.set(f"{_ACTIVE_SESSION_PREFIX}{account_key}", json.dumps(record), nx=not replace, ex=ttl)
        return
    with _STORE_LOCK:
        if replace or account_key not in _ACTIVE_SESSIONS:
            _ACTIVE_SESSIONS[account_key] = (record, now + ttl)


def _read_active_record(user_key: str, redis_client: Any, now: float) -> dict[str, str | None] | None:
    """Read one active-session record from wherever :func:`is_session_active` read the first."""
    if redis_client is not None:
        try:
            return _parse_record(redis_client.get(f"{_ACTIVE_SESSION_PREFIX}{user_key}"))
        except Exception as exc:
            if _is_redis_backed():
                raise SessionStoreUnavailableError("Session store temporarily unavailable") from exc
            return None
    with _STORE_LOCK:
        _prune_local(now)
        entry = _ACTIVE_SESSIONS.get(user_key)
        return entry[0] if entry else None


def clear_active_session(user: dict[str, Any] | None, token: str | None) -> None:
    """Clear the active-session record on explicit logout *only* if *token*
    matches the currently active session (prevents an evicted device from
    logging out the newly signed-in device)."""
    _invalidate_request_cache()
    user_key = canonical_user_key(user)
    if not user_key or not isinstance(token, str) or not token:
        return
    for key in filter(None, (user_key, _account_key(user, user_key))):
        _clear_active_record(key, token)


def _clear_active_record(user_key: str, token: str) -> None:
    """Delete the record under *user_key* if it still holds *token*."""
    redis_key = f"{_ACTIVE_SESSION_PREFIX}{user_key}"
    now = time.time()
    try:
        r = get_redis()
        if hasattr(r, "eval"):
            r.eval(_CLEAR_IF_MATCH_LUA, 1, redis_key, token)
        else:
            existing = _parse_record(r.get(redis_key))
            if existing and existing.get("token") == token:
                r.delete(redis_key)
    except Exception:
        if _is_redis_backed():
            logger.warning("Redis unavailable while clearing active session.")
        else:
            logger.warning("Redis unavailable while clearing active session; updating in-process store.")
            with _STORE_LOCK:
                _prune_local(now)
                entry = _ACTIVE_SESSIONS.get(user_key)
                if entry and entry[0].get("token") == token:
                    _ACTIVE_SESSIONS.pop(user_key, None)


def consume_revoked_cookie_sid(*, consume: bool = True) -> bool:
    """Return ``True`` if the incoming ``Flask-Session`` cookie belongs to a
    session that was evicted by a newer login on another device.

    Skips Redis immediately when the incoming cookie SID matches the live
    ``session.sid`` (which proves ``Flask-Session`` loaded an existing anonymous
    session rather than recreating a deleted one).
    """
    sid = _incoming_cookie_sid()
    if not sid:
        return False
    # If Flask-Session loaded this exact SID from Redis (rather than minting a
    # fresh SID after the deleted key missed), it is a live session, not an
    # evicted one — avoid a Redis lookup on every normal guest request.
    if sid == getattr(session, "sid", None):
        return False

    digest = _sid_digest(sid)
    redis_key = f"{_REVOKED_SID_PREFIX}{digest}"
    now = time.time()

    try:
        r = get_redis()
        if consume:
            getdel = getattr(r, "getdel", None)
            if callable(getdel):
                return getdel(redis_key) is not None
            found = r.get(redis_key) is not None
            if found:
                r.delete(redis_key)
            return found
        return r.get(redis_key) is not None
    except Exception as exc:
        if _is_redis_backed():
            logger.warning("Redis unavailable while checking revoked-SID tombstone: %s", exc)
            raise SessionStoreUnavailableError("Session store temporarily unavailable") from exc
        with _STORE_LOCK:
            _prune_local(now)
            return _REVOKED_SIDS.pop(digest, None) is not None if consume else digest in _REVOKED_SIDS
