"""Database DDL definitions and idempotent schema initialization routines."""

from __future__ import annotations

import sqlite3
from typing import Any

# Advisory-lock key guarding Postgres schema creation across concurrent workers.
_INIT_LOCK_KEY = 0x7048_5341  # "PHSA"

# ---------------------------------------------------------------------------
# SQLite DDL & migrations
# ---------------------------------------------------------------------------

_SQLITE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol          TEXT    NOT NULL,
    verdict         TEXT    NOT NULL,
    summary         TEXT    NOT NULL,
    price_section   TEXT    NOT NULL DEFAULT '',
    dividend_section TEXT   NOT NULL DEFAULT '',
    movement_section TEXT   NOT NULL DEFAULT '',
    valuation_section TEXT  NOT NULL DEFAULT '',
    controversy_section TEXT NOT NULL DEFAULT '',
    sentiment_section TEXT NOT NULL DEFAULT '',
    score           INTEGER,
    movement_monthly_prices TEXT NOT NULL DEFAULT '[]',
    warnings        TEXT    NOT NULL DEFAULT '[]',
    created_at      TEXT    NOT NULL
);
"""

_SQLITE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_reports_symbol_created
ON reports (symbol, created_at DESC);
"""

_SQLITE_USER_SYMBOLS_SQL = """
CREATE TABLE IF NOT EXISTS user_symbols (
    user_id    TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, symbol)
);
"""

_SQLITE_USERS_SQL = """
CREATE TABLE IF NOT EXISTS users (
    oid           TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT '',
    email         TEXT NOT NULL DEFAULT '',
    provider      TEXT NOT NULL DEFAULT '',
    user_type     INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    last_login_at TEXT NOT NULL
);
"""

_SQLITE_WEBAUTHN_SQL = """
CREATE TABLE IF NOT EXISTS webauthn_credentials (
    credential_id TEXT PRIMARY KEY,
    user_oid      TEXT NOT NULL,
    public_key    TEXT NOT NULL,
    sign_count    INTEGER NOT NULL DEFAULT 0,
    transports    TEXT NOT NULL DEFAULT '',
    aaguid        TEXT,
    nickname      TEXT,
    created_at    TEXT NOT NULL,
    last_used_at  TEXT
);
"""

_SQLITE_WEBAUTHN_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_webauthn_user ON webauthn_credentials(user_oid);"

_SQLITE_HOLDINGS_SQL = """
CREATE TABLE IF NOT EXISTS holdings (
    user_id    TEXT    NOT NULL,
    symbol     TEXT    NOT NULL,
    shares     REAL    NOT NULL,
    avg_cost   REAL    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (user_id, symbol)
);
"""

_SQLITE_PORTFOLIO_REPORTS_SQL = """
CREATE TABLE IF NOT EXISTS portfolio_reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT    NOT NULL,
    symbol          TEXT    NOT NULL,
    shares          REAL    NOT NULL,
    avg_cost        REAL    NOT NULL,
    analysis        TEXT    NOT NULL,
    base_report_id  INTEGER,
    created_at      TEXT    NOT NULL
);
"""

_SQLITE_USER_LLM_KEYS_SQL = """
CREATE TABLE IF NOT EXISTS user_llm_keys (
    user_id       TEXT NOT NULL,
    provider      TEXT NOT NULL,
    encrypted_key TEXT NOT NULL,
    key_hint      TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (user_id, provider)
);
"""

_SQLITE_USER_LLM_PREFS_SQL = """
CREATE TABLE IF NOT EXISTS user_llm_preferences (
    user_id         TEXT PRIMARY KEY,
    active_provider TEXT,
    updated_at      TEXT NOT NULL
);
"""


def initialize_sqlite_schema(conn: sqlite3.Connection) -> None:
    """Create tables/indexes and run idempotent column migrations on SQLite."""
    conn.execute(_SQLITE_TABLE_SQL)
    conn.execute(_SQLITE_INDEX_SQL)
    conn.execute(_SQLITE_USER_SYMBOLS_SQL)
    conn.execute(_SQLITE_USERS_SQL)
    conn.execute(_SQLITE_WEBAUTHN_SQL)
    conn.execute(_SQLITE_WEBAUTHN_INDEX_SQL)
    conn.execute(_SQLITE_HOLDINGS_SQL)
    conn.execute(_SQLITE_PORTFOLIO_REPORTS_SQL)
    conn.execute(_SQLITE_USER_LLM_KEYS_SQL)
    conn.execute(_SQLITE_USER_LLM_PREFS_SQL)

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reports)")}
    if "score" not in cols:
        conn.execute("ALTER TABLE reports ADD COLUMN score INTEGER")
    if "movement_monthly_prices" not in cols:
        conn.execute("ALTER TABLE reports ADD COLUMN movement_monthly_prices TEXT NOT NULL DEFAULT '[]'")
    if "warnings" not in cols:
        conn.execute("ALTER TABLE reports ADD COLUMN warnings TEXT NOT NULL DEFAULT '[]'")
    if "sentiment_section" not in cols:
        conn.execute("ALTER TABLE reports ADD COLUMN sentiment_section TEXT NOT NULL DEFAULT ''")

    ucols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    if "user_type" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN user_type INTEGER NOT NULL DEFAULT 0")
    if "disclaimer_version" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN disclaimer_version TEXT")
    if "disclaimer_accepted_at" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN disclaimer_accepted_at TEXT")
    if "tid" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN tid TEXT")
    if "email_verified" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER")
    conn.commit()


