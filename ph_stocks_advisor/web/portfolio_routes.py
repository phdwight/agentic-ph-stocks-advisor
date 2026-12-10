"""Holdings and portfolio-aware analysis blueprint (elevated users only)."""

from __future__ import annotations

import uuid
from datetime import datetime

from flask import Blueprint, jsonify, request

from ph_stocks_advisor.data.models import normalize_symbol
from ph_stocks_advisor.web import app as web_app
from ph_stocks_advisor.web.auth import elevated_required, get_current_user, login_required

portfolio_bp = Blueprint("portfolio", __name__)


@portfolio_bp.route("/api/holdings/<symbol>", methods=["GET"])
@login_required
@elevated_required
def get_holding(symbol: str):
    """Return the current user's holding for a symbol."""
    user = get_current_user()
    assert user is not None

    clean_symbol = normalize_symbol(symbol)
    repo = web_app.get_repository()
    holding = repo.get_holding(user["email"], clean_symbol)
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


@portfolio_bp.route("/api/holdings/<symbol>", methods=["POST"])
@login_required
@elevated_required
def save_holding(symbol: str):
    """Save / update the current user's holding for a symbol."""
    from ph_stocks_advisor.infra.repository import HoldingRecord

    user = get_current_user()
    assert user is not None

    clean_symbol = normalize_symbol(symbol)
    data = request.get_json(silent=True) or {}
    try:
        shares = float(data.get("shares", 0))
        avg_cost = float(data.get("avg_cost", 0))
    except TypeError, ValueError:
        return jsonify({"error": "Invalid shares or avg_cost"}), 400

    if shares <= 0 or avg_cost <= 0:
        return jsonify({"error": "Shares and avg_cost must be positive"}), 400

    repo = web_app.get_repository()
    holding = HoldingRecord(
        user_id=user["email"],
        symbol=clean_symbol,
        shares=shares,
        avg_cost=avg_cost,
    )
    repo.save_holding(holding)
    return jsonify({"status": "saved", "symbol": clean_symbol})


@portfolio_bp.route("/api/holdings/<symbol>", methods=["DELETE"])
@login_required
@elevated_required
def delete_holding(symbol: str):
    """Remove the current user's holding for a symbol."""
    user = get_current_user()
    assert user is not None

    clean_symbol = normalize_symbol(symbol)
    repo = web_app.get_repository()
    repo.delete_holding(user["email"], clean_symbol)
    return jsonify({"status": "deleted", "symbol": clean_symbol})


@portfolio_bp.route("/api/portfolio-analyse/<symbol>", methods=["POST"])
@login_required
@elevated_required
def portfolio_analyse(symbol: str):
    """Trigger a portfolio-aware analysis for the current user's holding.

    Gate: only allowed after 3:00 PM PHT (market close).
    If no base report exists yet, one is dispatched first and the
    portfolio analysis is chained automatically.
    """
    from datetime import UTC

    from ph_stocks_advisor.web.tasks import analyse_stock, portfolio_analyse_stock

    user = get_current_user()
    assert user is not None

    clean_symbol = normalize_symbol(symbol)

    # Only allow after 3:00 PM PHT.
    if not web_app._is_past_cutoff():
        cutoff_pht = datetime.now(tz=web_app._PHT).replace(
            hour=web_app._CUTOFF_HOUR_PHT,
            minute=0,
            second=0,
            microsecond=0,
        )
        return jsonify(
            {
                "error": f"Portfolio analysis is available {web_app._cutoff_label()} (after market close).",
                "available_at": cutoff_pht.astimezone(UTC).isoformat(),
                "symbol": clean_symbol,
            }
        ), 425  # 425 Too Early

    repo = web_app.get_repository()

    # Require that the user has a holding saved for this symbol.
    holding = repo.get_holding(user["email"], clean_symbol)
    if holding is None:
        return jsonify({"error": "No holding found for this symbol. Save your position first."}), 400

    # Daily cooldown: one portfolio analysis per stock per day.
    # Resets at 3:00 PM PHT (UTC+8).
    existing_pr = repo.get_portfolio_report(user["email"], clean_symbol)
    if existing_pr and existing_pr.created_at and existing_pr.created_at >= web_app._last_cutoff():
        next_reset = web_app._next_cutoff()
        return jsonify(
            {
                "error": (
                    f"Portfolio analysis for {clean_symbol} was already run today. "
                    f"You can re-analyse {web_app._cutoff_label()}."
                ),
                "reset_at": next_reset.isoformat(),
                "symbol": clean_symbol,
            }
        ), 429

    # Check for a fresh base report; if missing, dispatch one first.
    record = repo.get_latest_by_symbol(clean_symbol)
    needs_base = record is None or record.created_at is None or record.created_at < web_app._last_cutoff()

    if needs_base:
        # Dispatch base analysis with portfolio analysis linked as a
        # callback so result.id stays the base task's ID for dedup/SSE.
        portfolio_task_id = str(uuid.uuid4())
        base_task = analyse_stock.s(clean_symbol, user_id=user["email"])
        portfolio_task = portfolio_analyse_stock.s(
            user_id=user["email"],
            shares=holding.shares,
            avg_cost=holding.avg_cost,
        ).set(task_id=portfolio_task_id)
        result = base_task.apply_async(link=[portfolio_task])

        # Store inflight lock for the base analysis dedup.
        r = web_app.get_redis()
        inflight_key = f"{web_app._INFLIGHT_PREFIX}{clean_symbol}"
        r.set(inflight_key, result.id, ex=web_app._INFLIGHT_TTL)
        r.set(f"{web_app._INFLIGHT_TASK_PREFIX}{result.id}", clean_symbol, ex=web_app._INFLIGHT_TTL)

        # Track portfolio analysis in-flight so a page refresh shows
        # the spinner instead of a stale report.
        pf_key = f"{web_app._PORTFOLIO_INFLIGHT_PREFIX}{user['email']}:{clean_symbol}"
        r.set(pf_key, portfolio_task_id, ex=web_app._INFLIGHT_TTL)

        return jsonify(
            {
                "status": "started",
                "task_id": result.id,
                "portfolio_task_id": portfolio_task_id,
                "symbol": clean_symbol,
                "chained": True,
            }
        )

    # Base report exists and is fresh — dispatch portfolio analysis only.
    assert record is not None  # guaranteed: needs_base was False
    task = portfolio_analyse_stock.delay(
        {},  # empty preceding-result placeholder
        symbol=clean_symbol,
        user_id=user["email"],
        shares=holding.shares,
        avg_cost=holding.avg_cost,
        base_report_id=record.id,
    )

    # Track portfolio analysis in-flight.
    r = web_app.get_redis()
    pf_key = f"{web_app._PORTFOLIO_INFLIGHT_PREFIX}{user['email']}:{clean_symbol}"
    r.set(pf_key, task.id, ex=web_app._INFLIGHT_TTL)

    return jsonify({"status": "started", "task_id": task.id, "symbol": clean_symbol})


@portfolio_bp.route("/api/portfolio-report/<symbol>")
@login_required
@elevated_required
def get_portfolio_report(symbol: str):
    """Return the latest portfolio report for the current user + symbol."""
    user = get_current_user()
    assert user is not None

    clean_symbol = normalize_symbol(symbol)
    repo = web_app.get_repository()
    pr = repo.get_portfolio_report(user["email"], clean_symbol)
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
                "analysis_html": web_app._body_to_html(pr.analysis) if pr.analysis else "",
                "created_at": pr.created_at.isoformat() if pr.created_at else None,
            }
        }
    )
