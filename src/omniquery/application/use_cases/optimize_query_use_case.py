from __future__ import annotations

import logging
import time
from collections.abc import AsyncGenerator

from omniquery.application.agents.optimize_session_graph import (
    OptimizeSessionGraph,
)
from omniquery.domain.entities.optimization import (
    OptimizationRequest,
    OptimizationResult,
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
from omniquery.domain.ports.outbound.query_rewriter_port import QueryRewriterPort
from omniquery.infrastructure.cache.optimize_cache import OptimizeResultCache
from omniquery.infrastructure.governance.cost_guard import BudgetTracker
from omniquery.infrastructure.governance.pii_policy import PiiPolicy
from omniquery.infrastructure.observability.tracing import span
from omniquery.infrastructure.persistence.session_store import PersistenceStore

logger = logging.getLogger(__name__)

# Order in which a finished result is replayed as stream events — must
# match the events the graph emits live, so a cache hit looks identical
# to a fresh run to the SSE consumer.
_REPLAY_EVENTS: tuple[str, ...] = (
    "translated",
    "plan_before",
    "findings",
    "optimized",
    "plans",
    "done",
)


class OptimizeQueryUseCase(QueryOptimizerUseCase):
    """
    Query-optimization orchestration (phase 1: SQL; HQL/JPQL/Spring-Data
    translated upstream).

    The pipeline itself lives in :class:`OptimizeSessionGraph` (a LangGraph
    StateGraph) so it can be driven either to completion (:meth:`optimize`)
    or as an incremental stream (:meth:`optimize_stream`). This class keeps
    the cross-cutting wrappers the graph should stay agnostic of: the
    exact-match result cache and best-effort persistence. The user's query
    is NEVER executed — only EXPLAINed.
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
        store: PersistenceStore | None = None,
        cache: OptimizeResultCache | None = None,
    ) -> None:
        self._graph = OptimizeSessionGraph(
            db=db,
            plan_analyzer=plan_analyzer,
            index_catalog=index_catalog,
            rewriter=rewriter,
            translator=translator,
            budget=budget,
            pii=pii,
        )
        # Optional: results are persisted when a store is wired in.
        self._store = store
        # Optional: exact-match result cache (short TTL, plans go stale).
        self._cache = cache

    async def optimize(self, request: OptimizationRequest) -> OptimizationResult:
        cached = self._cache_get(request)
        if cached is not None:
            return cached

        started = time.perf_counter()
        with span("usecase.optimize", language=request.language.value):
            result, engine_name = await self._graph.run(request)
        await self._persist(request, result, engine_name, started)
        self._cache_put(request, result)
        return result

    async def optimize_stream(
        self, request: OptimizationRequest
    ) -> AsyncGenerator[tuple[str, OptimizationResult], None]:
        """Drive the graph as a stream, yielding ``(event, result)`` tuples.

        A cache hit is replayed through the same event sequence so the SSE
        client cannot tell a cached response from a fresh one. The result is
        persisted once the stream finishes (best-effort, never on a cache
        hit — that record already exists).
        """
        cached = self._cache_get(request)
        if cached is not None:
            for event in _REPLAY_EVENTS:
                yield event, cached
            return

        started = time.perf_counter()
        result: OptimizationResult | None = None
        with span("usecase.optimize", language=request.language.value):
            async for event, res in self._graph.astream(request):
                result = res
                yield event, res

        if result is not None:
            # engine_name is only needed for the audit row; re-deriving it
            # from the connection scheme keeps persistence off the hot path.
            engine_name = request.connection_url.partition("://")[0].partition(
                "+"
            )[0]
            await self._persist(request, result, engine_name, started)
            if result.error is None:
                self._cache_put(request, result)

    # ---- cross-cutting wrappers -----------------------------------------

    def _cache_get(
        self, request: OptimizationRequest
    ) -> OptimizationResult | None:
        if self._cache is None:
            return None
        cached = self._cache.get(
            request.original_query,
            request.language.value,
            request.connection_url,
            request.entity_mappings,
        )
        if cached is not None:
            logger.info("optimize cache HIT")
        return cached

    def _cache_put(
        self, request: OptimizationRequest, result: OptimizationResult
    ) -> None:
        if self._cache is None:
            return
        self._cache.put(
            request.original_query,
            request.language.value,
            request.connection_url,
            result,
            request.entity_mappings,
        )

    async def _persist(
        self,
        request: OptimizationRequest,
        result: OptimizationResult,
        engine_name: str,
        started: float,
    ) -> None:
        """Best-effort audit trail: a storage failure never breaks the result."""
        if self._store is None:
            return
        try:
            await self._store.record_optimization(
                connection_url=request.connection_url,
                db_engine=engine_name,
                language=request.language.value,
                original_sql=result.original_sql or request.original_query,
                optimized_sql=result.optimized_sql,
                was_rewritten=result.was_rewritten,
                applied_rule=result.applied_rule or "",
                equivalence_checked=result.equivalence_checked,
                improvement_ratio=result.improvement_ratio,
                findings_count=len(result.findings),
                error=result.error or "",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
        except Exception:  # noqa: BLE001
            logger.exception("failed to persist optimization record")
