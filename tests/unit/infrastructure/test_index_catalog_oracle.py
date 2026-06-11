"""Unit tests for the Oracle index-catalogue row grouping."""

from __future__ import annotations

from omniquery.infrastructure.db.index_catalog_adapter import (
    oracle_rows_to_indexes,
)


class TestOracleRowsToIndexes:
    def test_groups_composite_index_columns_in_position_order(self):
        rows = [
            ("IDX_ORDERS_CUST", "NONUNIQUE", "NORMAL", "CUSTOMER_ID", 1),
            ("IDX_ORDERS_CUST", "NONUNIQUE", "NORMAL", "CREATED_AT", 2),
            ("PK_ORDERS", "UNIQUE", "NORMAL", "ID", 1),
        ]
        indexes = oracle_rows_to_indexes("orders", rows)
        by_name = {i.name: i for i in indexes}
        assert by_name["IDX_ORDERS_CUST"].columns == ("CUSTOMER_ID", "CREATED_AT")
        assert by_name["IDX_ORDERS_CUST"].unique is False
        assert by_name["PK_ORDERS"].unique is True
        assert all(i.table == "orders" for i in indexes)

    def test_index_type_is_lowercased(self):
        rows = [("IDX_FT", "NONUNIQUE", "FUNCTION-BASED NORMAL", "UPPER_NAME", 1)]
        (index,) = oracle_rows_to_indexes("t", rows)
        assert index.index_type == "function-based normal"

    def test_empty_rows_give_empty_list(self):
        assert oracle_rows_to_indexes("t", []) == []
