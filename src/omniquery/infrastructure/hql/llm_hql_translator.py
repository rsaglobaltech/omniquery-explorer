"""LLM-backed HQL/JPQL → native SQL translator (DialectTranslatorPort).

Heuristic by design (phase 2): the model maps entity/property names onto
the introspected schema. The output is never trusted — the optimizer
use case re-runs sql_guard and schema validation on whatever comes back.
Phase 4 replaces this with a Hibernate sidecar for exact translation.
"""

from __future__ import annotations

import logging
import re

from omniquery.domain.entities.database_schema import DatabaseSchema
from omniquery.domain.entities.optimization import QueryLanguage
from omniquery.domain.ports.outbound.dialect_translator_port import (
    DialectTranslatorPort,
)
from omniquery.domain.ports.outbound.llm_port import LlmPort

logger = logging.getLogger(__name__)

_SQL_FENCE = re.compile(r"```(?:sql)?\s*(.+?)```", re.DOTALL | re.IGNORECASE)

_PROMPT_TEMPLATE = """You are a Hibernate ORM expert.
Translate the {language} query below into native {engine} SQL.

Rules:
- Entity and property names map to the tables and columns in the schema
  (entity `Order` → table `orders`/`order`; property `customerId` →
  column `customer_id`; match case-insensitively and snake_case).
- Output a single SELECT statement only. No DML/DDL, no comments.
- Keep named parameters exactly as written (:param).
- HQL `SELECT alias FROM Entity alias` selects the whole row → expand to
  the table's columns or `alias.*`.
- Respond with ONLY the SQL inside a ```sql fence. No explanation.

<schema_definition>
{schema}
</schema_definition>

<{language_lower}_query>
{query}
</{language_lower}_query>"""


class LlmHqlTranslatorAdapter(DialectTranslatorPort):
    """Concrete DialectTranslatorPort over LlmPort.chat."""

    def __init__(self, llm: LlmPort) -> None:
        self._llm = llm

    async def to_sql(
        self,
        query: str,
        language: QueryLanguage,
        schema: DatabaseSchema,
    ) -> str:
        lang = language.value.upper()
        prompt = _PROMPT_TEMPLATE.format(
            language=lang,
            language_lower=language.value,
            engine=schema.engine.value,
            schema=schema.to_ddl_summary(),
            query=query,
        )
        raw = await self._llm.chat(prompt, call_name="hql_translate")
        sql = self._extract_sql(raw)
        if not sql or not sql.lstrip().upper().startswith(("SELECT", "WITH")):
            raise ValueError(
                f"HQL translation did not produce a SELECT: {sql[:120]!r}"
            )
        return sql

    @staticmethod
    def _extract_sql(raw: str) -> str:
        fenced = _SQL_FENCE.search(raw)
        sql = fenced.group(1) if fenced else raw
        return sql.strip().rstrip(";")
