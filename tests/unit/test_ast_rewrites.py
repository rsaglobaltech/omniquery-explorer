"""Unit tests for the deterministic AST rewrite engine."""

from __future__ import annotations

from omniquery.domain.entities.column import Column
from omniquery.domain.entities.database_schema import DatabaseSchema, EngineType
from omniquery.domain.entities.table import Table
from omniquery.infrastructure.optimization.ast_rewrites import propose_rewrites


def _entity_schema() -> DatabaseSchema:
    return DatabaseSchema(
        engine=EngineType.POSTGRESQL,
        tables=[
            Table(
                name="entity",
                columns=[
                    Column(name="id", sql_type="INT", is_primary_key=True),
                    Column(name="pr", sql_type="VARCHAR(40)"),
                ],
            )
        ],
    )


class TestInToExists:
    def test_rewrites_plain_in_subquery(self):
        sql = (
            "SELECT b.id FROM entity b WHERE b.id IN "
            "(SELECT a.parent_id FROM child a WHERE a.flag = 1)"
        )
        candidates = propose_rewrites(sql)
        by_rule = {c.rule_id: c for c in candidates}
        assert "IN_TO_EXISTS" in by_rule
        cand = by_rule["IN_TO_EXISTS"]
        assert cand.proven_equivalent
        assert "EXISTS" in cand.sql.upper()
        assert "IN (" not in cand.sql.upper().replace("IN (SELECT", "")

    def test_leaves_not_in_alone(self):
        # NOT IN has different NULL semantics than NOT EXISTS — must abstain.
        sql = (
            "SELECT b.id FROM entity b WHERE b.id NOT IN "
            "(SELECT a.parent_id FROM child a)"
        )
        candidates = propose_rewrites(sql)
        assert all(c.rule_id != "IN_TO_EXISTS" for c in candidates)

    def test_abstains_on_alias_collision(self):
        # Outer qualifier `a` would be captured inside the subquery scope.
        sql = (
            "SELECT a.id FROM entity a WHERE a.id IN "
            "(SELECT a.parent_id FROM child a)"
        )
        candidates = propose_rewrites(sql)
        assert all(c.rule_id != "IN_TO_EXISTS" for c in candidates)

    def test_abstains_on_limit_in_subquery(self):
        sql = (
            "SELECT b.id FROM entity b WHERE b.id IN "
            "(SELECT a.parent_id FROM child a LIMIT 5)"
        )
        candidates = propose_rewrites(sql)
        assert all(c.rule_id != "IN_TO_EXISTS" for c in candidates)


class TestRedundantSelfSubquery:
    def test_collapses_pk_in_subquery_same_table(self):
        # The doc's canonical example, post-translation.
        sql = (
            "SELECT b.id FROM entity b WHERE b.id IN "
            "(SELECT a.id FROM entity a WHERE a.pr = 'x')"
        )
        candidates = propose_rewrites(sql, schema=_entity_schema())
        by_rule = {c.rule_id: c for c in candidates}
        assert "REDUNDANT_SELF_SUBQUERY" in by_rule
        collapsed = by_rule["REDUNDANT_SELF_SUBQUERY"]
        assert collapsed.proven_equivalent
        # The subquery must be gone; the predicate must reference the outer alias.
        assert "IN (" not in collapsed.sql.upper()
        assert "b.pr = 'x'" in collapsed.sql

    def test_abstains_without_schema(self):
        sql = (
            "SELECT b.id FROM entity b WHERE b.id IN "
            "(SELECT a.id FROM entity a WHERE a.pr = 'x')"
        )
        candidates = propose_rewrites(sql)
        assert all(c.rule_id != "REDUNDANT_SELF_SUBQUERY" for c in candidates)

    def test_abstains_when_column_is_not_pk(self):
        sql = (
            "SELECT b.id FROM entity b WHERE b.pr IN "
            "(SELECT a.pr FROM entity a WHERE a.id > 5)"
        )
        candidates = propose_rewrites(sql, schema=_entity_schema())
        assert all(c.rule_id != "REDUNDANT_SELF_SUBQUERY" for c in candidates)

    def test_abstains_on_different_table(self):
        sql = (
            "SELECT b.id FROM entity b WHERE b.id IN "
            "(SELECT a.entity_id FROM audit a WHERE a.pr = 'x')"
        )
        candidates = propose_rewrites(sql, schema=_entity_schema())
        assert all(c.rule_id != "REDUNDANT_SELF_SUBQUERY" for c in candidates)


class TestCandidateHygiene:
    def test_no_candidates_for_already_optimal_sql(self):
        candidates = propose_rewrites("SELECT id FROM orders WHERE id = 1")
        # Nothing to unnest, nothing to collapse → at most the sqlglot
        # pipeline, and only if it actually changed the statement.
        for cand in candidates:
            assert cand.sql.strip() != "SELECT id FROM orders WHERE id = 1"

    def test_unparseable_sql_returns_empty(self):
        assert propose_rewrites("NOT ( VALID <<< SQL") == []

    def test_proven_candidates_listed_before_unproven(self):
        sql = (
            "SELECT b.id FROM entity b WHERE b.id IN "
            "(SELECT a.id FROM entity a WHERE a.pr = 'x')"
        )
        candidates = propose_rewrites(sql, schema=_entity_schema())
        proven_seen = False
        for cand in reversed(candidates):
            if cand.proven_equivalent:
                proven_seen = True
            elif proven_seen:
                raise AssertionError("unproven candidate ordered before proven one")


class TestCteAliasNotATable:
    def test_referenced_tables_excludes_cte_aliases(self):
        from omniquery.infrastructure.db.sql_guard import referenced_tables

        sql = "WITH recent AS (SELECT id FROM orders) SELECT * FROM recent"
        assert referenced_tables(sql) == ["orders"]


class TestDdlNeverExecutable:
    """Invariant: recommended indexes are TEXT for the migration pipeline.

    Even if a CREATE INDEX string ever leaked into an execution path,
    sql_guard rejects all DDL at the AST level — documented here so the
    guarantee survives refactors.
    """

    def test_create_index_rejected_by_guard(self):
        import pytest

        from omniquery.infrastructure.db.sql_guard import (
            SqlGuardError,
            assert_read_only,
        )

        with pytest.raises(SqlGuardError):
            assert_read_only("CREATE INDEX idx_x ON orders (status)")

    def test_create_index_inside_cte_rejected(self):
        import pytest

        from omniquery.infrastructure.db.sql_guard import (
            SqlGuardError,
            assert_read_only,
        )

        with pytest.raises(SqlGuardError):
            assert_read_only(
                "WITH x AS (SELECT 1) CREATE INDEX idx_y ON t (c)"
            )
