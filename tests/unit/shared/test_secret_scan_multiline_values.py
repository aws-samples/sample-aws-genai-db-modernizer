# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A credential value that spans lines is masked on every line it runs over (#2604).

The key-value rules read one line at a time, so a SQL string literal that goes on past
its line (``SET @p = 'password=<a>`` then ``<b>';``), a quoted value that does not
close on its line, and a YAML flow sequence or mapping that does not close on its line
(``password: [<a>,`` then ``<b>]``) kept their later lines. The later lines are now
masked up to the quote or bracket that closes the value; when none does, every later
line is masked and the CI redaction is incomplete, so the file is withheld. Every value
here is synthetic and built at run time.
"""

from __future__ import annotations

import pytest

from ci.llm import private_scan
from src.shared.secret_scan import credential_spans, secret_findings
from src.tools.sql.redact import scrub_comment
from tests.unit.tools.sql._timing import assert_linear

_A, _B = "Ab1" + "Cd2" + "x9", "Ef3" + "Gh4" + "y8"  # pragma: allowlist secret
_ENGINES = [None, "mysql", "postgresql", "sqlserver", "oracle"]


def _redactions(text: str) -> list[private_scan.Redaction]:
    return [private_scan.redact(text, narrow_key_names=narrow) for narrow in (False, True)]


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("SET @p = 'password={a}\n{b}';\nSELECT 1;", ("';", "SELECT 1;")),
        ("SET @p = 'password={a}\n  more {b}\n  {b}';", ("';",)),
        ("UPDATE cfg SET v = 'token={a}\n{b}' WHERE id = 1;", ("' WHERE id = 1;",)),
        ("password: '{a}\n{b}'\nuser: app", ("'", "user: app")),
        ('password = "{a}\n{b}" AND x = 1', ('" AND x = 1',)),
    ],
    ids=["sql-literal", "sql-literal-three-lines", "token", "yaml-quoted", "double-quoted"],
)
def test_a_string_that_goes_on_past_its_line_masks_its_later_lines(
    engine: str | None, text: str, kept: tuple[str, ...]
) -> None:
    """The later lines are masked up to the quote that closes the string, and the text
    after that quote stays."""
    text = text.format(a=_A, b=_B)
    masked = scrub_comment(text, source_engine=engine)
    assert _A not in masked and _B not in masked, masked
    for rest in kept:
        assert rest in masked, (rest, masked)
    for out in _redactions(text):
        assert _A not in out.text and _B not in out.text, out.text
        assert out.complete, out.text
        for rest in kept:
            assert rest in out.text, (rest, out.text)
    assert any(f.endswith("line 2") for f in secret_findings(text, source_engine=engine))


@pytest.mark.parametrize(
    "text",
    ["password: [{a},\n  {b}]\nuser: app", "password: {{current: {a},\n  next: {b}}}\nuser: app"],
    ids=["flow-sequence", "flow-mapping"],
)
def test_a_flow_collection_that_does_not_close_on_its_line_masks_its_later_lines(
    text: str,
) -> None:
    """Comment masking, which has no file to withhold, masks the later lines up to the
    closing bracket; the CI redaction still withholds the file, as since #2595."""
    text = text.format(a=_A, b=_B)
    masked = scrub_comment(text)
    assert _A not in masked and _B not in masked, masked
    assert masked.endswith("\nuser: app"), masked
    for out in _redactions(text):
        assert not out.complete
        assert _B not in out.text, out.text


@pytest.mark.parametrize(
    "text",
    ["SET @p = 'password={a}\n{b}\n{b}", "password: [{a},\n{b},\n{b}"],
    ids=["string", "flow"],
)
def test_a_value_that_never_closes_masks_the_rest_of_the_text(text: str) -> None:
    text = text.format(a=_A, b=_B)
    assert _B not in scrub_comment(text)
    spans = credential_spans(text)
    assert spans[-1][1] == len(text)
    for out in _redactions(text):
        assert not out.complete
        assert _B not in out.text


