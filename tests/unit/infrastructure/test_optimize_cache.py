"""Exact-match optimizer result cache tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from omniquery.config import CacheSettings
from omniquery.domain.entities.optimization import (
    EntityMapping,
    OptimizationResult,
)
from omniquery.infrastructure.cache.disk_cache import DiskCache
from omniquery.infrastructure.cache.optimize_cache import OptimizeResultCache

_URL_A = "postgresql+asyncpg://u:p@h/db"
_URL_B = "postgresql+asyncpg://u:p@other/db"


@pytest.fixture()
def cache(tmp_path: Path) -> OptimizeResultCache:
    settings = CacheSettings(enabled=True, dir=tmp_path)
    return OptimizeResultCache(settings, DiskCache(tmp_path, "optimize"))


def _result(optimized: str = "SELECT 1") -> OptimizationResult:
    r = OptimizationResult(original_query="q")
    r.optimized_sql = optimized
    return r


class TestOptimizeResultCache:
    def test_round_trip(self, cache: OptimizeResultCache):
        cache.put("SELECT * FROM t", "sql", _URL_A, _result("SELECT id FROM t"))
        hit = cache.get("SELECT * FROM t", "sql", _URL_A)
        assert hit is not None
        assert hit.optimized_sql == "SELECT id FROM t"

    def test_whitespace_is_normalized(self, cache: OptimizeResultCache):
        cache.put("SELECT *   FROM t", "sql", _URL_A, _result())
        assert cache.get("SELECT *\n  FROM   t", "sql", _URL_A) is not None

    def test_partitioned_by_connection(self, cache: OptimizeResultCache):
        cache.put("SELECT * FROM t", "sql", _URL_A, _result())
        assert cache.get("SELECT * FROM t", "sql", _URL_B) is None

    def test_partitioned_by_language(self, cache: OptimizeResultCache):
        cache.put("FROM Entity e", "hql", _URL_A, _result())
        assert cache.get("FROM Entity e", "jpql", _URL_A) is None

    def test_errored_results_are_not_cached(self, cache: OptimizeResultCache):
        bad = _result()
        bad.error = "boom"
        cache.put("SELECT * FROM t", "sql", _URL_A, bad)
        assert cache.get("SELECT * FROM t", "sql", _URL_A) is None

    def test_disabled_cache_is_a_noop(self, tmp_path: Path):
        settings = CacheSettings(enabled=False, dir=tmp_path)
        cache = OptimizeResultCache(settings, DiskCache(tmp_path, "optimize"))
        cache.put("SELECT * FROM t", "sql", _URL_A, _result())
        assert cache.get("SELECT * FROM t", "sql", _URL_A) is None

    def test_key_does_not_contain_url(self):
        key = OptimizeResultCache.key("SELECT * FROM t", "sql", _URL_A)
        assert _URL_A not in key
        assert len(key) == 64

    def test_partitioned_by_entity_mappings(self, cache: OptimizeResultCache):
        mapping = (
            EntityMapping(
                entity="Order",
                table="purchase_orders",
                properties=(("customerId", "cust_id"),),
            ),
        )
        cache.put("FROM Order o", "hql", _URL_A, _result(), mapping)
        # Same query without (or with different) mappings translates
        # differently → must miss.
        assert cache.get("FROM Order o", "hql", _URL_A) is None
        other = (EntityMapping(entity="Order", table="orders"),)
        assert cache.get("FROM Order o", "hql", _URL_A, other) is None
        hit = cache.get("FROM Order o", "hql", _URL_A, mapping)
        assert hit is not None
