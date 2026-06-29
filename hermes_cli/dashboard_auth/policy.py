"""Dashboard auth provider selection policy.

When ``dashboard.local_accounts.exclusive`` is active (explicitly or
automatically when PostgreSQL is the session backend), only the PG-backed
``local_accounts`` provider registers — ``basic``, ``nous``, and
``self_hosted`` decline so the login page exposes a single multi-user path.
"""
from __future__ import annotations

from typing import Any

_SUPPRESS_REASON = (
    "dashboard.local_accounts.exclusive is active (PostgreSQL multi-user "
    "mode); other dashboard auth providers are disabled. Set "
    "dashboard.local_accounts.exclusive: false to use OAuth or basic_auth "
    "alongside local accounts."
)


def load_local_accounts_config() -> dict[str, Any]:
    """Return ``dashboard.local_accounts`` from config, or ``{}``."""
    try:
        from hermes_cli.config import cfg_get, load_config

        cfg = load_config()
        section = cfg_get(cfg, "dashboard", "local_accounts", default=None)
        return section if isinstance(section, dict) else {}
    except Exception:
        return {}


def is_local_accounts_enabled() -> bool:
    return bool(load_local_accounts_config().get("enabled", True))


def is_local_accounts_exclusive() -> bool:
    """True when only ``local_accounts`` should register as a dashboard auth provider."""
    section = load_local_accounts_config()
    if not section.get("enabled", True):
        return False
    exclusive = section.get("exclusive")
    if exclusive is not None:
        return bool(exclusive)
    try:
        from session_store import resolve_session_backend

        return resolve_session_backend() == "postgresql"
    except (ValueError, ImportError):
        return False


def other_providers_suppressed_reason() -> str:
    return _SUPPRESS_REASON
