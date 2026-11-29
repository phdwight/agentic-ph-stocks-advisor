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

import json
import logging
import secrets
import tomllib
import uuid
from datetime import UTC, datetime, timedelta, timezone
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from markupsafe import Markup
from werkzeug.middleware.proxy_fix import ProxyFix

from ph_stocks_advisor.export.formatter import (
    DATA_SOURCES,
    DISCLAIMER,
    format_timestamp,
    parse_sections,
)
from ph_stocks_advisor.export.html import _body_to_html
from ph_stocks_advisor.infra import trading_calendar
from ph_stocks_advisor.infra.config import get_redis, get_repository, get_settings
from ph_stocks_advisor.web.auth import auth_bp, get_current_user, login_required
from ph_stocks_advisor.web.rate_limit import get_remaining as rl_get_remaining
from ph_stocks_advisor.web.rate_limit import release as rl_release
from ph_stocks_advisor.web.rate_limit import reserve as rl_reserve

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
# version — that only bumps on GitHub Releases, so it can stay identical
# across deploys and let CDN/browser caches serve stale CSS/JS). The hash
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

# Philippine Stock Exchange timezone (UTC+8).
_PHT = timezone(timedelta(hours=8))
# Daily cutoff hour in PHT — reports generated before this are stale.
_CUTOFF_HOUR_PHT = 15  # 3:00 PM

# Redis key prefix for in-flight analysis dedup locks.
_INFLIGHT_PREFIX = "analysis:inflight:"
# Reverse mapping: task_id -> symbol, for O(1) cancel lookup.
_INFLIGHT_TASK_PREFIX = "analysis:task:"
# Portfolio in-flight lock: portfolio:inflight:{user}:{symbol} -> task_id
_PORTFOLIO_INFLIGHT_PREFIX = "portfolio:inflight:"
# How long the lock lives before auto-expiring (seconds).
_INFLIGHT_TTL = 10 * 60  # 10 minutes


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
    """Return True if the current PHT time is at or past the 3 PM close hour."""
    return datetime.now(tz=_PHT).hour >= _CUTOFF_HOUR_PHT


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


