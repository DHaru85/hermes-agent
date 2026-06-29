"""JIT user provisioning for external IdP dashboard logins."""

from __future__ import annotations

import logging
from typing import Optional

from hermes_cli.dashboard_auth.base import Session

logger = logging.getLogger(__name__)

_IDP_PROVIDERS = frozenset({"self-hosted", "nous", "basic"})


def _claim_orphan_sessions_enabled() -> bool:
    try:
        from hermes_cli.config import cfg_get, load_config

        cfg = load_config() or {}
        oauth = cfg_get(cfg, "dashboard", "oauth", default={}) or {}
        if not isinstance(oauth, dict):
            return True
        value = oauth.get("claim_orphan_sessions")
        if value is None:
            return True
        return bool(value)
    except Exception:
        return True


def _resolve_tenant_id(session: Session) -> str:
    org_id = str(session.org_id or "").strip()
    if org_id:
        return org_id
    try:
        from session_store import resolve_tenant_id

        return resolve_tenant_id()
    except Exception:
        return "default"


def _decode_id_token_claims(access_token: str) -> dict:
    token = str(access_token or "").strip()
    if not token:
        return {}
    try:
        import jwt

        payload = jwt.decode(token, options={"verify_signature": False})
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _resolve_idp_role(session: Session) -> str:
    """Map ZITADEL role claims to Hermes admin/user."""
    from hermes_cli.dashboard_auth.zitadel_claims import (
        resolve_hermes_role_from_zitadel,
    )

    claims = _decode_id_token_claims(session.access_token)
    if claims:
        return resolve_hermes_role_from_zitadel(claims)
    return "user"


def provision_dashboard_session(session: Session) -> Session:
    """Mirror an external IdP identity into UserService and claim legacy rows.

    Local-account sessions already use Hermes-managed ids and are returned
    unchanged. OIDC providers (``self-hosted`` / ZITADEL) JIT-create a user
    row keyed by ``sub`` so runtime session queries line up with auth.
    """
    provider = str(session.provider or "").strip()
    if provider not in _IDP_PROVIDERS:
        return session

    external_id = str(session.user_id or "").strip()
    if not external_id:
        return session

    tenant_id = _resolve_tenant_id(session)
    try:
        from hermes_state_v2.users import UserService

        svc = UserService()
        try:
            svc.get_or_create_idp_user(
                external_id=external_id,
                idp_source=provider,
                email=session.email,
                display_name=session.display_name or session.email or external_id,
                tenant_id=tenant_id,
                role=_resolve_idp_role(session),
            )
        finally:
            svc.close()
    except Exception as exc:
        logger.warning(
            "dashboard-auth: IdP user JIT provisioning failed for %s (%s): %s",
            external_id,
            provider,
            exc,
        )
        return session

    if _claim_orphan_sessions_enabled():
        claimed = claim_orphan_sessions(user_id=external_id, tenant_id=tenant_id)
        if claimed:
            logger.info(
                "dashboard-auth: claimed %s orphan session(s) for user %s",
                claimed,
                external_id,
            )

    if not session.org_id and tenant_id:
        return Session(
            user_id=session.user_id,
            email=session.email,
            display_name=session.display_name,
            org_id=tenant_id,
            provider=session.provider,
            expires_at=session.expires_at,
            access_token=session.access_token,
            refresh_token=session.refresh_token,
        )
    return session


def claim_orphan_sessions(*, user_id: str, tenant_id: Optional[str] = None) -> int:
    """Attach unscoped session rows to the authenticated user."""
    user_id = str(user_id or "").strip()
    if not user_id:
        return 0
    try:
        from session_store import SessionDB, resolve_session_backend, resolve_tenant_id

        target_tenant = str(tenant_id or resolve_tenant_id()).strip() or "default"
        if resolve_session_backend() != "postgresql":
            db = SessionDB(user_id=user_id)
            try:
                if hasattr(db, "claim_orphan_sessions"):
                    return int(db.claim_orphan_sessions(user_id))
            finally:
                db.close()
            return 0

        db = SessionDB(tenant_id=target_tenant)
        try:
            if hasattr(db, "adopt_sessions_from_tenant"):
                total = 0
                for source_tenant in ("default", target_tenant):
                    if source_tenant == target_tenant:
                        total += int(db.claim_orphan_sessions(user_id))
                    else:
                        total += int(
                            db.adopt_sessions_from_tenant(
                                from_tenant=source_tenant,
                                user_id=user_id,
                            )
                        )
                return total
            if hasattr(db, "claim_orphan_sessions"):
                return int(db.claim_orphan_sessions(user_id))
        finally:
            db.close()
    except Exception as exc:
        logger.debug("claim_orphan_sessions failed: %s", exc)
    return 0
