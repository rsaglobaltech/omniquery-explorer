from __future__ import annotations

from abc import ABC, abstractmethod

from omniquery.domain.entities.optimization import (
    OptimizationRequest,
    OptimizationResult,
)


class QueryOptimizerUseCase(ABC):
    """
    Inbound port — entry point for the query-optimization feature.

    Driving adapters (CLI, Web API, IDE plugin backend) receive a concrete
    implementation via dependency injection and call optimize(); they never
    touch domain entities or infrastructure adapters directly.
    """

    @abstractmethod
    async def optimize(self, request: OptimizationRequest) -> OptimizationResult:
        """
        Analyse and rewrite a developer-supplied query.

        Steps (implemented in application/use_cases/optimize_query_use_case.py):
            1. Guard the input SQL (read-only, single SELECT).
            2. Gather context: schema, indexes, EXPLAIN plan.
            3. Run static anti-pattern rules.
            4. Propose deterministic AST rewrites; fall back to the LLM.
            5. Verify candidates (guard + schema + EXPLAIN) and pick the winner.

        Returns:
            OptimizationResult with optimized_sql always populated (the
            original SQL when nothing beat it), or error set on failure.
        """
