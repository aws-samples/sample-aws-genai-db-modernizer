# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A credential value continued where the line-by-line reading of #2604 cannot see it.

#2604 masks the later lines of a value that runs on past its raw line. Three shapes
went on past something else and kept their second part:

- #2659: an escaped line break (``\\n``) inside one JSON string, where the string's
  text goes on to a new line only once the string is decoded;
- #2660: the next JSONL record, or the next string of pretty-printed JSON, that a
  tool's output was split into;
- #2661: a YAML plain value continued on a more indented line (``password: <a>`` then
  ``  <b>``), which YAML reads as one value, ``<a> <b>``.

Every value here is synthetic and built at run time.
"""

from __future__ import annotations

import json

import pytest

from ci.llm import private_scan
from src.shared.secret_scan import credential_spans, secret_findings
from src.tools.sql.redact import scrub_comment
from tests.unit.tools.sql._timing import assert_linear

_A, _B = "Ab1" + "Cd2" + "x9", "Ef3" + "Gh4" + "y8"  # pragma: allowlist secret
_ENGINES = [None, "mysql", "postgresql", "sqlserver", "oracle"]


def _redactions(text: str) -> list[private_scan.Redaction]:
    return [private_scan.redact(text, narrow_key_names=narrow) for narrow in (False, True)]


def _masked_everywhere(text: str, kept: tuple[str, ...], complete: bool = True) -> None:
    """``_B`` is masked by comment masking, the spans and both CI redactions, and the
    text in ``kept`` stays in each."""
    for engine in _ENGINES:
        masked = scrub_comment(text, source_engine=engine)
        assert _A not in masked and _B not in masked, (engine, masked)
        for rest in kept:
            assert rest in masked, (engine, rest, masked)
    at = text.index(_B)
    spans = credential_spans(text)
    assert any(a <= at and at + len(_B) <= b for a, b in spans), spans
    for out in _redactions(text):
        assert _A not in out.text and _B not in out.text, out.text
        assert out.complete is complete, out.text
        for rest in kept:
            assert rest in out.text, (rest, out.text)


# -- #2659: an escaped line break inside one JSON string ------------------------------


@pytest.mark.parametrize(
    ("make", "kept"),
    [
        (lambda: json.dumps({"t": "SET @p = 'password=" + _A + "\n" + _B + "';"}), ("';",)),
        (
            lambda: json.dumps({"t": "SET @p = 'password=" + _A + "\n" + _B + "';\nSELECT 1;"}),
            ("';", "SELECT 1;"),
        ),
        (
            lambda: json.dumps({"t": "password: " + _A + "\n  " + _B + "\nuser: app"}),
            ("user: app",),
        ),
        (
            lambda: json.dumps(
                {"input": json.dumps({"t": "SET @p = 'password=" + _A + "\r\n" + _B + "';"})}
            ),
            ("';",),
        ),
        (
            lambda: json.dumps(
                {"t": "UPDATE cfg SET v = 'token=" + _A + "\n" + _B + "' WHERE id = 1;"}
            ),
            ("' WHERE id = 1;",),
        ),
    ],
    ids=["sql-literal", "then-sql", "yaml-plain", "json-in-json-crlf", "token"],
)
def test_an_escaped_line_break_in_one_json_string_keeps_no_part_of_the_value(make, kept) -> None:  # type: ignore[no-untyped-def]
    """The string's text is read as the lines it decodes to: the part after the escaped
    line break is masked up to the quote or bracket that closes the value."""
    text = make()
    _masked_everywhere(text, kept)
    assert any(
        f.startswith("password value") or f.startswith("token value") for f in secret_findings(text)
    )


def test_an_escaped_value_that_never_closes_withholds_the_file() -> None:
    text = json.dumps({"t": "SET @p = 'password=" + _A + "\n" + _B + "\nmore"})
    for out in _redactions(text):
        assert _B not in out.text, out.text
        assert not out.complete
    assert _B not in scrub_comment(text)


@pytest.mark.passes_on_main  # what must not change: a value that ends with its line
@pytest.mark.parametrize(
    "make",
    [
        lambda: json.dumps({"t": "DB_PASSWORD=" + _A + "\nOTHER=" + _B}),
        lambda: json.dumps({"t": "password='" + _A + "'\nuser: " + _B}),
        lambda: json.dumps({"t": "password: " + _A + "\nuser: " + _B}),
        lambda: json.dumps({"t": "password=" + _A + "\n" + _B + '"x'}),
    ],
    ids=["env-file", "closed-quote", "yaml-sibling", "unquoted-in-the-string"],
)
def test_a_value_that_ends_before_an_escaped_line_break_keeps_the_next_line(make) -> None:  # type: ignore[no-untyped-def]
    text = make()
    for out in _redactions(text):
        assert _A not in out.text, out.text
        assert _B in out.text, out.text
        assert out.complete, out.text


def _nested(text: str, levels: int) -> str:
    for _ in range(levels):
        text = json.dumps({"t": text})
    return text


@pytest.mark.parametrize("levels", [1, 2, 3, 4])
def test_strings_nested_to_the_levels_read_mask_the_value(levels: int) -> None:
    text = _nested("SET @p = 'password=" + _A + "\n" + _B + "';", levels)
    for out in _redactions(text):
        assert _A not in out.text and _B not in out.text, out.text
        assert out.complete, out.text


@pytest.mark.parametrize("levels", [5, 6])
def test_strings_nested_deeper_than_the_levels_read_withhold_the_file(levels: int) -> None:
    """Below ``_STRING_LEVELS`` the scan cannot tell where a value goes on, so a pair
    there makes the CI redaction incomplete (#2675 review)."""
    text = _nested("SET @p = 'password=" + _A + "\n" + _B + "';", levels)
    for out in _redactions(text):
        assert _A not in out.text, out.text
        assert not out.complete, out.text


# -- #2660: a value carried into the next JSONL record or JSON string ------------------


@pytest.mark.parametrize(
    ("make", "kept"),
    [
        (
            lambda: json.dumps({"t": "SET @p = 'password=" + _A})
            + "\n"
            + json.dumps({"t": _B + "';"}),
            ('{"t": "',),
        ),
        (
            lambda: json.dumps(
                {"x": ["SET @p = 'password=" + _A, _B + "';", "SELECT 1;"]}, indent=2
            ),
            ('"SELECT 1;"', '"x": ['),
        ),
        (
            lambda: json.dumps({"t": "SET @p = 'password=" + _A})
            + "\n"
            + json.dumps({"t": "more " + _B})
            + "\n"
            + json.dumps({"t": _B + "' WHERE id = 1;"}),
            ("' WHERE id = 1;",),
        ),
        (
            lambda: json.dumps({"t": "SET @p = 'password=" + _A}) + json.dumps({"t": _B + "';"}),
            ("';",),
        ),
    ],
    ids=["two-records", "pretty-printed", "three-records", "records-on-one-line"],
)
def test_a_value_carried_into_the_next_json_string_keeps_no_part_of_it(make, kept) -> None:  # type: ignore[no-untyped-def]
    """The JSON strings are read in order as lines. Where a value still open at the end
    of one string goes on is a guess (a later quote may be an apostrophe in prose), so
    the CI redaction withholds the file, and comment masking, which has nothing to
    withhold, masks the next strings up to the quote that closes the value. A JSON key
    is no part of it and stays."""
    text = make()
    for engine in _ENGINES:
        masked = scrub_comment(text, source_engine=engine)
        assert _A not in masked and _B not in masked, (engine, masked)
        for rest in kept:
            assert rest in masked, (engine, rest, masked)
    at = text.index(_B)
    assert any(a <= at and at + len(_B) <= b for a, b in credential_spans(text))
    for out in _redactions(text):
        assert _A not in out.text, out.text
        assert not out.complete, out.text


def test_a_carried_value_that_never_closes_withholds_the_file() -> None:
    text = "\n".join(json.dumps({"t": t}) for t in ("SET @p = 'password=" + _A, _B, "more"))
    for out in _redactions(text):
        assert _A not in out.text, out.text
        assert not out.complete
    assert _B not in scrub_comment(text)


@pytest.mark.passes_on_main  # what must not change: a value that closes keeps the next string
@pytest.mark.parametrize(
    "make",
    [
        lambda: json.dumps({"t": "SET @p = 'password=" + _A + "';"}) + "\n" + json.dumps({"t": _B}),
        lambda: json.dumps({"t": "password=" + _A}) + "\n" + json.dumps({"t": _B + "'"}),
        lambda: json.dumps({"t": "the admin's password=" + _A})
        + "\n"
        + json.dumps({"t": _B + "'"}),
        lambda: json.dumps({"password": _A, "user": _B}, indent=2),
    ],
    ids=["closed-literal", "unquoted", "possessive", "pretty-object"],
)
def test_a_value_that_ends_in_its_string_keeps_the_next_string(make) -> None:  # type: ignore[no-untyped-def]
    text = make()
    for out in _redactions(text):
        assert _A not in out.text, out.text
        assert _B in out.text, out.text
        assert out.complete, out.text


@pytest.mark.passes_on_main  # what must not change: a quoted run outside JSON is no string
@pytest.mark.parametrize(
    "text",
    [
        '-- 5" display; password = \'{a}"""{b}',
        'say "x" password=\'{a}" then "{b}\'',
    ],
    ids=["sql-comment", "prose"],
)
def test_a_quoted_run_where_json_puts_no_string_carries_no_value(text: str) -> None:
    """A ``"`` run JSON could not hold (after a word, before one) is read as no JSON
    string, so a value whose end its line shows is not carried and the file is kept."""
    text = text.format(a=_A, b=_B)
    for out in _redactions(text):
        assert _A not in out.text, out.text
        assert out.complete, out.text


# -- #2661: a YAML plain value continued on a more indented line ----------------------


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("password: {a}\n  {b}\nuser: app", ("user: app",)),
        ("db:\n  password: {a}\n    {b}\n    {b}\n  user: app", ("  user: app",)),
        ("- password: {a}\n   {b}\n  user: app", ("  user: app",)),
        ("password: {a}\n\n  {b}\nuser: app", ("user: app",)),
        ("api_key: {a}\n  {b}", ()),
        ("'password': {a}\n  {b}\nuser: app", ("user: app",)),
    ],
    ids=[
        "top-level",
        "nested-three-lines",
        "sequence-item",
        "blank-line",
        "end-of-text",
        "quoted-key",
    ],
)
def test_a_yaml_plain_value_continued_on_an_indented_line_keeps_no_part_of_it(
    text: str, kept: tuple[str, ...]
) -> None:
    """YAML reads the more indented lines as the rest of the value: they are masked,
    and the next line at the key's indentation or less stays."""
    _masked_everywhere(text.format(a=_A, b=_B), kept)


