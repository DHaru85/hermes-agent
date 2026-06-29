"""Tests for ZITADEL-specific claim mapping in self_hosted OIDC."""

from __future__ import annotations

import pytest

from plugins.dashboard_auth.self_hosted import SelfHostedOIDCProvider


@pytest.fixture
def provider():
    return SelfHostedOIDCProvider(
        issuer="https://auth.example.com",
        client_id="hermes-dashboard",
    )


def test_session_from_tokens_maps_zitadel_tenant_from_project_roles(provider):
    session = provider._session_from_tokens(
        id_token="jwt",
        refresh_token="rt",
        claims={
            "sub": "325894823958234982",
            "email": "user@corp.example.com",
            "name": "Corp User",
            "exp": 9999999999,
            "urn:zitadel:iam:org:project:123456789:roles": {
                "org-987654": "hermes:analyst",
            },
            "urn:zitadel:iam:user:resourceowner:id": "org-other",
        },
    )
    assert session.user_id == "325894823958234982"
    assert session.org_id == "org-987654"


def test_session_from_tokens_falls_back_to_hermes_tenant_claim(provider):
    session = provider._session_from_tokens(
        id_token="jwt",
        refresh_token="rt",
        claims={
            "sub": "user-1",
            "email": "u@example.com",
            "exp": 9999999999,
            "hermes:tenant_id": "finance",
        },
    )
    assert session.org_id == "finance"
