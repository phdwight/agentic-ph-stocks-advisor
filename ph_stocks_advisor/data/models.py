"""
Data models for the Philippine Stocks Advisor.

All Pydantic models representing domain data, agent analysis results,
and the shared graph state used across the LangGraph workflow.
"""

from __future__ import annotations

import re
from enum import Enum

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Symbol helpers
# ---------------------------------------------------------------------------


def round_price(value: float) -> float:
    """Round a peso price without destroying sub-peso quotes.

    PSE tick sizes go down to ₱0.0001, so a stock at ₱0.0046 rounded to two
    decimals becomes ₱0.00.
    """
    return round(float(value), 2 if abs(value) >= 1 else 4)


def format_price(value: float) -> str:
    """Render a price with two decimals, or four below ₱1."""
    return f"{value:.2f}" if abs(value) >= 1 else f"{value:.4f}"


_SYMBOL_RE = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,19}")


def normalize_symbol(symbol: str | None) -> str:
    """Normalize a PSE ticker symbol (trim, uppercase, strip ``.PS`` suffix).

    Returns ``""`` for text that cannot be a ticker (control characters, inner
    spaces, more than 20 characters), so it never reaches a database query or
    an upstream URL.
    """
    cleaned = (symbol or "").strip().upper().removesuffix(".PS")
    return cleaned if _SYMBOL_RE.fullmatch(cleaned) else ""


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Verdict(str, Enum):  # noqa: UP042
    """Final investment verdict."""

    BUY = "BUY"
    NOT_BUY = "NOT BUY"


class TrendDirection(str, Enum):  # noqa: UP042
    UPTREND = "uptrend"
    DOWNTREND = "downtrend"
    SIDEWAYS = "sideways"


# ---------------------------------------------------------------------------
# Domain value objects
# ---------------------------------------------------------------------------


class StockPrice(BaseModel):
    """Current and historical price information."""

    symbol: str
    current_price: float
    currency: str = "PHP"
    fifty_two_week_high: float = 0.0
    fifty_two_week_low: float = 0.0
    previous_close: float = 0.0
    trading_status: str = Field(
        default="Open",
        description="Current trading status on PSE EDGE (e.g. 'Open', 'Suspended', 'Halted').",
    )
    is_suspended: bool = Field(
        default=False,
        description="True when the stock is currently suspended or halted from trading on the PSE.",
    )
    price_catalysts: list[str] = Field(
        default_factory=list,
        description="Detected factors likely driving the current price (e.g. dividend announcement, REIT yield play).",
    )


class SuspensionInfo(BaseModel):
    """PSE EDGE trading status and suspension/halt notice details for a stock."""

    symbol: str
    trading_status: str = Field(
        default="Open",
        description="Current trading status on PSE EDGE (e.g. 'Open', 'Suspended', 'Halted').",
    )
    is_suspended: bool = Field(
        default=False,
        description="True when the stock is currently suspended or halted from trading on the PSE.",
    )
    market_action: str = Field(
        default="",
        description="PSE market action when suspended/halted (e.g. 'Suspension', 'Halt').",
    )
    execution_date: str = Field(
        default="",
        description="Date the suspension or halt took effect (e.g. 'Jun 2, 2026').",
    )
    execution_time: str = Field(
        default="",
        description="Time the suspension or halt took effect (e.g. '9:00 a.m.').",
    )
    lifting_date: str = Field(
        default="",
        description="Scheduled lifting date, or 'TBA' when indefinite.",
    )
    lifting_time: str = Field(
        default="",
        description="Scheduled lifting time, or 'TBA' when indefinite.",
    )
    notice_number: str = Field(
        default="",
        description="PSE disclosure or circular reference number (e.g. 'DN00081-2026').",
    )
    reason: str = Field(
        default="",
        description="Background and regulatory reason extracted from the official PSE EDGE suspension notice.",
    )

    def to_summary(self) -> str:
        """Human/LLM-readable summary of the trading status or suspension."""
        if not self.is_suspended:
            return f"{self.symbol} trading status: {self.trading_status}"
        parts = [f"TRADING SUSPENDED on PSE (Status: {self.trading_status}"]
        if self.market_action:
            parts[-1] += f", Action: {self.market_action}"
        parts[-1] += ")."
        if self.execution_date:
            exec_str = self.execution_date
            if self.execution_time:
                exec_str += f" at {self.execution_time}"
            parts.append(f"Effective: {exec_str}.")
        if self.lifting_date:
            parts.append(f"Lifting date: {self.lifting_date}.")
        if self.notice_number:
            parts.append(f"Notice: {self.notice_number}.")
        if self.reason:
            parts.append(f"Reason: {self.reason}")
        return " ".join(parts)


