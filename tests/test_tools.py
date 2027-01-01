"""
Tests for market data tool functions.

These tests mock DragonFi, PSE EDGE, TradingView and Tavily to avoid network calls.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from ph_stocks_advisor.data.models import SuspensionInfo, TrendDirection
from ph_stocks_advisor.data.tools import (
    SymbolNotFoundError,
    fetch_controversy_info,
    fetch_dividend_info,
    fetch_fair_value,
    fetch_price_movement,
    fetch_stock_price,
    validate_symbol,
)

# Fixed end-date for bdate_range — must be a weekday so pandas 3.x
# doesn't silently drop a non-business-day endpoint.
_BDATE_END = pd.Timestamp("2026-02-27")  # Friday


def _sample_history(start_price: float = 100.0, periods: int = 252) -> pd.DataFrame:
    """Generate a simple upward-trending price history."""
    dates = pd.bdate_range(end=_BDATE_END, periods=periods)
    prices = np.linspace(start_price, start_price * 1.15, periods)
    rng = np.random.default_rng(42)
    noise = rng.normal(0, 1, periods)
    prices = prices + noise
    return pd.DataFrame(
        {"Close": prices, "Open": prices, "High": prices + 1, "Low": prices - 1, "Volume": 1000},
        index=dates,
    )


# ---------------------------------------------------------------------------
# DragonFi mock data
# ---------------------------------------------------------------------------

_DRAGONFI_PROFILE = {
    "stockCode": "TEL",
    "companyName": "PLDT INC.",
    "price": 1250.0,
    "prevDayClosePrice": 1245.0,
    "weekHigh52": 1400.0,
    "weekLow52": 1100.0,
    "dividendYield": 6.0,
    "sharesOutstanding": 216_100_000,
}

_DRAGONFI_VALUATION = {
    "annualValuation": {
        "priceToEarnings": {"Current": 12.5},
        "priceToBook": {"Current": 1.56},
    }
}


# ---------------------------------------------------------------------------
# Stock price
# ---------------------------------------------------------------------------


class TestFetchStockPrice:
    @patch("ph_stocks_advisor.data.services.price._fetch_trading_status", return_value=("Open", False))
    @patch("ph_stocks_advisor.data.services.price.fetch_stock_profile")
    def test_returns_from_dragonfi(self, mock_profile, _status):
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        result = fetch_stock_price("TEL")
        assert result.symbol == "TEL"
        assert result.current_price == 1250.0
        assert result.fifty_two_week_high == 1400.0
        assert result.fifty_two_week_low == 1100.0
        assert result.trading_status == "Open"
        assert result.is_suspended is False

    @patch("ph_stocks_advisor.data.services.price._fetch_trading_status", return_value=("Suspended", True))
    @patch("ph_stocks_advisor.data.services.price.fetch_stock_profile")
    def test_suspended_stock_flags_status_and_catalyst(self, mock_profile, _status):
        mock_profile.return_value = {
            "stockCode": "VREIT",
            "price": 1.31,
            "prevDayClosePrice": 1.31,
            "weekHigh52": 1.75,
            "weekLow52": 1.29,
        }
        result = fetch_stock_price("VREIT")
        assert result.symbol == "VREIT"
        assert result.trading_status == "Suspended"
        assert result.is_suspended is True
        assert any("TRADING SUSPENDED" in c for c in result.price_catalysts)

    @patch("ph_stocks_advisor.data.clients.pse_edge.fetch_stock_snapshot", return_value=None)
    @patch("ph_stocks_advisor.data.services.price.fetch_stock_profile")
    def test_empty_dragonfi_returns_minimal(self, mock_profile, _mock_edge):
        """Both DragonFi AND the PSE EDGE fallback empty -> minimal object
        (the price agent then degrades to a data gap)."""
        mock_profile.return_value = {}
        result = fetch_stock_price("JFC")
        assert result.current_price == 0.0
        assert result.symbol == "JFC"


# ---------------------------------------------------------------------------
# Dividend info
# ---------------------------------------------------------------------------


class TestFetchDividendInfo:
    @patch("ph_stocks_advisor.data.services.dividend.fetch_company_dividend_announcements", return_value=[])
    @patch("ph_stocks_advisor.data.services.dividend.fetch_recent_dividend_declarations", return_value=[])
    @patch("ph_stocks_advisor.data.services.dividend.fetch_annual_cashflow_trends")
    @patch("ph_stocks_advisor.data.services.dividend.fetch_annual_income_trends")
    @patch("ph_stocks_advisor.data.services.dividend.fetch_stock_profile")
    def test_returns_from_dragonfi(self, mock_profile, mock_income, mock_cf, _decl, _ann):
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        mock_income.return_value = {
            "revenue": {"2022": 5.11e9, "2023": 7.27e9, "2024": 10.26e9},
            "net_income": {"2022": 2.89e9, "2023": 5.03e9, "2024": 7.32e9},
        }
        mock_cf.return_value = {
            "fcf": {"2022": 3.83e9, "2023": 6.44e9, "2024": 5.95e9},
        }
        result = fetch_dividend_info("TEL")
        assert result.dividend_yield == pytest.approx(0.06, abs=0.001)
        # dividend_rate should be yield * price = 0.06 * 1250 = 75
        assert result.dividend_rate == pytest.approx(75.0, abs=0.1)
        assert result.annual_dividend_per_share == pytest.approx(75.0, abs=0.1)
        # payout ratio: (75 * 216_100_000) / 7.32e9 ≈ 2.21
        assert result.payout_ratio > 0
        assert result.net_income_trend["2024"] == 7.32e9
        assert result.revenue_trend["2024"] == 10.26e9
        assert result.free_cash_flow_trend["2024"] == 5.95e9
        assert "Net income grew" in result.dividend_sustainability_note

    @patch("ph_stocks_advisor.data.services.dividend.fetch_company_dividend_announcements", return_value=[])
    @patch("ph_stocks_advisor.data.services.dividend.fetch_recent_dividend_declarations", return_value=[])
    @patch("ph_stocks_advisor.data.services.dividend.fetch_annual_cashflow_trends")
    @patch("ph_stocks_advisor.data.services.dividend.fetch_annual_income_trends")
    @patch("ph_stocks_advisor.data.services.dividend.fetch_stock_profile")
    def test_tavily_no_longer_called_in_service(self, mock_profile, mock_income, mock_cf, _decl, _ann):
        """Tavily is now invoked by the LLM via tool calling, not the service."""
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        mock_income.return_value = {"net_income": {"2024": 7e9}, "revenue": {}}
        mock_cf.return_value = {"fcf": {}}
        result = fetch_dividend_info("TEL")
        # recent_dividend_news defaults to empty since Tavily is not called here.
        assert result.recent_dividend_news == ""

    @patch("ph_stocks_advisor.data.services.dividend.fetch_company_dividend_announcements", return_value=[])
    @patch("ph_stocks_advisor.data.services.dividend.fetch_recent_dividend_declarations", return_value=[])
    @patch("ph_stocks_advisor.data.services.dividend.fetch_annual_cashflow_trends")
    @patch("ph_stocks_advisor.data.services.dividend.fetch_annual_income_trends")
    @patch("ph_stocks_advisor.data.services.dividend.fetch_stock_profile")
    def test_reit_flag_detected(self, mock_profile, mock_income, mock_cf, _decl, _ann):
        reit_profile = _DRAGONFI_PROFILE.copy()
        reit_profile["isREIT"] = True
        mock_profile.return_value = reit_profile
        mock_income.return_value = {"net_income": {"2024": 7e9}, "revenue": {}}
        mock_cf.return_value = {"fcf": {}}
        result = fetch_dividend_info("TEL")
        assert result.is_reit is True
        assert "REIT" in result.dividend_sustainability_note

    @patch("ph_stocks_advisor.data.services.dividend.fetch_stock_profile")
    def test_empty_dragonfi_returns_minimal(self, mock_profile):
        mock_profile.return_value = {"dividendYield": 0}
        result = fetch_dividend_info("TEL")
        assert result.dividend_rate == 0.0
        assert result.symbol == "TEL"


# ---------------------------------------------------------------------------
# Price movement
# ---------------------------------------------------------------------------


class TestFetchPriceMovement:
    @patch(
        "ph_stocks_advisor.data.services.movement._fetch_suspension",
        return_value=SuspensionInfo(symbol="AREIT", trading_status="Open", is_suspended=False),
    )
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv", return_value=pd.DataFrame())
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    def test_empty_history_uses_dragonfi(self, mock_profile, _tv, _pse, _susp):
        mock_profile.return_value = {
            "price": 43.0,
            "weekHigh52": 45.5,
            "weekLow52": 38.0,
        }
        result = fetch_price_movement("AREIT")
        assert result.symbol == "AREIT"
        assert result.max_price == 45.5
        assert result.min_price == 38.0
        assert result.year_end_price == 43.0

    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv", return_value=pd.DataFrame())
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    def test_empty_everything(self, mock_profile, _tv, _pse):
        mock_profile.return_value = {}
        result = fetch_price_movement("XYZ")
        assert result.year_start_price == 0.0
        assert result.trend == TrendDirection.SIDEWAYS

    @patch(
        "ph_stocks_advisor.data.services.movement._fetch_suspension",
        return_value=SuspensionInfo(symbol="AREIT", trading_status="Open", is_suspended=False),
    )
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv", return_value=pd.DataFrame())
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    def test_catalysts_passed_to_movement(self, mock_profile, _tv, _pse, _susp):
        mock_profile.return_value = {
            "price": 43.5,
            "prevDayClosePrice": 43.05,
            "weekHigh52": 45.5,
            "weekLow52": 38.0,
            "dividendYield": 5.54,
            "isREIT": True,
        }
        result = fetch_price_movement("AREIT")
        assert len(result.price_catalysts) > 0
        assert any("dividend" in c.lower() for c in result.price_catalysts)

    @patch(
        "ph_stocks_advisor.data.services.movement._fetch_suspension",
        return_value=SuspensionInfo(symbol="DMC", trading_status="Open", is_suspended=False),
    )
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv")
    def test_max_drawdown_detected(self, mock_pse, mock_profile, _tv, _susp):
        """Simulate a stock that rises then crashes mid-year and partly recovers."""
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        dates = pd.bdate_range(end=_BDATE_END, periods=200)
        prices = np.concatenate(
            [
                np.linspace(10.0, 14.0, 80),  # rally to 14
                np.linspace(14.0, 8.0, 40),  # crash to 8 (~43% drawdown)
                np.linspace(8.0, 10.5, 80),  # partial recovery
            ]
        )
        hist = pd.DataFrame({"Close": prices}, index=dates)
        mock_pse.return_value = hist
        result = fetch_price_movement("DMC")
        # Drawdown should be roughly -43% (8 from peak 14)
        assert result.max_drawdown_pct < -30
        assert result.web_news == ""

    @patch(
        "ph_stocks_advisor.data.services.movement._fetch_suspension",
        return_value=SuspensionInfo(symbol="DMC", trading_status="Open", is_suspended=False),
    )
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv", return_value=pd.DataFrame())
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot")
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    def test_tradingview_perf_used_in_fallback(self, mock_profile, mock_tv, _pse, _susp):
        """When PSE EDGE is empty, TradingView's 1-year perf should be used."""
        mock_profile.return_value = {
            "price": 9.88,
            "weekHigh52": 11.86,
            "weekLow52": 8.07,
        }
        mock_tv.return_value = {
            "perf_year": -13.94,
            "perf_1m": -9.52,
            "perf_week": 13.69,
            "volatility_monthly": 3.67,
        }
        result = fetch_price_movement("DMC")
        # Should use TV's -13.94% not DragonFi's misleading +22%
        assert result.year_change_pct == pytest.approx(-13.94, abs=0.1)
        assert result.trend == TrendDirection.DOWNTREND
        assert result.volatility == pytest.approx(3.67, abs=0.01)
        assert "1-year: -13.9%" in result.performance_summary
        assert "1-week: +13.7%" in result.performance_summary

    @patch(
        "ph_stocks_advisor.data.services.movement._fetch_suspension",
        return_value=SuspensionInfo(symbol="DMC", trading_status="Open", is_suspended=False),
    )
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv")
    def test_pse_edge_ohlcv_used_as_primary(self, mock_pse, mock_profile, _tv, _susp):
        """PSE EDGE OHLCV should be used as the primary data source."""
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        dates = pd.bdate_range(end=_BDATE_END, periods=100)
        prices = np.linspace(10.0, 12.0, 100)
        hist = pd.DataFrame(
            {
                "Open": prices - 0.1,
                "High": prices + 0.2,
                "Low": prices - 0.2,
                "Close": prices,
                "Volume": [1_000_000] * 100,
            },
            index=dates,
        )
        mock_pse.return_value = hist
        result = fetch_price_movement("DMC")
        assert result.trend == TrendDirection.UPTREND
        assert result.year_change_pct > 15
        assert result.candlestick_patterns  # candlestick analysis activated

    @patch(
        "ph_stocks_advisor.data.services.movement._fetch_suspension",
        return_value=SuspensionInfo(symbol="DMC", trading_status="Open", is_suspended=False),
    )
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv")
    def test_trend_series_uses_daily_points(self, mock_pse, mock_profile, _tv, _susp):
        """The trend series carries one point per trading day, not monthly means."""
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        dates = pd.bdate_range(end=_BDATE_END, periods=252)
        prices = np.linspace(10.0, 12.0, 252)
        hist = pd.DataFrame({"Close": prices}, index=dates)
        mock_pse.return_value = hist
        result = fetch_price_movement("DMC")
        # One point per input row — far more than the ~12 monthly means before.
        assert len(result.monthly_prices) == 252
        assert result.monthly_prices[0] == pytest.approx(10.0, abs=0.01)
        assert result.monthly_prices[-1] == pytest.approx(12.0, abs=0.01)

    @patch(
        "ph_stocks_advisor.data.services.movement._fetch_suspension",
        return_value=SuspensionInfo(symbol="DMC", trading_status="Open", is_suspended=False),
    )
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv")
    def test_trend_series_capped_at_365_points(self, mock_pse, mock_profile, _tv, _susp):
        """A history longer than a year keeps only the last 365 daily points."""
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        dates = pd.bdate_range(end=_BDATE_END, periods=500)
        prices = np.linspace(10.0, 20.0, 500)
        hist = pd.DataFrame({"Close": prices}, index=dates)
        mock_pse.return_value = hist
        result = fetch_price_movement("DMC")
        assert len(result.monthly_prices) == 365
        assert result.monthly_prices[-1] == pytest.approx(20.0, abs=0.01)

    @patch("ph_stocks_advisor.data.services.movement.get_today")
    @patch("ph_stocks_advisor.data.services.movement._fetch_suspension")
    @patch("ph_stocks_advisor.data.services.movement.fetch_tradingview_snapshot", return_value={})
    @patch("ph_stocks_advisor.data.services.movement.fetch_stock_profile")
    @patch("ph_stocks_advisor.data.services.movement.fetch_pse_edge_ohlcv")
    def test_suspended_stock_pads_none_for_suspended_trading_days(
        self, mock_pse, mock_profile, _tv, mock_susp, mock_today
    ):
        """A suspended stock pads ``None`` for business days after the last traded date."""
        from datetime import date

        mock_today.return_value = date(2026, 6, 15)
        mock_profile.return_value = _DRAGONFI_PROFILE.copy()
        mock_susp.return_value = SuspensionInfo(
            symbol="VREIT",
            trading_status="Suspended",
            is_suspended=True,
            execution_date="Jun 2, 2026",
        )
        # Traded through Jun 1, 2026 (10 business days)
        dates = pd.bdate_range(end=pd.Timestamp("2026-06-01"), periods=10)
        prices = np.linspace(1.35, 1.31, 10)
        mock_pse.return_value = pd.DataFrame({"Close": prices}, index=dates)

        result = fetch_price_movement("VREIT")
        # 10 traded days + 10 suspended business days (Jun 2 .. Jun 15, 2026) = 20 points
        assert len(result.monthly_prices) == 20
        assert all(p is not None for p in result.monthly_prices[:10])
        assert all(p is None for p in result.monthly_prices[10:])
        assert any("TRADING SUSPENDED" in c for c in result.price_catalysts)


