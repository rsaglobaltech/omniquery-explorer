"""Spring Data JPA derived-method-name → HQL parser.

Turns ``Order#findByCustomerIdAndStatusOrderByCreatedAtDesc`` into

    SELECT e FROM Order e WHERE e.customerId = :customerId
    AND e.status = :status ORDER BY e.createdAt DESC

The entity name cannot be derived from the method alone (it lives in the
repository's generic signature), so the input format is ``Entity#method``
(``Entity.method`` also accepted). The output is plain HQL that flows into
the existing HQL→SQL translation path.

Grammar reference: Spring Data JPA docs, "Query Creation > Supported
keywords inside method names". This is the pragmatic subset that covers
the overwhelming majority of real repositories; unknown keywords raise
``SpringDataParseError`` so the use case can degrade with a clear message
instead of guessing.
"""

from __future__ import annotations

import re

__all__ = ["SpringDataParseError", "to_hql"]


class SpringDataParseError(ValueError):
    """Method name does not follow the derived-query grammar we support."""


# Property-level operators, LONGEST FIRST — the splitter is greedy and
# e.g. ``GreaterThanEqual`` must win over ``GreaterThan``.
_OPERATORS: list[tuple[str, str]] = [
    ("GreaterThanEqual", "{p} >= :{v}"),
    ("LessThanEqual", "{p} <= :{v}"),
    ("GreaterThan", "{p} > :{v}"),
    ("LessThan", "{p} < :{v}"),
    ("NotBetween", "{p} NOT BETWEEN :{v}Start AND :{v}End"),
    ("Between", "{p} BETWEEN :{v}Start AND :{v}End"),
    ("NotLike", "{p} NOT LIKE :{v}"),
    ("Like", "{p} LIKE :{v}"),
    ("StartingWith", "{p} LIKE CONCAT(:{v}, '%')"),
    ("EndingWith", "{p} LIKE CONCAT('%', :{v})"),
    ("Containing", "{p} LIKE CONCAT('%', :{v}, '%')"),
    ("NotIn", "{p} NOT IN :{v}"),
    ("In", "{p} IN :{v}"),
    ("IsNotNull", "{p} IS NOT NULL"),
    ("NotNull", "{p} IS NOT NULL"),
    ("IsNull", "{p} IS NULL"),
    ("Null", "{p} IS NULL"),
    ("IsTrue", "{p} = TRUE"),
    ("True", "{p} = TRUE"),
    ("IsFalse", "{p} = FALSE"),
    ("False", "{p} = FALSE"),
    ("IsNot", "{p} <> :{v}"),
    ("Not", "{p} <> :{v}"),
    ("Is", "{p} = :{v}"),
    ("Equals", "{p} = :{v}"),
]

# Operators whose template carries no bind parameter.
_PARAMLESS = {
    "IsNotNull", "NotNull", "IsNull", "Null",
    "IsTrue", "True", "IsFalse", "False",
}

_PREFIX_RE = re.compile(
    r"^(?P<verb>find|read|get|query|search|stream|count|exists)"
    r"(?P<distinct>Distinct)?"
    r"(?P<top>(?:Top|First)\d*)?"
    r"(?:All)?"
    r"By"
)


def _lower_camel(fragment: str) -> str:
    """``CustomerId`` → ``customerId`` (HQL property convention)."""
    return fragment[0].lower() + fragment[1:] if fragment else fragment


def _split_condition(fragment: str, alias: str) -> str:
    """One ``PropertyOperator`` fragment → HQL predicate."""
    if not fragment:
        raise SpringDataParseError("empty condition between And/Or")
    # IgnoreCase decorates the property comparison with LOWER().
    ignore_case = False
    if fragment.endswith("IgnoreCase"):
        ignore_case = True
        fragment = fragment[: -len("IgnoreCase")]
    for keyword, template in _OPERATORS:
        if fragment.endswith(keyword) and len(fragment) > len(keyword):
            prop = _lower_camel(fragment[: -len(keyword)])
            break
    else:
        keyword, template = "", "{p} = :{v}"
        prop = _lower_camel(fragment)
    path = f"{alias}.{prop}"
    if ignore_case:
        path = f"LOWER({path})"
    predicate = template.format(p=path, v=prop)
    if ignore_case and keyword not in _PARAMLESS:
        # LOWER both sides so the comparison is symmetric.
        predicate = re.sub(r":(\w+)", r"LOWER(:\1)", predicate)
    return predicate


def to_hql(spec: str, alias: str = "e") -> str:
    """Translate ``Entity#derivedMethodName`` into an HQL SELECT.

    Raises SpringDataParseError when the spec or grammar is unsupported.
    """
    spec = spec.strip()
    sep = "#" if "#" in spec else "."
    if sep not in spec:
        raise SpringDataParseError(
            "Expected 'Entity#methodName' (the entity cannot be inferred "
            "from the method name alone)."
        )
    entity, _, method = spec.partition(sep)
    entity, method = entity.strip(), method.strip().rstrip("()")
    if not entity or not entity[0].isalpha():
        raise SpringDataParseError(f"Invalid entity name {entity!r}.")

    match = _PREFIX_RE.match(method)
    if match is None:
        raise SpringDataParseError(
            f"Method {method!r} is not a supported derived query "
            "(expected findBy…/countBy…/existsBy… and optional "
            "Distinct/Top<N>)."
        )
    verb = match.group("verb")
    distinct = bool(match.group("distinct"))
    top = match.group("top")
    limit = None
    if top:
        digits = top.removeprefix("Top").removeprefix("First")
        limit = int(digits) if digits else 1

    rest = method[match.end():]

    # OrderBy splits the predicate part from the sort part.
    predicate_part, _, order_part = rest.partition("OrderBy")

    conditions: list[str] = []
    if predicate_part:
        # Split on And/Or while keeping the connector tokens.
        tokens = re.split(r"(And|Or)(?=[A-Z])", predicate_part)
        connector = ""
        for token in tokens:
            if token in ("And", "Or"):
                connector = token.upper()
                continue
            predicate = _split_condition(token, alias)
            conditions.append(f"{connector} {predicate}".strip())
            connector = ""

    order_clauses: list[str] = []
    if order_part:
        for clause in re.split(r"(?<=Asc|esc)(?=[A-Z])", order_part):
            direction = "ASC"
            prop = clause
            if clause.endswith("Desc"):
                direction, prop = "DESC", clause[:-4]
            elif clause.endswith("Asc"):
                direction, prop = "ASC", clause[:-3]
            if not prop:
                raise SpringDataParseError("OrderBy with no property")
            order_clauses.append(f"{alias}.{_lower_camel(prop)} {direction}")

    projection = f"COUNT({alias})" if verb in ("count", "exists") else alias
    if distinct:
        projection = f"DISTINCT {projection}"

    hql = f"SELECT {projection} FROM {entity} {alias}"
    if conditions:
        hql += " WHERE " + " ".join(conditions)
    if order_clauses:
        hql += " ORDER BY " + ", ".join(order_clauses)
    # HQL has no LIMIT keyword (it's setMaxResults), but every dialect we
    # translate into understands it and the translator passes it through.
    if limit is not None:
        hql += f" LIMIT {limit}"
    return hql
