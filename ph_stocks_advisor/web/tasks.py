"""
Celery task definitions.

Each task encapsulates one unit of background work. The web app
dispatches tasks via ``.delay()``; the Celery worker executes them
in a separate container.

Single Responsibility: tasks only bridge the queue boundary — actual
analysis logic stays in ``graph.workflow``.
"""

from __future__ import annotations

import logging

from ph_stocks_advisor.web.celery_app import celery_app
from ph_stocks_advisor.web.runtime import (
    UNEXPECTED_FAILURE_MESSAGE,
    clear_base_inflight,
    clear_portfolio_inflight,
    inflight_scope_for_analysis,
)

logger = logging.getLogger(__name__)


def _email_report(
    symbol: str,
    verdict: str,
    score: int | None,
    summary: str,
    user_id: str,
    *,
    record=None,
) -> None:
    """Email the finished analysis to the user who requested it.

    Best-effort by design: the report is already saved and visible in the app,
    so a mail failure must never fail the task — but it is logged as an error
    because a silently-dead mail pipeline is invisible from the UI.
    ``user_id`` is the signed-in user's email; "anonymous" (auth disabled) has
    no address to send to.
    """
    # EVERYTHING is inside the try — the report is already saved, so nothing
    # this function does (a None user_id, an import error, a builder bug, a
    # provider outage) may fail the task. The error log is the report of
    # record for a mail pipeline failure; the UI is unaffected either way.
    try:
        if not user_id or "@" not in user_id:
            return
        from ph_stocks_advisor.infra.config import get_email_sender, get_settings
        from ph_stocks_advisor.infra.email import build_report_email

        base_url = get_settings().app_base_url.rstrip("/")
        subject, html = build_report_email(
            symbol=symbol,
            verdict=verdict,
            score=score,
            summary=summary,
            report_url=f"{base_url}/report/{symbol}",
            record=record,
        )
        get_email_sender().send(to=user_id, subject=subject, html=html)
    except Exception:
        logger.error("Failed to email %s report to %s", symbol, user_id, exc_info=True)


def _clear_inflight_lock(symbol: str, task_id: str | None = None) -> None:
    """Remove the inflight dedup lock and reverse mapping for *symbol*."""
    from ph_stocks_advisor.infra.config import get_redis

    try:
        clear_base_inflight(get_redis(), symbol, task_id)
    except Exception:
        logger.debug("Could not clear inflight lock for %s", symbol, exc_info=True)


