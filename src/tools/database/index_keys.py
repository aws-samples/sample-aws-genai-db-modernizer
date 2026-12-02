# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Expression index keys, as the collectors report them (#295).

Every catalog the collectors read reports one row per index key, and an
expression key has no column to name:

- PostgreSQL: ``pg_index.indkey`` holds 0 for an expression key, and 0 is never
  an ``attnum``, so the (left) join to ``pg_attribute`` gives a NULL column
  name. The queries also report a ``has_expressions`` flag and the expression
  text (:func:`expression_key_fields`).
- MySQL 8.0.13+: a functional key part has a NULL ``COLUMN_NAME`` in
  ``information_schema.statistics`` (and its text in ``EXPRESSION``).
- Oracle: a function-based key is stored as a hidden virtual column named
  ``SYS_NCnnnnn$``, which ``ALL_IND_COLUMNS`` reports in place of a column.
  Oracle stores a descending key the same way, so that reads as an expression
  key too.
- SQL Server and MariaDB index only real (possibly computed) columns, so every
  key row names a column.

A key list with the expression keys left out is a narrower index, and a
narrower UNIQUE index rejects rows the source accepts. So every path flags the
index instead (:func:`add_index_key`), and the draft notes it rather than
building it. This is the one place that reads those raw columns, so the live
paths and the offline path put the same thing on the contract.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from src.tools.database.index_prefix import prefix_length

# Both a JSON dump and a psql text dump reach us, so the boolean arrives
# either already parsed or as PostgreSQL's own 't'/'f'.
_TRUTHY = (True, 1, "t", "true", "1")

# The hidden virtual column Oracle creates for a function-based index key.
_ORACLE_EXPRESSION_COLUMN = re.compile(r"sys_nc\d+\$", re.IGNORECASE)


def expression_key_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """The ``Index`` fields describing one raw index row's expression keys.

    The two text fields ride along only for an index that actually has
    expression keys: ``pg_get_indexdef`` is never null, and carrying every
    plain index's CREATE statement into every schema designer's prompt would
    be a lot of text that says nothing the columns don't already.
    """
    if row.get("has_expressions") not in _TRUTHY:
        return {"has_expressions": False, "index_expressions": None, "index_def": None}
    return {
        "has_expressions": True,
        "index_expressions": row.get("index_expressions") or None,
        "index_def": row.get("index_def") or None,
    }


def is_expression_key(column_name: Any, source_engine: str | None = None) -> bool:
    """Whether a raw index key row stands for an expression, not a column.

    A row with no column name is one on every engine. On Oracle, so is a row
    naming the ``SYS_NCnnnnn$`` column a function-based key is stored as.
    """
    name = "" if column_name is None else str(column_name).strip()
    if not name:
        return True
    engine = (source_engine or "").strip().lower()
    return engine == "oracle" and _ORACLE_EXPRESSION_COLUMN.fullmatch(name) is not None


def is_included_column(row: Mapping[str, Any]) -> bool:
    """Whether a raw SQL Server index row is stored in the index but not a key part (#2227).

    Both SQL Server paths read ``sys.index_columns.key_ordinal``: 0 for an INCLUDE column,
    from 1 for a key part. 0 also marks the partitioning column SQL Server adds to a
    non-unique index on a partitioned table (``is_included_column`` 0 there), which is not
    a key part either, so the two paths split on ``key_ordinal`` alone and agree. A row
    with ``seq_in_index`` (the other engines) is a key part; one with neither position
    falls back to ``is_included_column``.
    """
    if row.get("seq_in_index") is not None:
        return False
    if row.get("key_ordinal") is not None:
        try:
            return int(row["key_ordinal"]) == 0
        except (TypeError, ValueError):
            return False
    flag = row.get("is_included_column")
    return flag in _TRUTHY or flag == "True"


def settle_included_columns(index: dict[str, Any]) -> None:
    """Finish ``included_columns`` once every row of ``index`` is added (#2227).

    An index whose every row reads as included has no key column to name: a columnstore
    index lists its columns with ``key_ordinal`` 0. Its columns stay the key list, as
    before. ``included_columns`` is dropped when there is none.
    """
    included = index.pop("included_columns", None) or []
    if included and not index["columns"] and not index.get("has_expressions"):
        index["columns"] = included
        if "prefix_lengths" in index:
            index["prefix_lengths"] = [None] * len(included)
        return
    if included:
        index["included_columns"] = included


def add_index_key(
    index: dict[str, Any], row: Mapping[str, Any], source_engine: str | None = None
) -> None:
    """Add one raw key row to an index dict being built from catalog rows.

    A column key joins ``index["columns"]``. An expression key sets
    ``has_expressions`` instead, and its text, when the row carries one
    (MySQL's ``expression``), joins ``index_expressions``. An index dict that carries
    ``prefix_lengths`` gets each column key's prefix length (MySQL ``sub_part``) too.
    """
    column = row.get("column_name")
    if is_included_column(row) and not is_expression_key(column, source_engine):
        # #2227: a SQL Server INCLUDE column is stored in the index, not part of its key.
        index.setdefault("included_columns", []).append(column)
        return
    if not is_expression_key(column, source_engine):
        index["columns"].append(column)
        if "prefix_lengths" in index:  # MySQL SUB_PART (#1623), aligned with ``columns``
            index["prefix_lengths"].append(prefix_length(row.get("sub_part")))
        return
    index["has_expressions"] = True
    text = str(row.get("expression") or "").strip()
    if text:
        known = index.get("index_expressions")
        index["index_expressions"] = f"{known}, {text}" if known else text


def index_key_position(row: Mapping[str, Any]) -> tuple[bool, int]:
    """Sort key for an index row: its position in the index, rows without one last.

    ``seq_in_index`` is MySQL's (from 1), PostgreSQL's (``array_position`` on ``indkey``,
    from 0) and Oracle's. SQL Server's ``key_ordinal`` is 0 for an included column, which
    follows the key columns.
    """
    included = False
    position = row.get("seq_in_index")
    if position is None:
        position = row.get("key_ordinal")
        included = True
    try:
        number = int(position)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return (True, 0)
    return (included and number <= 0, number)


def in_key_order(rows: Iterable[Mapping[str, Any]]) -> list[Any]:
    """``rows`` sorted on their key positions (``index_key_position``), stable, so each
    index's keys are in key order whatever order the rows came back in (#1927, #2627).
    The offline parser and every live reader sort with it."""
    return sorted(rows, key=index_key_position)
