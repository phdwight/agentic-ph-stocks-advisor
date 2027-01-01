"""
Dividend data service — fetches dividend metrics for PSE stocks.

Single Responsibility: only handles dividend data retrieval
and sustainability analysis.
"""

from __future__ import annotations

import logging

from ph_stocks_advisor.data.clients.dragonfi import (
    fetch_annual_cashflow_trends,
    fetch_annual_income_trends,
    fetch_stock_profile,
)
from ph_stocks_advisor.data.clients.pse_edge_company_dividends import (
    fetch_company_dividend_announcements,
)
from ph_stocks_advisor.data.clients.pse_edge_dividends import (
    fetch_recent_dividend_declarations,
)
from ph_stocks_advisor.data.models import DividendInfo, normalize_symbol

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_sustainability_note(
    *,
    is_reit: bool,
    payout_ratio: float,
    net_income_trend: dict[str, float],
    fcf_trend: dict[str, float],
) -> str:
    """Generate a human-readable sustainability assessment."""
    parts: list[str] = []

    if is_reit:
        parts.append(
            "This is a Philippine REIT, legally required to distribute "
            "at least 90% of its distributable income as dividends."
        )

    if len(net_income_trend) >= 3:
        years_sorted = sorted(net_income_trend.keys())
        first_ni = net_income_trend[years_sorted[0]]
        last_ni = net_income_trend[years_sorted[-1]]
        if first_ni > 0 and last_ni > first_ni:
            growth = ((last_ni - first_ni) / first_ni) * 100
            parts.append(
                f"Net income grew ~{growth:.0f}% from {years_sorted[0]} to "
                f"{years_sorted[-1]} ({first_ni / 1e9:.2f}B → {last_ni / 1e9:.2f}B PHP), "
                "supporting the dividend."
            )
        elif last_ni > 0:
            parts.append(f"Net income in {years_sorted[-1]}: {last_ni / 1e9:.2f}B PHP.")

    if payout_ratio > 0:
        parts.append(f"Estimated payout ratio: {payout_ratio * 100:.1f}%.")

    if fcf_trend:
        latest_fcf_year = max(fcf_trend.keys())
        latest_fcf = fcf_trend[latest_fcf_year]
        if latest_fcf > 0:
            parts.append(f"Free cash flow in {latest_fcf_year}: {latest_fcf / 1e9:.2f}B PHP (positive).")

    return " ".join(parts)


