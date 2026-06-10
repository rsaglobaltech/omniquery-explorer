from __future__ import annotations

import asyncio
import logging

from omniquery.domain.entities.optimization import (
    FindingSeverity,
    OptimizationRequest,
    OptimizationResult,
    PerfFinding,
    QueryLanguage,
    QueryPlan,
    RewriteCandidate,
)
from omniquery.domain.ports.inbound.query_optimizer_use_case import (
    QueryOptimizerUseCase,
)
from omniquery.domain.ports.outbound.database_port import DatabasePort
from omniquery.domain.ports.outbound.dialect_translator_port import (
    DialectTranslatorPort,
)
from omniquery.domain.ports.outbound.index_catalog_port import IndexCatalogPort
from omniquery.domain.ports.outbound.plan_analyzer_port import PlanAnalyzerPort
from omniquery.domain.ports.outbound.query_rewriter_port import (
    QueryRewriterPort,
    RewriteContext,
)
from omniquery.infrastructure.db import sql_guard
from omniquery.infrastructure.governance.cost_guard import BudgetExceeded, BudgetTracker
from omniquery.infrastructure.governance.pii_policy import PiiPolicy
from omniquery.infrastructure.optimization import antipattern_rules, ast_rewrites
from omniquery.infrastructure.optimization.query_extractor import extract_query_text

logger = logging.getLogger(__name__)

# A candidate must beat the original plan by at least this factor to win —
# planner estimates jitter, so a hair-thin "improvement" is noise.
_MIN_IMPROVEMENT = 1.05


