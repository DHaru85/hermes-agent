"""Shared SQL fragments — PostgreSQL dialect of hermes_state helpers."""

from __future__ import annotations


def delegate_from_json(col: str = "model_config") -> str:
    """JSON path for ``_delegate_from`` marker (PostgreSQL jsonb)."""
    return f"({col}::jsonb)->>'_delegate_from'"


def _sessions_table(schema: str) -> str:
    return f'"{schema}".sessions'


def branch_child_sql(alias: str = "s", schema: str = "hermes") -> str:
    a = alias
    sessions = _sessions_table(schema)
    return (
        f"(({a}.model_config::jsonb)->>'_branched_from' IS NOT NULL"
        f" OR EXISTS (SELECT 1 FROM {sessions} p"
        f"            WHERE p.tenant_id = {a}.tenant_id"
        f"              AND p.id = {a}.parent_session_id"
        f"              AND p.end_reason = 'branched'"
        f"              AND {a}.started_at >= p.ended_at))"
    )


def compression_child_sql(alias: str = "s", schema: str = "hermes") -> str:
    a = alias
    sessions = _sessions_table(schema)
    return (
        f"EXISTS (SELECT 1 FROM {sessions} p"
        f"        WHERE p.tenant_id = {a}.tenant_id"
        f"          AND p.id = {a}.parent_session_id"
        f"          AND p.end_reason = 'compression'"
        f"          AND {a}.started_at >= p.ended_at)"
    )


def listable_child_sql(alias: str = "s", schema: str = "hermes") -> str:
    return f"({alias}.parent_session_id IS NULL OR {branch_child_sql(alias=alias, schema=schema)})"


def ephemeral_child_sql(alias: str = "s", schema: str = "hermes") -> str:
    branch = branch_child_sql(alias=alias, schema=schema)
    compression = compression_child_sql(alias=alias, schema=schema)
    return (
        f"({alias}.parent_session_id IS NOT NULL"
        f" AND NOT ({branch})"
        f" AND NOT ({compression}))"
    )


def message_search_text_expr(prefix: str = "") -> str:
    """Concatenated searchable text for FTS / trigram indexes."""
    p = f"{prefix}." if prefix else ""
    return (
        f"COALESCE({p}content, '') || ' ' || "
        f"COALESCE({p}tool_name, '') || ' ' || "
        f"COALESCE({p}tool_calls::text, '')"
    )