@celery_app.task(bind=True, name="analyse_stock")
def analyse_stock(
    self,
    symbol: str,
    user_id: str = "anonymous",
    key_owner: str | None = None,
    expected_provider: str | None = None,
    quota_reserved: bool = True,
) -> dict:
    """Run the full multi-agent analysis for a stock symbol.

    Returns a dict with ``symbol``, ``verdict``, and ``report_id``
    so the web app can retrieve / display the result.

    *quota_reserved* is ``False`` when the dispatcher took no daily-quota slot
    (elevated, BYOK, and chained portfolio runs), so a failure must not hand
    one back.
    """
    from ph_stocks_advisor.data.models import FinalReport
    from ph_stocks_advisor.graph.workflow import run_analysis
    from ph_stocks_advisor.infra.config import get_repository
    from ph_stocks_advisor.infra.repository import ReportRecord
    from ph_stocks_advisor.infra.user_keys import (
        ApiKeyDecryptionError,
        UserApiKeyMissingError,
        exception_contains_api_key,
        redact_api_keys,
        resolve_user_llm_settings,
    )
    from ph_stocks_advisor.web.progress import (
        STEP_SAVING,
        STEP_VALIDATING,
        publish_progress,
    )
    from ph_stocks_advisor.web.rate_limit import release as rl_release

    task_id = self.request.id
    lock_scope = inflight_scope_for_analysis(
        symbol,
        key_owner=key_owner,
        expected_provider=expected_provider,
    )
    logger.info("Starting analysis for %s (task %s)", symbol, task_id)

    def _release_quota() -> None:
        """Return the reserved daily slot so a failed run can be retried."""
        if not quota_reserved or expected_provider is not None:
            return
        try:
            from ph_stocks_advisor.infra.config import get_redis

            rl_release(get_redis(), user_id)
        except Exception:
            logger.warning("Failed to release rate-limit slot for %s", user_id, exc_info=True)

    # Notify the SSE stream that the analysis has begun.
    publish_progress(task_id, STEP_VALIDATING)

    active_provider: str | None = expected_provider
    try:
        repo = get_repository()
        run_settings = None
        if expected_provider is not None:
            run_settings, active_provider = resolve_user_llm_settings(
                repo,
                key_owner,
                expected_provider=expected_provider,
            )
        result = run_analysis(symbol, task_id=task_id, user_id=user_id, settings=run_settings)
        report: FinalReport | None = result.get("final_report")

        if report is None:
            error_msg = result.get("error", "Analysis produced no report.")
            logger.error("Analysis for %s failed: %s", symbol, error_msg)
            _release_quota()
            # Use STEP_VALIDATING if the error came from symbol validation,
            # otherwise use STEP_SAVING as a generic failure step.
            error_step = STEP_VALIDATING if result.get("error") else STEP_SAVING
            publish_progress(task_id, error_step, done=True, error=error_msg)
            return {"symbol": symbol, "error": error_msg}

        # Persist to database
        publish_progress(task_id, STEP_SAVING)
        record = ReportRecord.from_final_report(report)
        report_id = repo.save(record)

        if report.warnings:
            logger.warning(
                "Analysis for %s completed WITH WARNINGS — verdict=%s, score=%s, report_id=%d, warnings=%s",
                symbol,
                report.verdict.value,
                report.score,
                report_id,
                " | ".join(report.warnings),
            )
        else:
            logger.info(
                "Analysis for %s complete — verdict=%s, score=%s, report_id=%d",
                symbol,
                report.verdict.value,
                report.score,
                report_id,
            )
        publish_progress(
            task_id,
            STEP_SAVING,
            done=True,
            symbol=symbol,
            verdict=report.verdict.value,
            score=report.score,
            report_id=report_id,
            warnings=report.warnings,
        )
        _email_report(symbol, report.verdict.value, report.score, report.summary, user_id, record=record)
        return {
            "symbol": symbol,
            "verdict": report.verdict.value,
            "score": report.score,
            "report_id": report_id,
            "warnings": report.warnings,
        }
    except (ApiKeyDecryptionError, UserApiKeyMissingError) as exc:
        logger.warning("BYOK key unavailable for %s (task %s): %s", symbol, task_id, exc)
        publish_progress(task_id, STEP_SAVING, done=True, error=str(exc))
        return {"symbol": symbol, "error": str(exc)}
    except Exception as exc:
        from ph_stocks_advisor.infra.llm_errors import friendly_llm_error

        _release_quota()
        raw_msg = str(exc)
        redacted_msg = redact_api_keys(raw_msg)
        friendly = friendly_llm_error(exc, user_key_provider=active_provider)
        # Everyone who joined this run sees the published text, so it is
        # either a message written for users or the generic one.
        publish_progress(task_id, STEP_SAVING, done=True, error=friendly or UNEXPECTED_FAILURE_MESSAGE)
        if active_provider is not None and friendly is not None:
            return {"symbol": symbol, "error": friendly}
        if exception_contains_api_key(exc):
            raise RuntimeError(friendly or redacted_msg) from None
        raise
    finally:
        # Always clear the inflight dedup lock so a new analysis can run
        _clear_inflight_lock(lock_scope, task_id=task_id)


