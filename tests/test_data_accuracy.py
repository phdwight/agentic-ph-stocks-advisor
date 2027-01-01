"""Accuracy of the figures handed to the agents.

Each test pins a case in which a data service used to present a missing,
rounded-away or mis-scaled number as if it were real.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from ph_stocks_advisor.agents.specialists import (
    DividendAgent,
    EmptyAgentDataError,
    ValuationAgent,
    _is_empty_controversy,
    _is_empty_sentiment,
)
from ph_stocks_advisor.data.analysis.candlestick import analyse_candlesticks
from ph_stocks_advisor.data.clients import dragonfi, pse_edge
from ph_stocks_advisor.data.clients.pse_edge_company_dividends import _common_share_rows
from ph_stocks_advisor.data.models import (
    BSPKeyRateItem,
    BSPKeyRates,
    DividendAnnouncement,
    FairValueEstimate,
    SuspensionInfo,
    TrendDirection,
)
from ph_stocks_advisor.data.services import controversy, dividend, movement, sentiment, valuation
from ph_stocks_advisor.data.services.price import detect_price_catalysts

OPEN = SuspensionInfo(symbol="X", trading_status="Open", is_suspended=False)


# -- Dividends ---------------------------------------------------------------


@pytest.mark.parametrize(("percent", "decimal"), [(0.8, 0.008), (1.0, 0.01), (5.54, 0.0554)])
def test_dividend_yield_is_always_read_as_a_percentage(percent, decimal):
    """A 0.8% yield must not become 80%."""
    profile = {"dividendYield": percent, "price": 100.0}
    with (
        patch.object(dividend, "fetch_stock_profile", return_value=profile),
        patch.object(dividend, "fetch_annual_income_trends", return_value={}),
        patch.object(dividend, "fetch_annual_cashflow_trends", return_value={}),
        patch.object(dividend, "fetch_company_dividend_announcements", return_value=[]),
        patch.object(dividend, "fetch_recent_dividend_declarations", return_value=[]),
    ):
        info = dividend.fetch_dividend_info("X")
    assert info.dividend_yield == pytest.approx(decimal)
    assert info.dividend_rate == pytest.approx(100 * decimal)


def _row(security_type: str) -> DividendAnnouncement:
    return DividendAnnouncement(
        security_type=security_type, dividend_type="Cash", dividend_rate="1", ex_date="x", payment_date="y"
    )


def test_preferred_dividends_do_not_hide_common_ones():
    rows = [_row("PREFERRED A"), _row("PREFERRED B"), _row("COMMON")]
    assert [r.security_type for r in _common_share_rows(rows)] == ["COMMON"]


def test_preferred_dividends_are_never_presented_as_the_common_ones():
    assert _common_share_rows([_row("PREFERRED A"), _row("PREFERRED B")]) == []
    assert len(_common_share_rows([_row("CLASS A"), _row("PREFERRED A")])) == 1


def test_unreported_previous_year_is_left_out_of_the_trend():
    assert dividend._two_year_trend("2024", 0.0, "2025", 5.0) == {"2025": 5.0}
    assert dividend._two_year_trend("2024", 4.0, "2025", 5.0) == {"2024": 4.0, "2025": 5.0}


# -- Sub-peso prices ---------------------------------------------------------


def test_sub_peso_fair_value_survives_rounding():
    """At ₱0.0046 an EPS rounded to centavos is zero, and so is the estimate."""
    ratios = {"annualValuation": {"priceToEarnings": {"Current": 10}, "priceToBook": {"Current": 1}}}
    with (
        patch.object(valuation, "fetch_stock_profile", return_value={"price": 0.0046}),
        patch.object(valuation, "fetch_security_valuation", return_value=ratios),
    ):
        fair = valuation.fetch_fair_value("X")
    assert fair.estimated_fair_value == pytest.approx(0.0069, abs=1e-4)
    assert fair.book_value == pytest.approx(0.0046)
    assert fair.discount_pct == pytest.approx(33.33, abs=0.01)


def _history(closes: list[float], opens: list[float] | None = None) -> pd.DataFrame:
    index = pd.bdate_range("2026-01-05", periods=len(closes))
    opens = opens or closes
    return pd.DataFrame({"Open": opens, "High": closes, "Low": closes, "Close": closes, "Volume": 1.0}, index=index)


def test_sub_peso_movement_keeps_four_decimals():
    with (
        patch.object(movement, "fetch_pse_edge_ohlcv", return_value=_history([0.0042, 0.0046])),
        patch.object(movement, "fetch_stock_profile", return_value={}),
        patch.object(movement, "fetch_tradingview_snapshot", return_value={}),
        patch.object(movement, "_fetch_suspension", return_value=OPEN),
    ):
        moved = movement.fetch_price_movement("X")
    assert moved.monthly_prices == [0.0042, 0.0046]
    assert (moved.min_price, moved.max_price) == (0.0042, 0.0046)


# -- Candlesticks ------------------------------------------------------------


def test_flat_candles_are_not_buying_pressure():
    assert analyse_candlesticks(_history([5.0] * 6)).buying_pressure_periods == []


# -- Movement fallback -------------------------------------------------------


def _fallback(profile: dict, tv: dict, suspension: SuspensionInfo = OPEN):
    with (
        patch.object(movement, "fetch_pse_edge_ohlcv", return_value=pd.DataFrame()),
        patch.object(movement, "fetch_stock_profile", return_value=profile),
        patch.object(movement, "fetch_tradingview_snapshot", return_value=tv),
        patch.object(movement, "_fetch_suspension", return_value=suspension),
        patch.object(movement, "get_today", return_value=date(2026, 7, 1)),
    ):
        return movement.fetch_price_movement("X")


def test_52_week_low_is_not_passed_off_as_last_years_price():
    moved = _fallback({"price": 15, "weekLow52": 10, "weekHigh52": 20}, {})
    assert moved.trend is TrendDirection.SIDEWAYS
    assert (moved.year_change_pct, moved.max_drawdown_pct, moved.year_start_price) == (0.0, 0.0, 0.0)
    assert any("1-year change unavailable" in c for c in moved.price_catalysts)


def test_tradingview_performance_is_used_without_a_dragonfi_profile():
    moved = _fallback({}, {"perf_year": -20.0, "volatility_monthly": 3.0})
    assert moved.year_change_pct == -20.0
    assert moved.trend is TrendDirection.DOWNTREND


def test_uncomputed_drawdown_is_flagged_even_when_the_year_change_is_known():
    """The stock halved from its high; "0% drawdown" without a caveat would be false."""
    moved = _fallback({"price": 10, "weekHigh52": 20, "weekLow52": 10}, {"perf_year": -20.0})
    assert moved.max_drawdown_pct == 0.0
    assert any("not computed" in c for c in moved.price_catalysts)


def test_tradingview_prices_fill_in_for_a_missing_profile():
    moved = _fallback({}, {"perf_year": -20.0, "close": 8, "week_high_52": 12, "week_low_52": 7})
    assert (moved.year_end_price, moved.max_price, moved.min_price) == (8, 12, 7)
    assert moved.year_start_price == pytest.approx(10)


@pytest.mark.parametrize(
    ("since", "claims_no_trades"),
    [("Jan 5, 2024", True), ("Jun 1, 2026", False), ("", False)],
)
def test_no_trades_is_only_claimed_for_a_year_long_suspension(since, claims_no_trades):
    suspended = SuspensionInfo(symbol="X", trading_status="Suspended", is_suspended=True, execution_date=since)
    moved = _fallback({"price": 2.0}, {}, suspended)
    assert ("no trades executed over the past year" in moved.price_catalysts[0]) is claims_no_trades
    assert (len(moved.monthly_prices) == 252) is claims_no_trades


# -- Missing data must be visible --------------------------------------------


def test_missing_history_is_reported_as_a_risk_check_gap():
    with (
        patch.object(controversy, "_fetch_history", return_value=pd.DataFrame()),
        patch.object(controversy, "_fetch_suspension", return_value=OPEN),
        patch.object(controversy, "fetch_stock_news", return_value=[]),
    ):
        info = controversy.fetch_controversy_info("X")
    assert any("Price history unavailable" in r for r in info.risk_factors)


def test_valuation_without_any_figure_is_a_data_gap():
    with (
        patch("ph_stocks_advisor.agents.specialists.fetch_fair_value", return_value=FairValueEstimate(symbol="X")),
        pytest.raises(EmptyAgentDataError),
    ):
        ValuationAgent(MagicMock()).fetch("X")


def test_new_high_is_not_described_as_a_negative_distance():
    notes = detect_price_catalysts({"price": 21.0, "weekHigh52": 20.0, "weekLow52": 10.0})
    assert any("at or above its 52-week high" in n for n in notes)
    assert not any("-5.0%" in n for n in notes)


# -- PSE EDGE rows -----------------------------------------------------------


def test_one_bad_chart_row_does_not_drop_the_year():
    good = {"CHART_DATE": "Jan 05, 2026 00:00:00", "OPEN": 1, "HIGH": 2, "LOW": 1, "CLOSE": 2, "VALUE": 9}
    rows = [
        {**good, "CLOSE": None},  # same day, unusable: must not shadow the good row
        good,
        {**good, "CHART_DATE": "Jan 06, 2026 00:00:00", "CLOSE": "n/a"},
        {**good, "CHART_DATE": "Jan 07, 2026 00:00:00", "CLOSE": float("nan")},
        {**good, "CHART_DATE": None},
        {**good, "CHART_DATE": "Jan 08, 2026 00:00:00", "OPEN": None, "CLOSE": 3},
    ]
    response = MagicMock(status_code=200)
    response.json.return_value = {"chartData": rows}
    with (
        patch.object(pse_edge, "_resolve_ids", return_value=("1", "2")),
        patch.object(pse_edge.requests, "post", return_value=response),
    ):
        hist = pse_edge.fetch_pse_edge_ohlcv("X")
    assert hist["Close"].tolist() == [2.0, 3.0]
    assert hist["Open"].tolist() == [1.0, 3.0]


def test_missing_high_or_low_never_leaves_the_candle_body_outside_the_range():
    row = {"CHART_DATE": "Jan 05, 2026 00:00:00", "OPEN": 10, "HIGH": None, "LOW": 7.9, "CLOSE": 8}
    parsed = pse_edge._parse_chart_row(row)
    assert parsed is not None
    assert parsed["High"] == 10
    up = pse_edge._parse_chart_row({**row, "OPEN": 8, "HIGH": 10.1, "LOW": None, "CLOSE": 10})
    assert up is not None
    assert up["Low"] == 8


# -- Listing status ----------------------------------------------------------


@pytest.mark.parametrize("status", [403, 408, 429, 515])
def test_failed_profile_probe_is_not_a_definitive_rejection(monkeypatch, status):
    """The cached list never holds preferred shares, so an outage of the probe proves nothing."""
    monkeypatch.setattr(dragonfi, "_STOCK_CODES_CACHE", frozenset({"TEL"}))
    with (
        patch.object(dragonfi.requests, "get", return_value=MagicMock(status_code=status)),
        patch.object(pse_edge, "symbol_exists", return_value=False),
        pytest.raises(dragonfi.SymbolValidationUnavailableError),
    ):
        dragonfi.validate_pse_symbol("GTPPB")


# -- Sentiment ---------------------------------------------------------------


def test_fx_rate_carries_its_own_date():
    rates = BSPKeyRates(
        usd_php_rate=58.1,
        as_of_date="1 Jan 2026",
        rates=[BSPKeyRateItem(title="US$ 1.00", value="58.1", published_date="30 Jun 2026")],
    )
    with (
        patch.object(sentiment, "_fetch_profile_context", return_value=("", False)),
        patch.object(sentiment, "_fetch_global_events_news", return_value=""),
        patch.object(sentiment, "_fetch_official_bsp_rates", return_value=rates),
        patch.object(sentiment, "_fetch_bsp_rate", return_value=""),
    ):
        info = sentiment.fetch_sentiment_info("X")
    assert "30 Jun 2026" in info.peso_usd_rate
    assert "1 Jan 2026" not in info.peso_usd_rate


# -- Outages must not look like answers ---------------------------------------


def test_unreachable_source_is_flagged_so_no_dividends_is_not_claimed():
    with (
        patch.object(dividend, "fetch_stock_profile", return_value={}),
        patch.object(dividend, "fetch_company_dividend_announcements", return_value=[]),
        patch("ph_stocks_advisor.data.clients.pse_edge.fetch_annual_financials", return_value=None),
        patch("ph_stocks_advisor.data.clients.pse_edge.is_reit_from_edge", return_value=None),
    ):
        down = dividend.fetch_dividend_info("X")
    assert DividendAgent(MagicMock())._empty_means_outage(down) is True
    with patch.object(dividend, "fetch_stock_profile", return_value={"price": 10.0, "dividendYield": 0}):
        pays_none = dividend.fetch_dividend_info("X")
    assert DividendAgent(MagicMock())._empty_means_outage(pays_none) is False


def test_controversy_with_nothing_checked_is_a_gap_not_a_clean_record():
    with (
        patch.object(controversy, "fetch_pse_edge_ohlcv", return_value=pd.DataFrame()),
        patch.object(controversy, "_fetch_suspension", return_value=OPEN),
        patch.object(controversy, "fetch_stock_news", return_value=[]),
    ):
        nothing = controversy.fetch_controversy_info("X")
    assert _is_empty_controversy(nothing)
    with (
        patch.object(controversy, "fetch_pse_edge_ohlcv", return_value=pd.DataFrame()),
        patch.object(controversy, "_fetch_suspension", return_value=OPEN),
        patch.object(controversy, "fetch_stock_news", return_value=[{"title": "Probe opened"}]),
    ):
        news_only = controversy.fetch_controversy_info("X")
    assert not _is_empty_controversy(news_only)


def test_sentiment_without_any_source_is_a_gap():
    with (
        patch.object(sentiment, "_fetch_profile_context", return_value=("Property", True)),
        patch.object(sentiment, "_fetch_global_events_news", return_value=""),
        patch.object(sentiment, "_fetch_official_bsp_rates", return_value=BSPKeyRates()),
        patch.object(sentiment, "_fetch_bsp_rate", return_value=""),
    ):
        info = sentiment.fetch_sentiment_info("X")
    assert _is_empty_sentiment(info)
    assert not _is_empty_sentiment(info.model_copy(update={"bsp_rate": "Target RRP Rate: 4.50%"}))


# -- Drawdown -----------------------------------------------------------------


def test_drawdown_is_described_by_its_own_peak_and_trough():
    """In an uptrend with a pullback the year's low comes before the high."""
    with (
        patch.object(movement, "fetch_pse_edge_ohlcv", return_value=_history([10, 12, 16, 20, 17, 18])),
        patch.object(movement, "fetch_stock_profile", return_value={}),
        patch.object(movement, "fetch_tradingview_snapshot", return_value={}),
        patch.object(movement, "_fetch_suspension", return_value=OPEN),
    ):
        moved = movement.fetch_price_movement("X")
    assert moved.max_drawdown_pct == -15.0
    assert (moved.drawdown_peak_price, moved.drawdown_trough_price) == (20, 17)
    assert (moved.drawdown_peak_date, moved.drawdown_trough_date) == ("2026-01-08", "2026-01-09")
    assert (moved.max_price, moved.min_price) == (20, 10)


