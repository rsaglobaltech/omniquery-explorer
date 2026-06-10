"""EXPLAIN-based plan analyzer.

Generalizes the cost_guard EXPLAIN gate: instead of veto-or-pass it
*returns* the estimated plan as a portable ``QueryPlan`` so the optimizer
use case can compare BEFORE vs AFTER costs.

EXPLAIN never executes the statement. Engines covered:

- PostgreSQL — ``EXPLAIN (FORMAT JSON)`` → total cost + plan rows + node types.
- MySQL/MariaDB — ``EXPLAIN FORMAT=JSON`` → query_cost + rows examined.
- SQLite — ``EXPLAIN QUERY PLAN`` → no cost units; operations only, with a
  synthetic warning when a full table SCAN appears.
- Oracle/others — None (no portable JSON plan output).

Statements that still carry named placeholders (``:pr``) cannot be planned;
``explain`` substitutes NULL for them as a best effort, and returns None if
the engine refuses.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy import text

from omniquery.domain.entities.database_schema import EngineType
from omniquery.domain.entities.optimization import QueryPlan
from omniquery.domain.ports.outbound.plan_analyzer_port import PlanAnalyzerPort
from omniquery.infrastructure.db.engine_pool import AsyncEnginePool, get_default_pool

logger = logging.getLogger(__name__)

_NAMED_PARAM = re.compile(r"(?<![:\w]):([a-zA-Z_]\w*)")

# Tables whose estimated rows exceed this get a seq-scan warning attached.
_SEQ_SCAN_WARN_ROWS = 100_000


def _engine_type_of(connection_url: str) -> EngineType | None:
    scheme = connection_url.split("://")[0].split("+")[0].lower()
    return {
        "postgresql": EngineType.POSTGRESQL,
        "postgres": EngineType.POSTGRESQL,
        "mysql": EngineType.MYSQL,
        "mariadb": EngineType.MYSQL,
        "oracle": EngineType.ORACLE,
        "sqlite": EngineType.SQLITE,
        "duckdb": EngineType.DUCKDB,
        "mssql": EngineType.MSSQL,
    }.get(scheme)


def parse_postgres_plan(plan_doc: Any) -> QueryPlan:
    """Convert Postgres ``EXPLAIN (FORMAT JSON)`` output to a QueryPlan."""
    if isinstance(plan_doc, str):
        plan_doc = json.loads(plan_doc)
    root = plan_doc[0]["Plan"] if isinstance(plan_doc, list) else plan_doc["Plan"]

    operations: list[str] = []
    warnings: list[str] = []

    def _walk(node: dict[str, Any]) -> None:
        node_type = node.get("Node Type", "?")
        relation = node.get("Relation Name")
        label = f"{node_type} on {relation}" if relation else node_type
        operations.append(label)
        if node_type == "Seq Scan" and int(node.get("Plan Rows", 0)) > _SEQ_SCAN_WARN_ROWS:
            warnings.append(
                f"Sequential scan over {relation or 'relation'} "
                f"(~{int(node['Plan Rows']):,} rows estimated)."
            )
        for child in node.get("Plans", []) or []:
            _walk(child)

    _walk(root)
    return QueryPlan(
        total_cost=float(root.get("Total Cost", 0.0)),
        estimated_rows=int(root.get("Plan Rows", 0)),
        operations=tuple(operations),
        warnings=tuple(warnings),
        raw=root,
    )


def parse_mysql_plan(plan_doc: Any) -> QueryPlan:
    """Convert MySQL ``EXPLAIN FORMAT=JSON`` output to a QueryPlan."""
    if isinstance(plan_doc, str):
        plan_doc = json.loads(plan_doc)
    query_block = plan_doc.get("query_block", {})
    cost = float(query_block.get("cost_info", {}).get("query_cost", 0.0))

    operations: list[str] = []
    warnings: list[str] = []
    largest_rows = 0

    def _walk(node: Any) -> None:
        nonlocal largest_rows
        if isinstance(node, dict):
            table = node.get("table")
            if isinstance(table, dict):
                name = table.get("table_name", "?")
                access = table.get("access_type", "?")
                operations.append(f"{access} on {name}")
                rows = table.get("rows_examined_per_scan", 0)
                if isinstance(rows, int):
                    largest_rows = max(largest_rows, rows)
                    if access == "ALL" and rows > _SEQ_SCAN_WARN_ROWS:
                        warnings.append(
                            f"Full scan (type=ALL) over {name} (~{rows:,} rows)."
                        )
            for value in node.values():
                if isinstance(value, (dict, list)):
                    _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(query_block)
    return QueryPlan(
        total_cost=cost,
        estimated_rows=largest_rows,
        operations=tuple(operations),
        warnings=tuple(warnings),
        raw=query_block,
    )


def parse_sqlite_plan(rows: list[tuple[Any, ...]]) -> QueryPlan:
    """Convert ``EXPLAIN QUERY PLAN`` rows to a QueryPlan (no cost units)."""
    operations: list[str] = []
    warnings: list[str] = []
    for row in rows:
        # (id, parent, notused, detail) — detail is the human-readable step.
        detail = str(row[-1])
        operations.append(detail)
        if detail.upper().startswith("SCAN") and "USING" not in detail.upper():
            warnings.append(f"Unindexed scan: {detail}")
    return QueryPlan(
        total_cost=0.0,
        estimated_rows=0,
        operations=tuple(operations),
        warnings=tuple(warnings),
        raw={"steps": [str(r[-1]) for r in rows]},
    )


class SqlPlanAnalyzerAdapter(PlanAnalyzerPort):
    """Concrete PlanAnalyzerPort issuing dialect-specific EXPLAIN."""

    def __init__(self, pool: AsyncEnginePool | None = None) -> None:
        self._pool = pool or get_default_pool()

    async def explain(
        self,
        connection_url: str,
        sql: str,
        params: dict[str, Any] | None = None,
    ) -> QueryPlan | None:
        engine_type = _engine_type_of(connection_url)
        if engine_type not in (
            EngineType.POSTGRESQL,
            EngineType.MYSQL,
            EngineType.SQLITE,
        ):
            return None

        prepared = self._bind_placeholders(sql, params)
        engine = await self._pool.get(connection_url)
        try:
            async with engine.connect() as conn:
                if engine_type == EngineType.POSTGRESQL:
                    result = await conn.execute(
                        text(f"EXPLAIN (FORMAT JSON) {prepared}")
                    )
                    row = result.fetchone()
                    return parse_postgres_plan(row[0]) if row else None
                if engine_type == EngineType.MYSQL:
                    result = await conn.execute(
                        text(f"EXPLAIN FORMAT=JSON {prepared}")
                    )
                    row = result.fetchone()
                    return parse_mysql_plan(row[0]) if row else None
                result = await conn.execute(text(f"EXPLAIN QUERY PLAN {prepared}"))
                return parse_sqlite_plan([tuple(r) for r in result.fetchall()])
        except Exception as exc:  # noqa: BLE001 — plan is advisory, never fatal
            logger.warning("EXPLAIN failed (%s): %s", engine_type, exc)
            return None

    @staticmethod
    def _bind_placeholders(sql: str, params: dict[str, Any] | None) -> str:
        """Inline sample values for named placeholders so EXPLAIN can plan.

        SQLAlchemy ``text()`` would otherwise require real bind values.
        Values are inlined as literals — acceptable here because the
        statement is only ever EXPLAINed, never executed, and the input
        already passed the read-only sql_guard.
        """

        def _replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if params and name in params:
                value = params[name]
                if isinstance(value, (int, float)):
                    return str(value)
                escaped = str(value).replace("'", "''")
                return f"'{escaped}'"
            return "NULL"

        return _NAMED_PARAM.sub(_replace, sql)
