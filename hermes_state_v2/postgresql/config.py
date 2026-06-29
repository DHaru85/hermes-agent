"""Resolve PostgreSQL connection settings from kwargs, config, or env.

Part of ``hermes_state_v2`` — persistent session storage backend.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class PostgresConfig:
    dsn: str
    tenant_id: str
    schema: str = "hermes"
    min_pool_size: int = 1
    max_pool_size: int = 10
    read_only: bool = False


def _load_yaml_config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        cfg = load_config() or {}
        return cfg.get("storage", {}).get("postgresql", {}) or {}
    except Exception:
        return {}


def resolve_pg_config(
    *,
    dsn: Optional[str] = None,
    tenant_id: Optional[str] = None,
    schema: Optional[str] = None,
    min_pool_size: Optional[int] = None,
    max_pool_size: Optional[int] = None,
    read_only: bool = False,
) -> PostgresConfig:
    """Merge explicit kwargs with config.yaml and environment variables."""
    yaml_cfg = _load_yaml_config()

    resolved_dsn = (
        dsn
        or os.environ.get("HERMES_PG_DSN")
        or yaml_cfg.get("dsn")
    )
    if not resolved_dsn:
        raise ValueError(
            "PostgreSQL DSN is required. Set storage.postgresql.dsn in "
            "config.yaml, HERMES_PG_DSN, or pass dsn= to SessionDB()."
        )

    resolved_tenant = (
        tenant_id
        or os.environ.get("HERMES_TENANT_ID")
        or yaml_cfg.get("tenant_id")
        or "default"
    )

    resolved_schema = schema or yaml_cfg.get("schema") or "hermes"
    resolved_min = int(min_pool_size if min_pool_size is not None else yaml_cfg.get("min_pool_size", 1))
    resolved_max = int(max_pool_size if max_pool_size is not None else yaml_cfg.get("max_pool_size", 10))

    return PostgresConfig(
        dsn=str(resolved_dsn),
        tenant_id=str(resolved_tenant),
        schema=str(resolved_schema),
        min_pool_size=max(1, resolved_min),
        max_pool_size=max(resolved_min, resolved_max),
        read_only=read_only,
    )