class TestFetchFairValue:
    @patch("ph_stocks_advisor.data.services.valuation.fetch_security_valuation")
    @patch("ph_stocks_advisor.data.services.valuation.fetch_stock_profile")
    def test_graham_number_from_dragonfi(self, mock_profile, mock_valuation):
        mock_profile.return_value = {"price": 100.0}
        mock_valuation.return_value = {
            "annualValuation": {
                "priceToEarnings": {"Current": 10.0},
                "priceToBook": {"Current": 2.0},
            }
        }
        result = fetch_fair_value("BDO")
        assert result.estimated_fair_value > 0
        assert result.current_price == 100.0
        assert result.pe_ratio == 10.0
        assert result.pb_ratio == 2.0

    @patch("ph_stocks_advisor.data.clients.pse_edge.fetch_annual_financials", return_value=None)
    @patch("ph_stocks_advisor.data.clients.pse_edge.fetch_stock_snapshot", return_value=None)
    @patch("ph_stocks_advisor.data.services.valuation.fetch_security_valuation")
    @patch("ph_stocks_advisor.data.services.valuation.fetch_stock_profile")
    def test_empty_dragonfi_returns_minimal(self, mock_profile, mock_valuation, _snap, _fin):
        mock_profile.return_value = {"price": 0}
        mock_valuation.return_value = {}
        result = fetch_fair_value("ACEN")
        assert result.current_price == 0.0
        assert result.symbol == "ACEN"


