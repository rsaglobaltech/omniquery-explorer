"""Unit tests for the EXPLAIN output parsers (no DB required)."""

from __future__ import annotations

from omniquery.infrastructure.db.plan_analyzer_adapter import (
    parse_mysql_plan,
    parse_postgres_plan,
    parse_sqlite_plan,
)


class TestPostgresPlanParser:
    PLAN = [
        {
            "Plan": {
                "Node Type": "Hash Join",
                "Total Cost": 1234.56,
                "Plan Rows": 4200,
                "Plans": [
                    {
                        "Node Type": "Seq Scan",
                        "Relation Name": "orders",
                        "Total Cost": 800.0,
                        "Plan Rows": 250000,
                    },
                    {
                        "Node Type": "Index Scan",
                        "Relation Name": "customers",
                        "Total Cost": 120.0,
                        "Plan Rows": 1000,
                    },
                ],
            }
        }
    ]

    def test_extracts_cost_and_rows(self):
        plan = parse_postgres_plan(self.PLAN)
        assert plan.total_cost == 1234.56
        assert plan.estimated_rows == 4200

    def test_collects_operations_recursively(self):
        plan = parse_postgres_plan(self.PLAN)
        assert "Hash Join" in plan.operations
        assert "Seq Scan on orders" in plan.operations
        assert "Index Scan on customers" in plan.operations

    def test_warns_on_big_seq_scan(self):
        plan = parse_postgres_plan(self.PLAN)
        assert any("orders" in w for w in plan.warnings)

    def test_accepts_json_string(self):
        import json

        plan = parse_postgres_plan(json.dumps(self.PLAN))
        assert plan.total_cost == 1234.56


class TestMysqlPlanParser:
    PLAN = {
        "query_block": {
            "cost_info": {"query_cost": "987.65"},
            "table": {
                "table_name": "orders",
                "access_type": "ALL",
                "rows_examined_per_scan": 500000,
            },
        }
    }

    def test_extracts_cost(self):
        plan = parse_mysql_plan(self.PLAN)
        assert plan.total_cost == 987.65

    def test_warns_on_full_scan(self):
        plan = parse_mysql_plan(self.PLAN)
        assert plan.estimated_rows == 500000
        assert any("orders" in w for w in plan.warnings)

    def test_index_access_not_flagged(self):
        plan = parse_mysql_plan(
            {
                "query_block": {
                    "cost_info": {"query_cost": "1.2"},
                    "table": {
                        "table_name": "orders",
                        "access_type": "ref",
                        "rows_examined_per_scan": 3,
                    },
                }
            }
        )
        assert plan.warnings == ()


class TestSqlitePlanParser:
    def test_scan_without_index_warns(self):
        rows = [(2, 0, 0, "SCAN orders")]
        plan = parse_sqlite_plan(rows)
        assert plan.total_cost == 0.0  # SQLite exposes no cost units
        assert plan.operations == ("SCAN orders",)
        assert plan.warnings

    def test_indexed_search_clean(self):
        rows = [(3, 0, 0, "SEARCH orders USING INDEX idx_status (status=?)")]
        plan = parse_sqlite_plan(rows)
        assert plan.warnings == ()
