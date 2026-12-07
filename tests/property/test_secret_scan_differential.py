# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The credential scan never masks or finds less than main did (#2595).

``src/shared/secret_scan_baseline.py`` holds main's key-value rules; the public scan
runs them as a first pass and its newer rules (#2247, #2260, #2262, #2263) as a second,
and returns the union. This test checks the union differentially: on generated text in
the shapes the scan reads (SQL in each dialect and none, dynamic SQL, comments, JSON at
two escape levels, YAML, Markdown rows and multi-line tables, and prose; string
prefixes, doubled quotes, brackets, backslashes and quotes inside values), every character the baseline masks is masked by
the public spans, every baseline finding is still a finding, and a secret part the
baseline masks never survives comment masking or a complete CI redaction. The values
are synthetic: random letters and digits.

One documented exception (#2212, ADR-034 Decision 4): a baseline bare secret key whose
exact value is on the reviewed allowlist (``src/shared/secret_scan_allowlist.toml``)
under one of its listed fields is neither found nor masked by the public scan. ``_excused``
names exactly those hits, from the allowlist's own digests, and nothing else is excused.
"""

from __future__ import annotations

import hashlib
import json
import string
from typing import NamedTuple
from unittest import mock

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from ci.llm import private_scan
from src.shared import secret_scan_allowlist
from src.shared import secret_scan_baseline as baseline
from src.shared.secret_scan import credential_spans, secret_findings, secret_kinds
from src.tools.sql.redact import scrub_comment
from tests.hypothesis_examples import scaled

_ENGINES = (None, "mysql", "postgresql", "sqlserver", "oracle")
# A secret part: letters and digits, long enough never to occur in the text around it.
_PART = st.text(alphabet=string.ascii_letters + string.digits, min_size=8, max_size=12)
_KEYS = st.sampled_from(
    ["password", "api_key", "token", "secret", "DB_PASSWORD", "contrasena", "user_password",
     "pwd", "secret_key", "x-api-key", "PASSWORD"]
)  # fmt: skip
_SEPARATORS = st.sampled_from(["=", " = ", ": ", "=", ":\t", " ="])
_MIDDLES = st.sampled_from(
    ["", "'", '"', "\\", "''", '""', "'.", "'+", "'|", "'||", "'=", '".', "\\'", '\\"', "]",
     "[]", "{}", "}", ")", "'}", "',", '",', "\\n", " ", "' ", '" ', "_", "''.", "`", "@", ";",
     "'::", "N'", "q'[", "]'"]
)  # fmt: skip
_QUOTINGS = st.sampled_from(
    ["{v}", "'{v}'", '"{v}"', "N'{v}'", "E'{v}'", "B'{v}'", "X'{v}'", "q'[{v}]'", "U&'{v}'",
     "_utf8mb4'{v}'", "''{v}''", "N''{v}''", "`{v}`", "'{v}", '"{v}', "[{v}]", "{{{v}}}",
     "_{v}", "N'{v}'.", "q''[{v}]''", "'{v}' AND x = 'y'"]
)  # fmt: skip
_CONTEXTS = st.sampled_from(
    ["{p}", "SET @c = '{p}';", "UPDATE cfg SET v = '{p}' WHERE id = 1;",
     "EXEC('ALTER LOGIN sa WITH {p}')", "EXEC(N'ALTER LOGIN sa WITH {p}')",
     "EXEC sp_executesql N'{p}'", "SET @sql = N'{p}';", "EXECUTE IMMEDIATE '{p}';",
     "SELECT format('{p}');", "-- {p}", "/* {p} */", "# {p}", "x = '{p}' + y",
     "conn(\"{p}\")", "SELECT '{p}'::json;", "- {p}", "  {p}", "prose before {p} after",
     "-- the admins' {p}", "Plan B's {p}", "'x' , {p}", "SELECT 'C:\\' , 'x' , {p}",
     "echo '{p}' $X", "| {p} |", "`{p}`", "**{p}**"]
)  # fmt: skip
_WRAPS = st.sampled_from(["raw", "json", "json-in-json", "json-key", "table"])


@st.composite
def _texts(draw: st.DrawFn) -> tuple[str, tuple[str, ...]]:
    head, tail = draw(_PART), draw(_PART)
    value = draw(_QUOTINGS).replace("{v}", head + draw(_MIDDLES) + tail)
    pair = draw(_KEYS) + draw(_SEPARATORS) + value
    line = draw(_CONTEXTS).replace("{p}", pair)
    wrap = draw(_WRAPS)
    if wrap == "table":
        # A Markdown table whose column names a credential: main's column rule (#2595).
        line = "| user | " + draw(_KEYS) + " |\n| --- | --- |\n| app | " + value + " |\n"
    elif wrap == "json":
        line = json.dumps({"text": line})
    elif wrap == "json-in-json":
        line = json.dumps({"input": json.dumps({"text": line})})
    elif wrap == "json-key":
        line = json.dumps({draw(_KEYS): head + draw(_MIDDLES) + tail})
    return line, (head, tail)


def _positions(spans: list[tuple[int, int]]) -> set[int]:
    return {i for a, b in spans for i in range(a, b)}


def _inside(text: str, part: str, spans: list[tuple[int, int]] | set[int]) -> bool:
    """Whether every occurrence of ``part`` lies inside ``spans`` (spans or positions)."""
    covered = spans if isinstance(spans, set) else _positions(spans)
    at = text.find(part)
    if at == -1:
        return False
    while at != -1:
        if not all(i in covered for i in range(at, at + len(part))):
            return False
        at = text.find(part, at + 1)
    return True


def _baseline_pair_spans(text: str, narrow: bool) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    offset = 0
    lines = text.splitlines(keepends=True)
    tables = baseline._table_hits([line.rstrip("\r\n") for line in lines], narrow)
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        found = [span for _kind, span in baseline._pair_hits(body, narrow)]
        found += [span for _kind, span, _key in tables.get(index, [])]
        spans += [(offset + a, offset + b) for a, b in found]
        offset += len(line)
    return spans


class _Excused(NamedTuple):
    findings: set[str]
    positions: set[int]
    kinds: set[str]


_FIELD_CHARS = frozenset(string.ascii_letters + string.digits + "_")


def _skip_quote(body: str, i: int) -> int:
    """``i`` moved back over a quote right before it and the backslashes escaping it."""
    if i and body[i - 1] in "\"'":
        i -= 1
        while i and body[i - 1] == "\\":
            i -= 1
    return i


def _oracle_listed(body: str, span: tuple[int, int]) -> bool:
    """The test's own reading of a listed value, independent of ``listed``: the exact
    value's digest is a key of the allowlist's entries, and walking back from it over an
    optional quote, spaces, one ``:`` or ``=``, spaces and an optional quote reaches a
    whole identifier (after the line start, whitespace or one of ``{[(,"'\\``) that is
    one of the entry's fields."""
    value = body[span[0] : span[1]]
    entry = secret_scan_allowlist._ENTRIES.get(hashlib.sha256(value.encode()).hexdigest())
    if entry is None:
        return False
    i = _skip_quote(body, span[0])
    while i and body[i - 1] in " \t":
        i -= 1
    if not i or body[i - 1] not in ":=":
        return False
    i -= 1
    while i and body[i - 1] in " \t":
        i -= 1
    end = i = _skip_quote(body, i)
    while i and body[i - 1] in _FIELD_CHARS:
        i -= 1
    field = body[i:end]
    if not field or field[0].isdigit():
        return False
    if i and not (body[i - 1].isspace() or body[i - 1] in "{[(,\"'\\"):
        return False
    return field in entry.fields


def _excused(text: str) -> _Excused:
    """The differential's one exception (#2212): each baseline bare secret key whose
    exact value the allowlist lists under the field before it. A line's finding is
    excused only when every bare key on it is listed, and the kind only when every bare
    key in the text is."""
    findings: set[str] = set()
    positions: set[int] = set()
    offset, every, seen = 0, True, False
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        body = line.rstrip("\r\n")
        spans = [
            m.span()
            for m in baseline._BARE_KEY_RE.finditer(body)
            if baseline._bare_secret_key(m.group(0))
        ]
        listed = [span for span in spans if _oracle_listed(body, span)]
        seen = seen or bool(spans)
        every = every and len(listed) == len(spans)
        if spans and len(listed) == len(spans):
            findings.add(f"bare secret key at line {number}")
        positions |= {offset + i for a, b in listed for i in range(a, b)}
        offset += len(line)
    return _Excused(findings, positions, {"bare secret key"} if seen and every else set())


def _check(text: str, parts: tuple[str, ...]) -> None:
    excused = _excused(text)
    base_spans = baseline.credential_spans(text)
    base_positions = _positions(base_spans) - excused.positions
    for engine in _ENGINES:
        assert base_positions <= _positions(credential_spans(text, engine)), (engine, text)
        masked = scrub_comment(text, source_engine=engine)
        for part in parts:
            if _inside(text, part, base_positions):
                assert part not in masked, (engine, text, masked)
    for narrow in (False, True):
        assert set(
            baseline.secret_findings(text, narrow_key_names=narrow)
        ) - excused.findings <= set(secret_findings(text, narrow_key_names=narrow)), (narrow, text)
        out = private_scan.redact(text, narrow_key_names=narrow)
        if out.complete:
            for part in parts:
                if _inside(text, part, _baseline_pair_spans(text, narrow)):
                    assert part not in out.text, (narrow, text, out.text)
    base_kinds = baseline.secret_kinds(text) - excused.kinds
    assert base_kinds <= secret_kinds(text), text
    for engine in _ENGINES:
        assert base_kinds <= secret_kinds(text, source_engine=engine), text


_A, _B = "Ab1Cd2" + "x9", "Ef3Gh4" + "y8"  # pragma: allowlist secret


@pytest.mark.passes_on_main  # a guard: the union never masks or finds less than main
@settings(max_examples=scaled(1000), deadline=None, suppress_health_check=list(HealthCheck))
@given(_texts())
# The six shapes the round-3 review of #2595 found the branch masking less than main.
@example(("SET @c = 'password=_" + _A + _B + "';", (_A, _B)))
@example(("password=N'" + _A + "'." + _B, (_A, _B)))
@example(("SET @c = 'password=" + _A + "'." + _B, (_A, _B)))
@example(("SET @sql = N'ALTER LOGIN sa WITH PASSWORD=N''" + _A + "''." + _B + "''';", (_A, _B)))
@example(("SET @c = 'password=q''[" + _A + _B + "]''';", (_A, _B)))
@example((json.dumps({"cmd": "echo 'password=' " + _A + _B}), (_A, _B)))
# #2630: a doubled quote followed by ``.`` and a word inside a nested value.
@example(("EXEC('ALTER LOGIN sa WITH PASSWORD=''" + _A + "''." + _B + "''')", (_A, _B)))
@example(("SET @sql = 'ALTER LOGIN sa WITH PASSWORD=''" + _A + "''" + _B + "''';", (_A, _B)))
# #2604: a SQL string literal and a YAML flow sequence that go on past their line.
@example(("SET @p = 'password=" + _A + "\n" + _B + "';", (_A, _B)))
@example(("password: [" + _A + ",\n  " + _B + "]", (_A, _B)))
# #2661: a YAML plain value continued on a more indented line.
@example(("password: " + _A + "\n  " + _B + "\nuser: app", (_A, _B)))
# #2659: an escaped line break inside one JSON string.
@example((json.dumps({"t": "SET @p = 'password=" + _A + "\n" + _B + "';"}), (_A, _B)))
# #2660: a value carried into the next JSONL record.
@example(
    (json.dumps({"t": "SET @p = 'password=" + _A}) + "\n" + json.dumps({"t": _B + "';"}), (_A, _B))
)
# #2634: a made-up pronounceable value after a token name.
@example(("token: Borelatimuka" + "Sepinofodaru", ("Borelatimuka", "Sepinofodaru")))
@example(("| api_key | borelatimukasep |", ("borelatimukasep",)))
def test_the_scan_never_masks_or_finds_less_than_main(case: tuple[str, tuple[str, ...]]) -> None:
    text, parts = case
    _check(text, parts)


# A synthetic value in the bare-key shape (#2212), built at run time.
_LISTED = "Qw3rTy7u" + "Io9pAs1d" + "Fg5hJk2l" + "Zx4cVb6n" + "Mq8wEr0t"  # pragma: allowlist secret
_NEAR = _LISTED[:-1] + "x"


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> str:
    entry = secret_scan_allowlist.Entry(
        sha256=hashlib.sha256(_LISTED.encode()).hexdigest(),
        file="docs/example.md",
        fields=("content_hash",),
        reason="a synthetic example for the differential's exception",
    )
    monkeypatch.setattr(secret_scan_allowlist, "_ENTRIES", {entry.sha256: entry})
    return _LISTED


@pytest.mark.parametrize(
    "text",
    [
        f'{{"content_hash": "{_LISTED}"}}',
        f'content_hash: {_LISTED}\npassword="{_A + _B}"',
        f'{{"content_hash": "{_LISTED}", "etag": "{_NEAR}"}}',
    ],
    ids=["alone", "beside-a-pair", "beside-an-unlisted-value"],
)
def test_the_exception_excuses_exactly_the_listed_value(listed: str, text: str) -> None:
    """The baseline still finds and masks the listed value; the public scan does not,
    and the differential passes only through ``_excused``."""
    at = text.index(listed)
    value = set(range(at, at + len(listed)))
    assert value <= _positions(baseline.credential_spans(text))
    assert not value & _positions(credential_spans(text))
    assert _excused(text).positions == value
    _check(text, (_A, _B))


def test_a_near_miss_or_another_field_is_never_excused(listed: str) -> None:
    for text in (f'{{"content_hash": "{_NEAR}"}}', f'{{"etag": "{listed}"}}', listed):
        excused = _excused(text)
        assert excused == _Excused(set(), set(), set()), text
        _check(text, ())


def test_nothing_is_excused_without_an_allowlist_entry() -> None:
    assert _excused(f'{{"content_hash": "{_LISTED}"}}') == _Excused(set(), set(), set())


_FIELDS = st.sampled_from(
    ["content_hash", "etag", "commit_sha", "x_content_hash", "content_hashes"]
)
_FIELD_FORMS = st.sampled_from(
    ['"{f}": "{v}"', '\\"{f}\\": \\"{v}\\"', "{f}: {v}", "{f}: '{v}'", '{f} = "{v}"',
     "{f}={v}", "{f}:{v}", ".{f}: {v}", "-{f}: {v}", "{f}: x {v}", "{v}", '["{v}"]']
)  # fmt: skip


@st.composite
def _listed_texts(draw: st.DrawFn) -> tuple[str, tuple[str, ...]]:
    """A listed value or a near miss, in a field form, beside a generated credential."""
    value = draw(st.sampled_from([_LISTED, _NEAR, _LISTED.lower(), _LISTED[1:] + "Z"]))
    shape = draw(_FIELD_FORMS).replace("{f}", draw(_FIELDS)).replace("{v}", value)
    other, parts = draw(_texts())
    joint = draw(st.sampled_from(["\n", ", ", " ", "\n  "]))
    text = shape + joint + other if draw(st.booleans()) else other + joint + shape
    return text, parts


@settings(max_examples=scaled(300), deadline=None, suppress_health_check=list(HealthCheck))
@given(_listed_texts())
def test_the_exception_holds_with_a_listed_entry(case: tuple[str, tuple[str, ...]]) -> None:
    """With one entry in a temporary allowlist, the differential holds through the
    test's own oracle, ``listed`` agrees with that oracle on every bare key, and a value
    the public scan leaves unmasked is one the oracle excuses."""
    text, parts = case
    entry = secret_scan_allowlist.Entry(
        sha256=hashlib.sha256(_LISTED.encode()).hexdigest(),
        file="docs/example.md",
        fields=("content_hash", "etag"),
        reason="a synthetic example for the differential's exception",
    )
    with mock.patch.object(secret_scan_allowlist, "_ENTRIES", {entry.sha256: entry}):
        _check(text, parts)
        public = _positions(credential_spans(text))
        excused = _excused(text).positions
        for line in text.splitlines():
            for m in baseline._BARE_KEY_RE.finditer(line):
                assert secret_scan_allowlist.listed(line, m.span()) == _oracle_listed(
                    line, m.span()
                ), (line, m.span())
        assert _positions(baseline.credential_spans(text)) - public <= excused, text
