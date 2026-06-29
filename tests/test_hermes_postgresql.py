"""Tests for hermes_postgresql tenant-scoped session storage."""

from __future__ import annotations

import os
import uuid

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from hermes_postgresql.session_db import SessionDB  # noqa: E402


def _test_dsn() -> str | None:
    return os.environ.get("HERMES_TEST_PG_DSN") or os.environ.get("HERMES_PG_DSN")


@pytest.fixture
def pg_dsn():
    dsn = _test_dsn()
    if not dsn:
        pytest.skip("Set HERMES_TEST_PG_DSN or HERMES_PG_DSN to run PostgreSQL session tests")
    return dsn


@pytest.fixture
def tenant_a(pg_dsn):
    db = SessionDB(dsn=pg_dsn, tenant_id=f"test-{uuid.uuid4().hex[:8]}")
    yield db
    db.close()


@pytest.fixture
def tenant_b(pg_dsn):
    db = SessionDB(dsn=pg_dsn, tenant_id=f"test-{uuid.uuid4().hex[:8]}")
    yield db
    db.close()


def test_tenant_isolation(tenant_a, tenant_b):
    tenant_a.create_session("sess-1", source="cli", user_id="alice")
    tenant_a.append_message("sess-1", role="user", content="hello from tenant A")

    tenant_b.create_session("sess-1", source="cli", user_id="bob")
    tenant_b.append_message("sess-1", role="user", content="hello from tenant B")

    assert tenant_a.get_session("sess-1") is not None
    assert tenant_b.get_session("sess-1") is not None
    assert tenant_a.get_messages("sess-1")[0]["content"] == "hello from tenant A"
    assert tenant_b.get_messages("sess-1")[0]["content"] == "hello from tenant B"

    assert tenant_a.session_count() == 1
    assert tenant_b.session_count() == 1


def test_user_filter_within_tenant(pg_dsn):
    tenant_id = f"test-{uuid.uuid4().hex[:8]}"
    alice = SessionDB(dsn=pg_dsn, tenant_id=tenant_id, user_id="alice")
    bob = SessionDB(dsn=pg_dsn, tenant_id=tenant_id, user_id="bob")

    alice.create_session("a-sess", source="cli")
    alice.append_message("a-sess", role="user", content="alice only")

    bob.create_session("b-sess", source="cli")
    bob.append_message("b-sess", role="user", content="bob only")

    alice_sessions = alice.list_sessions_rich(limit=10)
    bob_sessions = bob.list_sessions_rich(limit=10)

    assert len(alice_sessions) == 1
    assert alice_sessions[0]["id"] == "a-sess"
    assert len(bob_sessions) == 1
    assert bob_sessions[0]["id"] == "b-sess"

    alice.close()
    bob.close()


def test_meta_scoped_by_tenant(tenant_a, tenant_b):
    tenant_a.set_meta("cursor", "1")
    tenant_b.set_meta("cursor", "2")

    assert tenant_a.get_meta("cursor") == "1"
    assert tenant_b.get_meta("cursor") == "2"


def test_search_respects_tenant(tenant_a, tenant_b):
    tenant_a.create_session("search-a", source="cli")
    tenant_a.append_message("search-a", role="user", content="unique-alpha-keyword")

    tenant_b.create_session("search-b", source="cli")
    tenant_b.append_message("search-b", role="user", content="unique-alpha-keyword")

    hits_a = tenant_a.search_messages("unique-alpha-keyword")
    hits_b = tenant_b.search_messages("unique-alpha-keyword")

    assert len(hits_a) == 1
    assert hits_a[0]["session_id"] == "search-a"
    assert len(hits_b) == 1
    assert hits_b[0]["session_id"] == "search-b"


def test_delete_session(tenant_a):
    tenant_a.create_session("del-me", source="cli")
    tenant_a.append_message("del-me", role="user", content="bye")
    assert tenant_a.delete_session("del-me") is True
    assert tenant_a.get_session("del-me") is None
