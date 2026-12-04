# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""ADR-031 Decision 9 Amendment 23 guard: a preview engine is routed only in scope (#1582).

A ``preview`` engine is a real engine a customer opts into, not a placeholder: its catalog
entries are decisions, triage can analyse it and routing can place a query on it. The one
rule is the opt-in. A preview engine is a candidate only when the job's engine scope
(``target_databases``, ``--target-databases``, ``options.target_engines``) lists it; a run
with no scope, and a scope that does not name it, leave it out, so adding a preview engine
to the catalog moves no routing result of any run that did not ask for it.

The layers the rule is held in, each tested below:

1. ``src.shared.catalog.engines``: ``preview`` is its own status, in ``ROUTABLE`` beside
   ``active`` and out of ``ACTIVE``, so a set that means "always on" cannot pick it up.
2. ``src.shared.target_databases``: the scope setting accepts a preview id (the opt-in),
   where it still refuses a ``future`` placeholder as not available yet.
3. ``src.agents.referee.triage``: a preview engine joins the candidates only when the
   scope names it, and is listed in ``skipped_agents`` with
   ``engine_scope.PREVIEW_SKIPPED_REASON`` in every run that leaves it out.
4. ``src.agents.referee.engine_scope.without_opted_out_engines``: the first assignment and
   the reality check drop an analysis output for a preview engine nobody opted into, so a
   stray or hand-placed one changes neither.
5. ``src.shared.engines_in_use``: a preview engine is a target a customer may ask for, not
   a database the application runs today, so a collection may not declare it.

