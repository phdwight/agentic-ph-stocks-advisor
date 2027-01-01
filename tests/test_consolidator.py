"""Tests for the ConsolidatorAgent.

Verifies both the primary structured-output path (LLM returns a typed
``ConsolidationResponse``) and the regex-fallback path (for LLMs that
don't support structured output).

Canned LLM responses live in ``tests/dummy_responses.py``.
"""

from __future__ import annotations

import pytest

from ph_stocks_advisor.agents.consolidator import ConsolidatorAgent
from ph_stocks_advisor.data.models import (
    AdvisorState,
    ConsolidationResponse,
    Verdict,
)
from tests.conftest import make_mock_llm, make_structured_mock_llm
from tests.dummy_responses import (
    CONSOLIDATOR_BUY_RESPONSE,
    CONSOLIDATOR_NOT_BUY_RESPONSE,
)

# ---------------------------------------------------------------------------
# Tests for the structured-output (primary) path
# ---------------------------------------------------------------------------


class TestConsolidatorStructuredOutput:
    """Verify that the agent uses with_structured_output when available."""

    def test_buy_via_structured_output(self, sample_advisor_state: AdvisorState):
        response = ConsolidationResponse(
            verdict=Verdict.BUY,
            justification="Strong fundamentals and undervalued.",
            summary=CONSOLIDATOR_BUY_RESPONSE,
        )
        llm = make_structured_mock_llm(response)
        agent = ConsolidatorAgent(llm)
        report = agent.run(sample_advisor_state)

        assert report.symbol == "TEL"
        assert report.verdict == Verdict.BUY
        assert "solid investment" in report.summary
        # Verify with_structured_output was called with the right model
        llm.with_structured_output.assert_called_once_with(ConsolidationResponse)
        # Verify sections are populated from state
        assert report.price_section == "Price looks healthy."
        assert report.dividend_section == "Dividends are good."
        assert report.movement_section == "Trending up."
        assert report.valuation_section == "Undervalued."
        assert report.controversy_section == "Minor risk."
        assert report.sentiment_section == "Neutral global outlook."

    def test_captures_movement_snapshot(self, sample_advisor_state: AdvisorState):
        """The 1-year daily close series is copied into the report for the trend line."""
        response = ConsolidationResponse(
            verdict=Verdict.BUY,
            justification="Strong fundamentals.",
            summary=CONSOLIDATOR_BUY_RESPONSE,
        )
        agent = ConsolidatorAgent(make_structured_mock_llm(response))
        report = agent.run(sample_advisor_state)

        movement = sample_advisor_state.movement_analysis
        assert movement is not None
        assert report.movement_monthly_prices == movement.data.monthly_prices
        assert len(report.movement_monthly_prices) > 1

    def test_not_buy_via_structured_output(self, sample_advisor_state: AdvisorState):
        response = ConsolidationResponse(
            verdict=Verdict.NOT_BUY,
            justification="Overvalued and high risk.",
            summary=CONSOLIDATOR_NOT_BUY_RESPONSE,
        )
        llm = make_structured_mock_llm(response)
        agent = ConsolidatorAgent(llm)
        report = agent.run(sample_advisor_state)

        assert report.verdict == Verdict.NOT_BUY


# ---------------------------------------------------------------------------
# Tests for the regex-fallback path
# ---------------------------------------------------------------------------


class TestConsolidatorRegexFallback:
    """Verify fallback when with_structured_output raises."""

    @pytest.mark.parametrize(
        "response,expected_verdict,summary_substr",
        [
            (CONSOLIDATOR_BUY_RESPONSE, Verdict.BUY, "solid"),
            (CONSOLIDATOR_NOT_BUY_RESPONSE, Verdict.NOT_BUY, None),
        ],
        ids=["buy", "not-buy"],
    )
    def test_run_returns_correct_verdict(
        self,
        sample_advisor_state: AdvisorState,
        response,
        expected_verdict,
        summary_substr,
    ):
        llm = make_mock_llm(response)
        agent = ConsolidatorAgent(llm)
        report = agent.run(sample_advisor_state)
        assert report.symbol == "TEL"
        assert report.verdict == expected_verdict
        if summary_substr:
            assert summary_substr in report.summary


# ---------------------------------------------------------------------------
# Tests for the static _extract_verdict helper (regex engine)
# ---------------------------------------------------------------------------


