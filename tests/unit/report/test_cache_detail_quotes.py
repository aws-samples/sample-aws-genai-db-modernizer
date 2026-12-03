# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A cache-only design's unsupported patterns reach a risk's details quoted (#2609).

The ``cache.unsupported`` risk lists each unsupported pattern of an ElastiCache design
in its ``details``: the design's reason and workaround, its own text. They are quoted
and cleaned as the description's reason is (``design_text.design_quote_text``: control
and format characters gone, one line, single quote marks inside), but never cut and
with their sentences, because details hold the design texts in full (#950). They reach
``report.json``, the engineering report's risk details and the results page, which
renders the same ``details`` list. A report saved before keeps its unquoted details,
and the engineering report still lists them once.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.agents.referee.migration_risks import build_migration_risks
from src.report.engineering_report import _texts_listed_elsewhere

REPO = Path(__file__).resolve().parents[3]
SAVED = REPO / "tests/fixtures/real_runs/wordpress-both/report.json"
TAIL = "PLANTED-TAIL-MARKER"


def _details(patterns: list[dict[str, Any]]) -> list[str]:
    [risk] = [
        r
        for r in build_migration_risks(
            migration_waves=[],
            query_assignments=[],
            source_queries=[],
            schema_designs={"elasticache": {"unsupported_patterns": patterns}},
            cache_only_engines=["elasticache"],
            source_engine="mysql",
        )
        if r["rule"] == "cache.unsupported"
    ]
    details: list[str] = risk["details"]
    return details


def test_each_detail_quotes_the_design_text_cleaned_and_in_full() -> None:
    """A risk's details hold the design texts in full (#950): cleaned and quoted, never
    cut, their sentences kept."""
    long = "long " * 60 + TAIL
    pattern = {
        "source_query_ids": ["q1"],
        "reason": 'No \u202ejoin\u200b "support". [PE note] Kept ' + long,
        "workaround": "Keep it on «Aurora». Read it there.",
    }
    [detail] = _details([pattern])
    reason = detail.split("“", 1)[1].split("”", 1)[0]
    fix = detail.rsplit("Workaround: “", 1)[1].rstrip("”")
    assert reason == "No join 'support'. Kept " + " ".join(long.split())
    assert fix == "Keep it on 'Aurora'. Read it there"
    assert not {"\u202e", "\u200b", '"', "`"} & set(detail)


def test_a_workaround_that_repeats_the_reason_is_listed_once() -> None:
    pattern = {"source_query_ids": ["q1"], "reason": "Use `the` app.", "workaround": "Use the app"}
    assert _details([pattern]) == ["unsupported pattern: “Use the app”"]


@pytest.mark.passes_on_main
def test_a_pattern_with_no_reason_says_so_in_our_words() -> None:
    assert _details([{"source_query_ids": ["q1"]}]) == [
        "unsupported pattern: not served by the cache design"
    ]


@pytest.mark.passes_on_main
def test_a_saved_reports_unquoted_details_are_still_listed_once() -> None:
    report: dict[str, Any] = json.loads(SAVED.read_text())
    [risk] = [r for r in report["risk_assessment"]["risks"] if r.get("rule") == "cache.unsupported"]
    listed = _texts_listed_elsewhere(report, "cache.unsupported", "elasticache")
    assert risk["details"] and set(risk["details"]) <= listed
