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