# ---------------------------------------------------------------------------
# Controversy / risk
# ---------------------------------------------------------------------------


class TestFetchControversyInfo:
    @patch("ph_stocks_advisor.data.services.controversy._fetch_suspension")
    @patch("ph_stocks_advisor.data.services.controversy.fetch_stock_news")
    @patch("ph_stocks_advisor.data.services.controversy._fetch_history")
    def test_no_spikes_on_calm_data(self, mock_hist, mock_news, mock_susp):
        from ph_stocks_advisor.data.models import SuspensionInfo

        mock_susp.return_value = SuspensionInfo(symbol="SM")
        dates = pd.bdate_range(end=_BDATE_END, periods=100)
        prices = np.linspace(100, 105, 100)
        hist = pd.DataFrame({"Close": prices}, index=dates)
        mock_hist.return_value = hist
        mock_news.return_value = []
        result = fetch_controversy_info("SM")
        assert len(result.sudden_spikes) == 0
        assert result.is_suspended is False

    @patch("ph_stocks_advisor.data.services.controversy._fetch_suspension")
    @patch("ph_stocks_advisor.data.services.controversy.fetch_stock_news")
    @patch("ph_stocks_advisor.data.services.controversy._fetch_history")
    def test_detects_spike(self, mock_hist, mock_news, mock_susp):
        from ph_stocks_advisor.data.models import SuspensionInfo

        mock_susp.return_value = SuspensionInfo(symbol="ALI")
        dates = pd.bdate_range(end=_BDATE_END, periods=100)
        prices = np.full(100, 100.0)
        prices[50] = 115.0  # 15% jump
        hist = pd.DataFrame({"Close": prices}, index=dates)
        mock_hist.return_value = hist
        mock_news.return_value = []
        result = fetch_controversy_info("ALI")
        assert len(result.sudden_spikes) > 0

    @patch("ph_stocks_advisor.data.services.controversy._fetch_suspension")
    @patch("ph_stocks_advisor.data.services.controversy.fetch_stock_news")
    @patch("ph_stocks_advisor.data.services.controversy._fetch_history")
    def test_news_from_dragonfi(self, mock_hist, mock_news, mock_susp):
        from ph_stocks_advisor.data.models import SuspensionInfo

        mock_susp.return_value = SuspensionInfo(symbol="AREIT")
        mock_hist.return_value = pd.DataFrame()
        mock_news.return_value = [
            {"title": "AREIT posts strong earnings", "source": "Manila Times"},
            {"title": "REIT sector outlook positive", "source": "Philstar"},
        ]
        result = fetch_controversy_info("AREIT")
        assert "AREIT posts strong earnings" in result.recent_news_summary
        assert "Manila Times" in result.recent_news_summary

    @patch("ph_stocks_advisor.data.services.controversy._fetch_suspension")
    @patch("ph_stocks_advisor.data.services.controversy.fetch_stock_news", return_value=[])
    @patch("ph_stocks_advisor.data.services.controversy._fetch_history")
    def test_tavily_no_longer_called_in_service(self, mock_hist, _dfnews, mock_susp):
        """After the tool-calling migration, web_news is not populated by the service."""
        from ph_stocks_advisor.data.models import SuspensionInfo

        mock_susp.return_value = SuspensionInfo(symbol="AREIT")
        mock_hist.return_value = pd.DataFrame()
        result = fetch_controversy_info("AREIT")
        assert result.web_news == ""

    @patch("ph_stocks_advisor.data.services.controversy._fetch_suspension")
    @patch("ph_stocks_advisor.data.services.controversy.fetch_stock_news", return_value=[])
    @patch("ph_stocks_advisor.data.services.controversy._fetch_history")
    def test_suspended_stock_populates_controversy_fields(self, mock_hist, _dfnews, mock_susp):
        from ph_stocks_advisor.data.models import SuspensionInfo

        mock_hist.return_value = pd.DataFrame()
        mock_susp.return_value = SuspensionInfo(
            symbol="VREIT",
            trading_status="Suspended",
            is_suspended=True,
            market_action="Suspension",
            execution_date="Jun 2, 2026",
            execution_time="9:00 a.m.",
            lifting_date="TBA",
            lifting_time="TBA",
            notice_number="DN00081-2026",
            reason="Non-filing of Quarterly Report (SEC Form 17-Q) for the period ended March 31, 2026.",
        )
        result = fetch_controversy_info("VREIT")
        assert result.is_suspended is True
        assert result.trading_status == "Suspended"
        assert "DN00081-2026" in result.suspension_details
        assert "SEC Form 17-Q" in result.suspension_details
        assert any("TRADING SUSPENDED" in rf for rf in result.risk_factors)
        assert "DN00081-2026" in result.recent_news_summary


