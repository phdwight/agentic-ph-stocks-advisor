"""Holdings and portfolio-aware analysis blueprint (elevated users only)."""

from __future__ import annotations

import logging
import math
import uuid

from flask import Blueprint, jsonify, request

from ph_stocks_advisor.data.models import normalize_symbol
from ph_stocks_advisor.infra.repository import HoldingRecord, HoldingStore, PortfolioStore
from ph_stocks_advisor.web.auth import elevated_required, get_current_user, login_required
from ph_stocks_advisor.web.runtime import (
    WebDeps,
    claim_base_inflight,
    claim_portfolio_inflight,
    clear_base_inflight,
    clear_portfolio_inflight,
    get_portfolio_inflight,
    inflight_scope_for_analysis,
    register_base_inflight_task,
    register_portfolio_chain,
)

logger = logging.getLogger(__name__)

# Width of the ``holdings.symbol`` column on Postgres.
_MAX_SYMBOL_LEN = 20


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
        if not clean_symbol or len(clean_symbol) > _MAX_SYMBOL_LEN:
            return jsonify({"error": "Invalid symbol"}), 400
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid shares or avg_cost"}), 400
        try:
            shares = float(data.get("shares", 0))
            avg_cost = float(data.get("avg_cost", 0))
        except TypeError, ValueError, OverflowError:
            return jsonify({"error": "Invalid shares or avg_cost"}), 400

        # JSON ``NaN`` / ``Infinity`` parse as floats and slip past ``<= 0``.
        if not (math.isfinite(shares) and math.isfinite(avg_cost)):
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
            return jsonify(
                {
                    "error": f"Portfolio analysis is available {deps.cutoff_label()} (after market close).",
                    "available_at": deps.next_cutoff().isoformat(),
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

        # Claim both locks before dispatching anything, so a double click or a
        # run started by someone else can never produce a duplicate.
        r = deps.get_redis()
        portfolio_task_id = str(uuid.uuid4())
        if not claim_portfolio_inflight(r, user["email"], clean_symbol, portfolio_task_id):
            running = get_portfolio_inflight(r, user["email"], clean_symbol)
            if running:
                return jsonify({"status": "inflight", "task_id": running, "symbol": clean_symbol})
            return jsonify({"error": "Your previous analysis is just finishing. Please try again."}), 409

        base_task_id = str(uuid.uuid4()) if needs_base else None
        base_lock_scope = inflight_scope_for_analysis(
            clean_symbol,
            key_owner=owner_id if active_provider is not None else None,
            expected_provider=active_provider,
        )
        if base_task_id is not None and not claim_base_inflight(r, base_lock_scope, base_task_id):
            clear_portfolio_inflight(r, user["email"], clean_symbol, portfolio_task_id)
            return jsonify(
                {
                    "error": (
                        f"A new {clean_symbol} report is already being prepared. "
                        "Run your portfolio analysis once it is ready."
                    ),
                    "symbol": clean_symbol,
                }
            ), 409

        try:
            if base_task_id is not None:
                portfolio_task = portfolio_analyse_stock.s(
                    user_id=user["email"],
                    shares=holding.shares,
                    avg_cost=holding.avg_cost,
                    **byok_kwargs,
                ).set(task_id=portfolio_task_id)
                err_cb = clear_portfolio_inflight_on_error.s(
                    user_id=user["email"], symbol=clean_symbol, task_id=portfolio_task_id
                )
                register_base_inflight_task(r, base_lock_scope, base_task_id)
                register_portfolio_chain(r, base_task_id, user["email"], clean_symbol, portfolio_task_id)
                # No daily quota slot is reserved here, so a failure must not refund one.
                analyse_stock.s(clean_symbol, user_id=user["email"], quota_reserved=False, **byok_kwargs).apply_async(
                    task_id=base_task_id, link=[portfolio_task], link_error=[err_cb]
                )
                return jsonify(
                    {
                        "status": "started",
                        "task_id": base_task_id,
                        "portfolio_task_id": portfolio_task_id,
                        "symbol": clean_symbol,
                        "chained": True,
                    }
                )

            assert record is not None  # guaranteed: needs_base was False
            portfolio_analyse_stock.apply_async(
                args=({},),  # empty preceding-result placeholder
                kwargs={
                    "symbol": clean_symbol,
                    "user_id": user["email"],
                    "shares": holding.shares,
                    "avg_cost": holding.avg_cost,
                    "base_report_id": record.id,
                    **byok_kwargs,
                },
                task_id=portfolio_task_id,
            )
        except Exception:
            logger.exception("Could not dispatch portfolio analysis for %s", clean_symbol)
            clear_portfolio_inflight(r, user["email"], clean_symbol, portfolio_task_id)
            if base_task_id is not None:
                clear_base_inflight(r, base_lock_scope, base_task_id)
            return jsonify({"error": "Could not start the analysis right now. Please try again."}), 503
        return jsonify({"status": "started", "task_id": portfolio_task_id, "symbol": clean_symbol})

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
