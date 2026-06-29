"""Tests for ZITADEL claim parsing helpers."""

from __future__ import annotations

from hermes_cli.dashboard_auth.zitadel_claims import (
    extract_zitadel_org_roles,
    resolve_hermes_role_from_zitadel,
    resolve_org_id_from_zitadel_claims,
    resolve_tenant_id_from_zitadel_roles,
)


def test_extract_zitadel_org_roles_from_project_specific_claim():
    pairs = extract_zitadel_org_roles(
        {
            "urn:zitadel:iam:org:project:123456789:roles": {
                "org-987654": "hermes:analyst",
            }
        }
    )
    assert pairs == [("org-987654", "hermes:analyst")]


def test_extract_zitadel_org_roles_from_generic_claim():
    pairs = extract_zitadel_org_roles(
        {
            "urn:zitadel:iam:org:project:roles": {
                "org-a": {"project-1": "hermes:operator"},
                "org-b": {"project-1": "hermes:analyst"},
            }
        }
    )
    assert ("org-a", "hermes:operator") in pairs
    assert ("org-b", "hermes:analyst") in pairs


def test_resolve_tenant_id_from_zitadel_roles_single_org():
    tenant_id = resolve_tenant_id_from_zitadel_roles(
        {
            "urn:zitadel:iam:org:project:123456789:roles": {
                "org-987654": "hermes:analyst",
            }
        }
    )
    assert tenant_id == "org-987654"


def test_resolve_tenant_id_from_zitadel_roles_prefers_resourceowner():
    tenant_id = resolve_tenant_id_from_zitadel_roles(
        {
            "urn:zitadel:iam:org:project:123456789:roles": {
                "org-a": "hermes:analyst",
                "org-b": "hermes:operator",
            },
            "urn:zitadel:iam:user:resourceowner:id": "org-b",
        }
    )
    assert tenant_id == "org-b"


def test_resolve_org_id_from_zitadel_claims_prefers_roles_over_resourceowner():
    org_id = resolve_org_id_from_zitadel_claims(
        {
            "urn:zitadel:iam:org:project:123456789:roles": {
                "org-from-roles": "hermes:analyst",
            },
            "urn:zitadel:iam:user:resourceowner:id": "org-987654",
        }
    )
    assert org_id == "org-from-roles"


def test_resolve_hermes_role_from_zitadel_project_roles():
    role = resolve_hermes_role_from_zitadel(
        {
            "urn:zitadel:iam:org:project:123456789:roles": {
                "org-a": "hermes:tenant_admin",
            }
        }
    )
    assert role == "admin"


def test_resolve_hermes_role_from_flat_claim():
    role = resolve_hermes_role_from_zitadel({"hermes:roles": ["hermes:analyst"]})
    assert role == "user"
