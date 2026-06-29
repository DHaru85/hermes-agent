"""PostgreSQL DDL and schema bootstrap."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from psycopg2.extensions import connection as PgConnection

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3

# Tables are tenant-scoped via ``tenant_id``. Session ids remain unique per
# tenant (composite primary key) so the same session id can exist under
# different tenants without collision.
INIT_SQL = """
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS {schema}.schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS {schema}.sessions (
    tenant_id TEXT NOT NULL,
    id TEXT NOT NULL,
    source TEXT NOT NULL,
    user_id TEXT,
    model TEXT,
    model_config JSONB,
    system_prompt TEXT,
    parent_session_id TEXT,
    started_at DOUBLE PRECISION NOT NULL,
    ended_at DOUBLE PRECISION,
    end_reason TEXT,
    message_count INTEGER DEFAULT 0,
    tool_call_count INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0,
    cwd TEXT,
    billing_provider TEXT,
    billing_base_url TEXT,
    billing_mode TEXT,
    estimated_cost_usd DOUBLE PRECISION,
    actual_cost_usd DOUBLE PRECISION,
    cost_status TEXT,
    cost_source TEXT,
    pricing_version TEXT,
    title TEXT,
    api_call_count INTEGER DEFAULT 0,
    handoff_state TEXT,
    handoff_platform TEXT,
    handoff_error TEXT,
    rewind_count INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, parent_session_id)
        REFERENCES {schema}.sessions(tenant_id, id)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE IF NOT EXISTS {schema}.messages (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls JSONB,
    tool_name TEXT,
    timestamp DOUBLE PRECISION NOT NULL,
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    reasoning_content TEXT,
    reasoning_details JSONB,
    codex_reasoning_items JSONB,
    codex_message_items JSONB,
    platform_message_id TEXT,
    observed INTEGER DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0,
    search_text TEXT GENERATED ALWAYS AS (
        COALESCE(content, '') || ' ' ||
        COALESCE(tool_name, '') || ' ' ||
        COALESCE(tool_calls::text, '')
    ) STORED,
    search_vector tsvector GENERATED ALWAYS AS (
        to_tsvector('simple', COALESCE(content, '') || ' ' ||
            COALESCE(tool_name, '') || ' ' ||
            COALESCE(tool_calls::text, ''))
    ) STORED,
    FOREIGN KEY (tenant_id, session_id)
        REFERENCES {schema}.sessions(tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS {schema}.state_meta (
    tenant_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT,
    PRIMARY KEY (tenant_id, key)
);

CREATE TABLE IF NOT EXISTS {schema}.compression_locks (
    tenant_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    holder TEXT NOT NULL,
    acquired_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, session_id),
    FOREIGN KEY (tenant_id, session_id)
        REFERENCES {schema}.sessions(tenant_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sessions_tenant_source
    ON {schema}.sessions(tenant_id, source);
CREATE INDEX IF NOT EXISTS idx_sessions_tenant_parent
    ON {schema}.sessions(tenant_id, parent_session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_tenant_started
    ON {schema}.sessions(tenant_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_tenant_user
    ON {schema}.sessions(tenant_id, user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_tenant_title_unique
    ON {schema}.sessions(tenant_id, title) WHERE title IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_messages_tenant_session
    ON {schema}.messages(tenant_id, session_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_tenant_session_active
    ON {schema}.messages(tenant_id, session_id, active, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_search_vector
    ON {schema}.messages USING GIN (search_vector);
CREATE INDEX IF NOT EXISTS idx_messages_search_text_trgm
    ON {schema}.messages USING GIN (search_text gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_compression_locks_tenant_expires
    ON {schema}.compression_locks(tenant_id, expires_at);

CREATE TABLE IF NOT EXISTS {schema}.users (
    id TEXT NOT NULL PRIMARY KEY,
    username TEXT NOT NULL,
    password TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    phone TEXT,
    email TEXT NOT NULL,
    avatar TEXT,
    settings TEXT,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    external_id TEXT,
    idp_source TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_active
    ON {schema}.users(username) WHERE NOT is_deleted;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_active
    ON {schema}.users(email) WHERE NOT is_deleted;
CREATE INDEX IF NOT EXISTS idx_users_phone
    ON {schema}.users(phone) WHERE phone IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_idp_external_active
    ON {schema}.users(idp_source, external_id) WHERE NOT is_deleted AND external_id IS NOT NULL;
"""


def ensure_schema(conn: "PgConnection", schema: str) -> None:
    """Create schema objects if they do not exist."""
    with conn.cursor() as cur:
        cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS "{schema}".schema_version (
                version INTEGER NOT NULL
            )
            """
        )
        cur.execute(
            f'SELECT version FROM "{schema}".schema_version LIMIT 1'
        )
        row = cur.fetchone()

    if row is not None and int(row[0]) < SCHEMA_VERSION:
        logger.info(
            "hermes_state_v2.postgresql schema %s at v%s (latest v%s)",
            schema,
            row[0],
            SCHEMA_VERSION,
        )
        _migrate_schema(conn, schema, int(row[0]))

    with conn.cursor() as cur:
        # Run idempotent DDL after migrations so indexes on new columns
        # (e.g. users.external_id) are not applied to a pre-v3 table.
        cur.execute(INIT_SQL.format(schema=f'"{schema}"'))
        cur.execute(
            f'SELECT version FROM "{schema}".schema_version LIMIT 1'
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                f'INSERT INTO "{schema}".schema_version (version) VALUES (%s)',
                (SCHEMA_VERSION,),
            )
    conn.commit()


def _migrate_schema(conn: "PgConnection", schema: str, current: int) -> None:
    """Apply incremental schema migrations."""
    with conn.cursor() as cur:
        if current < 2:
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS "{schema}".users (
                    id TEXT NOT NULL PRIMARY KEY,
                    username TEXT NOT NULL,
                    password TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
                    phone TEXT,
                    email TEXT NOT NULL,
                    avatar TEXT,
                    settings TEXT,
                    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                f"""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_active
                    ON "{schema}".users(username) WHERE NOT is_deleted
                """
            )
            cur.execute(
                f"""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_active
                    ON "{schema}".users(email) WHERE NOT is_deleted
                """
            )
            cur.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_users_phone
                    ON "{schema}".users(phone) WHERE phone IS NOT NULL
                """
            )
            cur.execute(
                f'UPDATE "{schema}".schema_version SET version = %s',
                (2,),
            )
        if current < 3:
            cur.execute(
                f"""
                ALTER TABLE "{schema}".users
                ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'
                """
            )
            cur.execute(
                f"""
                ALTER TABLE "{schema}".users
                ADD COLUMN IF NOT EXISTS external_id TEXT
                """
            )
            cur.execute(
                f"""
                ALTER TABLE "{schema}".users
                ADD COLUMN IF NOT EXISTS idp_source TEXT
                """
            )
            cur.execute(
                f"""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_users_idp_external_active
                    ON "{schema}".users(idp_source, external_id)
                    WHERE NOT is_deleted AND external_id IS NOT NULL
                """
            )
            cur.execute(
                f'UPDATE "{schema}".schema_version SET version = %s',
                (SCHEMA_VERSION,),
            )
    conn.commit()
