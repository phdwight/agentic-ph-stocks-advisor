"""
Valuation data service — computes fair-value estimates for PSE stocks.

Single Responsibility: only handles valuation data retrieval and
fair-value calculation (Graham Number).
"""

from __future__ import annotations

import logging
import math

from ph_stocks_advisor.data.clients.dragonfi import (
    fetch_security_valuation,
    fetch_stock_profile,
)
from ph_stocks_advisor.data.models import FairValueEstimate, normalize_symbol, round_price

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _graham_number(eps: float, book_value: float) -> float:
    """Calculate the (unrounded) Graham Number: sqrt(22.5 × EPS × BVPS)."""
    if eps > 0 and book_value > 0:
        return math.sqrt(22.5 * eps * book_value)
    return 0.0


def _discount_pct(fair_value: float, current_price: float) -> float:
    """Positive = undervalued, negative = overvalued."""
    if fair_value > 0:
        return round(((fair_value - current_price) / fair_value) * 100, 2)
    return 0.0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def fetch_fair_value(symbol: str) -> FairValueEstimate:
    """Compute a rough fair-value estimate using fundamental ratios.

    Source: DragonFi valuation + metrics. Returns a minimal object when
    data is unavailable.
    """
    symbol = normalize_symbol(symbol)
    profile = fetch_stock_profile(symbol)
    valuation = fetch_security_valuation(symbol)

    current_price = float(profile.get("price", 0) or 0) if profile else 0.0
    is_reit = bool(profile.get("isREIT", False)) if profile else False
    # DragonFi reports the yield as a percentage (5.54 means 5.54%).
    dividend_yield = float(profile.get("dividendYield", 0) or 0) / 100.0 if profile else 0.0

    # Extract from DragonFi valuation
    if not valuation:
        valuation = {}
    annual = valuation.get("annualValuation") or {}
    pe_data = annual.get("priceToEarnings") or {}
    pb_data = annual.get("priceToBook") or {}

    pe = float(pe_data.get("Current", 0) or 0)
    pb = float(pb_data.get("Current", 0) or 0)

    # Compute book value per share from PB ratio
    book_value = current_price / pb if pb > 0 else 0.0

    # Compute EPS from PE ratio
    eps = current_price / pe if pe > 0 else 0.0

    # Graham-number estimate. Computed from unrounded inputs and rounded only
    # for output: a sub-peso stock's EPS would otherwise round to zero.
    estimated_fv = _graham_number(eps, book_value)
    if estimated_fv == 0.0 and pe > 0 and current_price > 0:
        estimated_fv = (current_price / pe) * 15

    discount = _discount_pct(estimated_fv, current_price)

    if current_price > 0:
        return FairValueEstimate(
            symbol=symbol,
            current_price=current_price,
            book_value=round_price(book_value),
            pe_ratio=pe,
            pb_ratio=pb,
            peg_ratio=0.0,
            forward_pe=0.0,
            estimated_fair_value=round_price(estimated_fv),
            discount_pct=discount,
            dividend_yield=round(dividend_yield, 6),
            annual_dividend_per_share=round(current_price * dividend_yield, 4),
            is_reit=is_reit,
        )

    # DragonFi could not price the stock — fall back to PSE EDGE: the
    # stockData page gives the price, and the financial-reports page gives
    # audited EPS + book value per share, which is everything the Graham
    # estimate needs (kept the valuation dimension alive during DragonFi's
    # 2026-07-23 HTTP 515 outage). REIT status comes from the EDGE company
    # registry (name/description — registry data, never LLM-inferred);
    # unknown (None) maps to False so REIT rules are only applied on a
    # definitive signal.
    logger.warning("DragonFi returned no valuation data for %s — trying PSE EDGE", symbol)
    from ph_stocks_advisor.data.clients.pse_edge import (
        fetch_annual_financials,
        fetch_stock_snapshot,
        is_reit_from_edge,
    )

    snapshot = fetch_stock_snapshot(symbol)
    financials = fetch_annual_financials(symbol)
    if snapshot and financials:
        price = float(snapshot["price"])
        eps = float(financials.get("eps") or 0.0)  # type: ignore[arg-type]
        bvps = float(financials.get("book_value_per_share") or 0.0)  # type: ignore[arg-type]
        if price > 0 and eps > 0:
            estimated_fv = _graham_number(eps, bvps)
            if estimated_fv == 0.0:
                estimated_fv = eps * 15  # classic Graham base P/E
            return FairValueEstimate(
                symbol=symbol,
                current_price=price,
                book_value=bvps,
                pe_ratio=round(price / eps, 2),
                pb_ratio=round(price / bvps, 2) if bvps > 0 else 0.0,
                peg_ratio=0.0,
                forward_pe=0.0,
                estimated_fair_value=round_price(estimated_fv),
                discount_pct=_discount_pct(estimated_fv, price),
                is_reit=is_reit_from_edge(symbol) is True,
            )

    logger.warning("No valuation data for %s from DragonFi or PSE EDGE", symbol)
    return FairValueEstimate(symbol=symbol, is_reit=is_reit)
