from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from omniquery.domain.entities.database_schema import DatabaseSchema
from omniquery.domain.entities.optimization import (
    IndexInfo,
    PerfFinding,
    QueryPlan,
    RewriteCandidate,
)


@dataclass(frozen=True)
class RewriteContext:
    """Everything the rewriter needs to propose an optimized statement."""

    sql: str
    schema: DatabaseSchema
    indexes: tuple[IndexInfo, ...] = ()
    findings: tuple[PerfFinding, ...] = ()
    plan: QueryPlan | None = None
    goal: str | None = None


@dataclass(frozen=True)
class RewriteOutput:
    """LLM rewriter response: candidate + complementary recommendations."""

    candidate: RewriteCandidate | None
    recommended_indexes: tuple[str, ...] = ()
    explanation_markdown: str = ""
    extra: dict[str, str] = field(default_factory=dict)


class QueryRewriterPort(ABC):
    """
    Outbound port — semantic SQL rewriting (LLM-backed).

    Called only when the deterministic AST transformations produce no
    proven candidate; implementations must return SELECT-only SQL (the
    use case re-guards the output regardless).
    """

    @abstractmethod
    async def rewrite(self, context: RewriteContext) -> RewriteOutput:
        """Propose an optimized, semantically equivalent SELECT."""
