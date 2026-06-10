"""LLM-backed query rewriter (QueryRewriterPort).

Only invoked when the deterministic AST transforms produce no proven
candidate. The prompt is intentionally compact — redacted DDL of the
referenced tables, the existing indexes, the static findings, and the
plan summary — so the round-trip stays fast on small models.

The LLM's output is never trusted: the use case re-runs sql_guard and the
EXPLAIN comparison on whatever comes back, and the candidate is marked
``proven_equivalent=False`` so it can only win on a measured plan
improvement.
"""

from __future__ import annotations

import json
import logging
import re

from omniquery.domain.entities.optimization import RewriteCandidate
from omniquery.domain.ports.outbound.llm_port import LlmPort
from omniquery.domain.ports.outbound.query_rewriter_port import (
    QueryRewriterPort,
    RewriteContext,
    RewriteOutput,
)

logger = logging.getLogger(__name__)

_SQL_FENCE = re.compile(r"```sql\s*(.+?)```", re.DOTALL | re.IGNORECASE)
_JSON_FENCE = re.compile(r"```json\s*(.+?)```", re.DOTALL | re.IGNORECASE)

_PROMPT_TEMPLATE = """You are a senior database performance engineer.
Rewrite the SQL query below so it returns EXACTLY the same rows but runs faster.

Rules:
- Output a single SELECT statement. Never emit DML/DDL.
- Preserve semantics exactly: same columns, same rows, same duplicates.
- Prefer semi-joins (EXISTS) over IN-subqueries, joins over correlated
  subqueries, and sargable predicates (bare column on one side).
- Keep named parameters (:param) untouched.
- If no safe improvement exists, return the original query unchanged.

<schema_definition>
{schema}
</schema_definition>

<existing_indexes>
{indexes}
</existing_indexes>

<detected_antipatterns>
{findings}
</detected_antipatterns>

<execution_plan>
{plan}
</execution_plan>

{goal}

<query>
{sql}
</query>

Respond with a JSON object (and nothing else) shaped as:
{{
  "optimized_sql": "<the rewritten SELECT>",
  "recommended_indexes": ["CREATE INDEX ... ;  -- suggestions for the team's migration tool (Flyway/Liquibase); never executed by this system"],
  "explanation": "<short markdown explanation of what changed and why>"
}}"""


class LlmRewriterAdapter(QueryRewriterPort):
    """Concrete QueryRewriterPort over LlmPort.chat."""

    def __init__(self, llm: LlmPort) -> None:
        self._llm = llm

    async def rewrite(self, context: RewriteContext) -> RewriteOutput:
        prompt = self._build_prompt(context)
        raw = await self._llm.chat(prompt, call_name="optimize_rewrite")
        return self._parse_response(raw, original_sql=context.sql)

    @staticmethod
    def _build_prompt(context: RewriteContext) -> str:
        indexes = "\n".join(str(i) for i in context.indexes) or "(none reported)"
        findings = "\n".join(str(f) for f in context.findings) or "(none)"
        if context.plan is not None:
            plan = (
                f"total_cost={context.plan.total_cost} "
                f"estimated_rows={context.plan.estimated_rows}\n"
                + "\n".join(context.plan.operations)
            )
        else:
            plan = "(not available)"
        goal = f"Optimization goal: {context.goal}\n" if context.goal else ""
        return _PROMPT_TEMPLATE.format(
            schema=context.schema.to_ddl_summary(),
            indexes=indexes,
            findings=findings,
            plan=plan,
            goal=goal,
            sql=context.sql,
        )

    @staticmethod
    def _parse_response(raw: str, original_sql: str) -> RewriteOutput:
        """Extract the JSON payload, tolerating fenced or prose-wrapped output."""
        payload: dict | None = None

        fenced = _JSON_FENCE.search(raw)
        body = fenced.group(1) if fenced else raw
        start, end = body.find("{"), body.rfind("}")
        if start != -1 and end > start:
            try:
                payload = json.loads(body[start : end + 1])
            except json.JSONDecodeError:
                payload = None

        if payload is None:
            # Last resort: a bare ```sql fence with no JSON wrapper.
            sql_match = _SQL_FENCE.search(raw)
            if sql_match is None:
                logger.warning("LLM rewriter returned unparseable output")
                return RewriteOutput(candidate=None)
            payload = {"optimized_sql": sql_match.group(1).strip()}

        sql = str(payload.get("optimized_sql", "")).strip().rstrip(";")
        if not sql or sql == original_sql.strip().rstrip(";"):
            return RewriteOutput(
                candidate=None,
                explanation_markdown=str(payload.get("explanation", "")),
                recommended_indexes=tuple(
                    str(i) for i in payload.get("recommended_indexes", [])
                ),
            )

        return RewriteOutput(
            candidate=RewriteCandidate(
                sql=sql,
                rule_id="LLM_REWRITE",
                proven_equivalent=False,
                description="LLM semantic rewrite (verified via guard + EXPLAIN).",
            ),
            recommended_indexes=tuple(
                str(i) for i in payload.get("recommended_indexes", [])
            ),
            explanation_markdown=str(payload.get("explanation", "")),
        )