# ---------------------------------------------------------------------------
# Validate symbol (now powered by DragonFi)
# ---------------------------------------------------------------------------


class TestValidateSymbol:
    @patch("ph_stocks_advisor.data.clients.dragonfi.validate_pse_symbol")
    def test_valid_symbol_returns_code(self, mock_validate):
        mock_validate.return_value = "TEL"
        result = validate_symbol("TEL")
        assert result == "TEL"

    @patch("ph_stocks_advisor.data.clients.dragonfi.validate_pse_symbol")
    def test_strips_ps_suffix(self, mock_validate):
        mock_validate.return_value = "SM"
        result = validate_symbol("SM.PS")
        assert result == "SM"

    @patch("ph_stocks_advisor.data.clients.dragonfi.validate_pse_symbol")
    def test_invalid_symbol_raises(self, mock_validate):
        mock_validate.side_effect = SymbolNotFoundError("not found")
        with pytest.raises(SymbolNotFoundError, match="not found"):
            validate_symbol("DOESNOTEXIST")


class TestValidatePseSymbolDragonFi:
    """Tests for the DragonFi-based validate_pse_symbol function."""

    @patch("ph_stocks_advisor.data.clients.dragonfi._get")
    @patch("ph_stocks_advisor.data.clients.dragonfi._fetch_all_stock_codes")
    def test_found_in_stock_list(self, mock_codes, mock_get):
        mock_codes.return_value = frozenset({"AREIT", "TEL", "SM"})
        from ph_stocks_advisor.data.clients.dragonfi import validate_pse_symbol

        result = validate_pse_symbol("AREIT")
        assert result == "AREIT"

    @patch("ph_stocks_advisor.data.clients.dragonfi._get")
    @patch("ph_stocks_advisor.data.clients.dragonfi._fetch_all_stock_codes")
    def test_fallback_to_profile(self, mock_codes, mock_get):
        mock_codes.return_value = frozenset()
        mock_get.return_value = {"stockCode": "AREIT"}
        from ph_stocks_advisor.data.clients.dragonfi import validate_pse_symbol

        result = validate_pse_symbol("AREIT")
        assert result == "AREIT"

    @patch("ph_stocks_advisor.data.clients.dragonfi._get")
    @patch("ph_stocks_advisor.data.clients.dragonfi._fetch_all_stock_codes")
    def test_not_found_raises(self, mock_codes, mock_get):
        """A definitive not-found requires the listing universe to be
        AVAILABLE — an empty universe is a transient outage instead
        (see test_symbol_validation.py)."""
        mock_codes.return_value = frozenset({"TEL", "BDO"})
        mock_get.return_value = None
        from ph_stocks_advisor.data.clients.dragonfi import validate_pse_symbol

        with (
            patch("ph_stocks_advisor.data.clients.pse_edge.symbol_exists", return_value=False),
            pytest.raises(SymbolNotFoundError, match="not listed"),
        ):
            validate_pse_symbol("DOESNOTEXIST")


# ---------------------------------------------------------------------------
# Price catalyst detection
# ---------------------------------------------------------------------------


class TestDetectPriceCatalysts:
    def test_reit_dividend_catalyst(self):
        from ph_stocks_advisor.data.services.price import detect_price_catalysts

        profile = {
            "price": 43.5,
            "prevDayClosePrice": 43.05,
            "weekHigh52": 45.5,
            "weekLow52": 38.0,
            "dividendYield": 5.54,
            "isREIT": True,
        }
        catalysts = detect_price_catalysts(profile)
        assert any("REIT" in c for c in catalysts)
        assert any("dividend" in c.lower() for c in catalysts)

    def test_high_yield_non_reit(self):
        from ph_stocks_advisor.data.services.price import detect_price_catalysts

        profile = {
            "price": 1250.0,
            "prevDayClosePrice": 1240.0,
            "weekHigh52": 1400.0,
            "weekLow52": 1100.0,
            "dividendYield": 6.0,
            "isREIT": False,
        }
        catalysts = detect_price_catalysts(profile)
        assert any("dividend" in c.lower() for c in catalysts)
        assert not any("REIT" in c for c in catalysts)

    def test_no_catalyst_for_low_yield(self):
        from ph_stocks_advisor.data.services.price import detect_price_catalysts

        profile = {
            "price": 50.0,
            "prevDayClosePrice": 49.5,
            "weekHigh52": 60.0,
            "weekLow52": 40.0,
            "dividendYield": 1.0,
            "isREIT": False,
        }
        catalysts = detect_price_catalysts(profile)
        # Low yield + not near 52-week high → no dividend catalyst
        assert not any("dividend" in c.lower() for c in catalysts)

    def test_near_52_week_high(self):
        from ph_stocks_advisor.data.services.price import detect_price_catalysts

        profile = {
            "price": 59.0,
            "prevDayClosePrice": 58.5,
            "weekHigh52": 60.0,
            "weekLow52": 40.0,
            "dividendYield": 0.5,
            "isREIT": False,
        }
        catalysts = detect_price_catalysts(profile)
        assert any("52-week high" in c for c in catalysts)

    def test_empty_profile(self):
        from ph_stocks_advisor.data.services.price import detect_price_catalysts

        assert detect_price_catalysts({}) == []
        assert detect_price_catalysts(None) == []


