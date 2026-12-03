# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Every statement of an Aurora MySQL draft runs on a MySQL 8.0 server (#2614).

Each case is one the DNN and discourse samples' drafts failed on (ERROR 1170, 1075, 1166,
1059, 1071, and the 1067 the 1170 hid), on synthetic tables. The statements themselves run
on a real server in ``tests/integration/test_sample_drafts_mysql.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.contracts.schema_design_input import AgentTable
from src.tools.schema.aurora_common.ddl_generator import (
    DdlResult,
    generate_mysql_ddl,
    generate_pg_ddl,
    mysql_name,
)
from src.tools.schema.aurora_common.delta_merge import AuroraDesignBase, merge_design_delta
from src.tools.schema.aurora_common.saved_design import check_design_ddl


def _table(name: str, columns: list[dict], **extra) -> AgentTable:
    return AgentTable.model_validate(
        {"table_id": f"db.{name}", "table_name": name, "row_count": 1, "columns": columns,
         **extra}
    )  # fmt: skip


def _col(name: str, data_type: str, nullable: bool = False, **extra) -> dict:
    return {"column_name": name, "data_type": data_type, "nullable": nullable, **extra}


def _design(tables: list[AgentTable], source_engine: str = "sqlserver") -> dict:
    base = AuroraDesignBase(
        engine="aurora_mysql",
        job_id="j1",
        source_database="db",
        source_engine=source_engine,
        tables=tables,
        source_data_types={},
    )
    merged = merge_design_delta(base, {"delta_version": "1.0"}, strict=False)
    assert merged.output is not None
    return merged.output


def _types(result: DdlResult) -> dict[str, str]:
    return {c.name: c.aurora_type for t in result.tables for c in t.columns}


# ---------------------------------------------------------------------------
# 1. SQL Server uniqueidentifier (ERROR 1170 in a key)
# ---------------------------------------------------------------------------


def test_a_uniqueidentifier_key_is_char_36_on_aurora_mysql_and_uuid_on_postgresql():
    table = _table(
        "Users",
        [_col("UserId", "uniqueidentifier", max_length=16), _col("Name", "nvarchar",
         max_length=50)],
        primary_key=["UserId"],
    )  # fmt: skip
    mysql = generate_mysql_ddl([table], source_engine="sqlserver")
    assert _types(mysql)["UserId"] == "CHAR(36)"
    assert "PRIMARY KEY (`UserId`)" in mysql.tables[0].create_sql
    assert not [r for r in mysql.residuals if r["column"] == "UserId"]
    assert _types(generate_pg_ddl([table], source_engine="sqlserver"))["UserId"] == "UUID"


# ---------------------------------------------------------------------------
# 2. AUTO_INCREMENT outside a key (ERROR 1075)
# ---------------------------------------------------------------------------


def _identity_table() -> AgentTable:
    return _table(
        "Orders",
        [
            _col("Id", "bigint", is_auto_increment=True, normalized_data_type="integer"),
            _col("bvin", "varchar", max_length=36, normalized_data_type="string"),
        ],
        primary_key=["bvin"],
    )


def test_an_identity_column_outside_the_primary_key_gets_a_key_of_its_own():
    result = generate_mysql_ddl([_identity_table()], source_engine="sqlserver")
    sql = result.tables[0].create_sql
    assert "`Id` BIGINT AUTO_INCREMENT NOT NULL" in sql
    assert sql.endswith("  PRIMARY KEY (`bvin`),\n  KEY (`Id`)\n);")
    (note,) = [n for n in result.column_notes if n["kind"] == "identity_key"]
    assert (note["table"], note["column"]) == ("Orders", "Id")
    assert "ERROR 1075" in note["reason"]


@pytest.mark.parametrize(
    "primary_key,keyed",
    [(["Id"], False), (["Id", "bvin"], False), (["bvin", "Id"], True), ([], True)],
)
def test_the_key_is_added_only_when_the_identity_does_not_lead_the_primary_key(primary_key, keyed):
    table = _identity_table().model_copy(update={"primary_key": primary_key})
    sql = generate_mysql_ddl([table], source_engine="sqlserver").tables[0].create_sql
    assert ("KEY (`Id`)" in sql.replace("PRIMARY KEY (`Id`", "")) is keyed


