"""
Tests for analysis-result email delivery.

Verifies the sender selection (ZeptoMail when a key is set, console otherwise),
the ZeptoMail HTTP contract (payload shape, loud failures), the report email
builder (subject, escaping, report link), and the best-effort hook in the
``analyse_stock`` task path (never fails the task, skips non-email users).
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest
import requests

from ph_stocks_advisor.infra.email import (
    ZEPTOMAIL_URL,
    ConsoleEmailSender,
    EmailSendError,
    ZeptoMailSender,
    build_email_sender,
    build_report_email,
)
from ph_stocks_advisor.web.tasks import _email_report

# ---------------------------------------------------------------------------
# Sender selection
# ---------------------------------------------------------------------------


def test_no_api_key_builds_console_sender() -> None:
    assert isinstance(build_email_sender(None, "from@example.com"), ConsoleEmailSender)
    assert isinstance(build_email_sender("", "from@example.com"), ConsoleEmailSender)


def test_api_key_builds_zeptomail_sender() -> None:
    assert isinstance(build_email_sender("key", "from@example.com"), ZeptoMailSender)


def test_console_sender_logs_instead_of_sending(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="ph_stocks_advisor.infra.email"):
        ConsoleEmailSender().send(to="u@example.com", subject="Hi", html="<b>x</b>")
    assert "u@example.com" in caplog.text
    assert "console mode" in caplog.text


# ---------------------------------------------------------------------------
# ZeptoMail HTTP contract
# ---------------------------------------------------------------------------


def _fake_session(status_code: int, text: str = "") -> MagicMock:
    session = MagicMock(spec=requests.Session)
    session.post.return_value = MagicMock(status_code=status_code, text=text)
    return session


def test_zeptomail_posts_expected_payload() -> None:
    session = _fake_session(201)
    sender = ZeptoMailSender("secret-key", "from@example.com", http=session)
    sender.send(to="u@example.com", subject="TEL analysis", html="<p>hi</p>")

    (url,), kwargs = session.post.call_args
    assert url == ZEPTOMAIL_URL
    assert kwargs["json"] == {
        "from": {"address": "from@example.com"},
        "to": [{"email_address": {"address": "u@example.com"}}],
        "subject": "TEL analysis",
        "htmlbody": "<p>hi</p>",
    }
    assert kwargs["headers"]["authorization"] == "Zoho-enczapikey secret-key"


def test_zeptomail_error_status_raises_with_from_address() -> None:
    sender = ZeptoMailSender("k", "from@example.com", http=_fake_session(500, ""))
    with pytest.raises(EmailSendError, match=r"from='from@example\.com'.*<empty body>"):
        sender.send(to="u@example.com", subject="s", html="h")


def test_zeptomail_network_failure_raises_email_send_error() -> None:
    session = MagicMock(spec=requests.Session)
    session.post.side_effect = requests.ConnectionError("boom")
    sender = ZeptoMailSender("k", "from@example.com", http=session)
    with pytest.raises(EmailSendError, match="unreachable"):
        sender.send(to="u@example.com", subject="s", html="h")


def test_zeptomail_rejection_carries_status_and_body() -> None:
    sender = ZeptoMailSender("k", "from@example.com", http=_fake_session(429, '{"code":"TM_5001"}'))
    with pytest.raises(EmailSendError) as ei:
        sender.send(to="u@example.com", subject="s", html="h")
    assert ei.value.status_code == 429
    assert "TM_5001" in (ei.value.provider_body or "")


def test_email_failure_is_quota_classifier() -> None:
    from ph_stocks_advisor.infra.email import email_failure_is_quota

    assert email_failure_is_quota(EmailSendError("x", status_code=429)) is True
    assert email_failure_is_quota(EmailSendError("... Credit exhausted ...")) is True
    assert email_failure_is_quota(EmailSendError("TM_5001 / LE_102")) is True
    assert email_failure_is_quota(EmailSendError("ZeptoMail unreachable: boom")) is False
    assert email_failure_is_quota(EmailSendError("rejected (500) <empty body>", status_code=500)) is False


# ---------------------------------------------------------------------------
# Report email builder
# ---------------------------------------------------------------------------


def test_report_email_subject_carries_verdict_and_score() -> None:
    subject, html = build_report_email(
        symbol="TEL",
        verdict="BUY",
        score=72,
        summary="Solid dividends.\n\nCheap valuation.",
        report_url="https://app.example.com/report/TEL",
    )
    assert subject == "TEL analysis ready — BUY · score 72/100"
    assert "https://app.example.com/report/TEL" in html
    assert "<p" in html and "Solid dividends." in html and "Cheap valuation." in html


def test_report_email_without_score_omits_score() -> None:
    subject, _ = build_report_email(symbol="TEL", verdict="NOT BUY", score=None, summary="", report_url="u")
    assert subject == "TEL analysis ready — NOT BUY"


def test_report_email_uses_the_apps_five_band_scale() -> None:
    """A scored report shows the band word (like the report page), not the
    binary verdict — a 45 is WAIT even though the stored verdict is NOT BUY."""
    subject, html = build_report_email(symbol="TEL", verdict="NOT BUY", score=45, summary="", report_url="u")
    assert "WAIT" in subject
    assert "NOT BUY" not in subject
    assert "WAIT" in html


def test_report_email_renders_summary_sections_like_the_app() -> None:
    _, html = build_report_email(
        symbol="TEL",
        verdict="BUY",
        score=72,
        summary="**Executive Summary:**\nStrong pick.\n\n**Dividend Analysis:**\n- **Yield**: 5.2%",
        report_url="u",
    )
    assert "Executive Summary" in html
    assert "Dividend Analysis" in html
    assert "<li><strong>Yield</strong>: 5.2%</li>" in html


def test_report_email_escapes_html_in_summary() -> None:
    _, html = build_report_email(
        symbol="TEL",
        verdict="BUY",
        score=60,
        summary="<script>alert(1)</script>",
        report_url="u",
    )
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


# ---------------------------------------------------------------------------
# Task hook (best-effort semantics)
# ---------------------------------------------------------------------------


def test_email_report_skips_users_without_an_address(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = MagicMock()
    monkeypatch.setattr("ph_stocks_advisor.infra.config.get_email_sender", factory)
    _email_report("TEL", "BUY", 70, "summary", "anonymous")
    factory.assert_not_called()


def test_email_report_sends_to_the_requesting_user(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = MagicMock()
    monkeypatch.setattr("ph_stocks_advisor.infra.config.get_email_sender", lambda *a, **k: sender)
    _email_report("TEL", "BUY", 70, "summary", "u@example.com")
    kwargs = sender.send.call_args.kwargs
    assert kwargs["to"] == "u@example.com"
    assert "TEL" in kwargs["subject"]
    assert "/report/TEL" in kwargs["html"]


def test_email_report_never_raises(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    sender = MagicMock()
    sender.send.side_effect = EmailSendError("provider down")
    monkeypatch.setattr("ph_stocks_advisor.infra.config.get_email_sender", lambda *a, **k: sender)
    with caplog.at_level(logging.ERROR, logger="ph_stocks_advisor.web.tasks"):
        _email_report("TEL", "BUY", 70, "summary", "u@example.com")  # must not raise
    assert "Failed to email" in caplog.text


def test_email_report_never_raises_on_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Not just EmailSendError — a bug anywhere in the mail path (builder,
    settings, sender) must be logged, never fail the finished analysis."""
    sender = MagicMock()
    sender.send.side_effect = TypeError("unexpected bug")
    monkeypatch.setattr("ph_stocks_advisor.infra.config.get_email_sender", lambda *a, **k: sender)
    with caplog.at_level(logging.ERROR, logger="ph_stocks_advisor.web.tasks"):
        _email_report("TEL", "BUY", 70, "summary", "u@example.com")  # must not raise
    assert "Failed to email" in caplog.text


def test_email_report_tolerates_a_none_user_id() -> None:
    _email_report("TEL", "BUY", 70, "summary", None)  # type: ignore[arg-type]  # must not raise


# ---------------------------------------------------------------------------
# Code email builders
# ---------------------------------------------------------------------------


def test_login_code_email_formats_one_minute_singular() -> None:
    from ph_stocks_advisor.infra.email import build_login_code_email

    subject, html = build_login_code_email(code="123456", expires_minutes=1)
    assert "123456" in subject
    assert "123456" in html
    assert "1 minute" in html
    assert "1 minutes" not in html
    assert "only be used once" in html


def test_verification_code_email_formats_plural_minutes() -> None:
    from ph_stocks_advisor.infra.email import build_verification_email

    subject, html = build_verification_email(code="654321", expires_minutes=10)
    assert "654321" in subject
    assert "10 minutes" in html
