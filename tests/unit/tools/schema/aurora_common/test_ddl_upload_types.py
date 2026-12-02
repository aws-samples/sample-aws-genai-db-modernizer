# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A DDL upload's column types reach both Aurora drafts whole (#2594).

Each test parses synthetic DDL the way a DDL upload does (``parse_ddl`` with the source
dialect, then the collector's DDL builder) and generates the draft, so it passes only when
the parser keeps the type and the draft maps it.
"""

from __future__ import annotations

import pytest

from src.contracts.schema_design_input import AgentTable
from src.tools.schema.aurora_common.ddl_generator import (
    DdlResult,
    generate_mysql_ddl,
    generate_pg_ddl,
)

PG = "aurora_postgresql"
MY = "aurora_mysql"


def _upload(ddl: str, engine: str) -> list[AgentTable]:
    from src.agents.collector.mysql_collector import _build_tables_from_ddl
    from src.tools.database.ddl_parser import parse_ddl

    built = _build_tables_from_ddl(parse_ddl(ddl, "app", dialect=engine), "app")
    return [AgentTable.model_validate(t.model_dump(mode="json")) for t in built]


def _draft(target: str, ddl: str, engine: str) -> DdlResult:
    generate = generate_pg_ddl if target == PG else generate_mysql_ddl
    return generate(_upload(ddl, engine), source_engine=engine)


def _types(result: DdlResult) -> dict[str, str]:
    return {c.name: c.aurora_type for t in result.tables for c in t.columns}


_PG_DDL = """CREATE TABLE events (
  id bigint NOT NULL,
  at_tz timestamp(3) with time zone NOT NULL,
  at timestamp without time zone,
  label character varying(255),
  code character(4),
  ratio double precision,
  tags text[],
  counts integer[],
  PRIMARY KEY (id)
);"""

_PG_EXPECTED = {
    PG: {
        "id": "BIGINT",
        "at_tz": "TIMESTAMPTZ(3)",
        "at": "TIMESTAMP",
        "label": "VARCHAR(255)",
        "code": "CHAR(4)",
        "ratio": "DOUBLE PRECISION",
        "tags": "TEXT[]",
        "counts": "INTEGER[]",
    },
    MY: {
        "id": "BIGINT",
        "at_tz": "DATETIME(3)",
        "at": "DATETIME(6)",
        "label": "VARCHAR(255)",
        "code": "CHAR(4)",
        "ratio": "DOUBLE",
        "tags": "JSON",
        "counts": "JSON",
    },
}


@pytest.mark.parametrize("target", [PG, MY])
def test_postgresql_multi_word_types_reach_the_draft(target):
    result = _draft(target, _PG_DDL, "postgresql")
    assert _types(result) == _PG_EXPECTED[target]
    assert result.residuals == []


def test_postgresql_multi_word_types_are_normalized():
    """The normalized type (the fallback, and what analysis reads) matches the live
    PostgreSQL collector's for each multi-word name."""
    (table,) = _upload(_PG_DDL, "postgresql")
    normalized = {c.column_name: c.normalized_data_type for c in table.columns}
    assert {k: v.value if v else None for k, v in normalized.items()} == {
        "id": "integer",
        "at_tz": "timestamp",
        "at": "timestamp",
        "label": "string",
        "code": "string",
        "ratio": "floating_point",
        "tags": None,
        "counts": None,
    }


_ALIAS_DDL = """CREATE TABLE [dbo].[Contacts](
  [ContactID] [int] NOT NULL,
  [Phone] [dbo].[Phone] NULL,
  [Fax] dbo.Phone NULL,
  CONSTRAINT [PK_Contacts] PRIMARY KEY CLUSTERED ([ContactID] ASC)
)"""


@pytest.mark.parametrize("target", [PG, MY])
def test_a_sqlserver_alias_type_column_is_kept_and_flagged(target):
    result = _draft(target, _ALIAS_DDL, "sqlserver")
    lob = "TEXT" if target == PG else "LONGTEXT"
    assert _types(result) == {"ContactID": "BIGINT", "Phone": lob, "Fax": lob}
    flagged = {r["column"]: r["reason"] for r in result.residuals}
    assert set(flagged) == {"Phone", "Fax"}
    assert all("alias type" in reason for reason in flagged.values())
    assert all("CREATE TYPE" in reason for reason in flagged.values())


def test_a_sqlserver_alias_type_in_a_key_stays_indexable_on_aurora_mysql():
    ddl = """CREATE TABLE [t] ([Code] [dbo].[Code] NOT NULL,
      CONSTRAINT [PK_t] PRIMARY KEY CLUSTERED ([Code] ASC))"""
    result = _draft(MY, ddl, "sqlserver")
    assert _types(result) == {"Code": "VARCHAR(255)"}
    (flag,) = result.residuals
    assert "alias type" in flag["reason"]
    assert "PRIMARY KEY (`Code`)" in result.tables[0].create_sql
