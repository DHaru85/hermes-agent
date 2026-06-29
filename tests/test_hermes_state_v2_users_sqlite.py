"""SQLite fallback tests for hermes_state_v2 user management."""

from __future__ import annotations

import uuid

import pytest

from hermes_state_v2.users import UserService, hash_password
from session_store import clear_storage_config_cache


@pytest.fixture
def sqlite_user_env(tmp_path, monkeypatch):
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


def test_user_service_falls_back_to_sqlite_without_dsn(sqlite_user_env):
    svc = UserService()
    assert svc.backend == "sqlite"

    username = f"sqlite_{uuid.uuid4().hex[:8]}"
    user = svc.create_user(
        username=username,
        password="pass123",
        email=f"{username}@example.com",
    )
    assert user.username == username

    auth = svc.authenticate(username, "pass123")
    assert auth is not None
    assert auth.id == user.id

    assert (sqlite_user_env / "state.db").exists()
    svc.close()


def test_sqlite_user_crud_lifecycle(sqlite_user_env):
    svc = UserService()
    username = f"life_{uuid.uuid4().hex[:8]}"
    user = svc.create_user(
        username=username,
        password="old",
        email=f"{username}@example.com",
        phone="13900139000",
    )

    updated = svc.update_user(
        user.id,
        password="new",
        settings='{"theme":"dark"}',
    )
    assert updated is not None
    assert updated.password == hash_password("new")
    assert updated.settings == '{"theme":"dark"}'

    assert svc.delete_user(user.id)
    assert svc.get_user_by_id(user.id) is None
    svc.close()