# ---------------------------------------------------------------------------
# DragonFi financial trend helpers
# ---------------------------------------------------------------------------


class TestExtractAnnualValues:
    @pytest.mark.parametrize(
        "data,expected",
        [
            (
                {
                    "Symbol": "AREIT",
                    "Item": "Net Income",
                    "2022_YoY": "18.93 %",
                    "2022": 2890000000.0,
                    "2023_YoY": "74.05 %",
                    "2023": 5030000000.0,
                    "2024_YoY": "45.47 %",
                    "2024": 7317064704.0,
                },
                {"2022": 2890000000.0, "2023": 5030000000.0, "2024": 7317064704.0},
            ),
            (None, {}),
            ({"2022": 100.0, "2023": None, "2024": 200.0}, {"2022": 100.0, "2024": 200.0}),
        ],
        ids=["full-data", "none-input", "skips-none-values"],
    )
    def test_extract_annual_values(self, data, expected):
        from ph_stocks_advisor.data.clients.dragonfi import _extract_annual_values

        assert _extract_annual_values(data) == expected


class TestFetchAnnualIncomeTrends:
    @patch("ph_stocks_advisor.data.clients.dragonfi.fetch_stock_financials")
    def test_returns_revenue_and_net_income(self, mock_fin):
        mock_fin.return_value = {
            "incomeStatementAnnual": {
                "revenue": {"Symbol": "X", "Item": "Revenue", "2023": 7e9, "2024": 10e9},
                "netIncome": {"Symbol": "X", "Item": "NI", "2023": 5e9, "2024": 7e9},
                "operationIncome": {"Symbol": "X", "Item": "OI", "2023": 4e9, "2024": 6e9},
            }
        }
        from ph_stocks_advisor.data.clients.dragonfi import fetch_annual_income_trends

        result = fetch_annual_income_trends("X")
        assert result["revenue"] == {"2023": 7e9, "2024": 10e9}
        assert result["net_income"] == {"2023": 5e9, "2024": 7e9}

    @patch("ph_stocks_advisor.data.clients.dragonfi.fetch_stock_financials")
    def test_returns_empty_on_no_data(self, mock_fin):
        mock_fin.return_value = {}
        from ph_stocks_advisor.data.clients.dragonfi import fetch_annual_income_trends

        result = fetch_annual_income_trends("X")
        assert result == {}


# ---------------------------------------------------------------------------
# PSE EDGE OHLCV module
# ---------------------------------------------------------------------------


