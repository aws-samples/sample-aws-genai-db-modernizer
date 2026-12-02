# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Each live reader puts an index's keys in key order and says so; each collector carries the
mark into the contract (#2627, the follow-up of #2289).

A reader's query orders its rows by key position, but a driver or a proxy is free to hand
them back in another order. Each reader sorts the rows on the position it selects, so the
order it reports as known is the key's. A row with no position (a PostgreSQL expression key)
keeps its place after the positioned ones.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from src.agents.collector import (
    mysql_collector,
    oracle_collector,
    postgres_collector,
    sqlserver_collector,
)
from src.tools.database.mysql_tools import MySQLRemoteCollector
from src.tools.database.oracle_tools import OracleRemoteCollector
from src.tools.database.postgres_tools import PostgreSQLRemoteCollector
from src.tools.database.sqlserver_tools import SQLServerRemoteCollector

_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:t-AAAAAA"  # pragma: allowlist secret  # nosec B106 — test fixture ARN, not a credential


def _ssm(rows: list[dict[str, Any]]) -> MagicMock:
    ssm = MagicMock()

    def run_sql_json(*, sql: str, **_: Any) -> list[dict[str, Any]]:
        if "VERSION()" in sql or "version()" in sql:
            return [{"version": "8.0.36"}]
        return rows

    ssm.run_sql_json.side_effect = run_sql_json
    return ssm


def test_the_mysql_reader_sorts_keys_returned_out_of_order():
    base = {"index_name": "ix_ab", "non_unique": 1, "index_type": "BTREE", "expression": None}
    rows = [
        {**base, "column_name": "c", "seq_in_index": 3, "sub_part": None},
        {**base, "column_name": "a", "seq_in_index": 1, "sub_part": 10},
        {**base, "column_name": "b", "seq_in_index": 2, "sub_part": None},
    ]
    collector = MySQLRemoteCollector(
        ssm=_ssm(rows), host="h", port=3306, database="db", secret_arn=_ARN
    )
    [index] = collector.collect_indexes("t")
    assert index["columns"] == ["a", "b", "c"]
    assert index["prefix_lengths"] == [10, None, None]
    assert index["key_order_known"] is True


def test_the_postgresql_reader_sorts_keys_returned_out_of_order():
    base = {"index_name": "ix_ab", "is_unique": "f", "is_primary": "f", "index_type": "btree",
            "predicate": None, "has_expressions": "f", "index_expressions": None,
            "index_def": "CREATE INDEX ix_ab ON public.t USING btree (a, b, c)"}  # fmt: skip
    rows = [
        {**base, "column_name": "b", "seq_in_index": 2},
        {**base, "column_name": "c", "seq_in_index": 3},
        {**base, "column_name": "a", "seq_in_index": 1},
    ]
    ssm = _ssm(rows)
    collector = PostgreSQLRemoteCollector(
        ssm=ssm, host="h", port=5432, database="db", secret_arn=_ARN, region="us-east-1"
    )
    [index] = collector.collect_indexes("t")
    assert index["columns"] == ["a", "b", "c"]
    assert index["key_order_known"] is True
    # The query selects the position it sorts on.
    [sql] = [
        c.kwargs["sql"] for c in ssm.run_sql_json.call_args_list if "pg_index" in c.kwargs["sql"]
    ]
    assert "AS seq_in_index" in sql


def test_the_sqlserver_reader_sorts_keys_returned_out_of_order():
    base = {"index_name": "IX_ab", "is_unique": 0, "is_primary_key": 0,
            "index_type": "NONCLUSTERED"}  # fmt: skip
    rows = [
        {**base, "column_name": "Note", "key_ordinal": 0},
        {**base, "column_name": "B", "key_ordinal": 2},
        {**base, "column_name": "A", "key_ordinal": 1},
    ]
    collector = SQLServerRemoteCollector(
        ssm=_ssm(rows), host="h", port=1433, database="db", secret_arn=_ARN, region="us-east-1"
    )
    [index] = collector.collect_indexes("dbo.t")
    assert index["columns"] == ["A", "B"]
    assert index["included_columns"] == ["Note"]
    assert index["key_order_known"] is True


def test_the_oracle_reader_sorts_keys_returned_out_of_order():
    base = {"index_name": "IX_AB", "uniqueness": "NONUNIQUE", "index_type": "NORMAL",
            "is_primary": "NO"}  # fmt: skip
    rows = [
        {**base, "column_name": "B", "key_ordinal": 2},
        {**base, "column_name": "A", "key_ordinal": 1},
    ]
    collector = OracleRemoteCollector(
        ssm=_ssm(rows), host="h", port=1521, database="ORCLPDB1", secret_arn=_ARN
    )
    [index] = collector.collect_indexes("APP.T")
    assert index["columns"] == ["a", "b"]
    assert index["key_order_known"] is True


# ---------------------------------------------------------------------------
# Each collector carries the mark into the contract
# ---------------------------------------------------------------------------


def _raw_table(mark: bool | None) -> dict[str, Any]:
    return {
        "table_name": "t",
        "schema_name": "app",
        "columns": [
            {"column_name": "a", "data_type": "int", "is_nullable": "NO"},
            {"column_name": "b", "data_type": "int", "is_nullable": "NO"},
        ],
        "indexes": [
            {"index_name": "ix_ab", "columns": ["b", "a"], "is_unique": False,
             "is_primary": False, "index_type": "btree", "key_order_known": mark}
        ],  # fmt: skip
    }


_BUILDERS = {
    "mysql": lambda t: mysql_collector._build_tables([t], "db"),
    "mysql-ddl": lambda t: mysql_collector._build_tables_from_ddl(
        [{**t, "table_id": "db.t"}], "db"
    ),
    "postgresql": lambda t: postgres_collector._build_tables({"tables": [t]}),
    "sqlserver": lambda t: sqlserver_collector._build_tables({"tables": [t]}),
    "oracle": lambda t: oracle_collector._build_tables({"tables": [t]}),
}


@pytest.mark.passes_on_main  # #2627: guards the pass-through #2289 added
@pytest.mark.parametrize("builder", sorted(_BUILDERS))
@pytest.mark.parametrize("mark", [True, False, None])
def test_every_collector_carries_the_mark(builder: str, mark: bool | None) -> None:
    [table] = _BUILDERS[builder](_raw_table(mark))
    [index] = table.indexes
    assert index.key_order_known is mark
    assert index.columns == ["b", "a"]