def test_the_identity_key_reads_back_from_a_saved_design_and_an_edit_is_refused():
    design = _design([_identity_table()])
    assert "KEY (`Id`)" in design["generated_ddl"]
    assert check_design_ddl(design, "aurora_mysql") is not None
    (note,) = [n for n in design["app_layer_notes"] if n["feature"] == "identity_key"]
    assert note["source_object"] == "Orders.Id"
    for edit in ("KEY (`bvin`)", "UNIQUE KEY (`Id`)", "KEY (`Id`, `bvin`)", "KEY `k` (`Id`)"):
        edited = {**design, "generated_ddl": design["generated_ddl"].replace("KEY (`Id`)", edit)}
        with pytest.raises(ValueError):
            check_design_ddl(edited, "aurora_mysql")


PRE_2614 = (
    Path(__file__).parents[4] / "fixtures" / "aurora_mysql_identity_outside_key_pre_2614.json"
)


def test_a_design_saved_before_the_identity_key_still_loads_as_written(tmp_path):
    """main's generator wrote no KEY line for an identity column outside the primary key
    (the fixture is its output for this table shape, kept as written). The design loads
    and reads back byte for byte, through the check and through the artifact store."""
    from src.storage.local_store import LocalArtifactStore

    saved = json.loads(PRE_2614.read_text(encoding="utf-8"))
    assert "KEY (`Id`)" not in saved["generated_ddl"]
    assert "AUTO_INCREMENT" in saved["generated_ddl"]
    checked = check_design_ddl(saved, "aurora_mysql")
    assert checked["generated_ddl"] == saved["generated_ddl"]
    rel = "shop/pre2614/schema-aurora_mysql/v1/schema_output.json"
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text(json.dumps(saved), encoding="utf-8")
    assert LocalArtifactStore(str(tmp_path)).read_json(rel) == saved
    # The same design written today carries the line, and both forms read back.
    assert "KEY (`Id`)" in _design([_identity_table()])["generated_ddl"]


# ---------------------------------------------------------------------------
# 3. A column name that ends in a space (ERROR 1166)
# ---------------------------------------------------------------------------


def test_a_column_name_ending_in_a_space_is_left_out_with_why_on_aurora_mysql_only():
    table = _table(
        "Products",
        [_col("Id", "int"), _col("UpchargeUnit ", "nvarchar", True, max_length=10)],
        primary_key=["Id"],
    )
    result = generate_mysql_ddl([table], source_engine="sqlserver")
    assert [c.name for c in result.tables[0].columns] == ["Id"]
    (left,) = result.left_out
    assert (left["kind"], left["name"]) == ("column", "UpchargeUnit ")
    assert "ERROR 1166" in left["reason"]
    design = _design([table])
    assert "UpchargeUnit" not in design["generated_ddl"].split("-- Not created")[0]
    assert any(
        n["feature"] == "unsafe_name" and "ends in a space" in n["recommendation"]
        for n in design["app_layer_notes"]
    )
    pg = generate_pg_ddl([table], source_engine="sqlserver")
    assert [c.name for c in pg.tables[0].columns] == ["Id", "UpchargeUnit "]


# ---------------------------------------------------------------------------
# 4. Index and foreign key names over 64 characters (ERROR 1059)
# ---------------------------------------------------------------------------

_LONG_INDEX = "IX_CoreMessaging_MessageRecipients_UserID_MessageID_Read_SendToast"
_LONG_FK = "FK_CoreMessaging_NotificationTypeActions_CoreMessaging_NotificationTypes"


def _named_tables() -> list[AgentTable]:
    parent = _table("Parent", [_col("Id", "int")], primary_key=["Id"])
    child = _table(
        "Child",
        [_col("Id", "int"), _col("ParentId", "int")],
        primary_key=["Id"],
        indexes=[{"index_name": _LONG_INDEX, "columns": ["ParentId"], "is_unique": False,
                  "is_primary": False}],
        foreign_keys=[{"constraint_name": _LONG_FK, "columns": ["ParentId"],
                       "referenced_table": "Parent", "referenced_columns": ["Id"]}],
    )  # fmt: skip
    return [parent, child]


