from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable

from omniquery.domain.entities.optimization import IndexInfo


class IndexCatalogPort(ABC):
    """
    Outbound port — lists existing indexes for a set of tables.

    Used by the anti-pattern rules (MISSING_WHERE_INDEX) and by the LLM
    rewriter prompt so recommendations never duplicate an existing index.
    """

    @abstractmethod
    async def get_indexes(
        self, connection_url: str, tables: Iterable[str]
    ) -> list[IndexInfo]:
        """Return all indexes found for ``tables`` (best effort, never raises)."""
