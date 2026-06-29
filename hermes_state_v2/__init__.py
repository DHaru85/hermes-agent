"""
Hermes state v2 — PostgreSQL persistence + Redis cache.

Subpackages:

- ``postgresql`` — tenant-scoped session storage (drop-in for ``hermes_state.SessionDB``)
- ``redis`` — optional Redis cache client
- ``users`` — user accounts (PostgreSQL + Redis cache)

Configuration via ``config.yaml`` → ``storage.postgresql`` / ``storage.redis``,
or environment variables ``HERMES_PG_DSN``, ``HERMES_TENANT_ID``, ``HERMES_REDIS_URL``.
"""

from hermes_state_v2.postgresql import (
    DEFAULT_SCHEMA,
    SessionDB,
    format_session_db_unavailable,
    get_last_init_error,
    resolve_pg_config,
)
from hermes_state_v2.users import User, UserService

__all__ = [
    "DEFAULT_SCHEMA",
    "SessionDB",
    "User",
    "UserService",
    "format_session_db_unavailable",
    "get_last_init_error",
    "resolve_pg_config",
]