class DividendAnnouncement(BaseModel):
    """A single dividend announcement from PSE EDGE company page.

    Stores the key dates and rate that investors need to act on:
    the ex-dividend date (buy before this date to receive the dividend),
    the dividend rate per share, and the payment date.
    """

    security_type: str = Field(
        default="COMMON",
        description="Type of security, e.g. COMMON or PREFERRED.",
    )
    dividend_type: str = Field(
        default="Cash",
        description="Type of dividend, e.g. Cash or Stock.",
    )
    dividend_rate: str = Field(
        description="Dividend amount per share, e.g. 'Php0.62'.",
    )
    ex_date: str = Field(
        description="Ex-dividend date — first day trading without the dividend; buy before it to receive the dividend.",
    )
    record_date: str = Field(
        default="",
        description="Record date for the dividend.",
    )
    payment_date: str = Field(
        description="Date when the dividend is paid out.",
    )
    circular_number: str = Field(
        default="",
        description="PSE circular reference number, e.g. 'C01040-2026'.",
    )

    @property
    def is_cash(self) -> bool:
        return self.dividend_type.strip().lower() == "cash"

    def to_summary(self) -> str:
        """Human-readable one-line summary; a non-cash dividend is labelled as such."""
        kind = "" if self.is_cash else f" ({self.dividend_type.strip()} dividend — shares, not cash)"
        return f"{self.dividend_rate}/share{kind}, ex-date {self.ex_date}, payment {self.payment_date}"


class DividendInfo(BaseModel):
    """Dividend-related metrics.

    Fields are grouped into three logical sections:

    1. **Core metrics** — basic dividend figures from market data.
    2. **Financial enrichment** — trend data from DragonFi financials used
       by the LLM to assess sustainability.
    3. **External context** — web-sourced news and computed notes.
    """

    symbol: str

    # -- Core dividend metrics -------------------------------------------------
    dividend_rate: float = 0.0
    dividend_yield: float = 0.0
    payout_ratio: float = 0.0
    ex_dividend_date: str | None = None
    five_year_avg_yield: float = 0.0
    is_reit: bool = False
    annual_dividend_per_share: float = 0.0
    source_unavailable: bool = Field(
        default=False,
        description=(
            "True when the primary market-data source could not be reached, so "
            "missing dividend figures mean 'unknown this run', not 'pays none'."
        ),
    )

    # -- Financial enrichment (DragonFi annual income statements) --------------
    net_income_trend: dict[str, float] = Field(
        default_factory=dict,
        description="Annual net income (PHP) keyed by year, e.g. {'2022': 2.89e9}",
    )
    revenue_trend: dict[str, float] = Field(
        default_factory=dict,
        description="Annual revenue (PHP) keyed by year",
    )
    free_cash_flow_trend: dict[str, float] = Field(
        default_factory=dict,
        description="Annual free cash flow (PHP) keyed by year",
    )

    fcf_payout_ratio: float = Field(
        default=0.0,
        description=(
            "Total dividends ÷ latest free cash flow — CASH-based coverage "
            "(an FFO proxy). Values ≤1.0 mean cash generation covers the "
            "dividend even when the net-income payout ratio exceeds 100% "
            "(REIT depreciation depresses net income). Values >1.0 mean "
            "dividends exceed cash generated — a genuine sustainability "
            "concern regardless of REIT status. 0.0 = not computable."
        ),
    )

    # -- External context (computed notes + web news) --------------------------
    dividend_sustainability_note: str = ""
    recent_dividend_news: str = Field(
        default="",
        description="Recent dividend-related web news from Tavily search.",
    )
    recent_declared_dividends: str = Field(
        default="",
        description=(
            "Recent dividend declarations scraped from PSE EDGE. Contains the "
            "amount per share, ex-date and payment date; entries that are not "
            "cash are labelled as stock dividends."
        ),
    )
    dividend_announcements: list[DividendAnnouncement] = Field(
        default_factory=list,
        description=(
            "Structured list of recent dividend announcements from the "
            "PSE EDGE company dividends page. Each entry contains the "
            "ex-date, dividend rate per share, and payment date."
        ),
    )


