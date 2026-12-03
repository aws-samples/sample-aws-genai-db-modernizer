# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""#950: migration risks raised from the facts synthesis already computes.

One positive and one negative case per rule in ``migration_risks.RULES`` (and
per severity of the rules with more than one), the id numbering, the wave-gate
strategy lines and the plain wording.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

import src.agents.referee.migration_risks as migration_risks
from src.agents.referee.migration_risks import (
    GATE_IDS_NAMED,
    PENDING_FACT_HOOKS,
    RULES,
    add_migration_risks,
    build_migration_risks,
    last_risk_number,
    wave_gate_strategies,
)
from src.shared.cutover_message import CUTOVER_MESSAGE as CUTOVER
from src.shared.left_out_objects import LEFT_OUT_FEATURES
from src.shared.prose_style import find_style_hits
from src.shared.report_facts import CLOSE_CALL_MARGIN, close_call_facts

AURORA = "aurora_mysql"
DDB = "dynamodb"
DOC = "documentdb"
CACHE = "elasticache"

WAVE_1 = {
    "wave": 1,
    "engines": [AURORA],
    "homogeneity": "homogeneous",
    "moves_from": ["mysql"],
    "tables": ["db.a", "db.b", "db.c", "db.d"],
    "table_count": 4,
}
WAVE_2 = {"wave": 2, "engines": [CACHE], "moves_from": [], "tables": [], "table_count": 0}


def _wave_3(owners: list[dict[str, str]], tables: list[str], engines: list[str] | None = None):
    return {
        "wave": 3,
        "engines": engines or [DDB],
        "moves_from": [AURORA],
        "tables": tables,
        "table_count": len(tables),
        "table_owners": owners,
    }


WAVES = [WAVE_1, WAVE_2, _wave_3([], [])]


def _qa(qid: str, engine: str, tables: list[str], **extra: Any) -> dict[str, Any]:
    return {"query_id": qid, "assigned_engine": engine, "source_tables": tables, **extra}


def _q(qid: str, query_type: str, tables: list[str]) -> dict[str, Any]:
    return {"query_id": qid, "query_type": query_type, "tables_accessed": tables}


def _build(**kw: Any) -> list[dict[str, Any]]:
    kw.setdefault("migration_waves", [WAVE_1, WAVE_2])
    kw.setdefault("query_assignments", [])
    kw.setdefault("source_queries", [])
    kw.setdefault("source_engine", "mysql")
    return build_migration_risks(**kw)


def _rules(risks: list[dict[str, Any]]) -> list[str]:
    return [r["rule"] for r in risks]


def _one(risks: list[dict[str, Any]], rule: str) -> dict[str, Any]:
    found = [r for r in risks if r["rule"] == rule]
    assert len(found) == 1, (rule, _rules(risks))
    return found[0]


# ---------------------------------------------------------------------------
# Tables kept current by CDC: one risk per wave
# ---------------------------------------------------------------------------


def _source(table: str, source: str | None, replicas: dict[str, list[str]], writers=None):
    return {
        "table": table,
        "source_of_truth": source,
        "write_engines": writers or ([source] if source else []),
        "write_query_ids": [f"w-{table}"],
        "replicas": [{"engine": e, "read_query_ids": q} for e, q in replicas.items()],
    }


def test_replicated_tables_are_one_medium_sync_risk_for_their_wave() -> None:
    risks = _build(
        migration_waves=[WAVE_1, WAVE_2, _wave_3([], ["db.a", "db.b"], [DDB, DOC])],
        table_sources=[
            _source("db.a", DDB, {AURORA: ["r1", "r2"]}),
            _source("db.b", DOC, {DDB: ["r3"]}),
            _source("db.c", AURORA, {}),
        ],
    )
    risk = _one(risks, "sync.wave")
    assert risk["severity"] == "MEDIUM"
    assert risk["affected_tables"] == ["db.a", "db.b"]
    assert risk["query_ids"] == ["r1", "r2", "r3"]
    # The later of the two engines' waves starts the replication.
    assert risk["wave"] == 3
    # A merged wave's risk is filed under no single engine.
    assert risk["description"] == (
        "Wave 3: 3 reads run on a copy of 2 tables that CDC keeps current from DocumentDB "
        "and DynamoDB across 2 engine pairs, so a read there can miss a recent write."
    )
    assert "sources of truth section" in risk["mitigation"]
    assert "Wave 3 gate" in risk["mitigation"]


def test_a_single_engine_table_raises_no_sync_risk() -> None:
    risks = _build(
        migration_waves=[WAVE_1, WAVE_2, _wave_3([], ["db.a"])],
        table_sources=[_source("db.a", DDB, {})],
    )
    assert risks == []


def test_a_table_written_on_several_engines_makes_the_wave_sync_risk_high() -> None:
    risks = _build(
        migration_waves=WAVES,
        table_sources=[
            _source("db.a", None, {}, writers=[AURORA, DDB]),
            _source("db.b", DDB, {AURORA: ["r1"]}),
        ],
    )
    risk = _one(risks, "sync.wave")
    assert risk["severity"] == "HIGH"
    assert risk["affected_tables"] == ["db.a", "db.b"]
    assert "w-db.a" in risk["query_ids"]
    assert risk["description"].startswith(
        "[dynamodb] Wave 3: 1 table takes writes on Aurora MySQL and DynamoDB"
    )


KEPT = [{"table": "db.c", "owner": AURORA, "sync": "CDC"}]


def test_tables_no_captured_query_writes_are_a_low_cdc_copy() -> None:
    """#2238: the data-movement plan feeds a table nothing writes from a hub topic, as
    the wave plan says; the risk says CDC keeps its copy current and stays LOW, since
    only a write outside the captured workload changes it."""
    risks = _build(
        migration_waves=[WAVE_1, WAVE_2, _wave_3(KEPT, ["db.c"])],
        query_assignments=[_qa("r1", DDB, ["db.c"])],
        source_queries=[_q("r1", "SELECT", ["db.c"])],
        table_sources=[],
    )
    risk = _one(risks, "sync.wave")
    assert risk["severity"] == "LOW"
    assert risk["affected_tables"] == ["db.c"]
    assert risk["query_ids"] == ["r1"]
    assert risk["description"] == (
        "[dynamodb] Wave 3: 1 table is read on an engine that does not own it and written "
        "by no captured query; CDC keeps its copy current, and the copy changes only when "
        "something outside the captured workload writes the table."
    )
    assert risk["mitigation"] == (
        "Before Wave 3 starts, set up CDC for the table no captured query writes, and check "
        "whether anything outside the captured workload writes it. Compare the row counts "
        "on both sides. See the Wave 3 gate in the roadmap."
    )
    assert "one-time" not in risk["description"] and "once" not in risk["mitigation"]


def test_an_unwritten_tables_copy_folds_into_the_waves_cdc_risk() -> None:
    risks = _build(
        migration_waves=[WAVE_1, WAVE_2, _wave_3(KEPT, ["db.a", "db.c"])],
        query_assignments=[_qa("r1", DDB, ["db.c"])],
        source_queries=[_q("r1", "SELECT", ["db.c"])],
        table_sources=[_source("db.a", DDB, {AURORA: ["r2"]})],
    )
    risk = _one(risks, "sync.wave")
    assert risk["severity"] == "MEDIUM"
    assert risk["affected_tables"] == ["db.a", "db.c"]
    assert risk["description"] == (
        "[dynamodb] Wave 3: 2 queries read 2 tables on an engine that does not own them. "
        "1 of them reads a copy of 1 table that CDC keeps current from DynamoDB across 1 "
        "engine pair, so a read there can miss a recent write. The other table is written "
        "by no captured query; CDC keeps its copy current too, and the copy changes only "
        "when something outside the captured workload writes the table."
    )
    assert risk["query_ids"] == ["r1", "r2"]
    assert risk["mitigation"] == (
        "Before Wave 3 starts, set up CDC for each engine pair the sources of truth section "
        "lists, and send any read that must see its own write to its source of truth; set "
        "up CDC for the table no captured query writes, and check whether anything outside "
        "the captured workload writes it. Compare the row counts on both sides. See the "
        "Wave 3 gate in the roadmap."
    )


def test_the_sync_risk_counts_both_directions_of_the_waves_copies() -> None:
    """The discourse judge read "a copy of 81 tables" plus "37 more tables" against the
    wave's 70 dual-read and 64 kept-in-sync tables: the 81 counted written tables both
    ways, the 37 only the unwritten ones the wave reads from another owner, so the 16
    unwritten tables the wave owns and Aurora reads were in no count. Both directions
    count, and the total is the tables an engine reads without owning them."""
    risks = _build(
        # DynamoDB owns db.a (never written) and db.b (written, replicated to Aurora);
        # db.c is Aurora's, never written, read by DynamoDB.
        migration_waves=[WAVE_1, WAVE_2, _wave_3(KEPT, ["db.a", "db.b", "db.c"])],
        query_assignments=[
            _qa("r1", DDB, ["db.c"]),
            _qa("r2", AURORA, ["db.a"]),
            _qa("r3", AURORA, ["db.b"]),
            _qa("o1", DDB, ["db.a"]),
        ],
        source_queries=[_q(q, "SELECT", []) for q in ("r1", "r2", "r3", "o1")],
        table_sources=[_source("db.b", DDB, {AURORA: ["r3"]})],
    )
    risk = _one(risks, "sync.wave")
    assert risk["severity"] == "MEDIUM"
    assert risk["affected_tables"] == ["db.a", "db.b", "db.c"]
    # The reads of a copy are the evidence; the owner's own read of db.a is not.
    assert risk["query_ids"] == ["r1", "r2", "r3"]
    # The text's query count is the risk's evidence count (the judge read "435 reads"
    # against 531 query ids): all of them first, then the ones on a CDC copy.
    assert risk["description"] == (
        "[dynamodb] Wave 3: 3 queries read 3 tables on an engine that does not own them. "
        "1 of them reads a copy of 1 table that CDC keeps current from DynamoDB across "
        "1 engine pair, so a read there can miss a recent write. The other 2 tables are "
        "written by no captured query; CDC keeps their copies current too, and a copy "
        "changes only when something outside the captured workload writes its table."
    )
    assert len(risk["query_ids"]) == 3