def create_app() -> Flask:
    """Application factory — returns a configured Flask instance."""
    settings = get_settings()

    # Fail fast if the default secret key is used with auth enabled.
    _DEFAULT_SECRET = "ph-stocks-advisor-change-me-in-production"
    if settings.auth_enabled and settings.flask_secret_key == _DEFAULT_SECRET:
        raise RuntimeError(
            "FLASK_SECRET_KEY must be changed from its default value "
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

    # Try server-side Redis sessions.  If Redis is unreachable fall back
    # to the default signed-cookie sessions (safe now that we no longer
    # store the large MSAL token cache in the session).
    try:
        from ph_stocks_advisor.infra.config import get_redis_raw

        session_redis = get_redis_raw()
        session_redis.ping()
        app.config["SESSION_TYPE"] = "redis"
        app.config["SESSION_PERMANENT"] = False
        app.config["SESSION_REDIS"] = session_redis
        from flask_session import Session

        Session(app)
        logger.info("Server-side Redis sessions enabled.")
    except Exception:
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

    # Register the Entra ID authentication blueprint.
    app.register_blueprint(auth_bp)
    from ph_stocks_advisor.web.passkey import passkey_bp

    app.register_blueprint(passkey_bp)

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
        return response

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

        token = (
            request.headers.get("X-CSRFToken")
            or (request.form.get("csrf_token") if request.form else None)
            or ((request.get_json(silent=True) or {}).get("csrf_token") if request.is_json else None)
        )
        if not token or token != session.get("_csrf_token"):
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

    @app.template_filter("md_to_html")
    def md_to_html_filter(text: str) -> Markup:
        """Convert light-markdown section body to formatted HTML."""
        return Markup(_body_to_html(text))  # noqa: S704

    @app.context_processor
    def inject_user():
        """Make ``current_user``, ``auth_enabled``, ``csrf_token``, and
        ``app_version`` available in every template."""
        return {
            "current_user": get_current_user(),
            "auth_enabled": get_settings().auth_enabled,
            "csrf_token": _generate_csrf_token,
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
            day_key = created.strftime("%Y-%m-%d")
            if day_key != current_key:
                grouped.append({"date": created, "stocks": []})
                current_key = day_key
            grouped[-1]["stocks"].append(r)
        return {"sidebar_history": grouped}

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    def _version_payload() -> dict[str, str]:
        return {"version": _app_version(), "asset_rev": _asset_rev()}

    @app.route("/version.json")
    def version_json():
        """Machine-readable version (monitoring, CI, deploy smoke-checks).

        Single source at runtime: the same ``_app_version()`` the footer
        renders, read from the shipped ``pyproject.toml``. CI verifies that
        this matches the image tag and the git tag after every publish, so
        the three can never drift.
        """
        return jsonify(_version_payload())

    @app.route("/version")
    def version():
        """Version page — HTML for browsers, JSON for API clients.

        Content-negotiated so one URL serves both: a browser (which asks for
        ``text/html``) gets the readable page; ``curl``/monitoring gets JSON,
        preserving the existing machine contract.
        """
        # HTML only when the client EXPLICITLY prefers it over JSON. A browser
        # sends "text/html,...,*/*;q=0.8" (html 1.0 > json 0.8) and gets the
        # page; bare `curl` sends "*/*" (both 1.0, not strictly greater) and
        # keeps getting JSON, so scripted checks and monitoring never break.
        accept = request.accept_mimetypes
        if accept.quality("text/html") <= accept.quality("application/json"):
            return jsonify(_version_payload())
        return render_template(
            "version.html",
            asset_rev=_asset_rev(),
            image_ref=f"ghcr.io/phdwight/agentic-ph-stocks-advisor:{_app_version()}",
        )

    @app.route("/disclaimer")
    def disclaimer():
        """Public disclaimer / terms-of-use page.

        Deliberately reachable without authentication — a user must be able to
        read the terms before signing in or running anything.
        """
        return render_template("disclaimer.html")

    @app.route("/offline")
    def offline():
        """Public offline fallback shell pre-cached by the PWA service worker."""
        return render_template("offline.html")

    @app.route("/manifest.webmanifest")
    def manifest():
        """Web App Manifest enabling standalone PWA installation."""
        rev = _asset_rev()
        shortcut_icon = {"src": f"/static/icons/icon-192.png?v={rev}", "sizes": "192x192", "type": "image/png"}
        payload = {
            "id": "/",
            "name": "PH Stocks Advisor",
            "short_name": "PH Stocks",
            "description": (
                "Multi-agent AI equity research, valuation, dividend, and risk verdicts "
                "for Philippine Stock Exchange (PSE) stocks."
            ),
            "start_url": "/?source=pwa",
            "scope": "/",
            "display": "standalone",
            "display_override": ["standalone", "minimal-ui"],
            "orientation": "portrait-primary",
            "background_color": "#f8fafc",
            "theme_color": "#0d9488",
            "categories": ["finance", "business", "productivity"],
            "icons": [
                {
                    "src": f"/static/icons/icon-192.png?v={rev}",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": f"/static/icons/icon-512.png?v={rev}",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": f"/static/icons/icon-maskable-512.png?v={rev}",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "maskable",
                },
                {
                    "src": f"/static/icons/icon.svg?v={rev}",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any",
                },
            ],
            "shortcuts": [
                {
                    "name": "Search PSE Stock",
                    "short_name": "Search",
                    "description": "Jump straight to ticker analysis",
                    "url": "/?focus=search",
                    "icons": [shortcut_icon],
                },
                {
                    "name": "Disclaimer & Terms",
                    "short_name": "Disclaimer",
                    "description": "Read methodology and disclaimer",
                    "url": "/disclaimer",
                    "icons": [shortcut_icon],
                },
            ],
        }
        resp = Response(json.dumps(payload), mimetype="application/manifest+json")
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

    @app.route("/sw.js")
    def service_worker():
        """Root-scoped PWA Service Worker stamped with the static asset hash."""
        rev = _asset_rev()
        sw_path = Path(__file__).resolve().parent / "static" / "sw.js"
        body = sw_path.read_text(encoding="utf-8")
        script = f'const ASSET_REV = "{rev}";\n{body}'
        resp = Response(script, mimetype="application/javascript")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp

    @app.route("/healthz")
    def healthz():
        """Heartbeat endpoint for liveness / readiness probes.

        Returns 200 with per-dependency status when the service is
        operational.  Returns 503 if any critical dependency (Redis,
        database) is unreachable — this lets orchestrators (Docker,
        Azure Container Apps) detect and restart unhealthy replicas.
        """
        checks: dict[str, str] = {}
        healthy = True

        # ── Redis ────────────────────────────────────────────────────
        try:
            r = get_redis()
            r.ping()
            checks["redis"] = "ok"
        except Exception:
            checks["redis"] = "error"
            healthy = False

        # ── Database ─────────────────────────────────────────────────
        try:
            repo = get_repository()
            repo.list_recent_symbols(limit=1)

            checks["database"] = "ok"
        except Exception:
            checks["database"] = "error"
            healthy = False

        status_code = 200 if healthy else 503
        return jsonify({"status": "healthy" if healthy else "unhealthy", "checks": checks}), status_code

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    _ANON_RECENT_LIMIT = 5

    def _is_recent_public_symbol(repo, symbol: str) -> bool:
        """Return True if *symbol* is among the top ``_ANON_RECENT_LIMIT`` recently analysed tickers."""
        target = symbol.upper()
        return any(r.symbol.upper() == target for r in repo.list_recent_symbols(limit=_ANON_RECENT_LIMIT))

    def _guest_login_redirect(repo, symbol: str | None, *, has_report: bool):
        """Return a redirect to ``/auth/login`` if a guest cannot view *symbol*, else ``None``."""
        if not settings.auth_enabled or get_current_user() is not None:
            return None
        if has_report and symbol and _is_recent_public_symbol(repo, symbol):
            return None
        session["next_url"] = request.url
        session["login_prompt"] = (
            f"Please sign in to view {symbol}. Guest access is limited to the "
            f"{_ANON_RECENT_LIMIT} most recently analysed stocks."
            if has_report and symbol
            else "Please sign in to analyse a new stock."
        )
        return redirect(url_for("auth.login"))

    @app.route("/")
    def index():
        """Landing page with the analysis form and user's analysed stocks.

        Authenticated users see only the stocks they have previously
        requested.  Unauthenticated users see the top 5 recently
        analysed symbols.  Anonymous local-dev users (auth disabled)
        see all recent symbols.
        """
        repo = get_repository()
        try:
            user = get_current_user()
            if user and user.get("email"):
                recent = repo.list_user_symbols(user_id=user["email"], limit=50)
            elif user:
                recent = repo.list_recent_symbols(limit=50)
            else:
                recent = repo.list_recent_symbols(limit=_ANON_RECENT_LIMIT)
        except Exception:
            recent = []
        return render_template(
            "index.html",
            recent_stocks=recent,
            market_open=trading_calendar.is_market_open(),
            next_close_label=trading_calendar.next_close_label(),
        )

    def _track_user_symbol(user: dict | None, symbol: str) -> None:
        """Best-effort association of *symbol* with the signed-in user's history."""
        if user and user.get("email"):
            try:
                get_repository().add_user_symbol(user["email"], symbol)
            except Exception:
                logger.debug("Failed to record user-symbol link.")

    @app.route("/analyse", methods=["POST"])
    def analyse():
        """Check for a fresh cached report; dispatch to Celery if stale/missing."""
        from ph_stocks_advisor.infra.repository import UserType
        from ph_stocks_advisor.web.tasks import analyse_stock

        symbol = (request.form.get("symbol") or "").strip().upper().replace(".PS", "")
        if not symbol:
            return jsonify({"error": "Symbol is required"}), 400

        # When triggered by clicking an existing report link, we refresh only
        # if the report is stale AND conditions permit a new run; otherwise we
        # serve the existing report rather than surfacing cooldown/quota errors.
        refresh_stale = (request.form.get("refresh_stale") or "").strip().lower() in ("1", "true", "yes")

        # Determine if the current user has elevated privileges.
        user = get_current_user()
        is_elevated = (user or {}).get("user_type", 0) == UserType.ELEVATED

        # Check for a recent report (generated after last 3 PM PHT cutoff).
        # Elevated users bypass the multi-day cache but are still subject
        # to a per-stock daily cooldown (one analysis per trading day).
        repo = get_repository()
        record = repo.get_latest_by_symbol(symbol)

        # Unauthenticated users may only view a report when the ticker is
        # among the 5 most recently analysed stocks; any other existing or
        # unanalysed ticker requires sign-in.
        if settings.auth_enabled and user is None:
            if record is not None and _is_recent_public_symbol(repo, symbol):
                return jsonify(
                    {
                        "status": "cached",
                        "symbol": symbol,
                        "report_id": record.id,
                    }
                )
            session["next_url"] = url_for("report", symbol=symbol) if record is not None else url_for("index")
            error_msg = (
                f"Please sign in to view {symbol}. Guest access is limited to the "
                f"{_ANON_RECENT_LIMIT} most recently analysed stocks."
                if record is not None
                else "Please sign in to analyse a new stock."
            )
            session["login_prompt"] = error_msg
            login_url = url_for("auth.login")
            wants_html = (
                not request.is_json
                and "X-CSRFToken" not in request.headers
                and request.accept_mimetypes.quality("text/html") > request.accept_mimetypes.quality("application/json")
            )
            if wants_html:
                return redirect(login_url)
            return jsonify(
                {
                    "status": "login_required",
                    "login_url": login_url,
                    "symbol": symbol,
                    "error": error_msg,
                }
            ), 401

        if record and record.created_at:
            cutoff = _last_cutoff()

            if _is_report_fresh(record, cutoff):
                if is_elevated and not refresh_stale:
                    # Elevated cooldown on explicit re-analysis: already analysed since last 3 PM PHT.
                    reset_at = _next_cutoff()
                    logger.info(
                        "Elevated cooldown: %s already analysed since %s, next window %s.",
                        symbol,
                        cutoff.isoformat(),
                        reset_at.isoformat(),
                    )
                    return jsonify(
                        {
                            "error": (f"{symbol} was already analysed today. You can re-analyse {_cutoff_label()}."),
                            "reset_at": reset_at.isoformat(),
                            "report_id": record.id,
                            "symbol": symbol,
                        }
                    ), 429

                # Fresh report exists — serve cached (normal users always; elevated
                # users when opening a report link via refresh_stale).
                logger.info(
                    "Fresh report found for %s (since %s), serving cached.",
                    symbol,
                    cutoff.isoformat(),
                )
                _track_user_symbol(user, symbol)
                return jsonify(
                    {
                        "status": "cached",
                        "symbol": symbol,
                        "report_id": record.id,
                    }
                )

        # If record exists here, it was created before the latest trading close (stale).
        had_stale_report = record is not None

        # A new run is warranted (report is stale or missing), but the PSE
        # session is live — no runs during 9 AM–3 PM PHT. Serve the most
        # recent report if we have one (the report page notes it's pre-close);
        # otherwise a fresh analysis becomes available after today's close.
        if trading_calendar.is_market_open():
            if record is not None:
                _track_user_symbol(user, symbol)
                return jsonify({"status": "cached", "symbol": symbol, "report_id": record.id})
            return jsonify(
                {
                    "error": (
                        f"The market is open (9 AM–3 PM PHT). A fresh analysis for {symbol} "
                        f"will be available {trading_calendar.next_close_label()}."
                    ),
                    "reset_at": trading_calendar.next_trading_close().isoformat(),
                    "symbol": symbol,
                }
            ), 425

        # No fresh report — claim the in-flight dedup lock ATOMICALLY.
        # When several users ask for the same symbol at once, exactly one
        # request may dispatch a run; the rest join the winner's task and
        # stream its progress (same result, no duplicate token spend).
        # SET NX is the claim — unlike a GET-then-SET sequence it cannot
        # race. The task id is generated up-front so the lock value is
        # final from the moment the claim lands (no placeholder state).
        r = get_redis()
        inflight_key = f"{_INFLIGHT_PREFIX}{symbol}"
        my_task_id = str(uuid.uuid4())
        if not r.set(inflight_key, my_task_id, nx=True, ex=_INFLIGHT_TTL):
            existing_task_id = r.get(inflight_key)
            if existing_task_id:
                logger.info(
                    "In-flight analysis found for %s (task %s), joining.",
                    symbol,
                    existing_task_id,
                )
                # The joiner asked for this ticker too — track it for them.
                _track_user_symbol(user, symbol)
                joined_payload: dict[str, object] = {
                    "status": "joined",
                    "symbol": symbol,
                    "task_id": existing_task_id,
                }
                if had_stale_report:
                    joined_payload["stale_refresh"] = True
                return jsonify(joined_payload)
            # Rare: the lock vanished between the failed claim and the read —
            # the in-flight run just finished (or was cancelled). If it saved
            # a report, serve that; otherwise let the user retry.
            finished = repo.get_latest_by_symbol(symbol)
            if finished and finished.id:
                return jsonify({"status": "cached", "symbol": symbol, "report_id": finished.id})
            return jsonify({"error": f"{symbol} just finished processing — please try again."}), 409

        # --- Per-user daily rate limit (atomic reserve) ----------------
        # Elevated users are exempt from the daily analysis limit.
        user_id = (user or {}).get("email", "anonymous")
        if not is_elevated:
            allowed, count = rl_reserve(r, user_id, settings.daily_analysis_limit)
            if not allowed:
                # We hold the inflight claim but won't run — release it so
                # another user's request for this symbol can proceed.
                r.delete(inflight_key)
                if refresh_stale and record is not None:
                    logger.info(
                        "User %s at daily analysis limit (%d/%d); serving stale report for %s.",
                        user_id,
                        count,
                        settings.daily_analysis_limit,
                        symbol,
                    )
                    _track_user_symbol(user, symbol)
                    return jsonify(
                        {
                            "status": "cached",
                            "symbol": symbol,
                            "report_id": record.id,
                        }
                    )
                logger.warning(
                    "User %s exceeded daily analysis limit (%d/%d).",
                    user_id,
                    count,
                    settings.daily_analysis_limit,
                )
                next_reset = _next_cutoff()
                return jsonify(
                    {
                        "error": (
                            f"Daily analysis limit reached ({settings.daily_analysis_limit} per day). "
                            f"Your quota resets {_cutoff_label()}."
                        ),
                        "reset_at": next_reset.isoformat(),
                    }
                ), 429

        # Dispatch analysis to the Celery worker under the pre-generated
        # task id (the one already stored in the inflight lock, so joiners
        # stream the right task). If dispatch fails, release both the
        # claim and the reserved quota slot — nothing ran.
        try:
            analyse_stock.apply_async(args=[symbol], kwargs={"user_id": user_id}, task_id=my_task_id)
        except Exception:
            r.delete(inflight_key)
            if not is_elevated:
                rl_release(r, user_id)
            raise

        # Reverse mapping for O(1) cancel lookup (avoids scan_iter)
        r.set(f"{_INFLIGHT_TASK_PREFIX}{my_task_id}", symbol, ex=_INFLIGHT_TTL)

        # Track symbol for the current user.
        _track_user_symbol(user, symbol)

        started_payload: dict[str, object] = {
            "status": "started",
            "symbol": symbol,
            "task_id": my_task_id,
        }
        if had_stale_report:
            started_payload["stale_refresh"] = True
        return jsonify(started_payload)

    @app.route("/status/<task_id>")
    @login_required
    def status(task_id: str):
        """Poll the status of a Celery task."""
        from ph_stocks_advisor.web.tasks import analyse_stock

        result = analyse_stock.AsyncResult(task_id)

        if result.state == "PENDING":
            return jsonify({"state": "PENDING", "done": False})

        if result.state == "STARTED":
            return jsonify({"state": "STARTED", "done": False})

        if result.state == "SUCCESS":
            data = result.result or {}
            return jsonify(
                {
                    "state": "SUCCESS",
                    "done": True,
                    "symbol": data.get("symbol", ""),
                    "verdict": data.get("verdict", ""),
                    "score": data.get("score"),
                    "report_id": data.get("report_id"),
                    "error": data.get("error"),
                }
            )

        if result.state == "FAILURE":
            # ``result.info`` is the raw exception the task raised (e.g. an
            # ``anthropic.AuthenticationError``). Never surface it verbatim —
            # map known LLM auth/quota failures to a clear, actionable message
            # and fall back to a generic retry message for anything else.
            from ph_stocks_advisor.infra.llm_errors import friendly_llm_error

            info = result.info
            friendly = friendly_llm_error(info) if isinstance(info, BaseException) else None
            return jsonify(
                {
                    "state": "FAILURE",
                    "done": True,
                    "error": friendly or "Analysis failed unexpectedly. Please try again in a moment.",
                }
            )

        if result.state == "REVOKED":
            return jsonify(
                {
                    "state": "REVOKED",
                    "done": True,
                    "error": "Analysis was cancelled.",
                }
            )

        # RETRY, etc.
        return jsonify({"state": result.state, "done": False})

    @app.route("/stream/<task_id>")
    @login_required
    def stream(task_id: str):
        """SSE endpoint that pushes real-time progress events for a task.

        Uses Redis Pub/Sub so that the Celery worker can publish step
        updates and this endpoint relays them to the browser via
        ``text/event-stream``.

        The stream auto-closes after a terminal (``done=true``) event
        or when the client disconnects.  Clients that do not support
        SSE can fall back to ``/status/<task_id>`` polling.
        """
        from ph_stocks_advisor.web.progress import subscribe_progress

        def generate():
            for event in subscribe_progress(task_id):
                yield f"data: {json.dumps(event)}\n\n"
                if event.get("done"):
                    break

        return Response(
            generate(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.route("/cancel/<task_id>", methods=["POST"])
    @login_required
    def cancel(task_id: str):
        """Revoke (cancel) a running Celery task and clear inflight lock."""
        from ph_stocks_advisor.web.tasks import celery_app

        celery_app.control.revoke(task_id, terminate=True, signal="SIGTERM")

        # Clear the inflight lock via O(1) reverse lookup (no keyspace scan)
        r = get_redis()
        reverse_key = f"{_INFLIGHT_TASK_PREFIX}{task_id}"
        symbol = r.get(reverse_key)
        if symbol:
            r.delete(f"{_INFLIGHT_PREFIX}{symbol}", reverse_key)

        return jsonify({"status": "cancelled", "task_id": task_id})

    def _build_report_sections(record) -> list[tuple[str, str]]:
        """Parse sections from ``record.summary`` and fall back to individual
        section columns when ``summary`` only contains the executive overview."""
        sections = parse_sections(record.summary or "")
        if len(sections) <= 1:
            existing_titles = {t.lower() for t, _ in sections}
            fallbacks = [
                ("Price Analysis", getattr(record, "price_section", "")),
                ("Dividend Analysis", getattr(record, "dividend_section", "")),
                ("Price Movement Analysis", getattr(record, "movement_section", "")),
                ("Valuation Analysis", getattr(record, "valuation_section", "")),
                ("Controversy / Risk Analysis", getattr(record, "controversy_section", "")),
                ("Sentiment / Global Events Analysis", getattr(record, "sentiment_section", "")),
            ]
            for title, body in fallbacks:
                if body and body.strip() and title.lower() not in existing_titles:
                    sections.append((title, body.strip()))
        return sections

    @app.route("/report/<symbol>")
    def report(symbol: str):
        """Display the latest report for a symbol."""
        symbol = symbol.upper().replace(".PS", "")
        repo = get_repository()
        record = repo.get_latest_by_symbol(symbol)

        guest_redirect = _guest_login_redirect(repo, symbol, has_report=record is not None)
        if guest_redirect is not None:
            return guest_redirect

        if record is None:
            return render_template("no_report.html", symbol=symbol), 404

        sections = _build_report_sections(record)
        is_buy = record.verdict.upper() == "BUY"
        ts = format_timestamp(record.created_at)

        # Determine if the report is a cached result
        is_cached = _is_report_fresh(record)

        # A stale report shown during live market hours: the page notes that a
        # fresh run is deferred until after the 3 PM PHT close.
        market_open_stale = (not is_cached) and trading_calendar.is_market_open()

        # Verdict score (0–100 avoid→buy) drives the meter. Legacy rows
        # created before scoring have no score — fall back to the old
        # fixed marker positions and the binary verdict word.
        from ph_stocks_advisor.data.models import score_band

        verdict_score = record.score
        if verdict_score is not None:
            verdict_band = score_band(verdict_score)
            marker_pct = verdict_score
            if verdict_band in ("BUY", "STRONG BUY"):
                band_class = "buy"
            elif verdict_band == "WAIT":
                band_class = "wait"
            else:
                band_class = "avoid"
        else:
            verdict_band = None
            marker_pct = 80 if is_buy else 18
            band_class = "buy" if is_buy else "nb"

        # Fetch live current price for the header display.
        current_price: float | None = None
        try:
            from ph_stocks_advisor.data.services.price import fetch_stock_price

            price_data = fetch_stock_price(symbol)
            if price_data and price_data.current_price > 0:
                current_price = price_data.current_price
        except Exception:
            logger.debug("Could not fetch live price for %s", symbol)

        # For elevated users: load their holding + portfolio report.
        from ph_stocks_advisor.infra.repository import UserType

        user = get_current_user()
        is_elevated = (user or {}).get("user_type", 0) == UserType.ELEVATED
        user_holding = None
        portfolio_report = None
        portfolio_on_cooldown = False
        portfolio_inflight_task_id: str | None = None
        if is_elevated and user and user.get("email"):
            try:
                user_holding = repo.get_holding(user["email"], symbol)
                portfolio_report = repo.get_portfolio_report(user["email"], symbol)
                # Check if portfolio analysis is on cooldown (already run since last cutoff).
                if portfolio_report and portfolio_report.created_at:
                    portfolio_on_cooldown = portfolio_report.created_at >= _last_cutoff()
            except Exception:
                logger.debug("Could not load holding/portfolio for %s", symbol)

            # Check for an in-flight portfolio analysis so the page shows
            # a spinner instead of a stale report on refresh.
            try:
                r = get_redis()
                pf_key = f"{_PORTFOLIO_INFLIGHT_PREFIX}{user['email']}:{symbol}"
                inflight_tid = r.get(pf_key)
                if inflight_tid:
                    portfolio_inflight_task_id = str(inflight_tid)
            except Exception:
                logger.debug("Could not check portfolio inflight for %s", symbol)

        # Is portfolio analysis gated (before 3 PM PHT)?
        portfolio_before_cutoff = is_elevated and not _is_past_cutoff()

        # If a normal user views a stale report while the market is closed because
        # their daily quota is exhausted, explain why the cached report is shown.
        quota_exhausted_stale = False
        if (not is_cached) and (not market_open_stale) and user is not None and not is_elevated:
            try:
                r_quota = get_redis()
                uid = user.get("email", "anonymous")
                quota_exhausted_stale = rl_get_remaining(r_quota, uid, settings.daily_analysis_limit) == 0
            except Exception:
                logger.debug("Could not check rate-limit status for stale note on %s", symbol)

        return render_template(
            "report.html",
            record=record,
            sections=sections,
            is_buy=is_buy,
            is_cached=is_cached,
            timestamp=ts,
            current_price=current_price,
            data_sources=DATA_SOURCES,
            disclaimer=DISCLAIMER,
            is_elevated=is_elevated,
            user_holding=user_holding,
            portfolio_report=portfolio_report,
            portfolio_on_cooldown=portfolio_on_cooldown,
            portfolio_before_cutoff=portfolio_before_cutoff,
            portfolio_inflight_task_id=portfolio_inflight_task_id,
            next_cutoff_label=_cutoff_label(),
            market_open_stale=market_open_stale,
            quota_exhausted_stale=quota_exhausted_stale,
            verdict_score=verdict_score,
            verdict_band=verdict_band,
            marker_pct=marker_pct,
            band_class=band_class,
            movement_monthly_prices=record.movement_monthly_prices,
        )

    @app.route("/history/<symbol>")
    def history(symbol: str):
        """List all saved reports for a symbol."""
        symbol = symbol.upper().replace(".PS", "")
        repo = get_repository()
        records = repo.list_by_symbol(symbol, limit=20)

        guest_redirect = _guest_login_redirect(repo, symbol, has_report=bool(records))
        if guest_redirect is not None:
            return guest_redirect

        formatted = []
        for r in records:
            formatted.append(
                {
                    "id": r.id,
                    "symbol": r.symbol,
                    "verdict": r.verdict,
                    "score": r.score,
                    "created_at": format_timestamp(r.created_at),
                }
            )

        return render_template("history.html", symbol=symbol, reports=formatted)

    @app.route("/report-by-id/<int:report_id>")
    def report_by_id(report_id: int):
        """Display a specific report by its database ID."""
        repo = get_repository()
        record = repo.get_by_id(report_id)

        sym = record.symbol if record is not None else None
        guest_redirect = _guest_login_redirect(repo, sym, has_report=record is not None)
        if guest_redirect is not None:
            return guest_redirect

        if record is None:
            return render_template("no_report.html", symbol="unknown"), 404

        sections = _build_report_sections(record)
        is_buy = record.verdict.upper() == "BUY"
        ts = format_timestamp(record.created_at)

        from ph_stocks_advisor.data.models import score_band

        verdict_score = record.score
        if verdict_score is not None:
            verdict_band = score_band(verdict_score)
            marker_pct = verdict_score
            if verdict_band in ("BUY", "STRONG BUY"):
                band_class = "buy"
            elif verdict_band == "WAIT":
                band_class = "wait"
            else:
                band_class = "avoid"
        else:
            verdict_band = None
            marker_pct = 80 if is_buy else 18
            band_class = "buy" if is_buy else "nb"

        return render_template(
            "report.html",
            record=record,
            sections=sections,
            is_buy=is_buy,
            timestamp=ts,
            data_sources=DATA_SOURCES,
            disclaimer=DISCLAIMER,
            verdict_score=verdict_score,
            verdict_band=verdict_band,
            marker_pct=marker_pct,
            band_class=band_class,
            movement_monthly_prices=record.movement_monthly_prices,
        )

    # ------------------------------------------------------------------
    # Holdings (elevated users only)
    # ------------------------------------------------------------------

    @app.route("/api/holdings/<symbol>", methods=["GET"])
    @login_required
    def get_holding(symbol: str):
        """Return the current user's holding for a symbol."""
        from ph_stocks_advisor.infra.repository import UserType

        user = get_current_user()
        if not user or user.get("user_type", 0) != UserType.ELEVATED:
            return jsonify({"error": "Elevated access required"}), 403

        symbol = symbol.upper().replace(".PS", "")
        repo = get_repository()
        holding = repo.get_holding(user["email"], symbol)
        if holding is None:
            return jsonify({"holding": None})
        return jsonify(
            {
                "holding": {
                    "symbol": holding.symbol,
                    "shares": holding.shares,
                    "avg_cost": holding.avg_cost,
                }
            }
        )

    @app.route("/api/holdings/<symbol>", methods=["POST"])
    @login_required
    def save_holding(symbol: str):
        """Save / update the current user's holding for a symbol."""
        from ph_stocks_advisor.infra.repository import HoldingRecord, UserType

        user = get_current_user()
        if not user or user.get("user_type", 0) != UserType.ELEVATED:
            return jsonify({"error": "Elevated access required"}), 403

        symbol = symbol.upper().replace(".PS", "")
        data = request.get_json(silent=True) or {}
        try:
            shares = float(data.get("shares", 0))
            avg_cost = float(data.get("avg_cost", 0))
        except TypeError, ValueError:
            return jsonify({"error": "Invalid shares or avg_cost"}), 400

        if shares <= 0 or avg_cost <= 0:
            return jsonify({"error": "Shares and avg_cost must be positive"}), 400

        repo = get_repository()
        holding = HoldingRecord(
            user_id=user["email"],
            symbol=symbol,
            shares=shares,
            avg_cost=avg_cost,
        )
        repo.save_holding(holding)
        return jsonify({"status": "saved", "symbol": symbol})

    @app.route("/api/holdings/<symbol>", methods=["DELETE"])
    @login_required
    def delete_holding(symbol: str):
        """Remove the current user's holding for a symbol."""
        from ph_stocks_advisor.infra.repository import UserType

        user = get_current_user()
        if not user or user.get("user_type", 0) != UserType.ELEVATED:
            return jsonify({"error": "Elevated access required"}), 403

        symbol = symbol.upper().replace(".PS", "")
        repo = get_repository()
        repo.delete_holding(user["email"], symbol)
        return jsonify({"status": "deleted", "symbol": symbol})

    # ------------------------------------------------------------------
    # Portfolio analysis (elevated users only)
    # ------------------------------------------------------------------

    @app.route("/api/portfolio-analyse/<symbol>", methods=["POST"])
    @login_required
    def portfolio_analyse(symbol: str):
        """Trigger a portfolio-aware analysis for the current user's holding.

        Gate: only allowed after 3:00 PM PHT (market close).
        If no base report exists yet, one is dispatched first and the
        portfolio analysis is chained automatically.
        """
        from ph_stocks_advisor.infra.repository import UserType
        from ph_stocks_advisor.web.tasks import analyse_stock, portfolio_analyse_stock

        user = get_current_user()
        if not user or user.get("user_type", 0) != UserType.ELEVATED:
            return jsonify({"error": "Elevated access required"}), 403

        # Only allow after 3:00 PM PHT.
        if not _is_past_cutoff():
            cutoff_pht = datetime.now(tz=_PHT).replace(hour=_CUTOFF_HOUR_PHT, minute=0, second=0, microsecond=0)
            return jsonify(
                {
                    "error": f"Portfolio analysis is available {_cutoff_label()} (after market close).",
                    "available_at": cutoff_pht.astimezone(UTC).isoformat(),
                    "symbol": symbol.upper().replace(".PS", ""),
                }
            ), 425  # 425 Too Early

        symbol = symbol.upper().replace(".PS", "")
        repo = get_repository()

        # Require that the user has a holding saved for this symbol.
        holding = repo.get_holding(user["email"], symbol)
        if holding is None:
            return jsonify({"error": "No holding found for this symbol. Save your position first."}), 400

        # Daily cooldown: one portfolio analysis per stock per day.
        # Resets at 3:00 PM PHT (UTC+8).
        existing_pr = repo.get_portfolio_report(user["email"], symbol)
        if existing_pr and existing_pr.created_at and existing_pr.created_at >= _last_cutoff():
            next_reset = _next_cutoff()
            return jsonify(
                {
                    "error": (
                        f"Portfolio analysis for {symbol} was already run today. You can re-analyse {_cutoff_label()}."
                    ),
                    "reset_at": next_reset.isoformat(),
                    "symbol": symbol,
                }
            ), 429

        # Check for a fresh base report; if missing, dispatch one first.
        record = repo.get_latest_by_symbol(symbol)
        needs_base = record is None or record.created_at is None or record.created_at < _last_cutoff()

        if needs_base:
            # Dispatch base analysis with portfolio analysis linked as a
            # callback.  Using ``apply_async(link=...)`` instead of
            # ``chain(...)`` ensures ``result.id`` is the *base* task's
            # ID, so the inflight dedup lock and SSE/polling streams
            # work correctly when another request joins mid-flight.
            #
            # Pre-assign a task ID for the portfolio callback so the
            # frontend can poll it independently and avoid displaying
            # a stale portfolio report while the callback is still
            # running.
            portfolio_task_id = str(uuid.uuid4())
            base_task = analyse_stock.s(symbol, user_id=user["email"])
            portfolio_task = portfolio_analyse_stock.s(
                user_id=user["email"],
                shares=holding.shares,
                avg_cost=holding.avg_cost,
            ).set(task_id=portfolio_task_id)
            result = base_task.apply_async(link=[portfolio_task])

            # Store inflight lock for the base analysis dedup.
            r = get_redis()
            inflight_key = f"{_INFLIGHT_PREFIX}{symbol}"
            r.set(inflight_key, result.id, ex=_INFLIGHT_TTL)
            r.set(f"{_INFLIGHT_TASK_PREFIX}{result.id}", symbol, ex=_INFLIGHT_TTL)

            # Track portfolio analysis in-flight so a page refresh shows
            # the spinner instead of a stale report.
            pf_key = f"{_PORTFOLIO_INFLIGHT_PREFIX}{user['email']}:{symbol}"
            r.set(pf_key, portfolio_task_id, ex=_INFLIGHT_TTL)

            return jsonify(
                {
                    "status": "started",
                    "task_id": result.id,
                    "portfolio_task_id": portfolio_task_id,
                    "symbol": symbol,
                    "chained": True,
                }
            )

        # Base report exists and is fresh — dispatch portfolio analysis only.
        assert record is not None  # guaranteed: needs_base was False
        task = portfolio_analyse_stock.delay(
            {},  # empty preceding-result placeholder
            symbol=symbol,
            user_id=user["email"],
            shares=holding.shares,
            avg_cost=holding.avg_cost,
            base_report_id=record.id,
        )

        # Track portfolio analysis in-flight.
        r = get_redis()
        pf_key = f"{_PORTFOLIO_INFLIGHT_PREFIX}{user['email']}:{symbol}"
        r.set(pf_key, task.id, ex=_INFLIGHT_TTL)

        return jsonify({"status": "started", "task_id": task.id, "symbol": symbol})

    @app.route("/api/portfolio-report/<symbol>")
    @login_required
    def get_portfolio_report(symbol: str):
        """Return the latest portfolio report for the current user + symbol."""
        from ph_stocks_advisor.infra.repository import UserType

        user = get_current_user()
        if not user or user.get("user_type", 0) != UserType.ELEVATED:
            return jsonify({"error": "Elevated access required"}), 403

        symbol = symbol.upper().replace(".PS", "")
        repo = get_repository()
        pr = repo.get_portfolio_report(user["email"], symbol)
        if pr is None:
            return jsonify({"report": None})
        return jsonify(
            {
                "report": {
                    "id": pr.id,
                    "symbol": pr.symbol,
                    "shares": pr.shares,
                    "avg_cost": pr.avg_cost,
                    "analysis": pr.analysis,
                    "analysis_html": _body_to_html(pr.analysis) if pr.analysis else "",
                    "created_at": pr.created_at.isoformat() if pr.created_at else None,
                }
            }
        )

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
      - ``WEB_WORKER_CLASS``  — Gunicorn worker class (default: gevent)
      - ``WEB_WORKER_CONNECTIONS`` — max simultaneous clients per worker,
        gevent only (default: 1000)
      - ``WEB_TIMEOUT``      — worker timeout in seconds (default: 120)

    * **Development** (``--debug``): falls back to Flask's built-in
      Werkzeug server with auto-reload.
    """
    import argparse
    import os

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

        workers = os.getenv("WEB_WORKERS", str(_DEFAULT_WORKERS))
        threads = os.getenv("WEB_THREADS", str(_DEFAULT_THREADS))
        worker_class = os.getenv("WEB_WORKER_CLASS", _DEFAULT_WORKER_CLASS)
        timeout = os.getenv("WEB_TIMEOUT", "120")
        worker_connections = os.getenv("WEB_WORKER_CONNECTIONS", "1000")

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
