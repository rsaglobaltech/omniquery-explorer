"""Static SQL anti-pattern detection over the sqlglot AST.

Every rule is deterministic and cheap (microseconds): no DB round-trip,
no LLM call. Rules emit ``PerfFinding`` value objects; the use case merges
them with EXPLAIN-based signals and feeds them to the rewriter prompt.

Rules that need catalogue context (``MISSING_WHERE_INDEX``) only fire when
the caller provides ``RuleContext.schema`` / ``indexes``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from omniquery.domain.entities.database_schema import DatabaseSchema, EngineType
from omniquery.domain.entities.optimization import (
    FindingSeverity,
    IndexInfo,
    PerfFinding,
)
from omniquery.infrastructure.db.sql_guard import dialect_of

# OFFSET below this many rows is cheap enough not to flag.
_OFFSET_THRESHOLD = 1000
# IN lists longer than this defeat plan caching and bloat parse time.
_IN_LIST_THRESHOLD = 100


@dataclass(frozen=True)
class RuleContext:
    """Optional catalogue context that unlocks index-aware rules."""

    schema: DatabaseSchema | None = None
    indexes: tuple[IndexInfo, ...] = field(default_factory=tuple)


def analyze(
    sql: str,
    engine: EngineType | None = None,
    context: RuleContext | None = None,
) -> list[PerfFinding]:
    """Run every rule against ``sql`` and return the merged findings.

    Parse errors yield a single INFO finding instead of raising — static
    analysis must never break the pipeline.
    """
    dialect = dialect_of(engine) if engine else ""
    try:
        root = sqlglot.parse_one(sql, read=dialect or None)
    except sqlglot.errors.ParseError as exc:
        return [
            PerfFinding(
                rule_id="PARSE_ERROR",
                severity=FindingSeverity.INFO,
                message=f"Could not parse SQL for static analysis: {exc}",
            )
        ]

    ctx = context or RuleContext()
    findings: list[PerfFinding] = []
    for rule in _RULES:
        findings.extend(rule(root, ctx))
    return findings


# ---------------------------------------------------------------------------
# Rules — each takes the parsed root + context, returns findings
# ---------------------------------------------------------------------------

def _select_star(root: exp.Expression, _: RuleContext) -> list[PerfFinding]:
    out = []
    for select in root.find_all(exp.Select):
        if any(isinstance(e, exp.Star) for e in select.expressions):
            out.append(
                PerfFinding(
                    rule_id="SELECT_STAR",
                    severity=FindingSeverity.WARN,
                    message="SELECT * fetches every column.",
                    suggestion="Project only the columns the caller uses; "
                    "narrower rows mean less IO and better covering-index odds.",
                )
            )
            break  # one finding is enough regardless of nesting depth
    return out


def _leading_wildcard_like(root: exp.Expression, _: RuleContext) -> list[PerfFinding]:
    out = []
    for like in root.find_all(exp.Like, exp.ILike):
        pattern = like.expression
        if isinstance(pattern, exp.Literal) and pattern.is_string:
            value = pattern.this or ""
            if value.startswith("%"):
                out.append(
                    PerfFinding(
                        rule_id="LEADING_WILDCARD_LIKE",
                        severity=FindingSeverity.WARN,
                        message=f"LIKE '{value}' cannot use a B-tree index.",
                        suggestion="Use full-text search or a trigram index "
                        "(pg_trgm) for contains-style matching.",
                    )
                )
    return out


def _function_on_column_in_where(
    root: exp.Expression, _: RuleContext
) -> list[PerfFinding]:
    out = []
    seen: set[str] = set()
    for where in root.find_all(exp.Where):
        for func in where.find_all(exp.Func):
            # Casts and date-truncation on a column inside a predicate stop
            # the planner from using a plain index on that column.
            col = func.find(exp.Column)
            if col is None:
                continue
            name = func.sql_name().lower()
            key = f"{name}:{col.sql()}"
            if key in seen:
                continue
            seen.add(key)
            out.append(
                PerfFinding(
                    rule_id="FUNC_ON_COLUMN_IN_WHERE",
                    severity=FindingSeverity.WARN,
                    message=f"{name.upper()}({col.sql()}) in WHERE defeats a "
                    "plain index on that column.",
                    suggestion="Rewrite the predicate so the bare column is "
                    "compared (move the function to the constant side) or "
                    "create a functional index.",
                )
            )
    return out


def _cartesian_join(root: exp.Expression, _: RuleContext) -> list[PerfFinding]:
    out = []
    for join in root.find_all(exp.Join):
        kind = (join.kind or "").upper()
        if kind == "CROSS":
            out.append(
                PerfFinding(
                    rule_id="CARTESIAN_JOIN",
                    severity=FindingSeverity.CRITICAL,
                    message="Explicit CROSS JOIN multiplies row counts.",
                    suggestion="Add a join condition or restructure as EXISTS.",
                )
            )
        elif join.args.get("on") is None and join.args.get("using") is None:
            # Comma-style joins parse as condition-less Join nodes; the
            # linking predicate may legally live in WHERE, so warn not crit.
            out.append(
                PerfFinding(
                    rule_id="CARTESIAN_JOIN",
                    severity=FindingSeverity.WARN,
                    message="Join without ON/USING condition detected.",
                    suggestion="Verify the linking predicate exists (in WHERE) "
                    "or add an explicit ON clause.",
                )
            )
    return out


def _correlated_subquery(root: exp.Expression, _: RuleContext) -> list[PerfFinding]:
    out = []
    for sub in root.find_all(exp.Subquery):
        # EXISTS subqueries are correlated by design — skip them.
        if isinstance(sub.parent, exp.Exists):
            continue
        inner = sub.this
        if not isinstance(inner, exp.Select):
            continue
        own_sources = {
            t.alias_or_name.lower() for t in inner.find_all(exp.Table)
        }
        for col in inner.find_all(exp.Column):
            if col.table and col.table.lower() not in own_sources:
                out.append(
                    PerfFinding(
                        rule_id="CORRELATED_SUBQUERY",
                        severity=FindingSeverity.WARN,
                        message=f"Subquery references outer column "
                        f"{col.sql()} — executed once per outer row.",
                        suggestion="Rewrite as a JOIN (or LATERAL) so the "
                        "engine evaluates it once.",
                    )
                )
                break
    return out


def _large_offset(root: exp.Expression, _: RuleContext) -> list[PerfFinding]:
    out = []
    for offset in root.find_all(exp.Offset):
        literal = offset.expression
        if isinstance(literal, exp.Literal) and literal.is_int:
            value = int(literal.this)
            if value >= _OFFSET_THRESHOLD:
                out.append(
                    PerfFinding(
                        rule_id="LARGE_OFFSET",
                        severity=FindingSeverity.WARN,
                        message=f"OFFSET {value} scans and discards {value} rows.",
                        suggestion="Use keyset pagination "
                        "(WHERE id > :last_seen ORDER BY id LIMIT n).",
                    )
                )
    return out


def _order_by_without_limit(root: exp.Expression, _: RuleContext) -> list[PerfFinding]:
    # Only the outermost select matters: ordered subqueries usually feed a
    # LIMIT or window upstream.
    select = root if isinstance(root, exp.Select) else None
    if select is None:
        return []
    has_order = select.args.get("order") is not None
    has_limit = select.args.get("limit") is not None or any(
        isinstance(n, exp.Fetch) for n in select.walk()
    )
    if has_order and not has_limit:
        return [
            PerfFinding(
                rule_id="ORDER_BY_NO_LIMIT",
                severity=FindingSeverity.INFO,
                message="ORDER BY without LIMIT sorts the full result set.",
                suggestion="Add LIMIT if the caller only consumes the top "
                "rows, or drop the sort if ordering happens client-side.",
            )
        ]
    return []


def _in_large_list(root: exp.Expression, _: RuleContext) -> list[PerfFinding]:
    out = []
    for in_node in root.find_all(exp.In):
        values = in_node.expressions
        if values and len(values) > _IN_LIST_THRESHOLD:
            out.append(
                PerfFinding(
                    rule_id="IN_LARGE_LIST",
                    severity=FindingSeverity.WARN,
                    message=f"IN list with {len(values)} literal values.",
                    suggestion="Join against a VALUES list or a temporary "
                    "table; huge IN lists bloat parse time and defeat plan "
                    "caching.",
                )
            )
    return out


def _missing_where_index(root: exp.Expression, ctx: RuleContext) -> list[PerfFinding]:
    """Flag equality/range filters on columns no index covers (leading column)."""
    if ctx.schema is None:
        return []

    # alias → real table name, as declared in FROM/JOIN
    alias_map: dict[str, str] = {}
    for table in root.find_all(exp.Table):
        alias_map[table.alias_or_name.lower()] = table.name.lower()

    # leading column of every known index, keyed by table
    indexed_leading: dict[str, set[str]] = {}
    for idx in ctx.indexes:
        if idx.columns:
            indexed_leading.setdefault(idx.table.lower(), set()).add(
                idx.columns[0].lower()
            )

    out = []
    seen: set[tuple[str, str]] = set()
    for where in root.find_all(exp.Where):
        for pred in where.find_all(exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE):
            col = pred.find(exp.Column)
            if col is None:
                continue
            table_name = alias_map.get(col.table.lower()) if col.table else None
            if table_name is None:
                # Unqualified column: resolvable only when FROM has 1 table.
                if len(set(alias_map.values())) == 1:
                    table_name = next(iter(alias_map.values()))
                else:
                    continue
            schema_table = ctx.schema.get_table(table_name)
            if schema_table is None:
                continue
            column = schema_table.get_column(col.name)
            if column is None or column.is_primary_key:
                continue
            if col.name.lower() in indexed_leading.get(table_name, set()):
                continue
            key = (table_name, col.name.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append(
                PerfFinding(
                    rule_id="MISSING_WHERE_INDEX",
                    severity=FindingSeverity.INFO,
                    message=f"Filter on {table_name}.{col.name} has no index "
                    "with that leading column.",
                    suggestion=f"Consider: CREATE INDEX idx_{table_name}_"
                    f"{col.name} ON {table_name} ({col.name});",
                )
            )
    return out


_RULES: tuple[Callable[[exp.Expression, RuleContext], list[PerfFinding]], ...] = (
    _select_star,
    _leading_wildcard_like,
    _function_on_column_in_where,
    _cartesian_join,
    _correlated_subquery,
    _large_offset,
    _order_by_without_limit,
    _in_large_list,
    _missing_where_index,
)
