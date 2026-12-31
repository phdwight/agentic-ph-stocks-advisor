"""Configuration and command-line behaviour that must survive odd environments."""

from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from ph_stocks_advisor.agents.messages import message_text
from ph_stocks_advisor.data.models import FinalReport, Verdict
from ph_stocks_advisor.export.formatter import export_cli
from ph_stocks_advisor.export.html import HtmlFormatter
from ph_stocks_advisor.infra.config import _env
from ph_stocks_advisor.infra.repository import ReportRecord
from ph_stocks_advisor.infra.repository_sqlite import SQLiteReportRepository


@pytest.mark.parametrize("raw", [None, "", "  ", "NOTSET"])
def test_placeholder_values_fall_back_to_the_default(monkeypatch, raw):
    """Compose forwards blanks and the Azure template stores NOTSET."""
    monkeypatch.delenv("SOME_SETTING", raising=False)
    if raw is not None:
        monkeypatch.setenv("SOME_SETTING", raw)
    assert _env("SOME_SETTING", "fallback") == "fallback"


def test_block_style_llm_replies_are_flattened_to_text():
    reply = AIMessage(content=[{"type": "text", "text": "Solid "}, {"type": "thinking", "thinking": "x"}, "yield."])
    assert message_text(reply) == "Solid yield."


def _open(path: str) -> None:
    repo = SQLiteReportRepository(path)
    repo.initialize()
    repo.close()


def test_old_sqlite_database_gains_the_newer_columns(tmp_path):
    """Databases created before these columns existed must keep working."""
    path = str(tmp_path / "old.db")
    _open(path)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE reports DROP COLUMN sentiment_section")
        conn.execute("ALTER TABLE users DROP COLUMN user_type")
    conn.close()

    _open(path)

    with sqlite3.connect(path) as conn:
        reports = {row[1] for row in conn.execute("PRAGMA table_info(reports)")}
        users = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    conn.close()
    assert "sentiment_section" in reports
    assert "user_type" in users


def test_each_format_gets_its_own_file_when_one_output_path_is_given(tmp_path, monkeypatch):
    from ph_stocks_advisor import main as cli

    report = FinalReport(symbol="TEL", verdict=Verdict.BUY, summary="ok")
    monkeypatch.setattr(sys, "argv", ["ph-advisor", "TEL", "--pdf", "--html", "-o", str(tmp_path / "new" / "tel.pdf")])
    with (
        patch.object(cli, "run_analysis", return_value={"final_report": report}),
        patch.object(cli, "get_repository", return_value=MagicMock()),
    ):
        cli.main()
    assert (tmp_path / "new" / "tel.pdf").read_bytes().startswith(b"%PDF-")
    assert (tmp_path / "new" / "tel.html").read_text(encoding="utf-8").startswith("<!DOCTYPE html>")


def test_standalone_export_honours_the_output_directory(tmp_path, monkeypatch):
    repo = MagicMock()
    repo.get_latest_by_symbol.return_value = ReportRecord.from_final_report(
        FinalReport(symbol="TEL", verdict=Verdict.BUY, summary="ok")
    )
    monkeypatch.setattr(sys, "argv", ["ph-advisor-html", "TEL"])
    with (
        patch("ph_stocks_advisor.export.formatter.get_repository", return_value=repo),
        patch("ph_stocks_advisor.export.formatter.get_settings") as settings,
    ):
        settings.return_value.output_dir = str(tmp_path / "exports")
        settings.return_value.timezone = "Asia/Manila"
        export_cli(HtmlFormatter())
    assert (tmp_path / "exports" / "TEL_report.html").exists()


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_gives_the_mcp_server_the_web_search_key(name):
    """Web search runs inside the MCP container, not in the worker."""
    text = (Path(__file__).parent.parent / name).read_text(encoding="utf-8")
    mcp_block = text.split("\n  mcp:\n")[1].split("\n  web:\n")[0]
    assert "TAVILY_API_KEY:" in mcp_block


def test_blank_model_reply_is_an_error_not_an_empty_section():
    from ph_stocks_advisor.agents.specialists import _invoke_llm

    llm = MagicMock()
    llm.invoke.return_value = AIMessage(content=[{"type": "thinking", "thinking": "hmm"}])
    with pytest.raises(RuntimeError, match="empty reply"):
        _invoke_llm(llm, "prompt")


def test_manila_times_are_labelled_pht():
    from ph_stocks_advisor.export.formatter import format_timestamp

    stamp = format_timestamp(datetime(2026, 12, 30, 23, 0, tzinfo=UTC))
    assert stamp == "December 31, 2026 07:00:00 AM PHT"


def test_pdf_export_draws_tables_and_keeps_minus_signs():
    from ph_stocks_advisor.export import pdf

    assert pdf._sanitize("−5.2% ≥ non‑core ₱12") == "-5.2% >= non-core PHP 12"
    body = "| Metric | Value |\n|---|---|\n| Price | ₱12.50 |\n\n- point"
    doc = pdf._ReportPDF("X", "BUY")
    doc.add_page()
    with (
        patch.object(doc, "multi_cell", wraps=doc.multi_cell) as plain,
        patch.object(doc, "table", wraps=doc.table) as table,
    ):
        pdf._write_section(doc, "Executive Summary", body)
    assert table.call_count == 1
    assert not any("|" in str(c.args) for c in plain.call_args_list)


def test_pdf_table_with_a_page_long_cell_is_written_as_text():
    """fpdf2 raises when a table row is taller than a page; the export must still succeed."""
    from ph_stocks_advisor.export import pdf

    header = "|" + "|".join(f"H{i}" for i in range(8)) + "|"
    row = "|" + "|".join(["x"] * 7) + "|" + "long note " * 400 + "|"
    doc = pdf._ReportPDF("X", "BUY")
    doc.add_page()
    pdf._write_section(doc, "News", f"### Sub\n{header}\n{'|---' * 8}|\n{row}")
    assert doc.output()


def test_empty_first_header_cell_does_not_shift_the_columns():
    from ph_stocks_advisor.export.html import _body_to_html

    out = _body_to_html("||2023|2024|\n|---|---|---|\n|Revenue|10|20|")
    assert "<th></th><th>2023</th><th>2024</th>" in out.replace("\n", "")
