"""Redis cache client for hermes_state_v2."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Optional

from hermes_state_v2.redis.config import RedisConfig, resolve_redis_config

logger = logging.getLogger(__name__)

_clients: dict[str, Any] = {}
_clients_lock = threading.Lock()


def _require_redis():
    try:
        import redis
    except ImportError as exc:
        raise ImportError(
            "Redis cache requires the redis package. Install with: "
            "pip install 'hermes-agent[redis]'"
        ) from exc
    return redis


class RedisCache:
    """Thin JSON cache wrapper around a shared Redis connection pool."""

    def __init__(
        self,
        *,
        url: Optional[str] = None,
        default_ttl_seconds: Optional[int] = None,
        key_prefix: Optional[str] = None,
    ):
        self._cfg = resolve_redis_config(
            url=url,
            default_ttl_seconds=default_ttl_seconds,
            key_prefix=key_prefix,
        )
        redis = _require_redis()
        with _clients_lock:
            if self._cfg.url not in _clients:
                _clients[self._cfg.url] = redis.Redis.from_url(
                    self._cfg.url,
                    decode_responses=True,
                )
            self._client = _clients[self._cfg.url]

    @property
    def key_prefix(self) -> str:
        return self._cfg.key_prefix

    def _full_key(self, key: str) -> str:
        return f"{self._cfg.key_prefix}:{key}"

    def get(self, key: str) -> Optional[Any]:
        raw = self._client.get(self._full_key(key))
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Redis cache key %s has invalid JSON", key)
            return None

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = None,
    ) -> None:
        ttl = ttl_seconds if ttl_seconds is not None else self._cfg.default_ttl_seconds
        self._client.setex(
            self._full_key(key),
            ttl,
            json.dumps(value, default=str),
        )

    def delete(self, key: str) -> None:
        self._client.delete(self._full_key(key))

    def delete_many(self, keys: list[str]) -> None:
        if not keys:
            return
        self._client.delete(*[self._full_key(k) for k in keys])

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False
