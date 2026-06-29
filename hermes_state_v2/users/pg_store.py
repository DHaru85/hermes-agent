"""PostgreSQL persistence for user accounts."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, List, Optional

from hermes_state_v2.postgresql.config import resolve_pg_config
from hermes_state_v2.postgresql.schema import ensure_schema
from hermes_state_v2.users.model import User

logger = logging.getLogger(__name__)

_pools: dict[tuple[str, str], Any] = {}
_pools_lock = threading.Lock()


def _require_psycopg2():
    try:
        import psycopg2
        from psycopg2 import pool as pg_pool
        from psycopg2.extras import RealDictCursor
    except ImportError as exc:
        raise ImportError(
            "PostgreSQL user storage requires psycopg2. Install with: "
            "pip install 'hermes-agent[postgres]'"
        ) from exc
    return psycopg2, pg_pool, RealDictCursor


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PgUserStore:
    """Tenant-agnostic user table access (users are global, not per-tenant)."""

    backend = "postgresql"

    def __init__(
        self,
        *,
        dsn: Optional[str] = None,
        schema: Optional[str] = None,
        min_pool_size: Optional[int] = None,
        max_pool_size: Optional[int] = None,
    ):
        self._cfg = resolve_pg_config(
            dsn=dsn,
            tenant_id="default",
            schema=schema,
            min_pool_size=min_pool_size,
            max_pool_size=max_pool_size,
        )
        self.schema = self._cfg.schema

        psycopg2, pg_pool, RealDictCursor = _require_psycopg2()
        pool_key = (self._cfg.dsn, self.schema)
        with _pools_lock:
            if pool_key not in _pools:
                _pools[pool_key] = pg_pool.ThreadedConnectionPool(
                    self._cfg.min_pool_size,
                    self._cfg.max_pool_size,
                    dsn=self._cfg.dsn,
                )
            self._pool = _pools[pool_key]
        self._RealDictCursor = RealDictCursor

        conn = self._pool.getconn()
        try:
            ensure_schema(conn, self.schema)
        finally:
            self._pool.putconn(conn)

    def _borrow(self):
        return self._pool.getconn()

    def _release(self, conn) -> None:
        self._pool.putconn(conn)

    def _users_table(self) -> str:
        return f'"{self.schema}".users'

    def _fetchone(self, query: str, params: tuple | list = ()) -> Optional[dict[str, Any]]:
        conn = self._borrow()
        try:
            with conn.cursor(cursor_factory=self._RealDictCursor) as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return dict(row) if row else None
        finally:
            self._release(conn)

    def _fetchall(self, query: str, params: tuple | list = ()) -> List[dict[str, Any]]:
        conn = self._borrow()
        try:
            with conn.cursor(cursor_factory=self._RealDictCursor) as cur:
                cur.execute(query, params)
                rows = cur.fetchall()
            return [dict(r) for r in rows]
        finally:
            self._release(conn)

    def _execute(self, query: str, params: tuple | list = ()) -> None:
        psycopg2, _, _ = _require_psycopg2()
        conn = self._borrow()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
            conn.commit()
        except psycopg2.Error:
            conn.rollback()
            raise
        finally:
            self._release(conn)

    def create(self, user: User) -> User:
        table = self._users_table()
        self._execute(
            f"""
            INSERT INTO {table} (
                id, username, password, role, phone, email, avatar,
                settings, is_deleted, created_at, updated_at,
                tenant_id, external_id, idp_source
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                user.is_deleted,
                user.created_at,
                user.updated_at,
                user.tenant_id,
                user.external_id,
                user.idp_source,
            ),
        )
        return user

    def get_by_id(self, user_id: str, include_deleted: bool = False) -> Optional[User]:
        table = self._users_table()
        deleted_clause = "" if include_deleted else "AND NOT is_deleted"
        row = self._fetchone(
            f"SELECT * FROM {table} WHERE id = %s {deleted_clause}",
            (user_id,),
        )
        return User.from_row(row) if row else None

    def get_by_username(self, username: str, include_deleted: bool = False) -> Optional[User]:
        table = self._users_table()
        deleted_clause = "" if include_deleted else "AND NOT is_deleted"
        row = self._fetchone(
            f"SELECT * FROM {table} WHERE username = %s {deleted_clause}",
            (username,),
        )
        return User.from_row(row) if row else None

    def get_by_email(self, email: str, include_deleted: bool = False) -> Optional[User]:
        table = self._users_table()
        deleted_clause = "" if include_deleted else "AND NOT is_deleted"
        row = self._fetchone(
            f"SELECT * FROM {table} WHERE email = %s {deleted_clause}",
            (email,),
        )
        return User.from_row(row) if row else None

    def get_by_idp_external(
        self,
        idp_source: str,
        external_id: str,
        include_deleted: bool = False,
    ) -> Optional[User]:
        table = self._users_table()
        deleted_clause = "" if include_deleted else "AND NOT is_deleted"
        row = self._fetchone(
            f"""
            SELECT * FROM {table}
            WHERE idp_source = %s AND external_id = %s {deleted_clause}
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
        table = self._users_table()
        deleted_clause = "" if include_deleted else "WHERE NOT is_deleted"
        rows = self._fetchall(
            f"""
            SELECT * FROM {table}
            {deleted_clause}
            ORDER BY created_at DESC
            LIMIT %s OFFSET %s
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
            fields.append("username = %s")
            values.append(username)
        if password is not None:
            fields.append("password = %s")
            values.append(password)
        if role is not None:
            fields.append("role = %s")
            values.append(role)
        if phone is not None:
            fields.append("phone = %s")
            values.append(phone)
        if email is not None:
            fields.append("email = %s")
            values.append(email)
        if avatar is not None:
            fields.append("avatar = %s")
            values.append(avatar)
        if settings is not None:
            fields.append("settings = %s")
            values.append(settings)
        if tenant_id is not None:
            fields.append("tenant_id = %s")
            values.append(tenant_id)
        if external_id is not None:
            fields.append("external_id = %s")
            values.append(external_id)
        if idp_source is not None:
            fields.append("idp_source = %s")
            values.append(idp_source)
        if not fields:
            return self.get_by_id(user_id)

        now = _utcnow()
        fields.append("updated_at = %s")
        values.append(now)
        values.append(user_id)

        table = self._users_table()
        self._execute(
            f"UPDATE {table} SET {', '.join(fields)} WHERE id = %s AND NOT is_deleted",
            values,
        )
        return self.get_by_id(user_id)

    def soft_delete(self, user_id: str) -> bool:
        table = self._users_table()
        now = _utcnow()
        conn = self._borrow()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {table}
                    SET is_deleted = TRUE, updated_at = %s
                    WHERE id = %s AND NOT is_deleted
                    """,
                    (now, user_id),
                )
                updated = cur.rowcount > 0
            conn.commit()
            return updated
        except Exception:
            conn.rollback()
            raise
        finally:
            self._release(conn)

    def close(self) -> None:
        """Release pool reference (process-wide pools are shared)."""
        pass
