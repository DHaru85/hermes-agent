"""PostgreSQL SessionDB — tenant-scoped session storage."""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

from agent.memory_manager import sanitize_context
from hermes_state_v2.postgresql.config import PostgresConfig, resolve_pg_config
from hermes_state_v2.postgresql.schema import ensure_schema
from hermes_state_v2.postgresql import sql_helpers as sql

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_SCHEMA = "hermes"

_last_init_error: Optional[str] = None
_last_init_error_lock = threading.Lock()

# Process-wide connection pools keyed by (dsn, schema, read_only).
_pools: dict[tuple[str, str, bool], Any] = {}
_pools_lock = threading.Lock()


def _require_psycopg2():
    try:
        import psycopg2
        from psycopg2 import pool as pg_pool
        from psycopg2.extras import RealDictCursor
    except ImportError as exc:
        raise ImportError(
            "PostgreSQL session storage requires psycopg2. Install with: "
            "pip install 'hermes-agent[postgres]'"
        ) from exc
    return psycopg2, pg_pool, RealDictCursor


def _set_last_init_error(msg: Optional[str]) -> None:
    global _last_init_error
    with _last_init_error_lock:
        _last_init_error = msg


def get_last_init_error() -> Optional[str]:
    return _last_init_error


def format_session_db_unavailable(prefix: str = "Session database not available") -> str:
    cause = get_last_init_error()
    if not cause:
        return f"{prefix}."
    return f"{prefix}: {cause}."


def _collect_delegate_child_ids(
    cur,
    schema: str,
    tenant_id: str,
    parent_ids: List[str],
) -> List[str]:
    df = sql.delegate_from_json()
    seeds = {sid for sid in parent_ids if sid}
    found: set[str] = set(seeds)
    frontier = list(seeds)
    while frontier:
        ph = ",".join(["%s"] * len(frontier))
        cur.execute(
            f"""
            SELECT id FROM "{schema}".sessions
            WHERE tenant_id = %s
              AND (
                {df} IN ({ph})
                OR (parent_session_id IN ({ph}) AND {df} IS NOT NULL)
              )
            """,
            [tenant_id, *frontier, *frontier],
        )
        frontier = [row["id"] for row in cur.fetchall() if row["id"] not in found]
        found.update(frontier)
    return [sid for sid in found if sid not in seeds]


def _delete_delegate_children(cur, tenant_id: str, schema: str, parent_ids: List[str]) -> List[str]:
    ids = _collect_delegate_child_ids(cur, schema, tenant_id, parent_ids)
    if not ids:
        return []
    ph = ",".join(["%s"] * len(ids))
    cur.execute(
        f'DELETE FROM "{schema}".messages WHERE tenant_id = %s AND session_id IN ({ph})',
        [tenant_id, *ids],
    )
    cur.execute(
        f"""
        UPDATE "{schema}".sessions SET parent_session_id = NULL
        WHERE tenant_id = %s AND parent_session_id IN ({ph})
        """,
        [tenant_id, *ids],
    )
    cur.execute(
        f'DELETE FROM "{schema}".sessions WHERE tenant_id = %s AND id IN ({ph})',
        [tenant_id, *ids],
    )
    return ids


