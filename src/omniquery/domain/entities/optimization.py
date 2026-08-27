from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class QueryLanguage(str, Enum):
    """Source language of the query submitted for optimization."""

    SQL = "sql"
    HQL = "hql"
    JPQL = "jpql"
    SPRING_DATA = "spring_data"


class FindingSeverity(str, Enum):
    INFO = "info"
    WARN = "warn"
    CRITICAL = "critical"


class TranslationSource(str, Enum):
    """How ``original_sql`` was obtained from the submitted query."""

    NONE = "none"  # query was already native SQL
    LLM = "llm"  # heuristic LLM translation — not guaranteed faithful


@dataclass(frozen=True)
class EntityMapping:
    """
    ORM mapping facts for one entity, as extracted from its annotations
    (``@Entity``/``@Table``/``@Column``) by the IDE plugin.

    Closes the information gap of heuristic HQL translation: without it
    the translator guesses table/column names by naming convention, which
    breaks on custom ``@Table``/``@Column`` names.

    ``properties`` maps property name → column name; only explicitly
    mapped properties need to be listed (convention covers the rest).
    """

    entity: str
    table: str
    properties: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class OptimizationRequest:
    """
    Value object describing a single optimization request.

    Attributes:
        original_query: The query as written by the developer (may be HQL/JPQL).
        language:       Source language; only SQL is translated-free.
        connection_url: SQLAlchemy async URL of the target database.
        params:         Optional bind-parameter sample values for a realistic EXPLAIN.
        goal:           Optional free-text optimization goal (e.g. "reduce latency").
        max_candidates: Cap on rewrite candidates evaluated via EXPLAIN.
        entity_mappings: ORM mapping facts from the IDE plugin; ground the
                         HQL/JPQL translator on real table/column names.
    """

    original_query: str
    language: QueryLanguage
    connection_url: str
    params: dict[str, Any] | None = None
    goal: str | None = None
    max_candidates: int = 5
    entity_mappings: tuple[EntityMapping, ...] = ()


@dataclass(frozen=True)
class IndexInfo:
    """An existing index as reported by the engine catalogue."""

    table: str
    name: str
    columns: tuple[str, ...]
    unique: bool = False
    index_type: str = ""

    def __str__(self) -> str:
        cols = ", ".join(self.columns)
        uniq = "UNIQUE " if self.unique else ""
        return f"{uniq}INDEX {self.name} ON {self.table} ({cols})"


@dataclass(frozen=True)
class QueryPlan:
    """
    Engine-estimated execution plan in a portable shape.

    ``total_cost`` uses engine-specific planner units (Postgres arbitrary
    units, MySQL query-cost units); comparable only within the same engine
    and connection — which is exactly how the use case compares them.
    """

    total_cost: float
    estimated_rows: int
    operations: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def has_cost(self) -> bool:
        return self.total_cost > 0


@dataclass(frozen=True)
class PerfFinding:
    """One detected performance anti-pattern."""

    rule_id: str
    severity: FindingSeverity
    message: str
    suggestion: str = ""

    def __str__(self) -> str:
        return f"[{self.severity.value.upper()}] {self.rule_id}: {self.message}"


@dataclass(frozen=True)
class RewriteCandidate:
    """
    A rewritten SQL statement proposed by the deterministic engine or the LLM.

    ``proven_equivalent`` is True only when the producing transformation
    carries a formally checked precondition (e.g. IN→EXISTS on a plain IN);
    LLM rewrites are never marked proven.
    """

    sql: str
    rule_id: str
    proven_equivalent: bool
    description: str = ""


@dataclass
class OptimizationResult:
    """
    Entity holding the full output of one optimization run.

    ``optimized_sql`` always carries a value: the winning rewrite, or the
    original SQL when no candidate beat it (callers can compare with
    ``was_rewritten``).
    """

    original_query: str
    original_sql: str = ""
    optimized_sql: str = ""
    findings: list[PerfFinding] = field(default_factory=list)
    plan_before: QueryPlan | None = None
    plan_after: QueryPlan | None = None
    recommended_indexes: list[str] = field(default_factory=list)
    explanation_markdown: str = ""
    equivalence_checked: bool = False
    improvement_ratio: float | None = None
    applied_rule: str | None = None
    # LLM-translated SQL is heuristic: clients must present the result as
    # "review manually" whenever this is not NONE.
    translation_source: TranslationSource = TranslationSource.NONE
    error: str | None = None

    @property
    def was_rewritten(self) -> bool:
        return (
            not self.error
            and bool(self.optimized_sql)
            and self.optimized_sql.strip() != self.original_sql.strip()
        )

    @property
    def succeeded(self) -> bool:
        return self.error is None

    def __str__(self) -> str:
        status = "OK" if self.succeeded else f"ERROR: {self.error}"
        return (
            f"OptimizationResult(rewritten={self.was_rewritten}, "
            f"findings={len(self.findings)}, status={status})"
        )
