"""Placeholder → column → typed sample-value inference for realistic EXPLAIN."""

from __future__ import annotations

from omniquery.domain.entities.column import Column
from omniquery.domain.entities.database_schema import DatabaseSchema, EngineType
from omniquery.domain.entities.table import Table
from omniquery.infrastructure.optimization import param_inference


def _schema() -> DatabaseSchema:
    entity = Table(
        name="entity",
        columns=[
            Column(name="id", sql_type="INTEGER", is_primary_key=True),
            Column(name="pr", sql_type="VARCHAR(255)"),
            Column(name="created_at", sql_type="TIMESTAMP"),
            Column(name="active", sql_type="BOOLEAN"),
        ],
    )
    return DatabaseSchema(engine=EngineType.POSTGRESQL, tables=[entity])


def test_infers_value_per_type_via_column():
    sql = (
        "SELECT id FROM entity WHERE pr = :pr AND created_at > :since "
        "AND active = :flag AND id IN (:ids)"
    )
    out = param_inference.infer_params(sql, EngineType.POSTGRESQL, _schema())
    assert out["pr"] == "sample"
    assert out["since"] == "2020-06-15 12:00:00"
    assert out["flag"] == "true"
    assert out["ids"] == 1


def test_caller_values_are_never_overwritten():
    sql = "SELECT id FROM entity WHERE pr = :pr"
    out = param_inference.infer_params(
        sql, EngineType.POSTGRESQL, _schema(), {"pr": "real"}
    )
    assert out["pr"] == "real"


def test_alias_qualified_column_resolves():
    sql = "SELECT b.id FROM entity b WHERE b.created_at > :since"
    out = param_inference.infer_params(sql, EngineType.POSTGRESQL, _schema())
    assert out["since"] == "2020-06-15 12:00:00"


def test_unknown_column_left_for_null_fallback():
    sql = "SELECT id FROM entity WHERE missing_col = :x"
    out = param_inference.infer_params(sql, EngineType.POSTGRESQL, _schema())
    assert "x" not in out  # analyzer keeps its NULL fallback


def test_no_schema_returns_provided_unchanged():
    out = param_inference.infer_params(
        "SELECT 1 WHERE a = :a", EngineType.POSTGRESQL, None, {"a": 5}
    )
    assert out == {"a": 5}


def test_unparseable_sql_is_best_effort():
    out = param_inference.infer_params(
        "this is not sql ((", EngineType.POSTGRESQL, _schema()
    )
    assert out == {}
