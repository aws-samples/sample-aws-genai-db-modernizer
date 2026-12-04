# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Literal redaction's baseline pass stays main's redaction (#2635).

``src/tools/sql/redact_baseline.py`` is main's ``src/tools/sql/redact.py`` at c99d89fc1.
``src/tools/sql/redact.py`` masks the union of what it masks and what the newer readings
mask, so the result never shows a character main's redaction masks: the maintainer
decision on #2539 (https://github.com/aws-samples/sample-aws-genai-db-modernizer/pull/2539#issuecomment-7144208291).
The differential test compares the public redaction against it, so an edit to it would
move the reference and still pass: this test pins its content, and what it reads through:
the whole of ``src/shared/sql_spans.py`` (the string and comment grammar),
``src/shared/sql_comments.py`` and ``src/shared/secret_scan_redact_baseline.py`` (main's
credential scan, the ``credential_spans`` and ``token_format_spans`` it reads, #2658), and
the source of each other function it imports from the repository
(``statement_query_type``, ``detect_source_engine``, ``attach_routine_sources``). Those
functions' own callees are not pinned. The live ``credential_spans`` and
``token_format_spans`` stay pinned by source too.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
from pathlib import Path

import pytest

from src.agents.collector import routine_rows
from src.contracts import collector_output
from src.shared import secret_scan
from src.tools.database import offline_parser
from src.tools.sql import query_type

# The repository modules the baseline imports names from, by name.
_MODULES = {
    "src.shared.secret_scan": secret_scan,
    "src.tools.sql.query_type": query_type,
    "src.tools.database.offline_parser": offline_parser,
    "src.agents.collector.routine_rows": routine_rows,
    "src.contracts.collector_output": collector_output,
}

_REPO = Path(__file__).resolve().parents[4]
_BASELINE = _REPO / "src" / "tools" / "sql" / "redact_baseline.py"
_PINNED = "fee076d7f71943caf79bcdaeec49c544108b0af8e6bc625e4ba0dd4b36c9cc1a"


def test_the_baseline_is_pinned_to_mains_redaction() -> None:
    digest = hashlib.sha256(_BASELINE.read_bytes()).hexdigest()
    assert digest == _PINNED, (
        "src/tools/sql/redact_baseline.py is main's literal redaction as of #2635, the "
        "baseline pass of the union redact.py returns: the result never shows a character "
        "main's redaction masks (maintainer decision on #2539). It changes only with a "
        "maintainer decision; fix the newer readings in src/tools/sql/redact.py instead. "
        f"Its sha256 is now {digest}."
    )


# Each module the baseline reads whole, by its file's sha256.
_PINNED_MODULES = {
    "src.shared.sql_spans": "364bede4221925e036c58f0741749aee10cbb849e76b77c2b83e18b443a6ef5b",
    "src.shared.sql_comments": "aabb495c756d874e1cdb7b3d3b107daeea02409edad619b333c9837b9cbaf90e",
    # Main's credential scan at dbb5f3f32, which the baseline reads its credential spans
    # from (#2658), so the newer rules in src/shared/secret_scan.py never move it.
    "src.shared.secret_scan_redact_baseline": (
        "c7d0fedfc527d3de926053f40ca3fd6cb68abc1c6c68a06894ec7e72e4a7388b"
    ),
}
# Each other function the baseline imports from the repository, by its source's sha256.
_PINNED_FUNCTIONS = {
    "src.shared.secret_scan:credential_spans": (
        "961165063db687532295583174d0c52048d77ac32eb443869957b5b8d1e98720"
    ),
    "src.shared.secret_scan:token_format_spans": (
        "e9be35be381089a2a19407a2b16715ba8bfe385a518425f9272b5dedcb72e286"
    ),
    "src.tools.sql.query_type:statement_query_type": (
        "dd1f7db9c21194b128532da4568c50041c1f35da9e7c274c0cb75e483aeb8668"
    ),
    "src.tools.database.offline_parser:detect_source_engine": (
        "1bced058cda574bac8e47011747122ecfe71ae86be2d8a4e7273f2e5173f60ce"
    ),
    "src.agents.collector.routine_rows:attach_routine_sources": (
        "eb7403bc5205d61c46716fd401df966abbe8af19923a1fd13fa6cf0a3e6c3c25"
    ),
}
# Imported for its data only: the definition lists' names, pinned by value.
_PINNED_DATA = {
    "src.contracts.collector_output:DEFINITION_LISTS": (
        "views",
        "procedures",
        "triggers",
        "events",
        "non_dml_triggers",
    ),
}
_MESSAGE = (
    "src/tools/sql/redact_baseline.py reads {name}, which is pinned with it: the "
    "baseline pass of redact.py's union must stay main's redaction (maintainer decision "
    "on #2539). It changes only with a maintainer decision; its digest is now {digest}."
)


def _imports() -> set[str]:
    """Every ``module:name`` the baseline imports from the repository (``src``)."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(_BASELINE.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("src."):
            found |= {f"{node.module}:{alias.name}" for alias in node.names}
    return found


def test_every_repository_import_of_the_baseline_is_pinned() -> None:
    pinned = set(_PINNED_FUNCTIONS) | set(_PINNED_DATA)
    unpinned = {
        name
        for name in _imports()
        if name not in pinned
        and name.split(":")[0] not in _PINNED_MODULES
        and name != "src.contracts:collector_output"
    }
    assert not unpinned, f"pin each helper the baseline reads: {sorted(unpinned)}"


def test_the_modules_the_baseline_reads_are_pinned() -> None:
    for module, pinned in _PINNED_MODULES.items():
        path = _REPO / (module.replace(".", "/") + ".py")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == pinned, _MESSAGE.format(name=module, digest=digest)


@pytest.mark.passes_on_main  # pins helpers main already has
def test_the_functions_the_baseline_calls_are_pinned() -> None:
    for name, pinned in _PINNED_FUNCTIONS.items():
        module, function = name.split(":")
        source = inspect.getsource(getattr(_MODULES[module], function))
        digest = hashlib.sha256(source.encode()).hexdigest()
        assert digest == pinned, _MESSAGE.format(name=name, digest=digest)


@pytest.mark.passes_on_main  # pins helpers main already has
def test_the_data_the_baseline_reads_is_pinned() -> None:
    for name, pinned in _PINNED_DATA.items():
        module, attribute = name.split(":")
        value = getattr(_MODULES[module], attribute)
        assert value == pinned, _MESSAGE.format(name=name, digest=repr(value))


def test_the_baseline_reads_mains_credential_spans_not_the_live_ones() -> None:
    """#2658 review: the live scan masks the later lines of a value that spans lines
    (#2604); main's redaction, the baseline, still keeps them, as main does."""
    from src.tools.sql import redact, redact_baseline

    a, b = "Ab1" + "Cd2" + "x9", "Ef3" + "Gh4" + "y8"  # pragma: allowlist secret
    text = "SET @p = 'password=" + a + "\n" + b + "';"
    assert redact_baseline.scrub_comment(text) == "SET @p = 'password=?\n" + b + "';"
    assert b not in redact.scrub_comment(text)
