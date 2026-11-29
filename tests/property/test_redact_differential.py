# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Redaction never shows a character main's redaction masks (#2635).

``src/tools/sql/redact_baseline.py`` is main's redaction, pinned
(``tests/unit/tools/sql/test_redact_baseline_pinned.py``). The public redaction masks the
union of what it masks and what the newer readings mask (Db2's own reading of a
backslash, #2537). This test checks the union against the baseline differentially, on
generated text in every dialect, Db2 with dynamic SQL (``EXECUTE``, ``EXECUTE
IMMEDIATE``, ``PREPARE``) and strings ending in a backslash, whole or cut. No secret word
the baseline does not show is shown, whole or in part (any 3-character piece), in query
or definition mode, and redacting the result again changes nothing wherever it does for
the baseline. The values are synthetic.
"""

from __future__ import annotations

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


@settings(max_examples=scaled(3000), deadline=None, suppress_health_check=list(HealthCheck))
@given(_ENGINES, _SETTINGS, _TEXT)
# The review of #2635: dynamic SQL ending in a backslash, where main's confirming passes
# mask what the newer reading alone shows.
@example("db2", SpanSettings(), "EXECUTE '\\'\\''\x01")
@example("db2", SpanSettings(), "EXECUTE IMMEDIATE '\\'' 'C\\''EXEC IMMEDIATE '\x01'")
@example("db2", SpanSettings(), "select a from t where n <> 'C:\\' and m = '\x01' and k = 1")
def test_redaction_never_shows_what_mains_redaction_masks(
    engine: str, reading: SpanSettings, body: str
) -> None:
    text, words = _with_secrets(body)
    for public, baseline in (
        (redact.redact_literals, redact_baseline.redact_literals),
        (redact.redact_definition, redact_baseline.redact_definition),
    ):
        out = public(text, engine, reading)
        before = baseline(text, engine, reading)
        for word in words:
            if word not in before:
                assert not _shown_part(word, out, words), (public.__name__, text, out, word)
        # Main's redaction is not idempotent on some dynamic SQL strings that end in a
        # backslash (#2636); where it is, so is the union.
        if baseline(before, engine, reading) == before:
            assert public(out, engine, reading) == out, (public.__name__, engine, text, out)