def test_a_table_a_later_wave_reads_counts_in_that_waves_risk_only() -> None:
    """A table wave 2's engine owns that wave 3's engine reads is wave 3's copy (it is in
    wave 3's kept-in-sync list), never counted again in wave 2."""
    wave_2 = {
        "wave": 2,
        "engines": [DDB],
        "moves_from": [AURORA],
        "tables": ["db.a"],
        "table_count": 1,
        "table_owners": [],
    }
    wave_3 = {
        "wave": 3,
        "engines": [DOC],
        "moves_from": [AURORA],
        "tables": ["db.a"],
        "table_count": 1,
        "table_owners": [{"table": "db.a", "owner": DDB, "sync": "CDC"}],
    }
    risks = _build(
        migration_waves=[WAVE_1, wave_2, wave_3],
        query_assignments=[_qa("o1", DDB, ["db.a"]), _qa("r1", DOC, ["db.a"])],
        source_queries=[_q("o1", "SELECT", []), _q("r1", "SELECT", [])],
        table_sources=[],
    )
    risk = _one(risks, "sync.wave")
    assert risk["wave"] == 3 and risk["affected_tables"] == ["db.a"]
    assert risk["description"] == (
        "[documentdb] Wave 3: 1 table is read on an engine that does not own it and "
        "written by no captured query; CDC keeps its copy current, and the copy changes "
        "only when something outside the captured workload writes the table."
    )


def _lines(*rows: tuple[str, str, list[str]]) -> list[dict[str, Any]]:
    return [{"table": t, "owner": o, "also_read_by": r} for t, o, r in rows]


def test_with_owner_lines_each_waves_risk_counts_the_shared_per_wave_tables() -> None:
    """The review on #1644: the risk's total was its own derivation next to
    ``also_read_table_count``. Given the owner lines, the risk reads the one per-wave
    computation (``non_owner_read_tables_by_wave``), and with two migrating waves each
    names its share of the plan's total."""
    wave_2 = {
        "wave": 2,
        "engines": [DDB],
        "moves_from": [AURORA],
        "tables": ["db.a", "db.b", "db.c"],
        "table_count": 3,
        "table_owners": [{"table": "db.b", "owner": AURORA, "sync": "CDC"}],
    }
    wave_3 = {
        "wave": 3,
        "engines": [DOC],
        "moves_from": [AURORA],
        "tables": ["db.c"],
        "table_count": 1,
        "table_owners": [{"table": "db.c", "owner": DDB, "sync": "CDC"}],
    }
    lines = _lines(
        ("db.a", DDB, [AURORA]),  # never written: CDC copy, wave 2
        ("db.b", AURORA, [DDB]),  # written on Aurora: CDC, wave 2
        ("db.c", DDB, [DOC]),  # never written: CDC copy, wave 3
        ("db.d", AURORA, []),  # no other reader
    )
    qas = [
        _qa("r1", AURORA, ["db.a"]),
        _qa("w1", AURORA, ["db.b"]),
        _qa("r2", DDB, ["db.b"]),
        _qa("r3", DOC, ["db.c"]),
    ]
    risks = _build(
        migration_waves=[WAVE_1, wave_2, wave_3],
        query_assignments=qas,
        source_queries=[_q(q["query_id"], "SELECT", []) for q in qas],
        table_sources=[_source("db.b", AURORA, {DDB: ["r2"]})],
        copy_lines=lines,
    )
    sync = sorted((r for r in risks if r["rule"] == "sync.wave"), key=lambda r: r["wave"])
    assert [(r["wave"], r["affected_tables"]) for r in sync] == [
        (2, ["db.a", "db.b"]),
        (3, ["db.c"]),
    ]
    assert sync[0]["query_ids"] == ["r1", "r2"]
    assert sync[0]["description"] == (
        "[dynamodb] Wave 2: 2 queries read 2 tables on an engine that does not own them. "
        "1 of them reads a copy of 1 table that CDC keeps current from Aurora MySQL across "
        "1 engine pair, so a read there can miss a recent write. The other table is written "
        "by no captured query; CDC keeps its copy current too, and the copy changes only "
        "when something outside the captured workload writes the table. Across the plan, 3 "
        "tables are read on an engine that does not own them; this wave's gate brings in 2."
    )
    assert sync[1]["description"].endswith(
        "Across the plan, 3 tables are read on an engine that does not own them; this "
        "wave's gate brings in 1."
    )


def test_a_wave_whose_copied_tables_all_resolve_to_nothing_raises_no_sync_risk() -> None:
    """A line whose table is not a collected one (it normalises away) leaves its wave
    with nothing to say: no risk, never an empty one (the e2e customer-pick run)."""
    risks = _build(
        migration_waves=WAVES,
        query_assignments=[_qa("r1", AURORA, ["db.ghost"])],
        source_queries=[_q("r1", "SELECT", [])],
        table_sources=[],
        copy_lines=_lines(("db.ghost", DDB, [AURORA])),
        normalise=lambda tables: {t for t in tables if t != "db.ghost"},
    )
    assert "sync.wave" not in _rules(risks)


def test_an_older_assignment_reads_the_waves_kept_tables() -> None:
    """No ``table_sources`` (written before write groups): the wave's kept tables
    are CDC copies, and the ones no captured query writes are LOW on their own."""
    owners = [*KEPT, {"table": "db.a", "owner": AURORA, "sync": "CDC"}]
    wave = _wave_3(owners, ["db.a", "db.c"])
    written = _build(
        migration_waves=[WAVE_1, WAVE_2, wave],
        query_assignments=[_qa("w1", AURORA, ["db.a"]), _qa("r1", DDB, ["db.a", "db.c"])],
        source_queries=[_q("w1", "UPDATE", ["db.a"]), _q("r1", "SELECT", ["db.a", "db.c"])],
    )
    risk = _one(written, "sync.wave")
    assert risk["severity"] == "MEDIUM"
    assert "1 table the wave uses stays owned outside it" in risk["description"]
    assert (
        "1 more table is read on an engine that does not own it and written by no captured "
        "query" in risk["description"]
    )
    read_only = _build(
        migration_waves=[WAVE_1, WAVE_2, wave],
        query_assignments=[_qa("r1", DDB, ["db.a", "db.c"])],
        source_queries=[_q("r1", "SELECT", ["db.a", "db.c"])],
    )
    low = _one(read_only, "sync.wave")
    assert low["severity"] == "LOW"
    assert "written by no captured query; CDC keeps their copies current," in low["description"]


def test_wave_1_and_the_cache_wave_raise_no_sync_risk() -> None:
    cache_wave = {**WAVE_2, "table_owners": KEPT, "tables": ["db.c"], "table_count": 1}
    risks = _build(
        migration_waves=[{**WAVE_1, "table_owners": KEPT}, cache_wave],
        query_assignments=[_qa("w1", AURORA, ["db.c"])],
        source_queries=[_q("w1", "UPDATE", ["db.c"])],
    )
    assert risks == []


def test_a_wave_with_no_number_is_left_out() -> None:
    """``Risk.wave`` is at least 1: a wave without a number names no gate."""
    unnumbered = {**_wave_3(KEPT, ["db.c"]), "wave": None}
    risks = _build(
        migration_waves=[WAVE_1, WAVE_2, unnumbered],
        query_assignments=[_qa("r1", DDB, ["db.c"])],
        source_queries=[_q("r1", "SELECT", ["db.c"])],
        query_traces={"close_calls": [_close("r1", DDB, AURORA, 1.0)]},
    )
    assert "sync.wave" not in _rules(risks)
    assert all(r["wave"] is None or r["wave"] >= 1 for r in risks)


# ---------------------------------------------------------------------------
# Engine choices
# ---------------------------------------------------------------------------


def _close(qid: str, engine: str, alternative: str, gap: float, settled: bool = False):
    return {
        "query_id": qid,
        "engine": engine,
        "alternative": alternative,
        "gap": gap,
        "basis": "query",
        "settled_tie": settled,
    }


def test_close_calls_are_one_risk_per_wave_medium_when_a_query_moves() -> None:
    risks = _build(
        migration_waves=WAVES,
        query_assignments=[_qa("q1", DDB, ["db.a"]), _qa("q2", AURORA, ["db.b"])],
        query_traces={
            "close_calls": [
                _close("q1", DDB, AURORA, 2.0),
                _close("q2", AURORA, DDB, 1.0),
                _close("q3", AURORA, DDB, 0.0, settled=True),
            ]
        },
    )
    risk = _one(risks, "routing.close_calls")
    assert risk["severity"] == "MEDIUM"
    assert risk["wave"] == 3
    assert risk["query_ids"] == ["q1", "q2", "q3"]
    assert risk["affected_tables"] == ["db.a", "db.b"]
    # #1410: close calls and settled ties are counted apart, as the Close calls
    # section counts them (2 close calls, plus 1 tie).
    assert risk["description"] == (
        f"[dynamodb] Wave 3: 2 queries were decided by less than {CLOSE_CALL_MARGIN:g} points, "
        "and 1 more was an exact tie a routing rule settled: Aurora MySQL keeps 1 close call "
        "and 1 tie over DynamoDB; DynamoDB takes 1 close call over Aurora MySQL. A small "
        "change in the scores moves them."
    )


