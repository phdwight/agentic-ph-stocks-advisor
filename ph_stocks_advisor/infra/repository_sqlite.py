"""
SQLite implementation of the report repository.

Used as the default backend for local development.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime

from ph_stocks_advisor.data.models import normalize_symbol
from ph_stocks_advisor.infra.repository import (
    AbstractReportRepository,
    HoldingRecord,
    PortfolioReportRecord,
    ReportRecord,
    UserLlmKeyRecord,
    UserLlmPreferenceRecord,
    UserRecord,
    WebAuthnCredentialRecord,
    normalize_key_owner,
)
from ph_stocks_advisor.infra.repository_mappers import (
    row_to_credential,
    row_to_holding,
    row_to_portfolio_report,
    row_to_report,
    row_to_user,
    row_to_user_llm_key,
    row_to_user_llm_preference,
)
from ph_stocks_advisor.infra.repository_schema import initialize_sqlite_schema

# Identity providers keep the casing the user registered with, while the
# sign-in form lower-cases its input, so compare case-insensitively. An exact
# match wins; otherwise the oldest account does.
_USER_BY_EMAIL_SQL = """
SELECT * FROM users WHERE LOWER(email) = LOWER(?)
ORDER BY CASE WHEN email = ? THEN 0 ELSE 1 END, created_at LIMIT 1
"""


class SQLiteReportRepository(AbstractReportRepository):
    """SQLite-backed repository — great for dev / single-user use."""

    def __init__(self, db_path: str = "reports.db") -> None:
        self._db_path = db_path
        self._local = threading.local()

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # For ":memory:" databases each connection would otherwise see
            # its own private DB. Use the shared-cache URI so all threads
            # see the same in-memory schema and data.
            if self._db_path == ":memory:":
                conn = sqlite3.connect(
                    "file::memory:?cache=shared",
                    uri=True,
                )
            else:
                conn = sqlite3.connect(self._db_path)
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
        elif conn.in_transaction:
            # A write that failed earlier on this thread never committed. Left
            # open, it would hold the database's write lock against everyone.
            conn.rollback()
        return conn

    def initialize(self) -> None:
        initialize_sqlite_schema(self._get_conn())

    def save(self, record: ReportRecord) -> int:
        conn = self._get_conn()
        cursor = conn.execute(
            """
            INSERT INTO reports
                (symbol, verdict, summary, price_section, dividend_section,
                 movement_section, valuation_section, controversy_section,
                 sentiment_section, score, movement_monthly_prices, warnings, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalize_symbol(record.symbol),
                record.verdict,
                record.summary,
                record.price_section,
                record.dividend_section,
                record.movement_section,
                record.valuation_section,
                record.controversy_section,
                record.sentiment_section,
                record.score,
                json.dumps(record.movement_monthly_prices),
                json.dumps(record.warnings),
                record.created_at.isoformat() if record.created_at else datetime.now(tz=UTC).isoformat(),
            ),
        )
        conn.commit()
        record.id = cursor.lastrowid
        return cursor.lastrowid  # type: ignore[return-value]

    def get_by_id(self, record_id: int) -> ReportRecord | None:
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM reports WHERE id = ?", (record_id,)).fetchone()
        return self._row_to_record(row) if row else None

    def get_latest_by_symbol(self, symbol: str) -> ReportRecord | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM reports WHERE symbol = ? ORDER BY created_at DESC LIMIT 1",
            (normalize_symbol(symbol),),
        ).fetchone()
        return self._row_to_record(row) if row else None

    def list_by_symbol(self, symbol: str, limit: int = 10) -> list[ReportRecord]:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM reports WHERE symbol = ? ORDER BY created_at DESC LIMIT ?",
            (normalize_symbol(symbol), limit),
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def list_recent_symbols(self, limit: int = 50) -> list[ReportRecord]:
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT r.* FROM reports r
            INNER JOIN (
                SELECT symbol, MAX(created_at) AS max_ca
                FROM reports GROUP BY symbol
            ) g ON r.symbol = g.symbol AND r.created_at = g.max_ca
            ORDER BY r.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    # ------------------------------------------------------------------
    # Per-user symbol tracking
    # ------------------------------------------------------------------

    def add_user_symbol(self, user_id: str, symbol: str) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            INSERT OR IGNORE INTO user_symbols (user_id, symbol, created_at)
            VALUES (?, ?, ?)
            """,
            (user_id, normalize_symbol(symbol), datetime.now(tz=UTC).isoformat()),
        )
        conn.commit()

    def list_user_symbols(self, user_id: str, limit: int = 50) -> list[ReportRecord]:
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT r.* FROM reports r
            INNER JOIN (
                SELECT symbol, MAX(created_at) AS max_ca
                FROM reports GROUP BY symbol
            ) g ON r.symbol = g.symbol AND r.created_at = g.max_ca
            WHERE r.symbol IN (
                SELECT symbol FROM user_symbols WHERE user_id = ?
            )
            ORDER BY r.created_at DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ------------------------------------------------------------------
    # User persistence
    # ------------------------------------------------------------------

    def save_user(self, user: UserRecord) -> None:
        conn = self._get_conn()
        tid_val = (user.tid or "").strip() or None
        conn.execute(
            """
            INSERT INTO users (oid, name, email, provider, user_type, created_at, last_login_at,
                               disclaimer_version, disclaimer_accepted_at, tid, email_verified)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(oid) DO UPDATE SET
                name          = excluded.name,
                email         = excluded.email,
                provider      = excluded.provider,
                last_login_at = excluded.last_login_at,
                -- Consent is write-once: a later sign-in must never erase or
                -- overwrite the record of what the user originally accepted.
                disclaimer_version     = COALESCE(users.disclaimer_version, excluded.disclaimer_version),
                disclaimer_accepted_at = COALESCE(users.disclaimer_accepted_at, excluded.disclaimer_accepted_at),
                tid                    = COALESCE(users.tid, excluded.tid),
                -- The provider's newest answer wins; a sign-in that carries
                -- none (passkey, emailed code) leaves the stored one alone.
                email_verified         = COALESCE(excluded.email_verified, users.email_verified)
            """,
            (
                user.oid,
                user.name,
                user.email,
                user.provider,
                user.user_type,
                user.created_at.isoformat(),
                user.last_login_at.isoformat() if user.last_login_at else datetime.now(tz=UTC).isoformat(),
                user.disclaimer_version,
                user.disclaimer_accepted_at.isoformat() if user.disclaimer_accepted_at else None,
                tid_val,
                None if user.email_verified is None else int(user.email_verified),
            ),
        )
        conn.commit()

    def get_user(self, oid: str) -> UserRecord | None:
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM users WHERE oid = ?", (oid,)).fetchone()
        return row_to_user(row) if row is not None else None

    def get_user_by_email(self, email: str) -> UserRecord | None:
        conn = self._get_conn()
        row = conn.execute(_USER_BY_EMAIL_SQL, (email, email)).fetchone()
        return row_to_user(row) if row is not None else None

    # ------------------------------------------------------------------
    # WebAuthn / passkey credentials
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_credential(row: sqlite3.Row) -> WebAuthnCredentialRecord:
        return row_to_credential(row)

    def add_webauthn_credential(self, cred: WebAuthnCredentialRecord) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO webauthn_credentials
                (credential_id, user_oid, public_key, sign_count, transports,
                 aaguid, nickname, created_at, last_used_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cred.credential_id,
                cred.user_oid,
                cred.public_key,
                cred.sign_count,
                ",".join(cred.transports),
                cred.aaguid,
                cred.nickname,
                cred.created_at.isoformat(),
                cred.last_used_at.isoformat() if cred.last_used_at else None,
            ),
        )
        conn.commit()

    def get_webauthn_credential(self, credential_id: str) -> WebAuthnCredentialRecord | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM webauthn_credentials WHERE credential_id = ?",
            (credential_id,),
        ).fetchone()
        return self._row_to_credential(row) if row else None

    def list_webauthn_credentials(self, user_oid: str) -> list[WebAuthnCredentialRecord]:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM webauthn_credentials WHERE user_oid = ? ORDER BY created_at DESC",
            (user_oid,),
        ).fetchall()
        return [self._row_to_credential(r) for r in rows]

    def update_webauthn_sign_count(self, credential_id: str, sign_count: int) -> None:
        conn = self._get_conn()
        conn.execute(
            "UPDATE webauthn_credentials SET sign_count = ?, last_used_at = ? WHERE credential_id = ?",
            (sign_count, datetime.now(tz=UTC).isoformat(), credential_id),
        )
        conn.commit()

    def delete_webauthn_credential(self, credential_id: str, user_oid: str) -> None:
        conn = self._get_conn()
        conn.execute(
            "DELETE FROM webauthn_credentials WHERE credential_id = ? AND user_oid = ?",
            (credential_id, user_oid),
        )
        conn.commit()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ReportRecord:
        return row_to_report(row)

    # ------------------------------------------------------------------
    # Holdings
    # ------------------------------------------------------------------

    def save_holding(self, holding: HoldingRecord) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO holdings (user_id, symbol, shares, avg_cost, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, symbol) DO UPDATE SET
                shares     = excluded.shares,
                avg_cost   = excluded.avg_cost,
                updated_at = excluded.updated_at
            """,
            (
                holding.user_id,
                normalize_symbol(holding.symbol),
                holding.shares,
                holding.avg_cost,
                holding.updated_at.isoformat(),
            ),
        )
        conn.commit()

    def get_holding(self, user_id: str, symbol: str) -> HoldingRecord | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM holdings WHERE user_id = ? AND symbol = ?",
            (user_id, normalize_symbol(symbol)),
        ).fetchone()
        return row_to_holding(row) if row is not None else None

    def delete_holding(self, user_id: str, symbol: str) -> None:
        conn = self._get_conn()
        conn.execute(
            "DELETE FROM holdings WHERE user_id = ? AND symbol = ?",
            (user_id, normalize_symbol(symbol)),
        )
        conn.commit()

    def list_holdings(self, user_id: str) -> list[HoldingRecord]:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM holdings WHERE user_id = ? ORDER BY symbol",
            (user_id,),
        ).fetchall()
        return [row_to_holding(r) for r in rows]

    # ------------------------------------------------------------------
    # Portfolio reports
    # ------------------------------------------------------------------

    def save_portfolio_report(self, record: PortfolioReportRecord) -> int:
        conn = self._get_conn()
        cursor = conn.execute(
            """
            INSERT INTO portfolio_reports
                (user_id, symbol, shares, avg_cost, analysis,
                 base_report_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.user_id,
                normalize_symbol(record.symbol),
                record.shares,
                record.avg_cost,
                record.analysis,
                record.base_report_id,
                record.created_at.isoformat() if record.created_at else datetime.now(tz=UTC).isoformat(),
            ),
        )
        conn.commit()
        record.id = cursor.lastrowid
        return cursor.lastrowid  # type: ignore[return-value]

    def get_portfolio_report(
        self,
        user_id: str,
        symbol: str,
    ) -> PortfolioReportRecord | None:
        conn = self._get_conn()
        row = conn.execute(
            """
            SELECT * FROM portfolio_reports
            WHERE user_id = ? AND symbol = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (user_id, normalize_symbol(symbol)),
        ).fetchone()
        return row_to_portfolio_report(row) if row is not None else None

    # ------------------------------------------------------------------
    # Per-user LLM API keys & provider preferences (BYOK)
    # ------------------------------------------------------------------

    def save_user_llm_key(self, record: UserLlmKeyRecord, *, activate: bool = False) -> None:
        conn = self._get_conn()
        owner = normalize_key_owner(record.user_id)
        provider = record.provider.strip().lower()
        if not owner or not provider or not (record.encrypted_key or "").strip():
            raise ValueError("user_id, provider, and encrypted_key must not be empty.")
        updated = record.updated_at.isoformat() if record.updated_at else datetime.now(tz=UTC).isoformat()
        try:
            conn.execute(
                """
                INSERT INTO user_llm_keys (user_id, provider, encrypted_key, key_hint, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, provider) DO UPDATE SET
                    encrypted_key = excluded.encrypted_key,
                    key_hint      = excluded.key_hint,
                    updated_at    = excluded.updated_at
                """,
                (owner, provider, record.encrypted_key, record.key_hint, updated),
            )
            if activate:
                conn.execute(
                    """
                    INSERT INTO user_llm_preferences (user_id, active_provider, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        active_provider = excluded.active_provider,
                        updated_at      = excluded.updated_at
                    """,
                    (owner, provider, updated),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def get_user_llm_key(self, user_id: str, provider: str) -> UserLlmKeyRecord | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM user_llm_keys WHERE user_id = ? AND provider = ?",
            (normalize_key_owner(user_id), (provider or "").strip().lower()),
        ).fetchone()
        return row_to_user_llm_key(row) if row is not None else None

    def list_user_llm_keys(self, user_id: str) -> list[UserLlmKeyRecord]:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM user_llm_keys WHERE user_id = ? ORDER BY provider",
            (normalize_key_owner(user_id),),
        ).fetchall()
        return [row_to_user_llm_key(r) for r in rows]

    def delete_user_llm_key(self, user_id: str, provider: str) -> None:
        conn = self._get_conn()
        owner = normalize_key_owner(user_id)
        norm_provider = (provider or "").strip().lower()
        updated = datetime.now(tz=UTC).isoformat()
        try:
            conn.execute(
                "DELETE FROM user_llm_keys WHERE user_id = ? AND provider = ?",
                (owner, norm_provider),
            )
            conn.execute(
                """
                UPDATE user_llm_preferences
                SET active_provider = NULL, updated_at = ?
                WHERE user_id = ? AND active_provider = ?
                """,
                (updated, owner, norm_provider),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def get_user_llm_preference(self, user_id: str) -> UserLlmPreferenceRecord | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM user_llm_preferences WHERE user_id = ?",
            (normalize_key_owner(user_id),),
        ).fetchone()
        return row_to_user_llm_preference(row) if row is not None else None

    def save_user_llm_preference(self, pref: UserLlmPreferenceRecord, *, require_key: bool = False) -> bool:
        conn = self._get_conn()
        owner = normalize_key_owner(pref.user_id)
        if not owner:
            raise ValueError("user_id must not be empty.")
        active = (pref.active_provider or "").strip().lower() or None
        updated = pref.updated_at.isoformat() if pref.updated_at else datetime.now(tz=UTC).isoformat()
        try:
            if active is not None and require_key:
                cur = conn.execute(
                    """
                    INSERT INTO user_llm_preferences (user_id, active_provider, updated_at)
                    SELECT ?, ?, ?
                    WHERE EXISTS (
                        SELECT 1 FROM user_llm_keys
                        WHERE user_id = ? AND provider = ?
                          AND TRIM(encrypted_key, ' ' || char(9) || char(10) || char(13) || char(11) || char(12)) != ''
                    )
                    ON CONFLICT(user_id) DO UPDATE SET
                        active_provider = excluded.active_provider,
                        updated_at      = excluded.updated_at
                    """,
                    (owner, active, updated, owner, active),
                )
                changed = cur.rowcount > 0
                conn.commit()
                return changed
            conn.execute(
                """
                INSERT INTO user_llm_preferences (user_id, active_provider, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    active_provider = excluded.active_provider,
                    updated_at      = excluded.updated_at
                """,
                (owner, active, updated),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise

    def get_active_user_llm_provider(self, user_id: str) -> str | None:
        owner = normalize_key_owner(user_id)
        if not owner:
            return None
        conn = self._get_conn()
        row = conn.execute(
            """
            SELECT p.active_provider
            FROM user_llm_preferences p
            INNER JOIN user_llm_keys k
                ON k.user_id = p.user_id AND k.provider = p.active_provider
            WHERE p.user_id = ? AND p.active_provider IS NOT NULL
                AND TRIM(k.encrypted_key, ' ' || char(9) || char(10) || char(13) || char(11) || char(12)) != ''
            """,
            (owner,),
        ).fetchone()
        if row is None or not row["active_provider"]:
            return None
        return str(row["active_provider"])
