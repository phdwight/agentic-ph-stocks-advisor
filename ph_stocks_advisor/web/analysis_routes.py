"""Core analysis dispatch, SSE/polling status, and report viewing routes."""

from __future__ import annotations

import json
import logging
import uuid

from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for

from ph_stocks_advisor.data.models import normalize_symbol
from ph_stocks_advisor.export.formatter import DATA_SOURCES, DISCLAIMER, format_timestamp, parse_sections
from ph_stocks_advisor.web import app as web_app
from ph_stocks_advisor.web.auth import get_current_user, is_elevated_user, login_required

logger = logging.getLogger(__name__)

_ANON_RECENT_LIMIT = 5


def _is_recent_public_symbol(repo, symbol: str) -> bool:
    """Return True if *symbol* is among the top ``_ANON_RECENT_LIMIT`` recently analysed tickers."""
    target = normalize_symbol(symbol)
    return any(normalize_symbol(r.symbol) == target for r in repo.list_recent_symbols(limit=_ANON_RECENT_LIMIT))


def _guest_login_redirect(repo, symbol: str | None, *, has_report: bool):
    """Return a redirect to ``/auth/login`` if a guest cannot view *symbol*, else ``None``."""
    if not web_app.get_settings().auth_enabled or get_current_user() is not None:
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


def _track_user_symbol(user: dict | None, symbol: str) -> None:
    """Best-effort association of *symbol* with the signed-in user's history."""
    if user and user.get("email"):
        try:
            web_app.get_repository().add_user_symbol(user["email"], symbol)
        except Exception:
            logger.debug("Failed to record user-symbol link.")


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


