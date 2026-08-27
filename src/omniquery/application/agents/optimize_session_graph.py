"""LangGraph StateGraph orchestrating the query-optimization pipeline.

This is the streaming counterpart of :class:`EdaSessionGraph`. The
optimization pipeline (§5/§6.3 of ``docs/QUERY_ADVISOR_PLAN.md``) used to
live as one monolithic method on ``OptimizeQueryUseCase``; splitting it
into graph nodes lets ``/optimize/stream`` emit findings and the rewrite
**as each phase finishes** instead of all at once after the whole pipeline
completes.

Two drivers over the same graph:

- :meth:`run` — ``ainvoke`` to completion, returns the final result (the
  classic ``/optimize`` and CLI path; behaviour-identical to before).
- :meth:`astream` — yields ``(event, result)`` tuples as nodes finish, so
  the SSE adapter can flush partial output progressively.

The shared mutable ``OptimizationResult`` is threaded through the state and
mutated in place by every node, so each streamed delta carries the
result-so-far. The developer's query is NEVER executed — only EXPLAINed.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncGenerator
from typing import Any, NotRequired

from langgraph.graph import END, StateGraph
from typing_extensions import TypedDict

from omniquery.domain.entities.optimization import (
    FindingSeverity,
    OptimizationRequest,
    OptimizationResult,
    PerfFinding,
    QueryLanguage,
    QueryPlan,
    RewriteCandidate,
    TranslationSource,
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
from omniquery.infrastructure.governance.cost_guard import (
    BudgetExceeded,
    BudgetTracker,
)
from omniquery.infrastructure.governance.pii_policy import PiiPolicy
from omniquery.infrastructure.observability.tracing import span
from omniquery.infrastructure.optimization import (
    antipattern_rules,
    ast_rewrites,
    param_inference,
    spring_data_parser,
)
from omniquery.infrastructure.optimization.query_extractor import (
    extract_query_text,
)

logger = logging.getLogger(__name__)

# A candidate must beat the original plan by at least this factor to win —
# planner estimates jitter, so a hair-thin "improvement" is noise.
_MIN_IMPROVEMENT = 1.05

_INDEX_KEY = re.compile(r"create\s+(unique\s+)?index.*", re.IGNORECASE | re.DOTALL)


def _index_key(recommendation: str) -> str:
    """Normalised identity of an index recommendation.

    Static rules phrase theirs as prose ("Add via your migration tool:
    CREATE INDEX ...;") while the LLM returns bare DDL, so a plain string
    comparison let the same index appear twice in the output.
    """
    match = _INDEX_KEY.search(recommendation)
    ddl = match.group(0) if match else recommendation
    return " ".join(ddl.split()).rstrip(";").lower()

# Which SSE events each node emits once it finishes. ``finalize`` carries
# the whole tail of the response so the IDE can paint the rewrite, plans
# and explanation together once the SQL is settled.
_NODE_EVENTS: dict[str, tuple[str, ...]] = {
    "translate": ("translated",),
    "context": ("plan_before",),
    "static_analyze": ("findings",),
    "finalize": ("optimized", "plans", "done"),
}


class OptimizeSessionState(TypedDict):
    """Channel state threaded through the optimization graph."""

    request: OptimizationRequest
    # The single result object every node mutates in place; each streamed
    # delta re-publishes this reference so consumers see the latest fields.
    result: OptimizationResult
    engine_name: str
    error: NotRequired[str]
    # Working values produced as the pipeline advances.
    query_text: NotRequired[str]
    sql: NotRequired[str]
    schema: NotRequired[Any]
    engine: NotRequired[Any]
    indexes: NotRequired[tuple[Any, ...]]
    # Caller params augmented with inferred sample values for unbound
    # placeholders — shared by the BEFORE and every AFTER EXPLAIN so the
    # cost comparison is apples-to-apples.
    params: NotRequired[dict[str, Any] | None]
    plan_before: NotRequired[QueryPlan | None]
    winner: NotRequired[RewriteCandidate | None]
    plan_after: NotRequired[QueryPlan | None]


class OptimizeSessionGraph:
    """StateGraph orchestrating normalize → translate → context → analyze →
    rewrite → finalize, drivable to completion or as an incremental stream.

    One instance per request (the container builds it per ``optimize_use_case``
    call), so the per-run ``engine_name`` is read back from the final state,
    never cached across requests.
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
        self._rewriter = rewriter
        self._translator = translator
        self._budget = budget
        self._pii = pii
        self._app = self._build()

    # ---- drivers ---------------------------------------------------------

    async def run(
        self, request: OptimizationRequest
    ) -> tuple[OptimizationResult, str]:
        """Drive the graph to completion (the non-streaming path)."""
        final: OptimizeSessionState = await self._app.ainvoke(
            self._initial(request)
        )
        return final["result"], final.get("engine_name", "")

    async def astream(
        self, request: OptimizationRequest
    ) -> AsyncGenerator[tuple[str, OptimizationResult], None]:
        """Yield ``(event, result)`` as each node finishes.

        ``event`` is one of ``translated``, ``plan_before``, ``findings``,
        ``optimized``, ``plans``, ``done`` or ``error``. A node that sets
        ``error`` ends the stream with a single ``error`` event.
        """
        async for update in self._app.astream(
            self._initial(request), stream_mode="updates"
        ):
            for node_name, delta in update.items():
                if not delta:
                    continue
                result = delta.get("result")
                if delta.get("error"):
                    yield "error", result
                    return
                for event in _NODE_EVENTS.get(node_name, ()):
                    yield event, result

    @staticmethod
    def _initial(request: OptimizationRequest) -> OptimizeSessionState:
        return {
            "request": request,
            "result": OptimizationResult(original_query=request.original_query),
            "engine_name": "",
        }

    # ---- graph wiring ----------------------------------------------------

    def _build(self):
        sg: StateGraph = StateGraph(OptimizeSessionState)
        sg.add_node("normalize", self._wrap("normalize", self._node_normalize))
        sg.add_node(
            "fetch_schema", self._wrap("fetch_schema", self._node_fetch_schema)
        )
        sg.add_node("translate", self._wrap("translate", self._node_translate))
        sg.add_node("context", self._wrap("context", self._node_context))
        sg.add_node(
            "static_analyze",
            self._wrap("static_analyze", self._node_static_analyze),
        )
        sg.add_node(
            "rewrite_det", self._wrap("rewrite_det", self._node_rewrite_det)
        )
        sg.add_node(
            "rewrite_llm", self._wrap("rewrite_llm", self._node_rewrite_llm)
        )
        sg.add_node("finalize", self._wrap("finalize", self._node_finalize))

        sg.set_entry_point("normalize")
        sg.add_edge("normalize", "fetch_schema")
        sg.add_edge("fetch_schema", "translate")
        sg.add_edge("translate", "context")
        sg.add_edge("context", "static_analyze")
        sg.add_edge("static_analyze", "rewrite_det")
        # Only reach for the LLM when the deterministic rules found nothing.
        sg.add_conditional_edges(
            "rewrite_det",
            self._route_after_rewrite_det,
            {"rewrite_llm": "rewrite_llm", "finalize": "finalize"},
        )
        sg.add_edge("rewrite_llm", "finalize")
        sg.add_edge("finalize", END)
        return sg.compile()

    def _route_after_rewrite_det(self, state: OptimizeSessionState) -> str:
        if state.get("error"):
            return "finalize"
        if state.get("winner") is None and self._rewriter is not None:
            return "rewrite_llm"
        return "finalize"

    def _wrap(self, name: str, node_fn):
        """Run a node, short-circuiting on a prior error and mapping guard
        failures to the exact legacy message so callers/tests are stable."""

        async def _wrapped(
            state: OptimizeSessionState,
        ) -> dict[str, Any]:
            if state.get("error"):
                return {}
            with span(f"optimize.{name}"):
                try:
                    return await node_fn(state)
                except sql_guard.SqlGuardError as exc:
                    state["result"].error = f"SQL rejected by guard: {exc}"
                    return {"error": str(exc), "result": state["result"]}
                except Exception as exc:  # noqa: BLE001 — surface, don't crash
                    logger.error(
                        "optimize node %s failed: %s", name, exc, exc_info=True
                    )
                    state["result"].error = str(exc)
                    return {"error": str(exc), "result": state["result"]}

        return _wrapped

    # ---- nodes -----------------------------------------------------------

    async def _node_normalize(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        request = state["request"]
        result = state["result"]

        if request.language == QueryLanguage.SPRING_DATA:
            # Derived method name → HQL, then the normal HQL path.
            try:
                request = OptimizationRequest(
                    original_query=spring_data_parser.to_hql(
                        request.original_query
                    ),
                    language=QueryLanguage.JPQL,
                    connection_url=request.connection_url,
                    params=request.params,
                    goal=request.goal,
                    max_candidates=request.max_candidates,
                    entity_mappings=request.entity_mappings,
                )
            except spring_data_parser.SpringDataParseError as exc:
                result.error = f"spring_data: {exc}"
                return {"error": result.error, "result": result}

        if request.language != QueryLanguage.SQL and self._translator is None:
            result.error = (
                f"Language {request.language.value!r} requires a dialect "
                "translator and none is configured."
            )
            return {"error": result.error, "result": result}

        if self._budget is not None:
            try:
                self._budget.register_query(request.connection_url)
            except BudgetExceeded as bx:
                result.error = str(bx)
                return {"error": result.error, "result": result}

        # Strip @Query wrappers, Java string concatenation, escapes and ?N
        # positional params. Plain SQL passes through unchanged.
        query_text = extract_query_text(request.original_query)
        return {"request": request, "query_text": query_text, "result": result}

    async def _node_fetch_schema(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        request = state["request"]
        schema = await self._db.get_schema(request.connection_url)
        engine = schema.engine
        engine_name = getattr(engine, "value", str(engine))
        return {"schema": schema, "engine": engine, "engine_name": engine_name}

    async def _node_translate(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        request = state["request"]
        result = state["result"]
        schema = state["schema"]
        engine = state["engine"]
        query_text = state["query_text"]

        # HQL/JPQL: Hibernate-specific findings live in the source text
        # (JOIN FETCH disappears in SQL), then translate.
        if request.language in (QueryLanguage.HQL, QueryLanguage.JPQL):
            result.findings.extend(antipattern_rules.analyze_hql(query_text))
            assert self._translator is not None  # guarded in normalize
            llm_schema = (
                self._pii.redact_schema(schema) if self._pii else schema
            )
            with span("optimize.translate", language=request.language.value):
                sql = await self._translator.to_sql(
                    query_text,
                    request.language,
                    llm_schema,
                    request.entity_mappings,
                )
            result.translation_source = TranslationSource.LLM
        else:
            sql = query_text

        sql = sql.strip().rstrip(";")
        result.original_sql = sql
        result.optimized_sql = sql  # default: no rewrite found

        # Input guard: single read-only SELECT or bust.
        sql_guard.assert_read_only(sql, engine)
        return {"sql": sql, "result": result}

    async def _node_context(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        request = state["request"]
        result = state["result"]
        schema = state["schema"]
        engine = state["engine"]
        sql = state["sql"]

        # Bind sample values to any unbound placeholders so EXPLAIN plans on
        # real selectivity instead of the "matches nothing" NULL path.
        params = param_inference.infer_params(
            sql, engine, schema, request.params
        )

        # Indexes and the BEFORE plan are independent → fetch concurrently.
        tables = sql_guard.referenced_tables(sql, engine)
        sql_guard.validate_against_schema(sql, schema.table_names, engine)
        with span(
            "optimize.explain_before",
            engine=state["engine_name"],
            tables=len(tables),
        ):
            indexes, plan_before = await asyncio.gather(
                self._index_catalog.get_indexes(request.connection_url, tables),
                self._plan_analyzer.explain(
                    request.connection_url, sql, params
                ),
            )
        result.plan_before = plan_before
        return {
            "indexes": tuple(indexes),
            "params": params,
            "plan_before": plan_before,
            "result": result,
        }

    async def _node_static_analyze(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        result = state["result"]
        schema = state["schema"]
        engine = state["engine"]
        sql = state["sql"]
        indexes = state["indexes"]
        plan_before = state.get("plan_before")

        findings = antipattern_rules.analyze(
            sql,
            engine,
            antipattern_rules.RuleContext(schema=schema, indexes=indexes),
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
        return {"result": result}

    async def _node_rewrite_det(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        request = state["request"]
        schema = state["schema"]
        engine = state["engine"]
        sql = state["sql"]
        plan_before = state.get("plan_before")

        with span("optimize.rewrite_det"):
            candidates = ast_rewrites.propose_rewrites(sql, engine, schema)
            winner, plan_after = await self._pick_winner(
                request,
                schema.table_names,
                engine,
                candidates,
                plan_before,
                state.get("params"),
            )
        return {"winner": winner, "plan_after": plan_after}

    async def _node_rewrite_llm(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        request = state["request"]
        result = state["result"]
        schema = state["schema"]
        engine = state["engine"]
        sql = state["sql"]
        indexes = state["indexes"]
        plan_before = state.get("plan_before")

        assert self._rewriter is not None  # routed here only when present
        llm_schema = self._pii.redact_schema(schema) if self._pii else schema
        winner = state.get("winner")
        plan_after = state.get("plan_after")
        with span("optimize.rewrite_llm"):
            output = await self._rewriter.rewrite(
                RewriteContext(
                    sql=sql,
                    schema=llm_schema,
                    indexes=indexes,
                    findings=tuple(result.findings),
                    plan=plan_before,
                    goal=request.goal,
                )
            )
            result.explanation_markdown = output.explanation_markdown
            seen = {_index_key(i) for i in result.recommended_indexes}
            for suggestion in output.recommended_indexes:
                key = _index_key(suggestion)
                if key in seen:
                    continue
                seen.add(key)
                result.recommended_indexes.append(suggestion)
            if output.candidate is not None:
                winner, plan_after = await self._pick_winner(
                    request,
                    schema.table_names,
                    engine,
                    [output.candidate],
                    plan_before,
                    state.get("params"),
                )
        return {"winner": winner, "plan_after": plan_after, "result": result}

    async def _node_finalize(
        self, state: OptimizeSessionState
    ) -> dict[str, Any]:
        result = state["result"]
        winner = state.get("winner")
        plan_before = state.get("plan_before")
        plan_after = state.get("plan_after")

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
        return {"result": result}

    # ---- candidate selection (ported verbatim from the use case) ---------

    async def _pick_winner(
        self,
        request: OptimizationRequest,
        known_tables: list[str],
        engine,  # EngineType; untyped to keep the domain import surface small
        candidates: list[RewriteCandidate],
        plan_before: QueryPlan | None,
        params: dict[str, Any] | None = None,
    ) -> tuple[RewriteCandidate | None, QueryPlan | None]:
        """Verify candidates and select the best one.

        - With a costed BEFORE plan: the candidate's plan must be at least
          ``_MIN_IMPROVEMENT`` cheaper. Best ratio wins.
        - Without plans (SQLite, EXPLAIN failure): only *proven* candidates
          are eligible — semantics-preserving by construction, so shipping
          them without a measured win is still safe. Unproven candidates
          are dropped: no proof, no measurement, no rewrite.
        """
        best: RewriteCandidate | None = None
        best_plan: QueryPlan | None = None
        best_ratio = 0.0

        for cand in candidates[: request.max_candidates]:
            try:
                sql_guard.assert_read_only(cand.sql, engine)
                sql_guard.validate_against_schema(cand.sql, known_tables, engine)
            except sql_guard.SqlGuardError as exc:
                logger.info(
                    "candidate %s rejected by guard: %s", cand.rule_id, exc
                )
                continue

            with span("optimize.explain_after", rule=cand.rule_id):
                plan_after = await self._plan_analyzer.explain(
                    request.connection_url, cand.sql, params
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
