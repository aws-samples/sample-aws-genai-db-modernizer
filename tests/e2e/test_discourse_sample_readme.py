# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The figures the Discourse sample's README states (``docs/examples/discourse/README.md``,
#2378), checked on the runs that make them."""

from __future__ import annotations

import json
import subprocess  # nosec B404 -- runs this repo's own run_assessment.py with fixed argv
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.pipeline import REPO, PipelineResult, _env, unzip_sample
from tests.e2e.test_sample_routines import COLLECTION_ROUTINES

pytestmark = [pytest.mark.e2e, pytest.mark.deterministic]


def _facts(report: Path) -> dict[str, Any]:
    facts: dict[str, Any] = json.loads(report.read_text())["facts"]
    return facts


def _latest(job: Path, pattern: str) -> Path:
    return max(job.glob(pattern), key=lambda p: int(p.parent.name[1:]))


@pytest.fixture(scope="module")
def discourse_zip_alone_job(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The README's command on the bundled zip alone, with no synthetic routine set
    added: ``run_assessment.py --file ... --llm-mode none --all -y``."""
    tmp = tmp_path_factory.mktemp("discourse-zip-alone")
    src = unzip_sample("discourse", tmp / "input")
    root = tmp / "artifacts"
    proc = subprocess.run(  # nosec B603 -- fixed interpreter plus this repo's own script args
        [sys.executable, "scripts/run_assessment.py", "--file", str(src), "--llm-mode", "none"]
        + ["--all", "-y", "--artifact-root", str(root)],
        cwd=REPO,
        capture_output=True,
        text=True,
        env=_env(),
        timeout=1200,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-3000:]
    [job] = [p for p in (root / "discourse").iterdir() if p.is_dir()]
    return job


def test_the_discourse_costs_are_a_scenario_at_the_measured_rate(
    discourse_run: PipelineResult,
) -> None:
    """The peak-phase rates fail the window check, so the deliverables label the costs a
    scenario at the measured rate."""
    windows = _facts(discourse_run.report_json())["rate_windows"]
    assert windows["representative"] is False
    assert windows["scenario_label"]


def test_a_run_of_the_discourse_zip_alone(discourse_zip_alone_job: Path) -> None:
    """The README's command: the collection's 9 routines are the run's only ones, and it
    projects $1,507 a month (its pending engine choices decided for it, as ``-y`` does)."""
    migration = json.loads(
        _latest(discourse_zip_alone_job, "routines/v*/routine_migration.json").read_text()
    )
    found = {(r["kind"], r["routine_id"]) for r in migration["routines"]}
    assert found == set(COLLECTION_ROUTINES["discourse"])
    assert migration["total"] == 9
    facts = _facts(_latest(discourse_zip_alone_job, "synthesis/v*/report.json"))
    assert facts["executive_brief"]["projected_monthly_cost_whole_usd"] == 1507