@pytest.mark.passes_on_main  # what must not change: a value that ends keeps the next line
@pytest.mark.parametrize(
    "text",
    [
        "password='{a}'\nuser: {b}",
        "SET @p = 'password={a} and more\n{b}';",
        "-- the admin's password={a}\n-- {b}",
        "Plan B's password={a}\n{b}",
        "password: [{a}]\n{b}",
        "password: {a}\n{b}",
        'x = "a\\" password={a}"\n{b}',
        'DB_PASSWORD={a}:"x\nexport {b}=1',
    ],
    ids=[
        "closed-quote",
        "value-ends-at-whitespace",
        "possessive",
        "one-letter-word",
        "closed-flow",
        "unquoted",
        "closed-string",
        "quote-inside-an-unquoted-value",
    ],
)
def test_a_value_that_ends_on_its_line_keeps_the_next_line(text: str) -> None:
    text = text.format(a=_A, b=_B)
    assert _A not in scrub_comment(text)
    assert _B in scrub_comment(text)
    for out in _redactions(text):
        assert _B in out.text, out.text
        assert out.complete, out.text


# Each shape is ``n`` lines of values that do not close on their line: the scan must
# grow linearly with ``n``, never quadratically.
_SHAPES = {
    "unclosed-single-quotes": lambda n: "\n".join(["password='" + _A] * n),
    "unclosed-double-quotes-inside-a-single": lambda n: "SET @p = 'password="
    + _A
    + "\n"
    + "\n".join(['token="' + _B] * n),
    "unclosed-flows": lambda n: "\n".join(["password: [" + _A + ","] * n),
    "sql-literal-lines": lambda n: "SET @p = 'password=" + _A + "\n" + (_B + "\n") * n + "';",
}


@pytest.mark.passes_on_main  # a cost guard: main reads no later lines to time
@pytest.mark.parametrize("make", [pytest.param(m, id=k) for k, m in _SHAPES.items()])
def test_the_scan_is_linear_in_the_lines_a_value_spans(make) -> None:  # type: ignore[no-untyped-def]
    assert_linear(make, lambda text: scrub_comment(text), sizes=(250, 2_000))
    assert_linear(
        make,
        lambda text: private_scan.redact(text, narrow_key_names=True),
        sizes=(250, 2_000),
    )


# -- #2658 review: dialects, doubled quotes and every line break ---------------------


@pytest.mark.parametrize("engine", _ENGINES)
def test_a_backslash_before_the_string_never_keeps_the_later_lines(engine: str | None) -> None:
    """In SQL Server and Oracle ``'C:\\dir\\'`` closes at its last quote; read as an
    escape it does not. The later lines are masked in the reading that masks more, in
    every dialect and with none."""
    text = "SELECT 'C:\\dir\\', 'password=" + _A + "\n" + _B + "';"
    assert _B not in scrub_comment(text, source_engine=engine)
    spans = credential_spans(text, source_engine=engine)
    at = text.index(_B)
    assert any(a <= at and at + len(_B) <= b for a, b in spans), spans
    for out in _redactions(text):
        assert _B not in out.text, out.text


_C = "Jk5" + "Lm6" + "z7"  # pragma: allowlist secret


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize(
    "text",
    ["SET @p = 'password={a}''{b}\n{c}';", "SET @p = 'password={a}''\n{c}';"],
    ids=["doubled-quote-inside", "doubled-quote-at-the-end"],
)
def test_a_doubled_quote_in_the_value_never_stops_the_later_lines(
    engine: str | None, text: str
) -> None:
    """SQL's doubled quote is a quote inside the string, so the value runs on over it
    and over the line break."""
    text = text.format(a=_A, b=_B, c=_C)
    masked = scrub_comment(text, source_engine=engine)
    assert _A not in masked and _B not in masked and _C not in masked, masked
    assert masked.endswith("';"), masked
    for out in _redactions(text):
        assert _A not in out.text and _B not in out.text and _C not in out.text, out.text


@pytest.mark.parametrize(
    "brk",
    ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"],
    ids=["lf", "crlf", "cr", "vt", "ff", "fs", "gs", "rs", "nel", "ls", "ps"],
)
@pytest.mark.parametrize(
    "shape", ["SET @p = 'password={a}{brk}{b}';", "password: [{a},{brk}{b}]"], ids=["sql", "flow"]
)
def test_every_line_break_splitlines_reads_ends_the_line(brk: str, shape: str) -> None:
    """A value that reaches a line break of any kind ``str.splitlines`` reads goes on to
    the next line, as it does at ``\\n``."""
    text = shape.format(a=_A, b=_B, brk=brk)
    assert _B not in scrub_comment(text)
    for out in _redactions(text):
        assert _B not in out.text, out.text
