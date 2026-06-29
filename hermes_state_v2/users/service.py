"""User management service with optional Redis caching."""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, List, Optional, Union

from pathlib import Path

from hermes_state_v2.redis.client import RedisCache
from hermes_state_v2.users.factory import open_user_store
from hermes_state_v2.users.model import User

logger = logging.getLogger(__name__)

VALID_ROLES = frozenset({"admin", "user"})


def hash_password(password: str) -> str:
    """Return MD5 hex digest (lowercase) for server-side storage."""
    return hashlib.md5(password.encode("utf-8")).hexdigest().lower()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UserService:
    """
    User account CRUD with PostgreSQL or SQLite persistence and optional Redis cache.

    Backend selection mirrors ``session_store`` (``storage.backend`` + DSN).
    When no PostgreSQL DSN is configured, user data is stored in SQLite
    ``state.db`` alongside session history.

    Cache keys:
    - ``user:id:{id}``
    - ``user:username:{username}``
    - ``user:email:{email}``
    """

    def __init__(
        self,
        *,
        dsn: Optional[str] = None,
        schema: Optional[str] = None,
        db_path: Optional[Union[Path, str]] = None,
        redis_url: Optional[str] = None,
        cache_ttl_seconds: Optional[int] = None,
        min_pool_size: Optional[int] = None,
        max_pool_size: Optional[int] = None,
    ):
        self._store = open_user_store(
            dsn=dsn,
            schema=schema,
            db_path=db_path,
            min_pool_size=min_pool_size,
            max_pool_size=max_pool_size,
        )
        self._backend: str = getattr(self._store, "backend", "postgresql")

        self._cache: Optional[RedisCache] = None
        try:
            self._cache = RedisCache(
                url=redis_url,
                default_ttl_seconds=cache_ttl_seconds,
            )
        except ValueError:
            logger.debug(
                "Redis cache not configured; user lookups use %s only",
                self._backend,
            )
        except ImportError:
            logger.debug(
                "redis package not installed; user lookups use %s only",
                self._backend,
            )

    @property
    def backend(self) -> str:
        """``sqlite`` or ``postgresql`` — which store is active."""
        return self._backend

    def _cache_keys_for_user(self, user: User) -> list[str]:
        return [
            f"user:id:{user.id}",
            f"user:username:{user.username}",
            f"user:email:{user.email}",
        ]

    def _invalidate(self, user: User) -> None:
        if self._cache:
            self._cache.delete_many(self._cache_keys_for_user(user))

    def _cache_put(self, user: User) -> None:
        if not self._cache:
            return
        payload = user.to_dict()
        for key in self._cache_keys_for_user(user):
            self._cache.set(key, payload)

    def _get_cached_by_key(self, cache_key: str) -> Optional[User]:
        if not self._cache:
            return None
        data = self._cache.get(cache_key)
        if not data:
            return None
        try:
            user = User(
                id=str(data["id"]),
                username=str(data["username"]),
                password=str(data["password"]),
                role=str(data["role"]),
                phone=data.get("phone"),
                email=str(data["email"]),
                avatar=data.get("avatar"),
                settings=data.get("settings"),
                is_deleted=bool(data["is_deleted"]),
                created_at=datetime.fromisoformat(str(data["created_at"])),
                updated_at=datetime.fromisoformat(str(data["updated_at"])),
                tenant_id=str(data.get("tenant_id") or "default"),
                external_id=data.get("external_id"),
                idp_source=data.get("idp_source"),
            )
            if user.is_deleted:
                return None
            return user
        except (KeyError, TypeError, ValueError):
            self._cache.delete(cache_key)
            return None

    def create_user(
        self,
        username: str,
        password: str,
        email: str,
        role: str = "user",
        phone: Optional[str] = None,
        avatar: Optional[str] = None,
        settings: Optional[str] = None,
    ) -> User:
        if role not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role}. Must be one of: admin, user")
        if self._store.get_by_username(username):
            raise ValueError(f"Username already exists: {username}")
        if self._store.get_by_email(email):
            raise ValueError(f"Email already exists: {email}")

        now = _utcnow()
        user = User(
            id=str(uuid.uuid4()),
            username=username,
            password=hash_password(password),
            role=role,
            phone=phone,
            email=email,
            avatar=avatar,
            settings=settings,
            is_deleted=False,
            created_at=now,
            updated_at=now,
        )
        created = self._store.create(user)
        self._cache_put(created)
        return created

    def get_or_create_idp_user(
        self,
        *,
        external_id: str,
        idp_source: str,
        email: str,
        display_name: str,
        tenant_id: str = "default",
        role: str = "user",
    ) -> User:
        """JIT-provision or refresh a user mirrored from an external IdP (e.g. ZITADEL).

        ``external_id`` is the OIDC ``sub``. Hermes uses it as the stable
        ``users.id`` so dashboard ``Session.user_id`` matches session rows.
        """
        external_id = str(external_id or "").strip()
        idp_source = str(idp_source or "").strip()
        if not external_id or not idp_source:
            raise ValueError("external_id and idp_source are required")
        if role not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role}. Must be one of: admin, user")

        tenant_id = str(tenant_id or "default").strip() or "default"
        email = str(email or "").strip() or f"{external_id}@idp.local"
        display_name = str(display_name or "").strip() or email

        existing = (
            self._store.get_by_id(external_id)
            or self._store.get_by_idp_external(idp_source, external_id)
        )
        if existing:
            if existing.is_deleted:
                raise ValueError(f"IdP user is disabled: {external_id}")
            updated = self._store.update(
                existing.id,
                username=display_name,
                email=email,
                role=role,
                tenant_id=tenant_id,
                external_id=external_id,
                idp_source=idp_source,
            )
            user = updated or existing
            self._invalidate(existing)
            self._cache_put(user)
            return user

        username = display_name
        if self._store.get_by_username(username):
            username = f"{idp_source}:{external_id}"

        now = _utcnow()
        user = User(
            id=external_id,
            username=username,
            password=hash_password(secrets.token_urlsafe(32)),
            role=role,
            phone=None,
            email=email,
            avatar=None,
            settings=None,
            is_deleted=False,
            created_at=now,
            updated_at=now,
            tenant_id=tenant_id,
            external_id=external_id,
            idp_source=idp_source,
        )
        created = self._store.create(user)
        self._cache_put(created)
        return created

    def get_user_by_id(self, user_id: str) -> Optional[User]:
        cached = self._get_cached_by_key(f"user:id:{user_id}")
        if cached:
            return cached
        user = self._store.get_by_id(user_id)
        if user:
            self._cache_put(user)
        return user

    def get_user_by_username(self, username: str) -> Optional[User]:
        cached = self._get_cached_by_key(f"user:username:{username}")
        if cached:
            return cached
        user = self._store.get_by_username(username)
        if user:
            self._cache_put(user)
        return user

    def get_user_by_email(self, email: str) -> Optional[User]:
        cached = self._get_cached_by_key(f"user:email:{email}")
        if cached:
            return cached
        user = self._store.get_by_email(email)
        if user:
            self._cache_put(user)
        return user

    def authenticate(self, login: str, password: str) -> Optional[User]:
        """Authenticate by username or email."""
        user = self.get_user_by_username(login) or self.get_user_by_email(login)
        if not user:
            return None
        if user.password != hash_password(password):
            return None
        return user

    def update_user(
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
        if role is not None and role not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role}. Must be one of: admin, user")

        existing = self._store.get_by_id(user_id)
        if not existing:
            return None

        if username is not None and username != existing.username:
            if self._store.get_by_username(username):
                raise ValueError(f"Username already exists: {username}")
        if email is not None and email != existing.email:
            if self._store.get_by_email(email):
                raise ValueError(f"Email already exists: {email}")

        hashed = hash_password(password) if password is not None else None
        self._invalidate(existing)
        updated = self._store.update(
            user_id,
            username=username,
            password=hashed,
            role=role,
            phone=phone,
            email=email,
            avatar=avatar,
            settings=settings,
            tenant_id=tenant_id,
            external_id=external_id,
            idp_source=idp_source,
        )
        if updated:
            self._cache_put(updated)
        return updated

    def delete_user(self, user_id: str) -> bool:
        existing = self._store.get_by_id(user_id)
        if not existing:
            return False
        self._invalidate(existing)
        return self._store.soft_delete(user_id)

    def list_users(
        self,
        *,
        include_deleted: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> List[User]:
        return self._store.list_users(
            include_deleted=include_deleted,
            limit=limit,
            offset=offset,
        )

    def close(self) -> None:
        self._store.close()
