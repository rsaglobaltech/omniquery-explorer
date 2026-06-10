"""Normalization of developer-pasted queries.

Developers rarely paste clean SQL/HQL: the typical input is a Java
``@Query`` annotation with multi-line string concatenation::

    @Query("SELECT a FROM entity b where a.id in ( \\n"
         + "  SELECT a.id \\n"
         + "  FROM entity a \\n"
         + "  WHERE a.pr = :pr \\n"
         + ")")

``extract_query_text`` turns that into one canonical single-line query.

Scope: this module only unwraps the *Java string packaging* — it never
interprets the query itself, so arbitrarily complex SQL/HQL (joins,
LEFT JOIN FETCH, unions, CTEs, window functions) passes through intact.

Handled packaging:
- plain SQL/HQL (passthrough, whitespace collapsed),
- ``"…" + "…"`` concatenation, with or without ``@Query(...)``,
- Java 15+ text blocks (``\"\"\" … \"\"\"``),
- annotation attributes: only the ``value`` query is extracted;
  ``countQuery`` (a *different* statement) is ignored,
- JPA positional parameters ``?N`` → ``:pN``.

Refused (raises ``QueryExtractionError`` instead of emitting broken SQL):
- concatenation with non-literal parts (``"FROM " + TABLE_NAME + …``) —
  the value is unknown at analysis time; the caller must paste the
  resolved query.

The IntelliJ plugin does all of this via PSI (it can resolve constants);
this backend path is the fallback for raw CLI/HTTP input.
"""

from __future__ import annotations

import re


class QueryExtractionError(ValueError):
    """Raised when the Java packaging cannot be safely unwrapped."""


# Java 15+ text block: """ ... """ (may span many lines).
_TEXT_BLOCK = re.compile(r'"""(.*?)"""', re.DOTALL)
# Ordinary string literal, honouring escaped quotes.
_JAVA_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
# @Query( / @NamedQuery( wrapper.
_QUERY_ANNOTATION = re.compile(r"@(?:Query|NamedQuery)\s*\(", re.IGNORECASE)
# Annotation attributes whose value is itself a query we must NOT merge in.
_OTHER_QUERY_ATTRS = re.compile(r"\b(?:countQuery|countProjection)\s*=", re.IGNORECASE)
# value = — when present, only that attribute holds the main query.
_VALUE_ATTR = re.compile(r"\bvalue\s*=", re.IGNORECASE)
# JPA positional parameters: ?1, ?2 …  (sqlglot cannot parse bare ?N).
_POSITIONAL_PARAM = re.compile(r"\?(\d+)")
# Identifier tokens that legitimately appear OUTSIDE string literals in
# an annotation expression. Anything else between '+' signs is a Java
# variable/constant we cannot resolve.
_ALLOWED_BARE_TOKENS = {
    "query",
    "namedquery",
    "value",
    "nativequery",
    "name",
    "true",
    "false",
}

_ESCAPES = {
    "\\n": " ",
    "\\t": " ",
    "\\r": " ",
    '\\"': '"',
    "\\\\": "\\",
    "\\'": "'",
}


def extract_query_text(raw: str) -> str:
    """Return the canonical query text hidden inside ``raw``.

    Plain SQL/HQL passes through untouched (besides whitespace collapsing
    and ``?N`` → ``:pN``), so callers can run every input through this
    function unconditionally.

    Raises:
        QueryExtractionError: when the input concatenates non-literal Java
            expressions (variables, constants, String.format) whose value
            is unknown here — emitting a query with silently-dropped
            pieces would be worse than failing.
    """
    text = raw.strip()

    # Text blocks first: their body may contain unescaped double quotes
    # that would confuse the ordinary-literal regex.
    block = _TEXT_BLOCK.search(text)
    if block is not None:
        text = block.group(1)
        return _finalize(text)

    if _QUERY_ANNOTATION.search(text) or _looks_like_java_concat(text):
        text = _strip_other_query_attrs(text)
        fragments = _JAVA_STRING.findall(text)
        if fragments:
            _assert_no_dynamic_parts(text)
            text = "".join(fragments)

    return _finalize(text)


def _finalize(text: str) -> str:
    for escape, replacement in _ESCAPES.items():
        text = text.replace(escape, replacement)
    text = _POSITIONAL_PARAM.sub(r":p\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _strip_other_query_attrs(text: str) -> str:
    """Keep only the main query's literals.

    ``@Query(value = "Q1", countQuery = "Q2", nativeQuery = true)`` must
    yield Q1 — merging Q2 in would produce garbage. When a countQuery (or
    similar) attribute exists, everything from that attribute name to the
    next attribute boundary is dropped before literal extraction.
    """
    match = _OTHER_QUERY_ATTRS.search(text)
    while match is not None:
        # Drop from the attribute name through its (possibly concatenated)
        # string value: scan until the comma/paren that follows the last
        # literal belonging to this attribute.
        start = match.start()
        pos = match.end()
        depth = 0
        end = len(text)
        while pos < len(text):
            ch = text[pos]
            if ch == '"':
                literal = _JAVA_STRING.match(text, pos)
                if literal is None:
                    break
                pos = literal.end()
                continue
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif (ch == "," and depth == 0) or (ch == ")" and depth == 0):
                end = pos + (1 if ch == "," else 0)
                break
            pos += 1
        text = text[:start] + text[end:]
        match = _OTHER_QUERY_ATTRS.search(text)
    return text


def _assert_no_dynamic_parts(text: str) -> None:
    """Refuse concatenations that include non-literal Java expressions."""
    stripped = _JAVA_STRING.sub("", text)
    for token in re.findall(r"[A-Za-z_]\w*", stripped):
        if token.lower() not in _ALLOWED_BARE_TOKENS:
            raise QueryExtractionError(
                f"Query concatenates the Java expression {token!r} whose "
                "value is unknown at analysis time. Paste the resolved "
                "query (or use the IDE plugin, which resolves constants)."
            )


def _looks_like_java_concat(text: str) -> bool:
    """True when the text is ``"…" + "…"`` style concatenation."""
    literals = _JAVA_STRING.findall(text)
    if not literals:
        return False
    stripped = _JAVA_STRING.sub("", text)
    # After removing the literals only '+', whitespace, annotation tokens
    # and punctuation should remain. SQL with double-quoted identifiers
    # (``SELECT "col" FROM t``) leaves keywords behind → not Java concat.
    if re.fullmatch(r"[\s+()@A-Za-z=,_]*", stripped) is None:
        return False
    # Accept: explicit concatenation, an annotation wrapper, or the whole
    # input being a single quoted literal (someone pasted with quotes).
    return (
        "+" in stripped
        or _QUERY_ANNOTATION.search(text) is not None
        or stripped.strip() == ""
    )
