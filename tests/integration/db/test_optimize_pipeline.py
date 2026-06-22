"""Integration: full OptimizeQueryUseCase over a real SQLite database.

Real EXPLAIN (PlanAnalyzer), real index catalogue, real schema
introspection — no mocks. SQLite exposes no plan costs, so this also
exercises the case-B selection policy: only proven-equivalent AST
rewrites may win.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from omniquery.application.use_cases.optimize_query_use_case import (
    OptimizeQueryUseCase,
)
from omniquery.domain.entities.optimization import (
    OptimizationRequest,
    QueryLanguage,
)
from omniquery.infrastructure.db.engine_pool import get_default_pool
from omniquery.infrastructure.db.index_catalog_adapter import (
    SqlIndexCatalogAdapter,
)
from omniquery.infrastructure.db.plan_analyzer_adapter import (
    SqlPlanAnalyzerAdapter,
)
from omniquery.infrastructure.db.sqlite_adapter import SQLiteAdapter


@pytest.fixture()
async def sqlite_url(tmp_path: Path) -> str:
    db = tmp_path / "optimize.db"
    url = f"sqlite+aiosqlite:///{db}"
    engine = await get_default_pool().get(url)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE entity ("
                " id INTEGER PRIMARY KEY,"
                " pr TEXT,"
                " created_at TEXT"
                ")"
            )
        )
        await conn.execute(
            text("CREATE INDEX idx_entity_pr ON entity (pr)")
        )
        await conn.execute(
            text(
                "INSERT INTO entity (pr, created_at) "
                "VALUES ('a', '2026-01-01'), ('b', '2026-01-02')"
            )
        )
    return url


def _use_case(url: str) -> OptimizeQueryUseCase:
    return OptimizeQueryUseCase(
        db=SQLiteAdapter(),
        plan_analyzer=SqlPlanAnalyzerAdapter(),
        index_catalog=SqlIndexCatalogAdapter(),
    )


@pytest.mark.asyncio
async def test_redundant_self_subquery_collapses(sqlite_url: str):
    """The §6.1 canonical example, end to end against a real engine."""
    result = await _use_case(sqlite_url).optimize(
        OptimizationRequest(
            original_query=(
                "SELECT * FROM entity b WHERE b.id IN "
                "(SELECT a.id FROM entity a WHERE a.pr = :pr)"
            ),
            language=QueryLanguage.SQL,
            connection_url=sqlite_url,
        )
    )
    assert result.error is None
    assert result.was_rewritten
    assert result.applied_rule == "REDUNDANT_SELF_SUBQUERY"
    assert result.equivalence_checked  # proven, required without costs
    assert "IN (" not in result.optimized_sql.upper().replace("IN(", "IN (")


@pytest.mark.asyncio
async def test_real_index_catalogue_feeds_findings(sqlite_url: str):
    """Filter on an unindexed column → MISSING_WHERE_INDEX from real PRAGMA data."""
    result = await _use_case(sqlite_url).optimize(
        OptimizationRequest(
            original_query="SELECT id FROM entity WHERE created_at > :since",
            language=QueryLanguage.SQL,
            connection_url=sqlite_url,
        )
    )
    assert result.error is None
    rule_ids = {f.rule_id for f in result.findings}
    assert "MISSING_WHERE_INDEX" in rule_ids
    assert result.recommended_indexes  # DDL text, never executed


@pytest.mark.asyncio
async def test_indexed_filter_raises_no_missing_index(sqlite_url: str):
    result = await _use_case(sqlite_url).optimize(
        OptimizationRequest(
            original_query="SELECT id FROM entity WHERE pr = :pr",
            language=QueryLanguage.SQL,
            connection_url=sqlite_url,
        )
    )
    assert result.error is None
    assert "MISSING_WHERE_INDEX" not in {f.rule_id for f in result.findings}


@pytest.mark.asyncio
async def test_dml_is_rejected_by_guard(sqlite_url: str):
    result = await _use_case(sqlite_url).optimize(
        OptimizationRequest(
            original_query="UPDATE entity SET pr = 'x'",
            language=QueryLanguage.SQL,
            connection_url=sqlite_url,
        )
    )
    assert result.error is not None
    assert "guard" in result.error.lower()


@pytest.mark.asyncio
async def test_stream_emits_phases_incrementally(sqlite_url: str):
    """The LangGraph stream yields findings before the rewrite, and the
    final streamed result matches the one-shot optimize()."""
    req = OptimizationRequest(
        original_query=(
            "SELECT * FROM entity b WHERE b.id IN "
            "(SELECT a.id FROM entity a WHERE a.pr = :pr)"
        ),
        language=QueryLanguage.SQL,
        connection_url=sqlite_url,
    )
    events: list[str] = []
    final = None
    async for event, result in _use_case(sqlite_url).optimize_stream(req):
        events.append(event)
        final = result

    assert events == [
        "translated",
        "plan_before",
        "findings",
        "optimized",
        "plans",
        "done",
    ]
    assert final is not None
    assert final.applied_rule == "REDUNDANT_SELF_SUBQUERY"
    assert final.was_rewritten
    # findings reach the client before the (slower) rewrite/EXPLAIN result.
    assert events.index("findings") < events.index("optimized")


@pytest.mark.asyncio
async def test_stream_ends_with_error_event_on_dml(sqlite_url: str):
    events: list[str] = []
    final = None
    async for event, result in _use_case(sqlite_url).optimize_stream(
        OptimizationRequest(
            original_query="UPDATE entity SET pr = 'x'",
            language=QueryLanguage.SQL,
            connection_url=sqlite_url,
        )
    ):
        events.append(event)
        final = result

    assert events == ["error"]
    assert final is not None and "guard" in (final.error or "").lower()
