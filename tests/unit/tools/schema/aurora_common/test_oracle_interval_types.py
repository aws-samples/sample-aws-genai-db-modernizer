# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Oracle INTERVAL columns keep their type in a DDL upload and the Aurora draft (#2606).

A DDL upload and a live Oracle row each reach both drafts: Aurora PostgreSQL gets an
interval of the same fields, its fractional seconds kept up to 6; Aurora MySQL, which has
no interval type, gets an integer residual that says how the interval is held.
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


def _types(result: DdlResult) -> dict[str, str]:
    return {c.name: c.aurora_type for t in result.tables for c in t.columns}


_INTERVAL_DDL = """CREATE TABLE "APP"."SHIFTS"
   ("ID" NUMBER(10,0) NOT NULL ENABLE,
    "SPAN" INTERVAL DAY (2) TO SECOND (6),
    "SPAN3" INTERVAL DAY(3) TO SECOND(3) NOT NULL,
    "SPAN9" INTERVAL DAY(2) TO SECOND(9),
    "TERM" INTERVAL YEAR (2) TO MONTH,
    "BARE" INTERVAL DAY TO SECOND,
     CONSTRAINT "SHIFTS_PK" PRIMARY KEY ("ID")
   )"""


def test_oracle_interval_types_are_parsed_whole():
    from src.tools.database.ddl_parser import parse_ddl

    (table,) = parse_ddl(_INTERVAL_DDL, "app", dialect="oracle")
    cols = {c["column_name"]: c for c in table["columns"]}
    assert {n: c["column_type"] for n, c in cols.items()} == {
        "ID": "NUMBER(10,0)",
        "SPAN": "INTERVAL DAY(2) TO SECOND(6)",
        "SPAN3": "INTERVAL DAY(3) TO SECOND(3)",
        "SPAN9": "INTERVAL DAY(2) TO SECOND(9)",
        "TERM": "INTERVAL YEAR(2) TO MONTH",
        "BARE": "INTERVAL DAY TO SECOND",
    }
    assert cols["SPAN3"]["is_nullable"] == "NO"
    # The leading precision is no length.
    assert all(cols[n]["max_length"] is None for n in ("SPAN", "SPAN3", "TERM"))


def test_the_issue_repro_for_oracle_intervals():
    from src.tools.database.ddl_parser import parse_ddl

    ddl = "CREATE TABLE t (a INTERVAL DAY(2) TO SECOND(6), b INTERVAL YEAR(2) TO MONTH);"
    (table,) = parse_ddl(ddl, "x", "oracle")
    assert [c["column_type"] for c in table["columns"]] == [
        "INTERVAL DAY(2) TO SECOND(6)",
        "INTERVAL YEAR(2) TO MONTH",
    ]


def _oracle_live_interval_tables() -> list[AgentTable]:
    """Rows as the live Oracle reader returns them: LOWER(DATA_TYPE) holds the precisions,
    DATA_SCALE the fractional-second digits."""
    from src.agents.collector.oracle_collector import _build_tables

    def row(name, data_type, scale=None, nullable="Y"):
        return {"column_name": name, "data_type": data_type, "max_length": 11,
                "char_length": 0, "data_precision": 2, "data_scale": scale,
                "is_nullable": nullable, "is_identity": "NO"}  # fmt: skip

    columns = [
        {**row("ID", "number", nullable="N"), "data_precision": 10, "data_scale": 0},
        row("SPAN", "interval day(2) to second(6)", 6),
        row("SPAN3", "interval day(3) to second(3)", 3, nullable="N"),
        row("SPAN9", "interval day(2) to second(9)", 9),
        row("TERM", "interval year(2) to month", 0),
        row("BARE", "interval day to second", 6),
    ]
    raw = {"tables": [{"table_name": "SHIFTS", "schema_name": "APP", "columns": columns,
                       "primary_key": ["ID"]}]}  # fmt: skip
    built = _build_tables(raw)
    return [AgentTable.model_validate(t.model_dump(mode="json")) for t in built]


def _interval_draft(target: str, source: str) -> DdlResult:
    generate = generate_pg_ddl if target == PG else generate_mysql_ddl
    tables = _upload(_INTERVAL_DDL, "oracle") if source == "ddl" else _oracle_live_interval_tables()
    return generate(tables, source_engine="oracle")