def test_the_close_call_risk_states_the_close_call_facts() -> None:
    """ADR-032: the risk's figures are the ones facts.close_calls states (the Close
    calls section), the close calls and the settled ties counted apart."""
    traces = {
        "close_calls": [
            _close("q1", DDB, AURORA, 2.0),
            _close("q2", AURORA, DDB, 1.0),
            _close("q3", AURORA, DDB, 3.0),
            _close("q4", AURORA, DDB, 0.0, settled=True),
        ]
    }
    risk = _one(_build(migration_waves=WAVES, query_traces=traces), "routing.close_calls")
    facts = close_call_facts({"query_traces": traces})
    assert facts is not None
    text = risk["description"]
    assert f"{facts['close_call_query_count']} queries were decided by less than" in text
    assert f"and {facts['settled_tie_count']} more was an exact tie" in text
    for pair in facts["engine_pairs"]:
        won = [f"{pair['pair_query_count']} close call"]
        if pair["exact_tie_count"]:
            won.append(f"{pair['exact_tie_count']} tie")
        verb = "keeps" if pair["engine"] == AURORA else "takes"
        name = "Aurora MySQL" if pair["engine"] == AURORA else "DynamoDB"
        assert f"{name} {verb} {won[0]}" in text


def test_close_calls_with_only_ties_or_only_gaps_name_one_count() -> None:
    ties = _build(
        migration_waves=WAVES,
        query_traces={
            "close_calls": [
                _close("q1", AURORA, DDB, 0.0, settled=True),
                _close("q2", AURORA, DDB, 0.0, settled=True),
            ]
        },
    )
    assert _one(ties, "routing.close_calls")["description"] == (
        "[dynamodb] Wave 3: 2 queries were exact ties a routing rule settled: Aurora MySQL "
        "keeps 2 ties over DynamoDB. A small change in the scores moves them."
    )
    gaps = _build(
        migration_waves=WAVES,
        query_traces={
            "close_calls": [_close("q1", DDB, AURORA, 2.0), _close("q2", DDB, AURORA, 3.0)]
        },
    )
    assert _one(gaps, "routing.close_calls")["description"] == (
        f"[dynamodb] Wave 3: 2 queries were decided by less than {CLOSE_CALL_MARGIN:g} points: "
        "DynamoDB takes 2 close calls over Aurora MySQL. A small change in the scores moves them."
    )
    one_tie = _build(
        migration_waves=WAVES,
        query_traces={
            "close_calls": [_close("q1", DDB, AURORA, 2.0), _close("q2", DDB, AURORA, 0.0, True)]
        },
    )
    assert "1 query was decided by less than" in one_tie[0]["description"]
    assert "and 1 more was an exact tie" in one_tie[0]["description"]


def test_close_calls_that_all_stay_on_the_source_compatible_engine_are_low() -> None:
    risks = _build(
        migration_waves=WAVES,
        query_traces={"close_calls": [_close("q1", AURORA, DDB, 1.0)]},
    )
    risk = _one(risks, "routing.close_calls")
    assert risk["severity"] == "LOW"
    # The choice matters when DynamoDB's wave would move it.
    assert risk["wave"] == 3
    assert "1 query was decided" in risk["description"]
    assert "Confirm the engine for this query" in risk["mitigation"]


def test_no_close_call_risk_without_close_calls() -> None:
    assert _build(migration_waves=WAVES, query_traces={"close_calls": []}) == []
    assert _build(migration_waves=WAVES, query_traces=None) == []


def test_an_open_tie_is_a_pending_choice_medium() -> None:
    risks = _build(
        migration_waves=WAVES,
        tied_queries=[
            {"query_id": "t1", "assigned_engine": DDB, "tied_engines": [DOC, DDB]},
            {"query_id": "t2", "assigned_engine": DDB, "tied_engines": [DDB, DOC]},
        ],
    )
    risk = _one(risks, "routing.tie_open")
    assert risk["severity"] == "MEDIUM"
    assert risk["query_ids"] == ["t1", "t2"]
    assert "2 queries score exactly the same on DocumentDB and DynamoDB" in risk["description"]
    assert "Choose DocumentDB or DynamoDB for these queries" in risk["mitigation"]


def test_one_tied_query_reads_in_the_singular() -> None:
    risks = _build(
        migration_waves=WAVES,
        tied_queries=[{"query_id": "t1", "assigned_engine": DDB, "tied_engines": [DOC, DDB]}],
    )
    assert (
        "for this query in the assignment review" in _one(risks, "routing.tie_open")["mitigation"]
    )


def test_no_tie_risk_without_open_ties() -> None:
    assert _build(migration_waves=WAVES, tied_queries=[]) == []
    assert _build(migration_waves=WAVES, tied_queries=[{"query_id": "x", "tied_engines": []}]) == []


def test_a_query_no_engine_fits_is_high() -> None:
    risks = _build(
        migration_waves=WAVES,
        query_traces={"unservable": [{"query_id": "u1", "engine": AURORA, "kind": "fallback"}]},
    )
    risk = _one(risks, "routing.unservable")
    assert risk["severity"] == "HIGH"
    assert risk["query_ids"] == ["u1"]
    assert risk["description"].startswith("[aurora_mysql] 1 query fits no analyzed engine")


def test_no_unservable_risk_without_unservable_queries() -> None:
    assert _build(migration_waves=WAVES, query_traces={"unservable": []}) == []


# ---------------------------------------------------------------------------
# The cache layer
# ---------------------------------------------------------------------------


def test_dropped_cache_reads_are_medium() -> None:
    risks = _build(
        migration_waves=WAVES,
        query_assignments=[_qa("c1", AURORA, ["db.a"])],
        source_queries=[_q("c1", "SELECT", ["db.a"])],
        cache_overlay={"engine": CACHE, "dropped_query_ids": ["c1"]},
    )
    risk = _one(risks, "cache.dropped")
    assert risk["severity"] == "MEDIUM"
    assert risk["wave"] == 2
    assert risk["affected_tables"] == ["db.a"]
    assert "go to Aurora MySQL uncached" in risk["description"].replace("goes", "go")


def test_no_dropped_cache_risk_when_nothing_was_dropped() -> None:
    assert _build(migration_waves=WAVES, cache_overlay={"engine": CACHE}) == []


UNSUPPORTED: dict[str, Any] = {
    "source_query_ids": ["c2"],
    "reason": "A range read over a sorted set the design does not keep.",
    "workaround": "Serve the range from the owner",
}


def test_a_cache_layer_unsupported_pattern_is_medium() -> None:
    risks = _build(
        migration_waves=WAVES,
        query_assignments=[_qa("c2", AURORA, ["db.b"])],
        source_queries=[_q("c2", "SELECT", ["db.b"])],
        schema_designs={CACHE: {"unsupported_patterns": [UNSUPPORTED]}},
        cache_only_engines={CACHE},
    )
    risk = _one(risks, "cache.unsupported")
    assert risk["severity"] == "MEDIUM"
    assert risk["query_ids"] == ["c2"]
    assert risk["affected_tables"] == ["db.b"]
    assert risk["description"] == (
        "[elasticache] The cache design marks 1 pattern unsupported; the engineering report "
        "lists each one with its workaround under Target schemas by engine."
    )
    assert risk["details"] == [
        "unsupported pattern: “A range read over a sorted set the design does not keep”. "
        "Workaround: “Serve the range from the owner”"
    ]
    assert risk["mitigation"].startswith("Serve this pattern from its owner engine")


def test_an_engine_that_owns_queries_is_left_to_the_per_engine_loop() -> None:
    """Its unsupported patterns are already risks (build_risk_assessment)."""
    risks = _build(
        migration_waves=WAVES,
        schema_designs={CACHE: {"unsupported_patterns": [UNSUPPORTED]}},
        cache_only_engines=set(),
    )
    assert risks == []


# ---------------------------------------------------------------------------
# Schema designs
# ---------------------------------------------------------------------------


CROSS_WAVE_1 = {**WAVE_1, "homogeneity": "cross_engine", "moves_from": ["sqlserver"]}


# Two realistic notes for one trigger: a designer can say either.
NOTE_MOVES_LOGIC = (
    "The trigger writes an audit row on every insert. Move that write into the "
    "application's order service before cutover, and drop the trigger."
)
NOTE_NO_CHANGE = (
    "Carry the trigger function over with the schema and verify it after cutover; no "
    "application change is needed."
)


def _trigger_risk(recommendation: str) -> dict[str, Any]:
    risks = _build(
        migration_waves=WAVES,
        schema_designs={
            AURORA: {
                "app_layer_notes": [
                    {
                        "feature": "trigger",
                        "source_object": "t_after_insert",
                        "recommendation": recommendation,
                    }
                ]
            }
        },
        trigger_tables={"t_after_insert": "db.a"},
    )
    return _one(risks, "design.app_layer")


@pytest.mark.parametrize("recommendation", [NOTE_MOVES_LOGIC, NOTE_NO_CHANGE])
def test_a_trigger_on_the_source_compatible_engine_defers_to_the_design_note(
    recommendation: str,
) -> None:
    """The discourse judge read RISK-009 ("needs application code") against a note that
    said no application change; the re-review on #1644 read the next wording ("the
    application does not change") against a note that moves the logic. On wave 1's
    engine for a homogeneous source the risk says the trigger carries over, that this
    rests on the engine family alone, and leaves the application work to the note:
    LOW, compatible with either note."""
    risk = _trigger_risk(recommendation)
    assert risk["severity"] == "LOW"
    assert risk["affected_tables"] == ["db.a"] and risk["wave"] == 1
    assert risk["description"] == (
        "[aurora_mysql] 1 source object carries over to Aurora MySQL with the schema "
        "(t_after_insert): 1 trigger. This rests on Aurora MySQL being the source's engine "
        "family; the collector reports no feature compatibility, so the schema design's "
        "note for each says what application work it needs."
    )
    assert risk["mitigation"] == (
        "Test each one on Aurora MySQL against the source's behaviour and do the application "
        "work the schema design's note for it names. See the Wave 1 gate in the roadmap."
    )
    text = f"{risk['description']} {risk['mitigation']}"
    for claim in ("does not change", "no application change", "needs application code"):
        assert claim not in text, claim