class PriceMovement(BaseModel):
    """One-year price movement summary.

    Fields are grouped into three logical sections:

    1. **Core statistics** — annual return metrics, volatility, drawdown.
    2. **Trend & catalysts** — classified direction and detected drivers.
    3. **Technical context** — candlestick patterns, TradingView performance,
       and recent web news that contextualise the movement.
    """

    symbol: str

    # -- Core statistics -------------------------------------------------------
    year_start_price: float = 0.0
    year_end_price: float = 0.0
    year_change_pct: float = 0.0
    max_price: float = 0.0
    min_price: float = 0.0
    volatility: float = 0.0
    max_drawdown_pct: float = Field(
        default=0.0,
        description="Largest peak-to-trough decline (%) during the year. "
        "A value like -30.0 means the stock fell 30% from its high.",
    )
    monthly_prices: list[float | None] = Field(
        default_factory=list,
        description="Daily closing prices for the ~1-year trend line (up to the "
        "last 365 trading days). ``None`` entries represent suspended trading "
        "days when no trading occurred on the exchange. The field name is kept "
        "for schema/DB compatibility.",
    )

    # -- Trend & catalysts -----------------------------------------------------
    trend: TrendDirection = TrendDirection.SIDEWAYS
    price_catalysts: list[str] = Field(
        default_factory=list,
        description="Detected factors likely driving recent price movement.",
    )

    # -- Technical context (candlestick, TradingView, web news) ----------------
    drawdown_peak_price: float = Field(
        default=0.0,
        description="Close at the peak that the largest drawdown (``max_drawdown_pct``) fell from; 0.0 = not computed.",
    )
    drawdown_peak_date: str = Field(default="", description="Date (YYYY-MM-DD) of that peak.")
    drawdown_trough_price: float = Field(
        default=0.0,
        description="Close at the lowest point of the largest drawdown; 0.0 = not computed.",
    )
    drawdown_trough_date: str = Field(default="", description="Date (YYYY-MM-DD) of that trough.")
    candlestick_patterns: str = Field(
        default="",
        description="Notable candlestick chart patterns detected from OHLCV data "
        "(large candles, gaps, volume spikes, selling/buying pressure).",
    )
    performance_summary: str = Field(
        default="",
        description="Multi-period performance summary from TradingView "
        "(1-week, 1-month, 3-month, 6-month, 1-year, YTD % change + volatility).",
    )
    web_news: str = Field(
        default="",
        description="Recent web news about the stock from Tavily search.",
    )


class FairValueEstimate(BaseModel):
    """Fair value estimation data."""

    symbol: str
    current_price: float = 0.0
    book_value: float = 0.0
    pe_ratio: float = 0.0
    pb_ratio: float = 0.0
    peg_ratio: float = 0.0
    forward_pe: float = 0.0
    estimated_fair_value: float = 0.0
    discount_pct: float = 0.0  # positive = undervalued
    dividend_yield: float = Field(
        default=0.0,
        description="Trailing dividend yield as a decimal (0.055 = 5.5%); 0.0 = not available.",
    )
    annual_dividend_per_share: float = Field(
        default=0.0,
        description="Annual dividend per share in PHP (yield × price); 0.0 = not available.",
    )
    is_reit: bool = Field(
        default=False,
        description=(
            "True only when the issuer is a Philippine REIT (DragonFi "
            "``isREIT``). The valuation prompt keys its REIT-specific models "
            "on this flag, so it must never be inferred by the LLM."
        ),
    )


