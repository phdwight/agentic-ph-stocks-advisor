"""
Authentication blueprint -- Microsoft Entra ID + Google OAuth2.

Single Responsibility: handles all OAuth2 / OpenID Connect interactions
for sign-in.  Supports two identity providers:

* **Microsoft Entra ID** -- via MSAL (authorization-code flow), with
  optional FIDO2 passkey support configured on the tenant side.
* **Google** -- standard OAuth2 authorization-code flow using plain HTTP
  requests (no extra library).

Dependency Inversion: depends on the Settings abstraction from
``infra.config`` rather than reading environment variables directly.
"""

from __future__ import annotations

import hmac
import logging
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any
from urllib.parse import urlencode, urlparse

import msal
import requests as http_requests
from flask import (
    Blueprint,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from ph_stocks_advisor.infra.config import get_repository, get_settings
from ph_stocks_advisor.infra.repository import UserRecord, UserStore
from ph_stocks_advisor.web.session_guard import (
    SESSION_REVOKED_MESSAGE,
    SESSION_TOKEN_KEY,
    begin_authenticated_session,
    clear_active_session,
    is_session_active,
    wants_json_response,
)

logger = logging.getLogger(__name__)

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


def _safe_redirect_url(url: str | None, fallback: str | None = None) -> str:
    """Return *url* only if it is a safe, relative (same-origin) path.

    Prevents open-redirect attacks (CWE-601) by rejecting any URL that
    contains a network location (``netloc``) or uses a non-HTTP scheme.
    """
    if url and url.startswith("/") and url.isprintable():
        parsed = urlparse(url)
        # Browsers treat "\\" like "/", so "/\\evil.com" and "///evil.com"
        # would leave the site although urlparse reports no netloc.
        if not parsed.netloc and not parsed.scheme and url[1:2] not in ("/", "\\"):
            return url
    return fallback or url_for("index")


def _own_path(url: str | None) -> str | None:
    """Reduce an absolute URL on this host (e.g. the referrer) to its path and query."""
    parsed = urlparse(url or "")
    if not parsed.netloc or parsed.netloc != request.host:
        return None
    return f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path


def _state_matches(session_key: str) -> bool:
    """Validate the OAuth ``state`` parameter, consuming the expected value.

    A session that never started a sign-in has no expected state; that must
    fail too, or a forged callback without ``state`` would sign the visitor in
    to an account of the attacker's choosing (login CSRF).
    """
    expected = session.pop(session_key, None)
    received = request.args.get("state")
    return bool(expected and received) and hmac.compare_digest(str(expected).encode(), str(received).encode())


def _render_login(**context: Any) -> str:
    """Render the login page with every configured sign-in option."""
    settings = get_settings()
    return render_template(
        "login.html",
        entra_enabled=settings.entra_enabled,
        google_enabled=settings.google_enabled,
        passkey_enabled=settings.passkey_enabled,
        **context,
    )


# Microsoft OIDC scopes — User.Read gives us the signed-in user's profile.
_SCOPES = ["User.Read"]

# Google OAuth2 endpoints.
_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
_GOOGLE_SCOPES = "openid email profile"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_msal_app(
    authority: str | None = None,
    cache: msal.SerializableTokenCache | None = None,
) -> msal.ConfidentialClientApplication:
    """Build a confidential MSAL application instance."""
    settings = get_settings()
    return msal.ConfidentialClientApplication(
        client_id=settings.entra_client_id,
        client_credential=settings.entra_client_secret,
        authority=authority or settings.entra_authority,
        token_cache=cache,
    )


def _get_token_cache() -> msal.SerializableTokenCache:
    """Return a throwaway MSAL token cache for the authorization-code exchange.

    We intentionally do NOT persist the cache in the session because it
    can easily exceed the 4 KB browser cookie limit and browsers silently
    drop oversized cookies — causing an infinite login loop.  We only
    need the ID-token claims (name / email) which are extracted during
    the callback; we never call the Graph API later so there is no need
    to keep access/refresh tokens around.
    """
    return msal.SerializableTokenCache()


# Default identity used when authentication is disabled (local dev).
_DEV_USER: dict[str, str | int] = {
    "name": "Local Developer",
    "email": "dev@localhost",
    "oid": "local-dev",
    "provider": "local",
    "user_type": 0,
}


def get_current_user() -> dict[str, Any] | None:
    """Return the currently signed-in user dict, or ``None``.

    When authentication is disabled (no identity provider configured),
    a deterministic dev user is returned so that per-user symbol
    tracking still works during local development.  The ``user_type``
    (normal / elevated) can be toggled via ``/auth/switch-type``.
    """
    settings = get_settings()
    user = session.get("user")
    if user:
        if settings.auth_enabled and not is_session_active(user, session.get(SESSION_TOKEN_KEY)):
            session.pop("user", None)
            session.pop(SESSION_TOKEN_KEY, None)
            return None
        return user
    if not settings.auth_enabled:
        dev = dict(_DEV_USER)
        dev["user_type"] = session.get("dev_user_type", 0)
        return dev
    return None


def login_required(f: Callable) -> Callable:
    """Decorator that redirects unauthenticated HTML users to login, or
    returns HTTP 401 JSON for JSON/API/SSE endpoints."""

    @wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        settings = get_settings()
        # If no identity provider is configured, allow anonymous access.
        if not settings.auth_enabled:
            return f(*args, **kwargs)
        if get_current_user() is None:
            if wants_json_response():
                return (
                    jsonify(
                        {
                            "error": "Please sign in to continue.",
                            "status": "login_required",
                            "login_url": url_for("auth.login"),
                        }
                    ),
                    401,
                )
            session["next_url"] = request.full_path.rstrip("?")
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)

    return decorated