class SessionDB:
    """
    PostgreSQL-backed session storage with tenant isolation.

    Each instance is bound to a ``tenant_id``. All reads and writes are
    automatically scoped — callers cannot access another tenant's data
    through this handle.

    Thread-safe via a connection pool and per-instance write lock.
    """

    MAX_TITLE_LENGTH = 100
    _WRITE_MAX_RETRIES = 15
    _WRITE_RETRY_MIN_S = 0.020
    _WRITE_RETRY_MAX_S = 0.150

    def __init__(
        self,
        db_path: Path = None,  # noqa: ARG002 — SQLite compat; ignored
        read_only: bool = False,
        *,
        dsn: str = None,
        tenant_id: str = None,
        schema: str = None,
        user_id: str = None,
        min_pool_size: int = None,
        max_pool_size: int = None,
    ):
        """
        Open a tenant-scoped PostgreSQL session store.

        ``tenant_id`` partitions all data (required for multi-user deployments).
        ``user_id`` optionally narrows list/search operations to one end-user
        within the tenant (gateway chat user, CLI operator, etc.).
        """
        del db_path  # SQLite-only parameter kept for API compatibility.

        self.read_only = read_only
        self._lock = threading.Lock()
        self._fts_enabled = True
        self._user_id = user_id

        try:
            self._cfg = resolve_pg_config(
                dsn=dsn,
                tenant_id=tenant_id,
                schema=schema or DEFAULT_SCHEMA,
                min_pool_size=min_pool_size,
                max_pool_size=max_pool_size,
                read_only=read_only,
            )
            self.tenant_id = self._cfg.tenant_id
            self.schema = self._cfg.schema

            psycopg2, pg_pool, RealDictCursor = _require_psycopg2()
            pool_key = (self._cfg.dsn, self.schema, read_only)
            with _pools_lock:
                if pool_key not in _pools:
                    _pools[pool_key] = pg_pool.ThreadedConnectionPool(
                        self._cfg.min_pool_size,
                        self._cfg.max_pool_size,
                        dsn=self._cfg.dsn,
                    )
                self._pool = _pools[pool_key]
            self._RealDictCursor = RealDictCursor

            if not read_only:
                conn = self._pool.getconn()
                try:
                    ensure_schema(conn, self.schema)
                finally:
                    self._pool.putconn(conn)
        except Exception as exc:
            _set_last_init_error(f"{type(exc).__name__}: {exc}")
            raise

    # ── Connection helpers ──

    def _borrow(self):
        return self._pool.getconn()

    def _release(self, conn) -> None:
        self._pool.putconn(conn)

    def _execute_write(self, fn: Callable[[Any, Any], T]) -> T:
        psycopg2, _, RealDictCursor = _require_psycopg2()
        last_err: Optional[Exception] = None
        for attempt in range(self._WRITE_MAX_RETRIES):
            conn = self._borrow()
            try:
                with self._lock:
                    with conn.cursor(cursor_factory=RealDictCursor) as cur:
                        cur.execute("BEGIN")
                        try:
                            result = fn(conn, cur)
                            conn.commit()
                            return result
                        except BaseException:
                            conn.rollback()
                            raise
            except psycopg2.OperationalError as exc:
                last_err = exc
                err_msg = str(exc).lower()
                if ("deadlock" in err_msg or "could not serialize" in err_msg) and attempt < self._WRITE_MAX_RETRIES - 1:
                    time.sleep(random.uniform(self._WRITE_RETRY_MIN_S, self._WRITE_RETRY_MAX_S))
                    continue
                raise
            finally:
                self._release(conn)
        raise last_err or RuntimeError("write failed after retries")

    def _fetchone(self, query: str, params: tuple | list = ()) -> Optional[Dict[str, Any]]:
        _, _, RealDictCursor = _require_psycopg2()
        conn = self._borrow()
        try:
            with self._lock:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(query, params)
                    row = cur.fetchone()
            return dict(row) if row else None
        finally:
            self._release(conn)

    def _fetchall(self, query: str, params: tuple | list = ()) -> List[Dict[str, Any]]:
        _, _, RealDictCursor = _require_psycopg2()
        conn = self._borrow()
        try:
            with self._lock:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(query, params)
                    rows = cur.fetchall()
            return [dict(r) for r in rows]
        finally:
            self._release(conn)

    def _tenant_table(self, name: str) -> str:
        return f'"{self.schema}".{name}'

    def _user_filter(self, alias: str = "s", params: Optional[list] = None) -> str:
        if not self._user_id:
            return ""
        if params is not None:
            params.append(self._user_id)
        prefix = f"{alias}." if alias else ""
        return f" AND {prefix}user_id = %s"

    def close(self) -> None:
        """No-op for API compatibility — pool is process-wide."""

    # ── Content encoding ──

    @classmethod
    def _encode_content(cls, content: Any) -> Any:
        if content is None:
            return None
        if isinstance(content, (list, dict)):
            return json.dumps(content, ensure_ascii=False)
        return content

    @classmethod
    def _decode_content(cls, content: Any) -> Any:
        if content is None or not isinstance(content, str):
            return content
        if content.startswith("[") or content.startswith("{"):
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                pass
        return content

    @staticmethod
    def sanitize_title(title: Optional[str]) -> Optional[str]:
        if not title:
            return None
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", title)
        cleaned = re.sub(
            r"[\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\ufffc\ufff9-\ufffb]",
            "",
            cleaned,
        )
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return None
        if len(cleaned) > SessionDB.MAX_TITLE_LENGTH:
            raise ValueError(
                f"Title too long ({len(cleaned)} chars, max {SessionDB.MAX_TITLE_LENGTH})"
            )
        return cleaned

    # ── Sessions ──

    def _insert_session_row(
        self,
        session_id: str,
        source: str,
        model: str = None,
        model_config: Dict[str, Any] = None,
        system_prompt: str = None,
        user_id: str = None,
        parent_session_id: str = None,
        cwd: str = None,
    ) -> None:
        effective_user = user_id if user_id is not None else self._user_id

        def _do(_conn, cur):
            cur.execute(
                f"""
                INSERT INTO {self._tenant_table("sessions")}
                    (tenant_id, id, source, user_id, model, model_config,
                     system_prompt, parent_session_id, cwd, started_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """,
                (
                    self.tenant_id,
                    session_id,
                    source,
                    effective_user,
                    model,
                    json.dumps(model_config) if model_config else None,
                    system_prompt,
                    parent_session_id,
                    cwd,
                    time.time(),
                ),
            )

        self._execute_write(_do)

    def create_session(self, session_id: str, source: str, **kwargs) -> str:
        self._insert_session_row(session_id, source, **kwargs)
        return session_id

    def ensure_session(self, session_id: str, source: str = "unknown", model: str = None, **kwargs) -> str:
        self._insert_session_row(session_id, source, model=model, **kwargs)
        return session_id

    def end_session(self, session_id: str, end_reason: str) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table("sessions")}
                SET ended_at = %s, end_reason = %s
                WHERE tenant_id = %s AND id = %s AND ended_at IS NULL
                """,
                (time.time(), end_reason, self.tenant_id, session_id),
            )

        self._execute_write(_do)

    def reopen_session(self, session_id: str) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table("sessions")}
                SET ended_at = NULL, end_reason = NULL
                WHERE tenant_id = %s AND id = %s
                """,
                (self.tenant_id, session_id),
            )

        self._execute_write(_do)

    def update_session_cwd(self, session_id: str, cwd: str) -> None:
        if not session_id or not cwd:
            return

        def _do(_conn, cur):
            cur.execute(
                f"UPDATE {self._tenant_table('sessions')} SET cwd = %s WHERE tenant_id = %s AND id = %s",
                (cwd, self.tenant_id, session_id),
            )

        self._execute_write(_do)

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        params: list = [self.tenant_id, session_id]
        user_clause = self._user_filter(alias="", params=params)
        row = self._fetchone(
            f"SELECT * FROM {self._tenant_table('sessions')} WHERE tenant_id = %s AND id = %s{user_clause}",
            params,
        )
        if row and isinstance(row.get("model_config"), (dict, list)):
            row["model_config"] = json.dumps(row["model_config"])
        return row

    def resolve_session_id(self, session_id_or_prefix: str) -> Optional[str]:
        exact = self.get_session(session_id_or_prefix)
        if exact:
            return exact["id"]
        escaped = (
            session_id_or_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        params: list = [self.tenant_id, f"{escaped}%"]
        user_clause = self._user_filter(alias="", params=params)
        rows = self._fetchall(
            f"""
            SELECT id FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND id LIKE %s ESCAPE '\\'{user_clause}
            ORDER BY started_at DESC LIMIT 2
            """,
            params,
        )
        if len(rows) == 1:
            return rows[0]["id"]
        return None

    def set_session_title(self, session_id: str, title: str) -> bool:
        title = self.sanitize_title(title)

        def _do(_conn, cur):
            if title:
                cur.execute(
                    f"""
                    SELECT id FROM {self._tenant_table('sessions')}
                    WHERE tenant_id = %s AND title = %s AND id != %s
                    """,
                    (self.tenant_id, title, session_id),
                )
                if cur.fetchone():
                    raise ValueError(f"Title already in use: {title!r}")
            cur.execute(
                f"UPDATE {self._tenant_table('sessions')} SET title = %s WHERE tenant_id = %s AND id = %s",
                (title, self.tenant_id, session_id),
            )
            return cur.rowcount > 0

        return bool(self._execute_write(_do))

    def get_session_title(self, session_id: str) -> Optional[str]:
        row = self.get_session(session_id)
        return row.get("title") if row else None

    def set_session_archived(self, session_id: str, archived: bool) -> bool:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET archived = %s WHERE tenant_id = %s AND id = %s
                """,
                (1 if archived else 0, self.tenant_id, session_id),
            )
            return cur.rowcount > 0

        return bool(self._execute_write(_do))

    # ── Compression locks ──

    def try_acquire_compression_lock(self, session_id: str, holder: str, ttl_seconds: float = 300.0) -> bool:
        if not session_id:
            return False
        now = time.time()
        expires_at = now + ttl_seconds

        def _do(_conn, cur):
            cur.execute(
                f"""
                DELETE FROM {self._tenant_table('compression_locks')}
                WHERE tenant_id = %s AND session_id = %s AND expires_at < %s
                """,
                (self.tenant_id, session_id, now),
            )
            cur.execute(
                f"""
                INSERT INTO {self._tenant_table('compression_locks')}
                    (tenant_id, session_id, holder, acquired_at, expires_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, session_id) DO NOTHING
                """,
                (self.tenant_id, session_id, holder, now, expires_at),
            )
            cur.execute(
                f"""
                SELECT holder FROM {self._tenant_table('compression_locks')}
                WHERE tenant_id = %s AND session_id = %s
                """,
                (self.tenant_id, session_id),
            )
            row = cur.fetchone()
            return row is not None and row["holder"] == holder

        try:
            return bool(self._execute_write(_do))
        except Exception as exc:
            logger.warning("try_acquire_compression_lock(%s) failed: %s", session_id, exc)
            return False

    def release_compression_lock(self, session_id: str, holder: str) -> None:
        if not session_id:
            return

        def _do(_conn, cur):
            cur.execute(
                f"""
                DELETE FROM {self._tenant_table('compression_locks')}
                WHERE tenant_id = %s AND session_id = %s AND holder = %s
                """,
                (self.tenant_id, session_id, holder),
            )

        try:
            self._execute_write(_do)
        except Exception as exc:
            logger.warning("release_compression_lock(%s) failed: %s", session_id, exc)

    def get_compression_lock_holder(self, session_id: str) -> Optional[str]:
        if not session_id:
            return None
        row = self._fetchone(
            f"""
            SELECT holder FROM {self._tenant_table('compression_locks')}
            WHERE tenant_id = %s AND session_id = %s AND expires_at >= %s
            """,
            (self.tenant_id, session_id, time.time()),
        )
        return row["holder"] if row else None

    # ── Messages ──

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str = None,
        tool_name: str = None,
        tool_calls: Any = None,
        tool_call_id: str = None,
        token_count: int = None,
        finish_reason: str = None,
        reasoning: str = None,
        reasoning_content: str = None,
        reasoning_details: Any = None,
        codex_reasoning_items: Any = None,
        codex_message_items: Any = None,
        platform_message_id: str = None,
        observed: bool = False,
        timestamp: Any = None,
    ) -> int:
        stored_content = self._encode_content(content)
        tool_calls_json = json.dumps(tool_calls) if tool_calls else None
        reasoning_details_json = json.dumps(reasoning_details) if reasoning_details else None
        codex_items_json = json.dumps(codex_reasoning_items) if codex_reasoning_items else None
        codex_message_items_json = json.dumps(codex_message_items) if codex_message_items else None

        message_timestamp = time.time()
        if timestamp is not None:
            try:
                message_timestamp = float(timestamp.timestamp() if hasattr(timestamp, "timestamp") else timestamp)
            except (TypeError, ValueError):
                logger.debug("Ignoring invalid explicit message timestamp: %r", timestamp)

        num_tool_calls = len(tool_calls) if isinstance(tool_calls, list) else (1 if tool_calls else 0)

        def _do(_conn, cur):
            cur.execute(
                f"""
                INSERT INTO {self._tenant_table('messages')}
                    (tenant_id, session_id, role, content, tool_call_id, tool_calls,
                     tool_name, timestamp, token_count, finish_reason, reasoning,
                     reasoning_content, reasoning_details, codex_reasoning_items,
                     codex_message_items, platform_message_id, observed)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    self.tenant_id,
                    session_id,
                    role,
                    stored_content,
                    tool_call_id,
                    tool_calls_json,
                    tool_name,
                    message_timestamp,
                    token_count,
                    finish_reason,
                    reasoning,
                    reasoning_content,
                    reasoning_details_json,
                    codex_items_json,
                    codex_message_items_json,
                    platform_message_id,
                    1 if observed else 0,
                ),
            )
            msg_id = int(cur.fetchone()["id"])
            if num_tool_calls > 0:
                cur.execute(
                    f"""
                    UPDATE {self._tenant_table('sessions')}
                    SET message_count = message_count + 1,
                        tool_call_count = tool_call_count + %s
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (num_tool_calls, self.tenant_id, session_id),
                )
            else:
                cur.execute(
                    f"""
                    UPDATE {self._tenant_table('sessions')}
                    SET message_count = message_count + 1
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (self.tenant_id, session_id),
                )
            return msg_id

        return self._execute_write(_do)

    def get_messages(self, session_id: str, include_inactive: bool = False) -> List[Dict[str, Any]]:
        active_clause = "" if include_inactive else " AND active = 1"
        rows = self._fetchall(
            f"""
            SELECT * FROM {self._tenant_table('messages')}
            WHERE tenant_id = %s AND session_id = %s{active_clause}
            ORDER BY id
            """,
            (self.tenant_id, session_id),
        )
        return self._hydrate_messages(rows)

    def _hydrate_messages(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        result = []
        for row in rows:
            msg = dict(row)
            msg.pop("search_text", None)
            msg.pop("search_vector", None)
            if "content" in msg:
                msg["content"] = self._decode_content(msg["content"])
            if msg.get("tool_calls"):
                if isinstance(msg["tool_calls"], str):
                    try:
                        msg["tool_calls"] = json.loads(msg["tool_calls"])
                    except (json.JSONDecodeError, TypeError):
                        msg["tool_calls"] = []
            result.append(msg)
        return result

    def get_messages_around(
        self,
        session_id: str,
        around_message_id: int,
        window: int = 5,
    ) -> Dict[str, Any]:
        if window < 0:
            window = 0
        anchor = self._fetchone(
            f"""
            SELECT 1 FROM {self._tenant_table('messages')}
            WHERE tenant_id = %s AND id = %s AND session_id = %s LIMIT 1
            """,
            (self.tenant_id, around_message_id, session_id),
        )
        if not anchor:
            return {"window": [], "messages_before": 0, "messages_after": 0}

        before_rows = self._fetchall(
            f"""
            SELECT * FROM {self._tenant_table('messages')}
            WHERE tenant_id = %s AND session_id = %s AND id <= %s
            ORDER BY id DESC LIMIT %s
            """,
            (self.tenant_id, session_id, around_message_id, window + 1),
        )
        after_rows = self._fetchall(
            f"""
            SELECT * FROM {self._tenant_table('messages')}
            WHERE tenant_id = %s AND session_id = %s AND id > %s
            ORDER BY id ASC LIMIT %s
            """,
            (self.tenant_id, session_id, around_message_id, window),
        )
        rows = list(reversed(before_rows)) + after_rows
        result = self._hydrate_messages(rows)
        messages_before = max(0, len(before_rows) - 1)
        return {
            "window": result,
            "messages_before": messages_before,
            "messages_after": len(after_rows),
        }

    def get_messages_as_conversation(
        self,
        session_id: str,
        include_ancestors: bool = False,
        include_inactive: bool = False,
    ) -> List[Dict[str, Any]]:
        session_ids = [session_id]
        if include_ancestors:
            session_ids = self._session_lineage_root_to_tip(session_id)

        active_clause = "" if include_inactive else " AND active = 1"
        ph = ",".join(["%s"] * len(session_ids))
        rows = self._fetchall(
            f"""
            SELECT role, content, tool_call_id, tool_calls, tool_name,
                   finish_reason, reasoning, reasoning_content, reasoning_details,
                   codex_reasoning_items, codex_message_items, platform_message_id,
                   observed, timestamp
            FROM {self._tenant_table('messages')}
            WHERE tenant_id = %s AND session_id IN ({ph}){active_clause}
            ORDER BY timestamp, id
            """,
            [self.tenant_id, *session_ids],
        )

        messages = []
        for row in rows:
            content = self._decode_content(row["content"])
            if row["role"] in {"user", "assistant"} and isinstance(content, str):
                content = sanitize_context(content).strip()
            msg: Dict[str, Any] = {"role": row["role"], "content": content}
            if row["timestamp"]:
                msg["timestamp"] = row["timestamp"]
            if row["tool_call_id"]:
                msg["tool_call_id"] = row["tool_call_id"]
            if row["tool_name"]:
                msg["tool_name"] = row["tool_name"]
            if row["tool_calls"]:
                tc = row["tool_calls"]
                if isinstance(tc, str):
                    try:
                        tc = json.loads(tc)
                    except (json.JSONDecodeError, TypeError):
                        tc = []
                msg["tool_calls"] = tc
            if row["platform_message_id"]:
                msg["message_id"] = row["platform_message_id"]
            if row["observed"]:
                msg["observed"] = True
            if row["role"] == "assistant":
                for key in ("finish_reason", "reasoning", "reasoning_content"):
                    if row.get(key):
                        msg[key] = row[key]
                for key in ("reasoning_details", "codex_reasoning_items", "codex_message_items"):
                    if row.get(key):
                        val = row[key]
                        if isinstance(val, str):
                            try:
                                val = json.loads(val)
                            except (json.JSONDecodeError, TypeError):
                                val = None
                        msg[key.replace("_json", "") if False else key] = val
            messages.append(msg)
        return messages

    def _session_lineage_root_to_tip(self, session_id: str) -> List[str]:
        if not session_id:
            return [session_id]
        chain: list[str] = []
        current = session_id
        seen: set[str] = set()
        for _ in range(100):
            if not current or current in seen:
                break
            seen.add(current)
            chain.append(current)
            row = self._fetchone(
                f"""
                SELECT parent_session_id FROM {self._tenant_table('sessions')}
                WHERE tenant_id = %s AND id = %s
                """,
                (self.tenant_id, current),
            )
            if not row:
                break
            current = row.get("parent_session_id")
        return list(reversed(chain)) or [session_id]

    def replace_messages(self, session_id: str, messages: List[Dict[str, Any]]) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"DELETE FROM {self._tenant_table('messages')} WHERE tenant_id = %s AND session_id = %s",
                (self.tenant_id, session_id),
            )
            inserted, tool_calls = self._insert_message_rows(cur, session_id, messages)
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET message_count = %s, tool_call_count = %s
                WHERE tenant_id = %s AND id = %s
                """,
                (inserted, tool_calls, self.tenant_id, session_id),
            )

        self._execute_write(_do)

    def _insert_message_rows(self, cur, session_id: str, messages: List[Dict[str, Any]]) -> tuple[int, int]:
        now_ts = time.time()
        inserted = 0
        tool_calls_total = 0
        for msg in messages:
            role = msg.get("role", "unknown")
            tool_calls = msg.get("tool_calls")
            message_timestamp = now_ts
            if msg.get("timestamp") is not None:
                try:
                    ts_value = msg.get("timestamp")
                    message_timestamp = float(ts_value.timestamp() if hasattr(ts_value, "timestamp") else ts_value)
                except (TypeError, ValueError):
                    pass
            cur.execute(
                f"""
                INSERT INTO {self._tenant_table('messages')}
                    (tenant_id, session_id, role, content, tool_call_id, tool_calls,
                     tool_name, timestamp, token_count, finish_reason, reasoning,
                     reasoning_content, reasoning_details, codex_reasoning_items,
                     codex_message_items, platform_message_id, observed, active, compacted)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    self.tenant_id,
                    session_id,
                    role,
                    self._encode_content(msg.get("content")),
                    msg.get("tool_call_id"),
                    json.dumps(tool_calls) if tool_calls else None,
                    msg.get("tool_name"),
                    message_timestamp,
                    msg.get("token_count"),
                    msg.get("finish_reason"),
                    msg.get("reasoning"),
                    msg.get("reasoning_content"),
                    json.dumps(msg.get("reasoning_details")) if msg.get("reasoning_details") else None,
                    json.dumps(msg.get("codex_reasoning_items")) if msg.get("codex_reasoning_items") else None,
                    json.dumps(msg.get("codex_message_items")) if msg.get("codex_message_items") else None,
                    msg.get("platform_message_id"),
                    1 if msg.get("observed") else 0,
                    1 if msg.get("active", True) else 0,
                    1 if msg.get("compacted") else 0,
                ),
            )
            inserted += 1
            if tool_calls:
                tool_calls_total += len(tool_calls) if isinstance(tool_calls, list) else 1
        return inserted, tool_calls_total

    def rewind_to_message(self, session_id: str, target_message_id: int) -> Dict[str, Any]:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table('messages')}
                SET active = 0
                WHERE tenant_id = %s AND session_id = %s AND id >= %s AND active = 1
                RETURNING id
                """,
                (self.tenant_id, session_id, target_message_id),
            )
            deactivated = [int(r["id"]) for r in cur.fetchall()]
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET rewind_count = rewind_count + 1,
                    message_count = (
                        SELECT COUNT(*) FROM {self._tenant_table('messages')}
                        WHERE tenant_id = %s AND session_id = %s AND active = 1
                    )
                WHERE tenant_id = %s AND id = %s
                """,
                (self.tenant_id, session_id, self.tenant_id, session_id),
            )
            return {"deactivated_ids": deactivated, "count": len(deactivated)}

        return self._execute_write(_do)

    # ── Listing & search ──

    def list_sessions_rich(
        self,
        source: str = None,
        exclude_sources: List[str] = None,
        limit: int = 20,
        offset: int = 0,
        include_children: bool = False,
        min_message_count: int = 0,
        project_compression_tips: bool = True,  # noqa: ARG002
        order_by_last_active: bool = False,
        include_archived: bool = False,
        archived_only: bool = False,
        id_query: str = None,
    ) -> List[Dict[str, Any]]:
        where: list[str] = ["s.tenant_id = %s"]
        params: list = [self.tenant_id]

        if not include_children:
            where.append(sql.listable_child_sql("s", self.schema))
            where.append(f"{sql.delegate_from_json('s.model_config')} IS NULL")

        if source:
            where.append("s.source = %s")
            params.append(source)
        if exclude_sources:
            ph = ",".join(["%s"] * len(exclude_sources))
            where.append(f"s.source NOT IN ({ph})")
            params.extend(exclude_sources)
        if min_message_count > 0:
            where.append("s.message_count >= %s")
            params.append(min_message_count)
        if archived_only:
            where.append("s.archived = 1")
        elif not include_archived:
            where.append("s.archived = 0")

        user_clause = self._user_filter("s", params)

        if id_query and id_query.strip():
            needle = f"%{id_query.strip().lower()}%"
            where.append("LOWER(s.id) LIKE %s")
            params.append(needle)

        where_sql = " AND ".join(where) + user_clause
        order = "last_active DESC, s.started_at DESC" if order_by_last_active else "s.started_at DESC"

        rows = self._fetchall(
            f"""
            SELECT s.*,
                COALESCE(
                    (SELECT SUBSTRING(REPLACE(REPLACE(m.content, E'\\n', ' '), E'\\r', ' '), 1, 63)
                     FROM {self._tenant_table('messages')} m
                     WHERE m.tenant_id = s.tenant_id
                       AND m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                     ORDER BY m.timestamp, m.id LIMIT 1),
                    ''
                ) AS _preview_raw,
                COALESCE(
                    (SELECT MAX(m2.timestamp) FROM {self._tenant_table('messages')} m2
                     WHERE m2.tenant_id = s.tenant_id AND m2.session_id = s.id),
                    s.started_at
                ) AS last_active
            FROM {self._tenant_table('sessions')} s
            WHERE {where_sql}
            ORDER BY {order}, s.id DESC
            LIMIT %s OFFSET %s
            """,
            [*params, limit, offset],
        )

        sessions = []
        for row in rows:
            s = dict(row)
            raw = (s.pop("_preview_raw", "") or "").strip()
            s["preview"] = raw[:60] + ("…" if len(raw) > 60 else "") if raw else ""
            if isinstance(s.get("model_config"), (dict, list)):
                s["model_config"] = json.dumps(s["model_config"])
            sessions.append(s)
        return sessions

    @staticmethod
    def _sanitize_fts_query(query: str) -> str:
        return query.strip()

    def search_messages(
        self,
        query: str,
        source_filter: List[str] = None,
        exclude_sources: List[str] = None,
        role_filter: List[str] = None,
        limit: int = 20,
        offset: int = 0,
        sort: str = None,
        include_inactive: bool = False,
    ) -> List[Dict[str, Any]]:
        if not self._fts_enabled or not query or not query.strip():
            return []

        query = self._sanitize_fts_query(query)
        sort_norm = (sort or "").strip().lower()
        if sort_norm not in ("newest", "oldest"):
            sort_norm = None

        where = ["m.tenant_id = %s", "s.tenant_id = m.tenant_id"]
        params: list = [self.tenant_id]

        # pg_trgm ILIKE for CJK / substring; tsvector for Latin keyword search.
        use_trgm = any(ord(ch) > 0x2E80 for ch in query)
        if use_trgm:
            where.append("m.search_text ILIKE %s")
            params.append(f"%{query}%")
            if sort_norm == "oldest":
                order_sql = "ORDER BY m.timestamp ASC"
            else:
                order_sql = "ORDER BY m.timestamp DESC"
        else:
            where.append("m.search_vector @@ plainto_tsquery('simple', %s)")
            params.append(query)
            if sort_norm == "newest":
                order_sql = "ORDER BY m.timestamp DESC, rank DESC"
            elif sort_norm == "oldest":
                order_sql = "ORDER BY m.timestamp ASC, rank DESC"
            else:
                order_sql = "ORDER BY rank DESC"

        if not include_inactive:
            where.append("(m.active = 1 OR m.compacted = 1)")

        if source_filter is not None:
            ph = ",".join(["%s"] * len(source_filter))
            where.append(f"s.source IN ({ph})")
            params.extend(source_filter)
        if exclude_sources is not None:
            ph = ",".join(["%s"] * len(exclude_sources))
            where.append(f"s.source NOT IN ({ph})")
            params.extend(exclude_sources)
        if role_filter:
            ph = ",".join(["%s"] * len(role_filter))
            where.append(f"m.role IN ({ph})")
            params.extend(role_filter)

        user_clause = self._user_filter("s", params)
        if use_trgm:
            rows = self._fetchall(
                f"""
                SELECT m.id, m.session_id, m.role, m.content, m.timestamp, m.tool_name,
                       s.source, s.model, s.started_at AS session_started,
                       SUBSTRING(m.search_text, 1, 120) AS snippet
                FROM {self._tenant_table('messages')} m
                JOIN {self._tenant_table('sessions')} s
                  ON s.tenant_id = m.tenant_id AND s.id = m.session_id
                WHERE {' AND '.join(where)}{user_clause}
                {order_sql}
                LIMIT %s OFFSET %s
                """,
                [*params, limit, offset],
            )
        else:
            rows = self._fetchall(
                f"""
                SELECT m.id, m.session_id, m.role, m.content, m.timestamp, m.tool_name,
                       s.source, s.model, s.started_at AS session_started,
                       ts_headline('simple', m.search_text, plainto_tsquery('simple', %s)) AS snippet,
                       ts_rank(m.search_vector, plainto_tsquery('simple', %s)) AS rank
                FROM {self._tenant_table('messages')} m
                JOIN {self._tenant_table('sessions')} s
                  ON s.tenant_id = m.tenant_id AND s.id = m.session_id
                WHERE {' AND '.join(where)}{user_clause}
                {order_sql}
                LIMIT %s OFFSET %s
                """,
                [query, query, *params, limit, offset],
            )
        return [dict(r) for r in rows]

    def session_count(
        self,
        source: str = None,
        user_id: str = None,
        min_message_count: int = 0,
        include_archived: bool = False,
        archived_only: bool = False,
        exclude_children: bool = False,
        exclude_sources: List[str] = None,
    ) -> int:
        """Count sessions, optionally filtered by source and archive state.

        Mirrors SQLite :meth:`hermes_state.SessionDB.session_count` so web
        dashboard totals align with ``list_sessions_rich`` pages.
        """
        where: list[str] = ["s.tenant_id = %s"]
        params: list = [self.tenant_id]

        if exclude_children:
            where.append(sql.listable_child_sql("s", self.schema))
            where.append(f"{sql.delegate_from_json('s.model_config')} IS NULL")

        if source:
            where.append("s.source = %s")
            params.append(source)
        if exclude_sources:
            ph = ",".join(["%s"] * len(exclude_sources))
            where.append(f"s.source NOT IN ({ph})")
            params.extend(exclude_sources)
        if min_message_count > 0:
            where.append("s.message_count >= %s")
            params.append(min_message_count)
        if archived_only:
            where.append("s.archived = 1")
        elif not include_archived:
            where.append("s.archived = 0")

        uid = user_id or self._user_id
        if uid:
            where.append("s.user_id = %s")
            params.append(uid)

        row = self._fetchone(
            f"SELECT COUNT(*) AS c FROM {self._tenant_table('sessions')} s "
            f"WHERE {' AND '.join(where)}",
            params,
        )
        return int(row["c"]) if row else 0

    def message_count(self, session_id: str = None) -> int:
        if session_id:
            row = self._fetchone(
                f"""
                SELECT COUNT(*) AS c FROM {self._tenant_table('messages')}
                WHERE tenant_id = %s AND session_id = %s AND active = 1
                """,
                (self.tenant_id, session_id),
            )
        else:
            row = self._fetchone(
                f"SELECT COUNT(*) AS c FROM {self._tenant_table('messages')} WHERE tenant_id = %s",
                (self.tenant_id,),
            )
        return int(row["c"]) if row else 0

    # ── Delete ──

    @staticmethod
    def _remove_session_files(sessions_dir: Optional[Path], session_id: str) -> None:
        if not sessions_dir:
            return
        try:
            for pattern in (f"{session_id}.json", f"{session_id}.jsonl", f"request_dump_{session_id}*"):
                for p in sessions_dir.glob(pattern):
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def delete_session(self, session_id: str, sessions_dir: Optional[Path] = None) -> bool:
        removed_delegate_ids: List[str] = []

        def _do(_conn, cur):
            cur.execute(
                f"SELECT COUNT(*) AS c FROM {self._tenant_table('sessions')} WHERE tenant_id = %s AND id = %s",
                (self.tenant_id, session_id),
            )
            if int(cur.fetchone()["c"]) == 0:
                return False
            removed_delegate_ids.extend(_delete_delegate_children(cur, self.tenant_id, self.schema, [session_id]))
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET parent_session_id = NULL
                WHERE tenant_id = %s AND parent_session_id = %s
                """,
                (self.tenant_id, session_id),
            )
            cur.execute(
                f"DELETE FROM {self._tenant_table('messages')} WHERE tenant_id = %s AND session_id = %s",
                (self.tenant_id, session_id),
            )
            cur.execute(
                f"DELETE FROM {self._tenant_table('sessions')} WHERE tenant_id = %s AND id = %s",
                (self.tenant_id, session_id),
            )
            return True

        deleted = self._execute_write(_do)
        if deleted:
            for sid in [*removed_delegate_ids, session_id]:
                self._remove_session_files(sessions_dir, sid)
        return bool(deleted)

    def delete_sessions(self, session_ids: List[str], sessions_dir: Optional[Path] = None) -> int:
        count = 0
        for sid in session_ids:
            if self.delete_session(sid, sessions_dir=sessions_dir):
                count += 1
        return count

    def clear_messages(self, session_id: str) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"DELETE FROM {self._tenant_table('messages')} WHERE tenant_id = %s AND session_id = %s",
                (self.tenant_id, session_id),
            )
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET message_count = 0, tool_call_count = 0
                WHERE tenant_id = %s AND id = %s
                """,
                (self.tenant_id, session_id),
            )

        self._execute_write(_do)

    # ── Meta ──

    def get_meta(self, key: str) -> Optional[str]:
        row = self._fetchone(
            f"SELECT value FROM {self._tenant_table('state_meta')} WHERE tenant_id = %s AND key = %s",
            (self.tenant_id, key),
        )
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"""
                INSERT INTO {self._tenant_table('state_meta')} (tenant_id, key, value)
                VALUES (%s, %s, %s)
                ON CONFLICT (tenant_id, key) DO UPDATE SET value = EXCLUDED.value
                """,
                (self.tenant_id, key, value),
            )

        self._execute_write(_do)

    # ── Handoff ──

    def request_handoff(self, session_id: str, platform: str) -> bool:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET handoff_state = 'pending', handoff_platform = %s, handoff_error = NULL
                WHERE tenant_id = %s AND id = %s AND (handoff_state IS NULL OR handoff_state = 'failed')
                """,
                (platform, self.tenant_id, session_id),
            )
            return cur.rowcount > 0

        return bool(self._execute_write(_do))

    def get_handoff_state(self, session_id: str) -> Optional[Dict[str, Any]]:
        row = self.get_session(session_id)
        if not row:
            return None
        return {
            "state": row.get("handoff_state"),
            "platform": row.get("handoff_platform"),
            "error": row.get("handoff_error"),
        }

    def list_pending_handoffs(self) -> List[Dict[str, Any]]:
        params: list = [self.tenant_id]
        user_clause = self._user_filter("s", params)
        return self._fetchall(
            f"""
            SELECT id, source, handoff_platform, started_at
            FROM {self._tenant_table('sessions')} s
            WHERE tenant_id = %s AND handoff_state = 'pending'{user_clause}
            ORDER BY started_at
            """,
            params,
        )

    def claim_handoff(self, session_id: str) -> bool:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET handoff_state = 'claimed'
                WHERE tenant_id = %s AND id = %s AND handoff_state = 'pending'
                """,
                (self.tenant_id, session_id),
            )
            return cur.rowcount > 0

        return bool(self._execute_write(_do))

    def complete_handoff(self, session_id: str) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET handoff_state = 'completed'
                WHERE tenant_id = %s AND id = %s
                """,
                (self.tenant_id, session_id),
            )

        self._execute_write(_do)

    def fail_handoff(self, session_id: str, error: str) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET handoff_state = 'failed', handoff_error = %s
                WHERE tenant_id = %s AND id = %s
                """,
                (error[:500], self.tenant_id, session_id),
            )

        self._execute_write(_do)

    # ── Export ──

    def export_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        session = self.get_session(session_id)
        if not session:
            return None
        return {"session": session, "messages": self.get_messages(session_id, include_inactive=True)}

    def export_all(self, source: str = None) -> List[Dict[str, Any]]:
        sessions = self.list_sessions_rich(source=source, limit=10000, include_children=True)
        return [self.export_session(s["id"]) for s in sessions if self.export_session(s["id"])]

    # ── Session metadata updates ──

    def update_session_meta(self, session_id: str, **fields) -> None:
        allowed = {
            "model",
            "model_config",
            "system_prompt",
            "cwd",
            "billing_provider",
            "billing_base_url",
            "billing_mode",
        }
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not updates:
            return

        def _do(_conn, cur):
            sets = []
            params: list = []
            for key, val in updates.items():
                if key == "model_config" and isinstance(val, dict):
                    val = json.dumps(val)
                sets.append(f"{key} = %s")
                params.append(val)
            params.extend([self.tenant_id, session_id])
            cur.execute(
                f"UPDATE {self._tenant_table('sessions')} SET {', '.join(sets)} "
                f"WHERE tenant_id = %s AND id = %s",
                params,
            )

        self._execute_write(_do)

    def update_system_prompt(self, session_id: str, system_prompt: str) -> None:
        self.update_session_meta(session_id, system_prompt=system_prompt)

    def update_session_model(self, session_id: str, model: str) -> None:
        def _do(_conn, cur):
            cur.execute(
                f"UPDATE {self._tenant_table('sessions')} SET model = %s "
                f"WHERE tenant_id = %s AND id = %s",
                (model, self.tenant_id, session_id),
            )

        self._execute_write(_do)

    def update_token_counts(
        self,
        session_id: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        model: str = None,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        reasoning_tokens: int = 0,
        estimated_cost_usd: Optional[float] = None,
        actual_cost_usd: Optional[float] = None,
        cost_status: Optional[str] = None,
        cost_source: Optional[str] = None,
        pricing_version: Optional[str] = None,
        billing_provider: Optional[str] = None,
        billing_base_url: Optional[str] = None,
        billing_mode: Optional[str] = None,
        api_call_count: int = 0,
        absolute: bool = False,
    ) -> None:
        self._insert_session_row(session_id, "unknown", model=model)
        if absolute:
            sql_stmt = f"""
                UPDATE {self._tenant_table('sessions')} SET
                   input_tokens = %s, output_tokens = %s,
                   cache_read_tokens = %s, cache_write_tokens = %s,
                   reasoning_tokens = %s,
                   estimated_cost_usd = COALESCE(%s, 0),
                   actual_cost_usd = CASE WHEN %s IS NULL THEN actual_cost_usd ELSE %s END,
                   cost_status = COALESCE(%s, cost_status),
                   cost_source = COALESCE(%s, cost_source),
                   pricing_version = COALESCE(%s, pricing_version),
                   billing_provider = COALESCE(billing_provider, %s),
                   billing_base_url = COALESCE(billing_base_url, %s),
                   billing_mode = COALESCE(billing_mode, %s),
                   model = COALESCE(model, %s),
                   api_call_count = %s
                WHERE tenant_id = %s AND id = %s
            """
        else:
            sql_stmt = f"""
                UPDATE {self._tenant_table('sessions')} SET
                   input_tokens = input_tokens + %s,
                   output_tokens = output_tokens + %s,
                   cache_read_tokens = cache_read_tokens + %s,
                   cache_write_tokens = cache_write_tokens + %s,
                   reasoning_tokens = reasoning_tokens + %s,
                   estimated_cost_usd = COALESCE(estimated_cost_usd, 0) + COALESCE(%s, 0),
                   actual_cost_usd = CASE WHEN %s IS NULL THEN actual_cost_usd
                       ELSE COALESCE(actual_cost_usd, 0) + %s END,
                   cost_status = COALESCE(%s, cost_status),
                   cost_source = COALESCE(%s, cost_source),
                   pricing_version = COALESCE(%s, pricing_version),
                   billing_provider = COALESCE(billing_provider, %s),
                   billing_base_url = COALESCE(billing_base_url, %s),
                   billing_mode = COALESCE(billing_mode, %s),
                   model = COALESCE(model, %s),
                   api_call_count = COALESCE(api_call_count, 0) + %s
                WHERE tenant_id = %s AND id = %s
            """
        params = (
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            reasoning_tokens,
            estimated_cost_usd,
            actual_cost_usd,
            actual_cost_usd,
            cost_status,
            cost_source,
            pricing_version,
            billing_provider,
            billing_base_url,
            billing_mode,
            model,
            api_call_count,
            self.tenant_id,
            session_id,
        )

        def _do(_conn, cur):
            cur.execute(sql_stmt, params)

        self._execute_write(_do)

    def archive_and_compact(self, session_id: str, compacted_messages: List[Dict[str, Any]]) -> int:
        def _do(_conn, cur):
            cur.execute(
                f"""
                UPDATE {self._tenant_table('messages')}
                SET active = 0, compacted = 1
                WHERE tenant_id = %s AND session_id = %s AND active = 1
                """,
                (self.tenant_id, session_id),
            )
            inserted, tool_calls_total = self._insert_message_rows(cur, session_id, compacted_messages)
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET message_count = %s, tool_call_count = %s
                WHERE tenant_id = %s AND id = %s
                """,
                (inserted, tool_calls_total, self.tenant_id, session_id),
            )
            return inserted

        return self._execute_write(_do)

    def get_compression_tip(self, session_id: str) -> Optional[str]:
        current = session_id
        for _ in range(100):
            row = self._fetchone(
                f"""
                SELECT id FROM {self._tenant_table('sessions')}
                WHERE tenant_id = %s AND parent_session_id = %s
                  AND started_at >= (
                      SELECT ended_at FROM {self._tenant_table('sessions')}
                      WHERE tenant_id = %s AND id = %s AND end_reason = 'compression'
                  )
                ORDER BY started_at DESC LIMIT 1
                """,
                (self.tenant_id, current, self.tenant_id, current),
            )
            if not row:
                return current
            current = row["id"]
        return current

    def resolve_resume_session_id(self, session_id: str) -> str:
        if not session_id:
            return session_id
        try:
            tip = self.get_compression_tip(session_id)
        except Exception:
            tip = session_id
        if tip and tip != session_id:
            session_id = tip
        if self._fetchone(
            f"SELECT 1 FROM {self._tenant_table('messages')} "
            f"WHERE tenant_id = %s AND session_id = %s LIMIT 1",
            (self.tenant_id, session_id),
        ):
            return session_id
        current = session_id
        seen = {current}
        for _ in range(32):
            row = self._fetchone(
                f"""
                SELECT id FROM {self._tenant_table('sessions')}
                WHERE tenant_id = %s AND parent_session_id = %s
                ORDER BY started_at DESC, id DESC LIMIT 1
                """,
                (self.tenant_id, current),
            )
            if not row:
                return session_id
            child_id = row["id"]
            if not child_id or child_id in seen:
                return session_id
            seen.add(child_id)
            if self._fetchone(
                f"SELECT 1 FROM {self._tenant_table('messages')} "
                f"WHERE tenant_id = %s AND session_id = %s LIMIT 1",
                (self.tenant_id, child_id),
            ):
                return child_id
            current = child_id
        return session_id

    def get_session_by_title(self, title: str) -> Optional[Dict[str, Any]]:
        return self._fetchone(
            f"SELECT * FROM {self._tenant_table('sessions')} "
            f"WHERE tenant_id = %s AND title = %s",
            (self.tenant_id, title),
        )

    def resolve_session_by_title(self, title: str) -> Optional[str]:
        row = self.get_session_by_title(title)
        return row["id"] if row else None

    def get_next_title_in_lineage(self, base_title: str) -> str:
        if not base_title:
            return base_title
        rows = self._fetchall(
            f"""
            SELECT title FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND title LIKE %s
            """,
            (self.tenant_id, f"{base_title}%"),
        )
        max_num = 0
        for row in rows:
            t = row.get("title") or ""
            if t == base_title:
                max_num = max(max_num, 1)
            m = re.match(rf"^{re.escape(base_title)} #(\d+)$", t)
            if m:
                max_num = max(max_num, int(m.group(1)))
        return f"{base_title} #{max_num + 1}"

    def list_recent_user_messages(
        self,
        session_id: str,
        limit: int = 20,
        include_inactive: bool = False,
    ) -> List[Dict[str, Any]]:
        active_clause = "" if include_inactive else " AND active = 1"
        rows = self._fetchall(
            f"""
            SELECT id, timestamp, content FROM {self._tenant_table('messages')}
            WHERE tenant_id = %s AND session_id = %s AND role = 'user'{active_clause}
            ORDER BY id DESC LIMIT %s
            """,
            (self.tenant_id, session_id, int(limit)),
        )
        result = []
        for row in rows:
            decoded = self._decode_content(row["content"])
            if isinstance(decoded, list):
                text_parts = [
                    p.get("text", "")
                    for p in decoded
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                preview = " ".join(t for t in text_parts if t).strip() or "[multimodal content]"
            else:
                preview = decoded if isinstance(decoded, str) else ""
            preview = " ".join(str(preview).split())
            if len(preview) > 80:
                preview = preview[:77] + "..."
            result.append({"id": row["id"], "timestamp": row["timestamp"], "preview": preview})
        return result

    def delete_session_if_empty(self, session_id: str, sessions_dir: Optional[Path] = None) -> bool:
        def _do(_conn, cur):
            cur.execute(
                f"""
                DELETE FROM {self._tenant_table('sessions')} s
                WHERE s.tenant_id = %s AND s.id = %s
                  AND s.title IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM {self._tenant_table('messages')} m
                      WHERE m.tenant_id = s.tenant_id AND m.session_id = s.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM {self._tenant_table('sessions')} child
                      WHERE child.tenant_id = s.tenant_id AND child.parent_session_id = s.id
                  )
                """,
                (self.tenant_id, session_id),
            )
            return cur.rowcount > 0

        deleted = self._execute_write(_do)
        if deleted:
            self._remove_session_files(sessions_dir, session_id)
        return bool(deleted)

    def prune_empty_ghost_sessions(self, sessions_dir: Optional[Path] = None) -> int:
        cutoff = time.time() - 86400

        def _do(_conn, cur):
            cur.execute(
                f"""
                SELECT s.id FROM {self._tenant_table('sessions')} s
                WHERE s.tenant_id = %s AND s.source = 'tui'
                  AND s.title IS NULL AND s.ended_at IS NOT NULL AND s.started_at < %s
                  AND NOT EXISTS (
                      SELECT 1 FROM {self._tenant_table('messages')} m
                      WHERE m.tenant_id = s.tenant_id AND m.session_id = s.id
                  )
                """,
                (self.tenant_id, cutoff),
            )
            ids = [r["id"] for r in cur.fetchall()]
            if ids:
                ph = ",".join(["%s"] * len(ids))
                cur.execute(
                    f"DELETE FROM {self._tenant_table('sessions')} "
                    f"WHERE tenant_id = %s AND id IN ({ph})",
                    [self.tenant_id, *ids],
                )
            return ids

        removed_ids = self._execute_write(_do) or []
        if sessions_dir and removed_ids:
            for sid in removed_ids:
                self._remove_session_files(sessions_dir, sid)
        return len(removed_ids)

    def finalize_orphaned_compression_sessions(self) -> int:
        cutoff = time.time() - 604800

        def _do(_conn, cur):
            now = time.time()
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')} s
                SET ended_at = %s, end_reason = 'orphaned_compression'
                WHERE s.tenant_id = %s
                  AND s.api_call_count = 0
                  AND s.end_reason IS NULL AND s.ended_at IS NULL
                  AND s.started_at < %s
                  AND s.parent_session_id IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM {self._tenant_table('sessions')} p
                      WHERE p.tenant_id = s.tenant_id
                        AND p.id = s.parent_session_id
                        AND p.end_reason = 'compression'
                        AND p.ended_at IS NOT NULL
                  )
                  AND EXISTS (
                      SELECT 1 FROM {self._tenant_table('messages')} m
                      WHERE m.tenant_id = s.tenant_id AND m.session_id = s.id
                  )
                """,
                (now, self.tenant_id, cutoff),
            )
            return cur.rowcount

        return self._execute_write(_do) or 0

    def count_empty_sessions(self) -> int:
        """Return the count of empty, non-active, non-archived sessions.

        "Empty" = ``message_count = 0`` AND the session has ended
        (``ended_at IS NOT NULL``) AND is not archived. Matches the safety
        contract used by :meth:`prune_sessions` and :meth:`delete_empty_sessions`.
        """
        params: list = [self.tenant_id]
        user_clause = self._user_filter(alias="", params=params)
        row = self._fetchone(
            f"""
            SELECT COUNT(*) AS c FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s
              AND message_count = 0
              AND ended_at IS NOT NULL
              AND archived = 0{user_clause}
            """,
            params,
        )
        return int(row["c"]) if row else 0

    def delete_empty_sessions(
        self,
        sessions_dir: Optional[Path] = None,
    ) -> int:
        """Delete every empty, ended, non-archived session for this tenant.

        Orphans children whose parent is in the kill list (``parent_session_id``
        set to ``NULL``) rather than cascade-deleting them, matching SQLite
        ``delete_session`` / ``prune_sessions`` semantics.
        """
        removed_ids: List[str] = []

        def _do(_conn, cur):
            params: list = [self.tenant_id]
            user_clause = self._user_filter(alias="", params=params)
            cur.execute(
                f"""
                SELECT id FROM {self._tenant_table('sessions')}
                WHERE tenant_id = %s
                  AND message_count = 0
                  AND ended_at IS NOT NULL
                  AND archived = 0{user_clause}
                """,
                params,
            )
            session_ids = [row["id"] for row in cur.fetchall()]
            if not session_ids:
                return 0

            ph = ",".join(["%s"] * len(session_ids))
            cur.execute(
                f"""
                UPDATE {self._tenant_table('sessions')}
                SET parent_session_id = NULL
                WHERE tenant_id = %s AND parent_session_id IN ({ph})
                """,
                [self.tenant_id, *session_ids],
            )
            for sid in session_ids:
                cur.execute(
                    f"DELETE FROM {self._tenant_table('messages')} "
                    f"WHERE tenant_id = %s AND session_id = %s",
                    (self.tenant_id, sid),
                )
                cur.execute(
                    f"DELETE FROM {self._tenant_table('sessions')} "
                    f"WHERE tenant_id = %s AND id = %s",
                    (self.tenant_id, sid),
                )
                removed_ids.append(sid)
            return len(session_ids)

        count = self._execute_write(_do) or 0
        for sid in removed_ids:
            self._remove_session_files(sessions_dir, sid)
        return count

    def prune_sessions(
        self,
        older_than_days: int = 90,
        sessions_dir: Optional[Path] = None,
    ) -> int:
        cutoff = time.time() - older_than_days * 86400
        rows = self._fetchall(
            f"""
            SELECT id FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND ended_at IS NOT NULL AND ended_at < %s
            """,
            (self.tenant_id, cutoff),
        )
        ids = [r["id"] for r in rows]
        return self.delete_sessions(ids, sessions_dir=sessions_dir) if ids else 0

    def vacuum(self) -> int:
        """No-op on PostgreSQL (autovacuum handles space reclamation)."""
        return 0

    def maybe_auto_prune_and_vacuum(
        self,
        retention_days: int = 90,
        min_interval_hours: int = 24,
        vacuum: bool = True,  # noqa: ARG002
        sessions_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {"skipped": False, "pruned": 0, "vacuumed": False}
        try:
            last_raw = self.get_meta("last_auto_prune")
            now = time.time()
            if last_raw:
                try:
                    if now - float(last_raw) < min_interval_hours * 3600:
                        result["skipped"] = True
                        return result
                except (TypeError, ValueError):
                    pass
            pruned = self.prune_sessions(older_than_days=retention_days, sessions_dir=sessions_dir)
            result["pruned"] = pruned
            self.set_meta("last_auto_prune", str(now))
            if pruned > 0:
                logger.info(
                    "PostgreSQL session store: pruned %d session(s) older than %d days",
                    pruned,
                    retention_days,
                )
        except Exception as exc:
            logger.warning("PostgreSQL session auto-maintenance failed: %s", exc)
            result["error"] = str(exc)
        return result

    # ── Analytics (dashboard /api/analytics/*, InsightsEngine) ──

    _INSIGHTS_SESSION_COLS = (
        "id, source, model, started_at, ended_at, "
        "message_count, tool_call_count, input_tokens, output_tokens, "
        "cache_read_tokens, cache_write_tokens, billing_provider, "
        "billing_base_url, billing_mode, estimated_cost_usd, "
        "actual_cost_usd, cost_status, cost_source"
    )

    def analytics_usage_daily(self, cutoff: float) -> List[Dict[str, Any]]:
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter(alias="", params=params)
        return self._fetchall(
            f"""
            SELECT to_char(to_timestamp(started_at), 'YYYY-MM-DD') AS day,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(cache_read_tokens) AS cache_read_tokens,
                   SUM(reasoning_tokens) AS reasoning_tokens,
                   COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost,
                   COALESCE(SUM(actual_cost_usd), 0) AS actual_cost,
                   COUNT(*) AS sessions,
                   SUM(COALESCE(api_call_count, 0)) AS api_calls
            FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND started_at > %s{user_clause}
            GROUP BY 1 ORDER BY 1
            """,
            params,
        )

    def analytics_usage_by_model(self, cutoff: float) -> List[Dict[str, Any]]:
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter(alias="", params=params)
        return self._fetchall(
            f"""
            SELECT model,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost,
                   COUNT(*) AS sessions,
                   SUM(COALESCE(api_call_count, 0)) AS api_calls
            FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND started_at > %s AND model IS NOT NULL{user_clause}
            GROUP BY model
            ORDER BY SUM(input_tokens) + SUM(output_tokens) DESC
            """,
            params,
        )

    def analytics_usage_totals(self, cutoff: float) -> Dict[str, Any]:
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter(alias="", params=params)
        row = self._fetchone(
            f"""
            SELECT SUM(input_tokens) AS total_input,
                   SUM(output_tokens) AS total_output,
                   SUM(cache_read_tokens) AS total_cache_read,
                   SUM(reasoning_tokens) AS total_reasoning,
                   COALESCE(SUM(estimated_cost_usd), 0) AS total_estimated_cost,
                   COALESCE(SUM(actual_cost_usd), 0) AS total_actual_cost,
                   COUNT(*) AS total_sessions,
                   SUM(COALESCE(api_call_count, 0)) AS total_api_calls
            FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND started_at > %s{user_clause}
            """,
            params,
        )
        return dict(row) if row else {}

    def analytics_models_rows(self, cutoff: float) -> List[Dict[str, Any]]:
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter(alias="", params=params)
        return self._fetchall(
            f"""
            SELECT model,
                   billing_provider,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(cache_read_tokens) AS cache_read_tokens,
                   SUM(reasoning_tokens) AS reasoning_tokens,
                   COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost,
                   COALESCE(SUM(actual_cost_usd), 0) AS actual_cost,
                   COUNT(*) AS sessions,
                   SUM(COALESCE(api_call_count, 0)) AS api_calls,
                   SUM(tool_call_count) AS tool_calls,
                   MAX(started_at) AS last_used_at,
                   AVG(input_tokens + output_tokens) AS avg_tokens_per_session
            FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND started_at > %s
              AND model IS NOT NULL AND model != ''{user_clause}
            GROUP BY model, billing_provider
            ORDER BY SUM(input_tokens) + SUM(output_tokens) DESC
            """,
            params,
        )

    def analytics_models_totals(self, cutoff: float) -> Dict[str, Any]:
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter(alias="", params=params)
        row = self._fetchone(
            f"""
            SELECT COUNT(DISTINCT model) AS distinct_models,
                   SUM(input_tokens) AS total_input,
                   SUM(output_tokens) AS total_output,
                   SUM(cache_read_tokens) AS total_cache_read,
                   SUM(reasoning_tokens) AS total_reasoning,
                   COALESCE(SUM(estimated_cost_usd), 0) AS total_estimated_cost,
                   COALESCE(SUM(actual_cost_usd), 0) AS total_actual_cost,
                   COUNT(*) AS total_sessions,
                   SUM(COALESCE(api_call_count, 0)) AS total_api_calls
            FROM {self._tenant_table('sessions')}
            WHERE tenant_id = %s AND started_at > %s
              AND model IS NOT NULL AND model != ''{user_clause}
            """,
            params,
        )
        return dict(row) if row else {}

    def insights_sessions(
        self, cutoff: float, source: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        cols = self._INSIGHTS_SESSION_COLS
        sessions_tbl = self._tenant_table("sessions")
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter(alias="", params=params)
        if source:
            params.append(source)
            return self._fetchall(
                f"""
                SELECT {cols} FROM {sessions_tbl}
                WHERE tenant_id = %s AND started_at >= %s{user_clause} AND source = %s
                ORDER BY started_at DESC
                """,
                params,
            )
        return self._fetchall(
            f"""
            SELECT {cols} FROM {sessions_tbl}
            WHERE tenant_id = %s AND started_at >= %s{user_clause}
            ORDER BY started_at DESC
            """,
            params,
        )

    def insights_tool_name_counts(
        self, cutoff: float, source: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        sessions_tbl = self._tenant_table("sessions")
        messages_tbl = self._tenant_table("messages")
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter("s", params)
        source_clause = ""
        if source:
            source_clause = " AND s.source = %s"
            params.append(source)
        return self._fetchall(
            f"""
            SELECT m.tool_name, COUNT(*) AS count
            FROM {messages_tbl} m
            JOIN {sessions_tbl} s
              ON s.tenant_id = m.tenant_id AND s.id = m.session_id
            WHERE s.tenant_id = %s AND s.started_at >= %s{user_clause}{source_clause}
              AND m.role = 'tool' AND m.tool_name IS NOT NULL
            GROUP BY m.tool_name
            ORDER BY count DESC
            """,
            params,
        )

    def insights_assistant_tool_calls(
        self, cutoff: float, source: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        sessions_tbl = self._tenant_table("sessions")
        messages_tbl = self._tenant_table("messages")
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter("s", params)
        source_clause = ""
        if source:
            source_clause = " AND s.source = %s"
            params.append(source)
        return self._fetchall(
            f"""
            SELECT m.tool_calls, m.timestamp
            FROM {messages_tbl} m
            JOIN {sessions_tbl} s
              ON s.tenant_id = m.tenant_id AND s.id = m.session_id
            WHERE s.tenant_id = %s AND s.started_at >= %s{user_clause}{source_clause}
              AND m.role = 'assistant' AND m.tool_calls IS NOT NULL
            """,
            params,
        )

    def insights_message_stats(
        self, cutoff: float, source: Optional[str] = None,
    ) -> Dict[str, Any]:
        sessions_tbl = self._tenant_table("sessions")
        messages_tbl = self._tenant_table("messages")
        params: list = [self.tenant_id, cutoff]
        user_clause = self._user_filter("s", params)
        source_clause = ""
        if source:
            source_clause = " AND s.source = %s"
            params.append(source)
        row = self._fetchone(
            f"""
            SELECT
                COUNT(*) AS total_messages,
                SUM(CASE WHEN m.role = 'user' THEN 1 ELSE 0 END) AS user_messages,
                SUM(CASE WHEN m.role = 'assistant' THEN 1 ELSE 0 END) AS assistant_messages,
                SUM(CASE WHEN m.role = 'tool' THEN 1 ELSE 0 END) AS tool_messages
            FROM {messages_tbl} m
            JOIN {sessions_tbl} s
              ON s.tenant_id = m.tenant_id AND s.id = m.session_id
            WHERE s.tenant_id = %s AND s.started_at >= %s{user_clause}{source_clause}
            """,
            params,
        )
        return dict(row) if row else {
            "total_messages": 0,
            "user_messages": 0,
            "assistant_messages": 0,
            "tool_messages": 0,
        }

    # ── Orphan session recovery (IdP first login) ──

    def claim_orphan_sessions(self, user_id: str) -> int:
        user_id = str(user_id or "").strip()
        if not user_id:
            return 0
        table = self._tenant_table("sessions")

        def _write(cur):
            cur.execute(
                f"""
                UPDATE {table}
                SET user_id = %s
                WHERE tenant_id = %s
                  AND (user_id IS NULL OR user_id = '')
                """,
                (user_id, self.tenant_id),
            )
            return int(cur.rowcount or 0)

        return int(self._write_tx(_write))

    def adopt_sessions_from_tenant(
        self,
        *,
        from_tenant: str,
        user_id: str,
    ) -> int:
        """Move unscoped or user-owned sessions from another tenant partition."""
        from_tenant = str(from_tenant or "").strip()
        user_id = str(user_id or "").strip()
        if not from_tenant or not user_id or from_tenant == self.tenant_id:
            return self.claim_orphan_sessions(user_id)

        sessions_tbl = self._tenant_table("sessions")
        messages_tbl = self._tenant_table("messages")
        moved = 0

        def _write(cur):
            nonlocal moved
            cur.execute(
                f"""
                SELECT id, source, user_id, model, model_config, system_prompt,
                       parent_session_id, cwd, started_at, ended_at, end_reason,
                       message_count, tool_call_count, input_tokens, output_tokens,
                       cache_read_tokens, cache_write_tokens, reasoning_tokens,
                       billing_provider, billing_base_url, billing_mode,
                       estimated_cost_usd, actual_cost_usd, cost_status, cost_source,
                       pricing_version, title, api_call_count, handoff_state,
                       handoff_platform, handoff_error, rewind_count, archived
                FROM {sessions_tbl}
                WHERE tenant_id = %s
                  AND (
                    user_id IS NULL OR user_id = '' OR user_id = %s
                  )
                """,
                (from_tenant, user_id),
            )
            rows = cur.fetchall()
            for row in rows:
                sid = row["id"]
                cur.execute(
                    f"""
                    INSERT INTO {sessions_tbl} (
                        tenant_id, id, source, user_id, model, model_config,
                        system_prompt, parent_session_id, cwd, started_at,
                        ended_at, end_reason, message_count, tool_call_count,
                        input_tokens, output_tokens, cache_read_tokens,
                        cache_write_tokens, reasoning_tokens, billing_provider,
                        billing_base_url, billing_mode, estimated_cost_usd,
                        actual_cost_usd, cost_status, cost_source, pricing_version,
                        title, api_call_count, handoff_state, handoff_platform,
                        handoff_error, rewind_count, archived
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s
                    )
                    ON CONFLICT (tenant_id, id) DO UPDATE
                    SET user_id = EXCLUDED.user_id
                    """,
                    (
                        self.tenant_id,
                        sid,
                        row["source"],
                        user_id,
                        row["model"],
                        row["model_config"],
                        row["system_prompt"],
                        row["parent_session_id"],
                        row["cwd"],
                        row["started_at"],
                        row["ended_at"],
                        row["end_reason"],
                        row["message_count"],
                        row["tool_call_count"],
                        row["input_tokens"],
                        row["output_tokens"],
                        row["cache_read_tokens"],
                        row["cache_write_tokens"],
                        row["reasoning_tokens"],
                        row["billing_provider"],
                        row["billing_base_url"],
                        row["billing_mode"],
                        row["estimated_cost_usd"],
                        row["actual_cost_usd"],
                        row["cost_status"],
                        row["cost_source"],
                        row["pricing_version"],
                        row["title"],
                        row["api_call_count"],
                        row["handoff_state"],
                        row["handoff_platform"],
                        row["handoff_error"],
                        row["rewind_count"],
                        row["archived"],
                    ),
                )
                cur.execute(
                    f"""
                    UPDATE {messages_tbl}
                    SET tenant_id = %s
                    WHERE tenant_id = %s AND session_id = %s
                    """,
                    (self.tenant_id, from_tenant, sid),
                )
                cur.execute(
                    f"DELETE FROM {sessions_tbl} WHERE tenant_id = %s AND id = %s",
                    (from_tenant, sid),
                )
                moved += 1
            return moved

        return int(self._write_tx(_write))

    # ── Telegram topic mode (requires SQLite today) ──

    def apply_telegram_topic_migration(self) -> None:
        logger.debug("Telegram topic tables are not implemented for PostgreSQL yet")

    def enable_telegram_topic_mode(self, *, chat_id: str, user_id: str, enabled: bool = True) -> None:
        logger.warning("Telegram topic mode is not available with storage.backend=postgresql")

    def disable_telegram_topic_mode(self, *, chat_id: str, user_id: str) -> None:
        pass

    def is_telegram_topic_mode_enabled(self, *, chat_id: str, user_id: str) -> bool:
        return False

    def get_telegram_topic_binding(self, *, chat_id: str, thread_id: str):
        return None

    def list_telegram_topic_bindings_for_chat(self, *, chat_id: str):
        return []

    def get_telegram_topic_binding_by_session(self, *, session_id: str):
        return None

    def delete_telegram_topic_binding(self, *, chat_id: str, thread_id: str) -> bool:
        return False

    def bind_telegram_topic(self, **kwargs) -> None:
        logger.warning("Telegram topic binding is not available with storage.backend=postgresql")

    def is_telegram_session_linked_to_topic(self, *, session_id: str) -> bool:
        return False

    def list_unlinked_telegram_sessions_for_user(self, *, user_id: str, chat_id: str, limit: int = 20):
        return []
