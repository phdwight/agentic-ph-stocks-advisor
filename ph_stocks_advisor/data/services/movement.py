"""
Price movement data service — fetches historical price data and computes
movement metrics for PSE stocks.

Single Responsibility: only handles price movement retrieval, trend
classification, and supplementary data assembly (candlestick patterns,
TradingView performance, web news).
"""

from __future__ import annotations

import logging

import pandas as pd

from ph_stocks_advisor.data.analysis.candlestick import analyse_candlesticks
from ph_stocks_advisor.data.clients.dragonfi import fetch_stock_profile
from ph_stocks_advisor.data.clients.pse_edge import fetch_pse_edge_ohlcv
from ph_stocks_advisor.data.clients.tradingview import (
    fetch_tradingview_snapshot,
    format_tv_performance_summary,
)
from ph_stocks_advisor.data.models import (
    PriceMovement,
    SuspensionInfo,
    TrendDirection,
    format_price,
    normalize_symbol,
    round_price,
)
from ph_stocks_advisor.data.services.price import detect_price_catalysts
from ph_stocks_advisor.infra.config import get_settings, get_today

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _classify_trend(change_pct: float) -> TrendDirection:
    """Classify a percentage change into a trend direction."""
    s = get_settings()
    if change_pct > s.trend_up_threshold:
        return TrendDirection.UPTREND
    if change_pct < s.trend_down_threshold:
        return TrendDirection.DOWNTREND
    return TrendDirection.SIDEWAYS


def _fetch_suspension(symbol: str) -> SuspensionInfo:
    """Return PSE EDGE suspension info for *symbol* (empty-safe)."""
    try:
        from ph_stocks_advisor.data.clients.pse_edge import fetch_suspension_info

        return fetch_suspension_info(symbol)
    except Exception as exc:  # pragma: no cover
        logger.warning("PSE EDGE suspension lookup unavailable for %s: %s", symbol, exc)
        return SuspensionInfo(symbol=symbol, trading_status="Open", is_suspended=False)


