"""Unit tests for hermes_state_v2 user management (no live DB)."""

from datetime import datetime, timezone

import pytest

from hermes_state_v2.users import User, hash_password, VALID_ROLES
from hermes_state_v2.users.model import User as UserModel


def test_hash_password_md5_lowercase():
    assert hash_password("hello") == "5d41402abc4b2a76b9719d911017c592"
    assert hash_password("HELLO") == "5d41402abc4b2a76b9719d911017c592"


def test_user_to_public_dict_excludes_password():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    user = UserModel(
        id="u1",
        username="alice",
        password=hash_password("secret"),
        role="user",
        phone=None,
        email="alice@example.com",
        avatar=None,
        settings=None,
        is_deleted=False,
        created_at=now,
        updated_at=now,
    )
    public = user.to_public_dict()
    assert "password" not in public
    assert public["username"] == "alice"
    assert public["email"] == "alice@example.com"


def test_valid_roles():
    assert "admin" in VALID_ROLES
    assert "user" in VALID_ROLES


def test_user_from_row():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    row = {
        "id": "id-1",
        "username": "bob",
        "password": "abc",
        "role": "admin",
        "phone": "13800138000",
        "email": "bob@example.com",
        "avatar": "https://example.com/a.png",
        "settings": '{"theme":"dark"}',
        "is_deleted": False,
        "created_at": now,
        "updated_at": now,
    }
    user = User.from_row(row)
    assert user.id == "id-1"
    assert user.role == "admin"
    assert user.phone == "13800138000"
    assert user.settings == '{"theme":"dark"}'