def test_mysql_name_keeps_a_short_name_and_fits_a_long_one_the_same_way_every_time():
    assert mysql_name("IX_short") == "IX_short"
    assert mysql_name("x" * 64) == "x" * 64
    new = mysql_name(_LONG_INDEX)
    assert len(new) == 64 and new.startswith(_LONG_INDEX[:55] + "_")
    assert mysql_name(_LONG_INDEX) == new
    assert mysql_name(_LONG_INDEX + "2") != new


def test_long_index_and_foreign_key_names_are_renamed_in_the_draft_and_the_design():
    new_ix, new_fk = mysql_name(_LONG_INDEX), mysql_name(_LONG_FK)
    result = generate_mysql_ddl(_named_tables(), source_engine="sqlserver")
    assert f"CREATE INDEX `{new_ix}`" in result.full_ddl
    assert f"ADD CONSTRAINT `{new_fk}`" in result.full_ddl
    assert _LONG_INDEX not in result.full_ddl and _LONG_FK not in result.full_ddl
    design = _design(_named_tables())
    notes = {n["feature"]: n for n in design["app_layer_notes"] if "renamed" in n["feature"]}
    assert notes["index_renamed"]["source_object"] == f"Child.{_LONG_INDEX}"
    assert notes["index_renamed"]["recommendation"].startswith(f"Created as {new_ix}: ")
    assert notes["foreign_key_renamed"]["recommendation"].startswith(f"Created as {new_fk}: ")
    assert "ERROR 1059" in notes["foreign_key_renamed"]["recommendation"]
    assert check_design_ddl(design, "aurora_mysql") is not None


@pytest.mark.passes_on_main  # Aurora PostgreSQL keeps its own 63-byte rule (#2410)
def test_aurora_postgresql_keeps_the_long_names_as_before():
    result = generate_pg_ddl(_named_tables(), source_engine="sqlserver")
    assert f'"{_LONG_FK}"' in result.full_ddl


# ---------------------------------------------------------------------------
# 5 and 6. Keys over 3,072 bytes (ERROR 1071)
# ---------------------------------------------------------------------------


def _keyed(cols: list[tuple[str, int]], unique: bool, pk: list[str] | None = None) -> AgentTable:
    return _table(
        "incoming_referers",
        [_col("id", "integer"), *[_col(n, "character varying", max_length=k) for n, k in cols],
         _col("incoming_domain_id", "integer")],
        primary_key=pk if pk is not None else ["id"],
        indexes=[{"index_name": "ix_keyed", "columns": [n for n, _ in cols] + ["incoming_domain_id"],
                  "is_unique": unique, "is_primary": False}],
    )  # fmt: skip


def test_an_over_long_indexed_varchar_keeps_its_length_and_the_index_keys_a_prefix():
    """discourse's index_incoming_referers_on_path_and_incoming_domain_id: a varchar(1000)
    next to an integer. The column keeps the 1,000 characters the source states (#2614
    review); the index keys a prefix of it."""
    result = generate_mysql_ddl(
        [_keyed([("path", 1000)], unique=False)], source_engine="postgresql"
    )
    assert _types(result)["path"] == "VARCHAR(1000)"
    assert not [r for r in result.residuals if r["column"] == "path"]
    assert (
        "CREATE INDEX `ix_keyed` ON `incoming_referers` (`path`(766), `incoming_domain_id`);"
        in (result.full_ddl)
    )
    (note,) = [n for n in result.index_notes if n["index"] == "ix_keyed"]
    assert "keep the lengths the source states" in note["reason"]


def test_a_unique_key_over_the_limit_keeps_its_lengths_and_is_flagged_not_narrowed():
    """The reviewer's case: varchar(1000) and varchar(500) in a UNIQUE index. Neither column
    is shortened; the index keys prefixes, so it cannot stay UNIQUE, and the draft says the
    source's uniqueness is not kept, a note the migration risks count as application work."""
    from src.agents.referee.migration_risks import _NO_LOGIC_FEATURES

    table = _keyed([("path", 1000), ("s", 500)], unique=True)
    result = generate_mysql_ddl([table], source_engine="postgresql")
    assert (_types(result)["path"], _types(result)["s"]) == ("VARCHAR(1000)", "VARCHAR(500)")
    statement = next(i for i in result.tables[0].index_sql if "ix_keyed" in i)
    assert statement.startswith("CREATE INDEX `ix_keyed`")  # not UNIQUE: prefixes only
    assert "`path`(" in statement and "`s`(" in statement
    (flag,) = [n for n in result.index_notes if n.get("kind") == "unique_not_kept"]
    assert "path, s" in flag["reason"] and "not enforce" in flag["reason"]
    design = _design([table], source_engine="postgresql")
    (note,) = [n for n in design["app_layer_notes"] if n["feature"] == "unique_key_not_kept"]
    assert note["source_object"] == "incoming_referers.ix_keyed"
    assert "unique_key_not_kept" not in _NO_LOGIC_FEATURES
    assert check_design_ddl(design, "aurora_mysql") is not None