def test_a_feature_the_engine_family_does_not_carry_still_needs_application_code() -> None:
    """An extension (or any feature outside triggers and routines) keeps the application
    code wording, and with a trigger on the same engine both are stated, MEDIUM."""
    risks = _build(
        migration_waves=WAVES,
        schema_designs={
            AURORA: {
                "app_layer_notes": [
                    {
                        "feature": "trigger",
                        "source_object": "t_after_insert",
                        "recommendation": NOTE_NO_CHANGE,
                    },
                    {"feature": "extension", "source_object": "pg_x", "recommendation": "y"},
                ]
            }
        },
        trigger_tables={"t_after_insert": "db.a"},
    )
    risk = _one(risks, "design.app_layer")
    assert risk["severity"] == "MEDIUM"
    assert risk["description"] == (
        "[aurora_mysql] 1 source object needs application code on Aurora MySQL: 1 extension. "
        "The schema carries it over without the database logic. 1 source object carries "
        "over to Aurora MySQL with the schema (t_after_insert): 1 trigger. This rests on "
        "Aurora MySQL being the source's engine family; the collector reports no feature "
        "compatibility, so the schema design's note for each says what application work "
        "it needs."
    )
    assert risk["mitigation"] == (
        "Move the logic of the extension into the application, and test the trigger on "
        "Aurora MySQL against the source's behaviour and do the application work its note "
        "names, as the schema design's note for each says. See the Wave 1 gate in the roadmap."
    )


@pytest.mark.passes_on_main  # guards main's behaviour the change keeps
def test_an_app_layer_note_is_medium_and_names_its_object_and_table() -> None:
    """A cross-engine wave 1 converts the source's logic: a trigger there is application
    code, MEDIUM, as before."""
    risks = _build(
        migration_waves=[CROSS_WAVE_1, WAVE_2],
        schema_designs={
            AURORA: {
                "app_layer_notes": [
                    {"feature": "trigger", "source_object": "t_after_insert", "recommendation": "x"}
                ]
            }
        },
        trigger_tables={"t_after_insert": "db.a"},
    )
    risk = _one(risks, "design.app_layer")
    assert risk["severity"] == "MEDIUM"
    assert risk["risk_type"] == "OPERATIONAL_RISK"
    assert risk["affected_tables"] == ["db.a"]
    assert risk["wave"] == 1
    assert risk["description"] == (
        "[aurora_mysql] 1 source object needs application code on Aurora MySQL "
        "(t_after_insert): 1 trigger. The schema carries it over without the database logic."
    )


def test_no_app_layer_risk_without_notes() -> None:
    assert _build(migration_waves=WAVES, schema_designs={AURORA: {"app_layer_notes": []}}) == []


def _hot(pct: float, at_risk: bool = True, table: str = "Orders") -> dict[str, Any]:
    """A write entry at ``pct`` of one key value's 1,000-unit limit."""
    return {
        "table_name": table,
        "operation": "write",
        "rcu_or_wcu_per_second": pct * 10,
        "utilization_pct": min(pct, 100.0),
        "at_risk": at_risk,
        "contributing_patterns": ["h1"],
        "mitigation": "Shard the key",
    }


DESIGN_TABLES = [{"table_name": "Orders", "source_tables": ["db.b"]}]

#: The collected source table: 50,000 orders, keyed by a unique id; status has 4 values.
ORDERS_SOURCE = [
    {
        "table_id": "db.b",
        "table_name": "b",
        "row_count": 50_000,
        "primary_key": ["id"],
        "columns": [{"column_name": "id"}, {"column_name": "status", "cardinality": 4}],
    }
]


def _keyed(pk_column: str | None, constant: bool = False) -> list[dict[str, Any]]:
    """``DESIGN_TABLES`` with a partition key on ``pk_column`` (or a constant)."""
    attr: dict[str, Any] = {"name": "PK", "type": "S", "source_table": "db.b"}
    if constant:
        attr["calculation"] = {"type": "constant", "value": "ALL"}
    else:
        attr["source_column"] = pk_column
    return [
        {
            **DESIGN_TABLES[0],
            "partition_key": {"attribute_name": "PK", "attribute_type": "S"},
            "attributes": [attr],
        }
    ]


