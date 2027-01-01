"""
Consolidator agent – synthesises specialist analyses into a final report.

Separated from the specialist agents to respect the Single Responsibility
Principle: this module only handles report consolidation logic.

Uses ``BaseChatModel.with_structured_output()`` to enforce a typed
``ConsolidationResponse`` from the LLM, eliminating fragile regex-based
verdict parsing.  Falls back to free-form text + regex extraction when
the LLM does not support structured output.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage

from ph_stocks_advisor.agents.messages import message_text
from ph_stocks_advisor.agents.prompts import CONSOLIDATION_PROMPT
from ph_stocks_advisor.data.models import (
    AdvisorState,
    ConsolidationResponse,
    FinalReport,
    Verdict,
    score_band,
)
from ph_stocks_advisor.export.formatter import (
    classify_section_dimension,
    parse_sections,
)
from ph_stocks_advisor.infra.config import build_structured_llm, get_settings, get_today
from ph_stocks_advisor.infra.llm_errors import friendly_llm_error
from ph_stocks_advisor.infra.user_keys import exception_contains_api_key, redact_api_keys

logger = logging.getLogger(__name__)

# Score assigned when the LLM provides only a binary verdict (regex
# fallback, or a structured model that omitted the sub-scores): solidly
# inside the BUY / SELL bands without overstating conviction.
_FALLBACK_BUY_SCORE = 75
_FALLBACK_NOT_BUY_SCORE = 25

# Maximum verdict score allowed when a stock is actively suspended or halted
# from trading on the PSE — guarantees placement in the 0–19 AVOID band.
_SUSPENDED_MAX_SCORE = 15

# GraphState key -> ConsolidationResponse sub-score field, used to force
# dimensions with no real data out of the weighted score even if the LLM
# emitted a number for them.
_GAP_SCORE_FIELDS = {
    "price_analysis": "price_score",
    "dividend_analysis": "dividend_score",
    "movement_analysis": "movement_score",
    "valuation_analysis": "valuation_score",
    "controversy_analysis": "controversy_score",
    "sentiment_analysis": "sentiment_score",
}

_GAP_TITLES = {
    "price_analysis": "Price Analysis",
    "dividend_analysis": "Dividend Analysis",
    "movement_analysis": "Price Movement Analysis",
    "valuation_analysis": "Valuation Analysis",
    "controversy_analysis": "Controversy / Risk Analysis",
    "sentiment_analysis": "Sentiment / Global Events Analysis",
}

_STATE_DIM_KEYS = (
    ("price", "Price Analysis", "price_analysis", "price_score"),
    ("dividend", "Dividend Analysis", "dividend_analysis", "dividend_score"),
    ("movement", "Price Movement Analysis", "movement_analysis", "movement_score"),
    ("valuation", "Valuation Analysis", "valuation_analysis", "valuation_score"),
    ("controversy", "Controversy / Risk Analysis", "controversy_analysis", "controversy_score"),
    ("sentiment", "Sentiment / Global Events Analysis", "sentiment_analysis", "sentiment_score"),
)

_TRUNCATION_STOP_REASONS = frozenset({"max_tokens", "length", "model_context_window_exceeded"})


_VERDICT_LINE_REQUEST = (
    "\n\nException to the rules above: finish with one last line that reads exactly "
    "'Verdict: BUY' or 'Verdict: NOT BUY'."
)


class ConsolidatorAgent:
    """Merges all specialist analyses into a single investor-friendly report."""

    def __init__(self, llm: BaseChatModel) -> None:
        self._llm = llm

    def run(self, state: AdvisorState) -> FinalReport:
        prompt = CONSOLIDATION_PROMPT.format(
            symbol=state.symbol,
            today=get_today().isoformat(),
            price_analysis=state.price_analysis.analysis if state.price_analysis else "N/A",
            dividend_analysis=state.dividend_analysis.analysis if state.dividend_analysis else "N/A",
            movement_analysis=state.movement_analysis.analysis if state.movement_analysis else "N/A",
            valuation_analysis=state.valuation_analysis.analysis if state.valuation_analysis else "N/A",
            controversy_analysis=state.controversy_analysis.analysis if state.controversy_analysis else "N/A",
            sentiment_analysis=state.sentiment_analysis.analysis if state.sentiment_analysis else "N/A",
        )

        gap_fields = {_GAP_SCORE_FIELDS[k] for k in state.data_gaps if k in _GAP_SCORE_FIELDS}
        present_score_fields = {
            score_field
            for _, _, state_attr, score_field in _STATE_DIM_KEYS
            if getattr(state, state_attr, None) is not None
        }
        verdict, summary, score, warnings = self._invoke_structured_with_diagnostics(
            prompt,
            gap_fields=gap_fields,
            symbol=state.symbol,
            present_score_fields=present_score_fields,
        )

        # Surface upstream specialist gaps loudly in both logs and report warnings.
        if state.data_gaps:
            logger.warning("Consolidating %s with upstream data_gaps=%s", state.symbol, state.data_gaps)
            for gap_key in state.data_gaps:
                title = _GAP_TITLES.get(gap_key, gap_key)
                specialist = getattr(state, gap_key, None)
                analysis_text = (specialist.analysis if specialist else "") or ""
                if "temporary error" in analysis_text.lower() or "NARRATIVE UNAVAILABLE" in analysis_text.upper():
                    warnings.append(
                        f"{title} encountered a temporary retrieval or AI narration error "
                        "and was excluded from the verdict score."
                    )
                else:
                    warnings.append(f"{title} had no data on record and was excluded from the verdict score.")

        # Detect any specialist section that was provided to the consolidator
        # but omitted from the generated summary (e.g. truncation or model skip).
        parsed_dims = {classify_section_dimension(t) for t, _ in parse_sections(summary or "")} - {None}
        omitted_titles: list[str] = []
        for dim_key, canon_title, state_attr, _ in _STATE_DIM_KEYS:
            specialist = getattr(state, state_attr, None)
            if specialist and (specialist.analysis or "").strip() and dim_key not in parsed_dims:
                omitted_titles.append(canon_title)
        if omitted_titles:
            logger.warning(
                "Consolidated summary for %s omitted specialist section(s): %s",
                state.symbol,
                ", ".join(omitted_titles),
            )
            warnings.append(
                f"Consolidated summary omitted {', '.join(omitted_titles)}; raw specialist output was preserved."
            )

        if self._is_suspended(state):
            if score > _SUSPENDED_MAX_SCORE or verdict != Verdict.NOT_BUY:
                logger.info(
                    "Stock %s is suspended on the PSE — capping score from %d to %d (AVOID) and forcing NOT BUY.",
                    state.symbol,
                    score,
                    min(score, _SUSPENDED_MAX_SCORE),
                )
            score = min(score, _SUSPENDED_MAX_SCORE)
            verdict = Verdict.NOT_BUY

        # Deduplicate warnings while preserving order.
        deduped_warnings = list(dict.fromkeys(w.strip() for w in warnings if w.strip()))

        return FinalReport(
            symbol=state.symbol,
            verdict=verdict,
            summary=summary,
            score=score,
            price_section=state.price_analysis.analysis if state.price_analysis else "",
            dividend_section=state.dividend_analysis.analysis if state.dividend_analysis else "",
            movement_section=state.movement_analysis.analysis if state.movement_analysis else "",
            valuation_section=state.valuation_analysis.analysis if state.valuation_analysis else "",
            controversy_section=state.controversy_analysis.analysis if state.controversy_analysis else "",
            sentiment_section=state.sentiment_analysis.analysis if state.sentiment_analysis else "",
            movement_monthly_prices=(state.movement_analysis.data.monthly_prices if state.movement_analysis else []),
            warnings=deduped_warnings,
        )

    # ------------------------------------------------------------------
    # Structured output (primary) → free-form + regex (fallback)
    # ------------------------------------------------------------------

    def _invoke_structured(self, prompt: str, gap_fields: set[str] | None = None) -> tuple[Verdict, str, int]:
        """Back-compat wrapper returning ``(verdict, summary, score)``."""
        verdict, summary, score, _ = self._invoke_structured_with_diagnostics(prompt, gap_fields=gap_fields)
        return verdict, summary, score

    def _invoke_structured_with_diagnostics(
        self,
        prompt: str,
        gap_fields: set[str] | None = None,
        *,
        symbol: str = "",
        present_score_fields: set[str] | None = None,
    ) -> tuple[Verdict, str, int, list[str]]:
        """Try structured output first; fall back to regex extraction without
        masking runtime parse or token-truncation failures.

        Returns ``(verdict, summary, score, warnings)``.
        """
        issues: list[str] = []
        sym_label = symbol or "unknown"

        # 1. Capability check: isolate build_structured_llm so only genuine
        #    lack of structured-output support falls into the capability path.
        structured_llm = None
        try:
            structured_llm = build_structured_llm(self._llm, ConsolidationResponse)
        except (NotImplementedError, AttributeError, TypeError) as exc:
            logger.warning(
                "Structured output unsupported for %s (%s); falling back to regex verdict extraction.",
                sym_label,
                redact_api_keys(str(exc)),
            )

        # 2. Structured invocation: never mask runtime parse errors or None
        #    returns (e.g. JSON truncated at max_tokens) as "not supported".
        if structured_llm is not None:
            result: Any = None
            try:
                result = structured_llm.invoke([HumanMessage(content=prompt)])
            except Exception as exc:
                if friendly_llm_error(exc):
                    raise
                logger.error(
                    "Structured consolidation failed for %s (%s: %s) — falling back to unstructured output.",
                    sym_label,
                    type(exc).__name__,
                    redact_api_keys(str(exc)),
                    exc_info=(not exception_contains_api_key(exc)),
                )
                issues.append(
                    "Structured consolidation failed (possible model output truncation); "
                    "fallback verdict scoring was used."
                )
                result = None

            if isinstance(result, ConsolidationResponse):
                expected = (present_score_fields or set(_GAP_SCORE_FIELDS.values())) - (gap_fields or set())
                missing_scores = sorted(f for f in expected if getattr(result, f, None) is None)
                if missing_scores:
                    logger.warning(
                        "Consolidator omitted sub-score(s) for %s: %s",
                        sym_label,
                        ", ".join(missing_scores),
                    )

                for field in gap_fields or ():
                    setattr(result, field, None)
                score = self._weighted_score(result)
                if score is None:
                    score = _FALLBACK_BUY_SCORE if result.verdict == Verdict.BUY else _FALLBACK_NOT_BUY_SCORE
                    verdict = result.verdict
                    logger.warning(
                        "Consolidator produced no usable sub-scores for %s; using fallback score %d for verdict %s.",
                        sym_label,
                        score,
                        verdict.value,
                    )
                    issues.append("Per-dimension sub-scores were omitted by the consolidator; fallback score applied.")
                else:
                    verdict = Verdict.BUY if score >= get_settings().buy_score_threshold else Verdict.NOT_BUY
                    if verdict != result.verdict:
                        logger.info(
                            "Derived verdict %s (score=%d) overrides LLM verdict %s.",
                            verdict.value,
                            score,
                            result.verdict.value,
                        )
                logger.info(
                    "Structured output succeeded for %s — verdict=%s score=%d band=%s",
                    sym_label,
                    verdict.value,
                    score,
                    score_band(score),
                )
                return verdict, result.summary, score, issues

            if not issues:
                logger.error(
                    "Structured consolidation for %s returned %s instead of ConsolidationResponse "
                    "(likely truncated at max_tokens) — falling back to unstructured output.",
                    sym_label,
                    type(result).__name__,
                )
                issues.append(
                    "Structured consolidation returned incomplete output (likely token limit reached); "
                    "fallback verdict scoring was used."
                )

        # 3. Unstructured fallback: invoke directly and inspect stop/finish reason.
        #    The prompt bans verdict labels from the prose, so ask for one here.
        response = self._llm.invoke([HumanMessage(content=prompt + _VERDICT_LINE_REQUEST)])
        meta = getattr(response, "response_metadata", None)
        if isinstance(meta, dict):
            stop_reason = meta.get("stop_reason") or meta.get("finish_reason")
            if stop_reason in _TRUNCATION_STOP_REASONS:
                logger.error(
                    "Consolidator output for %s hit model token limit (stop_reason=%s) — summary was truncated.",
                    sym_label,
                    stop_reason,
                )
                issues.append(f"Report generation hit the model output token limit ({stop_reason}) and was truncated.")

        content = message_text(response)
        if not content.strip():
            raise RuntimeError(f"The model returned an empty report for {sym_label}.")
        verdict = self._extract_verdict(content)
        score = _FALLBACK_BUY_SCORE if verdict == Verdict.BUY else _FALLBACK_NOT_BUY_SCORE
        logger.warning(
            "Using unstructured fallback for %s — verdict=%s fallback_score=%d",
            sym_label,
            verdict.value,
            score,
        )
        return verdict, content, score, issues

    @staticmethod
    def _is_suspended(state: AdvisorState) -> bool:
        """True when either controversy or price data marks the stock as suspended."""
        if state.controversy_analysis and state.controversy_analysis.data.is_suspended:
            return True
        return bool(state.price_analysis and state.price_analysis.data.is_suspended)

    @staticmethod
    def _weighted_score(result: ConsolidationResponse) -> int | None:
        """Weighted average of the per-dimension sub-scores, or ``None``.

        Weights come from Settings (env-tunable) and are normalised by
        their sum, so they need not add to exactly 1. Dimensions the LLM
        omitted are skipped (their weight is excluded); if every
        sub-score is missing the caller falls back to a verdict-derived
        score.
        """
        s = get_settings()
        pairs: list[tuple[int | None, float]] = [
            (result.price_score, s.score_weight_price),
            (result.valuation_score, s.score_weight_valuation),
            (result.dividend_score, s.score_weight_dividend),
            (result.movement_score, s.score_weight_movement),
            (result.controversy_score, s.score_weight_controversy),
            (result.sentiment_score, s.score_weight_sentiment),
        ]
        present = [(v, w) for v, w in pairs if v is not None and w > 0]
        total_weight = sum(w for _, w in present)
        if not present or total_weight <= 0:
            return None
        raw = sum(v * w for v, w in present) / total_weight
        return max(0, min(100, round(raw)))

    @staticmethod
    def _extract_verdict(text: str) -> Verdict:
        """Parse the verdict from the LLM consolidation output.

        Strategy (most-specific → least-specific):
        1. Look for the structured verdict pattern the prompt requests:
           ``**Verdict: NOT BUY**`` or ``**Verdict: BUY**``
        2. Fall back to the last upper-case ``NOT BUY`` / ``BUY``. Lower-case
           "buy" is ordinary prose ("wait before you buy"), not a verdict.
        3. Default to NOT_BUY (conservative) if nothing matches.
        """
        # --- 1. Structured verdict line (most reliable) ---
        # Matches:  **Verdict: NOT BUY**  |  **Verdict:** NOT BUY
        #           Verdict: NOT BUY      |  **Verdict: BUY**
        # The colon and the same-line label are required, and the LAST such
        # line wins: "Why This Verdict\n\nBuyers pay…" is a heading followed
        # by prose, not a verdict.
        structured = re.findall(r"\bverdict[*_ \t]*:[*_ \t]*(NOT[ \t]+BUY|BUY)\b", text, re.IGNORECASE)
        if structured:
            return Verdict.NOT_BUY if "NOT" in structured[-1].upper() else Verdict.BUY

        # --- 2. Word-boundary fallback (handles free-form text) ---
        # Search backwards by scanning all matches and taking the last one.
        not_buy_matches = list(re.finditer(r"\bNOT\s+BUY\b", text))
        buy_matches = list(re.finditer(r"\bBUY\b", text))

        if not_buy_matches or buy_matches:
            last_not_buy = not_buy_matches[-1].start() if not_buy_matches else -1
            last_buy = buy_matches[-1].start() if buy_matches else -1

            # If the last "NOT BUY" is at or after the last standalone "BUY",
            # the overall signal is NOT_BUY.  Note: a "NOT BUY" match also
            # contains "BUY", so last_buy >= last_not_buy is common —
            # we need to check whether the last "BUY" *is* part of a "NOT BUY".
            if last_not_buy != -1:
                # Check if the last BUY match is inside the last NOT BUY match
                last_not_buy_end = not_buy_matches[-1].end()
                if last_buy <= last_not_buy_end:
                    return Verdict.NOT_BUY
                # There's a standalone BUY after the last NOT BUY
                return Verdict.BUY

            if last_buy != -1:
                return Verdict.BUY

        # --- 3. Conservative default ---
        return Verdict.NOT_BUY
