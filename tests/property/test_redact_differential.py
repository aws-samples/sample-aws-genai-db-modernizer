# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Redaction never shows a character main's redaction masks (#2635).

``src/tools/sql/redact_baseline.py`` is main's redaction, pinned
(``tests/unit/tools/sql/test_redact_baseline_pinned.py``). The public redaction masks the
union of what it masks and what the newer readings mask (Db2's own reading of a
backslash, #2537; a PL/Python or PL/v8 body's own strings, #2540; a body in another
procedural language masked whole, #2638). This test checks the
union against the baseline differentially, on generated text in every dialect: Db2 with
dynamic SQL (``EXECUTE``, ``EXECUTE IMMEDIATE``, ``PREPARE``) and strings ending in a
backslash, and PL/Python and PL/v8 bodies with their language named in the text or
recorded for the routine, whole or cut. No secret word the baseline does not show is
shown, whole or in part (any 3-character piece), in query or definition mode, and
redacting the result again changes nothing (#2636; for PL bodies, wherever it does for
the baseline). The values are synthetic.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from src.shared.sql_spans import SpanSettings
from src.tools.sql import redact, redact_baseline
from tests.hypothesis_examples import scaled

_SECRET = "\x01"
_SOUP = [
    "'",
    "\\",
    "\\'",
    "''",
    '"',
    " ",
    _SECRET,
    "C",
    "x",
    " = ",
    ")",
    "(",
    ",",
    ";",
    " AS ",
    "-- ",
    "/*",
    "*/",
    "\n",
    "EXECUTE ",
    "EXECUTE IMMEDIATE ",
    "EXEC IMMEDIATE ",
    "PREPARE s FROM ",
    "EXEC ",
    "'C:\\'",
    "E'",
    "N'",
    "$$",
    "LIKE ",
    "1",
]
_TEXT = st.tuples(st.lists(st.sampled_from(_SOUP), max_size=30).map("".join), st.floats(0, 2)).map(
    lambda pair: pair[0][: round(len(pair[0]) * pair[1])] if pair[1] < 1 else pair[0]
)
_ENGINES = st.sampled_from(["db2", "db2", "db2", "mysql", "postgresql", "sqlserver", "oracle", ""])
_SETTINGS = st.sampled_from(
    [
        SpanSettings(),
        SpanSettings(no_backslash_escapes=True),
        SpanSettings(standard_conforming_strings=False),
    ]
)


def _with_secrets(text: str) -> tuple[str, list[str]]:
    """``text`` with each secret mark replaced by its own word."""
    pieces = text.split(_SECRET)
    words = [f"Zsec{n:03d}" for n in range(1, len(pieces))]
    out = pieces[0] + "".join(w + p for w, p in zip(words, pieces[1:], strict=True))
    return out, words


def _shown_part(word: str, out: str, words: list[str]) -> str | None:
    """The first 3-character piece of ``word`` that ``out`` shows, once every other
    secret word ``out`` shows is taken out (they share pieces such as ``sec``), else
    ``None``: a value shown in part is shown."""
    rest = out
    for other in words:
        if other != word:
            rest = rest.replace(other, " ")
    for at in range(len(word) - 2):
        if word[at : at + 3] in rest:
            return word[at : at + 3]
    return None


def _baseline_or_nothing(baseline: Callable[..., str], text: str, *args: object) -> str:
    """The baseline's redaction of ``text``, or ``""`` where it runs out of stack (#2643):
    it shows nothing then, so the union may show nothing either."""
    try:
        return baseline(text, *args)
    except RecursionError:
        return ""


@settings(max_examples=scaled(3000), deadline=None, suppress_health_check=list(HealthCheck))
@given(_ENGINES, _SETTINGS, _TEXT)
# The review of #2635: dynamic SQL ending in a backslash, where main's confirming passes
# mask what the newer reading alone shows.
@example("db2", SpanSettings(), "EXECUTE '\\'\\''\x01")
@example("db2", SpanSettings(), "EXECUTE IMMEDIATE '\\'' 'C\\''EXEC IMMEDIATE '\x01'")
@example("db2", SpanSettings(), "select a from t where n <> 'C:\\' and m = '\x01' and k = 1")
# #2636: a dynamic SQL string that reads back as another string once escaped again.
@example("", SpanSettings(), "EXECUTE 'C:\\'' AND b = '\x01'")
@example("", SpanSettings(), "$$LIKE 1EXECUTE 'C:\\'\x01")
@example("postgresql", SpanSettings(), "EXEC E')x\n\\/* AS C\\'\")N'EXEC ,'\x01")
# #2643: main's redaction runs out of stack on hundreds of nested comments it reads as code.
@example("mysql", SpanSettings(), "/*!" * 500 + "'\\\x01")
@example("postgresql", SpanSettings(), "-- " * 600 + "'\x01")
def test_redaction_never_shows_what_mains_redaction_masks(
    engine: str, reading: SpanSettings, body: str
) -> None:
    text, words = _with_secrets(body)
    for public, baseline in (
        (redact.redact_literals, redact_baseline.redact_literals),
        (redact.redact_definition, redact_baseline.redact_definition),
    ):
        out = public(text, engine, reading)
        before = _baseline_or_nothing(baseline, text, engine, reading)
        for word in words:
            if word not in before:
                assert not _shown_part(word, out, words), (public.__name__, text, out, word)
        # Main's redaction is not idempotent on some dynamic SQL strings that end in a
        # backslash; the union is, there too (#2636).
        assert public(out, engine, reading) == out, (public.__name__, engine, text, out)


_PL_SOUP = [
    *_SOUP,
    "`",
    '"""',
    "'''",
    '\\"',
    "#",
    "//",
    "+",
    "plpy.execute(",
    "${",
    "}",
    "/",
    " /`/",
]
_PL_BODY = st.tuples(
    st.lists(st.sampled_from(_PL_SOUP), max_size=30).map("".join), st.floats(0, 2)
).map(lambda pair: pair[0][: round(len(pair[0]) * pair[1])] if pair[1] < 1 else pair[0])
_PL_SHAPES = st.sampled_from(
    [
        "CREATE FUNCTION f() RETURNS text LANGUAGE {lang} AS $function$ {body} $function$",
        "CREATE FUNCTION f() RETURNS text AS $$ {body} $$ LANGUAGE {lang};",
        "DO LANGUAGE {lang} $$ {body} $$",
        "DO $${body}$$ LANGUAGE {lang}",
        "CREATE FUNCTION f() RETURNS text AS $$ {body} $$",
        "CREATE FUNCTION f() RETURNS text AS '{body}' LANGUAGE {lang}",
        "CREATE FUNCTION f() RETURNS text LANGUAGE /*c*/ {lang} AS $$ {body} $$",
    ]
)


# A differential guard: main shows what main shows, so it passes there (#2637, #2638).
@pytest.mark.passes_on_main
@settings(max_examples=scaled(3000), deadline=None, suppress_health_check=list(HealthCheck))
@given(
    st.sampled_from(["plpython3u", "plv8", "pljs", "plperl", "pltcl", "pllua", "plr"]),
    _PL_SHAPES,
    _PL_BODY,
    st.booleans(),
)
# The review of #2635: a PL/v8 body where main's confirming passes mask what the PL
# reading alone shows, whole and cut.
@example("plv8", "DO $${body}$$ LANGUAGE {lang}", "'\\'\"'``\"'\"'\\''\"'\"\x01)", False)
@example("plv8", "DO LANGUAGE {lang} $${body}", "'\\'\"'``\"'\"'\\''\"'\"\x01", False)
@example("plpython3u", "DO LANGUAGE {lang} $$ {body} $$", 'return "\x01"', False)
# #2638: a language whose strings redaction does not read.
@example(
    "plperl",
    "CREATE FUNCTION f() RETURNS text LANGUAGE {lang} AS $function$ {body} $function$",
    'my $x = "\x01"; return $x;',
    False,
)
@example("pltcl", "DO $${body}$$ LANGUAGE {lang}", "return {\x01}", True)
# #2637: a quote in a comment or a regular expression, and a single-quoted body.
@example(
    "plpython3u",
    "CREATE FUNCTION f() RETURNS text LANGUAGE {lang} AS $function$ {body} $function$",
    "*/'\nEXECUTE '\x01",
    False,
)
@example(
    "plpython3u",
    "CREATE FUNCTION f() RETURNS text LANGUAGE {lang} AS $function$ {body} $function$",
    "*/'\nEXECUTE '*/\x01",
    False,
)
@example("plpython3u", "DO LANGUAGE {lang} $$ {body} $$", "# don't\nx = '\x01'", False)
@example("plv8", "DO LANGUAGE {lang} $$ {body} $$", "// it's\nvar s = '\x01';", False)
@example("plv8", "DO LANGUAGE {lang} $$ {body} $$", "var r = /`/; var s = `\x01`;", False)
@example("plv8", "DO LANGUAGE {lang} $$ {body} $$", "var s = `${ x /* ` */ } \x01`;", False)
@example(
    "plpython3u",
    "CREATE FUNCTION f() RETURNS text AS '{body}' LANGUAGE {lang}",
    'return "\x01"',
    True,
)
def test_pl_redaction_never_shows_what_mains_redaction_masks(
    language: str, shape: str, body: str, recorded: bool
) -> None:
    text, words = _with_secrets(shape.format(lang=language, body=body))
    given_language = language if recorded else None
    cases = [
        (
            lambda t: redact.redact_definition(t, "postgresql", language=given_language),
            lambda t: redact_baseline.redact_definition(t, "postgresql"),
        ),
        (
            lambda t: redact.redact_literals(t, "postgresql"),
            lambda t: redact_baseline.redact_literals(t, "postgresql"),
        ),
    ]
    for public, baseline in cases:
        out = public(text)
        before = baseline(text)
        for word in words:
            if word not in before:
                assert not _shown_part(word, out, words), (text, before, out, word)
        if baseline(before) == before:
            assert public(out) == out, (text, out)