def is_elevated_user(user: dict[str, Any] | None) -> bool:
    """Return True when *user* holds ``UserType.ELEVATED`` privileges."""
    from ph_stocks_advisor.infra.repository import UserType

    return bool(user and user.get("user_type", 0) == UserType.ELEVATED)


def elevated_required(f: Callable) -> Callable:
    """Decorator that restricts JSON API routes to ``UserType.ELEVATED`` users."""

    @wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        if not is_elevated_user(get_current_user()):
            return jsonify({"error": "Elevated access required"}), 403
        return f(*args, **kwargs)

    return decorated


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@auth_bp.route("/login")
def login():
    """Render the login page with available sign-in buttons."""
    settings = get_settings()
    if not settings.auth_enabled:
        return redirect(url_for("index"))
    is_optimistic_preflight = request.headers.get("X-Optimistic-Nav") == "1"
    login_prompt = session.get("login_prompt") if is_optimistic_preflight else session.pop("login_prompt", None)
    if not login_prompt and (getattr(g, "_session_revoked", False) or request.args.get("revoked") == "1"):
        login_prompt = SESSION_REVOKED_MESSAGE
    return _render_login(login_prompt=login_prompt)


@auth_bp.route("/signin")
def signin():
    """Initiate the Entra ID authorization-code flow."""
    settings = get_settings()
    session["auth_state"] = str(uuid.uuid4())

    app = _build_msal_app()
    auth_url = app.get_authorization_request_url(
        scopes=_SCOPES,
        state=session["auth_state"],
        redirect_uri=request.url_root.rstrip("/") + settings.entra_redirect_path,
        # Prompt the user to select an account — allows passkey selection.
        prompt="select_account",
    )
    return redirect(auth_url)


@auth_bp.route("/callback")
def callback():
    """Handle the redirect from Entra ID after authentication."""
    settings = get_settings()

    # Validate the state parameter to prevent CSRF.
    if not _state_matches("auth_state"):
        logger.warning("State mismatch in auth callback.")
        return redirect(url_for("auth.login"))

    if "error" in request.args:
        logger.error(
            "Auth error: %s — %s",
            request.args.get("error"),
            request.args.get("error_description"),
        )
        return _render_login(error=request.args.get("error_description", "Authentication failed."))

    if "code" not in request.args:
        return redirect(url_for("auth.login"))

    try:
        msal_app = _build_msal_app(cache=_get_token_cache())
        result = msal_app.acquire_token_by_authorization_code(
            code=request.args["code"],
            scopes=_SCOPES,
            redirect_uri=request.url_root.rstrip("/") + settings.entra_redirect_path,
        )
    except http_requests.RequestException as exc:
        logger.error("Microsoft sign-in request failed: %s", exc)
        return _render_login(error="Could not reach Microsoft to finish signing in. Please try again.")

    if "error" in result:
        logger.error(
            "Token acquisition failed: %s — %s",
            result.get("error"),
            result.get("error_description"),
        )
        return _render_login(error=result.get("error_description", "Could not acquire token."))

    # Store only the minimal user claims from the ID token.
    # We do NOT persist the MSAL token cache — it is large and would
    # blow past the 4 KB cookie limit.
    id_claims = result.get("id_token_claims", {})
    user_dict: dict[str, Any] = {
        "name": id_claims.get("name", ""),
        "email": id_claims.get("preferred_username", ""),
        "oid": id_claims.get("oid", ""),
        "provider": "microsoft",
        "user_type": 0,
    }
    raw_tid = id_claims.get("tid")
    tid = raw_tid.strip() or None if isinstance(raw_tid, str) else None
    if tid:
        user_dict["tid"] = tid

    # Persist user in the database (upsert).
    try:
        repo: UserStore = get_repository()
        repo.save_user(
            UserRecord(
                oid=user_dict["oid"],
                name=user_dict["name"],
                email=user_dict["email"],
                provider="microsoft",
                tid=tid,
            )
        )
        # Read back user_type from DB (may have been set to elevated
        # by an admin).  The save_user upsert does NOT overwrite
        # user_type, so the DB value is authoritative.
        db_user = repo.get_user(user_dict["oid"])
        if db_user:
            user_dict["user_type"] = db_user.user_type
    except Exception:
        logger.exception("Failed to persist user record")

    begin_authenticated_session(user_dict, rotate_csrf=True)
    logger.info("User signed in: %s", user_dict.get("email"))

    # Redirect to where the user originally wanted to go.
    next_url = _safe_redirect_url(session.pop("next_url", None))
    return redirect(next_url)


