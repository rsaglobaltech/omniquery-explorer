"""Spring Data derived-method-name → HQL parser tests."""

from __future__ import annotations

import pytest

from omniquery.infrastructure.optimization.spring_data_parser import (
    SpringDataParseError,
    to_hql,
)


class TestBasics:
    def test_simple_equality(self):
        assert to_hql("Order#findByStatus") == (
            "SELECT e FROM Order e WHERE e.status = :status"
        )

    def test_and_of_two_properties(self):
        assert to_hql("Order#findByCustomerIdAndStatus") == (
            "SELECT e FROM Order e WHERE e.customerId = :customerId "
            "AND e.status = :status"
        )

    def test_or_connector(self):
        assert to_hql("User#findByEmailOrUsername") == (
            "SELECT e FROM User e WHERE e.email = :email "
            "OR e.username = :username"
        )

    def test_dot_separator_also_accepted(self):
        assert to_hql("Order.findByStatus") == (
            "SELECT e FROM Order e WHERE e.status = :status"
        )

    def test_find_all_no_predicate_is_rejected(self):
        # findAll is not a derived query — nothing to optimize.
        with pytest.raises(SpringDataParseError):
            to_hql("Order#findAll")


class TestOperators:
    @pytest.mark.parametrize(
        ("method", "expected_predicate"),
        [
            ("findByAgeGreaterThan", "e.age > :age"),
            ("findByAgeGreaterThanEqual", "e.age >= :age"),
            ("findByAgeLessThan", "e.age < :age"),
            ("findByAgeLessThanEqual", "e.age <= :age"),
            ("findByNameLike", "e.name LIKE :name"),
            ("findByNameNotLike", "e.name NOT LIKE :name"),
            ("findByNameStartingWith", "e.name LIKE CONCAT(:name, '%')"),
            ("findByNameEndingWith", "e.name LIKE CONCAT('%', :name)"),
            ("findByNameContaining", "e.name LIKE CONCAT('%', :name, '%')"),
            ("findByStatusIn", "e.status IN :status"),
            ("findByStatusNotIn", "e.status NOT IN :status"),
            ("findByDeletedAtIsNull", "e.deletedAt IS NULL"),
            ("findByDeletedAtIsNotNull", "e.deletedAt IS NOT NULL"),
            ("findByActiveIsTrue", "e.active = TRUE"),
            ("findByActiveIsFalse", "e.active = FALSE"),
            ("findByStatusNot", "e.status <> :status"),
            (
                "findByCreatedAtBetween",
                "e.createdAt BETWEEN :createdAtStart AND :createdAtEnd",
            ),
        ],
    )
    def test_operator_translation(self, method, expected_predicate):
        assert to_hql(f"X#{method}") == f"SELECT e FROM X e WHERE {expected_predicate}"

    def test_ignore_case_lowers_both_sides(self):
        assert to_hql("User#findByEmailIgnoreCase") == (
            "SELECT e FROM User e WHERE LOWER(e.email) = LOWER(:email)"
        )


class TestOrderingAndModifiers:
    def test_order_by_desc(self):
        assert to_hql("Order#findByStatusOrderByCreatedAtDesc") == (
            "SELECT e FROM Order e WHERE e.status = :status "
            "ORDER BY e.createdAt DESC"
        )

    def test_order_by_multiple_keys(self):
        assert to_hql("Order#findByStatusOrderByCreatedAtDescIdAsc") == (
            "SELECT e FROM Order e WHERE e.status = :status "
            "ORDER BY e.createdAt DESC, e.id ASC"
        )

    def test_distinct(self):
        assert to_hql("Order#findDistinctByStatus") == (
            "SELECT DISTINCT e FROM Order e WHERE e.status = :status"
        )

    def test_top_n(self):
        assert to_hql("Order#findTop5ByStatusOrderByCreatedAtDesc") == (
            "SELECT e FROM Order e WHERE e.status = :status "
            "ORDER BY e.createdAt DESC LIMIT 5"
        )

    def test_first_defaults_to_one(self):
        assert to_hql("Order#findFirstByStatus") == (
            "SELECT e FROM Order e WHERE e.status = :status LIMIT 1"
        )

    def test_count_verb(self):
        assert to_hql("Order#countByStatus") == (
            "SELECT COUNT(e) FROM Order e WHERE e.status = :status"
        )


class TestErrors:
    def test_missing_entity_prefix(self):
        with pytest.raises(SpringDataParseError, match="Entity#methodName"):
            to_hql("findByStatus")

    def test_non_derived_method(self):
        with pytest.raises(SpringDataParseError, match="not a supported"):
            to_hql("Order#updateStatus")

    def test_invalid_entity(self):
        with pytest.raises(SpringDataParseError, match="Invalid entity"):
            to_hql("123#findByX")
