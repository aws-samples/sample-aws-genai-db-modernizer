# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A credential value continued where the line-by-line reading of #2604 cannot see it.

#2604 masks the later lines of a value that runs on past its raw line. One shape
went on past something else and kept its second part:

- #2661: a YAML plain value continued on a more indented line (``password: <a>`` then
  ``  <b>``), which YAML reads as one value, ``<a> <b>``.

Every value here is synthetic and built at run time.
"""

from __future__ import annotations

import pytest

from ci.llm import private_scan
from src.shared.secret_scan import credential_spans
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
    "indented-lines": lambda n: "password: " + _A + "\n" + "\n".join(["  " + _B] * n),
    "plain-values": lambda n: "\n".join(["password: " + _A + "\n  " + _B] * n),
}


@pytest.mark.parametrize("make", [pytest.param(m, id=k) for k, m in _SHAPES.items()])
def test_the_continued_value_scan_is_linear(make) -> None:  # type: ignore[no-untyped-def]
    assert_linear(make, lambda text: scrub_comment(text), sizes=(250, 2_000))
    assert_linear(
        make,
        lambda text: private_scan.redact(text, narrow_key_names=True),
        sizes=(250, 2_000),
    )
