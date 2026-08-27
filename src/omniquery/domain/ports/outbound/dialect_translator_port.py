from __future__ import annotations

from abc import ABC, abstractmethod

from omniquery.domain.entities.database_schema import DatabaseSchema
from omniquery.domain.entities.optimization import EntityMapping, QueryLanguage


class DialectTranslatorPort(ABC):
    """
    Outbound port — translates HQL/JPQL into native SQL for the target engine.

    Phase 2 ships an LLM-backed heuristic implementation; phase 4 adds a
    Hibernate sidecar that produces the exact SQL Hibernate would emit.
    Whatever comes back is re-validated by sql_guard before any use.
    """

    @abstractmethod
    async def to_sql(
        self,
        query: str,
        language: QueryLanguage,
        schema: DatabaseSchema,
        mappings: tuple[EntityMapping, ...] = (),
    ) -> str:
        """
        Translate ``query`` to a native SELECT for ``schema.engine``.

        Args:
            query:    Canonical query text (already through the extractor).
            language: HQL or JPQL — entity-name resolution differs slightly.
            schema:   Introspected schema; entity names map to its tables.
            mappings: ORM mapping facts (entity→table, property→column);
                      authoritative when present, convention otherwise.

        Returns:
            A native SQL SELECT preserving named parameters (``:param``).

        Raises:
            ValueError: If the translation does not yield a SELECT.
            RuntimeError: On transport / model errors.
        """
