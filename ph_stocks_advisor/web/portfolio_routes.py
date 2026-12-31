"""Holdings and portfolio-aware analysis blueprint (elevated users only)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from flask import Blueprint, jsonify, request

from ph_stocks_advisor.data.models import normalize_symbol
from ph_stocks_advisor.infra.repository import HoldingRecord, HoldingStore, PortfolioStore
from ph_stocks_advisor.web.auth import elevated_required, get_current_user, login_required
from ph_stocks_advisor.web.runtime import (
    CUTOFF_HOUR_PHT,
    PHT,
    WebDeps,
    inflight_scope_for_analysis,
    set_chained_base_inflight,
    set_portfolio_inflight,
)

logger = logging.getLogger(__name__)


def create_portfolio_blueprint(deps: WebDeps) -> Blueprint:
    """Create the ``portfolio`` blueprint bound to explicit runtime *deps*."""
    bp = Blueprint("portfolio", __name__)

    @bp.route("/api/holdings/<symbol>", methods=["GET"])
    @login_required
    @elevated_required
    def get_holding(symbol: str):
        """Return the current user's holding for a symbol."""
        user = get_current_user()
        assert user is not None

        clean_symbol = normalize_symbol(symbol)
        repo: HoldingStore = deps.get_repository()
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

    @bp.route("/api/holdings/<symbol>", methods=["POST"])
    @login_required
    @elevated_required
    def save_holding(symbol: str):
        """Save / update the current user's holding for a symbol."""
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

        repo: HoldingStore = deps.get_repository()
        holding = HoldingRecord(
            user_id=user["email"],
            symbol=clean_symbol,
            shares=shares,
            avg_cost=avg_cost,
        )
        repo.save_holding(holding)
        return jsonify({"status": "saved", "symbol": clean_symbol})

    @bp.route("/api/holdings/<symbol>", methods=["DELETE"])
    @login_required
    @elevated_required
    def delete_holding(symbol: str):
        """Remove the current user's holding for a symbol."""
        user = get_current_user()
        assert user is not None

        clean_symbol = normalize_symbol(symbol)
        repo: HoldingStore = deps.get_repository()
        repo.delete_holding(user["email"], clean_symbol)
        return jsonify({"status": "deleted", "symbol": clean_symbol})

    @bp.route("/api/portfolio-analyse/<symbol>", methods=["POST"])
    @login_required
    @elevated_required
    def portfolio_analyse(symbol: str):
        """Trigger a portfolio-aware analysis for the current user's holding.

        Gate: only allowed after 3:00 PM PHT (market close).
        If no base report exists yet, one is dispatched first and the
        portfolio analysis is chained automatically.
        """
        from ph_stocks_advisor.web.tasks import (
            analyse_stock,
            clear_portfolio_inflight_on_error,
            portfolio_analyse_stock,
        )

        user = get_current_user()
        assert user is not None

        clean_symbol = normalize_symbol(symbol)

        # Only allow after 3:00 PM PHT.
        if not deps.is_past_cutoff():
            cutoff_pht = datetime.now(tz=PHT).replace(
                hour=CUTOFF_HOUR_PHT,
                minute=0,
                second=0,
                microsecond=0,
            )
            return jsonify(
                {
                    "error": f"Portfolio analysis is available {deps.cutoff_label()} (after market close).",
                    "available_at": cutoff_pht.astimezone(UTC).isoformat(),
                    "symbol": clean_symbol,
                }
            ), 425  # 425 Too Early

        repo = deps.get_repository()

        # Require that the user has a holding saved for this symbol.
        holding = repo.get_holding(user["email"], clean_symbol)
        if holding is None:
            return jsonify({"error": "No holding found for this symbol. Save your position first."}), 400

        # Daily cooldown: one portfolio analysis per stock per day.
        # Resets at 3:00 PM PHT (UTC+8).
        existing_pr = repo.get_portfolio_report(user["email"], clean_symbol)
        if existing_pr and existing_pr.created_at and existing_pr.created_at >= deps.last_cutoff():
            next_reset = deps.next_cutoff()
            return jsonify(
                {
                    "error": (
                        f"Portfolio analysis for {clean_symbol} was already run today. "
                        f"You can re-analyse {deps.cutoff_label()}."
                    ),
                    "reset_at": next_reset.isoformat(),
                    "symbol": clean_symbol,
                }
            ), 429

        # Check for a fresh base report; if missing, dispatch one first.
        record = repo.get_latest_by_symbol(clean_symbol)
        needs_base = record is None or record.created_at is None or record.created_at < deps.last_cutoff()

        owner_id: str | None = None
        active_provider: str | None = None
        byok_kwargs: dict[str, str] = {}
        try:
            from ph_stocks_advisor.infra.user_keys import get_active_user_llm_provider, user_key_owner

            owner_id = user_key_owner(user)
            active_provider = get_active_user_llm_provider(repo, owner_id)
            if active_provider is not None and owner_id:
                byok_kwargs = {"key_owner": owner_id, "expected_provider": active_provider}
        except Exception:
            logger.exception("Could not check active BYOK provider for %s", clean_symbol)
            return (
                jsonify({"error": "Could not load your AI provider settings right now. Please try again shortly."}),
                503,
            )

        if needs_base:
            portfolio_task_id = str(uuid.uuid4())
            base_task = analyse_stock.s(clean_symbol, user_id=user["email"], **byok_kwargs)
            portfolio_task = portfolio_analyse_stock.s(
                user_id=user["email"],
                shares=holding.shares,
                avg_cost=holding.avg_cost,
                **byok_kwargs,
            ).set(task_id=portfolio_task_id)
            err_cb = clear_portfolio_inflight_on_error.s(user_id=user["email"], symbol=clean_symbol)
            result = base_task.apply_async(link=[portfolio_task], link_error=[err_cb])

            r = deps.get_redis()
            base_lock_scope = inflight_scope_for_analysis(
                clean_symbol,
                key_owner=owner_id if active_provider is not None else None,
                expected_provider=active_provider,
            )
            set_chained_base_inflight(r, base_lock_scope, result.id)
            set_portfolio_inflight(r, user["email"], clean_symbol, portfolio_task_id)

            return jsonify(
                {
                    "status": "started",
                    "task_id": result.id,
                    "portfolio_task_id": portfolio_task_id,
                    "symbol": clean_symbol,
                    "chained": True,
                }
            )

        assert record is not None  # guaranteed: needs_base was False
        task = portfolio_analyse_stock.delay(
            {},  # empty preceding-result placeholder
            symbol=clean_symbol,
            user_id=user["email"],
            shares=holding.shares,
            avg_cost=holding.avg_cost,
            base_report_id=record.id,
            **byok_kwargs,
        )

        set_portfolio_inflight(deps.get_redis(), user["email"], clean_symbol, task.id)
        return jsonify({"status": "started", "task_id": task.id, "symbol": clean_symbol})

    @bp.route("/api/portfolio-report/<symbol>")
    @login_required
    @elevated_required
    def get_portfolio_report(symbol: str):
        """Return the latest portfolio report for the current user + symbol."""
        user = get_current_user()
        assert user is not None

        clean_symbol = normalize_symbol(symbol)
        repo: PortfolioStore = deps.get_repository()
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
                    "analysis_html": deps.render_markdown_html(pr.analysis) if pr.analysis else "",
                    "created_at": pr.created_at.isoformat() if pr.created_at else None,
                }
            }
        )

    return bp
