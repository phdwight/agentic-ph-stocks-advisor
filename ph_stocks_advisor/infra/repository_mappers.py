"""Shared database row-to-record mappers for SQLite and PostgreSQL repositories."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from ph_stocks_advisor.infra.repository import (
    HoldingRecord,
    PortfolioReportRecord,
    ReportRecord,
    UserLlmKeyRecord,
    UserLlmPreferenceRecord,
    UserRecord,
    WebAuthnCredentialRecord,
)


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    """Safely read an optional column across sqlite3.Row, DictRow, and dict."""
    if isinstance(row, sqlite3.Row) or (hasattr(row, "keys") and not hasattr(row, "get")):
        return row[key] if key in row.keys() else default  # noqa: SIM118
    if hasattr(row, "get"):
        return row.get(key, default)
    return row[key]


def _parse_datetime(value: datetime | str | None) -> datetime | None:
    """Return a datetime from either a native datetime object or an ISO string."""
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _require_datetime(value: datetime | str) -> datetime:
    """Normalize a required timestamp column across SQLite (TEXT) and Postgres."""
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def row_to_report(row: Any) -> ReportRecord:
    """Convert a database row into a :class:`ReportRecord`."""
    raw_prices = _row_get(row, "movement_monthly_prices", None)
    if isinstance(raw_prices, str):
        monthly_prices = json.loads(raw_prices) if raw_prices else []
    elif raw_prices:
        monthly_prices = list(raw_prices)
    else:
        monthly_prices = []

    raw_warnings = _row_get(row, "warnings", None)
    if isinstance(raw_warnings, str):
        warnings = json.loads(raw_warnings) if raw_warnings else []
    elif raw_warnings:
        warnings = list(raw_warnings)
    else:
        warnings = []

    return ReportRecord(
        id=row["id"],
        symbol=row["symbol"],
        verdict=row["verdict"],
        summary=row["summary"],
        price_section=row["price_section"],
        dividend_section=row["dividend_section"],
        movement_section=row["movement_section"],
        valuation_section=row["valuation_section"],
        controversy_section=row["controversy_section"],
        sentiment_section=_row_get(row, "sentiment_section", "") or "",
        score=_row_get(row, "score", None),
        movement_monthly_prices=monthly_prices,
        warnings=warnings,
        created_at=_require_datetime(row["created_at"]),
    )


def _optional_bool(value: Any) -> bool | None:
    """SQLite stores booleans as 0/1; keep NULL as "unknown"."""
    return None if value is None else bool(value)


def row_to_user(row: Any) -> UserRecord:
    """Convert a database row into a :class:`UserRecord`."""
    return UserRecord(
        oid=row["oid"],
        name=row["name"],
        email=row["email"],
        provider=row["provider"],
        user_type=row["user_type"],
        disclaimer_version=_row_get(row, "disclaimer_version", None),
        disclaimer_accepted_at=_parse_datetime(_row_get(row, "disclaimer_accepted_at", None)),
        tid=_row_get(row, "tid", None),
        email_verified=_optional_bool(_row_get(row, "email_verified", None)),
        created_at=_require_datetime(row["created_at"]),
        last_login_at=_require_datetime(row["last_login_at"]),
    )


def row_to_credential(row: Any) -> WebAuthnCredentialRecord:
    """Convert a database row into a :class:`WebAuthnCredentialRecord`."""
    raw_transports = row["transports"]
    if isinstance(raw_transports, str):
        transports = raw_transports.split(",") if raw_transports else []
    elif raw_transports:
        transports = list(raw_transports)
    else:
        transports = []

    return WebAuthnCredentialRecord(
        credential_id=row["credential_id"],
        user_oid=row["user_oid"],
        public_key=row["public_key"],
        sign_count=row["sign_count"],
        transports=transports,
        aaguid=row["aaguid"],
        nickname=row["nickname"],
        created_at=_require_datetime(row["created_at"]),
        last_used_at=_parse_datetime(row["last_used_at"]),
    )


def row_to_holding(row: Any) -> HoldingRecord:
    """Convert a database row into a :class:`HoldingRecord`."""
    return HoldingRecord(
        user_id=row["user_id"],
        symbol=row["symbol"],
        shares=row["shares"],
        avg_cost=row["avg_cost"],
        updated_at=_require_datetime(row["updated_at"]),
    )


def row_to_portfolio_report(row: Any) -> PortfolioReportRecord:
    """Convert a database row into a :class:`PortfolioReportRecord`."""
    return PortfolioReportRecord(
        id=row["id"],
        user_id=row["user_id"],
        symbol=row["symbol"],
        shares=row["shares"],
        avg_cost=row["avg_cost"],
        analysis=row["analysis"],
        base_report_id=row["base_report_id"],
        created_at=_require_datetime(row["created_at"]),
    )


def row_to_user_llm_key(row: Any) -> UserLlmKeyRecord:
    """Convert a database row into a :class:`UserLlmKeyRecord`."""
    return UserLlmKeyRecord(
        user_id=row["user_id"],
        provider=row["provider"],
        encrypted_key=row["encrypted_key"],
        key_hint=_row_get(row, "key_hint", "") or "",
        updated_at=_require_datetime(row["updated_at"]),
    )


def row_to_user_llm_preference(row: Any) -> UserLlmPreferenceRecord:
    """Convert a database row into a :class:`UserLlmPreferenceRecord`."""
    return UserLlmPreferenceRecord(
        user_id=row["user_id"],
        active_provider=_row_get(row, "active_provider", None),
        updated_at=_require_datetime(row["updated_at"]),
    )