class OptimizeQueryUseCase(QueryOptimizerUseCase):
    """
    Concrete orchestration of the query-optimization pipeline (phase 1: SQL).

    Two-tier strategy: deterministic AST rewrites first (microseconds, no
    LLM); the LLM rewriter only runs when the rules produce no proven
    candidate. The user's query is NEVER executed — only EXPLAINed.
    """

    def __init__(
        self,
        db: DatabasePort,
        plan_analyzer: PlanAnalyzerPort,
        index_catalog: IndexCatalogPort,
        rewriter: QueryRewriterPort | None = None,
        translator: DialectTranslatorPort | None = None,
        budget: BudgetTracker | None = None,
        pii: PiiPolicy | None = None,
    ) -> None:
        self._db = db
        self._plan_analyzer = plan_analyzer
        self._index_catalog = index_catalog
        # Optional: without a rewriter the use case is fully deterministic.
        self._rewriter = rewriter
        # Optional: without a translator only language=sql is accepted.
        self._translator = translator
        self._budget = budget
        self._pii = pii

    async def optimize(self, request: OptimizationRequest) -> OptimizationResult:
        result = OptimizationResult(original_query=request.original_query)

        try:
            if request.language == QueryLanguage.SPRING_DATA:
                # Derived-method-name parsing is phase 4 territory.
                result.error = (
                    "Language 'spring_data' not supported yet; pass the "
                    "generated HQL or native SQL instead."
                )
                return result
            if (
                request.language != QueryLanguage.SQL
                and self._translator is None
            ):
                result.error = (
                    f"Language {request.language.value!r} requires a dialect "
                    "translator and none is configured."
                )
                return result

            if self._budget is not None:
                try:
                    self._budget.register_query(request.connection_url)
                except BudgetExceeded as bx:
                    result.error = str(bx)
                    return result

            # Step 0 — normalize: strip @Query wrappers, Java string
            # concatenation, escapes and ?N positional params. Plain SQL
            # passes through unchanged.
            query_text = extract_query_text(request.original_query)

            schema = await self._db.get_schema(request.connection_url)
            engine = schema.engine

            # Step 0b — HQL/JPQL: Hibernate-specific findings live in the
            # source text (JOIN FETCH disappears in SQL), then translate.
            if request.language in (QueryLanguage.HQL, QueryLanguage.JPQL):
                result.findings.extend(
                    antipattern_rules.analyze_hql(query_text)
                )
                assert self._translator is not None  # guarded above
                llm_schema = (
                    self._pii.redact_schema(schema) if self._pii else schema
                )
                sql = await self._translator.to_sql(
                    query_text, request.language, llm_schema
                )
            else:
                sql = query_text

            sql = sql.strip().rstrip(";")
            result.original_sql = sql
            result.optimized_sql = sql  # default: no rewrite found

            # Step 1 — input guard: single read-only SELECT or bust.
            sql_guard.assert_read_only(sql, engine)

            # Step 2 — context. Schema is already introspected; indexes and
            # the BEFORE plan are independent → fetch concurrently.
            tables = sql_guard.referenced_tables(sql, engine)
            sql_guard.validate_against_schema(sql, schema.table_names, engine)
            indexes, plan_before = await asyncio.gather(
                self._index_catalog.get_indexes(request.connection_url, tables),
                self._plan_analyzer.explain(
                    request.connection_url, sql, request.params
                ),
            )
            result.plan_before = plan_before

            # Step 3 — static anti-pattern rules (deterministic).
            findings = antipattern_rules.analyze(
                sql,
                engine,
                antipattern_rules.RuleContext(
                    schema=schema, indexes=tuple(indexes)
                ),
            )
            if plan_before is not None:
                findings.extend(
                    PerfFinding(
                        rule_id="PLAN_WARNING",
                        severity=FindingSeverity.WARN,
                        message=warning,
                    )
                    for warning in plan_before.warnings
                )
            # extend, not assign — HQL findings may already be present.
            result.findings.extend(findings)
            result.recommended_indexes = [
                f.suggestion
                for f in findings
                if f.rule_id == "MISSING_WHERE_INDEX" and f.suggestion
            ]

            # Step 4 — deterministic AST rewrites (the fast path).
            candidates = ast_rewrites.propose_rewrites(sql, engine, schema)
            winner, plan_after = await self._pick_winner(
                request, schema.table_names, engine, candidates, plan_before
            )

            # Step 5 — LLM fallback, only when the rules found nothing.
            if winner is None and self._rewriter is not None:
                llm_schema = (
                    self._pii.redact_schema(schema) if self._pii else schema
                )
                output = await self._rewriter.rewrite(
                    RewriteContext(
                        sql=sql,
                        schema=llm_schema,
                        indexes=tuple(indexes),
                        findings=tuple(findings),
                        plan=plan_before,
                        goal=request.goal,
                    )
                )
                result.explanation_markdown = output.explanation_markdown
                result.recommended_indexes.extend(
                    i
                    for i in output.recommended_indexes
                    if i not in result.recommended_indexes
                )
                if output.candidate is not None:
                    winner, plan_after = await self._pick_winner(
                        request,
                        schema.table_names,
                        engine,
                        [output.candidate],
                        plan_before,
                    )

            if winner is not None:
                result.optimized_sql = winner.sql
                result.applied_rule = winner.rule_id
                result.equivalence_checked = winner.proven_equivalent
                result.plan_after = plan_after
                if (
                    plan_before is not None
                    and plan_after is not None
                    and plan_before.has_cost
                    and plan_after.has_cost
                ):
                    result.improvement_ratio = (
                        plan_before.total_cost / plan_after.total_cost
                    )
                if not result.explanation_markdown:
                    result.explanation_markdown = winner.description

        except sql_guard.SqlGuardError as exc:
            result.error = f"SQL rejected by guard: {exc}"
        except Exception as exc:  # noqa: BLE001 — surface, don't crash callers
            logger.error("optimize pipeline failed: %s", exc, exc_info=True)
            result.error = str(exc)

        return result

    async def _pick_winner(
        self,
        request: OptimizationRequest,
        known_tables: list[str],
        engine,  # EngineType; untyped to keep the domain import surface small
        candidates: list[RewriteCandidate],
        plan_before: QueryPlan | None,
    ) -> tuple[RewriteCandidate | None, QueryPlan | None]:
        """Verify candidates and select the best one.

        Every candidate must pass the read-only guard and reference only
        known tables. Selection policy:

        - With a costed BEFORE plan: the candidate's plan must be at least
          ``_MIN_IMPROVEMENT`` cheaper. Best ratio wins.
        - Without plans (SQLite, EXPLAIN failure): only *proven* candidates
          are eligible — they are semantics-preserving by construction, so
          shipping them without a measured win is still safe. Unproven
          (LLM/sqlglot) candidates are dropped: no proof, no measurement,
          no rewrite.
        """
        best: RewriteCandidate | None = None
        best_plan: QueryPlan | None = None
        best_ratio = 0.0

        for cand in candidates[: request.max_candidates]:
            try:
                sql_guard.assert_read_only(cand.sql, engine)
                sql_guard.validate_against_schema(cand.sql, known_tables, engine)
            except sql_guard.SqlGuardError as exc:
                logger.info("candidate %s rejected by guard: %s", cand.rule_id, exc)
                continue

            plan_after = await self._plan_analyzer.explain(
                request.connection_url, cand.sql, request.params
            )

            if (
                plan_before is not None
                and plan_before.has_cost
                and plan_after is not None
                and plan_after.has_cost
            ):
                ratio = plan_before.total_cost / plan_after.total_cost
                if ratio >= _MIN_IMPROVEMENT and ratio > best_ratio:
                    best, best_plan, best_ratio = cand, plan_after, ratio
            elif cand.proven_equivalent and best is None:
                best, best_plan = cand, plan_after

        return best, best_plan
