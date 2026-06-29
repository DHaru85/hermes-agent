"""Tests for hermes_state_v2.postgresql SQL helper fragments."""

from hermes_state_v2.postgresql import sql_helpers as sql


def test_listable_child_sql_uses_schema_qualified_sessions_table():
    fragment = sql.listable_child_sql("s", "hermes")
    assert '"hermes".sessions' in fragment
    assert "FROM sessions " not in fragment


def test_branch_and_compression_child_sql_use_schema():
    branch = sql.branch_child_sql("child", "myschema")
    compression = sql.compression_child_sql("child", "myschema")
    assert '"myschema".sessions' in branch
    assert '"myschema".sessions' in compression
