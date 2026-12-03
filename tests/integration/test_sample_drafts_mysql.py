# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Each bundled sample's Aurora MySQL DDL creates on a real MySQL server (#2614).

The draft a model reads (``generate_mysql_ddl``, as ``run_schema_design.py`` builds it) and
the design the merge writes with no model change (``merge_design_delta``) run statement by
statement on the throwaway mysqld of ``test_routine_scripts_mysql.py`` (Unix socket only,
utf8mb4), and no statement may fail: a key part the server cannot index, an AUTO_INCREMENT
column outside a key, a name it refuses or a key over 3,072 bytes each fails CREATE TABLE or
CREATE INDEX there. ``ci/test-mysqld.sh`` runs this file under ``--fail-on-skip``.
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

import pytest

from src.agents.collector.mysql_collector import _build_tables
from src.contracts.schema_design_input import AgentTable
from src.tools.database.offline_parser import parse_offline_collection
from src.tools.schema.aurora_common.ddl_generator import generate_mysql_ddl
from src.tools.schema.aurora_common.delta_merge import AuroraDesignBase, merge_design_delta
from tests.integration.test_routine_scripts_mysql import _mysql, mysql_socket  # noqa: F401

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = {"dnn": "sqlserver", "discourse": "postgresql", "wordpress": "mysql",
           "trailgear": "sqlserver"}  # fmt: skip


def _tables(sample: str) -> list[AgentTable]:
    with zipfile.ZipFile(ROOT / "docs" / "examples" / sample / f"{sample}.zip") as zf:
        content = zf.read(f"{sample}-collection.json").decode().strip()
    if not content.startswith("{"):  # a mysql client header line
        content = content[content.index("\n") + 1 :]
    built = _build_tables(parse_offline_collection(json.loads(content))["tables"], sample)
    return [AgentTable.model_validate(t.model_dump(mode="json")) for t in built]


def _ddl(sample: str, kind: str) -> str:
    tables = _tables(sample)
    if kind == "draft":
        return generate_mysql_ddl(tables, source_engine=SAMPLES[sample]).full_ddl
    base = AuroraDesignBase(
        engine="aurora_mysql",
        job_id="j2614",
        source_database=sample,
        source_engine=SAMPLES[sample],
        tables=tables,
        source_data_types={},
    )
    merged = merge_design_delta(base, {"delta_version": "1.0"}, strict=False)
    assert merged.output is not None
    return str(merged.output["generated_ddl"])


@pytest.mark.parametrize("kind", ["draft", "design"])
@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_every_statement_of_the_samples_aurora_mysql_ddl_runs(
    mysql_socket, tmp_path, sample: str, kind: str  # noqa: F811
):
    client, sock = mysql_socket
    db = f"d2614_{sample}_{kind}"
    ran = _mysql(
        client, sock,
        f"DROP DATABASE IF EXISTS {db}; CREATE DATABASE {db} CHARACTER SET utf8mb4 "
        "COLLATE utf8mb4_0900_ai_ci",
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr.decode()
    script = tmp_path / f"{db}.sql"
    script.write_text(_ddl(sample, kind))
    ran = _mysql(client, sock, None, "--force", db, stdin=script)
    errors = re.findall(r"^ERROR \d+.*$", ran.stderr.decode(), re.M)
    assert errors == []
    # A design of several schemas (trailgear) creates its tables in them (#2455).
    schemas = [db, *re.findall(r"^CREATE SCHEMA IF NOT EXISTS `(\w+)`;", script.read_text(), re.M)]
    listed = ", ".join(f"'{s}'" for s in schemas)
    tables = _mysql(
        client, sock,
        f"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema IN ({listed})",
        "--batch", "--skip-column-names",
    )  # fmt: skip
    assert int(tables.stdout.decode().strip()) == len(
        re.findall(r"^CREATE TABLE ", script.read_text(), re.M)
    )