# -- Stock dividends ----------------------------------------------------------


def test_stock_dividend_is_not_presented_as_cash():
    stock = DividendAnnouncement(dividend_type="Stock", dividend_rate="25%", ex_date="Dec 10, 2026", payment_date="y")
    cash = DividendAnnouncement(dividend_type="Cash", dividend_rate="Php0.62", ex_date="Nov 3, 2026", payment_date="y")
    with (
        patch.object(dividend, "fetch_stock_profile", return_value={"dividendYield": 5.0, "price": 10.0}),
        patch.object(dividend, "fetch_annual_income_trends", return_value={}),
        patch.object(dividend, "fetch_annual_cashflow_trends", return_value={}),
        patch.object(dividend, "fetch_company_dividend_announcements", return_value=[stock, cash]),
    ):
        info = dividend.fetch_dividend_info("X")
    assert info.ex_dividend_date == "Nov 3, 2026"
    assert "25%/share (Stock dividend" in info.recent_declared_dividends
    assert "Php0.62/share, ex-date" in info.recent_declared_dividends


# -- Valuation inputs ----------------------------------------------------------


def test_reit_valuation_receives_the_dividend_it_is_told_to_use():
    ratios = {"annualValuation": {"priceToEarnings": {"Current": 10}, "priceToBook": {"Current": 1}}}
    with (
        patch.object(valuation, "fetch_stock_profile", return_value={"price": 40.0, "dividendYield": 5.5}),
        patch.object(valuation, "fetch_security_valuation", return_value=ratios),
    ):
        fair = valuation.fetch_fair_value("X")
    assert fair.dividend_yield == pytest.approx(0.055)
    assert fair.annual_dividend_per_share == pytest.approx(2.2)
