"""Index catalogue reader.

Lists existing indexes per table so the optimizer can (a) detect filters
with no usable index and (b) avoid recommending an index that already
exists. Best effort by design: any catalogue error degrades to an empty
list — index awareness is an enhancement, not a dependency.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

from sqlalchemy import text

from omniquery.domain.entities.optimization import IndexInfo
from omniquery.domain.ports.outbound.index_catalog_port import IndexCatalogPort
from omniquery.infrastructure.db.engine_pool import AsyncEnginePool, get_default_pool

logger = logging.getLogger(__name__)

# Extracts the column list from a Postgres indexdef:
#   CREATE INDEX idx ON public.orders USING btree (customer_id, created_at)
_PG_INDEXDEF_COLS = re.compile(r"\(([^)]*)\)\s*$")


def oracle_rows_to_indexes(
    table: str, rows: Iterable[tuple]
) -> list[IndexInfo]:
    """Group (index_name, uniqueness, index_type, column_name, position)
    rows — already ordered by position — into one IndexInfo per index."""
    grouped: dict[str, dict] = {}
    for name, uniq, itype, col, _pos in rows:
        entry = grouped.setdefault(
            str(name),
            {
                "unique": str(uniq).upper() == "UNIQUE",
                "type": str(itype or "").lower(),
                "columns": [],
            },
        )
        entry["columns"].append(str(col))
    return [
        IndexInfo(
            table=table,
            name=name,
            columns=tuple(entry["columns"]),
            unique=entry["unique"],
            index_type=entry["type"],
        )
        for name, entry in grouped.items()
    ]


class SqlIndexCatalogAdapter(IndexCatalogPort):
    """Concrete IndexCatalogPort over dialect-specific catalogue queries."""

    def __init__(self, pool: AsyncEnginePool | None = None) -> None:
        self._pool = pool or get_default_pool()

    async def get_indexes(
        self, connection_url: str, tables: Iterable[str]
    ) -> list[IndexInfo]:
        scheme = connection_url.split("://")[0].split("+")[0].lower()
        try:
            if scheme in ("postgresql", "postgres"):
                return await self._postgres(connection_url, tables)
            if scheme in ("mysql", "mariadb"):
                return await self._mysql(connection_url, tables)
            if scheme == "sqlite":
                return await self._sqlite(connection_url, tables)
            if scheme == "oracle":
                return await self._oracle(connection_url, tables)
        except Exception as exc:  # noqa: BLE001 — catalogue read is best effort
            logger.warning("index catalogue read failed: %s", exc)
        return []

    async def _postgres(
        self, connection_url: str, tables: Iterable[str]
    ) -> list[IndexInfo]:
        engine = await self._pool.get(connection_url)
        out: list[IndexInfo] = []
        async with engine.connect() as conn:
            for table in tables:
                result = await conn.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes "
                        "WHERE LOWER(tablename) = LOWER(:t)"
                    ),
                    {"t": table},
                )
                for name, indexdef in result.fetchall():
                    match = _PG_INDEXDEF_COLS.search(indexdef or "")
                    columns = tuple(
                        c.strip().strip('"') for c in match.group(1).split(",")
                    ) if match else ()
                    out.append(
                        IndexInfo(
                            table=table,
                            name=name,
                            columns=columns,
                            unique="UNIQUE INDEX" in (indexdef or "").upper(),
                            index_type="btree"
                            if "USING btree" in (indexdef or "")
                            else "",
                        )
                    )
        return out

    async def _mysql(
        self, connection_url: str, tables: Iterable[str]
    ) -> list[IndexInfo]:
        engine = await self._pool.get(connection_url)
        out: list[IndexInfo] = []
        async with engine.connect() as conn:
            for table in tables:
                # Identifier cannot be bound — quote with backticks and
                # strip stray backticks from the metadata-supplied name.
                safe = table.replace("`", "")
                result = await conn.execute(text(f"SHOW INDEX FROM `{safe}`"))
                rows = result.mappings().fetchall()
                grouped: dict[str, list[tuple[int, str, bool]]] = {}
                for row in rows:
                    grouped.setdefault(row["Key_name"], []).append(
                        (
                            int(row["Seq_in_index"]),
                            str(row["Column_name"]),
                            not bool(row["Non_unique"]),
                        )
                    )
                for key_name, cols in grouped.items():
                    cols.sort()
                    out.append(
                        IndexInfo(
                            table=table,
                            name=key_name,
                            columns=tuple(c for _, c, _u in cols),
                            unique=cols[0][2] if cols else False,
                        )
                    )
        return out

    async def _oracle(
        self, connection_url: str, tables: Iterable[str]
    ) -> list[IndexInfo]:
        engine = await self._pool.get(connection_url)
        out: list[IndexInfo] = []
        async with engine.connect() as conn:
            for table in tables:
                # ALL_INDEXES for uniqueness/type, ALL_IND_COLUMNS for the
                # ordered column list. Oracle stores identifiers uppercase
                # unless quoted, hence UPPER() on both sides.
                result = await conn.execute(
                    text(
                        "SELECT i.index_name, i.uniqueness, i.index_type, "
                        "c.column_name, c.column_position "
                        "FROM all_indexes i "
                        "JOIN all_ind_columns c "
                        "  ON c.index_name = i.index_name "
                        " AND c.index_owner = i.owner "
                        "WHERE UPPER(i.table_name) = UPPER(:t) "
                        "ORDER BY i.index_name, c.column_position"
                    ),
                    {"t": table},
                )
                out.extend(
                    oracle_rows_to_indexes(table, result.fetchall())
                )
        return out

    async def _sqlite(
        self, connection_url: str, tables: Iterable[str]
    ) -> list[IndexInfo]:
        engine = await self._pool.get(connection_url)
        out: list[IndexInfo] = []
        async with engine.connect() as conn:
            for table in tables:
                safe = table.replace('"', '""')
                result = await conn.execute(text(f'PRAGMA index_list("{safe}")'))
                for row in result.mappings().fetchall():
                    idx_name = str(row["name"])
                    idx_safe = idx_name.replace('"', '""')
                    info = await conn.execute(
                        text(f'PRAGMA index_info("{idx_safe}")')
                    )
                    columns = tuple(
                        str(r["name"]) for r in info.mappings().fetchall()
                    )
                    out.append(
                        IndexInfo(
                            table=table,
                            name=idx_name,
                            columns=columns,
                            unique=bool(row["unique"]),
                        )
                    )
        return out