# Prefix of the placeholder the controversy service writes when it found no news.
NO_NEWS_PREFIX = "No recent news"


class ControversyInfo(BaseModel):
    """Risk and controversy data."""

    symbol: str
    sudden_spikes: list[str] = Field(default_factory=list)
    risk_factors: list[str] = Field(default_factory=list)
    recent_news_summary: str = ""
    price_history_available: bool = Field(
        default=True,
        description="False when the daily price history could not be fetched, so no anomaly checks ran.",
    )
    web_news: str = Field(
        default="",
        description="Recent general & controversy news from Tavily web search.",
    )
    is_suspended: bool = Field(
        default=False,
        description="True when the stock is currently suspended or halted from trading on the PSE.",
    )
    trading_status: str = Field(
        default="Open",
        description="Current trading status on PSE EDGE (e.g. 'Open', 'Suspended', 'Halted').",
    )
    suspension_details: str = Field(
        default="",
        description=(
            "Official PSE EDGE trading suspension details including effective date, "
            "lifting date, notice number, and regulatory reason."
        ),
    )


class SentimentInfo(BaseModel):
    """Global events and macro-sentiment data for a stock.

    Captures geopolitical, health, economic, and climate events that
    could affect the Philippine market and the stock specifically.
    """

    symbol: str
    global_events_news: str = Field(
        default="",
        description=(
            "Recent global events (geopolitics, pandemics, macro-economics, "
            "climate) from Tavily web search that may impact the PSE."
        ),
    )
    sector: str = Field(
        default="",
        description="The stock's PSE sector (e.g. Financials, Property, Services).",
    )
    peso_usd_rate: str = Field(
        default="",
        description="Latest approximate PHP/USD exchange rate context.",
    )
    bsp_rate: str = Field(
        default="",
        description=(
            "Latest Bangko Sentral ng Pilipinas (BSP) policy rate and PH "
            "bond-yield context from web search. For REITs this is the "
            "competing risk-free yield."
        ),
    )
    is_reit: bool = Field(
        default=False,
        description=(
            "True only when the issuer is a Philippine REIT (DragonFi "
            "``isREIT``). REITs trade as bond proxies — never infer this."
        ),
    )


class BSPKeyRateItem(BaseModel):
    """A single rate entry from the BSP Key Rates statistics page."""

    title: str = Field(
        description="Name of the BSP rate or indicator, e.g. 'Target RRP Rate' or 'ON Lending Rate'.",
    )
    value: str = Field(
        description="Raw display value reported by BSP, e.g. '5.50%' or '63.5590'.",
    )
    rate_pct: float | None = Field(
        default=None,
        description="Parsed percentage rate when the entry is a percentage (e.g. 5.5 for '5.50%').",
    )
    published_date: str = Field(
        default="",
        description="Published or effective date reported by BSP (e.g. '11/13/2026').",
    )
    accepted_yields: str | None = Field(
        default=None,
        description="Accepted yield range when reported (e.g. '5.4300% - 5.7000%' for ON RRP Rate).",
    )
    url: str = Field(
        default="",
        description="Reference URL path on the BSP portal.",
    )

    def to_summary(self) -> str:
        """Human-readable one-line summary."""
        parts = [f"{self.title}: {self.value}"]
        if self.accepted_yields:
            parts.append(f"(Accepted yields: {self.accepted_yields})")
        if self.published_date:
            parts.append(f"[{self.published_date}]")
        return " ".join(parts)