def _hot_risk(pct: float, tables: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    from src.shared.partition_load import hot_partition_rows

    designs = {DDB: {"hot_partition_analysis": [_hot(pct)], "table_definitions": tables}}
    rows = hot_partition_rows(designs, ORDERS_SOURCE)
    return _one(
        _build(migration_waves=WAVES, schema_designs=designs, hot_partitions=rows, **kw),
        "design.hot_partition",
    )


def test_a_table_total_over_the_limit_spread_over_many_keys_is_low() -> None:
    """#1989: 303% of one key value's limit as a table total, over 50,000 unique keys:
    the total never sets the severity, and its percentage is not capped."""
    risk = _hot_risk(303.0, _keyed("id"))
    assert risk["severity"] == "LOW"
    assert risk["affected_tables"] == ["db.b"]
    assert risk["query_ids"] == ["h1"]
    assert risk["wave"] == 3
    # The maintainer's decision on #2001: the per-key figure first, the total second.
    assert risk["description"] == (
        "[dynamodb] The DynamoDB design's busiest estimated partition key value (writes) is at "
        "0.0061% of its limit at the collected traffic (spread evenly over 50,000 distinct key values; skew "
        "across values not measured), and no estimated key value is above it. 1 design table "
        "has a table or index total above 80% of one key value's limit, an upper bound "
        "reached only if every request used the same key value (the highest at 303%)."
    )
    assert "Per-key load not measured" not in risk["description"]
    assert risk["details"] == [
        "Orders writes: 3,030 write units/s in total, 303% of one key value's 1,000 limit (an "
        "upper bound); spread evenly over 50,000 distinct key values; skew across values not "
        "measured: about 0.061 write units/s on the busiest key value, 0.0061% of its limit."
    ]
    assert "Watch the busiest key values" in risk["mitigation"]


@pytest.mark.parametrize("lead", ["table_total", "per_key"])
def test_the_low_risk_leads_with_the_figure_the_switch_names(monkeypatch, lead: str) -> None:
    """The maintainer decides which figure the LOW description states first (#2001)."""
    monkeypatch.setattr(migration_risks, "LOW_RISK_LEADS_WITH", lead)
    text = _hot_risk(303.0, _keyed("id"))["description"]
    total, per_key = text.index("the highest at 303%"), text.index("0.0061%")
    assert (total < per_key) is (lead == "table_total")
    assert migration_risks.__dict__["LOW_RISK_LEADS_WITH"] == lead


def test_a_modulo_key_over_the_limit_is_high() -> None:
    """A write shard of 4 values (``id % 4``) at 3,000 write units/s: 750 per value, 75%;
    at 6,000, 150%: HIGH, never spread over the source column's 50,000 ids."""
    tables = _keyed("id")
    tables[0]["attributes"][0]["transformation"] = {"type": "number-format", "format": "id % 4"}
    risk = _hot_risk(600.0, tables)
    assert risk["severity"] == "HIGH"
    assert "at most 4 values (a modulo key)" in risk["description"]


def test_a_key_with_no_distinct_values_collected_says_per_key_load_not_measured() -> None:
    risk = _hot_risk(150.0, _keyed("customer_id"))
    assert risk["severity"] == "LOW"
    assert "Per-key load not measured: the collection has no distinct-value count" in (
        risk["description"]
    )
    assert "No estimated key value" not in risk["description"]
    assert risk["details"][0].endswith("; per-key load not measured.")
    assert "check how many distinct values" in risk["mitigation"]


def test_a_constant_key_over_the_limit_is_high() -> None:
    risk = _hot_risk(120.0, _keyed(None, constant=True))
    assert risk["severity"] == "HIGH"
    assert risk["description"] == (
        "[dynamodb] 1 design table has a partition key value whose estimated load is above "
        "its throughput limit at the collected traffic (the highest at 120% of the limit, every "
        "request uses the same key value)."
    )
    assert "Spread the load on these key values" in risk["mitigation"]


@pytest.mark.parametrize(
    ("pct", "tables"),
    [
        (303.0, _keyed("id")),
        (150.0, _keyed("customer_id")),
        (120.0, _keyed(None, constant=True)),
        (600.0, _keyed("status")),
    ],
)
def test_the_hot_partition_text_uses_no_internal_rate_wording(
    pct: float, tables: list[dict[str, Any]]
) -> None:
    """#2104: the description and the mitigation say "the collected traffic", never the
    model's own name for it ("design rate")."""
    risk = _hot_risk(pct, tables)
    for text in (risk["description"], risk["mitigation"], *risk["details"]):
        assert "design rate" not in text.lower() and "design-rate" not in text.lower(), text


def test_a_few_distinct_values_over_the_limit_are_high() -> None:
    """4 status values share 6,000 write units/s: 1,500 per value, 150% of the limit."""
    risk = _hot_risk(600.0, _keyed("status"))
    assert risk["severity"] == "HIGH"
    assert (
        "(the highest at 150% of the limit, spread evenly over 4 distinct key values; skew "
        "across values not measured)"
    ) in risk["description"]


def test_a_single_key_under_the_limit_is_low() -> None:
    """Every request on one key value at 90% of its limit: watched, not HIGH."""
    risk = _hot_risk(90.0, _keyed(None, constant=True))
    assert risk["severity"] == "LOW"
    assert "busiest estimated partition key value (writes) is at 90% of its limit" in (
        risk["description"]
    )


def test_without_rows_the_design_alone_is_read_and_keys_are_not_measured() -> None:
    designs = {DDB: {"hot_partition_analysis": [_hot(300.0)], "table_definitions": _keyed("id")}}
    risk = _one(_build(migration_waves=WAVES, schema_designs=designs), "design.hot_partition")
    assert risk["severity"] == "LOW"
    assert "Per-key load not measured" in risk["description"]


def test_a_partition_not_at_risk_raises_nothing() -> None:
    designs = {DDB: {"hot_partition_analysis": [_hot(60.0, at_risk=False)]}}
    assert _build(migration_waves=WAVES, schema_designs=designs) == []


@pytest.mark.passes_on_main  # guards main's behaviour the change keeps
def test_a_model_written_object_name_stays_out_of_the_text() -> None:
    """Only a collected trigger is named: the executive report strips the
    collected names, never a name the model wrote."""
    risks = _build(
        migration_waves=[CROSS_WAVE_1, WAVE_2],
        schema_designs={
            AURORA: {"app_layer_notes": [{"feature": "trigger", "source_object": "made_up"}]}
        },
        trigger_tables={},
    )
    risk = _one(risks, "design.app_layer")
    assert "made_up" not in risk["description"]
    assert risk["description"].startswith(
        "[aurora_mysql] 1 source object needs application code on Aurora MySQL: 1 trigger."
    )


# ---------------------------------------------------------------------------
# Design trade-offs: one review risk per engine, never a severity from the words
# ---------------------------------------------------------------------------

# The review's examples: each says the opposite of what a keyword match reads.
REVIEW_EXAMPLES = [
    "Order lines are split across two item collections by order id",
    "Wrapped in one TransactWriteItems call, so the write stays atomic across separate writes",
    "Strongly consistent reads, so no stale data is returned",
    "The partition key preserves uniqueness of the email address",
    "Keeps the source auto-increment ids unchanged",
]


@pytest.mark.parametrize("text", REVIEW_EXAMPLES)
def test_trade_off_words_never_raise_a_specific_or_high_risk(text: str) -> None:
    risks = _build(
        migration_waves=WAVES,
        trade_offs=[{"description": text, "engine": DDB, "query_ids": ["d1"]}],
    )
    assert _rules(risks) == ["design.trade_offs"]
    assert risks[0]["severity"] == "MEDIUM"
    assert risks[0]["details"] == [text.rstrip(".")]
    assert text not in risks[0]["description"]


def test_an_engines_trade_offs_are_one_review_risk_listing_them() -> None:
    risks = _build(
        migration_waves=WAVES,
        trade_offs=[
            {
                "description": "GSI reads are eventually consistent.",
                "engine": DDB,
                "query_ids": ["1"],
            },
            {"description": "Single table per entity", "engine": DDB, "source_tables": ["db.c"]},
            {"description": "GSI reads are eventually consistent.", "engine": DDB},
            {"description": "Cache-aside with a short TTL", "engine": CACHE},
        ],
    )
    assert _rules(risks) == ["design.trade_offs", "design.trade_offs"]
    ddb = next(r for r in risks if r["description"].startswith("[dynamodb]"))
    assert ddb["description"] == (
        "[dynamodb] The DynamoDB schema design records 2 trade-offs to review, listed under "
        "Migration trade-offs in the engineering report."
    )
    assert ddb["details"] == ["GSI reads are eventually consistent", "Single table per entity"]
    assert ddb["affected_tables"] == ["db.c"]
    assert ddb["query_ids"] == ["1"]
    assert ddb["wave"] == 3
    cache = next(r for r in risks if r["description"].startswith("[elasticache]"))
    assert cache["wave"] == 2 and "1 trade-off to review" in cache["description"]


def test_reality_check_entries_and_empty_titles_raise_no_trade_off_risk() -> None:
    routed = {"description": "Recommended pattern: CQRS.", "engine": "reality-check"}
    empty = {"description": "  ", "engine": DDB}
    assert _build(migration_waves=WAVES, trade_offs=[routed, empty]) == []


def test_a_long_trade_off_text_is_kept_whole_in_the_details() -> None:
    """No clipped quote: the text says the count, the details carry each text in full."""
    title = "word " * 40
    risks = _build(migration_waves=WAVES, trade_offs=[{"description": title, "engine": DDB}])
    assert risks[0]["details"] == [title.strip()]
    assert "…" not in risks[0]["description"] and "word" not in risks[0]["description"]


# ---------------------------------------------------------------------------
# design.redesign (#1231)
# ---------------------------------------------------------------------------


def _redesign(qid: str, engine: str, lifted=(), keys=("c.region",), cardinality="unknown"):
    return {
        "query_id": qid,
        "engine": engine,
        "assumed_keys": [
            {"column": k, "via": "equality", "cardinality": cardinality} for k in keys
        ],
        "class_as_written": "ad_hoc_filter",
        "class_after_redesign": "key_scoped",
        "lifted_anti_patterns": list(lifted),
        "evidence": [f"a key on {k} anchors the rows it reads" for k in keys] if lifted else [],
    }


class TestRedesignRisk:
    """One MEDIUM risk per engine for the queries it serves that routing scored after
    redesign: the plan holds only if the design adds the keys routing assumed."""

    def _risks(self, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return _build(
            migration_waves=[WAVE_1, WAVE_2, _wave_3([], ["db.c"])],
            query_assignments=[
                _qa("r1", DDB, ["db.c"]),
                _qa("r2", DDB, ["db.c"]),
                _qa("a1", AURORA, ["db.a"]),
            ],
            source_queries=[
                _q("r1", "SELECT", ["db.c"]),
                _q("r2", "SELECT", ["db.c"]),
                _q("a1", "SELECT", ["db.a"]),
            ],
            redesign_requirements=findings,
        )

    def test_the_engine_serving_the_queries_gets_one_risk_naming_the_assumed_keys(self) -> None:
        risks = self._risks(
            [
                _redesign("r1", DDB, lifted=["frequent-full-scan"]),
                _redesign("r2", DDB, keys=("c.token",), cardinality=12_000),
            ]
        )
        risk = _one(risks, "design.redesign")
        assert risk["severity"] == "MEDIUM" and risk["wave"] == 3
        assert risk["query_ids"] == ["r1", "r2"] and risk["affected_tables"] == ["db.c"]
        assert risk["description"].startswith(
            "[dynamodb] Routing assumes a redesign for 2 queries on DynamoDB"
        )
        assert "2 keys the source does not have" in risk["description"]
        assert "removes the frequent-full-scan finding" in risk["description"]
        assert "1 key has no cardinality statistics" in risk["description"]
        assert "Wave 3 gate" in risk["mitigation"] and "hot partitions" in risk["mitigation"]
        assert any("c.region" in d for d in risk["details"])

    def test_a_lifted_finding_with_no_new_key_says_what_the_design_removes(self) -> None:
        reference = {**_redesign("r1", DDB, lifted=["frequent-full-scan"], keys=())}
        reference["class_after_redesign"] = None
        reference["evidence"] = ["a whole read of a small reference table"]
        risk = _one(self._risks([reference]), "design.redesign")
        assert "keys the source does not have" not in risk["description"]
        assert risk["description"].startswith(
            "[dynamodb] Routing did not penalise DynamoDB for the frequent-full-scan finding "
            "the source shows on 1 query"
        )
        assert "as each one's evidence says" in risk["mitigation"]
        # #1410: the detail is the evidence as a sentence, with no "no new key;" label.
        assert risk["details"] == ["A whole read of a small reference table."]

    def test_a_redesign_detail_reads_as_sentences(self) -> None:
        """Classes by their catalog label, never their id; evidence that starts with an
        identifier is printed as written; one final full stop."""
        risk = _one(
            self._risks([_redesign("r1", DDB, lifted=["frequent-full-scan"])]), "design.redesign"
        )
        assert risk["details"] == [
            "A key on c.region: read as key-scoped 1:N read instead of ad hoc filter. "
            "A key on c.region anchors the rows it reads."
        ]
        assert "key_scoped" not in risk["details"][0] and "ad_hoc" not in risk["details"][0]
        ident = {
            **_redesign("r2", DDB, keys=()),
            "class_after_redesign": None,
            "evidence": ["wp_posts is read whole by its key"],
        }
        assert _one(self._risks([ident]), "design.redesign")["details"] == [
            "wp_posts is read whole by its key."
        ]
        bare = {**_redesign("r2", DDB, keys=()), "class_after_redesign": None, "evidence": []}
        assert not _one(self._risks([bare]), "design.redesign").get("details")

    def test_keys_that_change_the_read_the_same_way_are_one_detail(self) -> None:
        """The discourse judge counted one line eight times in a redesign risk: one per
        key, each "read as key-scoped 1:N read instead of ad hoc filter". Keys with no
        evidence of their own that change a read the same way are one line; a query with
        evidence keeps its own."""
        qids = ["r1", "r2", "r3"]
        risks = _build(
            migration_waves=[WAVE_1, WAVE_2, _wave_3([], ["db.c"])],
            query_assignments=[_qa(q, DDB, ["db.c"]) for q in qids],
            source_queries=[_q(q, "SELECT", ["db.c"]) for q in qids],
            redesign_requirements=[
                _redesign("r1", DDB, keys=("c.name",)),
                _redesign("r2", DDB, keys=("b.user_id", "c.name")),
                _redesign("r3", DDB, keys=("c.email",), lifted=["frequent-full-scan"]),
            ],
        )
        risk = _one(risks, "design.redesign")
        assert risk["details"] == [
            "A key on c.email: read as key-scoped 1:N read instead of ad hoc filter. "
            "A key on c.email anchors the rows it reads.",
            "Keys on b.user_id and c.name: each read as key-scoped 1:N read instead of "
            "ad hoc filter.",
        ]

    @pytest.mark.passes_on_main
    def test_one_key_with_no_evidence_keeps_its_own_line(self) -> None:
        risk = _one(self._risks([_redesign("r1", DDB, keys=("c.name",))]), "design.redesign")
        assert risk["details"] == [
            "A key on c.name: read as key-scoped 1:N read instead of ad hoc filter."
        ]

    def test_a_requirement_the_engines_plan_does_not_rely_on_raises_no_gate(self) -> None:
        index_only = {**_redesign("r1", DDB), "routing_depends": False}
        assert "design.redesign" not in _rules(self._risks([index_only]))
        risk = _one(self._risks([index_only, _redesign("r2", DDB)]), "design.redesign")
        assert risk["query_ids"] == ["r2"]

    def test_a_finding_against_another_engine_than_the_one_serving_the_query_raises_none(
        self,
    ) -> None:
        assert "design.redesign" not in _rules(self._risks([_redesign("a1", DDB)]))
        assert "design.redesign" not in _rules(self._risks([_redesign("r1", DOC)]))

    def test_no_finding_raises_none(self) -> None:
        assert "design.redesign" not in _rules(self._risks([]))
        assert "design.redesign" not in _rules(_build())


# ---------------------------------------------------------------------------
# design.carried_writes (#1362)
# ---------------------------------------------------------------------------


def _carried(qid: str, table: str, engine: str, score: float, intent: str, name: str) -> dict:
    return {
        "query_id": qid,
        "table_id": table,
        "engine": engine,
        "score": score,
        "floor": 50.0,
        "group_size": 4,
        "statement": "DELETE" if intent == "retention-delete" else "UPDATE",
        "intent": intent,
        "intent_name": name,
        "intent_summary": "what it is for",
        "approach": f"the {name.lower()} approach.",
        "docs": "a guide",
    }


class TestCarriedWriteRisk:
    """One MEDIUM risk per engine for the write-group members it serves poorly: the
    description counts them by intent, each one's statement, intent and approach is a
    detail."""

    def _risks(self, carried: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return _build(
            migration_waves=[WAVE_1, WAVE_2, _wave_3([], ["db.c", "db.d"])],
            query_assignments=[
                _qa("p1", DDB, ["db.c"]),
                _qa("p2", DDB, ["db.c"]),
                _qa("s1", DDB, ["db.d", "db.a"]),
                _qa("a1", AURORA, ["db.a"]),
            ],
            source_queries=[
                _q("p1", "DELETE", ["db.c"]),
                _q("p2", "UPDATE", ["db.c"]),
                _q("s1", "UPDATE", ["db.d", "db.a"]),
                _q("a1", "SELECT", ["db.a"]),
            ],
            carried_writes=carried,
        )

    def test_one_risk_per_engine_with_each_statements_intent_and_approach(self) -> None:
        risk = _one(
            self._risks(
                [
                    _carried("p1", "db.c", DDB, 20, "retention-delete", "Retention delete"),
                    _carried(
                        "p2", "db.c", DDB, 14, "consistency-repair", "Consistency repair sweep"
                    ),
                    _carried(
                        "s1", "db.d", DDB, 11, "consistency-repair", "Consistency repair sweep"
                    ),
                ]
            ),
            "design.carried_writes",
        )
        assert risk["severity"] == "MEDIUM" and risk["wave"] == 3
        assert risk["query_ids"] == ["p1", "p2", "s1"]
        assert risk["affected_tables"] == ["db.c", "db.d"]
        assert risk["description"] == (
            "[dynamodb] DynamoDB serves 3 statements on 2 tables poorly (scores 11 to 20, "
            "below 50): consistency repair sweep (2) and retention delete (1). A table has one "
            "writer, so each moves with the other statements that write its table."
        )
        assert "Wave 3 gate" in risk["mitigation"]
        assert "not as a copy of the source's set-based SQL" in risk["mitigation"]
        assert risk["details"] == [
            "DELETE of c, retention delete (score 20): the retention delete approach",
            "UPDATE of c, consistency repair sweep (score 14): the consistency repair sweep "
            "approach",
            "UPDATE of d, consistency repair sweep (score 11): the consistency repair sweep "
            "approach",
        ]

    def test_one_statement_reads_in_the_singular(self) -> None:
        one = _carried("p1", "db.c", DDB, 20, "retention-delete", "Retention delete")
        risk = _one(self._risks([one]), "design.carried_writes")
        assert "serves 1 statement on 1 table poorly (score 20, below 50)" in risk["description"]
        assert "this statement" in risk["mitigation"] and "what it is for" in risk["mitigation"]

    def test_a_statement_the_plan_places_elsewhere_raises_nothing(self) -> None:
        moved = _carried("a1", "db.a", DDB, 10, "retention-delete", "Retention delete")
        assert "design.carried_writes" not in _rules(self._risks([moved]))
        assert "design.carried_writes" not in _rules(self._risks([]))
        assert "design.carried_writes" not in _rules(_build())


# ---------------------------------------------------------------------------
# Numbering, strategies, wording
# ---------------------------------------------------------------------------


def _all_kinds() -> list[dict[str, Any]]:
    wave = _wave_3(KEPT, ["db.a", "db.c"])
    return _build(
        migration_waves=[WAVE_1, WAVE_2, wave],
        query_assignments=[
            _qa("w1", DDB, ["db.a"]),
            _qa("r1", DDB, ["db.c"]),
            _qa("a1", AURORA, ["db.a"]),
        ],
        source_queries=[
            _q("w1", "UPDATE", ["db.a"]),
            _q("r1", "SELECT", ["db.c"]),
            _q("a1", "SELECT", ["db.a"]),
        ],
        table_sources=[_source("db.a", DDB, {AURORA: ["a1"]})],
        query_traces={
            "close_calls": [_close("a1", AURORA, DDB, 1.0), _close("w1", DDB, AURORA, 3.0)],
            "unservable": [{"query_id": "a1", "engine": AURORA}],
        },
        tied_queries=[{"query_id": "t1", "assigned_engine": DDB, "tied_engines": [DDB, DOC]}],
        cache_overlay={"engine": CACHE, "dropped_query_ids": ["a1"]},
        schema_designs={
            AURORA: {"app_layer_notes": [{"feature": "stored_procedure", "source_object": "p"}]},
            DDB: {"hot_partition_analysis": [_hot(90.0)], "table_definitions": DESIGN_TABLES},
            CACHE: {"unsupported_patterns": [UNSUPPORTED]},
        },
        trade_offs=[
            {"description": t, "engine": DDB, "query_ids": ["w1"]} for t in REVIEW_EXAMPLES
        ],
        cache_only_engines={CACHE},
        trigger_tables={"p": "db.a"},
        flagged_unservable=[
            {
                "query_id": "r1",
                "engine": DDB,
                "cause": "no_kept_engine",
                "reason_category": "full_scan",
            }
        ],
        relational_gaps={
            "target_engine": AURORA,
            "gaps": [
                {
                    "feature": "TOP row limits",
                    "impact": "needs_rewrite",
                    "reason": "TOP becomes LIMIT.",
                    "tables": ["db.a"],
                    "queries": ["a1"],
                }
            ],
        },
        redesign_requirements=[_redesign("r1", DDB)],
        # #1329: a query no engine in the customer's engine scope can serve.
        scope_unservable=[
            {
                "query_id": "u1",
                "source_tables": ["db.b"],
                "rule": "fallback.no_score",
                "reason": "No engine in the customer's engine scope (DynamoDB) can serve it.",
                "closest_engine": AURORA,
                "gates": [{"engine": DDB, "gate": "capability", "gate_text": "missing"}],
            }
        ],
        carried_writes=[_carried("w1", "db.a", DDB, 20, "retention-delete", "Retention delete")],
        # #1938: a routine that cannot be carried as it is.
        routines=_routine_facts(),
        start_id=7,
    )


def _routine_facts() -> dict[str, Any] | None:
    from src.shared.routine_facts import routine_facts
    from tests.unit.shared.test_routine_facts import REWRITE, _artifact, _fail, _row

    # One routine per routine rule: one to migrate by hand, one that behaves differently,
    # one with no code collected, one carried with a header rewrite.
    return routine_facts(
        _artifact(
            _row("db.f()", "needs_attention", reasons=["pg-language"],
                 checks=[_fail("pg-language")]),
            _row("db.g()", "needs_attention", reasons=["pg-public-schema"],
                 checks=[_fail("pg-public-schema")]),
            _row("db.h()", "needs_attention", source_text="not_collected",
                 body_status="opted_out", reasons=["source_text_not_collected"]),
            _row("db.k()", "rewritten", rewrites=[REWRITE]),
            source="mysql",
            target=AURORA,
        ),
        1,
        [WAVE_1],
    )  # fmt: skip


def test_ids_continue_after_the_analysis_risks() -> None:
    risks = _all_kinds()
    assert [r["risk_id"] for r in risks] == [f"RISK-{i:03d}" for i in range(8, 8 + len(risks))]
    assert last_risk_number([{"risk_id": "RISK-007"}, {"risk_id": "RISK-003"}, {}]) == 7
    assert last_risk_number([]) == 0


def test_every_rule_is_raised_by_the_fixture_and_documented() -> None:
    risks = _all_kinds()
    assert set(_rules(risks)) == set(RULES)
    assert len(_rules(risks)) == len(RULES)
    for rule, spec in RULES.items():
        assert spec.severity in ("HIGH", "MEDIUM", "LOW"), rule
        assert f"``{rule}``" in (migration_risks.__doc__ or ""), rule


def test_every_risk_has_evidence_a_mitigation_and_a_wave() -> None:
    for r in _all_kinds():
        assert r["mitigation"], r["rule"]
        # #1938: a routine risk's evidence is the routines its details name (a routine
        # need not name a table).
        assert (
            r["affected_tables"]
            or r["query_ids"]
            # The carried routines are one risk with counts (maintainer decision on #1938).
            or (
                str(r["rule"]).startswith("routines.")
                and (r.get("details") or r["rule"] == "routines.carried")
            )
        ), r
        # #1329: a query with no engine in the scope is in no wave; it blocks cutover.
        expected = (None,) if r["rule"] == "routing.no_engine_in_scope" else (1, 2, 3)
        assert r["wave"] in expected, r


def test_the_no_engine_in_scope_step_keeps_the_choice_and_sets_no_cutover_time() -> None:
    """#2107: the risk is in no wave; its step stays, with no timing criterion."""
    [r] = [r for r in _all_kinds() if r["rule"] == "routing.no_engine_in_scope"]
    assert r["mitigation"].startswith("Decide how to serve this query: start a new assessment ")
    assert r["mitigation"].endswith(f"An assessment's scope is fixed once it starts. {CUTOVER}")
    assert "before cutover" not in r["mitigation"].casefold()


def test_the_strategies_name_each_risk_by_wave_gate() -> None:
    risks = _all_kinds()
    lines = wave_gate_strategies(risks)
    assert [line.split(",")[0] for line in lines] == [
        "Before the Wave 1 gate",
        "Before the Wave 2 gate",
        "Before the Wave 3 gate",
        # #1329: the queries with no engine in the scope, in no wave: no timing (#2107).
        f"Close RISK-021 (queries no engine in the scope can serve). {CUTOVER}",
        # #1938: the routine to-do, listed as a to-do, not a condition.
        "To do before wave 1: migrate 1 routine yourself (RISK-022).",
    ]
    joined = " ".join(lines)
    for r in risks:
        if sum(1 for x in risks if x["wave"] == r["wave"]) <= GATE_IDS_NAMED:
            assert re.search(rf"\b{r['risk_id']}\b", joined), r["risk_id"]


def test_a_wave_with_many_risks_is_counted_not_listed() -> None:
    risks = [
        {"risk_id": f"RISK-{i:03d}", "rule": "design.trade_offs", "wave": 3}
        for i in range(1, GATE_IDS_NAMED + 2)
    ]
    assert wave_gate_strategies(risks) == [
        f"Before the Wave 3 gate, close the {GATE_IDS_NAMED + 1} Wave 3 risks (design trade-offs)."
    ]
    assert "RISK-001" in wave_gate_strategies(risks[:GATE_IDS_NAMED])[0]


def test_adding_the_risks_raises_the_overall_level_and_keeps_the_existing_strategies() -> None:
    assessment: dict[str, Any] = {
        "overall_risk_level": "LOW",
        "risks": [{"risk_id": "RISK-001", "severity": "LOW", "description": "[x] y"}],
        "mitigation_strategies": ["Existing line."],
    }
    risks = _all_kinds()
    add_migration_risks(assessment, risks)
    assert assessment["overall_risk_level"] == "HIGH"
    assert assessment["risks"][0]["risk_id"] == "RISK-001"
    assert len(assessment["risks"]) == 1 + len(risks)
    assert assessment["mitigation_strategies"][0] == "Existing line."
    untouched: dict[str, Any] = {
        "overall_risk_level": "LOW",
        "risks": [],
        "mitigation_strategies": [],
    }
    add_migration_risks(untouched, [])
    assert untouched == {"overall_risk_level": "LOW", "risks": [], "mitigation_strategies": []}


def test_the_wording_is_plain() -> None:
    risks = _all_kinds()
    texts = [r["description"] for r in risks] + [r["mitigation"] for r in risks]
    texts += wave_gate_strategies(risks)
    for text in texts:
        body = re.sub(r"^\[[a-z_]+\] ", "", text)
        # Model text quoted as data (a cache pattern's reason, trade-off titles) is not ours.
        body = body.replace(UNSUPPORTED["reason"], "")
        for example in REVIEW_EXAMPLES:
            body = body.replace(example, "")
        assert not find_style_hits(body), (text, find_style_hits(body))


def test_every_pending_fact_hook_has_its_rule() -> None:
    assert PENDING_FACT_HOOKS == {}


# ---------------------------------------------------------------------------
# The Bedrock smoke's real shapes (designed wordpress, #1095)
# ---------------------------------------------------------------------------


def test_mixed_engine_ids_are_one_risk_per_engine_in_its_wave() -> None:
    """The Aurora MySQL designer wrote 4 trade-offs as ``aurora-mysql`` and 6 as
    ``aurora_mysql``: one risk, in Wave 1, filed under Aurora MySQL."""
    trade_offs = [
        {"description": f"Added composite index {i}", "engine": "aurora-mysql"} for i in range(4)
    ] + [
        {"description": f"[PE note] After cutover, run EXPLAIN on query {i}.", "engine": AURORA}
        for i in range(6)
    ]
    risks = _build(migration_waves=WAVES, trade_offs=trade_offs)
    risk = _one(risks, "design.trade_offs")
    assert risk["wave"] == 1
    assert risk["description"].startswith(
        "[aurora_mysql] The Aurora MySQL schema design records 10 trade-offs to review, "
    )
    assert len(risk["details"]) == 10
    assert not any("[PE note]" in d for d in risk["details"])


def test_several_app_layer_notes_and_cache_patterns_are_one_risk_per_engine() -> None:
    notes = [
        {"feature": "deprecated_sql", "source_object": "a"},
        {"feature": "eav_reporting", "source_object": "b"},
        {"feature": "zero_date_defaults", "source_object": "c"},
    ]
    patterns = [
        {"source_query_ids": ["c1"], "reason": "meta_id lookups"},
        {"source_query_ids": ["c2"], "reason": "slug-uniqueness check"},
    ]
    risks = _build(
        migration_waves=WAVES,
        schema_designs={
            "aurora-mysql": {"app_layer_notes": notes},
            CACHE: {"unsupported_patterns": patterns},
        },
        cache_only_engines={CACHE},
    )
    assert sorted(_rules(risks)) == ["cache.unsupported", "design.app_layer"]
    app = _one(risks, "design.app_layer")
    assert app["wave"] == 1
    assert app["description"] == (
        "[aurora_mysql] 3 source objects need application code on Aurora MySQL: "
        "1 deprecated sql; 1 eav reporting; 1 zero date defaults. The schema carries them "
        "over without the database logic."
    )
    cache = _one(risks, "cache.unsupported")
    assert cache["query_ids"] == ["c1", "c2"]
    assert "marks 2 patterns unsupported" in cache["description"]
    assert "slug-uniqueness check" not in cache["description"]
    assert any("slug-uniqueness check" in d for d in cache["details"])


def test_hot_partitions_on_several_tables_are_one_risk() -> None:
    hot = [_hot(85.0), _hot(90.0, table="Posts")]
    risks = _build(migration_waves=WAVES, schema_designs={DDB: {"hot_partition_analysis": hot}})
    risk = _one(risks, "design.hot_partition")
    assert "2 design tables have a table or index total above 80%" in risk["description"]
    assert len(risk["details"]) == 2


def test_a_detail_drops_its_review_marker_and_keeps_its_text() -> None:
    text = "[PE note] " + "consistency " * 20
    risks = _build(migration_waves=WAVES, trade_offs=[{"description": text, "engine": DDB}])
    assert risks[0]["details"] == [("consistency " * 20).strip()]


def test_the_engine_id_normalizer_maps_variants_once() -> None:
    from src.shared.engine_names import canonical_engine_id

    for raw in ("aurora-mysql", "Aurora MySQL", " AURORA_MYSQL ", "aurora_mysql"):
        assert canonical_engine_id(raw) == "aurora_mysql", raw
    assert canonical_engine_id("reality-check") == "reality-check"
    assert canonical_engine_id("") == ""


def test_the_risk_states_the_busiest_key_it_is_given() -> None:
    """Review S1: the risk and the growth scenario state one busiest figure, the one
    synthesis computes over every entry (facts.busiest_partition_key)."""
    from src.shared.partition_load import hot_partition_rows

    designs = {DDB: {"hot_partition_analysis": [_hot(303.0)], "table_definitions": _keyed("id")}}
    rows = hot_partition_rows(designs, ORDERS_SOURCE)
    busiest = {**rows[0], "per_key_pct_of_limit": 4.6, "table_name": "Classes"}
    risk = _one(
        _build(
            migration_waves=WAVES,
            schema_designs=designs,
            hot_partitions=rows,
            busiest_partition_key=busiest,
        ),
        "design.hot_partition",
    )
    assert (
        "busiest estimated partition key value (writes) is at 4.6% of its limit"
        in risk["description"]
    )


def test_the_risk_description_names_no_design_table() -> None:
    """The executive report prints risk descriptions; a design table named differently
    from its source ("Orders" for db.b) must not reach it. The entry stays in the details,
    which only the engineering report and the results page list."""
    risk = _hot_risk(303.0, _keyed("id"))
    assert "Orders" not in risk["description"]
    assert any(d.startswith("Orders writes:") for d in risk["details"])


def _composite_keyed() -> list[dict[str, Any]]:
    """``DESIGN_TABLES`` keyed on (status, customer_id): the collection counts status (4
    values) and not customer_id, so the key takes at least 4 values."""
    tables = _keyed("status")
    tables[0]["attributes"][0]["source_column"] = ["status", "customer_id"]
    return tables


def test_an_upper_bound_per_key_figure_over_the_limit_is_not_measured() -> None:
    """#1993: customer_id has no count, so the key takes at least status's 4 values and no
    known most. 6,000 write units/s over 4 is 150% of the limit, but only an upper bound
    on the average per key value: LOW, per-key load not measured, with the figure as its
    evidence (HIGH on main)."""
    risk = _hot_risk(600.0, _composite_keyed())
    assert risk["severity"] == "LOW"
    assert risk["description"] == (
        "[dynamodb] 1 design table has a table or index total above 80% of one partition key "
        "value's throughput limit at the collected traffic (the highest at 600%: an upper bound, "
        "reached only if every request used the same key value). Per-key load not measured: "
        "the collection counts distinct values for only part of its partition key, so the "
        "load spread over them (the highest at 150% of the limit) is an upper bound on the "
        "average per key value, not on the busiest one, and never sets the severity."
    )
    assert "Orders" not in risk["description"]
    assert risk["details"] == [
        "Orders writes: 6,000 write units/s in total, 600% of one key value's 1,000 limit (an "
        "upper bound); per-key load not measured: spread evenly over at least 4 distinct key "
        "values (the values collected for part of the key), the average per key value is at "
        "most about 1,500 write units/s, 150% of its limit; the busiest value is not measured."
    ]
    assert "check how many distinct values the keys not measured take" in risk["mitigation"]


def test_an_upper_bound_under_the_limit_never_states_the_busiest_value() -> None:
    """Review: under the limit the figure still bounds only the average per key value, so
    neither the description nor the details call it the busiest value."""
    risk = _hot_risk(200.0, _composite_keyed())
    assert risk["severity"] == "LOW"
    assert "busiest estimated partition key value" not in risk["description"]
    assert "an upper bound on the average per key value, not on the busiest one" in (
        risk["description"]
    )
    assert "on the busiest key value" not in risk["details"][0]
    assert risk["details"][0].endswith("50% of its limit; the busiest value is not measured.")


def test_one_counted_value_reads_as_one_value() -> None:
    """Review plural: a (tenant_id: 1 value, kind: not counted) key reads "at least 1
    distinct key value", never "1 distinct values"."""
    tables = _keyed("tenant_id")
    tables[0]["attributes"][0]["source_column"] = ["tenant_id", "kind"]
    source = [
        {
            **ORDERS_SOURCE[0],
            "columns": [
                *list(ORDERS_SOURCE[0]["columns"]),  # type: ignore[call-overload]
                {"column_name": "tenant_id", "cardinality": 1},
            ],
        }
    ]
    from src.shared.partition_load import hot_partition_rows

    designs = {DDB: {"hot_partition_analysis": [_hot(400.0)], "table_definitions": tables}}
    rows = hot_partition_rows(designs, source)
    risk = _one(
        _build(migration_waves=WAVES, schema_designs=designs, hot_partitions=rows),
        "design.hot_partition",
    )
    assert risk["severity"] == "LOW"
    assert "at least 1 distinct key value (" in risk["details"][0]
    assert "1 distinct values" not in risk["details"][0]


@pytest.mark.passes_on_main  # main's HIGH this change keeps (review blocker)
def test_a_counted_composite_key_over_the_limit_stays_high() -> None:
    """Review blocker: with every part counted (status 4 values, a ``% 2`` shard) the key
    takes at most 8 values, so 12,000 write units/s puts at least 1,500 (150%) on the
    busiest one: HIGH."""
    tables = _keyed("status")
    shard = {
        "name": "SHARD",
        "type": "N",
        "source_table": "db.b",
        "source_column": "id",
        "transformation": {"type": "number-format", "format": "id % 2"},
    }
    tables[0]["attributes"].append(shard)
    tables[0]["partition_key"] = [
        {"attribute_name": "PK", "attribute_type": "S"},
        {"attribute_name": "SHARD", "attribute_type": "N"},
    ]
    risk = _hot_risk(1_200.0, tables)
    assert risk["severity"] == "HIGH"


def test_the_two_reasons_a_key_is_not_measured_are_stated_apart() -> None:
    """One entry with no count, one with only an upper bound over the limit: each reason
    names its own count of tables."""
    from src.shared.partition_load import hot_partition_rows

    composite = _composite_keyed()[0]
    other = {**_keyed("customer_id")[0], "table_name": "Carts"}
    designs = {
        DDB: {
            "hot_partition_analysis": [_hot(600.0), _hot(150.0, table="Carts")],
            "table_definitions": [composite, other],
        }
    }
    rows = hot_partition_rows(designs, ORDERS_SOURCE)
    risk = _one(
        _build(migration_waves=WAVES, schema_designs=designs, hot_partitions=rows),
        "design.hot_partition",
    )
    assert risk["severity"] == "LOW"
    text = risk["description"]
    assert "Per-key load not measured for 1 of these tables: the collection has no " in text
    assert "Per-key load not measured for 1 of these tables: the collection counts " in text


def test_a_duplicate_index_name_note_raises_no_application_code_risk() -> None:
    """An index left out for its name (#2402) is no source logic: it raises no
    design.app_layer risk, alone or next to a note that does."""
    note = {"feature": "duplicate_index_name", "source_object": "t.ix",
            "recommendation": "Index not created: the table already has an index named ix."}  # fmt: skip
    alone = _build(migration_waves=WAVES, schema_designs={AURORA: {"app_layer_notes": [note]}})
    assert [r for r in alone if r["rule"] == "design.app_layer"] == []
    extension = {"feature": "extension", "source_object": "pg_x", "recommendation": "y"}
    both = _build(
        migration_waves=WAVES, schema_designs={AURORA: {"app_layer_notes": [note, extension]}}
    )
    risk = _one(both, "design.app_layer")
    assert "duplicate index name" not in risk["description"]
    assert "1 source object needs application code" in risk["description"]


def test_a_renamed_index_note_raises_no_application_code_risk() -> None:
    """An index Aurora PostgreSQL creates under another name (#2410) is no source logic."""
    note = {"feature": "index_renamed", "source_object": "usermeta.meta_key",
            "recommendation": "Index renamed to usermeta_b_idx: the schema already has one."}  # fmt: skip
    risks = _build(migration_waves=WAVES, schema_designs={AURORA: {"app_layer_notes": [note]}})
    assert [r for r in risks if r["rule"] == "design.app_layer"] == []


def test_a_system_schema_note_raises_no_application_code_risk() -> None:
    """A table of a system schema left out of the design (#2478) is the database's own,
    not source logic: it raises no design.app_layer risk."""
    note = {"feature": "system_schema", "source_object": "pg_catalog.audit",
            "recommendation": "Table not created: it is in the system schema pg_catalog."}  # fmt: skip
    risks = _build(migration_waves=WAVES, schema_designs={AURORA: {"app_layer_notes": [note]}})
    assert [r for r in risks if r["rule"] == "design.app_layer"] == []


@pytest.mark.parametrize(
    "feature",
    sorted(
        LEFT_OUT_FEATURES
        | {"index_key_prefix", "column_default", "time_zone", "row_size", "index_renamed",
           "foreign_key_renamed", "identity_key"}  # fmt: skip
    ),
)
def test_every_schema_note_without_logic_raises_no_application_code_risk(feature: str) -> None:
    """#2415: a left-out object (colliding or unsafe name, duplicate index name, system-schema
    table, ambiguous reference) and a note on an index key prefix, a column default or a time
    zone are schema notes with no source logic: none
    raises a design.app_layer risk, alone or next to a note that does, and none is told
    to move into the application."""
    note = {"feature": feature, "source_object": "sales.orders",
            "recommendation": "Table not created: it cannot be created safely."}  # fmt: skip
    alone = _build(migration_waves=WAVES, schema_designs={AURORA: {"app_layer_notes": [note]}})
    assert [r for r in alone if r["rule"] == "design.app_layer"] == []
    extension = {"feature": "extension", "source_object": "pg_x", "recommendation": "y"}
    both = _build(
        migration_waves=WAVES, schema_designs={AURORA: {"app_layer_notes": [note, extension]}}
    )
    risk = _one(both, "design.app_layer")
    assert feature.replace("_", " ") not in risk["description"]
    assert "1 source object needs application code" in risk["description"]


def test_a_choice_in_no_wave_names_no_cutover_timing() -> None:
    """#2434: a close call or open tie no wave holds names no time to settle it (it read
    "before cutover"); one in a wave names the wave's start."""
    risks = _build(
        migration_waves=[],
        query_assignments=[_qa("q1", DDB, ["db.a"])],
        query_traces={"close_calls": [_close("q1", DDB, AURORA, 2.0)]},
        tied_queries=[{"query_id": "t1", "assigned_engine": DDB, "tied_engines": [DOC, DDB]}],
    )
    mitigations = {r["rule"]: r["mitigation"] for r in risks if r["rule"].startswith("routing.")}
    assert set(mitigations) == {"routing.close_calls", "routing.tie_open"}
    for text in mitigations.values():
        assert "cutover" not in text.casefold(), text
    assert mitigations["routing.tie_open"] == (
        "Choose DocumentDB or DynamoDB for this query in the assignment review."
    )
    in_wave = _build(
        migration_waves=WAVES,
        tied_queries=[{"query_id": "t1", "assigned_engine": DDB, "tied_engines": [DOC, DDB]}],
    )
    assert _one(in_wave, "routing.tie_open")["mitigation"].endswith(
        "in the assignment review before Wave 3 starts."
    )