# ---------------------------------------------------------------------------
# PostgreSQL DDL & migrations
# ---------------------------------------------------------------------------

_PG_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS reports (
    id                  SERIAL PRIMARY KEY,
    symbol              VARCHAR(20) NOT NULL,
    verdict             VARCHAR(20) NOT NULL,
    summary             TEXT        NOT NULL,
    price_section       TEXT        NOT NULL DEFAULT '',
    dividend_section    TEXT        NOT NULL DEFAULT '',
    movement_section    TEXT        NOT NULL DEFAULT '',
    valuation_section   TEXT        NOT NULL DEFAULT '',
    controversy_section TEXT        NOT NULL DEFAULT '',
    sentiment_section   TEXT        NOT NULL DEFAULT '',
    score               INTEGER,
    movement_monthly_prices TEXT    NOT NULL DEFAULT '[]',
    warnings            TEXT        NOT NULL DEFAULT '[]',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_PG_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_reports_symbol_created
ON reports (symbol, created_at DESC);
"""

_PG_USER_SYMBOLS_SQL = """
CREATE TABLE IF NOT EXISTS user_symbols (
    user_id    VARCHAR(320) NOT NULL,
    symbol     VARCHAR(20)  NOT NULL,
    created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, symbol)
);
"""

_PG_USERS_SQL = """
CREATE TABLE IF NOT EXISTS users (
    oid           VARCHAR(320) PRIMARY KEY,
    name          VARCHAR(320) NOT NULL DEFAULT '',
    email         VARCHAR(320) NOT NULL DEFAULT '',
    provider      VARCHAR(20)  NOT NULL DEFAULT '',
    user_type     INTEGER      NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    last_login_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
"""

_PG_WEBAUTHN_SQL = """
CREATE TABLE IF NOT EXISTS webauthn_credentials (
    credential_id TEXT PRIMARY KEY,
    user_oid      VARCHAR(320) NOT NULL,
    public_key    TEXT         NOT NULL,
    sign_count    BIGINT       NOT NULL DEFAULT 0,
    transports    TEXT         NOT NULL DEFAULT '',
    aaguid        TEXT,
    nickname      TEXT,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    last_used_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_webauthn_user ON webauthn_credentials(user_oid);
"""

_PG_MIGRATIONS_SQL = [
    """
    ALTER TABLE reports
        ADD COLUMN IF NOT EXISTS score INTEGER;
    """,
    """
    ALTER TABLE users
        ADD COLUMN IF NOT EXISTS user_type INTEGER NOT NULL DEFAULT 0;
    """,
    """
    ALTER TABLE users
        ADD COLUMN IF NOT EXISTS disclaimer_version VARCHAR(32),
        ADD COLUMN IF NOT EXISTS disclaimer_accepted_at TIMESTAMPTZ,
        ADD COLUMN IF NOT EXISTS tid VARCHAR(128);
    ALTER TABLE users
        ADD COLUMN IF NOT EXISTS email_verified BOOLEAN;
    """,
    """
    CREATE TABLE IF NOT EXISTS holdings (
        user_id    VARCHAR(320) NOT NULL,
        symbol     VARCHAR(20)  NOT NULL,
        shares     DOUBLE PRECISION NOT NULL,
        avg_cost   DOUBLE PRECISION NOT NULL,
        updated_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
        PRIMARY KEY (user_id, symbol)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS portfolio_reports (
        id              SERIAL PRIMARY KEY,
        user_id         VARCHAR(320) NOT NULL,
        symbol          VARCHAR(20)  NOT NULL,
        shares          DOUBLE PRECISION NOT NULL,
        avg_cost        DOUBLE PRECISION NOT NULL,
        analysis        TEXT         NOT NULL,
        base_report_id  INTEGER,
        created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_portfolio_reports_user_symbol
    ON portfolio_reports (user_id, symbol, created_at DESC);
    """,
    """
    ALTER TABLE reports
        ADD COLUMN IF NOT EXISTS sentiment_section TEXT NOT NULL DEFAULT '';
    """,
    """
    ALTER TABLE reports
        ADD COLUMN IF NOT EXISTS movement_monthly_prices TEXT NOT NULL DEFAULT '[]';
    """,
    """
    ALTER TABLE reports
        ADD COLUMN IF NOT EXISTS warnings TEXT NOT NULL DEFAULT '[]';
    """,
    """
    CREATE TABLE IF NOT EXISTS user_llm_keys (
        user_id       VARCHAR(320) NOT NULL,
        provider      VARCHAR(32)  NOT NULL,
        encrypted_key TEXT         NOT NULL,
        key_hint      VARCHAR(32)  NOT NULL DEFAULT '',
        updated_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
        PRIMARY KEY (user_id, provider)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS user_llm_preferences (
        user_id         VARCHAR(320) PRIMARY KEY,
        active_provider VARCHAR(32),
        updated_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
    );
    """,
]


def initialize_postgres_schema(conn: Any) -> None:
    """Create tables/indexes and run idempotent migrations on PostgreSQL."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_INIT_LOCK_KEY,))
        cur.execute(_PG_TABLE_SQL)
        cur.execute(_PG_INDEX_SQL)
        cur.execute(_PG_USER_SYMBOLS_SQL)
        cur.execute(_PG_USERS_SQL)
        cur.execute(_PG_WEBAUTHN_SQL)
        for migration in _PG_MIGRATIONS_SQL:
            cur.execute(migration)
    conn.commit()
