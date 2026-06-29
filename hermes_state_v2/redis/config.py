"""Resolve Redis connection settings from kwargs, config, or env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class RedisConfig:
    url: str
    default_ttl_seconds: int = 3600
    key_prefix: str = "hermes"


def _load_yaml_config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        cfg = load_config() or {}
        return cfg.get("storage", {}).get("redis", {}) or {}
    except Exception:
        return {}


def resolve_redis_config(
    *,
    url: Optional[str] = None,
    default_ttl_seconds: Optional[int] = None,
    key_prefix: Optional[str] = None,
) -> RedisConfig:
    """Merge explicit kwargs with config.yaml and environment variables."""
    yaml_cfg = _load_yaml_config()

    resolved_url = (
        url
        or os.environ.get("HERMES_REDIS_URL")
        or yaml_cfg.get("url")
    )
    if not resolved_url:
        raise ValueError(
            "Redis URL is required. Set storage.redis.url in config.yaml, "
            "HERMES_REDIS_URL, or pass url= to RedisCache()."
        )

    resolved_ttl = int(
        default_ttl_seconds
        if default_ttl_seconds is not None
        else yaml_cfg.get("default_ttl_seconds", 3600)
    )
    resolved_prefix = str(key_prefix or yaml_cfg.get("key_prefix") or "hermes")

    return RedisConfig(
        url=str(resolved_url),
        default_ttl_seconds=max(1, resolved_ttl),
        key_prefix=resolved_prefix,
    )
