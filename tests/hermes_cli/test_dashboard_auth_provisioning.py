"""Tests for IdP JIT user provisioning."""

from __future__ import annotations

import uuid

import pytest

from hermes_cli.dashboard_auth.base import Session
from hermes_cli.dashboard_auth.provisioning import provision_dashboard_session
from hermes_state_v2.users import UserService
from session_store import SessionDB, clear_storage_config_cache


@pytest.fixture
def sqlite_env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    clear_storage_config_cache()
    monkeypatch.setattr(
        "session_store._storage_config",
        lambda: {"backend": "auto", "postgresql": {"dsn": None}},
    )
    yield home
    clear_storage_config_cache()


def test_get_or_create_idp_user_creates_and_updates(sqlite_env):
    svc = UserService()
    external_id = f"zitadel-{uuid.uuid4().hex[:8]}"
    user = svc.get_or_create_idp_user(
        external_id=external_id,
        idp_source="self-hosted",
        email="alice@example.com",
        display_name="Alice",
        tenant_id="org-123",
    )
    assert user.id == external_id
    assert user.external_id == external_id
    assert user.tenant_id == "org-123"
    assert user.idp_source == "self-hosted"

    refreshed = svc.get_or_create_idp_user(
        external_id=external_id,
        idp_source="self-hosted",
        email="alice.new@example.com",
        display_name="Alice Updated",
        tenant_id="org-456",
    )
    assert refreshed.id == external_id
    assert refreshed.email == "alice.new@example.com"
    assert refreshed.tenant_id == "org-456"
    svc.close()


def test_provision_dashboard_session_claims_orphan_sessions(sqlite_env):
    db = SessionDB()
    db.create_session("orphan-1", source="tui", user_id=None)
    db.close()

    session = Session(
        user_id="zitadel-user-1",
        email="u@example.com",
        display_name="User One",
        org_id="tenant-a",
        provider="self-hosted",
        expires_at=9999999999,
        access_token="token",
        refresh_token="refresh",
    )
    provisioned = provision_dashboard_session(session)
    assert provisioned.org_id == "tenant-a"

    scoped = SessionDB(user_id="zitadel-user-1")
    try:
        assert scoped.get_session("orphan-1") is not None
        assert scoped.session_count() == 1
    finally:
        scoped.close()

    svc = UserService()
    try:
        user = svc.get_user_by_id("zitadel-user-1")
        assert user is not None
        assert user.tenant_id == "tenant-a"
    finally:
        svc.close()


def test_provision_skips_local_accounts(sqlite_env):
    session = Session(
        user_id=str(uuid.uuid4()),
        email="local@example.com",
        display_name="local",
        org_id="",
        provider="local_accounts",
        expires_at=9999999999,
        access_token="token",
        refresh_token="refresh",
    )
    assert provision_dashboard_session(session) is session