class TestPseEdge:
    """Tests for pse_edge.py data fetching."""

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.get")
    def test_resolve_cmpy_id(self, mock_get):
        mock_get.return_value = MagicMock(
            status_code=200,
            json=lambda: [{"cmpyId": "188", "cmpyNm": "DMCI Holdings, Inc.", "symbol": "DMC"}],
        )
        from ph_stocks_advisor.data.clients.pse_edge import _resolve_cmpy_id

        assert _resolve_cmpy_id("DMC") == "188"

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.get")
    def test_resolve_cmpy_id_no_match(self, mock_get):
        mock_get.return_value = MagicMock(
            status_code=200,
            json=lambda: [{"cmpyId": "154", "cmpyNm": "San Miguel Corp", "symbol": "SMC"}],
        )
        from ph_stocks_advisor.data.clients.pse_edge import _resolve_cmpy_id

        assert _resolve_cmpy_id("SM") is None

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.get")
    def test_resolve_security_id(self, mock_get):
        html = """<select name="security_id" onchange="document.form1.submit();">
<option value="192" selected>DMC</option>
<option value="261" >DMCP</option>
</select>"""
        mock_get.return_value = MagicMock(status_code=200, text=html)
        from ph_stocks_advisor.data.clients.pse_edge import _resolve_security_id

        assert _resolve_security_id("188") == "192"

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.post")
    @patch("ph_stocks_advisor.data.clients.pse_edge._resolve_ids")
    def test_fetch_ohlcv_success(self, mock_ids, mock_post):
        mock_ids.return_value = ("188", "192")
        mock_post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "chartData": [
                    {
                        "OPEN": 11.48,
                        "HIGH": 11.58,
                        "LOW": 11.28,
                        "CLOSE": 11.5,
                        "VALUE": 4.867e7,
                        "CHART_DATE": "Feb 26, 2025 00:00:00",
                    },
                    {
                        "OPEN": 11.5,
                        "HIGH": 11.54,
                        "LOW": 11.38,
                        "CLOSE": 11.5,
                        "VALUE": 3.683e7,
                        "CHART_DATE": "Feb 27, 2025 00:00:00",
                    },
                ],
                "tableData": [],
            },
        )
        from ph_stocks_advisor.data.clients.pse_edge import fetch_pse_edge_ohlcv

        df = fetch_pse_edge_ohlcv("DMC")
        assert len(df) == 2
        assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert df.iloc[0]["Close"] == 11.5

    @patch("ph_stocks_advisor.data.clients.pse_edge._resolve_ids", return_value=None)
    def test_fetch_ohlcv_unresolved_returns_empty(self, _ids):
        from ph_stocks_advisor.data.clients.pse_edge import fetch_pse_edge_ohlcv

        df = fetch_pse_edge_ohlcv("ZZZ")
        assert df.empty

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.post")
    @patch("ph_stocks_advisor.data.clients.pse_edge._resolve_ids")
    def test_fetch_ohlcv_deduplicates(self, mock_ids, mock_post):
        """PSE EDGE sometimes returns duplicate rows — verify deduplication."""
        mock_ids.return_value = ("188", "192")
        row = {
            "OPEN": 11.0,
            "HIGH": 11.2,
            "LOW": 10.9,
            "CLOSE": 11.1,
            "VALUE": 1e7,
            "CHART_DATE": "Mar 24, 2025 00:00:00",
        }
        mock_post.return_value = MagicMock(
            status_code=200,
            json=lambda: {"chartData": [row, row], "tableData": []},
        )
        from ph_stocks_advisor.data.clients.pse_edge import fetch_pse_edge_ohlcv

        df = fetch_pse_edge_ohlcv("DMC")
        assert len(df) == 1

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.post")
    @patch("ph_stocks_advisor.data.clients.pse_edge._resolve_ids")
    def test_fetch_ohlcv_http_error(self, mock_ids, mock_post):
        mock_ids.return_value = ("188", "192")
        mock_post.return_value = MagicMock(status_code=500)
        from ph_stocks_advisor.data.clients.pse_edge import fetch_pse_edge_ohlcv

        df = fetch_pse_edge_ohlcv("DMC")
        assert df.empty

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.get")
    @patch("ph_stocks_advisor.data.clients.pse_edge._resolve_cmpy_id", return_value="695")
    def test_fetch_trading_status_suspended(self, _cmpy, mock_get):
        from ph_stocks_advisor.data.clients.pse_edge import fetch_trading_status

        html = "<table><tr><th>Status</th><td>Suspended</td><th>Last Traded Price</th><td></td></tr></table>"
        mock_get.return_value = MagicMock(status_code=200, text=html)
        assert fetch_trading_status("VREIT") == "Suspended"

    @patch("ph_stocks_advisor.data.clients.pse_edge_dividends._fetch_disclosure_content")
    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.get")
    @patch("ph_stocks_advisor.data.clients.pse_edge.fetch_trading_status", return_value="Suspended")
    def test_fetch_suspension_info_parses_notice_and_reason(self, _status, mock_get, mock_disc):
        from ph_stocks_advisor.data.clients.pse_edge import fetch_suspension_info

        suspensions_html = """
        <table class="list">
          <tbody>
            <tr>
              <td><a href="/companyInformation/form.do?cmpy_id=695">VREIT</a></td>
              <td>Suspension</td>
              <td class="alignC">Jun 2, 2026</td>
              <td class="alignC">9:00 a.m.</td>
              <td class="alignC">TBA</td>
              <td class="alignC">TBA</td>
              <td class="alignC">
                <a href="#viewer" onclick="openPopup('bd51905ff0bf764e64d70b69f0a3140b');return false;">DN00081-2026</a>
              </td>
            </tr>
          </tbody>
        </table>
        """
        mock_get.return_value = MagicMock(status_code=200, text=suspensions_html)
        mock_disc.return_value = """
        <html><head><style>.foo { color: red; }</style></head>
        <body>
          <h4>NOTICE</h4>
          <span>Subject</span><span>VREIT - Trading Suspension</span>
          <span>Background</span>
          <p>The Company has not yet filed its Quarterly Report (SEC Form 17-Q) for the period ended March 31, 2026.</p>
          <span>Name of Listed Company</span><span>VistaREIT, Inc.</span>
        </body></html>
        """

        info = fetch_suspension_info("VREIT")
        assert info.symbol == "VREIT"
        assert info.trading_status == "Suspended"
        assert info.is_suspended is True
        assert info.market_action == "Suspension"
        assert info.execution_date == "Jun 2, 2026"
        assert info.execution_time == "9:00 a.m."
        assert info.lifting_date == "TBA"
        assert info.notice_number == "DN00081-2026"
        assert "SEC Form 17-Q" in info.reason
        assert "DN00081-2026" in info.to_summary()

    @patch("ph_stocks_advisor.data.clients.pse_edge.requests.get")
    @patch("ph_stocks_advisor.data.clients.pse_edge.fetch_trading_status", return_value="Open")
    def test_fetch_suspension_info_open_skips_list_scrape(self, _status, mock_get):
        from ph_stocks_advisor.data.clients.pse_edge import fetch_suspension_info

        info = fetch_suspension_info("AREIT")
        assert info.is_suspended is False
        assert info.trading_status == "Open"
        mock_get.assert_not_called()


# ---------------------------------------------------------------------------
# TradingView scanner module
# ---------------------------------------------------------------------------


class TestTradingView:
    """Tests for tradingview.py data fetching."""

    @patch("ph_stocks_advisor.data.clients.tradingview.requests.post")
    def test_fetch_snapshot_success(self, mock_post):
        mock_post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "totalCount": 1,
                "data": [
                    {
                        "s": "PSE:DMC",
                        "d": [
                            9.88,
                            9.81,
                            9.93,
                            9.75,
                            2240900,
                            13.69,
                            -9.52,
                            -5.73,
                            -6.97,
                            -13.94,
                            -6.44,
                            1.85,
                            3.14,
                            3.67,
                            11.86,
                            8.07,
                        ],
                    }
                ],
            },
        )
        from ph_stocks_advisor.data.clients.tradingview import fetch_tradingview_snapshot

        result = fetch_tradingview_snapshot("DMC")
        assert result["close"] == 9.88
        assert result["perf_year"] == -13.94
        assert result["volatility_monthly"] == 3.67
        assert result["week_high_52"] == 11.86

    @patch("ph_stocks_advisor.data.clients.tradingview.requests.post")
    def test_fetch_snapshot_failure(self, mock_post):
        mock_post.return_value = MagicMock(status_code=500)
        from ph_stocks_advisor.data.clients.tradingview import fetch_tradingview_snapshot

        result = fetch_tradingview_snapshot("XYZ")
        assert result == {}

    def test_format_performance_summary(self):
        from ph_stocks_advisor.data.clients.tradingview import format_tv_performance_summary

        snap = {
            "perf_week": 13.69,
            "perf_1m": -9.52,
            "perf_3m": -5.73,
            "perf_6m": -6.97,
            "perf_year": -13.94,
            "perf_ytd": -6.44,
            "volatility_monthly": 3.67,
        }
        text = format_tv_performance_summary(snap)
        assert "1-week: +13.7%" in text
        assert "1-month: -9.5%" in text
        assert "1-year: -13.9%" in text
        assert "volatility: 3.7%" in text

    def test_format_empty_snapshot(self):
        from ph_stocks_advisor.data.clients.tradingview import format_tv_performance_summary

        assert format_tv_performance_summary({}) == ""


# ---------------------------------------------------------------------------
# Candlestick analysis module
# ---------------------------------------------------------------------------


