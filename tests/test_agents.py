"""
Tests for specialist agents.

All tests mock the LLM and the data-fetching tools so they run
without network access or API keys.  Canned LLM responses live in
``tests/dummy_responses.py``.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from ph_stocks_advisor.agents.specialists import (
    ControversyAgent,
    DividendAgent,
    MovementAgent,
    PriceAgent,
    SentimentAgent,
    ValuationAgent,
)
from tests.conftest import make_mock_llm
from tests.dummy_responses import (
    CONTROVERSY_ANALYSIS_RESPONSE,
    DIVIDEND_ANALYSIS_RESPONSE,
    MOVEMENT_ANALYSIS_RESPONSE,
    PRICE_ANALYSIS_RESPONSE,
    SENTIMENT_ANALYSIS_RESPONSE,
    VALUATION_ANALYSIS_RESPONSE,
)


@pytest.mark.parametrize(
    "agent_cls,patch_target,fixture_name,response_text,assertion",
    [
        (
            PriceAgent,
            "ph_stocks_advisor.agents.specialists.fetch_stock_price",
            "sample_stock_price",
            PRICE_ANALYSIS_RESPONSE,
            lambda r: r.data.symbol == "TEL" and "52-week" in r.analysis,
        ),
        (
            DividendAgent,
            "ph_stocks_advisor.agents.specialists.fetch_dividend_info",
            "sample_dividend_info",
            DIVIDEND_ANALYSIS_RESPONSE,
            lambda r: r.data.dividend_yield == 0.06 and "attractive" in r.analysis,
        ),
        (
            MovementAgent,
            "ph_stocks_advisor.agents.specialists.fetch_price_movement",
            "sample_price_movement",
            MOVEMENT_ANALYSIS_RESPONSE,
            lambda r: r.data.trend.value == "uptrend" and "uptrend" in r.analysis,
        ),
        (
            ValuationAgent,
            "ph_stocks_advisor.agents.specialists.fetch_fair_value",
            "sample_fair_value",
            VALUATION_ANALYSIS_RESPONSE,
            lambda r: r.data.discount_pct > 0 and "undervalued" in r.analysis,
        ),
        (
            ControversyAgent,
            "ph_stocks_advisor.agents.specialists.fetch_controversy_info",
            "sample_controversy_info",
            CONTROVERSY_ANALYSIS_RESPONSE,
            lambda r: len(r.data.sudden_spikes) == 1 and "spike" in r.analysis,
        ),
        (
            SentimentAgent,
            "ph_stocks_advisor.agents.specialists.fetch_sentiment_info",
            "sample_sentiment_info",
            SENTIMENT_ANALYSIS_RESPONSE,
            lambda r: r.data.symbol == "TEL" and "Neutral" in r.analysis,
        ),
    ],
    ids=["price", "dividend", "movement", "valuation", "controversy", "sentiment"],
)
def test_agent_run_returns_analysis(
    agent_cls,
    patch_target,
    fixture_name,
    response_text,
    assertion,
    request,
):
    """Each specialist agent fetches data, invokes the LLM, and returns analysis."""
    sample_data = request.getfixturevalue(fixture_name)
    with patch(patch_target, return_value=sample_data):
        llm = make_mock_llm(response_text)
        agent = agent_cls(llm)
        result = agent.run("TEL")
        assert assertion(result), f"Assertion failed for {agent_cls.__name__}"
        llm.invoke.assert_called_once()


# ---------------------------------------------------------------------------
# Empty-data short-circuit behaviour
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "agent_cls,patch_target,empty_data_factory",
    [
        (
            PriceAgent,
            "ph_stocks_advisor.agents.specialists.fetch_stock_price",
            lambda: __import__("ph_stocks_advisor.data.models", fromlist=["StockPrice"]).StockPrice(
                symbol="TEL", current_price=0.0
            ),
        ),
        (
            DividendAgent,
            "ph_stocks_advisor.agents.specialists.fetch_dividend_info",
            lambda: __import__("ph_stocks_advisor.data.models", fromlist=["DividendInfo"]).DividendInfo(symbol="TEL"),
        ),
        (
            MovementAgent,
            "ph_stocks_advisor.agents.specialists.fetch_price_movement",
            lambda: __import__("ph_stocks_advisor.data.models", fromlist=["PriceMovement"]).PriceMovement(symbol="TEL"),
        ),
    ],
    ids=["price", "dividend", "movement"],
)
def test_agent_raises_on_empty_data(agent_cls, patch_target, empty_data_factory):
    """When upstream data is empty, the agent must abort instead of calling the LLM."""
    from ph_stocks_advisor.agents.specialists import EmptyAgentDataError

    with patch(patch_target, return_value=empty_data_factory()):
        llm = make_mock_llm("should not be called")
        agent = agent_cls(llm)
        with pytest.raises(EmptyAgentDataError) as exc_info:
            agent.run("TEL")
        assert "TEL" in str(exc_info.value)
        assert agent_cls.__name__ in str(exc_info.value)
        llm.invoke.assert_not_called()


# ---------------------------------------------------------------------------
# ASD-STE100 writing standard contracts
# ---------------------------------------------------------------------------


class TestSTE100WritingStandard:
    """Verify ASD-STE100 is embedded cleanly across all report prompts and schemas."""

    def test_standard_block_rules_and_format_safety(self):
        from ph_stocks_advisor.agents.prompts import STE100_WRITING_STANDARD

        collapsed = " ".join(STE100_WRITING_STANDARD.split())
        assert "ASD-STE100" in collapsed
        assert "active voice" in collapsed.lower()
        assert "25 words or fewer" in collapsed
        assert "one main idea per sentence" in collapsed.lower()
        assert "no idioms" in collapsed.lower()
        assert "3 consecutive nouns" in collapsed
        assert "{" not in STE100_WRITING_STANDARD
        assert "}" not in STE100_WRITING_STANDARD

    def test_all_report_prompts_include_ste100_and_format_cleanly(self):
        from ph_stocks_advisor.agents.prompts import (
            CONSOLIDATION_PROMPT,
            CONTROVERSY_ANALYSIS_PROMPT,
            DIVIDEND_ANALYSIS_PROMPT,
            MOVEMENT_ANALYSIS_PROMPT,
            PORTFOLIO_ANALYSIS_PROMPT,
            PRICE_ANALYSIS_PROMPT,
            SENTIMENT_ANALYSIS_PROMPT,
            STE100_WRITING_STANDARD,
            VALUATION_ANALYSIS_PROMPT,
        )

        specialist_prompts = [
            PRICE_ANALYSIS_PROMPT,
            DIVIDEND_ANALYSIS_PROMPT,
            MOVEMENT_ANALYSIS_PROMPT,
            SENTIMENT_ANALYSIS_PROMPT,
            VALUATION_ANALYSIS_PROMPT,
            CONTROVERSY_ANALYSIS_PROMPT,
        ]
        for prompt in [*specialist_prompts, CONSOLIDATION_PROMPT, PORTFOLIO_ANALYSIS_PROMPT]:
            assert STE100_WRITING_STANDARD in prompt
            assert "Respond in plain English." not in prompt

        for prompt in specialist_prompts:
            rendered = prompt.format(today="2026-12-11", symbol="TEL", data="{}")
            assert "ASD-STE100" in rendered

        consolidated = CONSOLIDATION_PROMPT.format(
            today="2026-12-11",
            symbol="TEL",
            price_analysis="p",
            dividend_analysis="d",
            movement_analysis="m",
            valuation_analysis="v",
            controversy_analysis="c",
            sentiment_analysis="s",
        )
        assert "ASD-STE100" in consolidated

        portfolio = PORTFOLIO_ANALYSIS_PROMPT.format(
            today="2026-12-11",
            symbol="TEL",
            shares=100.0,
            avg_cost=1200.0,
            total_cost=120000.0,
            current_price=1250.0,
            unrealised_pl=5000.0,
            unrealised_pl_pct=4.1667,
            base_report="report",
            sentiment_context="neutral",
            verdict_line="BUY (score 72/100; binary verdict BUY)",
            report_warnings="none",
        )
        assert "ASD-STE100" in portfolio

    def test_consolidation_response_schema_mentions_ste100(self):
        from ph_stocks_advisor.data.models import ConsolidationResponse

        justification_desc = ConsolidationResponse.model_fields["justification"].description or ""
        summary_desc = ConsolidationResponse.model_fields["summary"].description or ""
        assert "ASD-STE100" in justification_desc
        assert "ASD-STE100" in summary_desc
