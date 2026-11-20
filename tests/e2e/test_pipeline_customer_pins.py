# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A customer pin keeps its engine, but never pulls a query onto it for the pin's sake (#860).

The first reality check leaves OpenSearch out of the plan on discourse and
trailgear; since #893 the first assignment can already put OpenSearch's search
queries on another engine (on trailgear, all of them: its prefix ``LIKE`` is a
range, not a wildcard search, and T-SQL's ``TOP (n)`` is a row limit, which lifts
Aurora PostgreSQL's fit on the search tables). The customer then pins one of OpenSearch's search queries --
one the first assignment put there, or one OpenSearch's analysis reports a search
pattern for -- on OpenSearch, and the check runs again on that version. Discourse
covers a query the first check moved off OpenSearch being pinned back; on trailgear
the pin can be a query the first assignment never put on OpenSearch. The pin keeps OpenSearch in the plan and
pays its standing cost (ADR-031 Decision 7), so a query leaves it or joins it
only by score -- but a query with no real search depth (the per-query #326
check) never joins it: discourse's ``SELECT to_tsvector($1, $2)`` and
trailgear's ``LIKE '%' + @Term + '%'`` stay where the first check put them.
Whatever the check writes replays exactly from the customer's version plus
its own Moves.
"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 -- runs this repo's own scripts/ entry points with fixed argv
import sys
from pathlib import Path

import pytest

from tests.e2e.pipeline import REPO, PipelineResult, _env

JOB = "pins"
# OpenSearch's search patterns: full text, wildcard, regex and fuzzy search.
_SEARCH_PATTERNS = frozenset({"os-01", "os-02", "os-03", "os-04"})


def _script(*args: str) -> dict:
    proc = subprocess.run(  # nosec B603 -- fixed interpreter plus this repo's own script args
        [sys.executable, *args], cwd=REPO, capture_output=True, text=True, env=_env(), timeout=600
    )
    assert proc.returncode == 0, f"{args[0]} failed:\n{proc.stderr[-3000:]}"
    payload: dict = json.loads(proc.stdout.strip().splitlines()[-1])
    return payload


def _assignment(job: Path, version: int) -> dict:
    data: dict = json.loads((job / "assignment" / f"v{version}" / "assignment.json").read_text())
    return data


def _pin_search_back(run: PipelineResult, root: Path) -> dict:
    from src.agents.referee.assignment_overrides import (
        QueryOverrideInput,
        apply_assignment_overrides,
    )
    from src.storage.local_store import LocalArtifactStore

    job = root / run.db / JOB
    shutil.copytree(run.job_dir(), job)
    analysis = json.loads((job / "analysis-opensearch" / "analysis.json").read_text())
    search_patterns = {
        str(q)
        for p in analysis["workload_analysis"]["patterns_detected"]
        if p["pattern_id"] in _SEARCH_PATTERNS
        for q in p.get("query_ids") or []
    }
    first_on_search = {
        str(qa["query_id"])
        for qa in _assignment(job, 1)["query_assignments"]
        if qa["assigned_engine"] == "opensearch"
    }
    search = sorted(search_patterns | first_on_search)
    assert len(search) >= 2, "at least two search queries OpenSearch could serve"
    # A query the first assignment put on OpenSearch, when there is one (discourse): the
    # check moved it off, and the customer pins it back. A search pattern OpenSearch's
    # analysis reports may sit in a group it can't take (discourse since #2378).
    pin = sorted(first_on_search)[-1] if first_on_search else search[-1]
    others = [q for q in search if q != pin]
    result = apply_assignment_overrides(
        LocalArtifactStore(base_dir=str(root)),
        run.db,
        JOB,
        [QueryOverrideInput(query_id=pin, assigned_engine="opensearch")],
    )
    common = ["--job-id", JOB, "--db", run.db, "--artifact-root", str(root)]
    # Re-run the reality check on the customer's version, as the issue's flow does.
    version = result.assignment.version
    step = _script(
        "scripts/run_reality_check.py",
        *common,
        "--llm-mode",
        "none",
        "--assignment-version",
        str(version),
    )
    collector = json.loads((job / "collector" / "output.json").read_text())
    texts = {
        str(q["query_id"]): q.get("query_text") for q in collector["queries"]["query_patterns"]
    }
    return {
        "job": job,
        "pin": pin,
        "others": others,
        "texts": texts,
        "customer_version": version,
        "final_version": step["output_version"] or version,
        "step": step,
    }


@pytest.fixture(scope="module")
def pinned(
    discourse_run: PipelineResult,
    trailgear_run: PipelineResult,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, dict]:
    return {
        run.db: _pin_search_back(run, Path(tmp_path_factory.mktemp(f"pins-{run.db}")) / "artifacts")
        for run in (discourse_run, trailgear_run)
    }


# Reads only its own deterministic runs, never the model run's job, so the
# headless e2e-llm run skips it; the deterministic e2e shards run it (#2667).
@pytest.mark.deterministic
@pytest.mark.parametrize("sample", ["discourse", "trailgear"])
def test_the_pin_keeps_opensearch_and_shallow_queries_stay_off(
    pinned: dict[str, dict], sample: str
) -> None:
    from src.agents.referee.reality_check_floors import _query_has_search_depth

    case = pinned[sample]
    job = case["job"]
    assert case["step"]["input_version"] == case["customer_version"]
    before = {
        str(qa["query_id"]): qa
        for qa in _assignment(job, case["customer_version"])["query_assignments"]
    }
    final = {
        str(qa["query_id"]): qa
        for qa in _assignment(job, case["final_version"])["query_assignments"]
    }
    assert final[case["pin"]]["assigned_engine"] == "opensearch"
    for qid in case["others"]:
        if _query_has_search_depth(case["texts"].get(qid)):
            continue
        assert final[qid]["assigned_engine"] != "opensearch", qid
        assert final[qid]["assigned_engine"] == before[qid]["assigned_engine"], qid

    output = json.loads((job / "reality-check" / "output.json").read_text())
    assert "opensearch" not in output["eliminated_engines"]
    assert output["after_distribution"].get("opensearch")


# Reads only its own deterministic runs, never the model run's job, so the
# headless e2e-llm run skips it; the deterministic e2e shards run it (#2667).
@pytest.mark.deterministic
@pytest.mark.parametrize("sample", ["discourse", "trailgear"])
def test_the_check_replays_from_the_customer_version(pinned: dict[str, dict], sample: str) -> None:
    from src.agents.referee.move_ledger import check_replay, state_of
    from src.agents.referee.reality_check_floors import _query_has_search_depth
    from src.contracts.move_ledger import Move

    case = pinned[sample]
    job = case["job"]
    before = _assignment(job, case["customer_version"])["query_assignments"]
    after = _assignment(job, case["final_version"])
    moves = (
        [Move.model_validate(m) for m in after.get("moves") or []]
        if case["step"]["output_version"]
        else []
    )
    check_replay(moves, state_of(before), state_of(after["query_assignments"]), "test")
    # Any Move onto OpenSearch is a query with real search depth, at a higher score.
    for m in moves:
        if m.to_engine == "opensearch":
            assert _query_has_search_depth(case["texts"].get(m.query_id)), m.query_id
            assert m.score_after is not None and m.score_before is not None
            assert m.score_after > m.score_before