class TestCandlestickAnalysis:
    """Tests for candlestick.py pattern detection."""

    def _make_ohlcv(self, n: int = 100, *, base: float = 10.0) -> pd.DataFrame:
        """Create a calm OHLCV DataFrame."""
        dates = pd.bdate_range(end=_BDATE_END, periods=n)
        closes = np.linspace(base, base * 1.05, n)
        return pd.DataFrame(
            {
                "Open": closes * 0.999,
                "High": closes * 1.005,
                "Low": closes * 0.995,
                "Close": closes,
                "Volume": np.full(n, 1_000_000),
            },
            index=dates,
        )

    def test_no_patterns_on_calm_data(self):
        from ph_stocks_advisor.data.analysis.candlestick import analyse_candlesticks

        df = self._make_ohlcv()
        summary = analyse_candlesticks(df)
        assert summary.notable_candles == []
        assert summary.gap_events == []
        assert summary.volume_spikes == []
        assert summary.selling_pressure_periods == []
        # Steady uptrend generates all-bullish candles — that's expected
        assert len(summary.buying_pressure_periods) >= 1

    def test_detects_large_bearish_candle(self):
        from ph_stocks_advisor.data.analysis.candlestick import analyse_candlesticks

        df = self._make_ohlcv(100)
        # Inject a -10% bearish candle at position 50
        df.iloc[50, df.columns.get_loc("Open")] = 12.0
        df.iloc[50, df.columns.get_loc("Close")] = 10.5
        df.iloc[50, df.columns.get_loc("High")] = 12.1
        df.iloc[50, df.columns.get_loc("Low")] = 10.3
        summary = analyse_candlesticks(df)
        assert len(summary.notable_candles) >= 1
        assert "bearish" in summary.notable_candles[0].lower()

    def test_detects_gap_down(self):
        from ph_stocks_advisor.data.analysis.candlestick import analyse_candlesticks

        df = self._make_ohlcv(100)
        # Create gap-down: prev close 11, next open 10.5 (~4.5% gap)
        df.iloc[49, df.columns.get_loc("Close")] = 11.0
        df.iloc[50, df.columns.get_loc("Open")] = 10.5
        summary = analyse_candlesticks(df)
        assert len(summary.gap_events) >= 1
        assert "gap-DOWN" in summary.gap_events[0]

    def test_detects_volume_spike(self):
        from ph_stocks_advisor.data.analysis.candlestick import analyse_candlesticks

        df = self._make_ohlcv(100)
        # Inject 5x volume spike at position 80
        df.iloc[80, df.columns.get_loc("Volume")] = 5_000_000
        summary = analyse_candlesticks(df)
        assert len(summary.volume_spikes) >= 1
        assert "spike" in summary.volume_spikes[0].lower()

    def test_detects_selling_pressure(self):
        from ph_stocks_advisor.data.analysis.candlestick import _detect_consecutive_pressure

        dates = pd.bdate_range(end=_BDATE_END, periods=10)
        # 5 consecutive bearish candles (close < open)
        df = pd.DataFrame(
            {
                "Open": [10, 10, 10, 10, 10, 10, 10, 10, 10, 10],
                "High": [11, 11, 11, 11, 11, 11, 11, 11, 11, 11],
                "Low": [9, 9, 9, 9, 9, 9, 9, 9, 9, 9],
                "Close": [9.5, 9.3, 9.2, 9.1, 9.0, 10.5, 10.5, 10.5, 10.5, 10.5],
            },
            index=dates,
            dtype=float,
        )
        selling, buying = _detect_consecutive_pressure(df, min_streak=3)
        assert len(selling) >= 1
        assert "bearish" in selling[0].lower()
        assert len(buying) >= 1
        assert "bullish" in buying[0].lower()

    def test_empty_dataframe(self):
        from ph_stocks_advisor.data.analysis.candlestick import analyse_candlesticks

        summary = analyse_candlesticks(pd.DataFrame())
        assert summary.to_text() == "No notable candlestick patterns detected."

    def test_to_text_formatting(self):
        from ph_stocks_advisor.data.analysis.candlestick import CandlestickSummary

        s = CandlestickSummary(
            notable_candles=["2026-02-10: Large bearish candle"],
            volume_spikes=["2026-02-10: Volume spike 5.0x"],
        )
        text = s.to_text()
        assert "Notable Candles" in text
        assert "Volume Spikes" in text
        assert "bearish" in text


# ---------------------------------------------------------------------------
# Tavily search module
# ---------------------------------------------------------------------------


