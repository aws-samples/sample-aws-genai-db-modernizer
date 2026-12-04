# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The reviewed exact-value allowlist of the bare-key rule (#2212, ADR-034 Decision 4).

``src/shared/secret_scan_allowlist.toml`` lists example values by the SHA-256 digest of
the exact value, with the field names each may sit under, the file it comes from and a
reason. The scan skips a bare secret key only when its exact value is listed and the
field right before it is one of its entry's fields. Every other case stays a finding:
another field, no field, a credential word in the field name, a value one character
off, another finding kind. The values here are synthetic and built at run time.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ci.llm import private_scan
from src.shared import secret_scan, secret_scan_allowlist
from src.shared import secret_scan_baseline as baseline

# A synthetic 40-character value in the bare-key shape, built so no scanner reads it here.
_VALUE = "Qw3rTy7u" + "Io9pAs1d" + "Fg5hJk2l" + "Zx4cVb6n" + "Mq8wEr0t"  # pragma: allowlist secret
_DIGEST = hashlib.sha256(_VALUE.encode()).hexdigest()
_REPO = Path(__file__).resolve().parents[3]


def _entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "sha256": _DIGEST,
        "file": "docs/example.md",
        "fields": ["content_hash", "etag"],
        "reason": "the example content hash a sample document copies",
    }
    entry.update(overrides)
    return entry


def _write(tmp_path: Path, entries: list[dict[str, object]]) -> Path:
    lines = []
    for entry in entries:
        lines.append("[[values]]")
        lines += [f"{key} = {json.dumps(value)}" for key, value in entry.items()]
    path = tmp_path / "allowlist.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The synthetic value, listed under ``content_hash`` and ``etag``."""
    entries = secret_scan_allowlist.load(_write(tmp_path, [_entry()]))
    monkeypatch.setattr(secret_scan_allowlist, "_ENTRIES", entries)
    return _VALUE


def _bare(text: str) -> bool:
    return any(
        f.startswith("bare secret key")
        for narrow in (False, True)
        for f in secret_scan.secret_findings(text, narrow_key_names=narrow)
    )


def _masked(text: str, value: str) -> bool:
    at = text.index(value)
    covered = {i for a, b in secret_scan.credential_spans(text) for i in range(a, b)}
    return all(i in covered for i in range(at, at + len(value)))


def test_every_listed_value_occurs_in_its_named_file() -> None:
    entries = secret_scan_allowlist.load()
    assert secret_scan_allowlist.stale_entries(entries.values(), _REPO) == []


def test_the_allowlist_file_holds_digests_only() -> None:
    """Main's scan reads the file, never the public scan, which reads the allowlist."""
    text = secret_scan_allowlist.ALLOWLIST_PATH.read_text(encoding="utf-8")
    assert baseline.secret_findings(text) == []
    for entry in secret_scan_allowlist.load().values():
        assert entry.sha256 in text


@pytest.mark.parametrize(
    "where",
    ["reason", "comment", "other-field", "bare-comment"],
)
def test_the_loader_refuses_a_file_that_holds_a_value(tmp_path: Path, where: str) -> None:
    path = _write(tmp_path, [_entry()])
    text = path.read_text(encoding="utf-8")
    if where == "reason":
        text = text.replace("the example content hash", f"content_hash: {_VALUE}")
    elif where == "comment":
        text = f"# content_hash = {_VALUE}\n" + text
    elif where == "other-field":
        text = text.replace('"etag"', f'"etag", "{_VALUE}"')
    else:
        text = f"# {_VALUE}\n" + text
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        secret_scan_allowlist.load(path)


