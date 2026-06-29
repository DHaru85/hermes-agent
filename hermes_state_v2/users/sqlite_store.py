"""SQLite persistence for user accounts (state.db fallback)."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional, Union

from hermes_constants import get_hermes_home
from hermes_state import apply_wal_with_fallback
from hermes_state_v2.users.model import User
from hermes_state_v2.users.schema_sqlite import SQLITE_USERS_MIGRATION_SQL, USERS_SCHEMA_SQL

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


class SqliteUserStore:
    """User table in the profile's SQLite ``state.db``."""

    backend = "sqlite"

    def __init__(self, db_path: Optional[Union[Path, str]] = None):
        self.db_path = Path(db_path) if db_path is not None else get_hermes_home() / "state.db"
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=1.0,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        apply_wal_with_fallback(self._conn, db_label="state.db")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(USERS_SCHEMA_SQL)
            self._migrate_users_columns()

    def _migrate_users_columns(self) -> None:
        with self._lock:
            cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(users)").fetchall()
            }
        if "tenant_id" in cols and "external_id" in cols and "idp_source" in cols:
            return
        statements = [
            s.strip()
            for s in SQLITE_USERS_MIGRATION_SQL.split(";")
            if s.strip()
        ]
        with self._lock:
            for stmt in statements:
                if stmt.upper().startswith("ALTER TABLE"):
                    col = stmt.split("ADD COLUMN", 1)[1].strip().split()[0]
                    if col in cols:
                        continue
                try:
                    self._conn.execute(stmt)
                except sqlite3.OperationalError:
                    pass

    def _fetchone(self, query: str, params: tuple = ()) -> Optional[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(query, params)
            row = cur.fetchone()
        return _row_to_dict(row) if row else None

    def _fetchall(self, query: str, params: tuple = ()) -> List[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(query, params)
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]

    def _execute(self, query: str, params: tuple = ()) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(query, params)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def create(self, user: User) -> User:
        self._execute(
            """
            INSERT INTO users (
                id, username, password, role, phone, email, avatar,
                settings, is_deleted, created_at, updated_at,
                tenant_id, external_id, idp_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user.id,
                user.username,
                user.password,
                user.role,
                user.phone,
                user.email,
                user.avatar,
                user.settings,
                1 if user.is_deleted else 0,
                user.created_at.isoformat(),
                user.updated_at.isoformat(),
                user.tenant_id,
                user.external_id,
                user.idp_source,
            ),
        )
        return user

    def get_by_id(self, user_id: str, include_deleted: bool = False) -> Optional[User]:
        deleted_clause = "" if include_deleted else "AND is_deleted = 0"
        row = self._fetchone(
            f"SELECT * FROM users WHERE id = ? {deleted_clause}",
            (user_id,),
        )
        return User.from_row(row) if row else None

    def get_by_username(self, username: str, include_deleted: bool = False) -> Optional[User]:
        deleted_clause = "" if include_deleted else "AND is_deleted = 0"
        row = self._fetchone(
            f"SELECT * FROM users WHERE username = ? {deleted_clause}",
            (username,),
        )
        return User.from_row(row) if row else None

    def get_by_email(self, email: str, include_deleted: bool = False) -> Optional[User]:
        deleted_clause = "" if include_deleted else "AND is_deleted = 0"
        row = self._fetchone(
            f"SELECT * FROM users WHERE email = ? {deleted_clause}",
            (email,),
        )
        return User.from_row(row) if row else None

    def get_by_idp_external(
        self,
        idp_source: str,
        external_id: str,
        include_deleted: bool = False,
    ) -> Optional[User]:
        deleted_clause = "" if include_deleted else "AND is_deleted = 0"
        row = self._fetchone(
            f"""
            SELECT * FROM users
            WHERE idp_source = ? AND external_id = ? {deleted_clause}
            """,
            (idp_source, external_id),
        )
        return User.from_row(row) if row else None

    def list_users(
        self,
        *,
        include_deleted: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> List[User]:
        deleted_clause = "" if include_deleted else "WHERE is_deleted = 0"
        rows = self._fetchall(
            f"""
            SELECT * FROM users
            {deleted_clause}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        return [User.from_row(r) for r in rows]

    def update(
        self,
        user_id: str,
        *,
        username: Optional[str] = None,
        password: Optional[str] = None,
        role: Optional[str] = None,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        avatar: Optional[str] = None,
        settings: Optional[str] = None,
        tenant_id: Optional[str] = None,
        external_id: Optional[str] = None,
        idp_source: Optional[str] = None,
    ) -> Optional[User]:
        fields: list[str] = []
        values: list[Any] = []
        if username is not None:
            fields.append("username = ?")
            values.append(username)
        if password is not None:
            fields.append("password = ?")
            values.append(password)
        if role is not None:
            fields.append("role = ?")
            values.append(role)
        if phone is not None:
            fields.append("phone = ?")
            values.append(phone)
        if email is not None:
            fields.append("email = ?")
            values.append(email)
        if avatar is not None:
            fields.append("avatar = ?")
            values.append(avatar)
        if settings is not None:
            fields.append("settings = ?")
            values.append(settings)
        if tenant_id is not None:
            fields.append("tenant_id = ?")
            values.append(tenant_id)
        if external_id is not None:
            fields.append("external_id = ?")
            values.append(external_id)
        if idp_source is not None:
            fields.append("idp_source = ?")
            values.append(idp_source)
        if not fields:
            return self.get_by_id(user_id)

        now = _utcnow().isoformat()
        fields.append("updated_at = ?")
        values.append(now)
        values.append(user_id)

        self._execute(
            f"UPDATE users SET {', '.join(fields)} WHERE id = ? AND is_deleted = 0",
            tuple(values),
        )
        return self.get_by_id(user_id)

    def soft_delete(self, user_id: str) -> bool:
        now = _utcnow().isoformat()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE users
                    SET is_deleted = 1, updated_at = ?
                    WHERE id = ? AND is_deleted = 0
                    """,
                    (now, user_id),
                )
                updated = cur.rowcount > 0
                self._conn.execute("COMMIT")
                return updated
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
