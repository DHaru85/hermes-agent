"""Parse ZITADEL-specific OIDC claims for tenant and role resolution."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

_ZITADEL_PROJECT_ROLES = "urn:zitadel:iam:org:project:roles"
_ZITADEL_PROJECT_ROLES_PREFIX = "urn:zitadel:iam:org:project:"
_ZITADEL_RESOURCEOWNER_ID = "urn:zitadel:iam:user:resourceowner:id"
_HERMES_ROLES = "hermes:roles"
_HERMES_TENANT_ID = "hermes:tenant_id"

_ADMIN_ROLE_MARKERS = frozenset(
    {
        "admin",
        "hermes:platform_admin",
        "hermes:tenant_admin",
    }
)


def _iter_project_role_claims(claims: Dict[str, Any]) -> Iterable[tuple[str, Any]]:
    for key, value in claims.items():
        if not isinstance(key, str):
            continue
        if key == _ZITADEL_PROJECT_ROLES:
            yield key, value
            continue
        if key.startswith(_ZITADEL_PROJECT_ROLES_PREFIX) and key.endswith(":roles"):
            yield key, value


def extract_zitadel_org_roles(claims: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Return ``(org_id, role_key)`` pairs from ZITADEL project role claims."""
    results: List[Tuple[str, str]] = []
    seen: set[Tuple[str, str]] = set()

    def _add(org_id: Any, role_key: Any) -> None:
        org = str(org_id or "").strip()
        role = str(role_key or "").strip()
        if not org or not role:
            return
        pair = (org, role)
        if pair in seen:
            return
        seen.add(pair)
        results.append(pair)

    for _claim_key, value in _iter_project_role_claims(claims):
        if not isinstance(value, dict):
            continue
        for org_id, role_value in value.items():
            if isinstance(role_value, str):
                _add(org_id, role_value)
                continue
            if isinstance(role_value, dict):
                for _project_id, role_key in role_value.items():
                    _add(org_id, role_key)

    return results


def resolve_tenant_id_from_zitadel_roles(claims: Dict[str, Any]) -> Optional[str]:
    """Resolve ``tenant_id`` from ZITADEL project role claim org keys."""
    org_roles = extract_zitadel_org_roles(claims)
    if not org_roles:
        return None

    org_ids = sorted({org_id for org_id, _ in org_roles})
    if len(org_ids) == 1:
        return org_ids[0]

    resource_owner = str(claims.get(_ZITADEL_RESOURCEOWNER_ID) or "").strip()
    if resource_owner and resource_owner in org_ids:
        return resource_owner

    return org_ids[0]


def _flat_role_names(claims: Dict[str, Any]) -> List[str]:
    raw = claims.get(_HERMES_ROLES)
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def resolve_hermes_role_from_zitadel(claims: Dict[str, Any]) -> str:
    """Map ZITADEL role claims to Hermes ``admin`` or ``user``."""
    for role_name in _flat_role_names(claims):
        normalized = role_name.lower()
        if normalized in _ADMIN_ROLE_MARKERS or "admin" in normalized:
            return "admin"

    org_roles = extract_zitadel_org_roles(claims)
    tenant_id = resolve_tenant_id_from_zitadel_roles(claims)
    role_keys: List[str] = []
    if tenant_id:
        role_keys.extend(role for org_id, role in org_roles if org_id == tenant_id)
    if not role_keys:
        role_keys.extend(role for _org_id, role in org_roles)

    for role_key in role_keys:
        normalized = role_key.lower()
        if normalized in _ADMIN_ROLE_MARKERS or "admin" in normalized:
            return "admin"

    return "user"


def resolve_org_id_from_zitadel_claims(claims: Dict[str, Any]) -> str:
    """Resolve ``Session.org_id`` / ``tenant_id`` from ZITADEL token claims."""
    tenant_from_roles = resolve_tenant_id_from_zitadel_roles(claims)
    if tenant_from_roles:
        return tenant_from_roles

    hermes_tenant = str(claims.get(_HERMES_TENANT_ID) or "").strip()
    if hermes_tenant:
        return hermes_tenant

    return ""