def _suspended_for_over_a_year(suspension: SuspensionInfo) -> bool:
    """Whether the suspension itself explains an empty 1-year history.

    A missing history can equally mean PSE EDGE failed to answer, so "no
    trades" may only be claimed when the known start date covers the window.
    """
    try:
        started = pd.to_datetime(suspension.execution_date)
    except ValueError, TypeError:
        return False
    if pd.isna(started):  # an empty date parses to NaT
        return False
    return (pd.Timestamp(get_today()) - started.normalize()).days >= 365


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def fetch_price_movement(symbol: str) -> PriceMovement:
    """Fetch 1-year price history and compute movement metrics.

    **Primary**: PSE EDGE daily OHLCV (covers all PSE-listed securities).
    **Fallback**: DragonFi 52-week range + TradingView performance.
    """
    symbol = normalize_symbol(symbol)

    # Try PSE EDGE (most reliable for PSE)
    hist = fetch_pse_edge_ohlcv(symbol)

    # Fetch profile once — used for catalysts in all branches
    profile = fetch_stock_profile(symbol)
    catalysts = detect_price_catalysts(profile) if profile else []

    if not hist.empty:
        closes = hist["Close"].tolist()
        year_start = closes[0]
        year_end = closes[-1]
        year_change_pct = ((year_end - year_start) / year_start) * 100 if year_start else 0
        max_price = max(closes)
        min_price = min(closes)

        returns = hist["Close"].pct_change().dropna()
        volatility = float(returns.std() * 100) if len(returns) > 1 else 0.0  # type: ignore[arg-type]

        # Max drawdown: largest peak-to-trough decline
        cummax = hist["Close"].cummax()
        drawdown = (hist["Close"] - cummax) / cummax * 100
        max_drawdown_pct = round(float(drawdown.min()), 2) if len(drawdown) > 0 else 0.0  # type: ignore[arg-type]
        # The prices the drawdown actually ran between. The year's low is not
        # a stand-in for the trough: it may have come before the peak.
        dd_peak = dd_trough = 0.0
        dd_peak_date = dd_trough_date = ""
        if max_drawdown_pct < 0:
            trough_pos = int(drawdown.to_numpy().argmin())
            peak_pos = int(hist["Close"].iloc[: trough_pos + 1].to_numpy().argmax())
            dd_peak, dd_trough = float(closes[peak_pos]), float(closes[trough_pos])
            dd_peak_date = pd.Timestamp(hist.index[peak_pos]).strftime("%Y-%m-%d")
            dd_trough_date = pd.Timestamp(hist.index[trough_pos]).strftime("%Y-%m-%d")

        # Candlestick pattern analysis (uses full OHLCV)
        candle_summary = analyse_candlesticks(hist)
        candlestick_patterns = candle_summary.to_text()

        # TradingView multi-period performance (supplementary)
        tv = fetch_tradingview_snapshot(symbol)
        perf_summary = format_tv_performance_summary(tv)

        # Daily closes for the trend line — up to the last 365 daily points.
        # Suspended trading days after the last traded date are padded with
        # ``None`` so the 1-year chart clearly marks the non-trading period.
        daily = hist["Close"].dropna()
        monthly_prices: list[float | None] = [round_price(p) for p in daily.tolist()]

        suspension = _fetch_suspension(symbol)
        if suspension.is_suspended and len(daily.index) > 0:
            last_trade_raw = pd.Timestamp(daily.index[-1])
            today_raw = pd.Timestamp(get_today())
            if isinstance(last_trade_raw, pd.Timestamp) and isinstance(today_raw, pd.Timestamp):
                last_trade_dt = last_trade_raw.normalize()
                suspended_bdays = (
                    pd.bdate_range(start=last_trade_dt + pd.Timedelta(days=1), end=today_raw)
                    if today_raw > last_trade_dt
                    else pd.DatetimeIndex([])
                )
                if len(suspended_bdays) > 0:
                    monthly_prices.extend([None] * len(suspended_bdays))
                susp_start = suspension.execution_date or (
                    suspended_bdays[0].strftime("%Y-%m-%d")
                    if len(suspended_bdays) > 0
                    else last_trade_dt.strftime("%Y-%m-%d")
                )
                catalysts.insert(
                    0,
                    f"TRADING SUSPENDED since {susp_start} ({len(suspended_bdays)} trading days "
                    f"with zero trades; last traded on {last_trade_dt.strftime('%Y-%m-%d')} "
                    f"at ₱{format_price(year_end)}).",
                )

        monthly_prices = monthly_prices[-365:]

        trend = _classify_trend(year_change_pct)

        return PriceMovement(
            symbol=symbol,
            year_start_price=round_price(year_start),
            year_end_price=round_price(year_end),
            year_change_pct=round(year_change_pct, 2),
            max_price=round_price(max_price),
            min_price=round_price(min_price),
            volatility=round(volatility, 4),
            max_drawdown_pct=max_drawdown_pct,
            drawdown_peak_price=round_price(dd_peak),
            drawdown_peak_date=dd_peak_date,
            drawdown_trough_price=round_price(dd_trough),
            drawdown_trough_date=dd_trough_date,
            trend=trend,
            monthly_prices=monthly_prices,
            price_catalysts=catalysts,
            candlestick_patterns=candlestick_patterns,
            performance_summary=perf_summary,
        )

    # Fallback: use DragonFi 52-week range + TradingView performance data
    logger.info("No OHLCV history for %s — using DragonFi + TradingView", symbol)

    # TradingView gives accurate multi-period performance & volatility
    tv = fetch_tradingview_snapshot(symbol)
    perf_summary = format_tv_performance_summary(tv)

    if not profile and not tv:
        return PriceMovement(symbol=symbol)

    high52 = float(profile.get("weekHigh52") or tv.get("week_high_52") or 0)
    low52 = float(profile.get("weekLow52") or tv.get("week_low_52") or 0)
    current = float(profile.get("price") or tv.get("close") or 0)

    # Only TradingView reports a real 1-year change. The 52-week low is not a
    # substitute for the price a year ago (it would make every stock look like
    # it rallied), so without it the change stays 0 and is flagged as unknown.
    tv_year_pct = float(tv.get("perf_year") or 0.0)
    change_pct = round(tv_year_pct, 2)
    missing = "Daily price history" if tv_year_pct else "Daily price history and 1-year change"
    catalysts.append(
        f"{missing} unavailable this run — any trend, volatility or drawdown figure of zero means "
        "'not computed', not 'flat' or 'no decline'."
    )

    suspension = _fetch_suspension(symbol)
    fallback_prices: list[float | None] = []
    if suspension.is_suspended:
        since = f" since {suspension.execution_date}" if suspension.execution_date else ""
        if _suspended_for_over_a_year(suspension):
            fallback_prices = ([round_price(current)] + [None] * 251) if current > 0 else [None] * 252
            detail = "no trades executed over the past year"
        else:
            detail = "daily price history unavailable this run"
        catalysts.insert(0, f"TRADING SUSPENDED{since} ({suspension.trading_status}) — {detail}.")

    return PriceMovement(
        symbol=symbol,
        year_start_price=round_price(current / (1 + tv_year_pct / 100)) if tv_year_pct > -100 and tv_year_pct else 0.0,
        year_end_price=current,
        year_change_pct=change_pct,
        max_price=high52,
        min_price=low52,
        volatility=round(float(tv.get("volatility_monthly") or 0.0), 4),
        # A peak-to-trough decline needs the order of prices; the 52-week
        # range alone cannot say whether the low came after the high.
        max_drawdown_pct=0.0,
        trend=_classify_trend(change_pct),
        monthly_prices=fallback_prices,
        price_catalysts=catalysts,
        performance_summary=perf_summary,
    )