The engine here is synthetic: a ``preview`` engine file written into a copy of the live
catalog, loaded by the real loader. Keyspaces is still ``future`` (#1584 flips it), and
Neptune stays a placeholder -- ``test_placeholder_engines.py`` is the guard for that.

To route a preview engine without an engine scope, or to change what "in scope" means:
change ADR-031 Decision 9 (or supersede it) first, then update this file in the same PR.
"""

from __future__ import annotations

import importlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from src.agents.referee import engine_scope as engine_scope_module
from src.agents.referee import reality_check as reality_check_module
from src.agents.referee import triage as triage_module
from src.agents.referee.assignment_resolver import SIGNAL_ENGINE_OVERRIDES, AssignmentResolver
from src.agents.referee.engine_scope import PREVIEW_SKIPPED_REASON
from src.agents.referee.reality_check import run_reality_check
from src.shared import catalog
from src.shared.catalog.engines import load_engine_catalog
from src.shared.engines_in_use import parse_engines_in_use_option
from src.shared.target_databases import TargetDatabasesError, normalize_target_databases

# The engine catalog module itself: ``src.shared.catalog.engines`` is the name of both the
# submodule and the re-exported ``engines()`` function, so it is imported by name here.
ENGINE_CATALOG = importlib.import_module("src.shared.catalog.engines")

PREVIEW_ID = "preview_kv"
PREVIEW_FILE = """\
id = "preview_kv"
display_name = "Preview KV"
display_order = 99
ui_picker_order = 99
status = "preview"
role = "key_value"
system_of_record = true

[colors]
ui = "#4b9cd3"
"""

# The engines a run with no scope analyses, as the live catalog has them.
ACTIVE_IDS = catalog.engine_ids(status=catalog.ACTIVE)


@pytest.fixture
def preview_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A ``preview`` engine in the catalog every reader sees, and its id.

    The live engine files plus one synthetic ``preview`` file, loaded by the real loader,
    so the status and its ``ROUTABLE`` membership are the shipped loader's. ``triage`` and
    ``engine_scope`` are then reloaded, so the sets they derive from the catalog at import
    time (``ANALYSIS_AGENTS``, ``PREVIEW_ENGINES``) are the ones their own code computes
    for a catalog with a preview engine in it -- not a set this fixture wrote. Both are
    reloaded again against the live catalog afterwards, so no other test sees the
    synthetic engine.
    """
    directory = tmp_path / "engines"
    shutil.copytree(catalog.CATALOG_DIR, directory)
    (directory / f"{PREVIEW_ID}.toml").write_text(PREVIEW_FILE, encoding="utf-8")
    loaded = load_engine_catalog(directory)

    monkeypatch.setattr(ENGINE_CATALOG, "engines", lambda: loaded)
    monkeypatch.setattr(catalog, "engines", lambda: loaded)
    importlib.reload(engine_scope_module)
    importlib.reload(triage_module)
    try:
        yield PREVIEW_ID
    finally:
        monkeypatch.undo()
        importlib.reload(engine_scope_module)
        importlib.reload(triage_module)


def _collector() -> dict[str, Any]:
    """A small MySQL collection: one table, two key-value queries."""
    return {
        "job_id": "test",
        "metadata": {"source_database": {"engine": "mysql"}},
        "database_schema": {
            "tables": [
                {
                    "table_id": "db.users",
                    "table_name": "users",
                    "row_count": 1000,
                    "columns": [{"column_name": "id", "data_type": "int", "nullable": False}],
                }
            ]
        },
        "queries": {
            "query_patterns": [
                {
                    "query_id": qid,
                    "query_text": "SELECT * FROM users WHERE id = ?",
                    "query_type": "SELECT",
                    "tables_accessed": ["db.users"],
                    "join_count": 0,
                    "has_joins": False,
                    "has_aggregations": False,
                    "filter_tables": [],
                    "calls_per_second": 5.0,
                    "rows_returned_avg": 1,
                }
                for qid in ("q1", "q2")
            ]
        },
    }


def _analysis(confidence: int, cost: float | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "table_recommendations": [{"table_id": "db.users", "confidence_score": confidence}],
        "workload_analysis": {"patterns_detected": [], "anti_patterns_detected": []},
    }
    if cost is not None:
        out["cost_estimate"] = {"monthly_cost_usd": cost}
    return out


# What the active engines' analyses say, the same in every comparison below.
BASE_ANALYSIS = {"aurora_mysql": _analysis(60, 250.0), "dynamodb": _analysis(50, 30.0)}


def _preview_analysis() -> dict[str, Any]:
    """An analysis output for the preview engine that beats every active engine, priced, so
    any pass that read it would place a query on it or report its cost."""
    return _analysis(99, 4242.0)


def _triage_doc(result: Any, *, also_selected: str | None = None) -> dict[str, Any]:
    """``triage.json`` as the handler writes it from ``result`` (``triage_handler``).

    ``also_selected`` adds an engine triage did not select, so a hand-edited or stale
    triage document is covered too.
    """
    selected = list(result.selected) + ([also_selected] if also_selected else [])
    return {
        "selected_agents": [{"agent_type": e, "reasons": []} for e in selected],
        "skipped_agents": [{"agent_type": e, "reason": r} for e, r in result.skipped.items()],
        "deferred_agents": [
            {"agent_type": e, "reasons": list(r)} for e, r in result.deferred.items()
        ],
        "signals": [
            {
                "signal": s.signal,
                "targets": list(s.targets),
                "evidence": s.evidence,
                "query_ids": list(s.query_ids),
                "table_ids": list(s.table_ids),
                "query_count": s.query_count,
            }
            for s in result.signals
        ],
        "query_capabilities": dict(result.query_capabilities),
        "engine_scope": result.engine_scope,
    }


def _owners(assignment: Any) -> dict[str, str]:
    return {qa.query_id: qa.assigned_engine for qa in assignment.query_assignments}


def _resolve(triage_doc: dict[str, Any], analysis: dict[str, dict]) -> Any:
    return AssignmentResolver().resolve(triage_doc, analysis, _collector())


def _reality_check(triage_doc: dict[str, Any], analysis: dict[str, dict]) -> str:
    """The reality check's output over the active engines' first assignment, as JSON text.

    ``move_ledger`` is the live ledger object, whose ``str`` carries its address, so it is
    compared by the moves it recorded instead.
    """
    assignment = _resolve(triage_doc, BASE_ANALYSIS)
    result = run_reality_check(
        assignment.model_dump(mode="json"),
        triage_doc,
        analysis,
        _collector(),
        source_engine="mysql",
    )
    ledger = result.pop("move_ledger", None)
    result["moves"] = [m.model_dump(mode="json") for m in getattr(ledger, "moves", [])]
    return json.dumps(result, sort_keys=True, default=str)


class TestTheCatalogKnowsThePreviewStatus:
    def test_a_preview_engine_is_routable_and_not_active(self, preview_engine: str) -> None:
        assert preview_engine in catalog.engine_ids(status=catalog.ROUTABLE)
        assert preview_engine in catalog.engine_ids(status=catalog.PREVIEW)
        assert preview_engine not in catalog.engine_ids(status=catalog.ACTIVE)
        # Not a placeholder: a preview engine is analysed and routed once in scope.
        assert preview_engine not in catalog.engine_ids(status="future")

    def test_the_scope_setting_accepts_a_preview_id(self, preview_engine: str) -> None:
        assert normalize_target_databases([preview_engine]) == [preview_engine]
        assert normalize_target_databases(["dynamodb", preview_engine]) == [
            "dynamodb",
            preview_engine,
        ]

    def test_the_scope_setting_still_refuses_a_future_placeholder(
        self, preview_engine: str
    ) -> None:
        with pytest.raises(TargetDatabasesError, match="not available yet"):
            normalize_target_databases(["neptune"])

    def test_a_collection_may_not_declare_a_preview_engine_as_in_use(
        self, preview_engine: str
    ) -> None:
        """``engines_in_use`` is what the application runs today, not what it may target."""
        with pytest.raises(ValueError, match=f"unknown engine.*{preview_engine}"):
            parse_engines_in_use_option(preview_engine)


def test_with_no_scope_a_preview_engine_is_never_analysed_or_a_candidate(
    preview_engine: str,
) -> None:
    """No scope: not analysed, not a candidate, and nothing it says changes a result."""
    result = triage_module.triage(_collector())
    assert preview_engine not in result.selected
    assert preview_engine not in result.deferred

    # A scored analysis output for it -- stray, or from a triage document that names it --
    # wins nothing: the same owners, the same reality check, and no artifact names it.
    scored = {**BASE_ANALYSIS, preview_engine: _preview_analysis()}
    plain = _triage_doc(result)
    claiming = _triage_doc(result, also_selected=preview_engine)
    without = _owners(_resolve(plain, BASE_ANALYSIS))
    assert _owners(_resolve(plain, scored)) == without
    assert _owners(_resolve(claiming, scored)) == without
    assert preview_engine not in _resolve(plain, scored).model_dump_json()
    assert _reality_check(plain, scored) == _reality_check(plain, BASE_ANALYSIS)
    assert _reality_check(claiming, scored) == _reality_check(plain, BASE_ANALYSIS)


def test_triage_skips_a_preview_engine_with_the_preview_reason(preview_engine: str) -> None:
    """The reason says why a scope is needed, in a run with no scope and in a scoped one."""
    assert PREVIEW_SKIPPED_REASON == (
        "Preview engine: considered only when the customer's engine scope lists it"
    )
    for scope in (None, sorted(ACTIVE_IDS), ["dynamodb", "aurora_mysql"]):
        result = triage_module.triage(_collector(), scope)
        assert result.skipped.get(preview_engine) == PREVIEW_SKIPPED_REASON, scope


def test_a_scope_of_every_active_engine_leaves_a_preview_engine_out(preview_engine: str) -> None:
    """ADR-031 Decision 2 Amendment 14: a scope of every *active* engine routes as no
    scope -- so it opts into no preview engine either."""
    no_scope = triage_module.triage(_collector())
    every_active = triage_module.triage(_collector(), sorted(ACTIVE_IDS))
    assert every_active.selected == no_scope.selected
    assert every_active.skipped == no_scope.skipped
    assert every_active.deferred == no_scope.deferred
    assert preview_engine not in every_active.selected
    assert _owners(_resolve(_triage_doc(every_active), BASE_ANALYSIS)) == _owners(
        _resolve(_triage_doc(no_scope), BASE_ANALYSIS)
    )


def test_only_a_scope_naming_a_preview_engine_makes_it_a_candidate(preview_engine: str) -> None:
    """The opt-in, and the only one: the scope names it."""
    opted_in = triage_module.triage(_collector(), ["dynamodb", "aurora_mysql", preview_engine])
    assert preview_engine in opted_in.selected
    assert preview_engine not in opted_in.skipped
    assert list(opted_in.engine_scope or []) == sorted(["dynamodb", "aurora_mysql", preview_engine])

    other_scope = triage_module.triage(_collector(), ["dynamodb", "aurora_mysql"])
    assert preview_engine not in other_scope.selected
    assert triage_module.triage(_collector(), [preview_engine]).selected.keys() == {preview_engine}


def test_a_relational_preview_engine_is_no_aurora_candidate_either(preview_engine: str) -> None:
    """The Aurora candidates are the source's own dialect (Decision 2 step 1), which runs
    through the same opt-in: offered as one, a preview engine is still left out.

    Called on the selector directly, since a catalog cannot hold a preview relational
    engine beside both Aurora engines (``_the_relational_choice`` refuses a third).
    """
    left_out = triage_module._select_agents([], aurora_agents=["aurora_mysql", preview_engine])
    assert preview_engine not in left_out.selected
    assert left_out.skipped[preview_engine] == PREVIEW_SKIPPED_REASON

    opted_in = triage_module._select_agents(
        [],
        aurora_agents=["aurora_mysql", preview_engine],
        scope=frozenset({"aurora_mysql", preview_engine}),
    )
    assert preview_engine in opted_in.selected


def test_a_signal_override_onto_an_opted_out_preview_engine_assigns_nothing(
    preview_engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A triage signal that mandates an engine (ADR-031 Decision 2 step 1's override)
    cannot put a query on a preview engine nobody opted into, even when the triage
    document names it as selected."""
    monkeypatch.setitem(SIGNAL_ENGINE_OVERRIDES, "preview_signal", preview_engine)
    doc = _triage_doc(triage_module.triage(_collector()), also_selected=preview_engine)
    doc["signals"].append(
        {
            "signal": "preview_signal",
            "targets": [preview_engine],
            "evidence": "a signal that names it",
            "query_ids": ["q1", "q2"],
            "table_ids": [],
            "query_count": 2,
        }
    )
    assignment = _resolve(doc, {**BASE_ANALYSIS, preview_engine: _preview_analysis()})
    assert preview_engine not in set(_owners(assignment).values())
    assert preview_engine not in assignment.model_dump_json()


def test_a_preview_cache_engine_joins_on_its_signals_only_in_scope(
    preview_engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache overlay joins on its own signals rather than as an owning candidate
    (#296), and that path takes the opt-in too."""
    monkeypatch.setattr(triage_module, "CACHE_OVERLAY_ENGINES", frozenset({preview_engine}))
    signal = triage_module.TriageSignal(
        signal="hot_reads", targets=[preview_engine], evidence="hot reads", query_ids=["q1"]
    )
    assert preview_engine not in triage_module._select_agents([signal]).selected
    in_scope = triage_module._select_agents([signal], scope=frozenset({"dynamodb", preview_engine}))
    assert preview_engine in in_scope.selected


def test_neither_pass_ever_sees_an_opted_out_preview_engine(
    preview_engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The inner layers, pinned where an end-to-end result cannot tell them apart: the
    first assignment's candidate set and the reality check's scoring context are built
    without the opted-out engine, so no later rule can reach for it."""
    seen: dict[str, set[str]] = {}
    build_overrides = AssignmentResolver._build_signal_overrides
    scoring_context = reality_check_module._scoring_context

    def spy_overrides(self: Any, doc: dict, selected: set[str], *args: Any) -> Any:
        seen["candidates"] = set(selected)
        return build_overrides(self, doc, selected, *args)

    def spy_context(analysis_outputs: dict[str, dict], *args: Any) -> Any:
        seen["scored"] = set(analysis_outputs)
        return scoring_context(analysis_outputs, *args)

    monkeypatch.setattr(AssignmentResolver, "_build_signal_overrides", spy_overrides)
    monkeypatch.setattr(reality_check_module, "_scoring_context", spy_context)

    doc = _triage_doc(triage_module.triage(_collector()), also_selected=preview_engine)
    scored = {**BASE_ANALYSIS, preview_engine: _preview_analysis()}
    assignment = _resolve(doc, scored)
    assert preview_engine not in seen["candidates"]
    run_reality_check(
        assignment.model_dump(mode="json"), doc, scored, _collector(), source_engine="mysql"
    )
    assert preview_engine not in seen["scored"]