def _two_year_trend(prev_key: str, previous: float, cur_key: str, current: float) -> dict[str, float]:
    """Year → value mapping; a zero previous year means "not reported", so it is left out."""
    trend = {prev_key: float(previous)} if previous else {}
    trend[cur_key] = float(current)
    return trend


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def fetch_dividend_info(symbol: str) -> DividendInfo:
    """Fetch dividend data for a PSE-listed stock.

    Source: DragonFi (profile + financials). Returns a minimal object when
    dividend data is unavailable.

    Computes:
    - ``dividend_rate`` from yield × price (per-share annual dividend)
    - ``payout_ratio`` from estimated total dividends vs. net income
    - ``is_reit`` flag (Philippine REITs must distribute ≥90% distributable income)
    - ``net_income_trend`` / ``revenue_trend`` / ``free_cash_flow_trend`` — multi-year
    - ``dividend_sustainability_note`` — auto-generated note about sustainability
    """
    symbol = normalize_symbol(symbol)
    profile = fetch_stock_profile(symbol)

    div_yield_raw = float(profile.get("dividendYield", 0) or 0) if profile else 0.0
    # Resolved before the branch so the no-dividend-data fallback below still
    # reports REIT status correctly (a REIT whose yield data is missing must
    # not be silently classified as a non-REIT).
    is_reit = bool(profile.get("isREIT", False)) if profile else False

    if div_yield_raw > 0 and profile:
        # DragonFi always reports dividend yield as a percentage — 5.54 means
        # 5.54%, and 0.8 means 0.8% (not 80%) → normalise to decimal.
        div_yield = div_yield_raw / 100.0

        current_price = float(profile.get("price", 0) or 0)
        shares_outstanding = float(profile.get("sharesOutstanding", 0) or 0)

        # Compute per-share annual dividend rate from yield × price
        dividend_rate = round(current_price * div_yield, 4) if current_price else 0.0

        # Fetch financial trends
        income_trends = fetch_annual_income_trends(symbol)
        cf_trends = fetch_annual_cashflow_trends(symbol)

        net_income_trend = income_trends.get("net_income") or {}
        revenue_trend = income_trends.get("revenue") or {}
        fcf_trend = cf_trends.get("fcf") or {}

        # Estimate payout ratio: total dividends / net income (latest year)
        payout_ratio = 0.0
        if dividend_rate > 0 and shares_outstanding > 0 and net_income_trend:
            latest_year = max(net_income_trend.keys())
            latest_ni = net_income_trend[latest_year]
            if latest_ni > 0:
                total_dividends = dividend_rate * shares_outstanding
                payout_ratio = round(total_dividends / latest_ni, 4)

        # CASH-based coverage (FFO proxy): total dividends / latest FCF.
        # Net income understates REIT earning power (heavy depreciation), so
        # an NI payout >100% can still be fine — but paying out more cash
        # than the business generates (>1.0 here) is a genuine concern.
        # Computed deterministically: the LLM judges, never does arithmetic.
        fcf_payout_ratio = 0.0
        if dividend_rate > 0 and shares_outstanding > 0 and fcf_trend:
            latest_fcf_year = max(fcf_trend.keys())
            latest_fcf = fcf_trend[latest_fcf_year]
            if latest_fcf > 0:
                fcf_payout_ratio = round((dividend_rate * shares_outstanding) / latest_fcf, 4)

        sustainability_note = _build_sustainability_note(
            is_reit=is_reit,
            payout_ratio=payout_ratio,
            net_income_trend=net_income_trend,
            fcf_trend=fcf_trend,
        )

        # Primary PSE EDGE source: structured dividend history table from the
        # company dividends page (dividends_and_rights_form.do?cmpy_id=…).
        ex_dividend_date_str: str | None = None
        declared_dividends = ""
        dividend_announcements = []
        try:
            dividend_announcements = fetch_company_dividend_announcements(symbol)
            if dividend_announcements:
                declared_dividends = "; ".join(f"{symbol}, {a.to_summary()}" for a in dividend_announcements)
                # A stock dividend's ex-date is not the date to buy by for cash.
                ex_dividend_date_str = next(
                    (a.ex_date for a in dividend_announcements if a.is_cash and a.ex_date), None
                )
        except Exception as exc:
            logger.warning(
                "PSE EDGE company dividend page fetch failed for %s: %s",
                symbol,
                exc,
            )

        # Fallback: only scrape individual Form 6-1 / REIT-6-A disclosure
        # popups when the company dividends table returned no announcements.
        if not dividend_announcements:
            try:
                declarations = fetch_recent_dividend_declarations(symbol)
                if declarations:
                    declared_dividends = "; ".join(d.to_summary() for d in declarations)
                    if declarations[0].ex_date:
                        ex_dividend_date_str = declarations[0].ex_date
            except Exception as exc:
                logger.warning("PSE EDGE dividend fetch failed for %s: %s", symbol, exc)

        return DividendInfo(
            symbol=symbol,
            dividend_rate=dividend_rate,
            dividend_yield=div_yield,
            payout_ratio=payout_ratio,
            fcf_payout_ratio=fcf_payout_ratio,
            ex_dividend_date=ex_dividend_date_str,
            five_year_avg_yield=0.0,
            is_reit=is_reit,
            annual_dividend_per_share=dividend_rate,
            net_income_trend=net_income_trend,
            revenue_trend=revenue_trend,
            free_cash_flow_trend=fcf_trend,
            dividend_sustainability_note=sustainability_note,
            recent_declared_dividends=declared_dividends,
            dividend_announcements=dividend_announcements,
        )

    if not profile:
        # DragonFi OUTAGE (no profile at all) — enrich from PSE EDGE so the
        # dividend agent still sees declared dividends and audited income
        # trends. Yield/payout stay unset (they need DragonFi pricing data);
        # the prompt states what could not be computed. This branch is only
        # for outages: a live profile with zero yield keeps the minimal
        # return below so a pays-no-dividend stock still reads as a clean
        # "no dividend history" data gap.
        logger.warning("DragonFi profile unavailable for %s — trying PSE EDGE enrichment", symbol)
        from ph_stocks_advisor.data.clients.pse_edge import (
            fetch_annual_financials,
            is_reit_from_edge,
        )

        # REIT status from the EDGE registry (DragonFi's isREIT is gone with
        # the profile); unknown maps to False, never inferred by the LLM.
        is_reit = is_reit_from_edge(symbol) is True

        announcements = []
        try:
            announcements = fetch_company_dividend_announcements(symbol)
        except Exception as exc:
            logger.warning("PSE EDGE dividend announcements failed for %s: %s", symbol, exc)
        ni_trend: dict[str, float] = {}
        rev_trend: dict[str, float] = {}
        fin = fetch_annual_financials(symbol)
        if fin:
            fy = fin.get("fiscal_year")
            cur_key, prev_key = (str(fy), str(int(fy) - 1)) if fy else ("latest", "prior")  # type: ignore[arg-type]
            ni = fin.get("net_income") or (0.0, 0.0)
            rev = fin.get("revenue") or (0.0, 0.0)
            if ni[0]:  # type: ignore[index]
                ni_trend = _two_year_trend(prev_key, ni[1], cur_key, ni[0])  # type: ignore[index]
            if rev[0]:  # type: ignore[index]
                rev_trend = _two_year_trend(prev_key, rev[1], cur_key, rev[0])  # type: ignore[index]
        if announcements or ni_trend:
            return DividendInfo(
                symbol=symbol,
                is_reit=is_reit,
                net_income_trend=ni_trend,
                revenue_trend=rev_trend,
                dividend_announcements=announcements,
                source_unavailable=True,
                dividend_sustainability_note=(
                    "Market data source unavailable — yield and payout ratios could "
                    "not be computed this run. Declared dividends and audited income "
                    "trends below are sourced from PSE EDGE."
                ),
            )

    # No dividend data available from DragonFi
    logger.warning("DragonFi returned no dividend data for %s", symbol)
    return DividendInfo(symbol=symbol, is_reit=is_reit, source_unavailable=not profile)
