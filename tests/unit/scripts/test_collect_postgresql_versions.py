# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""collect-postgresql.sql runs on PostgreSQL 17+ and its documented command writes JSON (#2647).

PostgreSQL 17 renamed ``pg_stat_statements.blk_read_time`` and ``blk_write_time`` to
``shared_blk_read_time`` and ``shared_blk_write_time``. The offline script and the live
collector read both through ``to_jsonb(s)``, as they read ``stats_since`` (#1893), so one
query runs on every version. The documented command has ``-q`` (no ``DO`` tag before the
JSON) and ``-X`` (no ``~/.psqlrc`` output).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.pg_server import PgServerUnavailable, start_pg_server

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "collect-postgresql.sql"
LIVE = ROOT / "src" / "tools" / "database" / "postgres_tools.py"

_RENAMED = {"blk_read_time": "shared_blk_read_time", "blk_write_time": "shared_blk_write_time"}


def _code(sql: str) -> str:
    """The SQL without its ``--`` comments."""
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


@pytest.mark.parametrize("path", [SCRIPT, LIVE], ids=["script", "live"])
def test_both_block_times_are_read_under_either_name(path: Path):
    code = _code(path.read_text())
    for old, new in _RENAMED.items():
        read = re.compile(
            rf"coalesce\(\s*to_jsonb\(s\) ->> '{old}',\s*to_jsonb\(s\) ->> '{new}'\s*\)",
            re.IGNORECASE,
        )
        assert read.search(code), f"{path.name} reads {old} or {new} through to_jsonb(s)"
        # No bare column reference left: either name only as a to_jsonb key or a _ms alias.
        bare = re.findall(rf"(?<!['_\w]){old}(?![_\w'])", code)
        assert not bare, f"{path.name} names the column {old} directly: {bare}"


@pytest.mark.passes_on_main  # guards the field names the fix must keep
def test_the_output_field_names_stay():
    code = _code(SCRIPT.read_text())
    assert re.search(r"AS blk_read_time_ms\b", code)
    assert re.search(r"AS blk_write_time_ms\b", code)


_SCRIPT_VARIABLES = ("query_limit", "min_executions", "rate_sample_seconds",
                     "lob_scan_max_mb", "include_routine_bodies")  # fmt: skip


def _documented_commands() -> list[tuple[str, str]]:
    """Every psql command a doc, command, skill or the script's header gives for the script:
    a ``psql`` naming collect-postgresql.sql, or ``psql -v`` setting one of its variables."""
    files = [SCRIPT, ROOT / "README.md", ROOT / "CONTRIBUTING.md", ROOT / "AGENTS.md"]
    for folder in ("docs", ".claude", "src/skills"):
        files += sorted((ROOT / folder).rglob("*.md"))
    found = []
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            for cmd in re.findall(r"psql\b[^`\n|]*", line):
                names_script = "collect-postgresql.sql" in cmd
                sets_variable = any(f"-v {var}=" in cmd for var in _SCRIPT_VARIABLES)
                if names_script or sets_variable:
                    found.append((str(path.relative_to(ROOT)), cmd.strip()))
    return found


def test_every_documented_psql_command_for_the_script_has_x_q_and_on_error_stop():
    """#2649: ``-v ON_ERROR_STOP=1`` makes a failed collection exit non-zero."""
    commands = _documented_commands()
    places = {place for place, _ in commands}
    assert "scripts/collect-postgresql.sql" in places
    assert "docs/use-claude-code.md" in places
    missing = [(place, cmd) for place, cmd in commands
               if not re.match(r"psql -X -q -v ON_ERROR_STOP=1\b", cmd)]  # fmt: skip
    assert not missing, f"psql commands without -X -q -v ON_ERROR_STOP=1: {missing}"
    full = [cmd for _, cmd in commands if "collect-postgresql.sql" in cmd]
    assert full and all(re.search(r" -t -A -f \S*collect-postgresql\.sql", c) for c in full)


# The two shapes of pg_stat_statements' block-time columns: before 17 and from 17 on.
_PGSS = (
    "CREATE TABLE public.pg_stat_statements (userid oid, dbid oid, queryid bigint,"
    " toplevel bool, query text, calls bigint, total_exec_time float8, min_exec_time float8,"
    " max_exec_time float8, rows bigint, shared_blks_hit bigint, shared_blks_read bigint,"
    " {read} float8, {write} float8, temp_blks_read bigint, temp_blks_written bigint);\n"
    "INSERT INTO public.pg_stat_statements SELECT 10, oid, 42, true, 'SELECT 1', 20, 5.0,"
    " 0.1, 1.0, 20, 7, 3, 1.25, 2.5, 0, 0 FROM pg_database WHERE datname = current_database();\n"
)


@pytest.fixture(scope="module")
def server():
    try:
        srv = start_pg_server()
    except PgServerUnavailable as exc:  # the one failure that skips
        pytest.skip(f"no pgserver PostgreSQL here: {exc}")
    for db, (read, write) in {
        "before17": tuple(_RENAMED),
        "from17": tuple(_RENAMED.values()),
    }.items():
        srv.psql(f"CREATE DATABASE {db};\n")
        done = subprocess.run(  # nosec B603 - the bundled psql, fixed arguments, no shell
            [str(srv.bin_dir / "psql"), srv.get_uri(db), "-X", "-v", "ON_ERROR_STOP=1"],
            input=_PGSS.format(read=read, write=write).encode(),
            capture_output=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr.decode()
    yield srv
    srv.cleanup()


@pytest.mark.passes_on_main  # #2649: the version check and ON_ERROR_STOP keep a 13+ run whole
@pytest.mark.parametrize("database", ["before17", "from17"])
def test_the_documented_command_writes_one_json_document_on_either_column_name(server, database):
    # The documented flags, -X -q -v ON_ERROR_STOP=1 ... -t -A -f, with the wait off.
    done = subprocess.run(  # nosec B603 - the bundled psql, fixed arguments, no shell
        [str(server.bin_dir / "psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", server.get_uri(database),
         "-v", "rate_sample_seconds=0", "-t", "-A", "-f", str(SCRIPT)],
        capture_output=True,
        check=False,
        timeout=240,
    )  # fmt: skip
    assert done.returncode == 0
    assert not done.stderr.decode().strip(), done.stderr.decode()
    data = json.loads(done.stdout.decode("utf-8"))  # the whole output, one document
    (query,) = data["queries"]
    assert query["blk_read_time_ms"] == 1.25
    assert query["blk_write_time_ms"] == 2.5
