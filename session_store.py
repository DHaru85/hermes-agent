"""Session store backend selection — SQLite (default) or PostgreSQL.

All production code should open session storage through this module::

    from session_store import SessionDB, format_session_db_unavailable

``SessionDB(...)`` returns either ``hermes_state.SessionDB`` or
``hermes_state_v2.postgresql.SessionDB`` depending on ``storage.backend``
in config.yaml (or ``auto`` when ``storage.postgresql.dsn`` is set).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal, Optional, Union

Backend = Literal["sqlite", "postgresql"]

_CONFIG_CACHE: Optional[dict] = None


def _storage_config() -> dict:
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None:
        return _CONFIG_CACHE
    try:
        from hermes_cli.config import load_config

        cfg = load_config() or {}
        _CONFIG_CACHE = cfg.get("storage") or {}
    except Exception:
        _CONFIG_CACHE = {}
    return _CONFIG_CACHE


def clear_storage_config_cache() -> None:
    """Reset cached config (tests)."""
    global _CONFIG_CACHE
    _CONFIG_CACHE = None


def resolve_session_backend() -> Backend:
    """Return ``sqlite`` or ``postgresql`` for the active deployment."""
    storage = _storage_config()
    backend = str(storage.get("backend") or "auto").strip().lower()
    pg = storage.get("postgresql") or {}
    dsn = pg.get("dsn") or os.environ.get("HERMES_PG_DSN")

    if backend in ("pg", "postgres", "postgresql"):
        if not dsn:
            raise ValueError(
                "storage.backend is postgresql but no DSN is configured. "
                "Set storage.postgresql.dsn in config.yaml or HERMES_PG_DSN."
            )
        return "postgresql"
    if backend == "sqlite":
        return "sqlite"
    # auto
    return "postgresql" if dsn else "sqlite"


def _profile_name_from_home(home: Path) -> Optional[str]:
    try:
        from hermes_cli import profiles as profiles_mod

        resolved = home.resolve()
        default_resolved = profiles_mod._get_default_hermes_home().resolve()
        if resolved == default_resolved:
            return "default"
        profiles_root = profiles_mod._get_profiles_root().resolve()
        rel = resolved.relative_to(profiles_root)
        if len(rel.parts) == 1:
            return rel.parts[0]
    except Exception:
        pass
    return None


def infer_profile_from_db_path(db_path: Optional[Path]) -> Optional[str]:
    """Map a SQLite ``state.db`` path to a Hermes profile name, if possible."""
    if db_path is None:
        return None
    path = Path(db_path)
    home = path.parent if path.name == "state.db" else path
    return _profile_name_from_home(home)


def resolve_tenant_id(
    *,
    profile: Optional[str] = None,
    tenant_id: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> str:
    """Resolve PostgreSQL ``tenant_id`` from config, profile, or db_path."""
    if tenant_id:
        return str(tenant_id)

    pg = _storage_config().get("postgresql") or {}
    if profile and str(profile).strip():
        from hermes_cli import profiles as profiles_mod

        return profiles_mod.normalize_profile_name(str(profile).strip())

    inferred = infer_profile_from_db_path(db_path)
    if inferred:
        return inferred

    if pg.get("tenant_per_profile", True):
        try:
            from hermes_cli.profiles import get_active_profile_name

            return get_active_profile_name()
        except Exception:
            pass

    return str(pg.get("tenant_id") or os.environ.get("HERMES_TENANT_ID") or "default")


def open_session_db(
    db_path: Optional[Union[Path, str]] = None,
    read_only: bool = False,
    *,
    profile: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    dsn: Optional[str] = None,
    schema: Optional[str] = None,
    min_pool_size: Optional[int] = None,
    max_pool_size: Optional[int] = None,
) -> Any:
    """Open a session DB handle for the configured backend."""
    backend = resolve_session_backend()

    if backend == "postgresql":
        from hermes_state_v2.postgresql.session_db import SessionDB as PgSessionDB

        resolved_profile = profile or infer_profile_from_db_path(
            Path(db_path) if db_path is not None else None
        )
        return PgSessionDB(
            read_only=read_only,
            dsn=dsn,
            tenant_id=resolve_tenant_id(
                profile=resolved_profile,
                tenant_id=tenant_id,
                db_path=Path(db_path) if db_path is not None else None,
            ),
            user_id=user_id,
            schema=schema,
            min_pool_size=min_pool_size,
            max_pool_size=max_pool_size,
        )

    from hermes_state import SessionDB as SqliteSessionDB
    from hermes_constants import get_hermes_home

    if db_path is not None:
        path = Path(db_path)
    else:
        path = get_hermes_home() / "state.db"
    return SqliteSessionDB(db_path=path, read_only=read_only, user_id=user_id)


def get_last_init_error() -> Optional[str]:
    for mod in ("hermes_state_v2.postgresql.session_db", "hermes_postgresql.session_db", "hermes_state"):
        try:
            import importlib

            err_fn = getattr(importlib.import_module(mod), "get_last_init_error", None)
            if err_fn:
                err = err_fn()
                if err:
                    return err
        except Exception:
            continue
    return None


def format_session_db_unavailable(prefix: str = "Session database not available") -> str:
    try:
        if resolve_session_backend() == "postgresql":
            from hermes_state_v2.postgresql.session_db import format_session_db_unavailable as fmt

            return fmt(prefix=prefix)
    except Exception:
        pass
    from hermes_state import format_session_db_unavailable as fmt

    return fmt(prefix=prefix)


def default_db_path() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "state.db"


class SessionDB:
    """Factory: ``SessionDB()`` opens the configured backend implementation."""

    MAX_TITLE_LENGTH = 100

    def __new__(cls, db_path=None, read_only: bool = False, **kwargs):
        return open_session_db(db_path=db_path, read_only=read_only, **kwargs)

    @staticmethod
    def sanitize_title(title: Optional[str]) -> Optional[str]:
        from hermes_state import SessionDB as SqliteSessionDB

        return SqliteSessionDB.sanitize_title(title)


# Re-export for callers that reference the SQLite path (e.g. session_search_tool).
from hermes_state import DEFAULT_DB_PATH  # noqa: E402,F401
