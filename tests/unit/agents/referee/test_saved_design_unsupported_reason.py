# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""An unsupported pattern's risk text states checked facts first (#2609).

The ``reason`` an OpenSearch, DocumentDB or ElastiCache design gives for an unsupported
pattern is the design's own text, and a saved design can carry any text there. The
risk's description is built from what synthesis checked (the engine, the number of
queries and the collected SQL, #2280), and the design's reason follows only as a
quoted, labelled excerpt on one line, capped at ``_CAP`` characters. Every
deliverable renders that one ``description`` from ``report.json`` with its own escaping:
the engineering report through ``md_text``, the executive report through reportlab's
markup escaping, the results page as React text.
"""

from __future__ import annotations

import copy
import io
import json
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfReader

from src.agents.referee.synthesis_data import EngineArtifacts, SynthesisData
from src.agents.referee.synthesis_report import build_risk_assessment
from src.report.executive_report import render_executive_report_pdf
from src.report.renderers import render_engineering_report_md
from src.shared.report_facts import refresh_risk_facts

_FIXTURES = Path(__file__).resolve().parents[2] / "report" / "fixtures"
_IDS_KEY = {"opensearch": "query_ids", "documentdb": "source_query_ids"}
_NAME = {"opensearch": "OpenSearch", "documentdb": "DocumentDB", "elasticache": "ElastiCache"}
_ALL_IDS_KEY = {**_IDS_KEY, "elasticache": "source_query_ids"}
_SQL = "SELECT * FROM wp_posts WHERE post_title LIKE ?"
_TAIL = "PLANTED-TAIL-MARKER"
# ``design_text.DESIGN_QUOTE_CHARS``.
_CAP = 200
_LONG = "Leading wildcard search has no index here, " + "and more text " * 40 + _TAIL


def _risk(
    engine: str, reason: str, queries: list[dict] | None = None, **fields: str
) -> dict[str, Any]:
    data = SynthesisData(job_id="job-2609", database_name="wordpress")
    data.triage = {"selected_agents": [{"agent_type": engine}]}
    collected = queries if queries is not None else [{"query_id": "q1", "query_text": _SQL}]
    data.collector = {"queries": {"query_patterns": collected}}
    pattern = {_ALL_IDS_KEY[engine]: ["q1"], "reason": reason, **fields}
    data.engines[engine] = EngineArtifacts(
        engine=engine, analysis={}, schema_design={"unsupported_patterns": [pattern]}
    )
    risk: dict[str, Any] = build_risk_assessment(data)["risks"][0]
    return risk


def _description(engine: str, reason: str, queries: list[dict] | None = None) -> str:
    return str(_risk(engine, reason, queries)["description"])


def _quoted(description: str) -> str:
    return description.split("“", 1)[1].rsplit("”. ", 1)[0]


@pytest.mark.parametrize("engine", sorted(_IDS_KEY))
def test_the_risk_states_the_checked_facts_and_quotes_the_reason(engine: str) -> None:
    description = _description(engine, "Leading wildcard LIKE has no index.")
    assert description == (
        f"[{engine}] unsupported pattern: The {_NAME[engine]} schema design says "
        f"“Leading wildcard LIKE has no index”. {_NAME[engine]} has no native "
        f"equivalent for this query: {_SQL}"
    )


@pytest.mark.parametrize("engine", sorted(_IDS_KEY))
def test_a_long_reason_is_capped(engine: str) -> None:
    description = _description(engine, _LONG)
    assert _TAIL not in description
    quoted = description.split("“", 1)[1].split("”", 1)[0]
    assert len(quoted) <= _CAP
    assert quoted.endswith("…")
    assert description.endswith(f"this query: {_SQL}")


def test_the_reason_stays_one_line_inside_its_quotes() -> None:
    reason = 'Line one\n\nline "two" with `ticks` and “curly” quotes'
    description = _description("opensearch", reason)
    quoted = description.split("“", 1)[1].rsplit("”. ", 1)[0]
    assert quoted == "Line one line 'two' with ticks and 'curly' quotes"
    assert "\n" not in description and "`" not in description


def test_with_no_collected_query_the_facts_still_come_first() -> None:
    description = _description("opensearch", "No join support.", queries=[])
    assert description == (
        "[opensearch] unsupported pattern: The OpenSearch schema design says "
        "“No join support”. OpenSearch has no native equivalent for this query."
    )


@pytest.mark.passes_on_main
def test_with_no_reason_the_risk_reads_the_facts_alone() -> None:
    assert _description("opensearch", "") == (
        f"[opensearch] unsupported pattern: OpenSearch has no native equivalent for this "
        f"query: {_SQL}"
    )


def _report_with(description: str) -> dict[str, Any]:
    report: dict[str, Any] = json.loads(
        (_FIXTURES / "wordpress_1_41_flagged_report.json").read_text()
    )
    report = copy.deepcopy(report)
    report["risk_assessment"]["risks"].append(
        {
            "risk_id": "RISK-099",
            "risk_type": "MIGRATION_COMPLEXITY",
            "severity": "MEDIUM",
            "description": description,
            "affected_tables": [],
            "mitigation": "Serve this search from the application.",
            "query_ids": ["q1"],
        }
    )
    report["facts"] = refresh_risk_facts(report["facts"], report)
    return report


def test_the_engineering_report_escapes_the_quoted_reason() -> None:
    hostile = "Not served <script>alert(1)</script> [click](http://example.com) *bold* " + _LONG
    md = render_engineering_report_md(_report_with(_description("opensearch", hostile)))
    line = next(ln for ln in md.splitlines() if "RISK-099" in ln)
    assert "schema design says “Not served &lt;script&gt;" in line
    assert "<script>" not in md
    assert "\\[click\\]\\(http://example.com\\)" in line
    assert _TAIL not in md


_POINTER = "The OpenSearch schema design gives a reason the engineering report quotes."


def test_the_executive_report_never_prints_a_cut_reason() -> None:
    """It prints no cut text (``tests/e2e/test_report_pdf.py::test_nothing_is_cut``), so
    a reason cut to its length is pointed at, whole, in the engineering report."""
    text = _pdf_text(_report_with(_description("opensearch", _LONG)))
    assert _POINTER in text
    assert "Leading wildcard search" not in text and "…" not in text
    md = render_engineering_report_md(_report_with(_description("opensearch", _LONG)))
    assert "schema design says “Leading wildcard search has no index here" in md


def test_a_full_stop_inside_the_reason_keeps_the_quote_one_sentence() -> None:
    description = _description("opensearch", "No join support. Use the app! Why? Scale.")
    assert _quoted(description) == "No join support; Use the app; Why; Scale"


def test_format_and_bidi_controls_never_reach_the_quote() -> None:
    reason = "Leading\u202e wildcard\u200b LIKE\u200d has\u2060 no\ufeff index\u202c here"
    quoted = _quoted(_description("opensearch", reason))
    assert quoted == "Leading wildcard LIKE has no index here"
    assert not {"\u202e", "\u200b", "\u200d", "\u2060", "\ufeff", "\u202c"} & set(quoted)


def test_every_double_quote_mark_is_made_single() -> None:
    quoted = _quoted(_description("opensearch", 'a ＂b＂ „c‟ «d» “e” "f"'))
    assert quoted == "a 'b' 'c' 'd' 'e' 'f'"


def test_review_markers_go_anywhere_in_the_reason() -> None:
    quoted = _quoted(
        _description("opensearch", "[PE note] No index. [PE review] note: Use the app")
    )
    assert quoted == "No index; Use the app"


@pytest.mark.parametrize(
    ("reason", "workaround"),
    [
        ("Use `the` app.", "Use the app"),
        ('Use "the" app', "Use “the” app."),
        ("[PE note] Use the app", "Use the app"),
        ("Use\u200b the app", "Use the app"),
    ],
)
def test_a_workaround_that_repeats_the_reason_once_cleaned_is_no_mitigation(
    reason: str, workaround: str
) -> None:
    risk = _risk("elasticache", reason, workaround=workaround)
    assert risk["mitigation"] is None


@pytest.mark.passes_on_main
def test_a_long_workaround_equal_to_the_reason_is_no_mitigation() -> None:
    reason = "Use the app, " + "and more " * 30 + "end"
    assert _risk("elasticache", reason, workaround=reason)["mitigation"] is None


def test_a_workaround_of_its_own_stays_the_mitigation() -> None:
    risk = _risk("elasticache", "No join support.", workaround="Join in the application.")
    assert risk["mitigation"] == (
        "Rewrite this query for ElastiCache or route it to an engine that serves it. The "
        "ElastiCache schema design suggests “Join in the application”."
    )


# The PR's own Evidence example, a real ElastiCache unsupported pattern (wordpress run).
_EVIDENCE_REASON = (
    "Join of wp_users and wp_usermeta with LIKE on meta_value and ORDER BY "
    "display_name; pattern matching is not supported."
)


def _pdf_text(report: dict[str, Any]) -> str:
    pdf = render_executive_report_pdf(report)
    return " ".join(" ".join(p.extract_text().split()) for p in PdfReader(io.BytesIO(pdf)).pages)


def test_the_executive_report_points_at_a_quote_that_names_tables() -> None:
    """The PR's Evidence example: the quote names tables and columns, which this report
    never prints (#1020), so one whole sentence points at the engineering report."""
    queries = [{"query_id": "q1", "query_text": "SELECT * FROM wp_users u JOIN wp_usermeta m"}]
    text = _pdf_text(_report_with(_description("elasticache", _EVIDENCE_REASON, queries)))
    assert (
        "unsupported pattern: The ElastiCache schema design gives a reason the engineering "
        "report quotes. ElastiCache has no native equivalent for this query." in text
    )
    for name in ("wp_users", "wp_usermeta", "meta_value", "display_name"):
        assert name not in text
    assert "“" not in text.split("RISK-099", 1)[1].split("Mitigation", 1)[0]


def test_the_executive_report_never_splits_a_quote_with_a_full_stop() -> None:
    text = _pdf_text(_report_with(_description("opensearch", "No join support. Use the app.")))
    assert "The OpenSearch schema design says “No join support; Use the app”." in text
    start = text.index("The OpenSearch schema design says")
    assert text.count("“", start, start + 120) == text.count("”", start, start + 120)
