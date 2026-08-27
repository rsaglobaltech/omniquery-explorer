"""Exact-match disk cache for optimizer results.

Unlike the EDA semantic cache (NL questions need embeddings), optimizer
inputs are code: byte-identical queries modulo whitespace. An exact key
over (connection fingerprint, language, normalized query) is cheaper and
has zero false-positive risk — a wrong rewrite served from cache would be
worse than a miss.

Plans depend on table statistics and existing indexes, so entries carry a
short TTL (``CACHE_OPTIMIZE_TTL_SECONDS``, default 15 min).
"""

from __future__ import annotations

import hashlib
import re

from omniquery.config import CacheSettings
from omniquery.domain.entities.optimization import (
    EntityMapping,
    OptimizationResult,
)
from omniquery.infrastructure.cache.disk_cache import DiskCache

_WS = re.compile(r"\s+")


def _normalize(query: str) -> str:
    return _WS.sub(" ", query).strip()


class OptimizeResultCache:
    """DiskCache wrapper keyed by (connection, language, query, mappings)."""

    def __init__(
        self, settings: CacheSettings, disk: DiskCache[OptimizationResult]
    ) -> None:
        self._settings = settings
        self._disk = disk

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    @staticmethod
    def key(
        query: str,
        language: str,
        connection_url: str,
        mappings: tuple[EntityMapping, ...] = (),
    ) -> str:
        fingerprint = hashlib.sha256(
            connection_url.encode("utf-8")
        ).hexdigest()[:16]
        # Entity mappings steer the HQL translation, so the same query with
        # different mappings must never share an entry. Frozen dataclass
        # repr is deterministic; order is preserved as sent by the client.
        payload = (
            f"{fingerprint}|{language}|{_normalize(query)}|{mappings!r}"
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(
        self,
        query: str,
        language: str,
        connection_url: str,
        mappings: tuple[EntityMapping, ...] = (),
    ) -> OptimizationResult | None:
        if not self.enabled:
            return None
        return self._disk.get(
            self.key(query, language, connection_url, mappings),
            ttl_seconds=self._settings.optimize_ttl_seconds,
        )

    def put(
        self,
        query: str,
        language: str,
        connection_url: str,
        result: OptimizationResult,
        mappings: tuple[EntityMapping, ...] = (),
    ) -> None:
        if not self.enabled or result.error:
            return
        self._disk.set(
            self.key(query, language, connection_url, mappings), result
        )