def register_analysis_routes(app: Flask) -> None:
    """Register landing, analysis dispatch, streaming, and report routes on *app*."""

    @app.route("/")
    def index():
        """Landing page with the analysis form and user's analysed stocks."""
        repo = web_app.get_repository()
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
            market_open=web_app.trading_calendar.is_market_open(),
            next_close_label=web_app.trading_calendar.next_close_label(),
        )

    @app.route("/analyse", methods=["POST"])
    def analyse():
        """Check for a fresh cached report; dispatch to Celery if stale/missing."""
        from ph_stocks_advisor.web.tasks import analyse_stock

        symbol = normalize_symbol(request.form.get("symbol"))
        if not symbol:
            return jsonify({"error": "Symbol is required"}), 400

        refresh_stale = (request.form.get("refresh_stale") or "").strip().lower() in ("1", "true", "yes")
        settings = web_app.get_settings()
        user = get_current_user()
        is_elevated = is_elevated_user(user)

        repo = web_app.get_repository()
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
            cutoff = web_app._last_cutoff()

            if web_app._is_report_fresh(record, cutoff):
                if is_elevated and not refresh_stale:
                    reset_at = web_app._next_cutoff()
                    logger.info(
                        "Elevated cooldown: %s already analysed since %s, next window %s.",
                        symbol,
                        cutoff.isoformat(),
                        reset_at.isoformat(),
                    )
                    return jsonify(
                        {
                            "error": (
                                f"{symbol} was already analysed today. You can re-analyse {web_app._cutoff_label()}."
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
                _track_user_symbol(user, symbol)
                return jsonify(
                    {
                        "status": "cached",
                        "symbol": symbol,
                        "report_id": record.id,
                    }
                )

        had_stale_report = record is not None

        if web_app.trading_calendar.is_market_open():
            if record is not None:
                _track_user_symbol(user, symbol)
                return jsonify({"status": "cached", "symbol": symbol, "report_id": record.id})
            return jsonify(
                {
                    "error": (
                        f"The market is open (9 AM–3 PM PHT). A fresh analysis for {symbol} "
                        f"will be available {web_app.trading_calendar.next_close_label()}."
                    ),
                    "reset_at": web_app.trading_calendar.next_trading_close().isoformat(),
                    "symbol": symbol,
                }
            ), 425

        # Claim the in-flight dedup lock atomically.
        r = web_app.get_redis()
        inflight_key = f"{web_app._INFLIGHT_PREFIX}{symbol}"
        my_task_id = str(uuid.uuid4())
        if not r.set(inflight_key, my_task_id, nx=True, ex=web_app._INFLIGHT_TTL):
            existing_task_id = r.get(inflight_key)
            if existing_task_id:
                logger.info(
                    "In-flight analysis found for %s (task %s), joining.",
                    symbol,
                    existing_task_id,
                )
                _track_user_symbol(user, symbol)
                joined_payload: dict[str, object] = {
                    "status": "joined",
                    "symbol": symbol,
                    "task_id": existing_task_id,
                }
                if had_stale_report:
                    joined_payload["stale_refresh"] = True
                return jsonify(joined_payload)
            finished = repo.get_latest_by_symbol(symbol)
            if finished and finished.id:
                return jsonify({"status": "cached", "symbol": symbol, "report_id": finished.id})
            return jsonify({"error": f"{symbol} just finished processing — please try again."}), 409

        # Per-user daily rate limit (elevated users are exempt).
        user_id = (user or {}).get("email", "anonymous")
        if not is_elevated:
            allowed, count = web_app.rl_reserve(r, user_id, settings.daily_analysis_limit)
            if not allowed:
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
                next_reset = web_app._next_cutoff()
                return jsonify(
                    {
                        "error": (
                            f"Daily analysis limit reached ({settings.daily_analysis_limit} per day). "
                            f"Your quota resets {web_app._cutoff_label()}."
                        ),
                        "reset_at": next_reset.isoformat(),
                    }
                ), 429

        try:
            analyse_stock.apply_async(args=[symbol], kwargs={"user_id": user_id}, task_id=my_task_id)
        except Exception:
            r.delete(inflight_key)
            if not is_elevated:
                web_app.rl_release(r, user_id)
            raise

        r.set(f"{web_app._INFLIGHT_TASK_PREFIX}{my_task_id}", symbol, ex=web_app._INFLIGHT_TTL)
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

        return jsonify({"state": result.state, "done": False})

    @app.route("/stream/<task_id>")
    @login_required
    def stream(task_id: str):
        """SSE endpoint that pushes real-time progress events for a task."""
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

        r = web_app.get_redis()
        reverse_key = f"{web_app._INFLIGHT_TASK_PREFIX}{task_id}"
        symbol = r.get(reverse_key)
        if symbol:
            r.delete(f"{web_app._INFLIGHT_PREFIX}{symbol}", reverse_key)

        return jsonify({"status": "cancelled", "task_id": task_id})

    @app.route("/report/<symbol>")
    def report(symbol: str):
        """Display the latest report for a symbol."""
        clean_symbol = normalize_symbol(symbol)
        repo = web_app.get_repository()
        record = repo.get_latest_by_symbol(clean_symbol)

        guest_redirect = _guest_login_redirect(repo, clean_symbol, has_report=record is not None)
        if guest_redirect is not None:
            return guest_redirect

        if record is None:
            return render_template("no_report.html", symbol=clean_symbol), 404

        sections = _build_report_sections(record)
        ts = format_timestamp(record.created_at)
        is_cached = web_app._is_report_fresh(record)
        market_open_stale = (not is_cached) and web_app.trading_calendar.is_market_open()
        is_buy, verdict_score, verdict_band, marker_pct, band_class = _compute_verdict_display(record)

        current_price: float | None = None
        try:
            from ph_stocks_advisor.data.services.price import fetch_stock_price

            price_data = fetch_stock_price(clean_symbol)
            if price_data and price_data.current_price > 0:
                current_price = price_data.current_price
        except Exception:
            logger.debug("Could not fetch live price for %s", clean_symbol)

        settings = web_app.get_settings()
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
                    portfolio_on_cooldown = portfolio_report.created_at >= web_app._last_cutoff()
            except Exception:
                logger.debug("Could not load holding/portfolio for %s", clean_symbol)

            try:
                r = web_app.get_redis()
                pf_key = f"{web_app._PORTFOLIO_INFLIGHT_PREFIX}{user['email']}:{clean_symbol}"
                inflight_tid = r.get(pf_key)
                if inflight_tid:
                    portfolio_inflight_task_id = str(inflight_tid)
            except Exception:
                logger.debug("Could not check portfolio inflight for %s", clean_symbol)

        portfolio_before_cutoff = is_elevated and not web_app._is_past_cutoff()

        quota_exhausted_stale = False
        if (not is_cached) and (not market_open_stale) and user is not None and not is_elevated:
            try:
                r_quota = web_app.get_redis()
                uid = user.get("email", "anonymous")
                quota_exhausted_stale = web_app.rl_get_remaining(r_quota, uid, settings.daily_analysis_limit) == 0
            except Exception:
                logger.debug("Could not check rate-limit status for stale note on %s", clean_symbol)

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
            next_cutoff_label=web_app._cutoff_label(),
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
        repo = web_app.get_repository()
        records = repo.list_by_symbol(clean_symbol, limit=20)

        guest_redirect = _guest_login_redirect(repo, clean_symbol, has_report=bool(records))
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
        repo = web_app.get_repository()
        record = repo.get_by_id(report_id)

        sym = record.symbol if record is not None else None
        guest_redirect = _guest_login_redirect(repo, sym, has_report=record is not None)
        if guest_redirect is not None:
            return guest_redirect

        if record is None:
            return render_template("no_report.html", symbol="unknown"), 404

        sections = _build_report_sections(record)
        ts = format_timestamp(record.created_at)
        is_buy, verdict_score, verdict_band, marker_pct, band_class = _compute_verdict_display(record)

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
