"""User store backend selection — mirrors session_store rules."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Union

from session_store import resolve_session_backend


def open_user_store(
    *,
    dsn: Optional[str] = None,
    schema: Optional[str] = None,
    db_path: Optional[Union[Path, str]] = None,
    min_pool_size: Optional[int] = None,
    max_pool_size: Optional[int] = None,
) -> Any:
    """
    Open a user store for the configured backend.

    Uses the same ``storage.backend`` / DSN rules as ``session_store``:

    - ``postgresql`` when DSN is set (or ``backend`` forces PG)
    - ``sqlite`` fallback in ``state.db`` when no DSN (``backend: auto``)
    """
    backend = resolve_session_backend()

    if backend == "postgresql":
        from hermes_state_v2.users.pg_store import PgUserStore

        return PgUserStore(
            dsn=dsn,
            schema=schema,
            min_pool_size=min_pool_size,
            max_pool_size=max_pool_size,
        )

    from hermes_state_v2.users.sqlite_store import SqliteUserStore

    return SqliteUserStore(db_path=db_path)
