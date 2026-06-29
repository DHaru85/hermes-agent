"""Local user accounts dashboard auth — backed by hermes_state_v2 UserService."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Optional

from hermes_cli.dashboard_auth import (
    DashboardAuthProvider,
    InvalidCredentialsError,
    RefreshExpiredError,
    Session,
)

logger = logging.getLogger(__name__)

_DEFAULT_TTL_SECONDS = 12 * 60 * 60
_REFRESH_TTL_SECONDS = 30 * 24 * 60 * 60
_SIG_LEN = hashlib.sha256().digest_size

LAST_SKIP_REASON: str = ""


def _sign(payload: dict, secret: bytes) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = hmac.new(secret, raw, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw + sig).decode()


def _unsign(token: str, secret: bytes) -> Optional[dict]:
    try:
        blob = base64.urlsafe_b64decode(token.encode())
        if len(blob) <= _SIG_LEN:
            return None
        raw, sig = blob[:-_SIG_LEN], blob[-_SIG_LEN:]
        expected = hmac.new(secret, raw, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return None
        return json.loads(raw)
    except Exception:
        return None


def _resolve_secret(cfg_section: dict) -> bytes:
    raw = (
        os.environ.get("HERMES_DASHBOARD_LOCAL_ACCOUNTS_SECRET", "").strip()
        or str(cfg_section.get("secret") or "").strip()
    )
    if not raw:
        logger.info(
            "dashboard-auth-local: no secret configured; using random per-process key"
        )
        return secrets.token_bytes(32)
    for decoder in (base64.b64decode, bytes.fromhex):
        try:
            decoded = decoder(raw)
            if len(decoded) >= 16:
                return decoded
        except (ValueError, TypeError):
            pass
    return raw.encode("utf-8")


class LocalAccountsProvider(DashboardAuthProvider):
    name = "local_accounts"
    display_name = "Local account"
    supports_password = True

    def __init__(self, *, secret: bytes, ttl_seconds: int = _DEFAULT_TTL_SECONDS) -> None:
        if len(secret) < 16:
            raise ValueError("secret must be at least 16 bytes")
        self._secret = secret
        self._ttl = max(60, int(ttl_seconds))

    def start_login(self, *, redirect_uri: str):
        raise NotImplementedError("Use /auth/password-login or SPA login")

    def complete_login(self, *, code: str, state: str, code_verifier: str, redirect_uri: str):
        raise NotImplementedError("Use complete_password_login")

    def complete_password_login(self, *, username: str, password: str) -> Session:
        from hermes_state_v2.users import UserService

        svc = UserService()
        try:
            user = svc.authenticate(username, password)
        finally:
            svc.close()
        if user is None:
            raise InvalidCredentialsError("invalid username or password")
        return self._mint_session(user.id, user.username, user.email)

    def mint_session_for_user(self, user_id: str, username: str, email: str) -> Session:
        return self._mint_session(user_id, username, email)

    def register_user(
        self,
        *,
        username: str,
        password: str,
        email: str,
        phone: Optional[str] = None,
    ) -> Session:
        from hermes_state_v2.users import UserService

        svc = UserService()
        try:
            user = svc.create_user(
                username=username,
                password=password,
                email=email,
                phone=phone,
                role="user",
            )
        finally:
            svc.close()
        return self.mint_session_for_user(user.id, user.username, user.email)

    def verify_session(self, *, access_token: str) -> Optional[Session]:
        payload = _unsign(access_token, self._secret)
        if (
            payload is None
            or payload.get("kind") != "access"
            or payload.get("exp", 0) <= int(time.time())
        ):
            return None
        return self._session_from_payload(access_token, "", payload)

    def refresh_session(self, *, refresh_token: str) -> Session:
        if not refresh_token:
            raise RefreshExpiredError("no refresh token")
        payload = _unsign(refresh_token, self._secret)
        if payload is None or payload.get("kind") != "refresh":
            return None  # type: ignore[return-value]
        if payload.get("exp", 0) <= int(time.time()):
            raise RefreshExpiredError("refresh token expired or invalid")
        sub = str(payload.get("sub", ""))
        email = str(payload.get("email", ""))
        display = str(payload.get("display_name", sub))
        return self._mint_session(sub, display, email)

    def revoke_session(self, *, refresh_token: str) -> None:
        return None

    def _mint_session(self, user_id: str, display_name: str, email: str) -> Session:
        now = int(time.time())
        exp = now + self._ttl
        access_token = _sign(
            {"sub": user_id, "kind": "access", "exp": exp, "email": email,
             "display_name": display_name},
            self._secret,
        )
        refresh_token = _sign(
            {
                "sub": user_id,
                "kind": "refresh",
                "exp": now + _REFRESH_TTL_SECONDS,
                "email": email,
                "display_name": display_name,
            },
            self._secret,
        )
        return Session(
            user_id=user_id,
            email=email,
            display_name=display_name,
            org_id="",
            provider=self.name,
            expires_at=exp,
            access_token=access_token,
            refresh_token=refresh_token,
        )

    def _session_from_payload(
        self, access_token: str, refresh_token: str, payload: dict
    ) -> Session:
        user_id = str(payload.get("sub", ""))
        return Session(
            user_id=user_id,
            email=str(payload.get("email", "")),
            display_name=str(payload.get("display_name", user_id)),
            org_id="",
            provider=self.name,
            expires_at=int(payload["exp"]),
            access_token=access_token,
            refresh_token=refresh_token,
        )


def register(ctx) -> None:
    global LAST_SKIP_REASON
    LAST_SKIP_REASON = ""

    from hermes_cli.dashboard_auth.policy import load_local_accounts_config

    section = load_local_accounts_config()
    enabled = section.get("enabled", True)
    if not enabled:
        LAST_SKIP_REASON = "dashboard.local_accounts.enabled is false"
        return

    secret = _resolve_secret(section)
    ttl_raw = (
        os.environ.get("HERMES_DASHBOARD_LOCAL_ACCOUNTS_TTL_SECONDS", "").strip()
        or str(section.get("session_ttl_seconds") or "")
    )
    try:
        ttl = int(ttl_raw) if ttl_raw else _DEFAULT_TTL_SECONDS
    except ValueError:
        ttl = _DEFAULT_TTL_SECONDS

    try:
        provider = LocalAccountsProvider(secret=secret, ttl_seconds=ttl)
    except ValueError as exc:
        LAST_SKIP_REASON = str(exc)
        logger.warning("dashboard-auth-local: %s", LAST_SKIP_REASON)
        return

    ctx.register_dashboard_auth_provider(provider)
    logger.info("dashboard-auth-local: registered local accounts provider")