_INTERVALS = ("SPAN", "SPAN3", "SPAN9", "TERM", "BARE")


@pytest.mark.parametrize("source", ["ddl", "live"])
def test_oracle_intervals_get_an_aurora_postgresql_interval(source):
    result = _interval_draft(PG, source)
    types = _types(result)
    assert {c: types[c] for c in _INTERVALS} == {
        "SPAN": "INTERVAL DAY TO SECOND(6)",
        "SPAN3": "INTERVAL DAY TO SECOND(3)",
        "SPAN9": "INTERVAL DAY TO SECOND(6)",
        "TERM": "INTERVAL YEAR TO MONTH",
        "BARE": "INTERVAL DAY TO SECOND(6)",
    }
    # Only the 9-digit one loses digits.
    (flag,) = [r for r in result.residuals if r["column"] in _INTERVALS]
    assert flag["column"] == "SPAN9"
    assert "9 fractional-second digits" in flag["reason"]
    sql = result.tables[0].create_sql
    assert '"SPAN3" INTERVAL DAY TO SECOND(3) NOT NULL' in sql


@pytest.mark.parametrize("source", ["ddl", "live"])
def test_oracle_intervals_are_flagged_on_aurora_mysql(source):
    result = _interval_draft(MY, source)
    types = _types(result)
    assert {c: types[c] for c in _INTERVALS} == {
        "SPAN": "BIGINT",
        "SPAN3": "BIGINT",
        "SPAN9": "BIGINT",
        "TERM": "INT",
        "BARE": "BIGINT",
    }
    flagged = {r["column"]: r["reason"] for r in result.residuals if r["column"] in _INTERVALS}
    assert set(flagged) == set(_INTERVALS)
    assert all("Aurora MySQL has no interval type" in r for r in flagged.values())
    assert "microseconds" in flagged["SPAN"]
    assert "months" in flagged["TERM"]
    assert "9 fractional-second digits" in flagged["SPAN9"]


@pytest.mark.parametrize(
    "aurora_type", ["INTERVAL DAY TO SECOND(6)", "INTERVAL YEAR TO MONTH", "INTERVAL(3)"]
)
def test_the_allowlist_takes_the_postgresql_interval_forms(aurora_type):
    from src.contracts.aurora_design_delta import validate_aurora_type

    assert validate_aurora_type(aurora_type, PG) == aurora_type


@pytest.mark.passes_on_main  # the allowlist refused these before #2606 too
@pytest.mark.parametrize(
    "aurora_type",
    ["TIMESTAMP DAY TO SECOND", "TEXT YEAR TO MONTH", "INTERVAL DAY TO SECOND; DROP"],
)
def test_interval_fields_follow_only_an_interval(aurora_type):
    from src.contracts.aurora_design_delta import validate_aurora_type

    with pytest.raises(ValueError):
        validate_aurora_type(aurora_type, PG)


@pytest.mark.passes_on_main  # the allowlist refused these before #2606 too
def test_interval_fields_are_not_aurora_mysql_types():
    from src.contracts.aurora_design_delta import validate_aurora_type

    with pytest.raises(ValueError):
        validate_aurora_type("INTERVAL DAY TO SECOND(6)", MY)


@pytest.mark.parametrize(
    "aurora_type",
    ["INTERVAL DAY(2)", "INTERVAL YEAR TO MONTH(3)", "INTERVAL DAY TO SECOND(6,2)",
     "INTERVAL HOUR TO MINUTE(2)"],
)  # fmt: skip
def test_an_interval_precision_postgresql_refuses_is_refused(aurora_type):
    """#2614 review: PostgreSQL takes one precision, on SECOND only."""
    from src.contracts.aurora_design_delta import validate_aurora_type

    with pytest.raises(ValueError, match="on SECOND only"):
        validate_aurora_type(aurora_type, PG)


@pytest.mark.parametrize("aurora_type", ["INTERVAL SECOND(3)", "INTERVAL MINUTE TO SECOND(0)"])
def test_a_precision_on_second_is_taken(aurora_type):
    from src.contracts.aurora_design_delta import validate_aurora_type

    assert validate_aurora_type(aurora_type, PG) == aurora_type
