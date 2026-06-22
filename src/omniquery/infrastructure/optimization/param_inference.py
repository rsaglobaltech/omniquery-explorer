"""Infer realistic sample values for query placeholders.

Why this exists: ``EXPLAIN`` needs concrete values where the query carries
``:placeholder`` bind parameters. The plan analyzer falls back to ``NULL``
when a value is missing, but ``WHERE col = NULL`` / ``col > NULL`` is never
true, so the planner estimates ~0 rows and reports a trivially cheap plan.
That makes ``improvement_ratio`` meaningless — both BEFORE and AFTER look
free. See ``docs/QUERY_ADVISOR_PLAN.md`` §6.4 ("Parámetros sin valor real").

The fix: for every placeholder the caller did not supply, map it back to the
column it is compared against (via the sqlglot AST), read that column's
declared type from the already-introspected schema, and substitute a
type-appropriate literal. The planner then uses its real histogram /
selectivity for that value instead of the "matches nothing" NULL path — no
extra database round-trips. Values are only ever fed to ``EXPLAIN`` (which
does not execute), never to the user's query.

Accuracy refinement (most-common-value / sampled real values from profiling)
is a separate, later step; a typed constant is already strictly more
informative to the planner than ``NULL``.
"""

from __future__ import annotations

import logging
from typing import Any

import sqlglot
from sqlglot import exp

from omniquery.domain.entities.database_schema import DatabaseSchema, EngineType
from omniquery.infrastructure.db import sql_guard

logger = logging.getLogger(__name__)

# Comparison nodes whose non-placeholder operand names the column a
# placeholder is matched against.
_BINARY_PREDICATES = (
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Like,
    exp.ILike,
)

# Representative literals by coarse type family. Strings, because the plan
# analyzer's binder quotes non-numeric values; numbers stay unquoted.
_SAMPLE_NUMBER = 1
_SAMPLE_STRING = "sample"
_SAMPLE_DATE = "2020-06-15"
_SAMPLE_TIMESTAMP = "2020-06-15 12:00:00"
_SAMPLE_BOOL = "true"
_SAMPLE_UUID = "00000000-0000-0000-0000-000000000000"


def infer_params(
    sql: str,
    engine: EngineType | None,
    schema: DatabaseSchema | None,
    provided: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return ``provided`` augmented with a sample value per unbound placeholder.

    Caller-supplied values always win. Placeholders that cannot be resolved
    to a known column are left out, so the plan analyzer keeps its existing
    NULL fallback for them — no behaviour regression, only improvement.
    """
    effective: dict[str, Any] = dict(provided or {})
    if schema is None:
        return effective

    dialect = sql_guard.dialect_of(engine) if engine else ""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception as exc:  # noqa: BLE001 — inference is best-effort
        logger.debug("param inference: parse failed: %s", exc)
        return effective
    if tree is None:
        return effective

    alias_map = _alias_map(tree)
    for placeholder in tree.find_all(exp.Placeholder):
        name = placeholder.this
        if not isinstance(name, str) or name in effective:
            continue
        column = _column_node_for(placeholder)
        if column is None:
            continue
        sql_type = _resolve_sql_type(column, alias_map, schema)
        if sql_type is None:
            continue
        value = _sample_for_type(sql_type)
        if value is not None:
            effective[name] = value
    return effective


def _alias_map(tree: exp.Expression) -> dict[str, str]:
    """Map every table alias (and bare name) to its real table name."""
    mapping: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        real = table.name
        if not real:
            continue
        mapping[real.lower()] = real
        alias = table.alias
        if alias:
            mapping[alias.lower()] = real
    return mapping


def _column_node_for(placeholder: exp.Placeholder) -> exp.Column | None:
    """Find the column a placeholder is compared against in its predicate."""
    parent = placeholder.parent
    if parent is None:
        return None

    # x IN (:p) / x IN (:a, :b) — the column is the IN node's left operand.
    if isinstance(parent, exp.In):
        left = parent.this
        return left if isinstance(left, exp.Column) else None

    # col BETWEEN :lo AND :hi — column is the Between's left operand.
    if isinstance(parent, exp.Between):
        left = parent.this
        return left if isinstance(left, exp.Column) else None

    if isinstance(parent, _BINARY_PREDICATES):
        for side in (parent.this, parent.expression):
            if isinstance(side, exp.Column):
                return side
    return None


def _resolve_sql_type(
    column: exp.Column,
    alias_map: dict[str, str],
    schema: DatabaseSchema,
) -> str | None:
    """Resolve a column node to its declared SQL type via the schema."""
    col_name = column.name
    if not col_name:
        return None
    qualifier = column.table  # alias or table name, '' if unqualified

    candidate_tables: list[str]
    if qualifier:
        real = alias_map.get(qualifier.lower())
        candidate_tables = [real] if real else []
    else:
        # Unqualified: search every table in scope; first name match wins.
        candidate_tables = list(dict.fromkeys(alias_map.values()))

    for table_name in candidate_tables:
        table = schema.get_table(table_name)
        if table is None:
            continue
        for col in table.columns:
            if col.name.lower() == col_name.lower():
                return col.sql_type
    return None


def _sample_for_type(sql_type: str) -> Any | None:
    """Map a raw SQL type string to a representative literal value."""
    t = sql_type.strip().lower()

    # Order matters: 'timestamp' contains 'time'; check the most specific
    # families first.
    if any(k in t for k in ("timestamp", "datetime")):
        return _SAMPLE_TIMESTAMP
    if "date" in t:
        return _SAMPLE_DATE
    if "time" in t:
        return _SAMPLE_TIMESTAMP
    if "bool" in t:
        return _SAMPLE_BOOL
    if "uuid" in t:
        return _SAMPLE_UUID
    if any(
        k in t
        for k in (
            "int",
            "serial",
            "numeric",
            "decimal",
            "number",
            "float",
            "double",
            "real",
            "money",
        )
    ):
        return _SAMPLE_NUMBER
    if any(k in t for k in ("char", "text", "string", "clob", "varchar", "enum")):
        return _SAMPLE_STRING
    # Unknown type → leave to the analyzer's NULL fallback.
    return None
