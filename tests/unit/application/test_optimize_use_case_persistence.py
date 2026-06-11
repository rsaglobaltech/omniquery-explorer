"""OptimizeQueryUseCase ↔ PersistenceStore wiring (phase 4, plan step 12)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from omniquery.application.use_cases.optimize_query_use_case import (
    OptimizeQueryUseCase,
)
from omniquery.config import PersistenceSettings
from omniquery.domain.entities.column import Column
from omniquery.domain.entities.database_schema import DatabaseSchema, EngineType
from omniquery.domain.entities.optimization import (
    OptimizationRequest,
    QueryLanguage,
)
from omniquery.domain.entities.table import Table
from omniquery.infrastructure.persistence.session_store import PersistenceStore

_URL = "postgresql+asyncpg://u:p@h/db"


class _FakeDb:
    async def get_schema(self, connection_url: str) -> DatabaseSchema:
        return DatabaseSchema(
            engine=EngineType.POSTGRESQL,
            tables=[
                Table(
                    name="entity",
                    columns=[
                        Column(name="id", sql_type="int", is_primary_key=True),
                        Column(name="pr", sql_type="text"),
                    ],
                )
            ],
        )


class _NoPlanAnalyzer:
    async def explain(self, connection_url, sql, params=None):
        return None


class _NoIndexes:
    async def get_indexes(self, connection_url, tables):
        return []


@pytest.fixture()
def store(tmp_path: Path) -> PersistenceStore:
    return PersistenceStore(
        PersistenceSettings(
            enabled=True,
            database_url=f"sqlite+aiosqlite:///{tmp_path}/persist.db",
        )
    )


def _use_case(store: PersistenceStore | None) -> OptimizeQueryUseCase:
    return OptimizeQueryUseCase(
        db=_FakeDb(),
        plan_analyzer=_NoPlanAnalyzer(),
        index_catalog=_NoIndexes(),
        store=store,
    )


async def _count_rows(database_url: str) -> tuple[int, dict]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as conn:
            count = (
                await conn.execute(text("SELECT COUNT(*) FROM optimizations"))
            ).scalar()
            row = (
                (await conn.execute(text("SELECT * FROM optimizations")))
                .mappings()
                .first()
            )
            return int(count or 0), dict(row) if row else {}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_successful_run_is_persisted(store: PersistenceStore):
    use_case = _use_case(store)
    request = OptimizationRequest(
        original_query=(
            "SELECT * FROM entity b WHERE b.id IN "
            "(SELECT a.id FROM entity a WHERE a.pr = :pr)"
        ),
        language=QueryLanguage.SQL,
        connection_url=_URL,
    )
    result = await use_case.optimize(request)
    assert result.error is None

    count, row = await _count_rows(store._settings.database_url)
    assert count == 1
    assert row["language"] == "sql"
    assert row["db_engine"] == "postgresql"
    assert row["original_sql"].startswith("SELECT *")
    # Proven AST rewrite (self-subquery on PK) wins even without plans.
    assert row["was_rewritten"] == 1
    assert row["findings_count"] >= 1
    assert row["duration_ms"] >= 0
    assert row["error"] == ""
    # The persisted fingerprint is a hash, never the URL itself.
    assert _URL not in str(row)


@pytest.mark.asyncio
async def test_failed_run_is_persisted_with_error(store: PersistenceStore):
    use_case = _use_case(store)
    request = OptimizationRequest(
        original_query="DELETE FROM entity",
        language=QueryLanguage.SQL,
        connection_url=_URL,
    )
    result = await use_case.optimize(request)
    assert result.error

    count, row = await _count_rows(store._settings.database_url)
    assert count == 1
    assert "guard" in row["error"].lower() or row["error"]
    assert row["was_rewritten"] == 0


@pytest.mark.asyncio
async def test_no_store_still_works(tmp_path: Path):
    use_case = _use_case(store=None)
    result = await use_case.optimize(
        OptimizationRequest(
            original_query="SELECT id FROM entity WHERE pr = :pr",
            language=QueryLanguage.SQL,
            connection_url=_URL,
        )
    )
    assert result.error is None


@pytest.mark.asyncio
async def test_store_failure_never_breaks_the_result(store: PersistenceStore):
    async def _boom(**kwargs):
        raise RuntimeError("disk full")

    store.record_optimization = _boom  # type: ignore[method-assign]
    use_case = _use_case(store)
    result = await use_case.optimize(
        OptimizationRequest(
            original_query="SELECT id FROM entity WHERE pr = :pr",
            language=QueryLanguage.SQL,
            connection_url=_URL,
        )
    )
    assert result.error is None
