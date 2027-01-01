"""Core analysis dispatch, SSE/polling status, and report viewing routes."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC

from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for

from ph_stocks_advisor.data.models import normalize_symbol
from ph_stocks_advisor.export.formatter import (
    DATA_SOURCES,
    DISCLAIMER,
    build_report_sections,
    format_timestamp,
    inspect_report_sections,
)
from ph_stocks_advisor.infra.repository import ReportStore
from ph_stocks_advisor.web.auth import get_current_user, is_elevated_user, login_required
from ph_stocks_advisor.web.rate_limit import next_quota_reset, quota_reset_label
from ph_stocks_advisor.web.runtime import (
    UNEXPECTED_FAILURE_MESSAGE,
    WebDeps,
    claim_base_inflight,
    clear_base_inflight,
    clear_base_inflight_by_task,
    clear_portfolio_chain,
    get_base_inflight,
    get_portfolio_inflight,
    inflight_scope_for_analysis,
    register_base_inflight_task,
)

logger = logging.getLogger(__name__)

_ANON_RECENT_LIMIT = 5


def _is_recent_public_symbol(repo: ReportStore, symbol: str) -> bool:
    """Return True if *symbol* is among the top ``_ANON_RECENT_LIMIT`` recently analysed tickers."""
    target = normalize_symbol(symbol)
    return any(normalize_symbol(r.symbol) == target for r in repo.list_recent_symbols(limit=_ANON_RECENT_LIMIT))


def _guest_login_redirect(repo: ReportStore, symbol: str | None, *, has_report: bool, auth_enabled: bool):
    """Return a redirect to ``/auth/login`` if a guest cannot view *symbol*, else ``None``."""
    if not auth_enabled or get_current_user() is not None:
        return None
    if has_report and symbol and _is_recent_public_symbol(repo, symbol):
        return None
    session["next_url"] = request.full_path.rstrip("?")
    session["login_prompt"] = (
        f"Please sign in to view {symbol}. Guest access is limited to the "
        f"{_ANON_RECENT_LIMIT} most recently analysed stocks."
        if has_report and symbol
        else "Please sign in to analyse a new stock."
    )
    return redirect(url_for("auth.login"))


def _track_user_symbol(deps: WebDeps, user: dict | None, symbol: str) -> None:
    """Best-effort association of *symbol* with the signed-in user's history."""
    if user and user.get("email"):
        try:
            repo: ReportStore = deps.get_repository()
            repo.add_user_symbol(user["email"], symbol)
        except Exception:
            logger.debug("Failed to record user-symbol link.")


def _build_report_sections(record) -> list[tuple[str, str]]:
    """Parse sections from ``record.summary`` and recover any omitted specialist
    sections from individual columns on *record*."""
    return build_report_sections(record)


def _compute_verdict_display(record) -> tuple[bool, int | None, str | None, int, str]:
    """Return ``(is_buy, score, band, marker_pct, band_class)`` for report views."""
    from ph_stocks_advisor.data.models import score_band

    is_buy = record.verdict.upper() == "BUY"
    verdict_score = record.score
    if verdict_score is None:
        return is_buy, None, None, 80 if is_buy else 18, "buy" if is_buy else "nb"

    verdict_band = score_band(verdict_score)
    if verdict_band in ("BUY", "STRONG BUY"):
        band_class = "buy"
    elif verdict_band == "WAIT":
        band_class = "wait"
    else:
        band_class = "avoid"
    return is_buy, verdict_score, verdict_band, verdict_score, band_class