# ---------------------------------------------------------------------------
# Google OAuth2 routes
# ---------------------------------------------------------------------------


@auth_bp.route("/google/signin")
def google_signin():
    """Initiate Google OAuth2 authorization-code flow."""
    settings = get_settings()
    session["google_state"] = str(uuid.uuid4())

    redirect_uri = request.url_root.rstrip("/") + settings.google_redirect_path
    params = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": _GOOGLE_SCOPES,
            "state": session["google_state"],
            "access_type": "online",
            "prompt": "select_account",
        }
    )
    return redirect(f"{_GOOGLE_AUTH_URL}?{params}")


@auth_bp.route("/google/callback")
def google_callback():
    """Handle the redirect from Google after authentication."""
    settings = get_settings()

    # CSRF check.
    if not _state_matches("google_state"):
        logger.warning("State mismatch in Google auth callback.")
        return redirect(url_for("auth.login"))

    if "error" in request.args:
        logger.error("Google auth error: %s", request.args.get("error"))
        return _render_login(error=request.args.get("error_description", "Google authentication failed."))

    code = request.args.get("code")
    if not code:
        return redirect(url_for("auth.login"))

    redirect_uri = request.url_root.rstrip("/") + settings.google_redirect_path

    try:
        # Exchange authorization code for tokens.
        token_resp = http_requests.post(
            _GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        if token_resp.status_code != 200:
            logger.error("Google token exchange failed: %s", token_resp.text)
            return _render_login(error="Could not exchange Google authorization code.")
        access_token = token_resp.json().get("access_token")

        # Fetch user profile from Google.
        userinfo_resp = http_requests.get(
            _GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        if userinfo_resp.status_code != 200:
            logger.error("Google userinfo request failed: %s", userinfo_resp.text)
            return _render_login(error="Could not retrieve Google user profile.")
        userinfo = userinfo_resp.json()
    except (http_requests.RequestException, ValueError) as exc:
        logger.error("Google sign-in request failed: %s", exc)
        return _render_login(error="Could not reach Google to finish signing in. Please try again.")

    user_dict: dict[str, Any] = {
        "name": userinfo.get("name", ""),
        "email": userinfo.get("email", ""),
        "oid": userinfo.get("sub", ""),
        "provider": "google",
        "user_type": 0,
    }
    if "email_verified" in userinfo:
        user_dict["email_verified"] = userinfo.get("email_verified") is True

    # Persist user in the database (upsert).
    try:
        repo: UserStore = get_repository()
        repo.save_user(
            UserRecord(
                oid=user_dict["oid"],
                name=user_dict["name"],
                email=user_dict["email"],
                provider="google",
                email_verified=user_dict.get("email_verified"),
            )
        )
        # Read back user_type from DB (may have been set to elevated
        # by an admin).  The save_user upsert does NOT overwrite
        # user_type, so the DB value is authoritative.
        db_user = repo.get_user(user_dict["oid"])
        if db_user:
            user_dict["user_type"] = db_user.user_type
        # Keys saved while this account was signed in to by passkey used to be
        # filed under its id, not its email.
        from ph_stocks_advisor.infra.user_keys import carry_over_saved_keys

        carry_over_saved_keys(repo, user_dict)
    except Exception:
        logger.exception("Failed to persist user record")

    begin_authenticated_session(user_dict, rotate_csrf=True)
    logger.info("Google user signed in: %s", user_dict.get("email"))

    next_url = _safe_redirect_url(session.pop("next_url", None))
    return redirect(next_url)


# ---------------------------------------------------------------------------
# Local dev user-type toggle
# ---------------------------------------------------------------------------


@auth_bp.route("/switch-type", methods=["POST"])
def switch_type():
    """Toggle user type between NORMAL (0) and ELEVATED (1).

    Only functional when OAuth is disabled (local development).
    """
    settings = get_settings()
    if settings.auth_enabled:
        return redirect(url_for("index"))

    current = session.get("dev_user_type", 0)
    session["dev_user_type"] = 0 if current == 1 else 1
    return redirect(_safe_redirect_url(_own_path(request.referrer)))


# ---------------------------------------------------------------------------
# Logout
# ---------------------------------------------------------------------------


@auth_bp.route("/logout")
def logout():
    """Sign the user out locally and redirect to the appropriate logout endpoint."""
    settings = get_settings()
    user = session.get("user")
    provider = user.get("provider") if isinstance(user, dict) else None
    clear_active_session(user, session.get(SESSION_TOKEN_KEY))
    session.clear()

    if not settings.auth_enabled:
        target_url = url_for("index")
    elif provider == "microsoft" and settings.entra_enabled:
        # If the user signed in via Microsoft, redirect to Entra's logout.
        target_url = (
            f"{settings.entra_authority}/oauth2/v2.0/logout?post_logout_redirect_uri={request.url_root.rstrip('/')}"
        )
    else:
        # Otherwise (Google or unknown), just redirect to the login page.
        target_url = url_for("auth.login")

    resp = make_response(redirect(target_url))
    resp.headers["Clear-Site-Data"] = '"cookies", "storage", "cache"'
    return resp