def test_a_stale_entry_is_reported(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    example = tmp_path / "docs" / "example.md"
    example.write_text(f'Copy this: {{"content_hash": "{_VALUE}"}}\n', encoding="utf-8")
    entries = secret_scan_allowlist.load(_write(tmp_path, [_entry()]))
    assert secret_scan_allowlist.stale_entries(entries.values(), tmp_path) == []

    example.write_text(f'Copy this: {{"content_hash": "{_VALUE[:-1]}x"}}\n', encoding="utf-8")
    assert secret_scan_allowlist.stale_entries(entries.values(), tmp_path) == [entries[_DIGEST]]

    example.unlink()
    assert secret_scan_allowlist.stale_entries(entries.values(), tmp_path) == [entries[_DIGEST]]


@pytest.mark.parametrize(
    "file",
    [
        "src/shared/secret_scan_allowlist.toml",
        "src/shared/secret_scan_allowlist.py",
        "src/shared/secret_scan_allowlist_notes.md",
        "tests/unit/shared/example.md",
    ],
)
def test_the_allowlist_or_a_test_is_never_a_values_source(tmp_path: Path, file: str) -> None:
    """Built past the loader, which refuses these paths too: the stale check reads none."""
    source = tmp_path / file
    source.parent.mkdir(parents=True)
    source.write_text(f"# content_hash = {_VALUE}\n", encoding="utf-8")
    entry = secret_scan_allowlist.Entry(_DIGEST, file, ("content_hash",), "self-vouching")
    assert secret_scan_allowlist.stale_entries([entry], tmp_path) == [entry]
    with pytest.raises(ValueError, match="allowlist itself or a test"):
        secret_scan_allowlist.load(_write(tmp_path, [_entry(file=file)]))


def test_a_symlink_out_of_the_repository_is_no_source(tmp_path: Path) -> None:
    root, outside = tmp_path / "repo", tmp_path / "outside.md"
    (root / "docs").mkdir(parents=True)
    outside.write_text(f"content_hash: {_VALUE}\n", encoding="utf-8")
    (root / "docs" / "example.md").symlink_to(outside)
    entry = secret_scan_allowlist.Entry(_DIGEST, "docs/example.md", ("content_hash",), "r")
    assert secret_scan_allowlist.stale_entries([entry], root) == [entry]
    (root / "docs" / "example.md").unlink()
    (root / "docs" / "example.md").write_text(f"content_hash: {_VALUE}\n", encoding="utf-8")
    assert secret_scan_allowlist.stale_entries([entry], root) == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"sha256": _VALUE}, "credential scan flags"),
        ({"sha256": _DIGEST.upper()}, "sha256"),
        ({"reason": ""}, "reason"),
        ({"file": ""}, "file"),
        ({"file": "../outside.md"}, "file"),
        ({"file": "/etc/hosts"}, "file"),
        ({"file": "..\\outside.md"}, "file"),
        ({"file": "docs\\example.md"}, "file"),
        ({"file": "~/example.md"}, "file"),
        ({"fields": []}, "fields"),
        ({"fields": ["content-hash"]}, "fields"),
        ({"fields": ["secret_hash"]}, "credential"),
        ({"fields": ["api_key_sha"]}, "credential"),
        ({"fields": ["password_sha1"]}, "credential"),
        ({"fields": ["auth_etag"]}, "credential"),
        ({"note": "extra"}, "note"),
    ],
    ids=[
        "raw-value",
        "upper-hex",
        "no-reason",
        "no-file",
        "parent-path",
        "absolute-path",
        "windows-parent-path",
        "backslash-path",
        "home-path",
        "no-fields",
        "not-identifier",
        "secret-field",
        "key-field",
        "password-field",
        "auth-field",
        "unknown-key",
    ],
)
def test_the_loader_refuses_an_entry_it_cannot_trust(
    tmp_path: Path, overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        secret_scan_allowlist.load(_write(tmp_path, [_entry(**overrides)]))


@pytest.mark.parametrize(
    "field",
    ["aws_sk", "sk", "aws_sk_sha256", "sig", "url_sig", "signature", "hmac", "hmac_sha256",
     "salt", "otp", "pin", "jwt", "bearer", "session", "session_hash", "private", "access",
     "accessHash", "hmacSig", "AWS_SK", "aws_sak_sha"],
)  # fmt: skip
def test_the_loader_refuses_a_field_with_a_credential_piece(tmp_path: Path, field: str) -> None:
    with pytest.raises(ValueError, match="credential"):
        secret_scan_allowlist.load(_write(tmp_path, [_entry(fields=[field])]))


@pytest.mark.parametrize(
    "field", ["content_hash", "etag", "commit_sha", "design_hash", "opinion_hash", "skeleton_etag"]
)
def test_a_field_whose_word_only_contains_a_credential_piece_loads(
    tmp_path: Path, field: str
) -> None:
    entries = secret_scan_allowlist.load(_write(tmp_path, [_entry(fields=[field])]))
    assert entries[_DIGEST].fields == (field,)


def test_the_loader_refuses_a_digest_listed_twice(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="twice"):
        secret_scan_allowlist.load(_write(tmp_path, [_entry(), _entry()]))


@pytest.mark.parametrize(
    "template",
    [
        '{"content_hash": "%s"}',
        '{\n  "doc": {\n    "content_hash": "%s"\n  }\n}',
        '{\\"content_hash\\": \\"%s\\"}',
        "content_hash: %s",
        "  etag: '%s'",
        'content_hash = "%s"',
    ],
    ids=["json", "pretty-json", "escaped-json", "yaml", "yaml-quoted", "assignment"],
)
def test_a_listed_value_under_a_listed_field_is_no_finding_and_is_not_masked(
    listed: str, template: str
) -> None:
    text = template % listed
    assert not _bare(text)
    assert "bare secret key" not in secret_scan.secret_kinds(text)
    assert not _masked(text, listed)
    out = private_scan.redact(text, narrow_key_names=True, document="json")
    assert out.text == text and out.complete and out.findings == []


@pytest.mark.parametrize(
    "template",
    [
        '{"commit_sha": "%s"}',
        '{"contentHash": "%s"}',
        '{"x-content_hash": "%s"}',
        '{"content_hash_v2": "%s"}',
        "doc.content_hash: %s",
        '{"AWS_SK_SHA256": "%s"}',
        "sk_hash: %s",
        '{"aws_secret_access_key": "%s"}',
        '{"secret_key": "%s"}',
        '{"password": "%s"}',
        "%s",
        '["%s"]',
        '{"note": "see %s"}',
        '{"content_hash": "x %s"}',
    ],
    ids=[
        "other-field",
        "camel-case",
        "prefixed-name",
        "suffixed-name",
        "dotted-parent",
        "aws-sk-sha256",
        "sk-hash",
        "aws-secret-name",
        "secret-key",
        "password",
        "bare-line",
        "unnamed-array-item",
        "prose-value",
        "not-right-after-the-field",
    ],
)
def test_a_listed_value_under_another_field_is_still_a_finding(listed: str, template: str) -> None:
    text = template % listed
    assert _bare(text)
    assert "bare secret key" in secret_scan.secret_kinds(text)
    assert _masked(text, listed)


@pytest.mark.parametrize("position", [0, 7, 20, 39])
def test_a_near_miss_value_is_still_a_finding(listed: str, position: int) -> None:
    swap = "8" if listed[position] != "8" else "9"
    near = listed[:position] + swap + listed[position + 1 :]
    text = f'{{"content_hash": "{near}"}}'
    assert _bare(text)
    assert _masked(text, near)


def test_only_the_listed_value_on_a_line_is_skipped(listed: str) -> None:
    other = listed[::-1]
    text = f'{{"content_hash": "{listed}", "etag": "{other}"}}'
    assert _bare(text)
    assert not _masked(text, listed)
    assert _masked(text, other)


def test_a_listed_value_is_no_finding_only_while_it_is_listed() -> None:
    assert _bare(f'{{"content_hash": "{_VALUE}"}}')


def test_the_baseline_still_finds_a_listed_value(listed: str) -> None:
    """The baseline is unchanged (its pin test): the skip is applied after the union."""
    text = f'{{"content_hash": "{listed}"}}'
    assert any(f.startswith("bare secret key") for f in baseline.secret_findings(text))
    assert baseline.credential_spans(text)


@pytest.mark.parametrize(
    "template",
    [
        "password:\n  content_hash: %s",
        "password: content_hash: %s",
        'password="Ab12Cd34\x0bcontent_hash: %s"',  # pragma: allowlist secret
        'password="Ab12Cd34\u2028content_hash: %s"',  # pragma: allowlist secret
    ],
    ids=["credential-parent-line", "after-a-credential-pair", "vertical-tab", "line-separator"],
)
def test_the_shapes_that_lose_mains_mask_lose_only_the_listed_value(
    listed: str, template: str
) -> None:
    """Pinned so they cannot widen: a credential name on an earlier line, a credential
    pair before the field on the same line, and a quoted password that ``splitlines``
    breaks at ``\\x0b`` or U+2028. The field right before the value is ``content_hash``,
    so the value is skipped; what main masks besides it stays masked and found. In the
    quoted password the listed value is inside the password's string, which goes on
    past the line break, so it is masked as part of that value (#2604)."""
    text = template % listed
    at = text.index(listed)
    lost = _positions(baseline.credential_spans(text)) - _positions(
        secret_scan.credential_spans(text)
    )
    inside_a_quoted_password = template.startswith('password="')
    assert lost == (set() if inside_a_quoted_password else set(range(at, at + len(listed))))
    base = {f for f in baseline.secret_findings(text) if not f.startswith("bare secret key")}
    assert base <= set(secret_scan.secret_findings(text))
    assert not _bare(text)


def _positions(spans: list[tuple[int, int]]) -> set[int]:
    return {i for a, b in spans for i in range(a, b)}
