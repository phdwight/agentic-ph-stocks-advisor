"""
PostgreSQL implementation of the report repository.

Used in production environments.  Requires `psycopg2` (or `psycopg2-binary`).

Uses a **thread-safe connection pool** (``psycopg2.pool.ThreadedConnectionPool``)
so multiple Gunicorn threads / Celery workers share a bounded set of
database connections instead of opening one per request.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime

import psycopg2  # type: ignore[import-untyped]
import psycopg2.extras  # type: ignore[import-untyped]
import psycopg2.pool  # type: ignore[import-untyped]

from ph_stocks_advisor.data.models import normalize_symbol
from ph_stocks_advisor.infra.config import _env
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
from ph_stocks_advisor.infra.repository_schema import initialize_postgres_schema

logger = logging.getLogger(__name__)


# Identity providers keep the casing the user registered with, while the
# sign-in form lower-cases its input, so compare case-insensitively. An exact
# match wins; otherwise the oldest account does.
_USER_BY_EMAIL_SQL = """
SELECT * FROM users WHERE LOWER(email) = LOWER(%s)
ORDER BY CASE WHEN email = %s THEN 0 ELSE 1 END, created_at LIMIT 1
"""


class PostgresReportRepository(AbstractReportRepository):
    """PostgreSQL-backed repository with thread-safe connection pooling.

    Connections are borrowed from a ``ThreadedConnectionPool`` for each
    operation and returned immediately after use, keeping the total
    connection count bounded regardless of how many Gunicorn workers or
    threads are active.

    Pool size is configurable via environment variables:

    * ``PG_POOL_MIN`` — minimum idle connections (default: 2)
    * ``PG_POOL_MAX`` — maximum connections   (default: 5)
    """

    def __init__(
        self,
        dsn: str,
        *,
        min_conn: int | None = None,
        max_conn: int | None = None,
    ) -> None:
        self._dsn = dsn
        self._min_conn = min_conn or int(_env("PG_POOL_MIN", "2"))
        self._max_conn = max_conn or int(_env("PG_POOL_MAX", "5"))
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None

    def _get_pool(self) -> psycopg2.pool.ThreadedConnectionPool:
        """Lazily create the connection pool on first use."""
        if self._pool is None or self._pool.closed:
            self._pool = psycopg2.pool.ThreadedConnectionPool(
                self._min_conn,
                self._max_conn,
                self._dsn,
            )
            logger.info(
                "PostgreSQL connection pool created (min=%d, max=%d).",
                self._min_conn,
                self._max_conn,
            )
        return self._pool

    def _is_conn_alive(self, conn: psycopg2.extensions.connection) -> bool:
        """Cheaply test whether a pooled connection is still usable.

        PostgreSQL servers (and intermediate proxies) may close idle
        connections after a timeout, causing the next operation to raise
        ``OperationalError('server closed the connection unexpectedly')``.
        We probe with ``SELECT 1`` and return ``False`` for any failure
        so the caller can recycle the connection.
        """
        if conn.closed:
            return False
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            # Reset any leftover transaction state from the probe so the
            # caller starts cleanly.
            conn.rollback()
            return True
        except psycopg2.Error:
            return False

    @contextmanager
    def _conn(self) -> Generator[psycopg2.extensions.connection]:
        """Borrow a connection from the pool, auto-return on exit.

        Validates the connection before yielding it and recycles dead
        connections so callers never see a stale socket.  If the caller
        raises an :class:`OperationalError` (indicating the connection
        died mid-request), the connection is closed instead of being
        returned to the pool.
        """
        pool = self._get_pool()

        # Borrow a live connection, replacing any dead ones we find.
        # Bound the retry loop to ``max_conn`` so we cannot spin forever
        # in the unlikely event the entire pool is poisoned.
        conn: psycopg2.extensions.connection | None = None
        for _ in range(max(self._max_conn, 1)):
            candidate = pool.getconn()
            if self._is_conn_alive(candidate):
                conn = candidate
                break
            logger.warning(
                "Discarding dead PostgreSQL connection from pool; the server likely closed it.",
            )
            try:
                pool.putconn(candidate, close=True)
            except Exception:
                logger.debug("Failed returning dead connection to pool.", exc_info=True)
        if conn is None:
            # Last resort: try one more checkout without the liveness
            # probe; the caller's error handling will surface a clear
            # exception if it is also dead.
            conn = pool.getconn()
        assert conn is not None  # noqa: S101 - narrow type for static checkers

        broken = False
        try:
            yield conn
        except psycopg2.OperationalError, psycopg2.InterfaceError:
            # Connection died mid-request (server closed socket, network
            # blip, or it was already closed).  Don't return it to the pool.
            broken = True
            raise
        except psycopg2.Error:
            # Roll back so the next borrower doesn't inherit an aborted
            # transaction; the connection itself is still usable.
            with contextlib.suppress(psycopg2.Error):
                conn.rollback()
            raise
        finally:
            try:
                pool.putconn(conn, close=bool(broken or conn.closed))
            except Exception:
                logger.debug("Failed returning connection to pool.", exc_info=True)

    def initialize(self) -> None:
        with self._conn() as conn:
            initialize_postgres_schema(conn)

    def save(self, record: ReportRecord) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO reports
                        (symbol, verdict, summary, price_section, dividend_section,
                         movement_section, valuation_section, controversy_section,
                         sentiment_section, score, movement_monthly_prices, warnings, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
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
                        record.created_at or datetime.now(tz=UTC),
                    ),
                )
                row = cur.fetchone()
                record_id: int = row[0]  # type: ignore[index]
            conn.commit()
            record.id = record_id
            return record_id

    def get_by_id(self, record_id: int) -> ReportRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute("SELECT * FROM reports WHERE id = %s", (record_id,))
                row = cur.fetchone()
            return self._row_to_record(row) if row else None

    def get_latest_by_symbol(self, symbol: str) -> ReportRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM reports WHERE symbol = %s ORDER BY created_at DESC LIMIT 1",
                    (normalize_symbol(symbol),),
                )
                row = cur.fetchone()
            return self._row_to_record(row) if row else None

    def list_by_symbol(self, symbol: str, limit: int = 10) -> list[ReportRecord]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM reports WHERE symbol = %s ORDER BY created_at DESC LIMIT %s",
                    (normalize_symbol(symbol), limit),
                )
                rows = cur.fetchall()
            return [self._row_to_record(r) for r in rows]

    def list_recent_symbols(self, limit: int = 50) -> list[ReportRecord]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    """
                    SELECT DISTINCT ON (symbol) *
                    FROM reports
                    ORDER BY symbol, created_at DESC
                    """,
                )
                all_rows = cur.fetchall()
            # Sort by created_at descending across symbols, then apply limit
            all_rows.sort(key=lambda r: r["created_at"], reverse=True)
            return [self._row_to_record(r) for r in all_rows[:limit]]

    # ------------------------------------------------------------------
    # Per-user symbol tracking
    # ------------------------------------------------------------------

    def add_user_symbol(self, user_id: str, symbol: str) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_symbols (user_id, symbol)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id, symbol) DO NOTHING
                    """,
                    (user_id, normalize_symbol(symbol)),
                )
            conn.commit()

    def list_user_symbols(self, user_id: str, limit: int = 50) -> list[ReportRecord]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    """
                    SELECT DISTINCT ON (r.symbol) r.*
                    FROM reports r
                    WHERE r.symbol IN (
                        SELECT symbol FROM user_symbols WHERE user_id = %s
                    )
                    ORDER BY r.symbol, r.created_at DESC
                    """,
                    (user_id,),
                )
                all_rows = cur.fetchall()
            all_rows.sort(key=lambda r: r["created_at"], reverse=True)
            return [self._row_to_record(r) for r in all_rows[:limit]]

    def close(self) -> None:
        """Close all pooled connections and release resources."""
        if self._pool and not self._pool.closed:
            self._pool.closeall()
            self._pool = None

    # ------------------------------------------------------------------
    # User persistence
    # ------------------------------------------------------------------

    def save_user(self, user: UserRecord) -> None:
        tid_val = (user.tid or "").strip() or None
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (oid, name, email, provider, user_type, created_at, last_login_at,
                                       disclaimer_version, disclaimer_accepted_at, tid, email_verified)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (oid) DO UPDATE SET
                        name          = EXCLUDED.name,
                        email         = EXCLUDED.email,
                        provider      = EXCLUDED.provider,
                        last_login_at = EXCLUDED.last_login_at,
                        -- Consent is write-once: a later sign-in must never
                        -- erase the record of what the user originally accepted.
                        disclaimer_version     = COALESCE(users.disclaimer_version, EXCLUDED.disclaimer_version),
                        disclaimer_accepted_at = COALESCE(
                            users.disclaimer_accepted_at, EXCLUDED.disclaimer_accepted_at
                        ),
                        tid                    = COALESCE(users.tid, EXCLUDED.tid),
                        -- The provider's newest answer wins; a sign-in that
                        -- carries none leaves the stored one alone.
                        email_verified         = COALESCE(EXCLUDED.email_verified, users.email_verified)
                    """,
                    (
                        user.oid,
                        user.name,
                        user.email,
                        user.provider,
                        user.user_type,
                        user.created_at,
                        user.last_login_at or datetime.now(tz=UTC),
                        user.disclaimer_version,
                        user.disclaimer_accepted_at,
                        tid_val,
                        user.email_verified,
                    ),
                )
            conn.commit()

    def get_user(self, oid: str) -> UserRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute("SELECT * FROM users WHERE oid = %s", (oid,))
                row = cur.fetchone()
            return row_to_user(row) if row is not None else None

    def get_user_by_email(self, email: str) -> UserRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(_USER_BY_EMAIL_SQL, (email, email))
                row = cur.fetchone()
            return row_to_user(row) if row is not None else None

    # ------------------------------------------------------------------
    # WebAuthn / passkey credentials
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_credential(row) -> WebAuthnCredentialRecord:
        return row_to_credential(row)

    def add_webauthn_credential(self, cred: WebAuthnCredentialRecord) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO webauthn_credentials
                        (credential_id, user_oid, public_key, sign_count, transports,
                         aaguid, nickname, created_at, last_used_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        cred.credential_id,
                        cred.user_oid,
                        cred.public_key,
                        cred.sign_count,
                        ",".join(cred.transports),
                        cred.aaguid,
                        cred.nickname,
                        cred.created_at,
                        cred.last_used_at,
                    ),
                )
            conn.commit()

    def get_webauthn_credential(self, credential_id: str) -> WebAuthnCredentialRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM webauthn_credentials WHERE credential_id = %s",
                    (credential_id,),
                )
                row = cur.fetchone()
            return self._row_to_credential(row) if row else None

    def list_webauthn_credentials(self, user_oid: str) -> list[WebAuthnCredentialRecord]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM webauthn_credentials WHERE user_oid = %s ORDER BY created_at DESC",
                    (user_oid,),
                )
                rows = cur.fetchall()
            return [self._row_to_credential(r) for r in rows]

    def update_webauthn_sign_count(self, credential_id: str, sign_count: int) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE webauthn_credentials SET sign_count = %s, last_used_at = %s WHERE credential_id = %s",
                    (sign_count, datetime.now(tz=UTC), credential_id),
                )
            conn.commit()

    def delete_webauthn_credential(self, credential_id: str, user_oid: str) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM webauthn_credentials WHERE credential_id = %s AND user_oid = %s",
                    (credential_id, user_oid),
                )
            conn.commit()

    @staticmethod
    def _row_to_record(row) -> ReportRecord:
        return row_to_report(row)

    # ------------------------------------------------------------------
    # Holdings
    # ------------------------------------------------------------------

    def save_holding(self, holding: HoldingRecord) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO holdings (user_id, symbol, shares, avg_cost, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, symbol) DO UPDATE SET
                        shares     = EXCLUDED.shares,
                        avg_cost   = EXCLUDED.avg_cost,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        holding.user_id,
                        normalize_symbol(holding.symbol),
                        holding.shares,
                        holding.avg_cost,
                        holding.updated_at or datetime.now(tz=UTC),
                    ),
                )
            conn.commit()

    def get_holding(self, user_id: str, symbol: str) -> HoldingRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM holdings WHERE user_id = %s AND symbol = %s",
                    (user_id, normalize_symbol(symbol)),
                )
                row = cur.fetchone()
            return row_to_holding(row) if row is not None else None

    def delete_holding(self, user_id: str, symbol: str) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM holdings WHERE user_id = %s AND symbol = %s",
                    (user_id, normalize_symbol(symbol)),
                )
            conn.commit()

    def list_holdings(self, user_id: str) -> list[HoldingRecord]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM holdings WHERE user_id = %s ORDER BY symbol",
                    (user_id,),
                )
                rows = cur.fetchall()
            return [row_to_holding(r) for r in rows]

    # ------------------------------------------------------------------
    # Portfolio reports
    # ------------------------------------------------------------------

    def save_portfolio_report(self, record: PortfolioReportRecord) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO portfolio_reports
                        (user_id, symbol, shares, avg_cost, analysis,
                         base_report_id, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        record.user_id,
                        normalize_symbol(record.symbol),
                        record.shares,
                        record.avg_cost,
                        record.analysis,
                        record.base_report_id,
                        record.created_at or datetime.now(tz=UTC),
                    ),
                )
                row = cur.fetchone()
                record_id: int = row[0]  # type: ignore[index]
            conn.commit()
            record.id = record_id
            return record_id

    def get_portfolio_report(
        self,
        user_id: str,
        symbol: str,
    ) -> PortfolioReportRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM portfolio_reports
                    WHERE user_id = %s AND symbol = %s
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (user_id, normalize_symbol(symbol)),
                )
                row = cur.fetchone()
            return row_to_portfolio_report(row) if row is not None else None

    # ------------------------------------------------------------------
    # Per-user LLM API keys & provider preferences (BYOK)
    # ------------------------------------------------------------------

    def save_user_llm_key(self, record: UserLlmKeyRecord, *, activate: bool = False) -> None:
        owner = normalize_key_owner(record.user_id)
        provider = record.provider.strip().lower()
        if not owner or not provider or not (record.encrypted_key or "").strip():
            raise ValueError("user_id, provider, and encrypted_key must not be empty.")
        updated = record.updated_at or datetime.now(tz=UTC)
        with self._conn() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO user_llm_keys (user_id, provider, encrypted_key, key_hint, updated_at)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (user_id, provider) DO UPDATE SET
                            encrypted_key = EXCLUDED.encrypted_key,
                            key_hint      = EXCLUDED.key_hint,
                            updated_at    = EXCLUDED.updated_at
                        """,
                        (owner, provider, record.encrypted_key, record.key_hint, updated),
                    )
                    if activate:
                        cur.execute(
                            """
                            INSERT INTO user_llm_preferences (user_id, active_provider, updated_at)
                            VALUES (%s, %s, %s)
                            ON CONFLICT (user_id) DO UPDATE SET
                                active_provider = EXCLUDED.active_provider,
                                updated_at      = EXCLUDED.updated_at
                            """,
                            (owner, provider, updated),
                        )
                conn.commit()
            except Exception:
                with contextlib.suppress(Exception):
                    conn.rollback()
                raise

    def get_user_llm_key(self, user_id: str, provider: str) -> UserLlmKeyRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM user_llm_keys WHERE user_id = %s AND provider = %s",
                    (normalize_key_owner(user_id), (provider or "").strip().lower()),
                )
                row = cur.fetchone()
            return row_to_user_llm_key(row) if row is not None else None

    def list_user_llm_keys(self, user_id: str) -> list[UserLlmKeyRecord]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM user_llm_keys WHERE user_id = %s ORDER BY provider",
                    (normalize_key_owner(user_id),),
                )
                rows = cur.fetchall()
            return [row_to_user_llm_key(r) for r in rows]

    def delete_user_llm_key(self, user_id: str, provider: str) -> None:
        owner = normalize_key_owner(user_id)
        norm_provider = (provider or "").strip().lower()
        updated = datetime.now(tz=UTC)
        with self._conn() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM user_llm_keys WHERE user_id = %s AND provider = %s",
                        (owner, norm_provider),
                    )
                    cur.execute(
                        """
                        UPDATE user_llm_preferences
                        SET active_provider = NULL, updated_at = %s
                        WHERE user_id = %s AND active_provider = %s
                        """,
                        (updated, owner, norm_provider),
                    )
                conn.commit()
            except Exception:
                with contextlib.suppress(Exception):
                    conn.rollback()
                raise

    def get_user_llm_preference(self, user_id: str) -> UserLlmPreferenceRecord | None:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    "SELECT * FROM user_llm_preferences WHERE user_id = %s",
                    (normalize_key_owner(user_id),),
                )
                row = cur.fetchone()
            return row_to_user_llm_preference(row) if row is not None else None

    def save_user_llm_preference(self, pref: UserLlmPreferenceRecord, *, require_key: bool = False) -> bool:
        owner = normalize_key_owner(pref.user_id)
        if not owner:
            raise ValueError("user_id must not be empty.")
        active = (pref.active_provider or "").strip().lower() or None
        updated = pref.updated_at or datetime.now(tz=UTC)
        with self._conn() as conn:
            try:
                with conn.cursor() as cur:
                    if active is not None and require_key:
                        cur.execute(
                            """
                            SELECT 1 FROM user_llm_keys
                            WHERE user_id = %s AND provider = %s
                              AND btrim(
                                  encrypted_key,
                                  ' ' || chr(9) || chr(10) || chr(13) || chr(11) || chr(12)
                              ) <> ''
                            FOR SHARE
                            """,
                            (owner, active),
                        )
                        if cur.fetchone() is None:
                            conn.rollback()
                            return False
                    cur.execute(
                        """
                        INSERT INTO user_llm_preferences (user_id, active_provider, updated_at)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (user_id) DO UPDATE SET
                            active_provider = EXCLUDED.active_provider,
                            updated_at      = EXCLUDED.updated_at
                        """,
                        (owner, active, updated),
                    )
                conn.commit()
                return True
            except Exception:
                with contextlib.suppress(Exception):
                    conn.rollback()
                raise

    def get_active_user_llm_provider(self, user_id: str) -> str | None:
        owner = normalize_key_owner(user_id)
        if not owner:
            return None
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    """
                    SELECT p.active_provider
                    FROM user_llm_preferences p
                    INNER JOIN user_llm_keys k
                        ON k.user_id = p.user_id AND k.provider = p.active_provider
                    WHERE p.user_id = %s AND p.active_provider IS NOT NULL
                      AND btrim(
                          k.encrypted_key,
                          ' ' || chr(9) || chr(10) || chr(13) || chr(11) || chr(12)
                      ) <> ''
                    """,
                    (owner,),
                )
                row = cur.fetchone()
            if row is None or not row["active_provider"]:
                return None
            return str(row["active_provider"])
