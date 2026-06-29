"""SQLite DDL for the users table (stored in state.db)."""

USERS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT NOT NULL PRIMARY KEY,
    username TEXT NOT NULL,
    password TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    phone TEXT,
    email TEXT NOT NULL,
    avatar TEXT,
    settings TEXT,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    external_id TEXT,
    idp_source TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_active
    ON users(username) WHERE is_deleted = 0;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_active
    ON users(email) WHERE is_deleted = 0;
CREATE INDEX IF NOT EXISTS idx_users_phone
    ON users(phone) WHERE phone IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_idp_external_active
    ON users(idp_source, external_id) WHERE is_deleted = 0 AND external_id IS NOT NULL;
"""

SQLITE_USERS_MIGRATION_SQL = """
ALTER TABLE users ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE users ADD COLUMN external_id TEXT;
ALTER TABLE users ADD COLUMN idp_source TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_idp_external_active
    ON users(idp_source, external_id) WHERE is_deleted = 0 AND external_id IS NOT NULL;
"""
