"""Deterministic AST rewrites — the no-LLM fast path.

Classic optimizer transformations implemented over sqlglot. Each transform
carries an explicit *precondition*; when the precondition cannot be proven
from the AST (plus optional schema), the transform abstains rather than
risk changing semantics. Proven candidates can be accepted without an LLM
round-trip, which is what keeps the common case under a second.

Transforms shipped in phase 1:

- ``IN (subquery)`` → correlated ``EXISTS`` (semi-join shape). Plain IN
  only — NOT IN has different NULL semantics and is left alone.
- Redundant self-subquery elimination: ``x.pk IN (SELECT t.pk FROM t WHERE
  pred)`` where the outer FROM is the same base table collapses to the
  pushed-down predicate. Requires the projected column to be the table's
  primary key (schema-proven) so the subquery cannot change cardinality.
- sqlglot's own optimizer pipeline as a best-effort candidate (marked
  unproven; only wins if EXPLAIN says its plan is cheaper).
"""

from __future__ import annotations

import logging

import sqlglot
from sqlglot import exp

from omniquery.domain.entities.database_schema import DatabaseSchema, EngineType
from omniquery.domain.entities.optimization import RewriteCandidate
from omniquery.infrastructure.db.sql_guard import dialect_of

logger = logging.getLogger(__name__)


def propose_rewrites(
    sql: str,
    engine: EngineType | None = None,
    schema: DatabaseSchema | None = None,
) -> list[RewriteCandidate]:
    """Return deduplicated rewrite candidates for ``sql`` (possibly empty)."""
    dialect = dialect_of(engine) if engine else ""
    try:
        root = sqlglot.parse_one(sql, read=dialect or None)
    except sqlglot.errors.ParseError:
        return []

    candidates: list[RewriteCandidate] = []
    original_normalized = _normalize(root, dialect)

    eliminated = _eliminate_redundant_self_subquery(root.copy(), schema)
    if eliminated is not None:
        candidates.append(
            RewriteCandidate(
                sql=eliminated.sql(dialect=dialect or None),
                rule_id="REDUNDANT_SELF_SUBQUERY",
                proven_equivalent=True,
                description="IN-subquery over the same table's primary key "
                "collapsed to a pushed-down predicate.",
            )
        )

    exists_form = _in_subquery_to_exists(root.copy())
    if exists_form is not None:
        candidates.append(
            RewriteCandidate(
                sql=exists_form.sql(dialect=dialect or None),
                rule_id="IN_TO_EXISTS",
                proven_equivalent=True,
                description="IN (subquery) rewritten as correlated EXISTS "
                "(semi-join shape).",
            )
        )

    optimized = _sqlglot_optimize(root.copy(), dialect, schema)
    if optimized is not None:
        candidates.append(
            RewriteCandidate(
                sql=optimized.sql(dialect=dialect or None),
                rule_id="SQLGLOT_OPTIMIZER",
                proven_equivalent=False,
                description="sqlglot optimizer pipeline (qualified, "
                "predicates pushed down, subqueries unnested).",
            )
        )

    # Drop no-ops and duplicates, preserving order (proven transforms first).
    unique: list[RewriteCandidate] = []
    seen: set[str] = {original_normalized}
    for cand in candidates:
        try:
            normalized = _normalize(
                sqlglot.parse_one(cand.sql, read=dialect or None), dialect
            )
        except sqlglot.errors.ParseError:
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        unique.append(cand)
    return unique


def _normalize(root: exp.Expression, dialect: str) -> str:
    return root.sql(dialect=dialect or None, normalize=True, comments=False)


# ---------------------------------------------------------------------------
# IN (subquery) → EXISTS
# ---------------------------------------------------------------------------

def _in_subquery_to_exists(root: exp.Expression) -> exp.Expression | None:
    """Rewrite the first eligible plain ``IN (SELECT …)`` as EXISTS.

    Preconditions (abstain when any fails):
    - the IN is not negated (NOT IN keeps its NULL semantics),
    - the left side is a bare column,
    - the subquery is a single SELECT with exactly one projected column,
      no LIMIT/OFFSET/GROUP BY/DISTINCT/set operations,
    - no alias collision between subquery sources and the outer column's
      qualifier (the correlation predicate must stay unambiguous).
    """
    changed = False

    for in_node in list(root.find_all(exp.In)):
        if changed:
            break
        if isinstance(in_node.parent, exp.Not):
            continue
        outer_col = in_node.this
        if not isinstance(outer_col, exp.Column):
            continue
        query = in_node.args.get("query")
        if not isinstance(query, exp.Subquery):
            continue
        inner = query.this
        if not isinstance(inner, exp.Select):
            continue
        if inner.args.get("distinct") or inner.args.get("group") or inner.args.get(
            "limit"
        ) or inner.args.get("offset"):
            continue
        projections = inner.expressions
        if len(projections) != 1:
            continue
        proj = projections[0]
        if isinstance(proj, exp.Alias):
            proj = proj.this
        if not isinstance(proj, exp.Column):
            continue
        inner_aliases = {t.alias_or_name.lower() for t in inner.find_all(exp.Table)}
        if outer_col.table and outer_col.table.lower() in inner_aliases:
            # The outer qualifier would be captured by the subquery scope.
            continue

        correlated = inner.copy()
        correlated.set("expressions", [exp.Literal.number(1)])
        correlation = exp.EQ(this=proj.copy(), expression=outer_col.copy())
        existing_where = correlated.args.get("where")
        if existing_where is not None:
            correlated.set(
                "where",
                exp.Where(
                    this=exp.And(this=existing_where.this, expression=correlation)
                ),
            )
        else:
            correlated.set("where", exp.Where(this=correlation))

        in_node.replace(exp.Exists(this=correlated))
        changed = True

    return root if changed else None


