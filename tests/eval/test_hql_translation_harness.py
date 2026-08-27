"""Eval harness for HQL/JPQL → SQL translation accuracy.

Answers "is the heuristic LLM translation good enough to skip the
Hibernate sidecar?" with a number instead of anecdotes. Each dataset case
is translated by the real configured LLM (honouring the dedicated
LLM_TRANSLATE_PROVIDER/MODEL override) and scored with structural checks
targeting the known corruption modes: wrong/invented tables, camelCase
properties left untranslated, ``=`` mutated into ``LIKE LOWER``, dropped
named parameters, ignored authoritative entity mappings.

Requires a live model, so the whole module is skipped unless
``OMNIQUERY_EVAL_LLM=1``. Tune the pass bar with
``EVAL_TRANSLATION_MIN_ACCURACY`` (default 0.9). Typical runs:

    OMNIQUERY_EVAL_LLM=1 pytest tests/eval/test_hql_translation_harness.py -s
    OMNIQUERY_EVAL_LLM=1 LLM_TRANSLATE_PROVIDER=openai \
        LLM_TRANSLATE_MODEL=gpt-4o pytest tests/eval/... -s
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import sqlglot
import yaml
from sqlalchemy import text

from omniquery.config import get_settings
from omniquery.domain.entities.database_schema import DatabaseSchema
from omniquery.domain.entities.optimization import EntityMapping, QueryLanguage
from omniquery.infrastructure.db.engine_pool import get_default_pool
from omniquery.infrastructure.db.sqlite_adapter import SQLiteAdapter
from omniquery.infrastructure.hql.llm_hql_translator import (
    LlmHqlTranslatorAdapter,
)
from omniquery.infrastructure.llm.llm_factory import resolve_llm_adapter

pytestmark = pytest.mark.skipif(
    os.environ.get("OMNIQUERY_EVAL_LLM") != "1",
    reason="translation eval needs a live LLM; set OMNIQUERY_EVAL_LLM=1",
)

_DATASET = Path(__file__).parent / "datasets" / "hql_translation.yaml"
_MIN_ACCURACY = float(os.environ.get("EVAL_TRANSLATION_MIN_ACCURACY", "0.9"))
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class TranslationCase:
    id: str
    language: QueryLanguage
    query: str
    tables: frozenset[str]
    must_contain: tuple[str, ...]
    must_not_contain: tuple[str, ...]
    mappings: tuple[EntityMapping, ...] = ()


@dataclass
class CaseOutcome:
    case_id: str
    sql: str
    failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures


def _load_cases() -> list[TranslationCase]:
    raw = yaml.safe_load(_DATASET.read_text())
    cases = []
    for c in raw["cases"]:
        cases.append(
            TranslationCase(
                id=c["id"],
                language=QueryLanguage(c["language"]),
                query=c["query"].strip(),
                tables=frozenset(c["tables"]),
                must_contain=tuple(c.get("must_contain", [])),
                must_not_contain=tuple(c.get("must_not_contain", [])),
                mappings=tuple(
                    EntityMapping(
                        entity=m["entity"],
                        table=m["table"],
                        properties=tuple(m.get("properties", {}).items()),
                    )
                    for m in c.get("mappings", [])
                ),
            )
        )
    return cases


def _norm(sql: str) -> str:
    return _WS.sub(" ", sql).strip().lower()


def _referenced_tables(sql: str) -> frozenset[str]:
    expr = sqlglot.parse_one(sql, read="sqlite")
    return frozenset(
        t.name.lower() for t in expr.find_all(sqlglot.exp.Table)
    )


def _score(case: TranslationCase, sql: str) -> CaseOutcome:
    outcome = CaseOutcome(case_id=case.id, sql=sql)
    norm = _norm(sql)
    try:
        tables = _referenced_tables(sql)
    except sqlglot.errors.ParseError as exc:
        outcome.failures.append(f"unparseable SQL: {exc}")
        return outcome
    if tables != case.tables:
        outcome.failures.append(
            f"tables {sorted(tables)} != expected {sorted(case.tables)}"
        )
    for needle in case.must_contain:
        if needle.lower() not in norm:
            outcome.failures.append(f"missing {needle!r}")
    for needle in case.must_not_contain:
        if needle.lower() in norm:
            outcome.failures.append(f"forbidden {needle!r} present")
    return outcome


@pytest.fixture(scope="module")
def schema() -> DatabaseSchema:
    """Introspected schema of the seeded optimize_workload fixture."""
    import tempfile

    ddl = (
        Path(__file__).parent / "fixtures" / "optimize_workload.sql"
    ).read_text()
    db = Path(tempfile.mkdtemp(prefix="eval_hql_")) / "workload.db"
    url = f"sqlite+aiosqlite:///{db}"

    async def _seed_and_introspect() -> DatabaseSchema:
        engine = await get_default_pool().get(url)
        async with engine.begin() as conn:
            for statement in ddl.split(";"):
                if statement.strip():
                    await conn.execute(text(statement))
        return await SQLiteAdapter().get_schema(url)

    return asyncio.run(_seed_and_introspect())


@pytest.fixture(scope="module")
def outcomes(schema: DatabaseSchema) -> list[CaseOutcome]:
    settings = get_settings()
    llm = resolve_llm_adapter(
        settings.llm.for_translation() or settings.llm
    )
    translator = LlmHqlTranslatorAdapter(llm)
    cases = _load_cases()

    async def _run_all() -> list[CaseOutcome]:
        out: list[CaseOutcome] = []
        for case in cases:
            try:
                sql = await translator.to_sql(
                    case.query, case.language, schema, case.mappings
                )
            except Exception as exc:  # noqa: BLE001 — a crash is a failed case
                failed = CaseOutcome(case_id=case.id, sql="")
                failed.failures.append(f"translator raised: {exc}")
                out.append(failed)
                continue
            out.append(_score(case, sql))
        return out

    return asyncio.run(_run_all())


def test_translation_accuracy(outcomes: list[CaseOutcome]) -> None:
    passed = [o for o in outcomes if o.passed]
    accuracy = len(passed) / len(outcomes)
    report = "\n".join(
        f"  [{'PASS' if o.passed else 'FAIL'}] {o.case_id}"
        + (f" — {'; '.join(o.failures)}\n    sql: {o.sql}" if o.failures else "")
        for o in outcomes
    )
    print(f"\ntranslation_accuracy = {accuracy:.2f}\n{report}")
    assert accuracy >= _MIN_ACCURACY, (
        f"translation_accuracy {accuracy:.2f} < {_MIN_ACCURACY}\n{report}"
    )