def register_analysis_routes(app: Flask, deps: WebDeps) -> None:
    """Register landing, analysis dispatch, streaming, and report routes on *app*."""

    @app.route("/")
    def index():
        """Landing page with the analysis form and user's analysed stocks."""
        repo: ReportStore = deps.get_repository()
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
            market_open=deps.is_market_open(),
            next_close_label=deps.next_close_label(),
        )

    @app.route("/analyse", methods=["POST"])
    def analyse():
        """Check for a fresh cached report; dispatch to Celery if stale/missing."""
        from ph_stocks_advisor.web.tasks import analyse_stock

        raw_symbol = (request.form.get("symbol") or "").strip()
        symbol = normalize_symbol(raw_symbol)
        if not symbol:
            message = "Enter a valid stock symbol (letters and digits only)." if raw_symbol else "Symbol is required"
            return jsonify({"error": message}), 400

        refresh_stale = (request.form.get("refresh_stale") or "").strip().lower() in ("1", "true", "yes")
        settings = deps.get_settings()
        user = get_current_user()
        is_elevated = is_elevated_user(user)

        repo: ReportStore = deps.get_repository()
        record = repo.get_latest_by_symbol(symbol)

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
            cutoff = deps.last_cutoff()

            if deps.is_report_fresh(record, cutoff):
                if is_elevated and not refresh_stale:
                    reset_at = deps.next_cutoff()
                    logger.info(
                        "Elevated cooldown: %s already analysed since %s, next window %s.",
                        symbol,
                        cutoff.isoformat(),
                        reset_at.isoformat(),
                    )
                    return jsonify(
                        {
                            "error": (
                                f"{symbol} was already analysed today. You can re-analyse {deps.cutoff_label()}."
                            ),
                            "reset_at": reset_at.isoformat(),
                            "report_id": record.id,
                            "symbol": symbol,
                        }
                    ), 429

                logger.info(
                    "Fresh report found for %s (since %s), serving cached.",
                    symbol,
                    cutoff.isoformat(),
                )
                _track_user_symbol(deps, user, symbol)
                return jsonify(
                    {
                        "status": "cached",
                        "symbol": symbol,
                        "report_id": record.id,
                    }
                )

        had_stale_report = record is not None

        if deps.is_market_open():
            if record is not None:
                _track_user_symbol(deps, user, symbol)
                return jsonify({"status": "cached", "symbol": symbol, "report_id": record.id})
            return jsonify(
                {
                    "error": (
                        f"The market is open (9 AM–3 PM PHT). A fresh analysis for {symbol} "
                        f"will be available {deps.next_close_label()}."
                    ),
                    "reset_at": deps.next_trading_close().isoformat(),
                    "symbol": symbol,
                }
            ), 425

        # Check whether the signed-in user has an active BYOK API key before
        # claiming an inflight lock so private-key runs stay isolated from
        # App Default and from other users' runs.
        owner_id: str | None = None
        active_byok_provider: str | None = None
        if user is not None:
            from ph_stocks_advisor.infra.user_keys import get_active_user_llm_provider, user_key_owner

            owner_id = user_key_owner(user)
            try:
                active_byok_provider = get_active_user_llm_provider(repo, owner_id)
            except Exception:
                logger.exception("Could not check active BYOK provider for %s", owner_id)
                return (
                    jsonify({"error": "Could not load your AI provider settings right now. Please try again shortly."}),
                    503,
                )

        # The in-flight dedup lock (scoped for BYOK runs).
        r = deps.get_redis()
        my_task_id = str(uuid.uuid4())
        inflight_scope = inflight_scope_for_analysis(
            symbol,
            key_owner=owner_id if active_byok_provider is not None else None,
            expected_provider=active_byok_provider,
        )

        def _join(existing_task_id: str):
            logger.info("In-flight analysis found for %s (task %s), joining.", symbol, existing_task_id)
            _track_user_symbol(deps, user, symbol)
            joined_payload: dict[str, object] = {
                "status": "joined",
                "symbol": symbol,
                "task_id": existing_task_id,
            }
            if had_stale_report:
                joined_payload["stale_refresh"] = True
            return jsonify(joined_payload)

        # Joining a run that is already in flight is free.
        running_task_id = get_base_inflight(r, inflight_scope)
        if running_task_id:
            return _join(running_task_id)

        # Per-user daily rate limit (elevated and BYOK users are exempt). It is
        # checked BEFORE the lock is claimed: a request that is then refused
        # must never hold the lock, even briefly, or another user could "join"
        # a task id that is never dispatched.
        user_id = (user or {}).get("email", "anonymous")
        bypass_quota = is_elevated or (active_byok_provider is not None)
        if not bypass_quota:
            allowed, count = deps.reserve_quota(r, user_id, settings.daily_analysis_limit)
            if not allowed:
                if refresh_stale and record is not None:
                    logger.info(
                        "User %s at daily analysis limit (%d/%d); serving stale report for %s.",
                        user_id,
                        count,
                        settings.daily_analysis_limit,
                        symbol,
                    )
                    _track_user_symbol(deps, user, symbol)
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
                return jsonify(
                    {
                        "error": (
                            f"Daily analysis limit reached ({settings.daily_analysis_limit} per day). "
                            f"Your quota resets {quota_reset_label()}."
                        ),
                        "reset_at": next_quota_reset().astimezone(UTC).isoformat(),
                    }
                ), 429

        task_kwargs: dict[str, object] = {"user_id": user_id}
        if bypass_quota:
            task_kwargs["quota_reserved"] = False
        if active_byok_provider is not None and owner_id:
            task_kwargs["key_owner"] = owner_id
            task_kwargs["expected_provider"] = active_byok_provider

        # Claim the lock and dispatch. Whatever goes wrong from here on, the
        # lock and the quota slot taken above are given back.
        claimed = False
        try:
            claimed = claim_base_inflight(r, inflight_scope, my_task_id)
            if claimed:
                analyse_stock.apply_async(args=[symbol], kwargs=task_kwargs, task_id=my_task_id)
        except Exception:
            clear_base_inflight(r, inflight_scope, my_task_id)
            if not bypass_quota:
                deps.release_quota(r, user_id)
            raise

        if not claimed:
            # Someone else claimed it between the check above and our claim.
            if not bypass_quota:
                deps.release_quota(r, user_id)
            running_task_id = get_base_inflight(r, inflight_scope)
            if running_task_id:
                return _join(running_task_id)
            finished = repo.get_latest_by_symbol(symbol)
            if finished and finished.id:
                return jsonify({"status": "cached", "symbol": symbol, "report_id": finished.id})
            return jsonify({"error": f"{symbol} just finished processing — please try again."}), 409

        register_base_inflight_task(r, inflight_scope, my_task_id)
        _track_user_symbol(deps, user, symbol)

        started_payload: dict[str, object] = {
            "status": "started",
            "symbol": symbol,
            "task_id": my_task_id,
        }
        if had_stale_report:
            started_payload["stale_refresh"] = True
        if active_byok_provider is not None:
            started_payload["llm_provider"] = active_byok_provider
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
            from ph_stocks_advisor.infra.llm_errors import friendly_llm_error

            info = result.info
            friendly = friendly_llm_error(info) if isinstance(info, BaseException) else None
            return jsonify(
                {
                    "state": "FAILURE",
                    "done": True,
                    "error": friendly or UNEXPECTED_FAILURE_MESSAGE,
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

        return jsonify({"state": result.state, "done": False})

    @app.route("/stream/<task_id>")
    @login_required
    def stream(task_id: str):
        """SSE endpoint that pushes real-time progress events for a task."""
        from ph_stocks_advisor.web.progress import subscribe_progress
        from ph_stocks_advisor.web.session_guard import (
            SESSION_REVOKED_MESSAGE,
            SESSION_TOKEN_KEY,
            SessionStoreUnavailableError,
            is_session_active,
        )

        auth_enabled = deps.get_settings().auth_enabled
        stream_user = dict(session["user"]) if isinstance(session.get("user"), dict) else None
        stream_token = session.get(SESSION_TOKEN_KEY)
        login_url = url_for("auth.login", revoked="1")

        def generate():
            revoked = False

            def _should_stop() -> bool:
                nonlocal revoked
                if not auth_enabled or stream_user is None:
                    return False
                with app.app_context():
                    try:
                        active = is_session_active(stream_user, stream_token, use_request_cache=False)
                    except SessionStoreUnavailableError:
                        return False
                if not active:
                    revoked = True
                    return True
                return False

            for event in subscribe_progress(task_id, should_stop=_should_stop):
                yield f"data: {json.dumps(event)}\n\n"
                if event.get("done"):
                    return
            if revoked:
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "done": True,
                            "session_revoked": True,
                            "login_url": login_url,
                            "error": SESSION_REVOKED_MESSAGE,
                        }
                    )
                    + "\n\n"
                )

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
        from ph_stocks_advisor.web.progress import STEP_QUEUED, is_finished, publish_progress
        from ph_stocks_advisor.web.tasks import celery_app, store_portfolio_never_ran

        if is_finished(task_id):
            # Too late to cancel: keep the saved result visible to everyone who
            # joined, and leave a portfolio run that has started since alone.
            return jsonify({"status": "finished", "task_id": task_id})

        celery_app.control.revoke(task_id, terminate=True, signal="SIGTERM")
        r = deps.get_redis()
        clear_base_inflight_by_task(r, task_id)
        waiting = clear_portfolio_chain(r, task_id)
        if waiting is not None:
            store_portfolio_never_ran(*waiting, "The base analysis was cancelled.")
        # A terminated worker can't report its own end, so tell everyone who
        # joined this run instead of leaving their stream open until timeout.
        publish_progress(task_id, STEP_QUEUED, done=True, error="Analysis was cancelled.")
        return jsonify({"status": "cancelled", "task_id": task_id})

    @app.route("/report/<symbol>")
    def report(symbol: str):
        """Display the latest report for a symbol."""
        clean_symbol = normalize_symbol(symbol)
        repo = deps.get_repository()
        record = repo.get_latest_by_symbol(clean_symbol)
        settings = deps.get_settings()

        guest_redirect = _guest_login_redirect(
            repo,
            clean_symbol,
            has_report=record is not None,
            auth_enabled=settings.auth_enabled,
        )
        if guest_redirect is not None:
            return guest_redirect

        if record is None:
            return render_template("no_report.html", symbol=clean_symbol), 404

        inspection = inspect_report_sections(record, log_anomalies=True)
        sections = [(sec.title, sec.body) for sec in inspection.sections]
        ts = format_timestamp(record.created_at)
        is_cached = deps.is_report_fresh(record)
        market_open_stale = (not is_cached) and deps.is_market_open()
        is_buy, verdict_score, verdict_band, marker_pct, band_class = _compute_verdict_display(record)

        current_price: float | None = None
        try:
            from ph_stocks_advisor.data.services.price import fetch_stock_price

            price_data = fetch_stock_price(clean_symbol)
            if price_data and price_data.current_price > 0:
                current_price = price_data.current_price
        except Exception:
            logger.debug("Could not fetch live price for %s", clean_symbol)

        user = get_current_user()
        is_elevated = is_elevated_user(user)
        user_holding = None
        portfolio_report = None
        portfolio_on_cooldown = False
        portfolio_inflight_task_id: str | None = None
        if is_elevated and user and user.get("email"):
            try:
                user_holding = repo.get_holding(user["email"], clean_symbol)
                portfolio_report = repo.get_portfolio_report(user["email"], clean_symbol)
                if portfolio_report and portfolio_report.created_at:
                    portfolio_on_cooldown = portfolio_report.created_at >= deps.last_cutoff()
            except Exception:
                logger.debug("Could not load holding/portfolio for %s", clean_symbol)

            try:
                portfolio_inflight_task_id = get_portfolio_inflight(deps.get_redis(), user["email"], clean_symbol)
            except Exception:
                logger.debug("Could not check portfolio inflight for %s", clean_symbol)

        portfolio_before_cutoff = is_elevated and not deps.is_past_cutoff()

        quota_exhausted_stale = False
        if (not is_cached) and (not market_open_stale) and user is not None and not is_elevated:
            try:
                from ph_stocks_advisor.infra.user_keys import get_active_user_llm_provider, user_key_owner

                active_byok = get_active_user_llm_provider(repo, user_key_owner(user))
                if active_byok is None:
                    uid = user.get("email", "anonymous")
                    remaining = deps.get_remaining_quota(deps.get_redis(), uid, settings.daily_analysis_limit)
                    quota_exhausted_stale = remaining == 0
            except Exception:
                logger.debug("Could not check rate-limit status for stale note on %s", clean_symbol)

        return render_template(
            "report.html",
            record=record,
            sections=sections,
            section_views=inspection.sections,
            report_warnings=inspection.warnings,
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
            next_cutoff_label=deps.cutoff_label(),
            quota_reset_label=quota_reset_label(),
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
        clean_symbol = normalize_symbol(symbol)
        repo: ReportStore = deps.get_repository()
        records = repo.list_by_symbol(clean_symbol, limit=20)

        guest_redirect = _guest_login_redirect(
            repo,
            clean_symbol,
            has_report=bool(records),
            auth_enabled=deps.get_settings().auth_enabled,
        )
        if guest_redirect is not None:
            return guest_redirect

        formatted = [
            {
                "id": r.id,
                "symbol": r.symbol,
                "verdict": r.verdict,
                "score": r.score,
                "created_at": format_timestamp(r.created_at),
            }
            for r in records
        ]

        return render_template("history.html", symbol=clean_symbol, reports=formatted)

    @app.route("/report-by-id/<int:report_id>")
    def report_by_id(report_id: int):
        """Display a specific report by its database ID."""
        repo: ReportStore = deps.get_repository()
        record = repo.get_by_id(report_id)

        sym = record.symbol if record is not None else None
        guest_redirect = _guest_login_redirect(
            repo,
            sym,
            has_report=record is not None,
            auth_enabled=deps.get_settings().auth_enabled,
        )
        if guest_redirect is not None:
            return guest_redirect

        if record is None:
            return render_template("no_report.html", symbol="unknown"), 404

        inspection = inspect_report_sections(record, log_anomalies=True)
        sections = [(sec.title, sec.body) for sec in inspection.sections]
        ts = format_timestamp(record.created_at)
        is_buy, verdict_score, verdict_band, marker_pct, band_class = _compute_verdict_display(record)

        return render_template(
            "report.html",
            record=record,
            sections=sections,
            section_views=inspection.sections,
            report_warnings=inspection.warnings,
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