@pytest.mark.passes_on_main  # what must not change: the value ends with its line
@pytest.mark.parametrize(
    "text",
    [
        "password: {a}\n{b}: 1",
        "- password: {a}\n  user: {b}",
        "db:\n  password: {a}\n  {b}: 1",
        "password: '{a}'\nuser: {b}",
        "password: {a} # note\nuser: {b}",
        "password = {a}\n  {b}",
        "Set the password: {a}\n  {b}",
    ],
    ids=[
        "next-key",
        "sibling-in-a-sequence-item",
        "sibling-at-the-key-column",
        "quoted-value",
        "comment",
        "equals",
        "prose",
    ],
)
def test_a_yaml_value_that_ends_with_its_line_keeps_the_next_line(text: str) -> None:
    text = text.format(a=_A, b=_B)
    assert _B in scrub_comment(text)
    for out in _redactions(text):
        assert _A not in out.text, out.text
        assert _B in out.text, out.text
        assert out.complete, out.text


# -- cost -------------------------------------------------------------------------------

_SHAPES = {
    "escaped-lines-in-one-string": lambda n: json.dumps(
        {"t": "SET @p = 'password=" + _A + "\n" + "\n".join([_B] * n) + "';"}
    ),
    "unclosed-values-in-strings": lambda n: json.dumps(["password='" + _A] * n, indent=0),
    "records-of-unclosed-values": lambda n: "\n".join(
        json.dumps({"t": "SET @p = 'password=" + _A}) for _ in range(n)
    ),
    "records-a-value-runs-over": lambda n: json.dumps({"t": "SET @p = 'password=" + _A})
    + "\n"
    + "\n".join(json.dumps({"t": _B}) for _ in range(n))
    + "\n"
    + json.dumps({"t": "';"}),
    "nested-strings": lambda n: json.dumps({"t": json.dumps(["token='" + _A] * n)}),
    "indented-lines": lambda n: "password: " + _A + "\n" + "\n".join(["  " + _B] * n),
    "plain-values": lambda n: "\n".join(["password: " + _A + "\n  " + _B] * n),
}


@pytest.mark.passes_on_main  # a cost guard: main reads no continued lines to time
@pytest.mark.parametrize("make", [pytest.param(m, id=k) for k, m in _SHAPES.items()])
def test_the_continued_value_scan_is_linear(make) -> None:  # type: ignore[no-untyped-def]
    assert_linear(make, lambda text: scrub_comment(text), sizes=(250, 2_000))
    assert_linear(
        make,
        lambda text: private_scan.redact(text, narrow_key_names=True),
        sizes=(250, 2_000),
    )
