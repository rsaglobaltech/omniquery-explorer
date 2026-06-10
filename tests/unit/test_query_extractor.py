"""Unit tests for @Query / Java-string normalization."""

from __future__ import annotations

from omniquery.infrastructure.optimization.query_extractor import (
    extract_query_text,
)


class TestJavaConcatenation:
    def test_canonical_doc_example(self):
        raw = (
            '@Query("SELECT a FROM entity b where a.id in ( \\n"\n'
            '     + "  SELECT a.id \\n"\n'
            '     + "  FROM entity a \\n"\n'
            '     + "  WHERE a.pr = :pr \\n"\n'
            '     + ")")'
        )
        assert extract_query_text(raw) == (
            "SELECT a FROM entity b where a.id in "
            "( SELECT a.id FROM entity a WHERE a.pr = :pr )"
        )

    def test_concat_without_annotation(self):
        raw = '"SELECT id FROM orders " + "WHERE status = :s"'
        assert extract_query_text(raw) == (
            "SELECT id FROM orders WHERE status = :s"
        )

    def test_escaped_quote_inside_literal(self):
        raw = '@Query("SELECT \\"weird col\\" FROM t")'
        assert extract_query_text(raw) == 'SELECT "weird col" FROM t'


class TestPlainPassthrough:
    def test_plain_sql_untouched(self):
        sql = "SELECT id FROM orders WHERE status = 'paid'"
        assert extract_query_text(sql) == sql

    def test_whitespace_collapsed(self):
        sql = "SELECT  id\n  FROM\torders"
        assert extract_query_text(sql) == "SELECT id FROM orders"

    def test_sql_containing_quoted_strings_not_mangled(self):
        # Inline string literals must NOT trigger the Java-concat path:
        # removing them would destroy the query.
        sql = "SELECT id FROM orders WHERE status = 'x' AND note = 'a + b'"
        assert extract_query_text(sql) == sql


class TestPositionalParams:
    def test_jpa_positional_to_named(self):
        raw = "SELECT id FROM orders WHERE status = ?1 AND region = ?2"
        assert extract_query_text(raw) == (
            "SELECT id FROM orders WHERE status = :p1 AND region = :p2"
        )


class TestComplexQueries:
    def test_left_join_fetch_multiline_concat(self):
        # Complex HQL: the extractor must not care about query complexity,
        # only about the Java packaging.
        raw = (
            '@Query("SELECT DISTINCT o FROM Order o \\n"\n'
            '     + "LEFT JOIN FETCH o.items i \\n"\n'
            '     + "LEFT JOIN o.customer c \\n"\n'
            '     + "INNER JOIN c.address a \\n"\n'
            '     + "WHERE c.region = :region \\n"\n'
            '     + "  AND i.price > :minPrice \\n"\n'
            '     + "ORDER BY o.createdAt DESC")'
        )
        out = extract_query_text(raw)
        assert out == (
            "SELECT DISTINCT o FROM Order o LEFT JOIN FETCH o.items i "
            "LEFT JOIN o.customer c INNER JOIN c.address a "
            "WHERE c.region = :region AND i.price > :minPrice "
            "ORDER BY o.createdAt DESC"
        )

    def test_union_and_subquery_passthrough(self):
        sql = (
            "SELECT id FROM a WHERE x IN (SELECT y FROM b LEFT JOIN c "
            "ON b.id = c.b_id) UNION ALL SELECT id FROM d"
        )
        assert extract_query_text(sql) == sql


class TestTextBlocks:
    def test_java_text_block(self):
        raw = (
            '@Query("""\n'
            "    SELECT o FROM Order o\n"
            "    LEFT JOIN FETCH o.items\n"
            "    WHERE o.status = :status\n"
            '    """)'
        )
        assert extract_query_text(raw) == (
            "SELECT o FROM Order o LEFT JOIN FETCH o.items "
            "WHERE o.status = :status"
        )


class TestAnnotationAttributes:
    def test_value_and_native_query_flag(self):
        raw = (
            '@Query(value = "SELECT * FROM orders WHERE status = :s", '
            "nativeQuery = true)"
        )
        assert extract_query_text(raw) == (
            "SELECT * FROM orders WHERE status = :s"
        )

    def test_count_query_is_not_merged(self):
        # Merging value + countQuery would produce two statements glued
        # together — the countQuery must be dropped entirely.
        raw = (
            '@Query(value = "SELECT o FROM Order o WHERE o.x = :x", '
            'countQuery = "SELECT COUNT(o) FROM Order o WHERE o.x = :x")'
        )
        out = extract_query_text(raw)
        assert out == "SELECT o FROM Order o WHERE o.x = :x"
        assert "COUNT" not in out

    def test_concatenated_count_query_dropped(self):
        raw = (
            '@Query(value = "SELECT o FROM Order o", '
            'countQuery = "SELECT COUNT(o) " + "FROM Order o", '
            "nativeQuery = false)"
        )
        assert extract_query_text(raw) == "SELECT o FROM Order o"


class TestDynamicConcatenation:
    def test_variable_in_concat_raises(self):
        import pytest

        from omniquery.infrastructure.optimization.query_extractor import (
            QueryExtractionError,
        )

        raw = '"SELECT * FROM " + TABLE_NAME + " WHERE id = :id"'
        with pytest.raises(QueryExtractionError, match="TABLE_NAME"):
            extract_query_text(raw)

    def test_constant_inside_annotation_raises(self):
        import pytest

        from omniquery.infrastructure.optimization.query_extractor import (
            QueryExtractionError,
        )

        raw = '@Query("SELECT x FROM " + Tables.ORDERS + " WHERE y = 1")'
        with pytest.raises(QueryExtractionError):
            extract_query_text(raw)
