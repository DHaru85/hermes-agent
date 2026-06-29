"""Tests for session_store backend selection."""

from __future__ import annotations

import pytest

import session_store


@pytest.fixture(autouse=True)
def _clear_config_cache():
    session_store.clear_storage_config_cache()
    yield
    session_store.clear_storage_config_cache()


def test_resolve_backend_defaults_to_sqlite(monkeypatch):
    monkeypatch.delenv("HERMES_PG_DSN", raising=False)
    monkeypatch.setattr(
        session_store,
        "_storage_config",
        lambda: {"backend": "auto", "postgresql": {"dsn": None}},
    )
    assert session_store.resolve_session_backend() == "sqlite"


def test_resolve_backend_auto_uses_postgresql_when_dsn_set(monkeypatch):
    monkeypatch.setenv("HERMES_PG_DSN", "postgresql://localhost/hermes")
    monkeypatch.setattr(
        session_store,
        "_storage_config",
        lambda: {"backend": "auto", "postgresql": {"dsn": None}},
    )
    assert session_store.resolve_session_backend() == "postgresql"


def test_resolve_backend_explicit_postgresql_requires_dsn(monkeypatch):
    monkeypatch.delenv("HERMES_PG_DSN", raising=False)
    monkeypatch.setattr(
        session_store,
        "_storage_config",
        lambda: {"backend": "postgresql", "postgresql": {"dsn": None}},
    )
    with pytest.raises(ValueError, match="DSN"):
        session_store.resolve_session_backend()


def test_resolve_tenant_id_from_profile():
    assert session_store.resolve_tenant_id(profile="coder") == "coder"


def test_open_session_db_sqlite(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(
        session_store,
        "_storage_config",
        lambda: {"backend": "sqlite", "postgresql": {}},
    )
    db = session_store.open_session_db()
    db.create_session("s1", source="cli")
    assert db.get_session("s1") is not None
    db.close()
