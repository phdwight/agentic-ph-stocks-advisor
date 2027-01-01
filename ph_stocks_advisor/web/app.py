"""
Flask application factory and CLI entry point.

Single Responsibility: this module only handles HTTP routing and
request/response logic. Analysis is dispatched to a Celery worker
via the ``analyse_stock`` task; persistence uses the ``infra.repository``
abstraction.

Dependency Inversion: the web layer depends on the task queue
abstraction (Celery) rather than calling ``run_analysis`` directly,
enabling the worker to live in a separate container.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import time
import tomllib
from datetime import datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path

from flask import Flask, abort, g, jsonify, request, session
from markupsafe import Markup
from werkzeug.middleware.proxy_fix import ProxyFix

from ph_stocks_advisor.export.formatter import to_local
from ph_stocks_advisor.export.html import _body_to_html
from ph_stocks_advisor.infra import trading_calendar
from ph_stocks_advisor.infra.config import PLACEHOLDER_FLASK_SECRET_KEYS, _env, get_redis, get_repository, get_settings
from ph_stocks_advisor.web.auth import auth_bp, get_current_user
from ph_stocks_advisor.web.rate_limit import get_remaining as rl_get_remaining
from ph_stocks_advisor.web.rate_limit import release as rl_release
from ph_stocks_advisor.web.rate_limit import reserve as rl_reserve
from ph_stocks_advisor.web.runtime import (
    CUTOFF_HOUR_PHT,
    INFLIGHT_PREFIX,
    INFLIGHT_TASK_PREFIX,
    INFLIGHT_TTL,
    PHT,
    PORTFOLIO_INFLIGHT_PREFIX,
    WebDeps,
)

logger = logging.getLogger(__name__)


# Cache the resolved version so we don't re-read pyproject.toml on every
# request — the value is fixed for the lifetime of the process.
_VERSION_CACHE: str | None = None


def _read_pyproject_version() -> str | None:
    """Return the version declared in the repo's ``pyproject.toml``.

    The web footer must reflect the *current* source revision so that
    deployed releases always show their published version (e.g. when
    the installed egg-info lags behind ``pyproject.toml`` after a
    bump but before reinstall). Returns ``None`` when the file is not
    reachable (e.g. installed wheel without source layout).
    """
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh)
    except OSError, tomllib.TOMLDecodeError:
        return None
    project = data.get("project")
    if not isinstance(project, dict):
        return None
    version = project.get("version")
    return version if isinstance(version, str) and version else None


def _app_version() -> str:
    global _VERSION_CACHE
    if _VERSION_CACHE is not None:
        return _VERSION_CACHE
    # Prefer pyproject.toml (source of truth in the repo) so that the
    # footer matches the latest release even when the installed
    # distribution's metadata is stale.
    version = _read_pyproject_version()
    if version is None:
        try:
            version = _pkg_version("ph-stocks-advisor")
        except PackageNotFoundError:
            version = "dev"
    _VERSION_CACHE = version
    return version


# Cache-busting revision for static assets. A content hash (not the app
# version — that only bumps when a merge to ``main`` mints a tag, so it can
# stay identical across deploys and let CDN/browser caches serve stale CSS/JS). The hash
# changes exactly when any static file changes.
_ASSET_REV_CACHE: str | None = None


def _asset_rev() -> str:
    global _ASSET_REV_CACHE
    if _ASSET_REV_CACHE is not None:
        return _ASSET_REV_CACHE
    import hashlib

    digest = hashlib.sha256()
    static_dir = Path(__file__).resolve().parent / "static"
    try:
        for f in sorted(static_dir.rglob("*")):
            if f.is_file():
                digest.update(f.relative_to(static_dir).as_posix().encode())
                digest.update(f.read_bytes())
        rev = digest.hexdigest()[:10]
    except OSError:
        rev = _app_version()  # fall back to the version string
    _ASSET_REV_CACHE = rev
    return rev


# Last substantive revision of the disclaimer page — update when the text changes.
_DISCLAIMER_UPDATED = "26 July 2026"

# Backward-compatible aliases for constants owned by web.runtime.
_PHT = PHT
_CUTOFF_HOUR_PHT = CUTOFF_HOUR_PHT
_INFLIGHT_PREFIX = INFLIGHT_PREFIX
_INFLIGHT_TASK_PREFIX = INFLIGHT_TASK_PREFIX
_PORTFOLIO_INFLIGHT_PREFIX = PORTFOLIO_INFLIGHT_PREFIX
_INFLIGHT_TTL = INFLIGHT_TTL


def _last_cutoff() -> datetime:
    """Most recent trading-day 3:00 PM PHT close as UTC (skips weekends).

    Reports created on/after this instant are fresh. See
    :mod:`ph_stocks_advisor.infra.trading_calendar`.
    """
    return trading_calendar.last_trading_close()


def _next_cutoff() -> datetime:
    """Next trading-day 3:00 PM PHT close as UTC."""
    return trading_calendar.next_trading_close()


def _is_past_cutoff() -> bool:
    """Return True unless today is a trading day that has not closed yet.

    Weekends and holidays count as past the cutoff all day: the latest close
    is final, and there is no 3 PM event left to wait for.
    """
    now = datetime.now(tz=_PHT)
    return now.hour >= _CUTOFF_HOUR_PHT or not trading_calendar.is_trading_day(now.date())


def _cutoff_label() -> str:
    """Human label for when the next fresh run becomes available.

    e.g. ``"after today's 3:00 PM PHT close"`` or ``"after Monday's \u2026"`` \u2014
    trading-day aware, so on a Friday evening it points to Monday.
    """
    return trading_calendar.next_close_label()


def _is_report_fresh(record, cutoff: datetime | None = None) -> bool:
    """Return True if *record* was generated on or after the latest trading close."""
    created_at = getattr(record, "created_at", None) if record is not None else None
    if created_at is None:
        return False
    ref = cutoff if cutoff is not None else _last_cutoff()
    return created_at >= ref


def _verdict_chip(record) -> dict:
    """Label + CSS class for a verdict chip (sidebar / marquee / history).

    Prefers the score band so chips always agree with the report's scale
    (e.g. a 43 shows WAIT, not the binary NOT BUY); legacy rows without a
    score keep the old binary label.
    """
    from ph_stocks_advisor.data.models import score_band

    if isinstance(record, dict):
        score = record.get("score")
        verdict = (record.get("verdict") or "").upper()
    else:
        score = getattr(record, "score", None)
        verdict = (getattr(record, "verdict", "") or "").upper()
    if score is not None:
        band = score_band(score)
        if band in ("BUY", "STRONG BUY"):
            cls = "buy"
        elif band == "WAIT":
            cls = "wait"
        else:
            cls = "avoid"
        return {"label": band, "cls": cls}
    # Legacy rows display the friendlier imperative too; the stored
    # enum value stays "NOT BUY".
    label = "BUY" if verdict == "BUY" else "DON'T BUY"
    return {"label": label, "cls": "buy" if verdict == "BUY" else "not-buy"}


# Largest request body accepted (forms and small JSON objects only).
_MAX_REQUEST_BYTES = 1024 * 1024
# Pause between a starting worker's attempts to reach the session Redis.
_SESSION_REDIS_RETRY_SECONDS = 2


def create_app() -> Flask:
    """Application factory — returns a configured Flask instance."""
    settings = get_settings()

    # Fail fast if a publicly known secret key is used with auth enabled.
    if settings.auth_enabled and settings.flask_secret_key.strip() in PLACEHOLDER_FLASK_SECRET_KEYS:
        raise RuntimeError(
            "FLASK_SECRET_KEY must be changed from its placeholder value "
            "when authentication is enabled.  Set a strong random "
            "value via the FLASK_SECRET_KEY environment variable."
        )

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config["SECRET_KEY"] = settings.flask_secret_key
    # Only mark the session cookie as Secure when running behind HTTPS
    # (i.e. when an identity provider is configured and not using plain-HTTP
    # localhost WebAuthn).  Local dev runs on plain HTTP so a Secure cookie
    # would be silently dropped by the browser/client, preventing session
    # persistence (e.g. CSRF token or elevated-mode toggle).
    app.config["SESSION_COOKIE_SECURE"] = settings.auth_enabled and not (
        settings.passkey_enabled and settings.webauthn_origin.startswith("http://")
    )
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    # Cache static assets in browsers for 1 hour; reduces load at scale.
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 3600
    # Every request body here is a short form or JSON object. Without a cap,
    # anyone could make a worker read and parse an arbitrarily large upload.
    app.config["MAX_CONTENT_LENGTH"] = _MAX_REQUEST_BYTES

    # Try server-side Redis sessions.  If Redis is unreachable fall back
    # to the default signed-cookie sessions (safe now that we no longer
    # store the large MSAL token cache in the session).
    #
    # Not when sign-in is on and a Redis URL was configured, though: each
    # Gunicorn worker runs this on its own, so one that starts during a Redis
    # blip would keep cookie sessions for life while its siblings use Redis,
    # and users would be signed in on one worker and guests on the next. That
    # worker waits for Redis instead. (It must not raise: Gunicorn treats a
    # worker that fails to boot as fatal and stops every other worker too.)
    redis_required = settings.auth_enabled and bool(os.environ.get("REDIS_URL", "").strip())
    try:
        from ph_stocks_advisor.infra.config import get_redis_raw

        session_redis = get_redis_raw()
        while True:
            try:
                session_redis.ping()
                break
            except Exception:
                if not redis_required:
                    raise
                logger.error(
                    "Redis (REDIS_URL) is unreachable. Sign-in sessions are stored there; retrying in %d s.",
                    _SESSION_REDIS_RETRY_SECONDS,
                )
                time.sleep(_SESSION_REDIS_RETRY_SECONDS)
        app.config["SESSION_TYPE"] = "redis"
        app.config["SESSION_PERMANENT"] = False
        app.config["SESSION_REDIS"] = session_redis
        from flask_session import Session

        Session(app)
        logger.info("Server-side Redis sessions enabled.")
    except Exception:
        if redis_required:
            raise
        logger.warning("Redis unavailable for sessions — using signed-cookie sessions.")

    # Create the schema now rather than leaving it to whichever request
    # happens to touch the repository first.  On a brand-new database that
    # window leaves the tables missing, and anything else reading them —
    # the Adminer panel, a passkey registration — fails with
    # UndefinedTable until an unrelated request wanders in.
    #
    # Non-fatal by design: if the database is unreachable at boot the app
    # still starts (degraded, as /healthz will report) and the existing
    # lazy path re-attempts initialisation on the next request.
    try:
        get_repository()
        logger.info("Database schema initialised.")
    except Exception as exc:
        logger.warning(
            "Database unreachable at startup — schema init deferred to first request: %s",
            exc,
        )

    # Trust reverse-proxy headers (Azure Container Apps, nginx, etc.)
    # so that request.url_root uses https:// when behind TLS termination.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)  # type: ignore[assignment]

    # Verdict chips (sidebar / marquee / history) prefer the score band.
    app.jinja_env.globals["verdict_chip"] = _verdict_chip
    app.jinja_env.globals["disclaimer_updated"] = _DISCLAIMER_UPDATED

    # Build explicit runtime dependencies (dynamic lambdas preserve module-level test patches).
    deps = WebDeps(
        get_settings=lambda: get_settings(),
        get_repository=lambda: get_repository(),
        get_redis=lambda: get_redis(),
        is_market_open=lambda: trading_calendar.is_market_open(),
        next_close_label=lambda: trading_calendar.next_close_label(),
        next_trading_close=lambda: trading_calendar.next_trading_close(),
        is_past_cutoff=lambda: _is_past_cutoff(),
        last_cutoff=lambda: _last_cutoff(),
        next_cutoff=lambda: _next_cutoff(),
        cutoff_label=lambda: _cutoff_label(),
        is_report_fresh=lambda record, cutoff=None: _is_report_fresh(record, cutoff),
        app_version=lambda: _app_version(),
        asset_rev=lambda: _asset_rev(),
        render_markdown_html=lambda text: _body_to_html(text),
        reserve_quota=lambda r, uid, lim: rl_reserve(r, uid, lim),
        release_quota=lambda r, uid: rl_release(r, uid),
        get_remaining_quota=lambda r, uid, lim: rl_get_remaining(r, uid, lim),
    )

    # Register domain blueprints and route groups.
    app.register_blueprint(auth_bp)
    from ph_stocks_advisor.web.analysis_routes import register_analysis_routes
    from ph_stocks_advisor.web.llm_keys_routes import create_llm_keys_blueprint
    from ph_stocks_advisor.web.meta_routes import register_meta_routes
    from ph_stocks_advisor.web.passkey import passkey_bp
    from ph_stocks_advisor.web.portfolio_routes import create_portfolio_blueprint

    app.register_blueprint(passkey_bp)
    app.register_blueprint(create_portfolio_blueprint(deps))
    app.register_blueprint(create_llm_keys_blueprint(deps))

    # ------------------------------------------------------------------
    # Security headers (CWE-693)
    # ------------------------------------------------------------------

    @app.after_request
    def _set_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), microphone=()")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        # CSP: disallow plugins, base-tag hijacking, and offsite form posts;
        # keep inline styles while blocking inline scripts.
        response.headers.setdefault(
            "Content-Security-Policy",
            (
                "default-src 'self'; "
                "script-src 'self'; "
                "object-src 'none'; "
                "base-uri 'none'; "
                "form-action 'self'; "
                "worker-src 'self'; "
                "manifest-src 'self'; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src 'self' https://fonts.gstatic.com; "
                "img-src 'self' data:; "
                "connect-src 'self'; "
                "frame-ancestors 'self'"
            ),
        )
        if settings.auth_enabled:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        if getattr(g, "_clear_storage_on_eviction", False):
            response.headers.setdefault("Clear-Site-Data", '"storage"')
        return response

    # ------------------------------------------------------------------
    # Single active session per user (last-login-wins)
    # ------------------------------------------------------------------
    # Runs BEFORE CSRF protection so an evicted device making a POST/API
    # call receives a clean 401 ``session_revoked`` response (and redirect
    # to /auth/login with the explanation banner) instead of a generic 403.
    from ph_stocks_advisor.web.session_guard import (
        SESSION_REVOKED_MESSAGE,
        SESSION_TOKEN_KEY,
        SessionStoreUnavailableError,
        consume_revoked_cookie_sid,
        is_session_active,
        wants_json_response,
    )

    @app.errorhandler(SessionStoreUnavailableError)
    def _handle_session_store_unavailable(_exc: SessionStoreUnavailableError):
        msg = "Session verification is temporarily unavailable. Please try again shortly."
        if wants_json_response():
            return jsonify({"error": msg}), 503
        return msg, 503

    _SESSION_CHECK_SKIP_ENDPOINTS: set[str | None] = {
        None,
        "static",
        "healthz",
        "manifest",
        "service_worker",
        "offline",
        "version_json",
    }
    _AUTH_PASSTHROUGH_ENDPOINTS: set[str | None] = {
        "auth.login",
        "auth.signin",
        "auth.callback",
        "auth.google_signin",
        "auth.google_callback",
        "auth.logout",
    }

    @app.before_request
    def _enforce_single_session():
        from flask import redirect, url_for

        if not get_settings().auth_enabled:
            return None
        if request.endpoint in _SESSION_CHECK_SKIP_ENDPOINTS or request.path.startswith("/static/"):
            return None

        revoked = False

        user = session.get("user")
        if user is not None:
            if not is_session_active(user, session.get(SESSION_TOKEN_KEY)):
                revoked = True
                session.clear()
        elif consume_revoked_cookie_sid(consume=True):
            revoked = True

        if not revoked:
            return None

        g._clear_storage_on_eviction = True

        if request.endpoint == "auth.login":
            g._session_revoked = True
            return None
        if request.endpoint in ("auth.callback", "auth.google_callback"):
            session["login_prompt"] = SESSION_REVOKED_MESSAGE
            return None
        if request.endpoint in _AUTH_PASSTHROUGH_ENDPOINTS:
            return None

        revoked_login_url = url_for("auth.login", revoked="1")
        if wants_json_response():
            return (
                jsonify(
                    {
                        "error": SESSION_REVOKED_MESSAGE,
                        "status": "login_required",
                        "session_revoked": True,
                        "login_url": revoked_login_url,
                    }
                ),
                401,
            )

        session["login_prompt"] = SESSION_REVOKED_MESSAGE
        if request.method == "GET":
            session["next_url"] = request.full_path.rstrip("?")
        return redirect(revoked_login_url)

    # ------------------------------------------------------------------
    # CSRF protection (CWE-352)
    # ------------------------------------------------------------------
    # Routes that are safe to exempt (no user state change, or have
    # their own protection like OAuth state params).
    _CSRF_EXEMPT_ENDPOINTS: set[str | None] = {
        "healthz",
        "auth.callback",
        "auth.google_callback",
        "auth.switch_type",
    }

    def _generate_csrf_token() -> str:
        """Return the CSRF token for the current session, creating one if needed."""
        if "_csrf_token" not in session:
            session["_csrf_token"] = secrets.token_hex(32)
        return session["_csrf_token"]

    @app.before_request
    def _csrf_protect():
        """Validate CSRF token on state-changing requests.

        Checks the ``X-CSRFToken`` header first (used by ``fetch()``
        calls), then falls back to a ``csrf_token`` form field.
        """
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        if request.endpoint in _CSRF_EXEMPT_ENDPOINTS:
            return None
        # When auth is disabled (local dev), skip CSRF enforcement.
        if not settings.auth_enabled:
            return None

        # The header first: the body is only parsed for callers that put the
        # token there, not for every request that arrives without one.
        token = request.headers.get("X-CSRFToken")
        if not token and session.get("_csrf_token"):
            json_body = request.get_json(silent=True) if request.is_json else None
            token = (request.form.get("csrf_token") if request.form else None) or (
                json_body.get("csrf_token") if isinstance(json_body, dict) else None
            )
        expected_token = session.get("_csrf_token")
        csrf_ok = False
        if isinstance(token, str) and token and isinstance(expected_token, str) and expected_token:
            try:
                csrf_ok = hmac.compare_digest(token.encode("utf-8"), expected_token.encode("utf-8"))
            except UnicodeEncodeError:
                csrf_ok = False
        if not csrf_ok:
            logger.warning("CSRF validation failed for %s %s", request.method, request.path)
            # fetch()/JSON callers can't render an HTML 403, so a generic
            # front-end fallback misreports the real cause (e.g. a dropped
            # session cookie shows as "couldn't send the code"). Answer JSON
            # requests with an actionable message; keep HTML abort otherwise.
            wants_json = request.is_json or "application/json" in (request.headers.get("Accept") or "")
            if wants_json:
                return jsonify({"error": "Your session expired. Refresh the page and try again."}), 403
            abort(403)
        return None

    app.add_template_filter(to_local, "to_local")

    @app.template_filter("md_to_html")
    def md_to_html_filter(text: str) -> Markup:
        """Convert light-markdown section body to formatted HTML."""
        return Markup(_body_to_html(text))  # noqa: S704

    @app.context_processor
    def inject_user():
        """Make ``current_user``, ``auth_enabled``, ``csrf_token``,
        ``active_llm_provider``, and ``app_version`` available in every template."""
        user = get_current_user()
        active_llm_provider: str | None = None
        if user is not None:
            try:
                from ph_stocks_advisor.infra.user_keys import get_active_user_llm_provider, user_key_owner

                active_llm_provider = get_active_user_llm_provider(get_repository(), user_key_owner(user))
            except Exception:
                active_llm_provider = None
        return {
            "current_user": user,
            "auth_enabled": get_settings().auth_enabled,
            "csrf_token": _generate_csrf_token,
            "active_llm_provider": active_llm_provider,
            "app_version": _app_version(),
            "asset_rev": _asset_rev(),
        }

    @app.context_processor
    def inject_sidebar_history():
        """Provide a date-grouped list of recently analysed tickers for the
        sidebar shown on every page."""
        try:
            user = get_current_user()
            if not user:
                return {"sidebar_history": []}
            repo = get_repository()
            if user.get("email"):
                records = repo.list_user_symbols(user_id=user["email"], limit=30)
            else:
                records = repo.list_recent_symbols(limit=30)
        except Exception:
            return {"sidebar_history": []}

        grouped: list[dict] = []
        current_key: str | None = None
        for r in records:
            created = getattr(r, "created_at", None)
            if created is None:
                continue
            created = to_local(created)
            day_key = created.strftime("%Y-%m-%d")
            if day_key != current_key:
                grouped.append({"date": created, "stocks": []})
                current_key = day_key
            grouped[-1]["stocks"].append(r)
        return {"sidebar_history": grouped}

    register_meta_routes(app, deps)
    register_analysis_routes(app, deps)

    return app


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

# Default Gunicorn tuning — can be overridden via environment variables.
_DEFAULT_WORKERS = 4
_DEFAULT_THREADS = 2
_DEFAULT_WORKER_CLASS = "ph_stocks_advisor.web.worker.GeventWorkerNoSSL"


def main() -> None:
    """Start the web server.

    * **Production** (default): launches Gunicorn with sensible defaults.
      Tuning knobs via environment variables:

      - ``WEB_WORKERS``      — number of worker processes (default: 4)
      - ``WEB_THREADS``      — threads per worker, gthread only (default: 2)
      - ``WEB_WORKER_CLASS``  — Gunicorn worker class
        (default: ``ph_stocks_advisor.web.worker.GeventWorkerNoSSL``)
      - ``WEB_WORKER_CONNECTIONS`` — max simultaneous clients per worker,
        gevent only (default: 1000)
      - ``WEB_TIMEOUT``      — worker timeout in seconds (default: 120)

    * **Development** (``--debug``): falls back to Flask's built-in
      Werkzeug server with auto-reload.
    """
    import argparse

    from ph_stocks_advisor.infra.logging import LOG_FORMAT_GUNICORN_ACCESS, configure_logging

    configure_logging()

    parser = argparse.ArgumentParser(description="PH Stocks Advisor Web UI")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind to")
    parser.add_argument("--port", type=int, default=5000, help="Port to bind to")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode")
    args = parser.parse_args()

    if args.debug:
        # Development: use Flask's built-in server with auto-reload.
        logger.warning("Running in DEBUG mode with Werkzeug interactive debugger. Never use --debug in production.")
        app = create_app()
        app.run(host=args.host, port=args.port, debug=True)
    else:
        # Production: launch Gunicorn.
        from gunicorn.app.wsgiapp import WSGIApplication  # noqa: WPS433

        workers = _env("WEB_WORKERS", str(_DEFAULT_WORKERS))
        threads = _env("WEB_THREADS", str(_DEFAULT_THREADS))
        worker_class = _env("WEB_WORKER_CLASS", _DEFAULT_WORKER_CLASS)
        timeout = _env("WEB_TIMEOUT", "120")
        worker_connections = _env("WEB_WORKER_CONNECTIONS", "1000")

        # Gunicorn reads sys.argv — replace it with our own flags.
        import sys

        sys.argv = [
            "gunicorn",
            "--bind",
            f"{args.host}:{args.port}",
            "--workers",
            workers,
            "--worker-class",
            worker_class,
            "--timeout",
            timeout,
            "--worker-connections",
            worker_connections,
            "--access-logfile",
            "-",
            "--error-logfile",
            "-",
            "--access-logformat",
            LOG_FORMAT_GUNICORN_ACCESS,
            "ph_stocks_advisor.web.app:create_app()",
        ]

        # --threads is only relevant for gthread workers.
        if worker_class == "gthread":
            sys.argv.insert(-1, "--threads")
            sys.argv.insert(-1, threads)
        WSGIApplication("%(prog)s [OPTIONS] [APP_MODULE]").run()


if __name__ == "__main__":
    main()
