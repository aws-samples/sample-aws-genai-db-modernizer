# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Literal redaction of collected SQL text (#1625).

MySQL (``DIGEST_TEXT``) and PostgreSQL (``pg_stat_statements``) hand the collector
query text the database has already normalised: ``?`` and ``$1`` stand where the
values were. SQL Server keeps the text of one real execution per ``query_hash``,
Oracle's ``SQL_FULLTEXT`` is the text as sent, and a Db2 collection, a Performance
Insights text or a hand-edited file can hold literals too. So every query text is
redacted here, deterministically and in the source dialect, before anything stores
it: the same privacy rule as #387, which stopped the collectors reading table rows.

:func:`redact_literals` (query text) replaces each value with the engine's own kind
of placeholder: ``?`` (MySQL, MariaDB, SQL Server, Db2, an unknown engine), ``:n``
(Oracle) or ``$n`` (PostgreSQL), numbered after the highest the text already holds.
What is a value:

- string literals in the dialect's forms (:mod:`src.shared.sql_spans`: doubled quotes,
  ``N'...'``, ``X'...'`` and the other prefixes, ``E'...'``, Oracle ``q'[...]'``,
  a dollar-quoted constant such as ``$q$Jane$q$``), and the typed date literals ``DATE '...'``, ``TIME '...'``,
  ``TIMESTAMP '...'`` as a whole;
- numbers, and SQL Server's binary (``0x...``) and money (``$19.99``) literals.