class BSPKeyRates(BaseModel):
    """Bangko Sentral ng Pilipinas (BSP) key interest rates and indicators.

    Sourced from ``https://www.bsp.gov.ph/SitePages/Statistics/KeyRates.aspx``
    (backed by the BSP SharePoint ``Key Rates`` list).
    """

    target_rrp_rate: float | None = Field(
        default=None,
        description="BSP Target Reverse Repurchase (RRP) policy interest rate in percent (e.g. 5.5).",
    )
    overnight_lending_rate: float | None = Field(
        default=None,
        description="BSP Overnight (ON) Lending Facility rate in percent (e.g. 6.0).",
    )
    overnight_deposit_rate: float | None = Field(
        default=None,
        description="BSP Overnight (ON) Deposit Facility rate in percent (e.g. 5.0).",
    )
    overnight_rrp_rate: float | None = Field(
        default=None,
        description="BSP Overnight RRP market rate in percent (e.g. 5.5013).",
    )
    bsp_securities_28d_wair: float | None = Field(
        default=None,
        description="28-day BSP Securities Weighted Average Interest Rate (WAIR) in percent.",
    )
    bsp_securities_56d_wair: float | None = Field(
        default=None,
        description="56-day BSP Securities Weighted Average Interest Rate (WAIR) in percent.",
    )
    tdf_7d_wair: float | None = Field(
        default=None,
        description="7-day Term Deposit Facility (TDF) Weighted Average Interest Rate (WAIR) in percent.",
    )
    tdf_14d_wair: float | None = Field(
        default=None,
        description="14-day Term Deposit Facility (TDF) Weighted Average Interest Rate (WAIR) in percent.",
    )
    tdf_28d_wair: float | None = Field(
        default=None,
        description="28-day Term Deposit Facility (TDF) Weighted Average Interest Rate (WAIR) in percent.",
    )
    inflation_rate: float | None = Field(
        default=None,
        description="Headline inflation rate in percent reported on the BSP Key Rates page.",
    )
    usd_php_rate: float | None = Field(
        default=None,
        description="PHP per US$ 1.00 reference exchange rate reported on the BSP Key Rates page.",
    )
    as_of_date: str = Field(
        default="",
        description="Published date of the core BSP policy rates (e.g. '11/13/2026').",
    )
    source_url: str = Field(
        default="https://www.bsp.gov.ph/SitePages/Statistics/KeyRates.aspx",
        description="Official BSP Key Rates page URL.",
    )
    rates: list[BSPKeyRateItem] = Field(
        default_factory=list,
        description="All entries from the BSP Key Rates list in display order.",
    )
    summary: str = Field(
        default="",
        description="Human/LLM-readable summary of the current BSP interest rates.",
    )


# ---------------------------------------------------------------------------
# Agent analysis results
# ---------------------------------------------------------------------------


class PriceAnalysis(BaseModel):
    """Output from the Price Analysis Agent."""

    data: StockPrice
    analysis: str = ""


class DividendAnalysis(BaseModel):
    """Output from the Dividend Analysis Agent."""

    data: DividendInfo
    analysis: str = ""


class MovementAnalysis(BaseModel):
    """Output from the Price Movement Agent."""

    data: PriceMovement
    analysis: str = ""


class ValuationAnalysis(BaseModel):
    """Output from the Valuation Agent."""

    data: FairValueEstimate
    analysis: str = ""


class ControversyAnalysis(BaseModel):
    """Output from the Controversy/Risk Agent."""

    data: ControversyInfo
    analysis: str = ""


class SentimentAnalysis(BaseModel):
    """Output from the Sentiment / Global Events Agent."""

    data: SentimentInfo
    analysis: str = ""


