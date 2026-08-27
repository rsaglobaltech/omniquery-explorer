"""LlmHqlTranslatorAdapter: prompt assembly and output extraction."""

from __future__ import annotations

import pytest

from omniquery.domain.entities.column import Column
from omniquery.domain.entities.database_schema import DatabaseSchema, EngineType
from omniquery.domain.entities.optimization import EntityMapping, QueryLanguage
from omniquery.domain.entities.table import Table
from omniquery.infrastructure.hql.llm_hql_translator import (
    LlmHqlTranslatorAdapter,
)

_MAPPINGS = (
    EntityMapping(
        entity="Order",
        table="purchase_orders",
        properties=(("customerId", "cust_id"), ("createdAt", "created_ts")),
    ),
)


class _FakeLlm:
    """Captures the prompt; returns a canned fenced answer."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.prompt: str | None = None

    async def chat(self, prompt: str, call_name: str | None = None) -> str:
        self.prompt = prompt
        return self.answer


def _schema() -> DatabaseSchema:
    return DatabaseSchema(
        engine=EngineType.POSTGRESQL,
        tables=[
            Table(
                name="purchase_orders",
                columns=[
                    Column(name="id", sql_type="INT", is_primary_key=True),
                    Column(name="cust_id", sql_type="INT"),
                ],
            )
        ],
    )


@pytest.mark.asyncio
async def test_returns_sql_from_fence():
    llm = _FakeLlm("```sql\nSELECT * FROM purchase_orders;\n```")
    adapter = LlmHqlTranslatorAdapter(llm)
    sql = await adapter.to_sql("FROM Order o", QueryLanguage.HQL, _schema())
    assert sql == "SELECT * FROM purchase_orders"


@pytest.mark.asyncio
async def test_prompt_without_mappings_has_no_mapping_block():
    llm = _FakeLlm("```sql\nSELECT 1\n```")
    adapter = LlmHqlTranslatorAdapter(llm)
    await adapter.to_sql("FROM Order o", QueryLanguage.HQL, _schema())
    assert llm.prompt is not None
    assert "<entity_mappings>" not in llm.prompt
    assert "AUTHORITATIVE" not in llm.prompt


@pytest.mark.asyncio
async def test_prompt_with_mappings_is_authoritative():
    llm = _FakeLlm("```sql\nSELECT 1\n```")
    adapter = LlmHqlTranslatorAdapter(llm)
    await adapter.to_sql(
        "FROM Order o WHERE o.customerId = :cid",
        QueryLanguage.HQL,
        _schema(),
        _MAPPINGS,
    )
    assert llm.prompt is not None
    assert "<entity_mappings>" in llm.prompt
    assert "AUTHORITATIVE" in llm.prompt
    assert "entity Order -> table purchase_orders" in llm.prompt
    assert "property customerId -> column cust_id" in llm.prompt
    assert "property createdAt -> column created_ts" in llm.prompt


@pytest.mark.asyncio
async def test_non_select_output_raises():
    llm = _FakeLlm("```sql\nDROP TABLE purchase_orders\n```")
    adapter = LlmHqlTranslatorAdapter(llm)
    with pytest.raises(ValueError, match="did not produce a SELECT"):
        await adapter.to_sql("FROM Order o", QueryLanguage.HQL, _schema())
