"""Integration tests for hermes_state_v2 user management (PostgreSQL)."""

from __future__ import annotations

import os
import uuid

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from hermes_state_v2.users import UserService, hash_password  # noqa: E402


def _test_dsn() -> str | None:
    return os.environ.get("HERMES_TEST_PG_DSN") or os.environ.get("HERMES_PG_DSN")


@pytest.fixture
def pg_dsn():
    dsn = _test_dsn()
    if not dsn:
        pytest.skip("Set HERMES_TEST_PG_DSN or HERMES_PG_DSN to run user integration tests")
    return dsn


@pytest.fixture
def user_service(pg_dsn):
    svc = UserService(dsn=pg_dsn, schema=f"test_users_{uuid.uuid4().hex[:8]}")
    yield svc
    svc.close()


def test_create_and_authenticate_user(user_service):
    username = f"user_{uuid.uuid4().hex[:8]}"
    email = f"{username}@example.com"
    user = user_service.create_user(
        username=username,
        password="secret123",
        email=email,
        role="user",
        phone="13800138000",
    )
    assert user.id
    assert user.username == username
    assert user.password == hash_password("secret123")
    assert user.role == "user"
    assert user.phone == "13800138000"
    assert not user.is_deleted

    by_id = user_service.get_user_by_id(user.id)
    assert by_id is not None
    assert by_id.username == username

    auth = user_service.authenticate(username, "secret123")
    assert auth is not None
    assert auth.id == user.id

    auth_email = user_service.authenticate(email, "secret123")
    assert auth_email is not None
    assert auth_email.id == user.id

    assert user_service.authenticate(username, "wrong") is None


def test_update_and_soft_delete_user(user_service):
    username = f"upd_{uuid.uuid4().hex[:8]}"
    user = user_service.create_user(
        username=username,
        password="oldpass",
        email=f"{username}@example.com",
    )
    updated = user_service.update_user(
        user.id,
        password="newpass",
        avatar="https://example.com/avatar.png",
        settings='{"lang":"zh"}',
    )
    assert updated is not None
    assert updated.password == hash_password("newpass")
    assert updated.avatar == "https://example.com/avatar.png"
    assert updated.settings == '{"lang":"zh"}'

    assert user_service.delete_user(user.id)
    assert user_service.get_user_by_id(user.id) is None
    assert user_service.authenticate(username, "newpass") is None