class ConsolidationResponse(BaseModel):
    """Structured LLM output from the consolidator agent.

    Used with ``BaseChatModel.with_structured_output()`` so the verdict
    and per-dimension scores are returned typed — no regex parsing.

    The six sub-scores are judgments on a 0–100 avoid→buy scale (see the
    rubric in ``CONSOLIDATION_PROMPT``). The final score is NOT computed
    by the LLM — the consolidator combines the sub-scores with
    configurable weights, so the scale can be tuned without prompt edits.
    Sub-scores are optional so a less capable structured-output model
    that omits them degrades gracefully to a verdict-derived score.
    """

    verdict: Verdict = Field(
        description="Final investment verdict. Must be exactly BUY or NOT BUY.",
    )
    justification: str = Field(
        description=(
            "One-sentence justification for the verdict written in ASD-STE100 "
            "Simplified Technical English (active voice, 25 words or fewer)."
        ),
    )
    price_score: int | None = Field(
        default=None, ge=0, le=100, description="Price/technical sub-score, 0-100 per the rubric."
    )
    valuation_score: int | None = Field(
        default=None, ge=0, le=100, description="Valuation sub-score, 0-100 per the rubric."
    )
    dividend_score: int | None = Field(
        default=None, ge=0, le=100, description="Dividend/income sub-score, 0-100 per the rubric."
    )
    movement_score: int | None = Field(
        default=None, ge=0, le=100, description="Movement/fund-flow sub-score, 0-100 per the rubric."
    )
    controversy_score: int | None = Field(
        default=None, ge=0, le=100, description="Controversy/risk sub-score, 0-100 per the rubric."
    )
    sentiment_score: int | None = Field(
        default=None, ge=0, le=100, description="Sentiment/global-events sub-score, 0-100 per the rubric."
    )
    summary: str = Field(
        description=(
            "The full investment report in Markdown format written in ASD-STE100 "
            "Simplified Technical English, including the executive summary, "
            "bullet-pointed sections for each analysis area, and the 'Why This "
            "Verdict' section (containing no verdict label)."
        ),
    )


# Verdict-score display bands (0–100 avoid→buy scale). Lower bound inclusive.
# Labels are framed for a BUY decision (this app advises whether to buy,
# never assumes the user already holds the stock — so no "sell"/"hold"):
# AVOID = strong do-not-buy, WAIT = signals not aligned yet. Labels are
# imperatives (Don't Buy, Wait, Buy) — plain advice language.
SCORE_BANDS: list[tuple[int, str]] = [
    (80, "STRONG BUY"),
    (60, "BUY"),
    (40, "WAIT"),
    (20, "DON'T BUY"),
    (0, "AVOID"),
]


def score_band(score: int) -> str:
    """Map a 0–100 verdict score to its display band label."""
    for lower, label in SCORE_BANDS:
        if score >= lower:
            return label
    return "AVOID"


class FinalReport(BaseModel):
    """The consolidated investment report."""

    symbol: str
    verdict: Verdict
    summary: str
    # 0–100 avoid→buy scale driving the report meter; None for legacy
    # reports generated before scoring existed.
    score: int | None = None
    price_section: str = ""
    dividend_section: str = ""
    movement_section: str = ""
    valuation_section: str = ""
    controversy_section: str = ""
    sentiment_section: str = ""
    # 1-year daily close snapshot for the trend line; ``None`` entries mark
    # suspended trading days with no trades. Field/column name kept as-is for
    # DB compatibility.
    movement_monthly_prices: list[float | None] = Field(default_factory=list)
    # Run-time quality warnings (data gaps, consolidation fallback/truncation,
    # omitted sections/scores) surfaced loudly in logs and rendered reports.
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# LangGraph shared state
# ---------------------------------------------------------------------------


class AdvisorState(BaseModel):
    """
    Shared state flowing through the LangGraph workflow.

    Each agent reads `symbol` and writes its own analysis field.
    The consolidator reads all analysis fields and writes `final_report`.
    """

    symbol: str = ""
    # State keys of dimensions that produced no real data this run — the
    # consolidator excludes their sub-scores from the verdict score.
    data_gaps: list[str] = Field(default_factory=list)
    price_analysis: PriceAnalysis | None = None
    dividend_analysis: DividendAnalysis | None = None
    movement_analysis: MovementAnalysis | None = None
    valuation_analysis: ValuationAnalysis | None = None
    controversy_analysis: ControversyAnalysis | None = None
    sentiment_analysis: SentimentAnalysis | None = None
    final_report: FinalReport | None = None