# ---------------------------------------------------------------------------
# Redundant self-subquery elimination
# ---------------------------------------------------------------------------

def _eliminate_redundant_self_subquery(
    root: exp.Expression, schema: DatabaseSchema | None
) -> exp.Expression | None:
    """Collapse ``outer.pk IN (SELECT t.pk FROM t WHERE pred)`` to ``pred``.

    Preconditions (all schema-proven, otherwise abstain):
    - outer FROM is a single base table T (no joins),
    - the subquery selects from the same single table T (no joins),
    - both the outer column and the projected column are T's primary key
      (single-column PK), so the IN cannot filter differently than the
      predicate itself and cannot duplicate rows,
    - the subquery has no DISTINCT/GROUP BY/LIMIT/OFFSET.
    """
    if schema is None:
        return None
    select = root if isinstance(root.unnest(), exp.Select) else None
    if select is None or not isinstance(root, exp.Select):
        return None
    select = root

    from_clause = select.args.get("from")
    if from_clause is None or select.args.get("joins"):
        return None
    outer_table_expr = from_clause.this
    if not isinstance(outer_table_expr, exp.Table):
        return None
    outer_table = outer_table_expr.name
    outer_alias = outer_table_expr.alias_or_name

    table_meta = schema.get_table(outer_table)
    if table_meta is None:
        return None
    pks = table_meta.primary_keys
    if len(pks) != 1:
        return None
    pk_name = pks[0].name.lower()

    where = select.args.get("where")
    if where is None:
        return None

    for in_node in list(where.find_all(exp.In)):
        if isinstance(in_node.parent, exp.Not):
            continue
        outer_col = in_node.this
        if not isinstance(outer_col, exp.Column) or outer_col.name.lower() != pk_name:
            continue
        query = in_node.args.get("query")
        if not isinstance(query, exp.Subquery):
            continue
        inner = query.this
        if not isinstance(inner, exp.Select):
            continue
        if inner.args.get("distinct") or inner.args.get("group") or inner.args.get(
            "limit"
        ) or inner.args.get("offset") or inner.args.get("joins"):
            continue
        inner_from = inner.args.get("from")
        if inner_from is None or not isinstance(inner_from.this, exp.Table):
            continue
        inner_table_expr = inner_from.this
        if inner_table_expr.name.lower() != outer_table.lower():
            continue
        projections = inner.expressions
        if len(projections) != 1:
            continue
        proj = projections[0]
        if isinstance(proj, exp.Alias):
            proj = proj.this
        if not isinstance(proj, exp.Column) or proj.name.lower() != pk_name:
            continue
        inner_where = inner.args.get("where")
        if inner_where is None:
            continue

        # Re-qualify the inner predicate's columns to the outer alias.
        inner_alias = inner_table_expr.alias_or_name.lower()

        def _requalify(node: exp.Expression) -> exp.Expression:
            if (
                isinstance(node, exp.Column)
                and (not node.table or node.table.lower() == inner_alias)
            ):
                return exp.Column(
                    this=node.this.copy(),
                    table=exp.to_identifier(outer_alias),
                )
            return node

        pushed = inner_where.this.copy().transform(_requalify)
        in_node.replace(pushed)
        return root

    return None


# ---------------------------------------------------------------------------
# sqlglot optimizer pipeline (best-effort, unproven)
# ---------------------------------------------------------------------------

def _sqlglot_optimize(
    root: exp.Expression, dialect: str, schema: DatabaseSchema | None
) -> exp.Expression | None:
    """Run sqlglot's optimizer with the introspected schema mapping.

    The pipeline needs column types to qualify identifiers; without a
    schema we skip it entirely. Any internal failure is swallowed — this
    candidate is a bonus, never a requirement.
    """
    if schema is None:
        return None
    mapping = {
        table.name: {col.name: col.sql_type or "TEXT" for col in table.columns}
        for table in schema.tables
    }
    try:
        from sqlglot.optimizer import optimize

        return optimize(root, schema=mapping, dialect=dialect or None)
    except Exception as exc:  # noqa: BLE001 — optimizer is best-effort
        logger.debug("sqlglot optimizer skipped: %s", exc)
        return None
