# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A query's tables come from the collected query, not the saved design (#2608).

A saved design's access pattern carries its own ``source_tables`` list and, for
DynamoDB, a ``pattern_group`` the contract requires. A design can write anything in
either, so a query group built from a designed access pattern reads the collected
query's ``tables_accessed`` first:

- when the collected query names no real table, the query is in a no-table group
  ("Utility and session statements", "No source table"), whatever group or tables the
  design gives it;
- when it names real tables, the design's ``pattern_group`` names the group (the
  DynamoDB contract's display label), and with none, the collected tables do, never
  the design's own table names.

A pattern whose ids match no collected query, or only one with no ``tables_accessed``
field, has no collected fact to read, so the design still decides (#2280 covers the
label of such a pattern).
"""

from __future__ import annotations

from typing import Any

import pytest

from src.agents.referee.synthesis_data import EngineArtifacts, SynthesisData
from src.agents.referee.synthesis_report import (
    UNRESOLVED_TABLE_GROUP_LABEL,
    UTILITY_GROUP_LABEL,
    build_query_groups,
)
from src.contracts.dynamodb_model_output import AccessPattern

ENGINES = ["aurora_mysql", "documentdb"]


def _plain_pattern(engine: str, source_tables: list[str]) -> dict[str, Any]:
    """An access pattern as the Aurora and DocumentDB designs write one: no group."""
    return {
        "pattern_id": "AP-1",
        "operation": "SELECT",
        "source_tables": source_tables,
        "source_query_ids": ["q1"],
        "design_rps": 0.1,
    }


def _dynamodb_pattern(source_tables: list[str], pattern_group: str) -> dict[str, Any]:
    """A DynamoDB access pattern the contract accepts (``pattern_group`` required)."""
    return AccessPattern.model_validate(
        {
            "pattern_id": "DDB-AP-1",
            "pattern_group": pattern_group,
            "query_ids": ["q1"],
            "source_tables": source_tables,
            "description": "Read one user",
            "operation": "GetItem",
            "table_name": "app",
            "key_condition": "PK=user_id",
            "design_rps": 0.1,
            "item_size_bytes": 512,
        }
    ).model_dump()


def _group_name(engine: str, pattern: dict[str, Any], queries: list[dict]) -> str:
    data = SynthesisData(job_id="job-2608", database_name="wordpress")
    data.triage = {"selected_agents": [{"agent_type": engine}]}
    data.collector = {"queries": {"query_patterns": queries}}
    data.engines[engine] = EngineArtifacts(
        engine=engine, analysis={}, schema_design={"access_patterns": [pattern]}
    )
    names = [str(g["group_name"]) for g in build_query_groups(data) if g["access_patterns"]]
    assert len(names) == 1, names
    return names[0]


_ON_USERS = [
    {
        "query_id": "q1",
        "query_text": "SELECT * FROM wp_users WHERE ID = ?",
        "tables_accessed": ["wp_users"],
    }
]
_SHOW_TABLES = [{"query_id": "q1", "query_text": "SHOW TABLES", "tables_accessed": ["unknown"]}]


@pytest.mark.parametrize("engine", ENGINES)
def test_an_unknown_design_table_never_moves_a_collected_query_into_no_source_table(
    engine: str,
) -> None:
    assert _group_name(engine, _plain_pattern(engine, ["unknown"]), _ON_USERS) == "wp_users"


@pytest.mark.parametrize("engine", ENGINES)
def test_the_collected_tables_name_the_group_not_the_design_tables(engine: str) -> None:
    """The review's case: a design listing ``wp_options`` for a query on ``wp_users``."""
    assert _group_name(engine, _plain_pattern(engine, ["wp_options"]), _ON_USERS) == "wp_users"


@pytest.mark.parametrize("engine", ENGINES)
def test_a_design_table_never_takes_a_collected_utility_statement_out_of_its_group(
    engine: str,
) -> None:
    pattern = _plain_pattern(engine, ["wp_users"])
    assert _group_name(engine, pattern, _SHOW_TABLES) == UTILITY_GROUP_LABEL


@pytest.mark.parametrize("engine", ENGINES)
def test_a_collected_query_with_no_table_is_listed_with_no_source_table(engine: str) -> None:
    collected = [{"query_id": "q1", "query_text": "SELECT 1", "tables_accessed": []}]
    pattern = _plain_pattern(engine, ["wp_posts"])
    assert _group_name(engine, pattern, collected) == UNRESOLVED_TABLE_GROUP_LABEL


def test_a_dynamodb_group_never_holds_a_collected_utility_statement() -> None:
    pattern = _dynamodb_pattern(["wp_users"], "User lookups")
    assert _group_name("dynamodb", pattern, _SHOW_TABLES) == UTILITY_GROUP_LABEL


def test_a_dynamodb_group_never_holds_a_collected_query_with_no_table() -> None:
    collected = [{"query_id": "q1", "query_text": "SELECT 1", "tables_accessed": []}]
    pattern = _dynamodb_pattern(["wp_users"], "User lookups")
    assert _group_name("dynamodb", pattern, collected) == UNRESOLVED_TABLE_GROUP_LABEL


@pytest.mark.passes_on_main
def test_a_dynamodb_group_names_a_collected_query_on_a_real_table() -> None:
    """Its tables are real, so the contract's display label names its group, even when
    the design's own list says ``unknown``."""
    pattern = _dynamodb_pattern(["unknown"], "Misc")
    assert _group_name("dynamodb", pattern, _ON_USERS) == "Misc"


@pytest.mark.passes_on_main
@pytest.mark.parametrize("engine", ENGINES)
def test_a_design_that_agrees_with_the_collection_keeps_its_group(engine: str) -> None:
    collected = [
        {
            "query_id": "q1",
            "query_text": "SELECT * FROM wp_posts WHERE ID = ?",
            "tables_accessed": ["wp_posts"],
        }
    ]
    assert _group_name(engine, _plain_pattern(engine, ["wp_posts"]), collected) == "wp_posts"


@pytest.mark.passes_on_main
@pytest.mark.parametrize("engine", ENGINES)
def test_a_pattern_with_no_collected_query_reads_its_own_tables(engine: str) -> None:
    unknown = _group_name(engine, _plain_pattern(engine, ["unknown"]), [])
    assert unknown == UNRESOLVED_TABLE_GROUP_LABEL
    assert _group_name(engine, _plain_pattern(engine, ["wp_posts"]), []) == "wp_posts"


@pytest.mark.passes_on_main
@pytest.mark.parametrize("engine", ENGINES)
def test_a_collected_query_with_no_tables_field_reads_the_design_tables(engine: str) -> None:
    collected = [{"query_id": "q1", "query_text": "SELECT * FROM wp_posts"}]
    assert _group_name(engine, _plain_pattern(engine, ["wp_posts"]), collected) == "wp_posts"


@pytest.mark.passes_on_main
def test_a_dynamodb_pattern_with_no_collected_query_keeps_its_group() -> None:
    pattern = _dynamodb_pattern(["unknown"], "User lookups")
    assert _group_name("dynamodb", pattern, []) == "User lookups"
