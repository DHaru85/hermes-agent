"""Backward-compatible alias for PostgreSQL user store."""

from hermes_state_v2.users.pg_store import PgUserStore as UserStore

__all__ = ["UserStore"]
