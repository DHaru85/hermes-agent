"""Tests for dashboard auth provider selection policy."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from hermes_cli.dashboard_auth.policy import (
    is_local_accounts_enabled,
    is_local_accounts_exclusive,
    load_local_accounts_config,
)


@pytest.fixture(autouse=True)
def _clear_pg_dsn(monkeypatch):
    monkeypatch.delenv("HERMES_PG_DSN", raising=False)


class TestLocalAccountsPolicy:
    def test_enabled_by_default(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.dashboard_auth.policy.load_local_accounts_config",
            lambda: {},
        )
        assert is_local_accounts_enabled() is True

    def test_exclusive_false_when_disabled(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.dashboard_auth.policy.load_local_accounts_config",
            lambda: {"enabled": False, "exclusive": True},
        )
        assert is_local_accounts_exclusive() is False

    def test_exclusive_honours_explicit_false(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.dashboard_auth.policy.load_local_accounts_config",
            lambda: {"enabled": True, "exclusive": False},
        )
        assert is_local_accounts_exclusive() is False

    def test_exclusive_auto_true_for_postgresql(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.dashboard_auth.policy.load_local_accounts_config",
            lambda: {"enabled": True},
        )
        monkeypatch.setattr(
            "session_store.resolve_session_backend",
            lambda: "postgresql",
        )
        assert is_local_accounts_exclusive() is True

    def test_exclusive_auto_false_for_sqlite(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.dashboard_auth.policy.load_local_accounts_config",
            lambda: {"enabled": True},
        )
        monkeypatch.setattr(
            "session_store.resolve_session_backend",
            lambda: "sqlite",
        )
        assert is_local_accounts_exclusive() is False


class TestBasicRegisterExclusive:
    def test_skips_when_local_accounts_exclusive(self, monkeypatch):
        import plugins.dashboard_auth.basic as basic_plugin

        monkeypatch.setattr(
            "hermes_cli.dashboard_auth.policy.is_local_accounts_exclusive",
            lambda: True,
        )
        monkeypatch.setenv("HERMES_DASHBOARD_BASIC_AUTH_USERNAME", "admin")
        monkeypatch.setenv("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "secret")
        ctx = MagicMock()
        basic_plugin.register(ctx)
        ctx.register_dashboard_auth_provider.assert_not_called()
        assert "exclusive" in basic_plugin.LAST_SKIP_REASON