class TestExtractVerdict:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Verdict: BUY", Verdict.BUY),
            ("Verdict: NOT BUY", Verdict.NOT_BUY),
            ("**Verdict: BUY**", Verdict.BUY),
            ("**Verdict: NOT BUY**", Verdict.NOT_BUY),
            ("no verdict here", Verdict.NOT_BUY),
            ("Analysis complete. Overall: BUY", Verdict.BUY),
            ("Analysis complete. Overall: NOT BUY", Verdict.NOT_BUY),
            ("**verdict: not buy**", Verdict.NOT_BUY),
            ("**Verdict: Buy**", Verdict.BUY),
        ],
    )
    def test_basic_verdict_extraction(self, text, expected):
        assert ConsolidatorAgent._extract_verdict(text) == expected

    def test_not_buy_takes_precedence(self):
        text = "You should BUY only if... Verdict: NOT BUY"
        assert ConsolidatorAgent._extract_verdict(text) == Verdict.NOT_BUY

    def test_not_buy_with_buyers_after_verdict(self):
        """Regression: 'buyers' after **Verdict: NOT BUY** must not flip to BUY."""
        text = (
            "**Verdict: NOT BUY**\n"
            "At P43.45, AREIT looks fundamentally solid for dividends but is "
            "already near fair value and near resistance, so risk-to-reward "
            "for new buyers is not compelling unless you get a better entry price."
        )
        assert ConsolidatorAgent._extract_verdict(text) == Verdict.NOT_BUY

    def test_not_buy_with_buyback_after_verdict(self):
        """'buyback' should not count as a standalone BUY."""
        text = "**Verdict: NOT BUY**\nThe company announced a share buyback programme."
        assert ConsolidatorAgent._extract_verdict(text) == Verdict.NOT_BUY

    def test_buy_verdict_with_not_buy_mentioned_earlier(self):
        text = "Some analysts said NOT BUY last month.\n**Verdict: BUY**\nFundamentals improved."
        assert ConsolidatorAgent._extract_verdict(text) == Verdict.BUY

    def test_freeform_buy_at_end(self):
        text = "Analysis complete. Overall: BUY"
        assert ConsolidatorAgent._extract_verdict(text) == Verdict.BUY

    def test_freeform_not_buy_at_end(self):
        text = "Analysis complete. Overall: NOT BUY"
        assert ConsolidatorAgent._extract_verdict(text) == Verdict.NOT_BUY

    @pytest.mark.parametrize(
        "prose", ["Wait for a lower price before you buy.", "Risks are high. Investors must not rush to buy shares."]
    )
    def test_the_word_buy_in_prose_is_not_a_verdict(self, prose):
        assert ConsolidatorAgent._extract_verdict(prose) == Verdict.NOT_BUY

    @pytest.mark.parametrize(
        "text",
        [
            "**Why This Verdict**\n\nBuyers pay 40% above fair value.\n\nVerdict: NOT BUY",
            "## Why This Verdict\nBuy-side demand is weak.\n\nVerdict: NOT BUY",
            "Verdict: BUY was the earlier view.\n\nVerdict: NOT BUY",
        ],
    )
    def test_the_last_verdict_line_wins_over_a_heading(self, text):
        assert ConsolidatorAgent._extract_verdict(text) == Verdict.NOT_BUY

    def test_case_insensitive(self):
        assert ConsolidatorAgent._extract_verdict("**verdict: not buy**") == Verdict.NOT_BUY
        assert ConsolidatorAgent._extract_verdict("**Verdict: Buy**") == Verdict.BUY


# ---------------------------------------------------------------------------
# Unmasked failure, truncation, and omitted-section diagnostics
# ---------------------------------------------------------------------------


class TestConsolidatorDiagnostics:
    """Failures and truncations must be logged as ERROR/WARNING and surfaced in report.warnings."""

    def test_structured_output_none_logs_error_and_records_warning(
        self,
        sample_advisor_state: AdvisorState,
        caplog: pytest.LogCaptureFixture,
    ):
        import logging
        from unittest.mock import MagicMock

        from langchain_core.messages import AIMessage

        inner = MagicMock()
        inner.invoke.return_value = None  # simulates truncated structured JSON parse returning None
        llm = MagicMock()
        llm.with_structured_output.return_value = inner
        llm.invoke.return_value = AIMessage(content="**Executive Summary:**\nPartial text.")

        with caplog.at_level(logging.WARNING):
            report = ConsolidatorAgent(llm).run(sample_advisor_state)

        assert any(r.levelno == logging.ERROR and "ConsolidationResponse" in r.message for r in caplog.records)
        assert any("incomplete output" in w.lower() or "token limit" in w.lower() for w in report.warnings)

    def test_structured_output_parse_exception_logs_error_and_records_warning(
        self,
        sample_advisor_state: AdvisorState,
        caplog: pytest.LogCaptureFixture,
    ):
        import logging
        from unittest.mock import MagicMock

        from langchain_core.messages import AIMessage

        inner = MagicMock()
        inner.invoke.side_effect = ValueError("Invalid JSON: EOF while parsing string")
        llm = MagicMock()
        llm.with_structured_output.return_value = inner
        llm.invoke.return_value = AIMessage(
            content="**Executive Summary:**\nPartial text.",
            response_metadata={"stop_reason": "max_tokens"},
        )

        with caplog.at_level(logging.WARNING):
            report = ConsolidatorAgent(llm).run(sample_advisor_state)

        assert any(
            r.levelno == logging.ERROR and "Structured consolidation failed" in r.message for r in caplog.records
        )
        assert any(r.levelno == logging.ERROR and "token limit" in r.message for r in caplog.records)
        assert any("token limit" in w.lower() and "truncated" in w.lower() for w in report.warnings)

    def test_omitted_specialist_sections_warn_in_logs_and_report(
        self,
        sample_advisor_state: AdvisorState,
        caplog: pytest.LogCaptureFixture,
    ):
        import logging

        partial_summary = (
            "**Executive Summary**\nAREIT summary.\n\n"
            "**Price Analysis**\n- Near low.\n\n"
            "**Dividend Analysis**\n- High yield.\n\n"
            "**Price Movement Analysis**\n- Downtrend.\n\n"
            "**Valuation Analysis**\n- Below fair value.\n"
        )
        response = ConsolidationResponse(
            verdict=Verdict.NOT_BUY,
            justification="Downtrend and macro risk.",
            price_score=30,
            valuation_score=60,
            dividend_score=65,
            movement_score=20,
            controversy_score=50,
            sentiment_score=25,
            summary=partial_summary,
        )
        with caplog.at_level(logging.WARNING):
            report = ConsolidatorAgent(make_structured_mock_llm(response)).run(sample_advisor_state)

        assert any(
            r.levelno == logging.WARNING and "Sentiment / Global Events Analysis" in r.message for r in caplog.records
        )
        assert any("Sentiment / Global Events Analysis" in w for w in report.warnings)
        assert any("Controversy / Risk Analysis" in w for w in report.warnings)