def test_a_primary_key_over_the_limit_keeps_its_length_and_keys_a_prefix_flagged():
    table = _table(
        "pages",
        [_col("url", "character varying", max_length=1000)],
        primary_key=["url"],
    )
    result = generate_mysql_ddl([table], source_engine="postgresql")
    assert _types(result)["url"] == "VARCHAR(1000)"
    assert "PRIMARY KEY (`url`(768))" in result.tables[0].create_sql
    (flag,) = [n for n in result.index_notes if n.get("kind") == "unique_not_kept"]
    assert (flag["index"], "primary key is not kept" in flag["reason"]) == ("PRIMARY", True)


def test_lengthless_key_parts_share_the_key_and_the_unique_index_and_foreign_key_stay():
    """The #2617 review's case: a parent key of four lengthless nvarchar columns."""
    cols = ["A", "B", "C", "D"]
    parent = _table(
        "Parent",
        [_col("Id", "int"), *[_col(c, "nvarchar") for c in cols]],
        primary_key=["Id"],
        indexes=[{"index_name": "UQ_Parent", "columns": cols, "is_unique": True,
                  "is_primary": False}],
    )  # fmt: skip
    child = _table(
        "Child",
        [_col("Id", "int"), *[_col(c, "nvarchar") for c in cols]],
        primary_key=["Id"],
        foreign_keys=[{"constraint_name": "FK_Child_Parent", "columns": cols,
                       "referenced_table": "Parent", "referenced_columns": cols}],
    )  # fmt: skip
    result = generate_mysql_ddl([parent, child], source_engine="sqlserver")
    types = {(t.table_name, c.name): c.aurora_type for t in result.tables for c in t.columns}
    assert {types[("Parent", c)] for c in cols} == {"VARCHAR(192)"}
    assert "CREATE UNIQUE INDEX `UQ_Parent` ON `Parent` (`A`, `B`, `C`, `D`);" in result.full_ddl
    assert "FK_Child_Parent" in result.full_ddl


@pytest.mark.passes_on_main  # a key whose lengths are the source's is never narrowed
def test_a_key_of_real_lengths_is_never_narrowed():
    table = _table(
        "t",
        [_col("id", "int"), _col("a", "varchar", max_length=700),
         _col("b", "varchar", max_length=100)],
        primary_key=["id"],
        indexes=[{"index_name": "ix_ab", "columns": ["a", "b"], "is_unique": False,
                  "is_primary": False}],
    )  # fmt: skip
    result = generate_mysql_ddl([table], source_engine="mysql")
    assert (_types(result)["a"], _types(result)["b"]) == ("VARCHAR(700)", "VARCHAR(100)")


# ---------------------------------------------------------------------------
# A date default MySQL cannot read (ERROR 1067)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "default,kept",
    [("('01/01/2000')", False), ("('2000-01-01')", True), ("('20000101')", True),
     ("('2000-01-01 10:30:00')", True), ("('2000-13-45')", False), ("('2001-02-29')", False),
     ("('2000-01-01 25:00:00')", False), ("('20001345')", False)],
)  # fmt: skip
def test_a_date_default_aurora_mysql_cannot_read_is_dropped_with_a_note(default, kept):
    table = _table(
        "RMA",
        [_col("Id", "int"), _col("DateOfReturn", "datetime", default_value=default)],
        primary_key=["Id"],
    )
    result = generate_mysql_ddl([table], source_engine="sqlserver")
    sql = result.tables[0].create_sql
    assert ("DEFAULT '" in sql) is kept
    noted = [n for n in result.column_notes if n["kind"] == "default"]
    assert bool(noted) is not kept
