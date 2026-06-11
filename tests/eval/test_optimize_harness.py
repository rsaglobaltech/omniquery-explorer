"""Eval harness for the query optimizer (plan §6.4, "evidencia futura").

Runs the YAML dataset of slow-query shapes through the deterministic
pipeline (no LLM) against a real SQLite fixture and asserts the two
headline metrics:

- ``false_rewrite_rate`` — rewrites proposed where none was expected, or
  unproven rewrites shipped without a measured win. KPI: must be 0.
- ``equivalence_rate`` — of the rewrites proposed, how many carry a
  formal equivalence proof. On SQLite (no plan costs) this must be 1.0
  by construction of the case-B selection policy.

Per-case expectations (expected rule, expected findings) run as
individual parametrized tests so a regression points at the exact case.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from sqlalchemy import text

from omniquery.application.use_cases.optimize_query_use_case import (
    OptimizeQueryUseCase,
)
from omniquery.domain.entities.optimization import (
    OptimizationRequest,
    OptimizationResult,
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

_DATASET = Path(__file__).parent / "datasets" / "optimize_slow_queries.yaml"


@dataclass(frozen=True)
class OptimizeCase:
    id: str
    sql: str
    expect_rewrite: bool
    expected_rule: str | None
    expected_findings: tuple[str, ...]


def _load_cases() -> list[OptimizeCase]:
    raw = yaml.safe_load(_DATASET.read_text())
    return [
        OptimizeCase(
            id=c["id"],
            sql=c["sql"].strip(),
            expect_rewrite=bool(c.get("expect_rewrite", False)),
            expected_rule=c.get("expected_rule"),
            expected_findings=tuple(c.get("expected_findings", [])),
        )
        for c in raw["cases"]
    ]


_CASES = _load_cases()


@pytest.fixture(scope="module")
def fixture_url(tmp_path_factory: pytest.TempPathFactory) -> str:
    db = tmp_path_factory.mktemp("eval_optimize") / "workload.db"
    url = f"sqlite+aiosqlite:///{db}"
    ddl = (Path(__file__).parent / "fixtures" / "optimize_workload.sql").read_text()

    async def _seed() -> None:
        engine = await get_default_pool().get(url)
        async with engine.begin() as conn:
            for statement in ddl.split(";"):
                if statement.strip():
                    await conn.execute(text(statement))

    asyncio.run(_seed())
    return url


@pytest.fixture(scope="module")
def results(fixture_url: str) -> dict[str, OptimizationResult]:
    """Run every case once; individual tests and metrics share the runs."""
    use_case = OptimizeQueryUseCase(
        db=SQLiteAdapter(),
        plan_analyzer=SqlPlanAnalyzerAdapter(),
        index_catalog=SqlIndexCatalogAdapter(),
    )

    async def _run_all() -> dict[str, OptimizationResult]:
        out: dict[str, OptimizationResult] = {}
        for case in _CASES:
            out[case.id] = await use_case.optimize(
                OptimizationRequest(
                    original_query=case.sql,
                    language=QueryLanguage.SQL,
                    connection_url=fixture_url,
                )
            )
        return out

    return asyncio.run(_run_all())


@pytest.mark.parametrize("case", _CASES, ids=[c.id for c in _CASES])
def test_case(case: OptimizeCase, results: dict[str, OptimizationResult]):
    result = results[case.id]
    assert result.error is None, f"pipeline error: {result.error}"
    assert result.was_rewritten == case.expect_rewrite, (
        f"was_rewritten={result.was_rewritten}, "
        f"expected {case.expect_rewrite} (rule={result.applied_rule})"
    )
    if case.expected_rule:
        assert result.applied_rule == case.expected_rule
    finding_ids = {f.rule_id for f in result.findings}
    missing = set(case.expected_findings) - finding_ids
    assert not missing, f"expected findings missing: {missing} (got {finding_ids})"


def test_false_rewrite_rate_is_zero(results: dict[str, OptimizationResult]):
    by_id = {c.id: c for c in _CASES}
    false_rewrites = [
        cid
        for cid, r in results.items()
        if r.was_rewritten and not by_id[cid].expect_rewrite
    ]
    rate = len(false_rewrites) / len(results)
    assert rate == 0.0, f"false rewrites: {false_rewrites}"


def test_equivalence_rate_is_total_without_costs(
    results: dict[str, OptimizationResult],
):
    rewrites = [r for r in results.values() if r.was_rewritten]
    assert rewrites, "dataset must contain at least one rewriteable case"
    proven = [r for r in rewrites if r.equivalence_checked]
    assert len(proven) == len(rewrites), (
        "SQLite has no plan costs: every shipped rewrite must be proven"
    )
