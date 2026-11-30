# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The fixed example content hash the schema designer skills give the model (#2640).

A designer that writes an example value for a content-hash column copies one published
value (``EXAMPLE_HASH_VALUE``) instead of inventing one. The value has the bare-key
rule's shape, so the reviewed allowlist lists its digest under exactly the fields the
skills name, with the DocumentDB skill as its source. A design that uses it under one of
those fields passes the CI private scan; an invented value, or the fixed value anywhere
else, is still a finding (#2212).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ci.llm import run
from src.shared import secret_scan, secret_scan_allowlist
from src.shared.example_values import (
    EXAMPLE_HASH_FIELDS,
    EXAMPLE_HASH_RULE,
    EXAMPLE_HASH_VALUE,
    is_placeholder,
)

_REPO = Path(__file__).resolve().parents[3]
_SKILLS = (
    "documentdb-data-modeling.md",
    "elasticache-data-modeling.md",
    "opensearch-index-modeling.md",
)
_ENGINES = ("documentdb", "elasticache", "opensearch")
_DIGEST = hashlib.sha256(EXAMPLE_HASH_VALUE.encode("utf-8")).hexdigest()
# A value a model might invent for the same column: the bare-key shape, built at run time.
_INVENTED = "Hq7Lm2" + "Xp9Rt4" + "Vb6Nc1" + "Zw8Ks3" + "Jd5Fg0" + "Ty4Ue7" + "Pa2O"


def _entry() -> secret_scan_allowlist.Entry:
    return secret_scan_allowlist.load()[_DIGEST]


def _design(field: str, value: str) -> str:
    """A DocumentDB design output whose sample document holds ``value`` under ``field``."""
    doc = {"_id": "<id>", field: value, "url": "https://example.com/u/1.png"}
    output = {"collections": [{"name": "uploads", "document_examples": [doc]}]}
    return json.dumps(output, indent=2)


def _scan_findings(text: str, suffix: str) -> list[tuple[str, int | None]]:
    return run._scan_file(text.encode("utf-8"), suffix).findings


def test_the_value_is_plainly_synthetic_and_has_the_bare_key_shape() -> None:
    """It reads as words, never as a random key; it needs the allowlist only because the
    bare-key rule matches its shape."""
    assert EXAMPLE_HASH_VALUE.startswith("EXAMPLE")
    assert EXAMPLE_HASH_VALUE.split("0") == [
        "EXAMPLE",
        "hash",
        "placeholder",
        "copy",
        "this",
        "value",
    ]
    assert secret_scan._bare_secret_key(EXAMPLE_HASH_VALUE)


@pytest.mark.parametrize("skill", _SKILLS)
def test_every_designer_skill_gives_the_fixed_value_under_its_field(skill: str) -> None:
    text = (_REPO / "src" / "skills" / skill).read_text(encoding="utf-8")
    assert EXAMPLE_HASH_RULE in text
    assert f'"content_hash": "{EXAMPLE_HASH_VALUE}"' in text
    assert is_placeholder("<hash>")
    assert "only as a plain field value in a document or record example" in EXAMPLE_HASH_RULE
    assert (
        "A key, a command, a query parameter or an operator value takes `<hash>` instead"
        in EXAMPLE_HASH_RULE
    )


def test_the_rule_keeps_the_value_off_every_credential_column() -> None:
    """``password_hash`` and ``token_hash`` by name, and every credential word the
    allowlist refuses in a field name (``secret_scan_allowlist._CREDENTIAL_WORD_RE``)."""
    assert "`password_hash`, `token_hash`" in EXAMPLE_HASH_RULE
    assert "pass, pwd, secret, token, key, cred or auth) never takes the fixed value" in (
        EXAMPLE_HASH_RULE
    )
    for word in ("pass", "pwd", "secret", "token", "key", "cred", "auth"):
        assert secret_scan_allowlist._CREDENTIAL_WORD_RE.search(word)


def test_the_allowlist_lists_the_value_from_the_skill_under_the_rules_fields() -> None:
    entry = _entry()
    assert entry.file == "src/skills/documentdb-data-modeling.md"
    assert entry.fields == EXAMPLE_HASH_FIELDS
    for name in EXAMPLE_HASH_FIELDS:
        assert f"`{name}`" in EXAMPLE_HASH_RULE


def test_the_allowlist_entry_is_not_stale() -> None:
    assert secret_scan_allowlist.stale_entries([_entry()], _REPO) == []


@pytest.mark.parametrize(
    "path",
    [f"src/skills/{skill}" for skill in _SKILLS]
    + [f".claude/commands/design-schema-{engine}.md" for engine in _ENGINES],
)
def test_the_skill_and_command_text_has_no_finding(path: str) -> None:
    """The model reads them, so their text reaches the transcript the scan reads."""
    text = (_REPO / path).read_text(encoding="utf-8")
    assert EXAMPLE_HASH_VALUE in text
    assert _scan_findings(text, ".md") == []
    assert _scan_findings(json.dumps({"content": text}) + "\n", ".jsonl") == []


@pytest.mark.parametrize("field", EXAMPLE_HASH_FIELDS)
def test_a_design_that_uses_the_value_under_its_field_passes_the_private_scan(field: str) -> None:
    text = _design(field, EXAMPLE_HASH_VALUE)
    assert _scan_findings(text, ".json") == []
    compact = json.dumps(json.loads(text))
    assert _scan_findings(compact, ".json") == []
    assert _scan_findings(json.dumps({"input": {"content": text}}) + "\n", ".jsonl") == []


@pytest.mark.parametrize("field", ["content_hash", "sha1", "etag"])
def test_an_invented_value_under_the_same_field_still_fails(field: str) -> None:
    assert secret_scan._bare_secret_key(_INVENTED)
    findings = _scan_findings(_design(field, _INVENTED), ".json")
    assert [kind for kind, _ in findings] == ["bare secret key"]


@pytest.mark.parametrize(
    "text",
    [
        _design("avatar_sha1", EXAMPLE_HASH_VALUE),
        _design("token_hash", EXAMPLE_HASH_VALUE),
        _design("key_hash", EXAMPLE_HASH_VALUE),
        _design("password_hash", EXAMPLE_HASH_VALUE),
        f"The value {EXAMPLE_HASH_VALUE} goes in every hash column.\n",
    ],
    ids=["unlisted-field", "credential-column", "key-column", "password-column", "prose"],
)
def test_the_fixed_value_anywhere_else_still_fails(text: str) -> None:
    findings = _scan_findings(text, ".json" if text.startswith("{") else ".md")
    assert "bare secret key" in [kind for kind, _ in findings]


# Where the rule says ``<hash>``: ElastiCache keys and commands, OpenSearch query bodies
# and DocumentDB operators, with ``%s`` for the value (#2641 review). The scan skips the
# fixed value only right after a field name, so in these shapes it would be a finding.
_HASH_SHAPES = {
    "elasticache-command": ('{"command_example": "HSET uploads:{42} sha1 %s"}', ".json"),
    "elasticache-key": ('{"example_key": "uploads:by_sha1:%s"}', ".json"),
    "opensearch-term": (
        '{"opensearch_dsl": {"query": {"term": {"sha1": {"value": "%s"}}}}}',
        ".json",
    ),
    "opensearch-match": (
        '{"opensearch_dsl": {"query": {"match": {"etag": {"query": "%s"}}}}}',
        ".json",
    ),
    "opensearch-terms": ('{"opensearch_dsl": {"query": {"terms": {"sha1": ["%s"]}}}}', ".json"),
    "documentdb-eq": ('db.uploads.find({ sha1: { $eq: "%s" } })\n', ".md"),
    "documentdb-in": ('db.uploads.find({ sha1: { $in: ["%s"] } })\n', ".md"),
}


@pytest.mark.parametrize("shape", sorted(_HASH_SHAPES))
def test_a_key_command_query_or_operator_with_the_hash_placeholder_passes(shape: str) -> None:
    template, suffix = _HASH_SHAPES[shape]
    assert _scan_findings(template % "<hash>", suffix) == []


@pytest.mark.parametrize("shape", sorted(_HASH_SHAPES))
def test_the_fixed_value_in_a_key_command_query_or_operator_is_a_finding(shape: str) -> None:
    """Why the rule sends these shapes to ``<hash>``."""
    template, suffix = _HASH_SHAPES[shape]
    findings = _scan_findings(template % EXAMPLE_HASH_VALUE, suffix)
    assert "bare secret key" in [kind for kind, _ in findings]


@pytest.mark.parametrize(
    "text, suffix",
    [
        (json.dumps({"example_value": json.dumps({"sha1": EXAMPLE_HASH_VALUE})}), ".json"),
        (
            json.dumps({"request": json.dumps({"sha1": EXAMPLE_HASH_VALUE, "etag": "<hash>"})}),
            ".json",
        ),
        (f'db.uploads.insertOne({{ sha1: "{EXAMPLE_HASH_VALUE}" }})\n', ".md"),
        (f"etag: {EXAMPLE_HASH_VALUE}\n", ".md"),
    ],
    ids=[
        "elasticache-example-value",
        "opensearch-bulk-document",
        "documentdb-unquoted-key",
        "yaml",
    ],
)
def test_the_plain_field_form_with_the_fixed_value_passes(text: str, suffix: str) -> None:
    assert _scan_findings(text, suffix) == []
