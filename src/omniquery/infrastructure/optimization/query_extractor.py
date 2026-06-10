"""Normalization of developer-pasted queries.

Developers rarely paste clean SQL/HQL: the typical input is a Java
``@Query`` annotation with multi-line string concatenation::

    @Query("SELECT a FROM entity b where a.id in ( \\n"
         + "  SELECT a.id \\n"
         + "  FROM entity a \\n"
         + "  WHERE a.pr = :pr \\n"
         + ")")

``extract_query_text`` turns that into one canonical single-line query.
The IntelliJ plugin does the same via PSI; this backend path is the
fallback for raw CLI/HTTP input.
"""

from __future__ import annotations

import re

# String literal inside the Java source, honouring escaped quotes.
_JAVA_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
# @Query( ... ) wrapper, optionally with value=/nativeQuery= attributes.
_QUERY_ANNOTATION = re.compile(
    r"@(?:Query|NamedQuery)\s*\(", re.IGNORECASE
)
# JPA positional parameters: ?1, ?2 …  (sqlglot cannot parse bare ?N).
_POSITIONAL_PARAM = re.compile(r"\?(\d+)")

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

    Handles, in order:
    1. ``@Query(...)`` wrappers — drops the annotation syntax.
    2. Java string concatenation — every ``"…"`` fragment is joined.
    3. Escape sequences — ``\\n``/``\\t`` become spaces, ``\\"`` a quote.
    4. JPA positional parameters — ``?1`` becomes ``:p1`` so the SQL
       parser and the EXPLAIN binder treat them like named params.
    5. Whitespace — collapsed to single spaces.

    Plain SQL passes through untouched (besides whitespace collapsing),
    so callers can run every input through this function unconditionally.
    """
    text = raw.strip()

    # When the input looks like Java source (annotation or concatenated
    # string fragments), stitch the literals together. A single pair of
    # wrapping quotes with no '+' also lands here harmlessly.
    if _QUERY_ANNOTATION.search(text) or _looks_like_java_concat(text):
        fragments = _JAVA_STRING.findall(text)
        if fragments:
            text = "".join(fragments)

    for escape, replacement in _ESCAPES.items():
        text = text.replace(escape, replacement)

    text = _POSITIONAL_PARAM.sub(r":p\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_java_concat(text: str) -> bool:
    """True when the text is ``"…" + "…"`` style concatenation."""
    # Two or more string literals separated by '+' is the signature; a
    # lone quoted literal is also accepted to strip the quotes.
    literals = _JAVA_STRING.findall(text)
    if not literals:
        return False
    stripped = _JAVA_STRING.sub("", text)
    # After removing the literals only +, whitespace and the optional
    # annotation/parens should remain for this to be a concat expression.
    return re.fullmatch(r"[\s+()@A-Za-z=,]*", stripped) is not None
