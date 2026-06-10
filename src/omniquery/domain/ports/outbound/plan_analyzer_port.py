from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from omniquery.domain.entities.optimization import QueryPlan


class PlanAnalyzerPort(ABC):
    """
    Outbound port — obtains the engine's estimated execution plan.

    EXPLAIN never executes the statement; it only asks the planner for an
    estimate, so implementations stay read-only by construction.
    """

    @abstractmethod
    async def explain(
        self,
        connection_url: str,
        sql: str,
        params: dict[str, Any] | None = None,
    ) -> QueryPlan | None:
        """
        Return the estimated plan for ``sql``, or None when the engine has
        no portable plan output (or the statement carries unbound
        placeholders the engine cannot plan).
        """
