"""LLM-backed HQL/JPQL → native SQL translator (DialectTranslatorPort).

Heuristic by design (phase 2): the model maps entity/property names onto
the introspected schema. When the caller supplies entity mappings
(extracted from ``@Table``/``@Column`` annotations by the IDE plugin)
those are authoritative and remove most of the guesswork. The output is
never trusted — the optimizer use case re-runs sql_guard and schema
validation on whatever comes back.
"""

from __future__ import annotations

import logging
import re

from omniquery.domain.entities.database_schema import DatabaseSchema
from omniquery.domain.entities.optimization import EntityMapping, QueryLanguage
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
  column `customer_id`; match case-insensitively and snake_case).{mapping_rule}
- Output a single SELECT statement only. No DML/DDL, no comments.
- Keep named parameters exactly as written (:param).
- HQL `SELECT alias FROM Entity alias` selects the whole row → expand to
  the table's columns or `alias.*`.
- Respond with ONLY the SQL inside a ```sql fence. No explanation.

<schema_definition>
{schema}
</schema_definition>
{mappings_block}
<{language_lower}_query>
{query}
</{language_lower}_query>"""

_MAPPING_RULE = """
- The <entity_mappings> block below is AUTHORITATIVE: it comes from the
  project's real @Entity/@Table/@Column annotations. Always use these
  table and column names; fall back to convention only for entities and
  properties not listed there."""


def _render_mappings(mappings: tuple[EntityMapping, ...]) -> str:
    lines = []
    for m in mappings:
        lines.append(f"entity {m.entity} -> table {m.table}")
        lines.extend(
            f"  property {prop} -> column {col}" for prop, col in m.properties
        )
    body = "\n".join(lines)
    return f"\n<entity_mappings>\n{body}\n</entity_mappings>\n"


class LlmHqlTranslatorAdapter(DialectTranslatorPort):
    """Concrete DialectTranslatorPort over LlmPort.chat."""

    def __init__(self, llm: LlmPort) -> None:
        self._llm = llm

    async def to_sql(
        self,
        query: str,
        language: QueryLanguage,
        schema: DatabaseSchema,
        mappings: tuple[EntityMapping, ...] = (),
    ) -> str:
        lang = language.value.upper()
        prompt = _PROMPT_TEMPLATE.format(
            language=lang,
            language_lower=language.value,
            engine=schema.engine.value,
            schema=schema.to_ddl_summary(),
            query=query,
            mapping_rule=_MAPPING_RULE if mappings else "",
            mappings_block=_render_mappings(mappings) if mappings else "",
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