@celery_app.task(bind=True, name="portfolio_analyse_stock")
def portfolio_analyse_stock(
    self,
    preceding_result: dict | None = None,
    *,
    symbol: str | None = None,
    user_id: str,
    shares: float,
    avg_cost: float,
    base_report_id: int | None = None,
    key_owner: str | None = None,
    expected_provider: str | None = None,
) -> dict:
    """Run a portfolio-aware analysis for an elevated user's holding.

    When chained after ``analyse_stock``, *preceding_result* carries the
    base analysis output (with ``report_id`` and ``symbol``).  When
    called standalone, ``symbol`` and ``base_report_id`` must be
    provided explicitly.
    """
    from ph_stocks_advisor.agents.portfolio import PortfolioAgent
    from ph_stocks_advisor.infra.config import get_agent_llm, get_repository
    from ph_stocks_advisor.infra.repository import PortfolioReportRecord
    from ph_stocks_advisor.infra.user_keys import (
        ApiKeyDecryptionError,
        UserApiKeyMissingError,
        redact_api_keys,
        resolve_user_llm_settings,
    )

    preceding_error: str | None = None
    if preceding_result and isinstance(preceding_result, dict):
        if preceding_result.get("error"):
            preceding_error = str(preceding_result["error"])
            symbol = symbol or preceding_result.get("symbol")
        else:
            symbol = symbol or preceding_result.get("symbol")
            base_report_id = base_report_id or preceding_result.get("report_id")

    if not symbol:
        if preceding_error:
            return {"symbol": None, "error": f"Base analysis failed: {preceding_error}"}
        return {"error": "Symbol is required."}

    task_id = self.request.id
    logger.info("Portfolio analysis for %s (user=%s, task=%s)", symbol, user_id, task_id)

    active_provider: str | None = expected_provider
    try:
        if preceding_error:
            return {"symbol": symbol, "error": f"Base analysis failed: {preceding_error}"}
        if not base_report_id:
            return {"symbol": symbol, "error": "Base report ID is required."}

        repo = get_repository()
        record = repo.get_by_id(base_report_id)
        if record is None:
            return {"symbol": symbol, "error": "Base report not found."}

        run_settings = None
        if expected_provider is not None:
            run_settings, active_provider = resolve_user_llm_settings(
                repo,
                key_owner,
                expected_provider=expected_provider,
            )

        # Fetch current price for P/L calculation.
        current_price = 0.0
        try:
            from ph_stocks_advisor.data.services.price import fetch_stock_price

            price_data = fetch_stock_price(symbol)
            if price_data and price_data.current_price > 0:
                current_price = price_data.current_price
        except Exception:
            logger.debug("Could not fetch live price for %s", symbol)

        if current_price <= 0:
            # Without a price the P/L would be invented, and the advice with it.
            return {
                "symbol": symbol,
                "error": f"The current price of {symbol} is unavailable right now. Please try again in a moment.",
            }

        llm = get_agent_llm("portfolio", run_settings)
        agent = PortfolioAgent(llm)
        analysis = agent.run(
            symbol=symbol,
            shares=shares,
            avg_cost=avg_cost,
            current_price=current_price,
            base_report=record.summary or "",
            sentiment_context=getattr(record, "sentiment_section", "") or "",
            verdict=record.verdict or "",
            score=record.score,
            report_warnings=list(getattr(record, "warnings", None) or []),
            user_id=user_id,
            session_id=task_id,
            byok_provider=active_provider,
        )

        # Persist the portfolio report.
        pr = PortfolioReportRecord(
            id=None,
            user_id=user_id,
            symbol=symbol,
            shares=shares,
            avg_cost=avg_cost,
            analysis=analysis,
            base_report_id=base_report_id,
        )
        report_id = repo.save_portfolio_report(pr)
        logger.info(
            "Portfolio analysis for %s complete — report_id=%d",
            symbol,
            report_id,
        )
        return {
            "symbol": symbol,
            "report_id": report_id,
            "status": "done",
        }
    except (ApiKeyDecryptionError, UserApiKeyMissingError) as exc:
        logger.warning("BYOK key unavailable for portfolio analysis %s: %s", symbol, exc)
        return {"symbol": symbol, "error": str(exc)}
    except Exception as exc:
        from ph_stocks_advisor.infra.llm_errors import friendly_llm_error

        redacted_msg = redact_api_keys(str(exc))
        logger.error("Portfolio analysis failed for %s: %s", symbol, redacted_msg)
        friendly = friendly_llm_error(exc, user_key_provider=active_provider)
        return {"symbol": symbol, "error": friendly or UNEXPECTED_FAILURE_MESSAGE}
    finally:
        # Clear the portfolio in-flight lock so the page shows the
        # result instead of the spinner on the next load.
        try:
            from ph_stocks_advisor.infra.config import get_redis

            clear_portfolio_inflight(get_redis(), user_id, symbol, task_id)
        except Exception:
            logger.debug("Could not clear portfolio inflight lock for %s", symbol)


def store_portfolio_never_ran(symbol: str, task_id: str, reason: str) -> None:
    """Record a final result for a chained portfolio task that will never start.

    Without one, Celery reports it as pending forever and a page polling it
    never stops waiting.
    """
    try:
        celery_app.backend.store_result(task_id, {"symbol": symbol, "error": reason}, "SUCCESS")
    except Exception:
        logger.warning("Could not store the outcome of portfolio task %s", task_id, exc_info=True)


@celery_app.task(name="clear_portfolio_inflight_on_error")
def clear_portfolio_inflight_on_error(
    request,
    exc,
    traceback,
    *,
    user_id: str,
    symbol: str,
    task_id: str,
) -> None:
    """Celery ``link_error`` callback that clears ``portfolio:inflight`` when a
    chained base ``analyse_stock`` task raises unexpectedly."""
    store_portfolio_never_ran(symbol, task_id, "The base analysis failed. Please try again.")
    try:
        from ph_stocks_advisor.infra.config import get_redis

        clear_portfolio_inflight(get_redis(), user_id, symbol, task_id)
    except Exception:
        logger.debug("Could not clear portfolio inflight lock on error for %s", symbol)