A string written with a prefix keeps its form, so it reads as the literal it was: an
``X'...'`` or ``B'...'`` binary or bit string is zeroed (``X'00'``; sqlglot reads no
``X'...'``), and any other (``N'...'``, Db2's ``G'...'``, ``U&'...'``, a MySQL charset
introducer) and every other quote form (MySQL's ``"..."``, ``E'...'``, ``q'[...]'``)
becomes ``'?'`` in its own quotes (``N'?'``).

What is kept, because it is structure the routing parser reads and holds no value:

- a number that is a row limit or offset (``TOP``, ``LIMIT``, ``OFFSET``, ``FETCH
  FIRST``/``NEXT``, ``ROWNUM <=``, ``n ROWS``, ``n PERCENT``), a lock wait (``FOR
  UPDATE WAIT 5``), a sample size (``SAMPLE (10)``, ``SEED (42)``), an ``NTILE`` count,
  a window frame bound, an ``ORDER BY``/``GROUP BY`` position, a type's size
  (``varchar(40)``, ``decimal(10, 2)``), ``COUNT(1)``, a lone ``SELECT 1`` and a query
  hint's number. A kept number is a size, never a value: an integer of at most nine
  digits (a type size at most five; ``SELECT n`` and ``COUNT(n)`` only 0 or 1), so a
  card number in any of those places is redacted;
- a string with no letter or digit (``'%'``, ``''``, ``','``), a column alias
  (``AS 'Total'``), a JSON path (``'$.a.b'``) and a date function's date part or
  format (``date_trunc('day', ...)``, ``TO_CHAR(d, 'YYYY-MM')``);
- the shape of a pattern: a ``LIKE``/``ILIKE``/``SIMILAR TO``/regular-expression
  operand, a string with a ``%`` wildcard and a ``REGEXP_*`` argument keep their
  quotes, wildcards and punctuation, with each run of letters and digits written
  ``x`` and an e-mail address ``?`` (``'%Jane Doe%'`` becomes ``'%x x%'``,
  ``'%jane@example.com%'`` becomes ``'%?%'``), so a leading wildcard, a prefix or a
  word search reads as it did;
- code: a PostgreSQL dollar-quoted ``DO`` block or routine body (and, inside one, a
  dollar-quoted statement) and the dynamic SQL string of ``EXEC``,
  ``EXECUTE [IMMEDIATE]`` or ``sp_executesql`` are redacted as SQL in their own right,
  and keep their quotes (the write gate reads them as code); inside a PostgreSQL body,
  a string that is itself a statement is code too, and any other becomes ``'?'``. Such
  a string, escaped again, that would read back as another string (one ending in a
  backslash) becomes ``'?'`` in its own quotes, so redacting it again changes nothing
  (#2636). A
  PL/Python or PL/v8 ``$`` body (the routine language the collection records, or a
  ``LANGUAGE`` the text names) also quotes strings with ``"``, backticks and triple
  quotes, so each of those is masked too, whole where it runs into SQL's own spans
  (#2540). Its comments and JavaScript regular expression literals are read as the
  language reads them, so a quote in one opens no string, and a body written as a
  single-quoted string (``AS '...'``) is read the same way (#2637). PL/JS is read as
  PL/v8 is. A body in PL/Java or another procedural language (PL/Perl, PL/Tcl, PL/Lua,
  PL/R, ...) quotes strings in forms redaction does not read, so it is one value, masked
  whole; its language is the routine's recorded one, or with none the text's own
  ``LANGUAGE`` clause, never a comment (#2638);
- names: quoted identifiers are never touched; neither are bind variables
  (``@p1``, ``:id``, ``$1``, ``?``).

Comments are not values, but they can hold one (:func:`redact_comment`, which also
redacts each query tag read from a comment): each value the repository's own credential
rules flag (:func:`src.shared.secret_scan.credential_spans`: an AWS access key id, a
key-name pair such as ``password: ...``, a bearer or other known token format, a bare
secret key, a public IP address; #2234), an e-mail address (``%40``-encoded too) and a
run of nine or more digits (a card, account or phone number) become ``?``
(:func:`scrub_comment`), keeping any ``/*`` or ``*/`` inside it (a MySQL executable
comment is code, and only the known token formats in it are masked), and in a comment that is not a sqlcommenter tag every run
of text between two quotes becomes ``?``, whether or not the quotes pair as a string
(an apostrophe, ``don't``, would otherwise pair with a value's opening quote), so
sqlcommenter keys and values and endpoint names stay readable. Other plain words are kept: a name written in a comment is not found. A line
comment that runs to the end of the text is the rest of the statement on the SQL
Server and Oracle collections, which put each statement on one line, so its content
is redacted as SQL, then scrubbed, keeping its bind parameters. An unterminated string (a text cut at a length cap) keeps its
opening quote and loses the rest.

:func:`redact_definition` does the same for a view, procedure or trigger definition,
with two differences: a string keeps its own quotes and becomes ``'?'`` (a gap rule
reads the quote form, ``relational_gaps``), and numbers are kept: in code they are
sizes, flags and loop bounds far more often than values.

Redaction fails closed on the source's string settings (#1482). Whether a ``\\``
escapes a quote depends on a setting (MySQL's ``NO_BACKSLASH_ESCAPES``, PostgreSQL's
``standard_conforming_strings``), and the one a statement ran under can differ from the
one the collection reports: an application's session sets its own ``sql_mode``, a
routine keeps the mode it was created with. So a text is read both ways, and every
character either reading puts inside a string or a comment is masked: where the two
readings agree on a span, it is redacted as that span; where they disagree, the whole
run they disagree on is one value (``?``, or ``'?'`` in a definition). The reported
settings (``sql_spans.SpanSettings``, the collection's own for a whole collection) only
choose which reading names a span both readings agree on; they never shrink what is
masked. Db2 has no such setting and reads a backslash as an ordinary character. Its
text is read that way and the unknown engine's way, with ``\\`` an escape, and masked
by the same rule (#2537, #2632).

A newer reading never shows a character the redaction before it masks (the maintainer
decision on #2539, #2635). That redaction is :mod:`src.tools.sql.redact_baseline`, a
pinned copy of it: a text no newer reading applies to is redacted by it alone, and any
other is redacted both ways and traced, and every character the baseline masks is
masked in the result too (:func:`_union`). A text whose comments nest too deep to read
(each comment read as code is read in its own call) is masked whole, one value (#2643).

Text the database already normalised has nothing left to replace and comes back
unchanged, and redacting redacted text changes nothing (``redact(redact(t)) ==
redact(t)``). :func:`src.tools.sql.normalize.literal_shape` is not reused for the
stored text: it upper-cases names, drops comments and collapses ``IN`` lists, which
is right for grouping variants and wrong for a text the parser reads again.
"""

from __future__ import annotations

import re
import string
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from threading import Lock
from typing import Any

from src.contracts import collector_output as _collector_output
from src.shared.secret_scan import credential_spans, token_format_spans
from src.shared.sql_comments import block_comments_nest
from src.shared.sql_spans import (
    DB2_LITERALS_AND_COMMENTS,
    Grammar,
    SpanSettings,
    active_span_settings,
    is_alternative_quote,
    literals_and_comments_for,
    opens_routine_body,
    span_dialect,
    span_settings,
    span_settings_of,
    spans,
    with_span_settings,
)
from src.tools.sql import redact_baseline as _baseline

__all__ = [
    "collector_output_engine",
    "redact_collector_output",
    "redact_comment",
    "redact_definition",
    "redact_literals",
    "redact_raw_collection",
    "raw_collection_settings",
    "redact_values",
    "scrub_comment",
]

# Anything that could be a literal or a comment: text with none comes back as it is.
_MAYBE_LITERAL_RE = re.compile(r"['\"\d$#]|--|/\*")

# What can follow a number token: ``.digits`` fragments, each with its own exponent.
# The token takes all of them, so no digit of a literal survives beside a placeholder
# (``0x1F.1``, ``1.5e3.2``); a placeholder never starts a second number (#1715).
_NUMBER_TAIL = r"(?:\.\d+(?:[eE][+-]?\d+)?[fFdD]?)*"
_START = r"(?<![\w$#:.@])"


def _digits(digit: str, *, separators: bool) -> str:
    return rf"{digit}+(?:_{digit}+)*" if separators else rf"{digit}+"


def _token(body: str, *, strict: bool) -> re.Pattern[str]:
    """``body`` as a token. Strict (MySQL): it ends at a non-word. Otherwise the whole
    token is taken first, and a glued word is left to the text after it; where a ``$`` or
    ``#`` follows, the shorter strict reading main always had applies (the number before
    the ``.``), so no digit that was redacted before is kept."""
    if strict:
        return re.compile(_START + body + r"(?![\w$#])", re.UNICODE)
    return re.compile(_START + "(?:(?>" + body + r")(?![$#])|" + body + r"(?![\w$#]))", re.UNICODE)


def _number_patterns(dialect: str) -> tuple[re.Pattern[str], ...]:
    """The number, hex, binary and octal token patterns of one dialect.

    MySQL keeps the strict reading: a number glued to a word (``1_000``, ``4abc``) is a
    name there, since an identifier may start with digits, and ``0o17`` is no literal.

    Every other engine reads a number glued to a word as a number plus an alias
    (SQL Server, Db2, Oracle and PostgreSQL 14 and earlier), so the numeric prefix is
    the literal and the digits of the alias after it would leak: the token ends where
    the number does (``4111111111111111abc`` is a placeholder and ``abc``) and takes ``_`` digit groups
    (``4111_1111_1111_1111``). PostgreSQL 16 reads those groups, ``0o17``, ``0b101`` and
    ``0xFFFF_FFFF`` as one literal. Redacting them on every PostgreSQL version, and on
    the engines with no such literal, only drops an alias, so it is safe (#1715).
    """
    strict = dialect == "mysql"
    sep = not strict
    dec = _digits(r"\d", separators=sep)
    num = (
        rf"(?:{dec}(?:\.{dec})*\.?|\.{dec}(?:\.{dec})*)(?:[eE][+-]?{dec})?" r"(?:[fFdD](?!\w))?"
        if sep
        else r"(?:\d+(?:\.\d+)*\.?|\.\d+(?:\.\d+)*)(?:[eE][+-]?\d+)?[fFdD]?"
    )
    tail = rf"(?:\.{dec}(?:[eE][+-]?{dec})?(?:[fFdD](?!\w))?)*" if sep else _NUMBER_TAIL

    def token(body: str) -> re.Pattern[str]:
        return _token(body, strict=strict)

    hexa = rf"0[xX]{_digits('[0-9A-Fa-f]', separators=sep)}{tail}"
    # Any digit, not only the valid ones: ``0b102`` reads as ``0 AS b102`` on the engines
    # that glue, and a digit left behind next to the placeholder would be redacted by a
    # second pass.
    # (MySQL's ``0b`` is lower case only: ``0B101`` is a name there.)
    binary = rf"0[bB]{_digits(r'\d', separators=True)}{tail}" if sep else rf"0b[01]+{tail}"
    octal = rf"0[oO]{_digits(r'\d', separators=sep)}{tail}"
    patterns = [token(num + tail), token(hexa), token(binary)]
    if not strict:
        patterns.append(token(octal))
    return tuple(patterns)


_NUMBER_PATTERNS = {
    dialect: _number_patterns(dialect)
    for dialect in ("mysql", "postgresql", "sqlserver", "oracle", "db2")
}

# SQL Server's money literal (``$1984.37``): the ``$`` is part of the value. It ends like a
# number token (``$1.5x`` is ``?`` and a word; ``$4111_1111`` takes its groups).
_MONEY_RE = _token(
    r"\$\s?[+-]?(?:\d+(?:_\d+)*(?:\.(?:\d+(?:_\d+)*)?)?|\.\d+(?:_\d+)*)(?:[eE][+-]?\d+(?:_\d+)*)?"
    + r"(?:\.\d+(?:_\d+)*(?:[eE][+-]?\d+(?:_\d+)*)?(?:[fFdD](?!\w))?)*",
    strict=False,
)
# A kept number is a size, never a value: at most this many digits (a card, account
# or phone number is longer), a type size at most five, ``SELECT n`` and ``COUNT(n)``
# only 0 or 1.
_MAX_KEPT_DIGITS = 9
_MAX_TYPE_SIZE_DIGITS = 5
_SMALL_INTEGER_RE = re.compile(r"\d+")
# A number kept for what comes before it (read on the code with literals blanked):
# a row limit, offset, lock wait, sample size, bucket count or hint.
_KEEP_BEFORE_RE = re.compile(
    r"(?:\b(?:TOP|LIMIT|OFFSET|FETCH\s+(?:FIRST|NEXT)|MAXDOP|MAXRECURSION|FAST"
    r"|QUERYTRACEON|WAIT|ROWNUM\s*(?:<=?|=))\s*\(?"
    r"|\b(?:SAMPLE(?:\s+BLOCK)?|SEED|NTILE)\s*\("
    r"|\bLIMIT\s+\d+\s*,)\s*$",
    re.IGNORECASE,
)
# ... a type's size.
_TYPE_SIZE_BEFORE_RE = re.compile(
    r"\b(?:N?VARCHAR2?|N?CHAR|VARGRAPHIC|GRAPHIC|VARBINARY|BINARY|DEC(?:IMAL)?|NUMERIC"
    r"|NUMBER|DECFLOAT|FLOAT|REAL|DATETIME2|DATETIMEOFFSET|TIME|TIMESTAMP|RAW|BIT|N?CLOB"
    r"|BLOB|DBCLOB|UROWID|INTERVAL\s+\w+|TO\s+SECOND)\s*\(\s*(?:\d+\s*,\s*)?$",
    re.IGNORECASE,
)
# ... and for what comes after it.
_KEEP_AFTER_RE = re.compile(r"\s*\)?\s*(?:ROWS?|PERCENT|PRECEDING|FOLLOWING)\b", re.IGNORECASE)
# ``COUNT(1)`` and ``SELECT 1``: the number must stand alone there.
_ALONE_BEFORE_RE = re.compile(r"(?:\bCOUNT\s*\(|\bSELECT\s+(?:DISTINCT\s+)?)\s*$", re.IGNORECASE)
_COUNT_ALONE_AFTER_RE = re.compile(r"\s*\)")
_SELECT_ALONE_AFTER_RE = re.compile(r"\s*(?:\bFROM\b|\bUNION\b|\)|;|$)", re.IGNORECASE)
_COUNT_BEFORE_RE = re.compile(r"\bCOUNT\s*\(\s*$", re.IGNORECASE)
# ``ORDER BY 1, 2`` / ``GROUP BY 2``: positions, structure (the rule ``literal_shape`` keeps).
_ORDER_ITEM = r"[\w.\"$#\[\]]+(?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?"
_ORDERING_RE = re.compile(
    r"\b(?:ORDER|GROUP)\s+(?:SIBLINGS\s+)?BY\s+"
    + _ORDER_ITEM
    + r"(?:\s*,\s*"
    + _ORDER_ITEM
    + r")*",
    re.IGNORECASE,
)

# A string's prefix, written right against its quote: national, hex, bit, Db2 graphic
# and Unicode forms, a MySQL charset introducer.
_PREFIX_RE = re.compile(r"(?<![\w$#@])(?:N|X|B|BX|GX|UX|G|U&|_[A-Za-z0-9]+)$", re.IGNORECASE)
# How many output pieces back a typed literal's keyword is looked for (it sits in the
# code piece just before the literal, or a comment or two before that).
_TYPED_TAIL_PIECES = 4
_TYPED_LITERAL_RE = re.compile(r"\b(?:DATE|TIME|TIMESTAMP)\s*$", re.IGNORECASE)
_ALIAS_RE = re.compile(r"\bAS\s*$", re.IGNORECASE)
_DYNAMIC_SQL_RE = re.compile(
    r"\b(?:EXEC(?:UTE)?(?:\s+IMMEDIATE)?|SP_EXECUTESQL)\s*\(?\s*$", re.IGNORECASE
)
# A pattern operand: right after a pattern operator, or after a concatenation that
# started there (``LIKE '%' + @t + 'abc'``).
_STOP_WORDS = (
    "AND|OR|NOT|WHEN|THEN|ELSE|END|ON|WHERE|AS|IS|IN|BETWEEN|ESCAPE|SELECT|FROM|SET|"
    "VALUES|HAVING|GROUP|ORDER|LIMIT|UNION|JOIN|CASE"
)
_PATTERN_CONTEXT_RE = re.compile(
    r"(?:\b(?:NOT\s+)?(?:I?LIKE|SIMILAR\s+TO|REGEXP|RLIKE)|!?~\*?)"
    r"(?>\s+|\+|\|\||\(|,|\?|(?!(?:" + _STOP_WORDS + r")\b)[@:$#]?[\w.]++)*+$",
    re.IGNORECASE,
)
_PATTERN_FUNCTIONS = frozenset(
    {
        "regexp_like",
        "regexp_substr",
        "regexp_instr",
        "regexp_replace",
        "regexp_count",
        "regexp_matches",
        "regexp_split_to_table",
        "regexp_split_to_array",
        "patindex",
    }
)
# A JSON path (``'$.a.b'``, ``'lax $[0]'``): where a value sits, never the value.
_JSON_PATH_RE = re.compile(
    r"^\s*(?:(?:lax|strict)\s+)?\$(?:[.\[][\w.\[\]*\"]*)?\s*$", re.IGNORECASE
)
# A date part or a date format of a date function (``date_trunc('day', ...)``,
# ``TO_CHAR(d, 'YYYY-MM')``): how a date is cut or written, never a value.
_DATE_FUNCTIONS = frozenset(
    {
        "date_trunc",
        "date_part",
        "date_bin",
        "trunc",
        "round",
        "to_char",
        "to_date",
        "to_timestamp",
        "date_format",
        "str_to_date",
        "strftime",
        "format",
        "datename",
        "datepart",
        "dateadd",
        "datediff",
        "timestampadd",
        "timestampdiff",
        "extract",
    }
)
_DATE_PART = (
    r"(?:MICROSECONDS?|MILLISECONDS?|SECONDS?|MINUTES?|HOURS?|DAYS?|WEEKS?|MONTHS?|QUARTERS?"
    r"|YEARS?|DECADES?|CENTURY|CENTURIES|MILLENNIUM|MILLENNIA|DOW|DOY|EPOCH|ISODOW|ISOYEAR"
    r"|YYYY|YYY|YY|Y|IYYY|IY|RRRR|RR|MONTH|MON|MM|DDD|DD|DY|D|HH24|HH12|HH|MI|SS|SSSSS|FF\d?"
    r"|AM|PM|A\.M\.|P\.M\.|Q|WW|IW|W|J|TZH|TZM|TZR|TZD|SYYYY|FM|FX|TH|SP|%[A-Za-z])"
)
_DATE_FORMAT_RE = re.compile(
    r"^\s*" + _DATE_PART + r"(?:[\s\-/:.,_T]*" + _DATE_PART + r")*[\s\-/:.,]*$", re.IGNORECASE
)
# A ``%``-token format (MySQL's ``DATE_FORMAT``, ``strftime``): its digits are text.
_PERCENT_FORMAT_RE = re.compile(r"^(?=.*%[A-Za-z])(?:%[A-Za-z]|[\s\-/:.,_T0-9])+$")
_FUNCTION_NAME_RE = re.compile(r"([A-Za-z_][\w$#]*)\s*$")
_WORD_RUN_RE = re.compile(r"[^\W_]+")
# The quote's context is read from at most this many characters before it.
_CONTEXT = 200

# Comment values: an e-mail address (sqlcommenter URL-encodes the ``@``) and a run of
# nine or more digits, single spaces or dashes allowed between them.
# Both are linear in the text: every quantifier is bounded or possessive, and a digit
# run is found once, as a whole, then cut into its single-separator parts.
_EMAIL_RE = re.compile(r"[\w.+-]{1,64}(?:@|%40)[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}", re.UNICODE)
_DIGIT_RUN_RE = re.compile(r"(?<![\w])\d[\d -]*+")
_DIGIT_PART_RE = re.compile(r"\d(?:[ -]?\d)*+")


def _long_digit_runs(text: str) -> str:
    out: list[str] = []
    last = 0
    for run in _DIGIT_RUN_RE.finditer(text):
        for part in _DIGIT_PART_RE.finditer(text, run.start(), run.end()):
            end = part.end()
            digits = sum(ch.isdigit() for ch in part.group())
            # The run must not go on as a word (``123456789abc`` is a name).
            if digits >= 9 and not (end < len(text) and (text[end].isalnum() or text[end] == "_")):
                out.append(text[last : part.start()])
                out.append("?")
                last = end
    out.append(text[last:])
    return "".join(out)


# An executable comment's leading version number (``/*!50000``, ``/*!800001``).
_VERSION_RE = re.compile(r"\d{0,6}")
# A bind parameter (``?``, ``$1``, ``%s``, ``:name``, ``@name``): no value, in code.
_BIND_VALUE_RE = re.compile(r"\?|\$\d+|%s|[:@][A-Za-z_][\w$#]*")


def _merged(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """``spans`` sorted, overlapping ones joined."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _credentials_masked(
    text: str,
    spans: list[tuple[int, int]] | None = None,
    *,
    code: bool = False,
    source_engine: str | None = None,
) -> str:
    """``text`` with each credential value the repository's own rules flag
    (:func:`src.shared.secret_scan.credential_spans`, or the ``spans`` given) replaced
    by ``?``. A ``/*`` or ``*/`` inside a flagged value is kept: a nested comment's
    markers never change, so the SQL around the comment reads the same (#2234). With
    ``code`` (text read as SQL), a flagged value that is a bind parameter is kept."""
    if spans is None:
        # Comment text is not read by the engine, so the dialect's reading never masks
        # less than the longer one (#2595).
        spans = credential_spans(text, source_engine)
        if source_engine:
            spans = _merged(spans + credential_spans(text))
    if code:
        spans = [(a, b) for a, b in spans if not _BIND_VALUE_RE.fullmatch(text[a:b].rstrip("),;"))]
    if not spans:
        return text
    marker = [False] * len(text)
    for i in range(len(text) - 1):
        if text[i : i + 2] in ("/*", "*/"):
            marker[i] = marker[i + 1] = True
    out: list[str] = []
    last = 0
    for start, end in spans:
        out.append(text[last:start])
        i = start
        while i < end:
            if marker[i]:
                out.append(text[i])
                i += 1
                continue
            while i < end and not marker[i]:
                i += 1
            out.append("?")
        last = end
    out.append(text[last:])
    return "".join(out)


# Masking one value can join what is left into another: the scrub repeats until
# nothing changes (each pass only masks more; the bound is a guard).
_SCRUB_PASSES = 4


def scrub_comment(text: str, *, code: bool = False, source_engine: str | None = None) -> str:
    """``text`` (a comment, or a tag read from one) with each credential value the
    repository's own rules flag (#2234), each e-mail address and each run of nine or
    more digits replaced by ``?``. With ``code`` (the rest of a one-line statement, read
    as SQL), a flagged value that is a bind parameter (``= @ApiKey``) is kept.
    ``source_engine``: the SQL dialect its quotes are read in (#2262). Idempotent."""
    for _ in range(_SCRUB_PASSES):
        again = _scrubbed_once(text, code, source_engine)
        if again == text:
            break
        text = again
    return text


def _scrubbed_once(text: str, code: bool = False, source_engine: str | None = None) -> str:
    text = _credentials_masked(text, code=code, source_engine=source_engine)
    if "@" not in text and "%40" not in text and not any(c.isdigit() for c in text):
        return text
    if "@" in text or "%40" in text:
        text = _EMAIL_RE.sub("?", text)
    return _long_digit_runs(text)


def redact_literals(
    text: str, source_engine: str | None, settings: SpanSettings | None = None
) -> str:
    """Query text with its literal values replaced by placeholders (module docstring).
    ``settings`` are the source's string settings, by default the active ones."""
    if not text or not _MAYBE_LITERAL_RE.search(text):
        return text
    return _redacted(text, _engine(source_engine), "query", settings)


def redact_definition(
    text: str,
    source_engine: str | None,
    settings: SpanSettings | None = None,
    *,
    language: str | None = None,
) -> str:
    """A view, procedure or trigger definition with each string literal's value
    replaced by ``?`` inside its own quotes; numbers are kept (module docstring).
    ``settings`` are the source's string settings, by default the active ones.
    ``language``: the routine's language as the collection records it (``PLPYTHON3U``),
    read with any ``LANGUAGE`` the text names (#2540, #2638)."""
    if not text or not _MAYBE_LITERAL_RE.search(text):
        return text
    return _redacted(
        text,
        _engine(source_engine),
        "definition",
        settings,
        _pl_language(language),
        _opaque_language(language) if language else None,
    )


def redact_comment(text: str, source_engine: str | None) -> str:
    """A comment's text, or a query tag read from one (``QueryPattern.query_tags``).

    A sqlcommenter tag, a comment that is nothing but comma-separated ``key='value'``
    pairs with URL-encoded keys (the sqlcommenter specification), keeps its keys and values, which name code, less any e-mail address or long digit
    run (:func:`scrub_comment`); in any other comment, every run of text between two
    quotes is written ``?`` too (``don't 'Jane'`` becomes ``don'?'?'``). Idempotent.
    """
    if not text:
        return text
    if _SQLCOMMENTER_RE.fullmatch(text.strip()):
        return scrub_comment(text, source_engine=source_engine)
    return scrub_comment(_quoted_runs_redacted(text), source_engine=source_engine)


_QUOTE_RE = re.compile(r"['\"]")
# A sqlcommenter comment: only ``key='value'`` pairs, comma-separated, each key
# URL-encoded (no space, quote or ``:``) and each ``'`` in a value escaped as ``\'``.
_SQLCOMMENTER_PAIR = r"[A-Za-z0-9_.~%-]+='(?:[^'\\]|\\.)*+'"
_SQLCOMMENTER_RE = re.compile(_SQLCOMMENTER_PAIR + r"(?:," + _SQLCOMMENTER_PAIR + r")*+")


def _quoted_runs_redacted(text: str) -> str:
    """``text`` with every run between two quotes that holds a letter or digit written
    ``?``. Every run, not only a well-formed string: an apostrophe (``don't``) would
    pair with a value's opening quote and leave the value out of the string."""
    quotes = [m.start() for m in _QUOTE_RE.finditer(text)]
    if len(quotes) < 2:
        return text
    out = [text[: quotes[0] + 1]]
    for here, there in zip(quotes, quotes[1:], strict=False):
        run = text[here + 1 : there]
        out.append("?" if any(ch.isalnum() for ch in run) else run)
        out.append(text[there])
    out.append(text[quotes[-1] + 1 :])
    return "".join(out)


def _engine(source_engine: str | None) -> str:
    return (source_engine or "").strip().lower()


class _SizeBoundCache:
    """The last redactions, by text, bounded by the characters they hold (collected
    text included), not by their count: a long-lived process keeps at most
    ``max_chars`` of it. A text longer than ``max_chars // 8`` is not kept."""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        # (text, engine, mode, settings): the text first, the size counted on it.
        self._items: OrderedDict[tuple[Any, ...], str] = OrderedDict()
        self._chars = 0
        self._lock = Lock()

    def get(self, key: tuple[Any, ...]) -> str | None:
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: tuple[Any, ...], value: str) -> None:
        size = len(key[0]) + len(value)
        if size > self.max_chars // 8:
            return
        with self._lock:
            if key in self._items:
                return
            self._items[key] = value
            self._chars += size
            while self._chars > self.max_chars:
                (text, *_), old = self._items.popitem(last=False)
                self._chars -= len(text) + len(old)

    @property
    def chars(self) -> int:
        return self._chars


_CACHE = _SizeBoundCache(max_chars=8_000_000)
# The most passes a text is redacted again to reach a fixed point (``_redacted``).
_MAX_PASSES = 4


def _redacted(
    text: str,
    engine: str,
    mode: str,
    settings: SpanSettings | None,
    pl: bool = False,
    opaque: bool | None = None,
) -> str:
    """One text redacted, cached (:class:`_SizeBoundCache`): a job reads its collector
    output many times, and every read redacts it (:func:`redact_collector_output`)."""
    settings = settings or active_span_settings()
    # A routine's text whose recorded language is read apart is keyed apart (#2540, #2638).
    key: tuple[Any, ...] = (text, engine, mode, settings)
    if pl or opaque is not None:
        key = (*key, pl, opaque)
    cached = _CACHE.get(key)
    if cached is None:
        cached = _redacted_or_none(text, engine, mode, settings, pl, opaque)
        if cached is None:
            # Not cached: whether the stack runs out depends on the caller's depth (#2643).
            return _all_masked(mode)
        _CACHE.put(key, cached)
    return cached


def _redacted_uncached(
    text: str,
    engine: str,
    mode: str,
    settings: SpanSettings,
    pl: bool = False,
    opaque: bool | None = None,
) -> str:
    """One text redacted: main's redaction (:mod:`src.tools.sql.redact_baseline`), and
    for a text a newer reading reads differently, the union of the two (:func:`_union`).
    ``pl``: the collection records the routine's language as PL/Python, PL/v8 or PL/JS;
    ``opaque``: as another procedural language, whose bodies are masked whole (#2638), or
    ``None`` where no language is recorded and the text's own clause decides. A
    text too deeply nested to read is masked whole (:func:`_redacted_or_none`)."""
    out = _redacted_or_none(text, engine, mode, settings, pl, opaque)
    return _all_masked(mode) if out is None else out


def _redacted_or_none(
    text: str,
    engine: str,
    mode: str,
    settings: SpanSettings,
    pl: bool = False,
    opaque: bool | None = None,
) -> str | None:
    """:func:`_redacted_uncached`, or ``None`` where the text is too deeply nested to
    read."""
    postgresql = span_dialect(engine) == "postgresql"
    pl = postgresql and (
        pl or any(_pl_language(name) for name in _clause_languages(text, settings, loose=True))
    )
    # A recorded language decides whether the bodies are masked whole; with none, the
    # text's own clause does, never a comment or a body (#2638). Either only ever turns
    # masking on.
    opaque = postgresql and (
        opaque
        if opaque is not None
        else any(_opaque_language(name) for name in _clause_languages(text, settings))
    )
    try:
        if not (opaque or _reads_more(engine, pl, text)):
            return _baseline._redacted_uncached(text, engine, mode, settings)
        return _union(text, engine, mode, settings, pl, opaque)
    except RecursionError:
        # A comment redacted as code (a MySQL executable comment, a line comment that runs
        # to the end, a cut block comment) holds the next one, and each is read in its own
        # call: hundreds nested run out of stack in either pass. Such a text is one value,
        # masked whole, and the collection goes on (#2643).
        return None


def _reads_more(engine: str, pl: bool, text: str) -> bool:
    """Whether a newer reading than main's applies to a text of ``engine``: Db2's own
    reading of a backslash (#2537), a PL/Python or PL/v8 body's strings (#2540), or a
    string redacted as SQL and escaped again (dynamic SQL, a statement in a body) that
    can read back another way, which takes a backslash (#2636)."""
    if engine == "db2" or pl:
        return True
    return "\\" in text and (
        _DYNAMIC_SQL_WORD_RE.search(text) is not None
        or (span_dialect(engine) == "postgresql" and _DOLLAR_OPENER_RE.search(text) is not None)
    )


# What every word that opens a dynamic SQL string (``_DYNAMIC_SQL_RE``) holds, anywhere
# in a text: read loosely, so one a number is glued to (``1EXECUTE``, which reads as a
# word of its own once the number is redacted) counts.
_DYNAMIC_SQL_WORD_RE = re.compile(r"exec", re.IGNORECASE)


# The most rounds :func:`_union` masks more in before it masks the whole text.
_UNION_ROUNDS = 8


def _union(
    text: str,
    engine: str,
    mode: str,
    settings: SpanSettings,
    pl: bool = False,
    opaque: bool = False,
) -> str:
    """``text`` redacted with the newer readings, never showing a character main's
    redaction masks (the maintainer decision on #2539, #2635).

    Main's redaction (:mod:`src.tools.sql.redact_baseline`, pinned) is the baseline. The
    same text is redacted here twice, tracing which character of ``text`` each output
    character shows: once the baseline's way, which must give exactly the baseline's
    output, and once with the newer readings. Where the second shows a character the
    first does not (verbatim, or in a rewritten comment or pattern the first rewrote
    otherwise), that character is masked too and the text redacted again, until nothing
    the baseline masks shows. A trace that does not give the baseline's output, or a
    text still not settled after :data:`_UNION_ROUNDS` rounds, is masked whole."""
    expected = _baseline._redacted_uncached(text, engine, mode, settings)
    base = _traced(_Redactor(engine, mode, settings, readings=False), text)
    if base.s != expected:
        return _all_masked(mode)
    forced: frozenset[int] = frozenset()
    for _ in range(_UNION_ROUNDS):
        new = _traced(_Redactor(engine, mode, settings, pl=pl, opaque=opaque, forced=forced), text)
        shown = _shown_beyond(new, base)
        if not shown:
            return new.s
        forced |= shown
    return _all_masked(mode)


def _all_masked(mode: str) -> str:
    return "?" if mode == "query" else "'?'"


def _traced(redactor: _Redactor, text: str) -> _T:
    """One text redacted, traced. Where the readings disagreed, a tail was cut or a
    comment rewritten, the text is redacted again until nothing changes, so redacting
    stays idempotent even where masking one run exposes another (a text cut inside nested
    comments). Each pass only masks more; the bound is a guard. Otherwise the redaction is
    the one reading's, which is idempotent, so no pass confirms it."""
    out = redactor.redact(text, tuple(range(len(text))))
    for _ in range(_MAX_PASSES):
        if not redactor.disagreed:
            break
        again = redactor.redact(out.s, out.p)
        if again.s == out.s:
            break
        out = again
    return out


def _shown_beyond(new: _T, base: _T) -> frozenset[int]:
    """The characters of the text ``new`` shows and ``base`` does not: one ``new`` shows
    verbatim that ``base`` does not show verbatim, and those of each rewritten piece
    (a comment, a pattern) ``new`` shows that ``base`` does not show the same way."""
    kept = {p for p in base.p if isinstance(p, int)}
    shown = {p for p in new.p if isinstance(p, int) and p not in kept}
    base_groups = set(_group_texts(base))
    for group, chars in _group_texts(new):
        if (group, chars) not in base_groups:
            shown |= group
    return frozenset(shown)


def _group_texts(traced: _T) -> list[tuple[frozenset[int], str]]:
    """Each rewritten piece of ``traced``: the characters it covers, and what it shows."""
    chars: dict[int, list[str]] = {}
    covered: dict[int, frozenset[int]] = {}
    for ch, p in zip(traced.s, traced.p, strict=True):
        if isinstance(p, _Group):
            chars.setdefault(id(p), []).append(ch)
            covered[id(p)] = p.covered
    return [(covered[key], "".join(found)) for key, found in chars.items()]


class _Group:
    """A rewritten piece (a comment, a pattern's shape): which characters of the text it
    stands for. Each of its output characters carries it."""

    __slots__ = ("covered",)

    def __init__(self, covered: frozenset[int]) -> None:
        self.covered = covered


# Where an output character comes from: a character of the text (its index), a
# rewritten piece, or nowhere (a placeholder, a quote or a space the redaction wrote).
_Prov = int | _Group | None


@dataclass(frozen=True)
class _T:
    """Redacted text, traced: each character with where it comes from (:data:`_Prov`)."""

    s: str
    p: tuple[_Prov, ...]

    def __add__(self, other: _T | str) -> _T:
        other = _traced_text(other)
        return _T(self.s + other.s, self.p + other.p)

    def __radd__(self, other: str) -> _T:
        return _traced_text(other) + self

    def __getitem__(self, key: slice) -> _T:
        return _T(self.s[key], self.p[key])

    def __len__(self) -> int:
        return len(self.s)


def _traced_text(text: _T | str) -> _T:
    """``text`` as traced text: written by the redaction when it is a plain string."""
    return text if isinstance(text, _T) else _T(text, (None,) * len(text))


def _joined(parts: list[_T]) -> _T:
    return _T("".join(t.s for t in parts), tuple(p for t in parts for p in t.p))


def _covered(pos: tuple[_Prov, ...]) -> frozenset[int]:
    """The characters of the text that ``pos`` (a slice of a trace) stands for."""
    out: set[int] = set()
    for p in pos:
        if isinstance(p, int):
            out.add(p)
        elif isinstance(p, _Group):
            out |= p.covered
    return frozenset(out)


def _rewritten(text: str, pos: tuple[_Prov, ...]) -> _T:
    """A piece the redaction rewrote, standing for the characters ``pos`` covers."""
    group = _Group(_covered(pos))
    return _T(text, (group,) * len(text))


@dataclass
class _Numbering:
    """The next ``:n`` / ``$n`` placeholder of one text (Oracle, PostgreSQL)."""

    style: str  # "?", ":" or "$"
    next: int = 1

    def take(self) -> str:
        if self.style == "?":
            return "?"
        out = f"{self.style}{self.next}"
        self.next += 1
        return out


_EXISTING_BIND_RE = {
    ":": re.compile(r"(?<![\w:]):(\d+)\b"),
    "$": re.compile(r"(?<![\w$])\$(\d+)\b"),
}


# The procedural languages whose bodies quote a string with ``"`` too (#2540): PL/Python
# (``plpython3u``, ``plpythonu``, ...) and PL/v8 (``plv8``, and its ``plcoffee`` and ``plls``).
_PL_LANGUAGE = r"pl/?(?:python\w*|v8\w*|coffee|ls|js\w*)"
_PL_LANGUAGE_RE = re.compile(rf"\s*['\"]?{_PL_LANGUAGE}['\"]?\s*", re.IGNORECASE)
# A ``LANGUAGE`` clause's name (before or after the body, or in a ``DO``), read on the
# text with its comments and dollar-quoted bodies blanked, so a comment or a body never
# names one and a comment of any length or nesting may stand before the name
# (``LANGUAGE /*c*/ plv8``). The name may be quoted (``'plv8'``, ``E'plv8'``, ``"plv8"``,
# ``U&"plv8"`` with its escapes, #2637). Every match is bounded, so the scan is linear.
_LANGUAGE_WORD_RE = re.compile(r"language", re.IGNORECASE)
_LANGUAGE_NAME_RE = re.compile(
    r"\blanguage\s++(?:(U&)?\"((?:[^\"]|\"\"){0,64}+)\"|[Ee]?'((?:[^'\\]|''){0,64}+)'"
    r"|([A-Za-z_]\w{0,63}+))",
    re.IGNORECASE,
)
# A ``U&"..."`` name's escapes: ``\XXXX``, ``\+XXXXXX`` and ``\\``.
_UNICODE_ESCAPE_RE = re.compile(r"\\(?:\+([0-9A-Fa-f]{6})|([0-9A-Fa-f]{4})|(\\))")
# Any other procedural language (PL/Perl, PL/Tcl, PL/Lua, PL/R, PL/Java, ...) quotes
# strings in forms redaction does not read (Perl's ``q()`` and heredocs, Tcl's braces,
# Lua's long brackets), so its bodies are masked whole (#2638). PL/pgSQL reads as SQL.
_OPAQUE_LANGUAGE = r"(?:pl/?(?!pgsql\b|python|v8|coffee\b|ls\b|js)\w+|javau?)"
_OPAQUE_LANGUAGE_RE = re.compile(rf"\s*['\"]?{_OPAQUE_LANGUAGE}['\"]?\s*", re.IGNORECASE)
# The strings of such a body: ``"..."``, ``'...'`` and a JavaScript template (backticks),
# a backslash escaping the next character, and Python's triple-quoted strings.
_PL_QUOTES = "'\"`"
_PL_OPENER_RE = re.compile(r"\"\"\"|'''|['\"`]")
# Where such a string can end: its closing quote (no doubled-quote escape: ``"a""b"`` is
# two strings), or a backslash, which escapes the next character.
_PL_STOPS = {
    closer: re.compile(re.escape(closer) + r"|\\") for closer in ("'", '"', "`", "'''", '"""')
}


def _clause_languages(
    text: str, settings: SpanSettings | None = None, *, loose: bool = False
) -> frozenset[str]:
    """The language names a PostgreSQL text's own ``LANGUAGE`` clauses give, lower-cased
    and unquoted (:data:`_LANGUAGE_NAME_RE`). ``loose``: a ``LANGUAGE`` written in a
    comment or a body counts too (reading a PL body's strings only masks more)."""
    if not _LANGUAGE_WORD_RE.search(text):
        return frozenset()
    chars = list(text)
    for start, end, opener in spans(text, literals_and_comments_for("postgresql", settings)):
        if opener in ("--", "/*") or opener.startswith("$"):
            chars[start:end] = " " * (end - start)
    names: set[str] = set()
    read = "".join(chars) + ("\n" + text if loose else "")
    for match in _LANGUAGE_NAME_RE.finditer(read):
        unicode, quoted, string, bare = match.groups()
        if quoted is not None:
            name = quoted.replace('""', '"')
            if unicode:
                name = _UNICODE_ESCAPE_RE.sub(_unescaped_code_point, name)
        elif string is not None:
            name = string.replace("''", "'")
        else:
            name = bare
        names.add(name.lower())
    return frozenset(names)


def _unescaped_code_point(match: re.Match[str]) -> str:
    six, four, backslash = match.groups()
    if backslash:
        return "\\"
    point = int(six or four, 16)
    return chr(point) if point <= 0x10FFFF else ""


def _pl_language(language: str | None) -> bool:
    """Whether a routine language a collection records is PL/Python, PL/v8 or PL/JS."""
    return bool(language) and _PL_LANGUAGE_RE.fullmatch(str(language)) is not None


def _opaque_language(language: str | None) -> bool:
    """Whether a routine language a collection records is a procedural language whose
    bodies are masked whole (#2638)."""
    return bool(language) and _OPAQUE_LANGUAGE_RE.fullmatch(str(language)) is not None


def _pl_string_end(text: str, start: int, opener: str) -> int:
    stops = _PL_STOPS[opener]
    k = start + len(opener)
    while (stop := stops.search(text, k)) is not None:
        if text[stop.start()] != "\\":
            return stop.end()
        k = stop.start() + 2
    return -1


_PL_STRINGS = Grammar(_PL_OPENER_RE, _pl_string_end, frozenset())

# Python's and JavaScript's own readings of such a body (#2637): a quote in a comment or a
# regular expression literal opens no string, so the strings after it pair as the language
# reads them. The language of a body is not told apart, so both are read, with the plain
# reading above, and every string any of them reads is masked. A comment is not masked:
# the SQL readings read the body's comments as they always did.
_PY_NEXT_RE = re.compile(r"\"\"\"|'''|['\"#]")
_JS_NEXT_RE = re.compile(r"//|/\*|['\"`/]")
_TEMPLATE_STOP_RE = re.compile(r"[\\`]|\$\{")
_EXPRESSION_STOP_RE = re.compile(r"//|/\*|['\"`{}]")
# A ``/`` opens a regular expression after an operator, an opening bracket or one of
# these keywords; after a name, a number or a closing bracket it divides.
_JS_REGEX_AFTER = frozenset("(,=:[!&|?{};+-*%<>~^")
_JS_REGEX_KEYWORD_RE = re.compile(
    r"(?<![\w$])(?:return|typeof|case|do|else|in|of|new|delete|void|throw|instanceof|yield"
    r"|await)$"
)
# The most characters a regular expression literal is read for its end, so the scan stays
# linear. One that does not close within them, or on its line, is no literal: its ``/``
# divides, and the other readings read what follows it.
_JS_REGEX_MAX = 512


def _pl_plain_spans(text: str) -> list[tuple[int, int, str]]:
    """The strings :data:`_PL_STRINGS` reads in ``text``; one left open runs to the end.
    A ``/*`` opens nothing here: it is SQL's, and the SQL readings read it."""
    found = list(spans(text, _PL_STRINGS))
    blanked = _blanked(text, _PL_STRINGS, found)
    opens = [at for at in (blanked.find(q) for q in _PL_QUOTES) if at >= 0]
    if opens:
        cut = min(opens)
        found = [span for span in found if span[1] <= cut] + [(cut, len(text), text[cut])]
    return found


def _python_spans(text: str) -> list[tuple[int, int, str]]:
    """The strings Python reads in ``text``, past its ``#`` comments; one left open runs
    to the end."""
    out: list[tuple[int, int, str]] = []
    i = 0
    while (match := _PY_NEXT_RE.search(text, i)) is not None:
        start, opener = match.start(), match.group()
        if opener == "#":
            newline = text.find("\n", start)
            i = len(text) if newline < 0 else newline
            continue
        end = _pl_string_end(text, start, opener)
        if end < 0:
            out.append((start, len(text), opener))
            break
        out.append((start, end, opener))
        i = end
    return out


def _js_spans(text: str) -> list[tuple[int, int, str]]:
    """The strings JavaScript reads in ``text`` (``'...'``, ``"..."``, a template with
    its ``${...}`` expressions, a regular expression literal), past its ``//`` and
    ``/* */`` comments; one left open runs to the end."""
    out: list[tuple[int, int, str]] = []
    n = len(text)
    i = 0
    while (match := _JS_NEXT_RE.search(text, i)) is not None:
        start, opener = match.start(), match.group()
        if opener == "//":
            newline = text.find("\n", start)
            i = n if newline < 0 else newline
            continue
        if opener == "/*":
            close = text.find("*/", start + 2)
            i = n if close < 0 else close + 2
            continue
        if opener == "/":
            end = _js_regex_end(text, start) if _js_regex_may_start(text, start) else -1
            if end < 0:
                i = start + 1
                continue
        elif opener == "`":
            end = _js_template_end(text, start)
        else:
            end = _pl_string_end(text, start, opener)
            if end < 0:
                end = n
        out.append((start, end, opener))
        i = end
    return out


def _js_regex_may_start(text: str, start: int) -> bool:
    k = start
    while k > 0 and text[k - 1].isspace():
        k -= 1
    if k == 0 or text[k - 1] in _JS_REGEX_AFTER:
        return True
    return _JS_REGEX_KEYWORD_RE.search(text, max(0, k - 12), k) is not None


def _js_regex_end(text: str, start: int) -> int:
    """Where a regular expression literal opened at ``start`` ends (its flags included),
    or ``-1`` where none closes on its line within :data:`_JS_REGEX_MAX` characters (the
    ``/`` divides). A literal running to the end would not read the same once the text
    after it is redacted, so it is none either."""
    n = len(text)
    limit = min(n, start + _JS_REGEX_MAX)
    k = start + 1
    in_class = False
    while k < limit:
        ch = text[k]
        if ch == "\\":
            k += 2
            continue
        if ch == "\n":
            return -1
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
        elif ch == "/":
            k += 1
            while k < n and (text[k].isalnum() or text[k] == "_"):
                k += 1
            return k
        k += 1
    return -1


def _js_template_end(text: str, start: int) -> int:
    """Where a JavaScript template opened at ``start`` ends, its ``${...}`` expressions
    (with their strings, comments and nested templates) inside it; the end of ``text``
    when it is left open. Iterative, so no nesting runs out of stack."""
    n = len(text)
    k = start + 1
    # One entry per open template (-1) or ``${`` expression (its open ``{`` count).
    stack = [-1]
    while k < n:
        if stack[-1] < 0:
            match = _TEMPLATE_STOP_RE.search(text, k)
            if match is None:
                return n
            k = match.end()
            stop = match.group()
            if stop == "\\":
                k += 1
            elif stop == "`":
                stack.pop()
                if not stack:
                    return k
            else:
                stack.append(0)
            continue
        match = _EXPRESSION_STOP_RE.search(text, k)
        if match is None:
            return n
        at, stop = match.start(), match.group()
        k = at + 1
        if stop == "//":
            newline = text.find("\n", at)
            if newline < 0:
                return n
            k = newline
        elif stop == "/*":
            close = text.find("*/", at + 2)
            if close < 0:
                return n
            k = close + 2
        elif stop in "'\"":
            end = _pl_string_end(text, at, stop)
            if end < 0:
                return n
            k = end
        elif stop == "`":
            stack.append(-1)
        elif stop == "{":
            stack[-1] += 1
        elif stack[-1] == 0:
            stack.pop()
        else:
            stack[-1] -= 1
    return n


class _Redactor:
    """One redaction. ``mode`` is ``"query"`` (placeholders, numbers too) or
    ``"definition"`` (strings become ``'?'`` in their own quotes, numbers are kept).

    ``readings``: the newer readings too (Db2's own, #2537); without them the redaction
    is main's (:mod:`src.tools.sql.redact_baseline`). ``pl``: a ``$`` routine body is
    PL/Python or PL/v8, and its own strings are read too (#2540). ``opaque``: a routine
    body is in another procedural language, and is one value (#2638). ``forced``: characters
    of the text masked whatever any reading says (:func:`_union`)."""

    def __init__(
        self,
        engine: str,
        mode: str,
        settings: SpanSettings | None = None,
        *,
        readings: bool = True,
        pl: bool = False,
        opaque: bool = False,
        forced: frozenset[int] = frozenset(),
    ) -> None:
        self.engine = engine
        self.dialect = span_dialect(engine)
        # ANSI_QUOTES only ever makes a ``"..."`` a name, which is kept: never trusted,
        # so a MySQL ``"..."`` is a string here whatever the source reports.
        self.settings = replace(settings or active_span_settings(), ansi_quotes=False)
        self.grammar = literals_and_comments_for(engine, self.settings)
        # The other reading of the one setting that moves a string's end (module
        # docstring): masked too, whatever the collection reports.
        other = _other_reading(self.dialect, self.settings)
        self.other = literals_and_comments_for(engine, other) if other is not None else None
        # Db2 reads a backslash as an ordinary character (#2537), and its text was read as
        # an unknown engine's, with a backslash an escape: both readings are masked. The
        # code around a string is read as before, the unknown engine's way, so a string
        # both readings agree on is redacted as it was.
        self.context_reading = readings and engine == "db2"
        if self.context_reading:
            self.other = DB2_LITERALS_AND_COMMENTS
        self.forced = forced
        self.readings = readings
        self.pl = readings and pl
        self.opaque = readings and opaque
        # Whether the last redaction masked a run the readings disagree on, or a cut
        # text's tail: then ``_traced`` confirms it with another pass.
        self.disagreed = False
        self.mode = mode
        self.quoted = mode != "query"
        self.style = {"oracle": ":", "postgresql": "$"}.get(self.dialect, "?")

    def redact(self, text: str, pos: tuple[_Prov, ...] | None = None) -> _T:
        """One pass over ``text``; ``pos``: where each of its characters comes from (by
        default its own index)."""
        if pos is None:
            pos = tuple(range(len(text)))
        self.disagreed = False
        masked = _blanked(text, self.grammar)
        numbering = _Numbering(self.style)
        pattern = _EXISTING_BIND_RE.get(self.style)
        if pattern is not None:
            numbering.next = max((int(m.group(1)) for m in pattern.finditer(masked)), default=0) + 1
        # A body's statement test reads the text with the same settings.
        with with_span_settings(self.settings):
            return self._redact(text, pos, numbering, body=False)

    # -- one text (or a body / dynamic SQL inside one), left to right ----------------

    def _found(
        self, text: str, grammar: Grammar, quotes: str | None = None
    ) -> list[tuple[int, int, str]]:
        """The spans of ``text`` one reading finds. A quote or ``/*`` left in the code
        has no closer: the text was cut inside a string or a comment, which then runs to
        the end. ``quotes``: the quotes that open a string, by default the dialect's."""
        found = list(spans(text, grammar))
        cut = _unterminated(_blanked(text, grammar, found), self.dialect, text, found, quotes)
        if cut is not None:
            # A cut text is confirmed by another pass (``_traced``): masking its tail
            # can leave a form the next reading cuts again.
            self.disagreed = True
            if cut[2] == "/*" and self._ambiguous_cut(text, cut[0], found, grammar):
                cut = (cut[0], cut[1], _DISAGREED)
            found = [s for s in found if s[1] <= cut[0]] + [cut]
        return found

    def _ambiguous_cut(
        self, text: str, start: int, found: list[tuple[int, int, str]], grammar: Grammar
    ) -> bool:
        """Whether a text cut inside a nested block comment reads two ways: as a comment
        to the end (whose rest is redacted as SQL, where a nested ``*/`` can close it),
        and with that ``/*`` as text, where a string follows it. Then the rest is one
        value, masked whole (fails closed, #1482)."""
        if not block_comments_nest(self.engine) or "*/" not in text[start + 2 :]:
            return False
        return any(
            s > start and o not in ("--", "#", "/*") and o not in grammar.identifiers
            for s, _e, o in found
        )

    def _forced_spans(
        self, pos: tuple[_Prov, ...], found: list[tuple[int, int, str]]
    ) -> list[tuple[int, int, str]]:
        """Each run of code (outside every span of ``found``) standing for a character
        :attr:`forced` masks. One inside a span is masked with that span's own piece
        (:meth:`_masked_if_forced`), or inside a body or dynamic SQL, where that text is
        redacted in its own right."""
        inside = [False] * len(pos)
        for start, end, _opener in found:
            inside[start:end] = [True] * (end - start)
        out: list[tuple[int, int, str]] = []
        start = -1
        for i, p in enumerate((*pos, None)):
            hit = i < len(pos) and not inside[i] and self._is_forced(p)
            if hit and start < 0:
                start = i
            elif not hit and start >= 0:
                out.append((start, i, _DISAGREED))
                start = -1
        return out

    def _is_forced(self, p: _Prov) -> bool:
        return (isinstance(p, int) and p in self.forced) or (
            isinstance(p, _Group) and not p.covered.isdisjoint(self.forced)
        )

    def _masked_if_forced(self, piece: _T, numbering: _Numbering, *, body: bool) -> _T:
        """``piece``, or one value in its place where it shows a character :attr:`forced`
        masks (:func:`_union`)."""
        if self.forced and any(self._is_forced(p) for p in piece.p):
            self.disagreed = True
            return _traced_text("'?'" if self.quoted or body else numbering.take())
        return piece

    def _redact(
        self,
        text: str,
        pos: tuple[_Prov, ...],
        numbering: _Numbering,
        *,
        body: bool,
        pl: bool = False,
    ) -> _T:
        found = self._found(text, self.grammar)
        context = found
        # The readings differ only on a backslash: without one there is one reading.
        if self.other is not None and "\\" in text:
            other = self._found(text, self.other)
            if other != found:
                self.disagreed = True
                found = _both_readings(
                    found, other, self.grammar.identifiers, self.other.identifiers
                )
                if not self.context_reading:
                    context = found
        if pl:
            # A PL/Python or PL/v8 body: its strings, ``"..."`` ones too, are masked with
            # what the SQL readings hide; the code around a string reads as SQL (#2540).
            strings = _pl_plain_spans(text) + _python_spans(text) + _js_spans(text)
            merged = _both_readings(
                found, strings, self.grammar.identifiers, _PL_STRINGS.identifiers, keep_mine=True
            )
            # A ``/`` that opens no regular expression here can open one once the
            # redaction joins its line to the next or shortens what follows it, so a body
            # with one is confirmed by another pass (``_traced``).
            if merged != found or "/" in text:
                self.disagreed = True
                found = merged
        forced = self._forced_spans(pos, found) if self.forced else []
        if forced:
            self.disagreed = True
            found = _both_readings(found, forced, self.grammar.identifiers, frozenset())
        masked = _blanked(text, self.grammar, found)
        # What a rule reads around a string (its context, the open parentheses).
        around = masked if context is found else _blanked(text, self.grammar, context)
        numbers = _number_edits(masked, self.dialect) if self.mode == "query" else []
        out: list[_T] = []
        last = 0
        number_at = 0
        stack: list[str] = []  # the function name of each open parenthesis
        # Where ``around``'s parentheses have been followed to: every one it reads as
        # code, those inside a run only another reading hides too.
        parens_at = 0
        for start, end, opener in found:
            code_end = start
            replaced_from = start
            if _is_string(opener, self.grammar):
                replaced_from = _prefix_start(text, start, opener)
                code_end = replaced_from
            number_at = self._code(text, pos, last, code_end, numbers, number_at, numbering, out)
            _track_parens(around, parens_at, code_end, stack)
            parens_at = max(parens_at, code_end)
            span = text[start:end]
            if opener in ("--", "#", "/*") or opener.startswith("/*"):
                comment = self._comment(span, opener, end == len(text), numbering, pl=pl)
                if comment != span:
                    # A rewritten comment can lose a ``*/`` (a nested reading changes):
                    # confirmed by another pass (``_traced``).
                    self.disagreed = True
                    piece = _rewritten(comment, pos[start:end])
                else:
                    piece = _T(span, pos[start:end])
                out.append(self._masked_if_forced(piece, numbering, body=body))
            elif not _is_string(opener, self.grammar):
                # A quoted identifier.
                piece = _T(span, pos[start:end])
                out.append(self._masked_if_forced(piece, numbering, body=body))
            else:
                before = around[max(0, replaced_from - _CONTEXT) : replaced_from]
                piece, typed = self._string(
                    text, pos, replaced_from, start, end, opener, before, stack, numbering,
                    body=body,
                )  # fmt: skip
                piece = self._masked_if_forced(piece, numbering, body=body)
                if typed:
                    # ``DATE '...'``: the keyword goes with its literal.
                    # Only the last few pieces are read, so a text with many typed
                    # literals takes time in proportion to its length.
                    for back in range(1, min(_TYPED_TAIL_PIECES, len(out)) + 1):
                        keyword = _TYPED_LITERAL_RE.search(out[-back].s)
                        if keyword is not None:
                            # The keyword's piece is cut there, and what stood between
                            # it and the literal (space, a comment) goes with it.
                            out[-back] = out[-back][: keyword.start()]
                            del out[len(out) - back + 1 :]
                            break
                        if out[-back].s.strip() and not out[-back].s.lstrip().startswith(
                            ("/*", "--", "#")
                        ):
                            break
                if piece.s != text[replaced_from:end]:
                    # A replacement never runs into a word or a quote beside it, so it
                    # reads the same when it is redacted again (``q'?'`` would open an
                    # Oracle q-quote).
                    if (
                        out
                        and out[-1].s[-1:]
                        and (out[-1].s[-1].isalnum() or out[-1].s[-1] in "_$'\"")
                    ):
                        piece = " " + piece
                    if (
                        piece.s[-1:] in "?0123456789"
                        and end < len(text)
                        and (text[end].isalnum() or text[end] in "_$'\"")
                    ):
                        piece = piece + " "
                out.append(piece)
            last = end
        self._code(text, pos, last, len(text), numbers, number_at, numbering, out)
        return _joined(out)

    def _code(
        self,
        text: str,
        pos: tuple[_Prov, ...],
        start: int,
        end: int,
        numbers: list[tuple[int, int]],
        at: int,
        numbering: _Numbering,
        out: list[_T],
    ) -> int:
        here = start
        while at < len(numbers) and numbers[at][0] < start:
            at += 1
        while at < len(numbers) and numbers[at][1] <= end:
            s, e = numbers[at]
            out.append(_T(text[here:s], pos[here:s]))
            mark = numbering.take()
            if s > 0 and (text[s - 1].isalnum() or text[s - 1] in "_$"):
                mark = " " + mark
            if e < len(text) and (text[e].isalnum() or text[e] in "_$'\""):
                mark = mark + " "
                if text[e].isalnum() or text[e] == "_":
                    # A number glued to a word: the word is a word of its own now, which
                    # a keyword rule can read differently (``1ORDER BY``), so the redacted
                    # text is confirmed with another pass (``_traced``).
                    self.disagreed = True
            out.append(_traced_text(mark))
            here = e
            at += 1
        out.append(_T(text[here:end], pos[here:end]))
        return at

    def _comment(
        self, span: str, opener: str, at_end: bool, numbering: _Numbering, *, pl: bool = False
    ) -> str:
        """A comment's redaction, a rewritten piece of its own (no part of it traced)."""
        code = True
        if code and opener in ("--", "#") and at_end and "\n" not in span:
            # The rest of a one-line statement: SQL, redacted as such.
            engine = self.engine
            rest = scrub_comment(span[len(opener) :], code=True, source_engine=engine)
            redacted = self._redact_text(rest, numbering, pl=pl)
            return opener + scrub_comment(redacted, code=True, source_engine=engine)
        if code and span.startswith("/*!") and span.endswith("*/") and len(span) >= 5:
            # MySQL's executable comment is code, less any known token format, which
            # valid SQL never holds outside a string (#2234).
            inner = span[3:-2]
            # The version (MySQL reads its first 5 or 6 digits) is no part of a token
            # stuck to it (``/*!50000<token>``).
            version = len(_VERSION_RE.match(inner).group())  # type: ignore[union-attr]
            spans = [(a + version, b + version) for a, b in token_format_spans(inner[version:])]
            inner = _credentials_masked(inner, spans)
            return "/*!" + self._redact_text(inner, numbering) + "*/"
        if code and opener == "/*" and (len(span) < 4 or not span.endswith("*/")):
            # Cut inside a comment: what follows may be the statement itself.
            inner = scrub_comment(span[2:], source_engine=self.engine)
            return "/*" + scrub_comment(
                self._redact_text(inner, numbering, pl=pl), source_engine=self.engine
            )
        if opener == "/*" and len(span) >= 4:
            return "/*" + redact_comment(span[2:-2], self.engine) + "*/"
        return opener + redact_comment(span[len(opener) :], self.engine)

    def _redact_text(self, text: str, numbering: _Numbering, *, pl: bool = False) -> str:
        """``text`` (no slice of the text being traced) redacted as SQL, untraced."""
        return self._redact(text, (None,) * len(text), numbering, body=False, pl=pl).s

    def _is_statement(self, text: str) -> bool:
        """Whether a string inside a body is itself a statement (dynamic SQL): it has a
        ``query_type`` (:func:`src.tools.sql.query_type.statement_query_type`)."""
        from src.tools.sql.query_type import statement_query_type

        return statement_query_type(_unescape(text, "'"), self.engine) != "OTHER"

    def _reread(self, piece: _T, at: int, opener: str) -> _T:
        """``piece``, a string written again from SQL redacted inside it (its prefix, then
        its opener at ``at``), or one value in its own quotes where any reading of the
        text reads it back as another string: the next redaction would change it (#2636).
        Main's reading keeps ``piece`` (:mod:`src.tools.sql.redact_baseline`)."""
        if not self.readings:
            return piece
        written = piece.s[at:]
        for grammar in (self.grammar, self.other):
            if grammar is not None and list(spans(written, grammar))[:1] != [
                (0, len(written), opener)
            ]:
                self.disagreed = True
                closer_len, inner = _inner(written, opener)
                return (
                    piece[: len(piece) - closer_len - len(inner)]
                    + "?"
                    + piece[len(piece) - closer_len :]
                )
        return piece

    def _string(
        self,
        text: str,
        pos: tuple[_Prov, ...],
        replaced_from: int,
        start: int,
        end: int,
        opener: str,
        before: str,
        stack: list[str],
        numbering: _Numbering,
        *,
        body: bool,
    ) -> tuple[_T, bool]:
        """A string literal's replacement, and whether it took a typed literal's keyword.
        The literal is ``text[start:end]``, its prefix ``text[replaced_from:start]``."""
        span = text[start:end]
        whole = _T(text[replaced_from:end], pos[replaced_from:end])
        if opener == _DISAGREED:
            # A run the two readings split differently: one value, nothing of it kept.
            return _traced_text("'?'" if self.quoted or body else numbering.take()), False
        closer_len, inner = _inner(span, opener)
        inner_at = end - closer_len - len(inner)
        head = _T(text[replaced_from:inner_at], pos[replaced_from:inner_at])
        tail = _T(text[end - closer_len : end], pos[end - closer_len : end])
        inner_pos = pos[inner_at : end - closer_len]
        unterminated = closer_len == 0 and not opener.startswith("$")
        if unterminated:
            return head, False
        function = stack[-1] if stack else ""
        is_code = opens_routine_body(before) or (body and self._is_statement(inner))
        if opener.startswith("$") and not is_code:
            # A dollar-quoted constant (``$q$Jane$q$``), not a ``DO`` block or a routine
            # body: a string literal.
            if not any(ch.isalnum() for ch in inner):
                return whole, False
            if self.quoted:
                return head + "?" + tail, False
            return _traced_text(numbering.take()), False
        if self.opaque and (opener.startswith("$") or opens_routine_body(before)):
            # A body in a procedural language redaction does not read: one value (#2638).
            return head + "?" + tail, False
        if opener.startswith("$"):
            body_text = self._redact(inner, inner_pos, numbering, body=True, pl=self.pl)
            if body_text.s != inner:
                # The body's first or last placeholder never runs into the ``$tag$``.
                body_text = (" " if body_text.s[:1] in "?$:" else "") + body_text
                body_text += " " if body_text.s[-1:] in "?$:0123456789" else ""
            return head + body_text + tail, False
        if self.pl and opens_routine_body(before):
            # A PL/Python or PL/v8 body written as a string (``AS '...'``) is read as one
            # in its language; one in another form (``E'...'``, ``U&'...'``) is one value
            # (#2637).
            if opener != "'" or replaced_from != start:
                return head + "?" + tail, False
            code, code_pos = _unescaped(inner, inner_pos, opener)
            redacted = self._redact(code, code_pos, numbering, body=True, pl=True)
            return self._reread(head + _escaped(redacted, opener) + tail, 0, opener), False
        if _DYNAMIC_SQL_RE.search(before) or (body and self._is_statement(inner)):
            code, code_pos = _unescaped(inner, inner_pos, opener)
            redacted = self._redact(code, code_pos, numbering, body=body)
            return (
                self._reread(
                    head + _escaped(redacted, opener) + tail, start - replaced_from, opener
                ),
                False,
            )
        if not any(ch.isalnum() for ch in inner):
            return whole, False
        if _ALIAS_RE.search(before):
            return whole, False
        if _JSON_PATH_RE.match(inner):
            return whole, False
        if function in _DATE_FUNCTIONS and (
            _DATE_FORMAT_RE.match(inner) or _PERCENT_FORMAT_RE.match(inner)
        ):
            return whole, False
        if "%" in inner or function in _PATTERN_FUNCTIONS or _PATTERN_CONTEXT_RE.search(before):
            shape = scrub_comment(_shape(inner), source_engine=self.engine)
            return head + _rewritten(shape, inner_pos) + tail, False
        kind = text[replaced_from:start].upper()
        if kind in ("X", "BX", "B"):
            # A binary or bit string: zeroed, in its own form, which not every parser
            # reads (sqlglot reads no ``X'...'``), so it reads as it did.
            return head + ("0" if kind == "B" else "00") + tail, False
        if self.quoted or body or opener != "'" or kind:
            return head + "?" + tail, False
        return _traced_text(numbering.take()), bool(_TYPED_LITERAL_RE.search(before))


# The opener of a run the two readings of a setting split differently (``_both_readings``).
_DISAGREED = "\x00"


def _other_reading(dialect: str, settings: SpanSettings) -> SpanSettings | None:
    """The other value of the setting that moves a string's end in ``dialect``, or
    ``None`` when no setting does (SQL Server, Oracle, an unknown engine)."""
    if dialect == "mysql":
        return replace(settings, no_backslash_escapes=not settings.no_backslash_escapes)
    if dialect == "postgresql":
        return replace(
            settings, standard_conforming_strings=not settings.standard_conforming_strings
        )
    return None


def _both_readings(
    found: list[tuple[int, int, str]],
    other: list[tuple[int, int, str]],
    identifiers: frozenset[str],
    other_identifiers: frozenset[str] | None = None,
    *,
    keep_mine: bool = False,
) -> list[tuple[int, int, str]]:
    """The spans masking every character either reading hides (a string or a comment).

    Each maximal run of hidden characters is one span: the reading's own when both
    readings hide exactly that span, the same way, else a ``_DISAGREED`` value. With
    ``keep_mine``, a run that is exactly one of ``found``'s strings stays that string
    (the other reading hides nothing outside it there), and so does one of its comments
    the other reading hides nothing in. A quoted identifier (``identifiers`` in
    ``found``, ``other_identifiers``, by default the same, in ``other``) is kept where
    no run covers it."""
    if other_identifiers is None:
        other_identifiers = identifiers
    hidden = sorted(
        [(start, end) for start, end, opener in found if opener not in identifiers]
        + [(start, end) for start, end, opener in other if opener not in other_identifiers]
    )
    runs: list[list[int]] = []
    for start, end in hidden:
        if runs and start < runs[-1][1]:
            runs[-1][1] = max(runs[-1][1], end)
        else:
            runs.append([start, end])
    mine = {(s, e): o for s, e, o in found if o not in identifiers}
    theirs = {(s, e): o for s, e, o in other if o not in other_identifiers}
    out: list[tuple[int, int, str]] = []
    for start, end in runs:
        opener = mine.get((start, end))
        agreed = opener is not None and theirs.get((start, end)) == opener
        if keep_mine and opener is not None and not agreed:
            comment = opener in ("--", "#") or opener.startswith("/*")
            agreed = not comment or not any(start <= s < end for s, _e in theirs)
        out.append((start, end, opener if agreed and opener is not None else _DISAGREED))
    for start, end, opener in found:
        if opener in identifiers and not any(s < end and start < e for s, e in runs):
            out.append((start, end, opener))
    return sorted(out)


def _is_string(opener: str, grammar) -> bool:
    return opener not in ("--", "#", "/*") and opener not in grammar.identifiers


def _blanked(text: str, grammar, found: list[tuple[int, int, str]] | None = None) -> str:
    """``text`` with every comment, literal and quoted identifier blanked (same length):
    a comment as spaces, a quoted name as ``x``s (a name, as it reads), a string as
    ``?``s (the placeholder it becomes), so a rule reads around a string exactly as it
    reads around its redacted form, and redacting twice decides the same."""
    chars = list(text)
    for start, end, opener in found if found is not None else spans(text, grammar):
        if opener in ("--", "#", "/*"):
            fill = " "
        elif opener in grammar.identifiers:
            fill = "x"
        else:
            fill = "?"
        chars[start:end] = fill * (end - start)
    return "".join(chars)


# A PostgreSQL dollar quote's opener (``$$``, ``$tag$``), as ``sql_spans`` reads one.
_DOLLAR_OPENER_RE = re.compile(r"(?<![\w$])\$(?:[^\W\d]\w*)?\$")


def _unterminated(
    masked: str,
    dialect: str,
    text: str = "",
    found: list[tuple[int, int, str]] | None = None,
    quotes: str | None = None,
) -> tuple[int, int, str] | None:
    """Where an unclosed string or block comment starts, as a span to the end: a quote
    (every prefixed form, ``N'``, ``E'``, ``q'[``, leaves its quote), a ``/*`` or, in
    PostgreSQL, a dollar quote (``$$x`` cut at a length cap holds a value too). A dollar
    opener is looked for with every span of ``found`` blanked to spaces, so one right
    after a closed span (``$$a$$$$x``, ``"n"$$x``) counts: PostgreSQL opens a string
    there, and erring that way masks more, never less."""
    if quotes is None:
        quotes = "'\"" if dialect == "mysql" else "'"
    candidates = [masked.find(q) for q in quotes] + [masked.find("/*")]
    dollar = None
    if dialect == "postgresql":
        chars = list(text or masked)
        for start, end, _opener in found or ():
            chars[start:end] = " " * (end - start)
        dollar = _DOLLAR_OPENER_RE.search("".join(chars))
    if dollar is not None:
        candidates.append(dollar.start())
    starts = [c for c in candidates if c >= 0]
    if not starts:
        return None
    start = min(starts)
    if dollar is not None and start == dollar.start():
        return start, len(masked), dollar.group()
    opener = "/*" if masked.startswith("/*", start) else masked[start]
    return start, len(masked), opener


def _prefix_start(text: str, start: int, opener: str) -> int:
    """Where a plain string's prefix (``N``, ``X``, ``_utf8mb4``, ...) starts."""
    if opener not in ("'", '"'):
        return start
    match = _PREFIX_RE.search(text[max(0, start - 32) : start])
    return start - len(match.group()) if match else start


def _inner(span: str, opener: str) -> tuple[int, str]:
    """The length of a string span's closing delimiter (0 when it has none) and the text
    between its delimiters."""
    if opener.startswith("$"):
        if len(span) >= 2 * len(opener) and span.endswith(opener):
            return len(opener), span[len(opener) : -len(opener)]
        return 0, span[len(opener) :]
    if is_alternative_quote(opener):
        if len(span) >= len(opener) + 2 and span.endswith("'"):
            return 2, span[len(opener) : -2]
        return 0, span[len(opener) :]
    quote = opener[-1]
    if len(span) >= len(opener) + 1 and span.endswith(quote):
        return 1, span[len(opener) : -1]
    return 0, span[len(opener) :]


def _unescape(inner: str, opener: str) -> str:
    quote = opener[-1]
    if opener.startswith("$") or is_alternative_quote(opener) or quote not in "'\"":
        return inner
    return inner.replace(quote * 2, quote)


def _escape(inner: str, opener: str) -> str:
    quote = opener[-1]
    if opener.startswith("$") or is_alternative_quote(opener) or quote not in "'\"":
        return inner
    return inner.replace(quote, quote * 2)


def _unescaped(inner: str, pos: tuple[_Prov, ...], opener: str) -> tuple[str, tuple[_Prov, ...]]:
    """:func:`_unescape`, traced: a doubled quote stands for its first quote."""
    quote = opener[-1]
    if opener.startswith("$") or is_alternative_quote(opener) or quote not in "'\"":
        return inner, pos
    chars: list[str] = []
    out: list[_Prov] = []
    i = 0
    while i < len(inner):
        chars.append(inner[i])
        out.append(pos[i])
        i += 2 if inner.startswith(quote * 2, i) else 1
    return "".join(chars), tuple(out)


def _escaped(traced: _T, opener: str) -> _T:
    """:func:`_escape`, traced: each quote doubled stands where the quote did."""
    quote = opener[-1]
    if opener.startswith("$") or is_alternative_quote(opener) or quote not in "'\"":
        return traced
    chars: list[str] = []
    out: list[_Prov] = []
    for ch, p in zip(traced.s, traced.p, strict=True):
        chars.append(ch * 2 if ch == quote else ch)
        out.extend((p, p) if ch == quote else (p,))
    return _T("".join(chars), tuple(out))


def _shape(inner: str) -> str:
    """A pattern's shape: each run of letters and digits written ``x`` (two when a
    regular-expression quantifier follows, so the run's own prefix stays one)."""

    def repl(match: re.Match[str]) -> str:
        following = inner[match.end() : match.end() + 1]
        return "xx" if following in ("?", "*", "+", "{") and len(match.group()) > 1 else "x"

    return _WORD_RUN_RE.sub(repl, inner)


def _track_parens(masked: str, start: int, end: int, stack: list[str]) -> None:
    """Follow ``masked[start:end]``'s parentheses: push each one's function name."""
    i = masked.find("(", start, end)
    j = masked.find(")", start, end)
    while i >= 0 or j >= 0:
        if j < 0 or (0 <= i < j):
            name = _FUNCTION_NAME_RE.search(masked[max(0, i - 64) : i])
            stack.append(name.group(1).lower() if name else "")
            i = masked.find("(", i + 1, end)
        else:
            if stack:
                stack.pop()
            j = masked.find(")", j + 1, end)


def _positions(
    masked: str,
    lists: list[tuple[int, int]],
    fixed: list[tuple[int, int]],
    numbers: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """The part of each ``ORDER BY``/``GROUP BY`` list in which a number is a position.

    A list is read as positions only up to its first item that is replaced: a hex, binary
    or money literal, or a number that is not a plain integer position (a longer one, a
    decimal, one glued to a word). After it the numbers are redacted. The redacted text
    has a placeholder there, which ends the list for the next pass, so both passes agree
    (``ORDER BY 0x1F, 2`` is ``ORDER BY ?, ?`` at once)."""
    out: list[tuple[int, int]] = []
    for start, end in lists:
        cut = end
        for a, _b in fixed:
            if start <= a < cut:
                cut = a
        for a, b in numbers:
            if start <= a < cut:
                number = masked[a:b]
                position = _SMALL_INTEGER_RE.fullmatch(number) and len(number) <= _MAX_KEPT_DIGITS
                if not position or masked[b : b + 1] in _POSITION_STOP:
                    cut = a
        out.append((start, cut))
    return out


_POSITION_STOP = frozenset("._$#") | frozenset(string.ascii_letters + string.digits)


def _number_edits(masked: str, dialect: str) -> list[tuple[int, int]]:
    """The numbers (and binary and money literals) of the code to replace, in order."""
    number_re, *literal_res = _NUMBER_PATTERNS.get(dialect, _NUMBER_PATTERNS["db2"])
    fixed = [m.span() for pattern in literal_res for m in pattern.finditer(masked)]
    if dialect == "sqlserver":
        fixed += [m.span() for m in _MONEY_RE.finditer(masked)]
    numbers = [m.span() for m in number_re.finditer(masked)]
    keep = _positions(masked, [m.span() for m in _ORDERING_RE.finditer(masked)], fixed, numbers)

    def kept(start: int, end: int) -> bool:
        number = masked[start:end]
        if not _SMALL_INTEGER_RE.fullmatch(number) or len(number) > _MAX_KEPT_DIGITS:
            return False
        before = masked[max(0, start - 80) : start]
        after = masked[end : end + 40]
        if _ALONE_BEFORE_RE.search(before):
            if number not in ("0", "1"):
                return False
            if _COUNT_BEFORE_RE.search(before):
                return bool(_COUNT_ALONE_AFTER_RE.match(after))
            return bool(_SELECT_ALONE_AFTER_RE.match(after))
        if _TYPE_SIZE_BEFORE_RE.search(before):
            return len(number) <= _MAX_TYPE_SIZE_DIGITS
        if any(s <= start and end <= e for s, e in keep):
            return True
        return bool(_KEEP_AFTER_RE.match(after) or _KEEP_BEFORE_RE.search(before))

    edits = fixed + [span for span in numbers if not kept(*span)]
    edits.sort()
    # A money literal holds a number (``$ 1984.37``): one value, one placeholder.
    merged: list[tuple[int, int]] = []
    for start, end in edits:
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


# -- whole collections ------------------------------------------------------------

# The body-bearing lists, from the contract (#2023): the collector output's and the raw
# collection's share their names, and the raw collection has none of its own.
_DEFINITIONS = _collector_output.DEFINITION_LISTS

#: Comments a raw collection carries on its routines and events (#1652): a value can hide
#: in one, as in any comment.
_COMMENTS = (("procedures", "routine_comment"), ("events", "event_comment"))


def collector_output_engine(payload: Mapping[str, Any]) -> str:
    """A collector output's source engine (``metadata.source_database.engine``)."""
    meta = payload.get("metadata")
    source = meta.get("source_database") if isinstance(meta, Mapping) else None
    engine = source.get("engine") if isinstance(source, Mapping) else None
    return str(getattr(engine, "value", engine) or "")


def _redacted_definitions(items: object, engine: str, settings: SpanSettings) -> object:
    if not isinstance(items, list):
        return items
    out: list[Any] = []
    for item in items:
        if isinstance(item, Mapping) and isinstance(item.get("definition"), str):
            text = redact_definition(
                item["definition"], engine, settings, language=_language_of(item)
            )
            if text != item["definition"]:
                item = {**item, "definition": text}
        out.append(item)
    return out if any(a is not b for a, b in zip(out, items, strict=True)) else items


def _language_of(item: Mapping[str, Any]) -> str | None:
    """A definition row's routine language (``Procedure.language``), when it has one."""
    language = item.get("language")
    return language if isinstance(language, str) else None


def redact_collector_output(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """A collector output (a dict) with every query text, query tag and view,
    procedure and trigger definition redacted in its source engine's dialect, read with
    its source settings (``metadata.source_database.settings``; none: the defaults).

    The same object when nothing changes (a collector output written since #1625),
    else a new dict; the input is never changed. A shape it does not know (no
    ``queries.query_patterns`` list) is returned as it is.
    """
    engine = collector_output_engine(payload)
    settings = span_settings_of(payload)
    out: dict[str, Any] | None = None
    queries = payload.get("queries")
    patterns = queries.get("query_patterns") if isinstance(queries, Mapping) else None
    if isinstance(patterns, list):
        rows: list[Any] = []
        changed = False
        for row in patterns:
            if isinstance(row, Mapping):
                fixed = _redacted_pattern(row, engine, settings)
                changed = changed or fixed is not row
                row = fixed
            rows.append(row)
        if changed:
            out = {**payload, "queries": {**queries, "query_patterns": rows}}  # type: ignore[dict-item]
    schema = payload.get("database_schema")
    if isinstance(schema, Mapping):
        fixed_schema = {
            k: _redacted_definitions(schema.get(k), engine, settings) for k in _DEFINITIONS
        }
        if any(fixed_schema[k] is not schema.get(k) for k in _DEFINITIONS if k in schema):
            out = dict(out if out is not None else payload)
            out["database_schema"] = {
                **schema,
                **{k: v for k, v in fixed_schema.items() if k in schema},
            }
    return out if out is not None else payload


def _redacted_pattern(
    row: Mapping[str, Any], engine: str, settings: SpanSettings
) -> Mapping[str, Any]:
    text = row.get("query_text")
    tags = row.get("query_tags")
    resolved = row.get("view_resolved_text")
    new_text = redact_literals(text, engine, settings) if isinstance(text, str) else text
    # #1875: the statement with its views resolved is query text too.
    new_resolved = (
        redact_literals(resolved, engine, settings) if isinstance(resolved, str) else resolved
    )
    new_tags = tags
    if isinstance(tags, list) and tags:
        fixed = [redact_comment(t, engine) if isinstance(t, str) else t for t in tags]
        if fixed != tags:
            new_tags = list(dict.fromkeys(fixed))
    if new_text == text and new_tags is tags and new_resolved == resolved:
        return row
    out = {**row, "query_text": new_text, "query_tags": new_tags}
    if "view_resolved_text" in row:
        out["view_resolved_text"] = new_resolved
    return out


def redact_raw_collection(data: Mapping[str, Any]) -> Mapping[str, Any]:
    """A raw collection-script file with every query text and definition redacted, in
    the source engine the metadata names (``offline_parser.detect_source_engine``), read
    with the settings it reports (``metadata.settings``, :func:`raw_collection_settings`).

    A query row with no ``digest`` gets the one the parser gives it (the first 16 hex
    digits of the SHA-256 of its text as collected), so the copy keeps its
    ``query_id``s when it is read again. The same object when nothing changes.
    """
    import hashlib

    from src.tools.database.offline_parser import detect_source_engine

    metadata = data.get("metadata")
    engine = detect_source_engine(metadata if isinstance(metadata, dict) else None)[0]
    settings = raw_collection_settings(engine, metadata)
    out: dict[str, Any] | None = None
    queries = data.get("queries")
    if isinstance(queries, list):
        rows: list[Any] = []
        changed = False
        for row in queries:
            text = row.get("query_text") if isinstance(row, Mapping) else None
            if isinstance(text, str):
                redacted = redact_literals(text, engine, settings)
                if redacted != text:
                    digest = row.get("digest") or hashlib.sha256(text.encode()).hexdigest()[:16]
                    row = {**row, "query_text": redacted, "digest": digest}
                    changed = True
            rows.append(row)
        if changed:
            out = {**data, "queries": rows}
    sources = data.get("routine_sources")
    if isinstance(sources, list) and sources:
        # #1652: Oracle's routine bodies come one source line per row, and a literal can
        # span lines; the copy keeps them joined on their routines, redacted there.
        out = _with_joined_sources(out if out is not None else data, sources)
    for key in _DEFINITIONS:
        current = out if out is not None else data
        if key in current:
            fixed = _redacted_definitions(current[key], engine, settings)
            if fixed is not current[key]:
                out = dict(current)
                out[key] = fixed
    for key, comment in _COMMENTS:
        current = out if out is not None else data
        if key in current:
            fixed = _redacted_comments(current[key], comment, engine)
            if fixed is not current[key]:
                out = dict(current)
                out[key] = fixed
    return out if out is not None else data


def _with_joined_sources(data: Mapping[str, Any], sources: list[Any]) -> dict[str, Any]:
    """``data`` without its ``routine_sources`` lines, each routine's and trigger's body
    joined from them onto its ``definition`` (``routine_rows.attach_routine_sources``)."""
    from src.agents.collector.routine_rows import attach_routine_sources

    out = {k: v for k, v in data.items() if k != "routine_sources"}
    procedures = [dict(p) if isinstance(p, Mapping) else p for p in data.get("procedures") or []]
    triggers = [dict(t) if isinstance(t, Mapping) else t for t in data.get("triggers") or []]
    attach_routine_sources(procedures, triggers, sources)
    if "procedures" in data or procedures:
        out["procedures"] = procedures
    if "triggers" in data or triggers:
        out["triggers"] = triggers
    return out


def _redacted_comments(items: object, key: str, engine: str) -> object:
    if not isinstance(items, list):
        return items
    out: list[Any] = []
    for item in items:
        if isinstance(item, Mapping) and isinstance(item.get(key), str):
            text = redact_comment(item[key], engine)
            if text != item[key]:
                item = {**item, key: text}
        out.append(item)
    return out if any(a is not b for a, b in zip(out, items, strict=True)) else items


def raw_collection_settings(source_engine: str | None, metadata: object) -> SpanSettings:
    """The span settings a raw collection-script file reports in its ``metadata.settings``
    (``sql_mode``, ``standard_conforming_strings``, #1482); none: the engine's defaults."""
    if isinstance(metadata, str):
        import json

        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = None
    reported = metadata.get("settings") if isinstance(metadata, Mapping) else None
    return span_settings(source_engine, reported if isinstance(reported, Mapping) else None)


def _reported_settings(data: Any, source_engine: str | None) -> SpanSettings | None:
    """The source settings a collector output or a parsed collection reports, or ``None``."""
    metadata = data.get("metadata") if isinstance(data, Mapping) else None
    if isinstance(metadata, str):
        return raw_collection_settings(source_engine, metadata)
    if not isinstance(metadata, Mapping):
        return None
    source = metadata.get("source_database")
    if isinstance(source, Mapping) and isinstance(source.get("settings"), Mapping):
        return span_settings_of(data)
    if isinstance(metadata.get("settings"), Mapping):
        return raw_collection_settings(source_engine, metadata)
    return None


_TEXT_KEYS = {
    "query_text": redact_literals,
    # #1875: the statement with its views resolved, built from redacted text, redacted
    # again so a later path that builds it otherwise cannot keep a literal.
    "view_resolved_text": redact_literals,
    "definition": redact_definition,
    # #1652: a routine's or a MySQL event's comment, which can hold a value as any comment.
    "routine_comment": lambda text, engine, _settings: redact_comment(text, engine),
    "event_comment": lambda text, engine, _settings: redact_comment(text, engine),
}


def redact_values(
    data: Any, source_engine: str | None, settings: SpanSettings | None = None
) -> Any:
    """``data`` (any JSON value: a live collector's stage, a collector output) with every
    ``query_text`` and ``definition`` string and every ``query_tags`` entry redacted,
    however deep, read with ``settings``: by default the ones ``data`` reports (a
    collector output's ``metadata.source_database.settings``, a parsed collection's
    ``metadata.settings``), else the active ones. A new value; the input is not changed.
    Idempotent."""
    if settings is None:
        settings = _reported_settings(data, source_engine)
    if isinstance(data, Mapping):
        out: dict[Any, Any] = {}
        for key, value in data.items():
            redact = _TEXT_KEYS.get(key) if isinstance(key, str) else None
            if key == "definition" and isinstance(value, str):
                # With the row's routine language (#2540).
                out[key] = redact_definition(
                    value, source_engine, settings, language=_language_of(data)
                )
            elif redact is not None and isinstance(value, str):
                out[key] = redact(value, source_engine, settings)
            elif key == "query_tags" and isinstance(value, list):
                tags = [
                    redact_comment(t, source_engine) if isinstance(t, str) else t for t in value
                ]
                out[key] = (
                    list(dict.fromkeys(tags)) if all(isinstance(t, str) for t in tags) else tags
                )
            else:
                out[key] = redact_values(value, source_engine, settings)
        return out
    if isinstance(data, list):
        return [redact_values(item, source_engine, settings) for item in data]
    return data
