"""Index recommendations must not repeat the same DDL twice.

Static rules phrase their suggestion as prose ("Add via your migration
tool: CREATE INDEX ...;") while the LLM rewriter returns bare DDL, so the
old exact-string dedupe let one index show up twice in CLI/HTTP/SSE output.
"""

from __future__ import annotations

from omniquery.application.agents.optimize_session_graph import _index_key


def test_prose_prefixed_and_bare_ddl_share_a_key():
    prose = (
        "Add via your migration tool: "
        "CREATE INDEX idx_orders_status ON orders (status);"
    )
    bare = "CREATE INDEX idx_orders_status ON orders (status)"
    assert _index_key(prose) == _index_key(bare)


def test_case_and_whitespace_insensitive():
    assert _index_key("create index  idx_a\n  ON t (a);") == _index_key(
        "CREATE INDEX idx_a ON t (a)"
    )


def test_unique_index_keeps_its_identity():
    assert _index_key("CREATE UNIQUE INDEX idx_a ON t (a)") != _index_key(
        "CREATE INDEX idx_a ON t (a)"
    )


def test_different_columns_stay_distinct():
    assert _index_key("CREATE INDEX idx_a ON t (a)") != _index_key(
        "CREATE INDEX idx_a ON t (b)"
    )


def test_non_ddl_text_falls_back_to_the_whole_string():
    assert _index_key("consider partitioning orders") == (
        "consider partitioning orders"
    )
