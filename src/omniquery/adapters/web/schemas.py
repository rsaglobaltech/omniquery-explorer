"""Pydantic request/response models for the Web API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, SecretStr


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    connection_url: SecretStr
    max_rows: int = Field(default=500, ge=1, le=10_000)
    # Optional conversation thread. Reusing the same id across calls
    # makes the agent see previous turns when MEMORY_ENABLED=true. Left
    # as None for stateless one-shot questions (the previous default).
    thread_id: str | None = Field(default=None, max_length=128)


class ExploreRequest(BaseModel):
    connection_url: SecretStr
    max_rows: int = Field(default=500, ge=1, le=10_000)


class SchemaRequest(BaseModel):
    connection_url: SecretStr


class AskResponse(BaseModel):
    question: str
    generated_sql: str
    row_count: int
    rows: list[dict[str, Any]]
    report: str
    error: str = ""


class HealthResponse(BaseModel):
    status: str = "ok"
    environment: str
    llm_provider: str
    llm_model: str


class ProfileInfo(BaseModel):
    """Public view of a connection profile: id + dialect, never the URL."""

    id: str
    dialect: str


class ProfilesResponse(BaseModel):
    profiles: list[ProfileInfo]


class ProfileCheckResponse(BaseModel):
    """Result of a backend-side connectivity probe (SELECT 1)."""

    profile_id: str
    ok: bool
    dialect: str = ""
    latency_ms: float | None = None
    error: str | None = None


class EntityMappingModel(BaseModel):
    """ORM mapping facts for one entity (from @Entity/@Table/@Column).

    Sent by the IDE plugin so the HQL translator uses the project's real
    table/column names instead of guessing by naming convention.
    """

    entity: str = Field(min_length=1, max_length=256)
    table: str = Field(min_length=1, max_length=256)
    # property name → column name; only explicitly mapped ones needed.
    properties: dict[str, str] = Field(default_factory=dict)


class OptimizeRequest(BaseModel):
    """Query-optimization request (developer assistant / OmniTune plugin).

    Exactly one of ``profile_id`` or ``connection_url`` must identify the
    target database. IDE clients should always send ``profile_id`` so no
    credentials ever leave the backend (see PROFILES_MAP).
    """

    query: str = Field(min_length=1, max_length=20_000)
    language: str = Field(
        default="sql", pattern="^(sql|hql|jpql|spring_data)$"
    )
    profile_id: str | None = Field(default=None, max_length=128)
    connection_url: SecretStr | None = None
    params: dict[str, Any] | None = None
    goal: str | None = Field(default=None, max_length=500)
    entity_mappings: list[EntityMappingModel] = Field(
        default_factory=list, max_length=100
    )


class FindingModel(BaseModel):
    rule_id: str
    severity: str
    message: str
    suggestion: str = ""


class PlanModel(BaseModel):
    total_cost: float
    estimated_rows: int
    operations: list[str]
    warnings: list[str]


class OptimizeResponse(BaseModel):
    original_sql: str
    optimized_sql: str
    was_rewritten: bool
    applied_rule: str | None = None
    equivalence_checked: bool
    # "none" when the input was native SQL; "llm" when original_sql came
    # from heuristic translation — clients must flag it "review manually".
    translation_source: str = "none"
    improvement_ratio: float | None = None
    findings: list[FindingModel]
    plan_before: PlanModel | None = None
    plan_after: PlanModel | None = None
    recommended_indexes: list[str]
    explanation_markdown: str = ""
