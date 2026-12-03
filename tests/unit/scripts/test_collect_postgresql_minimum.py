# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""PostgreSQL 13 is the collection minimum (#2649).

PostgreSQL 12's ``pg_stat_statements`` has ``total_time``, not ``total_exec_time``, so the
offline script and the live collector stopped part way on it with a column error. The
maintainer raised the minimum to 13: the script stops before any other query with one message
naming it, the live collector refuses 12 with the same message, and every doc that states the
minimum says 13.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.tools.database import postgres_tools as pt

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "collect-postgresql.sql"


def _statements(sql: str) -> list[str]:
    """The script's lines that run, in order: no ``--`` comments, no blank lines."""
    lines = (line.split("--", 1)[0].strip() for line in sql.splitlines())
    return [line for line in lines if line]


def _version_block(sql: str) -> str:
    """The script's first statement: everything up to the end of the first DO block."""
    lines = _statements(sql)
    sql_lines = [i for i, line in enumerate(lines) if not line.startswith("\\")]
    first = sql_lines[0]
    match = re.match(r"DO (\$\w*\$)", lines[first])
    assert match, f"the first query is not a DO block: {lines[first]}"
    end = next(i for i in range(first + 1, len(lines)) if lines[i].startswith(match.group(1)))
    return "\n".join(lines[first : end + 1])


def test_the_scripts_first_query_refuses_a_server_before_13_with_the_message():
    block = _version_block(SCRIPT.read_text())
    assert re.search(r"current_setting\('server_version_num'\)::int < 130000", block)
    message = pt.MINIMUM_VERSION_MESSAGE.format(version="%")
    assert f"RAISE EXCEPTION '{message}', current_setting('server_version')" in block
    # Nothing runs before it but psql's own settings (\set, \if): it raises before any query.
    lines = _statements(SCRIPT.read_text())
    before = lines[: lines.index(block.splitlines()[0])]
    assert all(line.startswith("\\") for line in before), before


def test_the_script_stops_after_the_refusal_without_on_error_stop_too():
    """A psql run without ON_ERROR_STOP goes on after an error: a version check right after the
    DO block quits, so no other section runs on 12."""
    lines = _statements(SCRIPT.read_text())
    block = _version_block(SCRIPT.read_text()).splitlines()
    after = lines[lines.index(block[-1]) + 1 :]
    assert re.fullmatch(
        r"SELECT current_setting\('server_version_num'\)::int >= 130000 AS server_version_ok \\gset",
        after[0],
    ), after[0]
    assert after[1:4] == ["\\if :server_version_ok", "\\else", "\\quit"], after[1:4]
    assert after[4] == "\\endif"


def test_the_script_header_names_13_as_the_minimum():
    header = SCRIPT.read_text().split("\\set", 1)[0]
    assert "PostgreSQL 13+" in header
    assert not re.search(r"\b12\+|server is 12", header)


_MINIMUM_DOCS = {
    "docs/data-specs/README.md": r"\| PostgreSQL 13\+ \| `scripts/collect-postgresql\.sql` \|",
    "docs/data-specs/database-collection-matrix.md": r"\| PostgreSQL \| 13 \(a psql 10 or later client\) \|",
}


@pytest.mark.parametrize("doc", sorted(_MINIMUM_DOCS))
def test_every_doc_that_states_the_minimum_says_13(doc):
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert re.search(_MINIMUM_DOCS[doc], text), doc
    assert not re.search(r"PostgreSQL 12\+|\| PostgreSQL \| 12\b|PostgreSQL 12 and 13", text), doc


# --- The live collector ---------------------------------------------------------------------


def _collector(rows: list[dict]) -> pt.PostgreSQLRemoteCollector:
    ssm = MagicMock()
    ssm.run_sql_json.return_value = rows
    return pt.PostgreSQLRemoteCollector(ssm, "db.example", 5432, "app", "arn:secret")


def test_the_live_collector_refuses_postgresql_12_with_the_scripts_message():
    db = _collector([{"version": "PostgreSQL 12.17 on x86_64-pc-linux-gnu",
                      "version_num": "120017", "server_version": "12.17"}])  # fmt: skip
    with pytest.raises(pt.UnsupportedPostgreSQLVersion) as refused:
        db.get_version()
    assert str(refused.value) == pt.MINIMUM_VERSION_MESSAGE.format(version="12.17")
    assert str(refused.value) == (
        "Database Modernizer needs PostgreSQL 13 or later. This server runs PostgreSQL 12.17."
    )


@pytest.mark.parametrize(("num", "shown"), [("130000", "13.0"), ("170002", "17.2")])
def test_the_live_collector_reads_13_and_later(num, shown):
    version = f"PostgreSQL {shown} on x86_64-pc-linux-gnu"
    db = _collector([{"version": version, "version_num": num, "server_version": shown}])
    assert db.get_version() == version
    sql = db.ssm.run_sql_json.call_args.kwargs["sql"]  # type: ignore[attr-defined]
    assert "current_setting('server_version_num')" in sql
