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


def test_oversized_request_body_is_refused_before_it_is_parsed(monkeypatch):
    from ph_stocks_advisor.infra.config import get_settings
    from ph_stocks_advisor.web.app import _MAX_REQUEST_BYTES, create_app

    get_settings.cache_clear()
    try:
        client = create_app().test_client()
        big = "x" * (_MAX_REQUEST_BYTES + 1)
        assert client.post("/analyse", data={"symbol": big}).status_code == 413
    finally:
        get_settings.cache_clear()


def test_worker_waits_for_redis_instead_of_falling_back_to_cookie_sessions(monkeypatch):
    """One worker on cookie sessions beside Redis-session siblings signs users in and out at random."""
    import ph_stocks_advisor.web.app as app_mod
    from ph_stocks_advisor.infra.config import get_settings

    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(app_mod.time, "sleep", lambda _seconds: None)
    flaky = MagicMock()
    flaky.ping.side_effect = [ConnectionError("refused"), ConnectionError("refused"), True]
    unreachable = MagicMock()
    unreachable.ping.side_effect = ConnectionError("refused")
    get_settings.cache_clear()
    settings = get_settings()
    settings.google_client_id = "client-id"  # sign-in on
    settings.flask_secret_key = "k" * 40
    try:
        # It waits for Redis (raising would make Gunicorn stop every worker) …
        with patch("ph_stocks_advisor.infra.config.get_redis_raw", return_value=flaky):
            app = app_mod.create_app()
        assert flaky.ping.call_count == 3
        assert app.config["SESSION_TYPE"] == "redis"
        # … but without a configured Redis URL (plain local development) it falls back.
        monkeypatch.delenv("REDIS_URL")
        with patch("ph_stocks_advisor.infra.config.get_redis_raw", return_value=unreachable):
            assert app_mod.create_app().config.get("SESSION_TYPE") != "redis"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(("raw", "clean"), [(" tel.ps ", "TEL"), ("2go", "2GO"), ("A\x00B", ""), ("A B", ""), ("", "")])
def test_symbols_are_normalised_or_rejected(raw, clean):
    from ph_stocks_advisor.data.models import normalize_symbol

    assert normalize_symbol(raw) == clean


def test_summary_that_mentions_a_gap_is_not_itself_flagged_as_having_no_data():
    from ph_stocks_advisor.export.formatter import inspect_report_sections

    summary = (
        "**Executive Summary**\nDividend data unavailable for 2025.\n\n"
        "**Dividend Analysis**\nDATA UNAVAILABLE: TEL has no dividend history or data on record.\n\n"
        "**Why This Verdict**\n- Computed without the dividend dimension (data unavailable)."
    )
    report = FinalReport(symbol="TEL", verdict=Verdict.BUY, summary=summary, score=70)
    inspection = inspect_report_sections(ReportRecord.from_final_report(report))
    status = {section.title: section.status for section in inspection.sections}
    assert status["Executive Summary"] == status["Why This Verdict"] == "complete"
    assert status["Dividend Analysis"] == "no-data"
    assert not any(w.startswith(("Executive Summary", "Why This Verdict")) for w in inspection.warnings)


def test_sentence_starting_and_ending_in_bold_is_not_a_heading():
    from ph_stocks_advisor.export.formatter import parse_sections

    text = "**Executive Summary**\n**TEL** trades at ₱1,250, close to its **fair value of ₱1,300**\nMore text."
    sections = parse_sections(text)
    assert [title for title, _ in sections] == ["Executive Summary"]
    assert "fair value of ₱1,300" in sections[0][1]


def test_export_by_id_is_named_after_the_report_it_holds(tmp_path, monkeypatch):
    other = FinalReport(symbol="SM", verdict=Verdict.BUY, summary="**Executive Summary**\nok", score=70)
    record = ReportRecord.from_final_report(other)
    record.id = 8
    record.created_at = datetime.now(UTC)
    repo = MagicMock()
    repo.get_by_id.return_value = record
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OUTPUT_DIR", raising=False)
    monkeypatch.setattr(sys, "argv", ["ph-advisor-html", "TEL", "--id", "8"])
    from ph_stocks_advisor.infra.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    settings.output_dir = str(tmp_path)
    try:
        with patch("ph_stocks_advisor.export.formatter.get_repository", return_value=repo):
            export_cli(HtmlFormatter())
    finally:
        get_settings.cache_clear()
    assert [p.name for p in tmp_path.iterdir()] == ["SM_report.html"]


def test_unknown_database_backend_is_an_error_not_sqlite():
    import ph_stocks_advisor.infra.config as cfg

    settings = cfg.Settings()
    settings.db_backend = "postgresql"
    cfg._reset_repository()
    try:
        with pytest.raises(ValueError, match="DB_BACKEND"):
            cfg.get_repository(settings)
    finally:
        cfg._reset_repository()


def test_key_redaction_leaves_ordinary_words_alone():
    from ph_stocks_advisor.infra.user_keys import redact_api_keys

    assert redact_api_keys("risk-adjusted-returns and task-management-system") == (
        "risk-adjusted-returns and task-management-system"
    )
    assert redact_api_keys("key=sk-proj-abcdefgh12345678") == "key=[redacted-api-key]"


def test_failed_sqlite_write_does_not_keep_the_write_lock(tmp_path):
    from ph_stocks_advisor.infra.repository import WebAuthnCredentialRecord

    repo = SQLiteReportRepository(str(tmp_path / "lock.db"))
    repo.initialize()
    cred = WebAuthnCredentialRecord(credential_id="c", user_oid="u", public_key="k", sign_count=0, transports=[])
    repo.add_webauthn_credential(cred)
    with pytest.raises(sqlite3.IntegrityError):
        repo.add_webauthn_credential(cred)
    repo.get_webauthn_credential("c")  # the next use of this thread's connection
    other = sqlite3.connect(str(tmp_path / "lock.db"), timeout=0.2)
    other.execute("INSERT INTO user_symbols (user_id, symbol, created_at) VALUES ('a', 'TEL', 'now')")
    other.commit()
    other.close()
    repo.close()