class TestTavilySearch:
    """Tests for tavily_search.py helper functions."""

    @patch("ph_stocks_advisor.data.clients.tavily_search._get_client", return_value=None)
    def test_search_returns_empty_when_no_client(self, _mock_client):
        from ph_stocks_advisor.data.clients.tavily_search import _search

        assert _search("any query") == []

    @patch("ph_stocks_advisor.data.clients.tavily_search._get_client")
    def test_search_calls_tavily(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.search.return_value = {
            "results": [{"title": "Test", "url": "https://example.com", "content": "body", "score": 0.9}]
        }
        mock_get_client.return_value = mock_client
        from ph_stocks_advisor.data.clients.tavily_search import _search

        results = _search("test query", max_results=3)
        assert len(results) == 1
        assert results[0]["title"] == "Test"
        mock_client.search.assert_called_once()

    @patch("ph_stocks_advisor.data.clients.tavily_search._search")
    def test_search_global_events_formats_results(self, mock_search):
        mock_search.return_value = [
            {
                "title": "Major typhoon hits Luzon",
                "url": "https://example.com",
                "content": "Severe weather disrupts power grid",
                "score": 0.9,
            },
        ]
        from ph_stocks_advisor.data.clients.tavily_search import search_global_events

        result = search_global_events("TEL")
        assert "Major typhoon hits Luzon" in result
        assert "Severe weather disrupts power grid" in result

    @patch("ph_stocks_advisor.data.clients.tavily_search._search", return_value=[])
    def test_empty_search_returns_nothing_rather_than_a_sentence(self, _mock):
        """A placeholder sentence would read to the model as "searched, found nothing"."""
        from ph_stocks_advisor.data.clients.tavily_search import search_bsp_rate, search_global_events

        assert search_global_events("XYZ") == ""
        assert search_bsp_rate() == ""


# ---------------------------------------------------------------------------
# BSP Key Rates client & façade
# ---------------------------------------------------------------------------

_SAMPLE_BSP_ITEMS = [
    {
        "Title": "US$ 1.00",
        "Value": "63.5590",
        "Order0": 1.0,
        "Published_x0020_Date": "11/13/2026",
        "Yields": None,
        "URL": "/SitePages/Statistics/ExchangeRate.aspx",
    },
    {
        "Title": "Inflation Rate (2018=100)",
        "Value": "7.8%",
        "Order0": 2.0,
        "Published_x0020_Date": "October 2026",
        "Yields": None,
        "URL": "/Statistics/Prices/tab34_inf_2018.aspx",
    },
    {
        "Title": "ON Lending Rate",
        "Value": "6.00%",
        "Order0": 3.0,
        "Published_x0020_Date": "11/13/2026",
        "Yields": None,
        "URL": "/Statistics/Financial%20System%20Accounts/BSPrates_olf.aspx",
    },
    {
        "Title": "Target RRP Rate",
        "Value": "5.50%",
        "Order0": 4.0,
        "Published_x0020_Date": "11/13/2026",
        "Yields": None,
        "URL": "/Statistics/Financial%20System%20Accounts/BSPrates_rrp_data.aspx",
    },
    {
        "Title": "ON Deposit Rate",
        "Value": "5.00%",
        "Order0": 5.0,
        "Published_x0020_Date": "11/13/2026",
        "Yields": None,
        "URL": "/Statistics/Financial%20System%20Accounts/BSPrates_odf.aspx",
    },
    {
        "Title": "ON RRP Rate",
        "Value": "5.5013%",
        "Order0": 6.0,
        "Published_x0020_Date": "11/13/2026",
        "Yields": "5.4300% - 5.7000%",
        "URL": "/Price%20Stability/RRP_Auction_Results.xlsx",
    },
    {
        "Title": "28-day BSP Securities (WAIR)",
        "Value": "5.6983%",
        "Order0": 7.0,
        "Published_x0020_Date": "11/13/2026",
        "Yields": None,
        "URL": "/Price Stability/BS Auction Result/BS28day11132026.pdf",
    },
    {
        "Title": "56-day BSP Securities (WAIR)",
        "Value": "5.1156%",
        "Order0": 8.0,
        "Published_x0020_Date": "10/24/2025",
        "Yields": None,
        "URL": "/Price Stability/BS Auction Result/BS56day10242025.pdf",
    },
    {
        "Title": "ON Reference Rate",
        "Value": "****",
        "Order0": 9.0,
        "Published_x0020_Date": "9/8/2023",
        "Yields": None,
        "URL": "/Price Stability/ONResults/BSPrates_ONResults.aspx",
    },
    {
        "Title": "7-day TDF (WAIR)",
        "Value": "5.5484%",
        "Order0": 10.0,
        "Published_x0020_Date": "11/11/2026",
        "Yields": None,
        "URL": "/Lists/Auction%20Result/Attachments/550/tdf7day11112026.pdf",
    },
    {
        "Title": "14-day TDF (WAIR)",
        "Value": "4.8216%",
        "Order0": 11.0,
        "Published_x0020_Date": "10/29/2025",
        "Yields": None,
        "URL": "/Lists/Auction Result/Attachments/496/tdf14day10292025.pdf",
    },
    {
        "Title": "28-day TDF (WAIR)",
        "Value": "1.84%",
        "Order0": 12.0,
        "Published_x0020_Date": "10/7/2020",
        "Yields": None,
        "URL": "/Lists/Auction%20Result/Attachments/229/TDF28day10072020.pdf",
    },
]


class TestBSPKeyRates:
    """Tests for bsp.py key interest rates fetching and parsing."""

    @patch("ph_stocks_advisor.data.clients.bsp.requests.get")
    def test_fetch_bsp_key_rates_parses_all_fields(self, mock_get):
        from ph_stocks_advisor.data.tools import fetch_bsp_rates

        mock_get.return_value = MagicMock(
            status_code=200,
            json=lambda: {"value": list(_SAMPLE_BSP_ITEMS)},
        )

        result = fetch_bsp_rates()
        assert result.target_rrp_rate == pytest.approx(5.5)
        assert result.overnight_lending_rate == pytest.approx(6.0)
        assert result.overnight_deposit_rate == pytest.approx(5.0)
        assert result.overnight_rrp_rate == pytest.approx(5.5013)
        assert result.bsp_securities_28d_wair == pytest.approx(5.6983)
        assert result.bsp_securities_56d_wair == pytest.approx(5.1156)
        assert result.tdf_7d_wair == pytest.approx(5.5484)
        assert result.tdf_14d_wair == pytest.approx(4.8216)
        assert result.tdf_28d_wair == pytest.approx(1.84)
        assert result.inflation_rate == pytest.approx(7.8)
        assert result.usd_php_rate == pytest.approx(63.559)
        assert result.as_of_date == "11/13/2026"
        assert result.source_url.endswith("/SitePages/Statistics/KeyRates.aspx")
        assert len(result.rates) == 12
        assert "Target RRP Rate: 5.50%" in result.summary
        assert "Accepted yields: 5.4300% - 5.7000%" in result.summary
        assert "****" not in result.summary

    @patch("ph_stocks_advisor.data.clients.bsp.requests.get")
    def test_supports_odata_verbose_envelope_and_sorts_by_order(self, mock_get):
        from ph_stocks_advisor.data.clients.bsp import fetch_bsp_key_rates

        reversed_items = list(reversed(_SAMPLE_BSP_ITEMS[:5]))
        mock_get.return_value = MagicMock(
            status_code=200,
            json=lambda: {"d": {"results": reversed_items}},
        )

        result = fetch_bsp_key_rates()
        assert [r.title for r in result.rates] == [
            "US$ 1.00",
            "Inflation Rate (2018=100)",
            "ON Lending Rate",
            "Target RRP Rate",
            "ON Deposit Rate",
        ]

    @patch("ph_stocks_advisor.data.clients.bsp.requests.get")
    def test_http_error_returns_empty_model(self, mock_get):
        from ph_stocks_advisor.data.clients.bsp import fetch_bsp_key_rates

        mock_get.return_value = MagicMock(status_code=503)
        result = fetch_bsp_key_rates()
        assert result.rates == []
        assert result.target_rrp_rate is None
        assert result.summary == ""

    @patch("ph_stocks_advisor.data.clients.bsp.requests.get", side_effect=OSError("network down"))
    def test_network_exception_returns_empty_model(self, _mock_get):
        from ph_stocks_advisor.data.clients.bsp import fetch_bsp_key_rates

        result = fetch_bsp_key_rates()
        assert result.rates == []
        assert result.target_rrp_rate is None

    @patch("ph_stocks_advisor.data.clients.tavily_search.search_bsp_rate", return_value="10Y BVAL at 6.1%")
    @patch("ph_stocks_advisor.data.clients.tavily_search.search_global_events", return_value="Global macro stable.")
    @patch(
        "ph_stocks_advisor.data.clients.dragonfi.fetch_stock_profile",
        return_value={"sector": "Property", "isREIT": True},
    )
    @patch("ph_stocks_advisor.data.clients.bsp.requests.get")
    def test_sentiment_service_uses_official_bsp_rates_and_usd_php(
        self, mock_bsp_get, _mock_prof, _mock_events, _mock_tavily_bsp
    ):
        from ph_stocks_advisor.data.tools import fetch_sentiment_info

        mock_bsp_get.return_value = MagicMock(
            status_code=200,
            json=lambda: {"value": list(_SAMPLE_BSP_ITEMS)},
        )

        info = fetch_sentiment_info("VREIT")
        assert info.is_reit is True
        assert "Target RRP Rate: 5.50%" in info.bsp_rate
        assert "10Y BVAL at 6.1%" in info.bsp_rate
        assert "63.5590" in info.peso_usd_rate
