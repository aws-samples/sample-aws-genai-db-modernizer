# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""An unsupported pattern's mitigation states checked facts first (#2655).

The ``recommendation`` (DynamoDB, OpenSearch) or ``workaround`` (DocumentDB,
ElastiCache) a design gives for an unsupported pattern is the design's own text, and a
saved design can carry any text there. The risk's mitigation is built from what
synthesis checked (the engine and the number of queries), and the design's text
follows only as a quoted, labelled excerpt, cleaned and capped by the helper that quotes
the reason in the description (#2609, ``design_text.design_quote_text``). Every
deliverable renders that one ``mitigation`` from ``report.json``.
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
_NAME = {
    "dynamodb": "DynamoDB",
    "opensearch": "OpenSearch",
    "documentdb": "DocumentDB",
    "elasticache": "ElastiCache",
}
_IDS_KEY = {
    "dynamodb": "query_ids",
    "opensearch": "query_ids",
    "documentdb": "source_query_ids",
    "elasticache": "source_query_ids",
}
_FIX_KEY = {
    "dynamodb": "recommendation",
    "opensearch": "recommendation",
    "documentdb": "workaround",
    "elasticache": "workaround",
}
_SQL = "SELECT * FROM wp_posts WHERE post_title LIKE ?"
_TAIL = "PLANTED-TAIL-MARKER"
# ``design_text.DESIGN_QUOTE_CHARS``.
_CAP = 200
_LONG = "Serve the search from the application, " + "and more text " * 40 + _TAIL


def _risk(engine: str, fix: str, ids: list[str] | None = None, reason: str = "") -> dict[str, Any]:
    ids = ids if ids is not None else ["q1"]
    data = SynthesisData(job_id="job-2655", database_name="wordpress")
    data.triage = {"selected_agents": [{"agent_type": engine}]}
    data.collector = {
        "queries": {"query_patterns": [{"query_id": q, "query_text": _SQL} for q in ids]}
    }
    pattern: dict[str, Any] = {_IDS_KEY[engine]: ids, _FIX_KEY[engine]: fix}
    if engine == "dynamodb":
        pattern["pattern_type"] = "full_text_search"
    if reason:
        pattern["reason"] = reason
    data.engines[engine] = EngineArtifacts(
        engine=engine, analysis={}, schema_design={"unsupported_patterns": [pattern]}
    )
    risk: dict[str, Any] = build_risk_assessment(data)["risks"][0]
    return risk


def _mitigation(engine: str, fix: str, ids: list[str] | None = None) -> str:
    return str(_risk(engine, fix, ids)["mitigation"])


def _quoted(mitigation: str) -> str:
    return mitigation.split("“", 1)[1].rsplit("”.", 1)[0]


@pytest.mark.parametrize("engine", sorted(_NAME))
def test_the_mitigation_states_the_checked_facts_and_quotes_the_fix(engine: str) -> None:
    name = _NAME[engine]
    assert _mitigation(engine, "Serve the search from the application.") == (
        f"Rewrite this query for {name} or route it to an engine that serves it. "
        f"The {name} schema design suggests “Serve the search from the application”."
    )


def test_several_queries_are_counted() -> None:
    assert _mitigation("opensearch", "Use a terms aggregation.", ["q1", "q2"]) == (
        "Rewrite these 2 queries for OpenSearch or route them to an engine that serves "
        "them. The OpenSearch schema design suggests “Use a terms aggregation”."
    )


@pytest.mark.parametrize("engine", sorted(_NAME))
def test_a_long_fix_is_capped(engine: str) -> None:
    mitigation = _mitigation(engine, _LONG)
    assert _TAIL not in mitigation
    quoted = _quoted(mitigation)
    assert len(quoted) <= _CAP
    assert quoted.endswith("…")


def test_the_fix_is_cleaned_like_the_reason() -> None:
    fix = 'Line one.\n\nline "two" with `ticks`, \u202ebidi\u200b and «marks». [PE note] End'
    mitigation = _mitigation("documentdb", fix)
    assert _quoted(mitigation) == "Line one; line 'two' with ticks, bidi and 'marks'; End"
    assert "\n" not in mitigation and "`" not in mitigation
    assert not {"\u202e", "\u200b"} & set(mitigation)
    assert mitigation.count("“") == mitigation.count("”") == 1


@pytest.mark.passes_on_main
def test_a_fix_that_repeats_the_reason_is_still_no_mitigation() -> None:
    risk = _risk("elasticache", "Use the app.", reason="Use `the` app")
    assert risk["mitigation"] is None


@pytest.mark.passes_on_main
def test_with_no_fix_there_is_still_no_mitigation() -> None:
    assert _risk("opensearch", "")["mitigation"] is None


def _report_with(risk: dict[str, Any]) -> dict[str, Any]:
    report: dict[str, Any] = json.loads(
        (_FIXTURES / "wordpress_1_41_flagged_report.json").read_text()
    )
    report = copy.deepcopy(report)
    report["risk_assessment"]["risks"].append({**risk, "risk_id": "RISK-099"})
    report["facts"] = refresh_risk_facts(report["facts"], report)
    return report


def _pdf_text(report: dict[str, Any]) -> str:
    pdf = render_executive_report_pdf(report)
    return " ".join(" ".join(p.extract_text().split()) for p in PdfReader(io.BytesIO(pdf)).pages)


def _card(text: str) -> str:
    return text.split("RISK-099", 1)[1].split("RISK-", 1)[0]


def test_the_engineering_report_carries_the_quoted_fix_escaped() -> None:
    hostile = "Serve it <script>alert(1)</script> [click](http://example.com) " + _LONG
    report = _report_with(_risk("opensearch", hostile))
    md = render_engineering_report_md(report)
    line = next(ln for ln in md.splitlines() if "Mitigation" in ln and "suggests" in ln)
    assert "Rewrite this query for OpenSearch or route it to an engine that serves it." in line
    assert "The OpenSearch schema design suggests “Serve it &lt;script&gt;" in line
    assert "<script>" not in md and _TAIL not in md


def test_the_executive_report_prints_a_clean_fix_whole() -> None:
    card = _card(_pdf_text(_report_with(_risk("opensearch", "Serve the search from the app."))))
    assert (
        "Mitigation: Rewrite this query for OpenSearch or route it to an engine that serves "
        "it. The OpenSearch schema design suggests “Serve the search from the app”." in card
    )


def test_the_executive_report_points_at_a_fix_that_names_tables() -> None:
    """The executive report prints no identifier or SQL (#1020): one whole sentence
    points at the engineering report, which quotes the fix."""
    fix = "Join wp_users and wp_usermeta in the application on meta_value."
    card = _card(_pdf_text(_report_with(_risk("elasticache", fix))))
    assert (
        "Mitigation: Rewrite this query for ElastiCache or route it to an engine that "
        "serves it. The ElastiCache schema design suggests a workaround the engineering "
        "report quotes." in card
    )
    for name in ("wp_users", "wp_usermeta", "meta_value"):
        assert name not in card
    assert "“" not in card


def test_the_executive_report_never_prints_a_cut_fix() -> None:
    card = _card(_pdf_text(_report_with(_risk("opensearch", _LONG))))
    assert "The OpenSearch schema design suggests a workaround the engineering report quotes." in (
        card
    )
    assert "Serve the search" not in card and "…" not in card


def test_a_quote_frame_takes_only_its_known_verbs() -> None:
    """``split_design_quote`` finds a quote by its verb, so no other verb is written."""
    from src.shared.design_quote_frame import split_design_quote
    from src.shared.design_text import design_quote_sentence

    with pytest.raises(ValueError, match="verb"):
        design_quote_sentence("OpenSearch", "Use the app", "claims")
    framed = design_quote_sentence("OpenSearch", "Use the app", "suggests")
    assert split_design_quote(f"Rewrite it. {framed}") == (
        "Rewrite it. ",
        "The OpenSearch schema design suggests ",
        "Use the app",
        "",
    )


# -- a quote naming a removed engine goes whole (#2655 review) -------------------------

_FACTS = "Rewrite this query for DynamoDB or route it to an engine that serves it."
_REPLAN = (
    "Re-plan this on DynamoDB or Aurora MySQL; the original recommendation named an "
    "engine that was removed."
)


def _grounded(fix: str) -> dict[str, Any]:
    from src.agents.referee.synthesis_grounding import ground_risks
    from src.shared.design_text import design_quote_sentence

    risk = {
        "risk_id": "RISK-001",
        "description": "[dynamodb] text search: DynamoDB has no native equivalent for this query.",
        "mitigation": f"{_FACTS} {design_quote_sentence('DynamoDB', fix, 'suggests')}",
        "query_ids": ["q1"],
    }
    [out] = ground_risks([risk], {"opensearch": "aurora_mysql"}, {"q1": "dynamodb"})
    return out


@pytest.mark.parametrize(
    "fix",
    [
        "Use OpenSearch for search; Elasticsearch for the logs",
        "Use OpenSearch for search; then OpenSearch with k-NN for vectors",
        "Move these to OpenSearch. Ideally OpenSearch Serverless",
        "Keep the base table; move search to a search engine (OpenSearch)",
        "Recommended approach: OpenSearch",
        "Consider a search engine such as OpenSearch",
        "We recommend OpenSearch for search",
        "Run the search on an ES cluster",
        "keep it on amazon opensearch service",
        "Index it in AOSS",
        # Fail closed: a mention is enough, whatever it says.
        "Keep exact lookups on the base table; ES is not used",
    ],
)
def test_a_quote_naming_a_removed_engine_is_dropped_whole(fix: str) -> None:
    risk = _grounded(fix)
    assert risk["mitigation"] == f"{_FACTS} {_REPLAN}"
    assert "suggests" not in risk["mitigation"] and "“" not in risk["mitigation"]
    assert "OpenSearch" in risk["grounding_note"]


def test_a_quote_naming_no_removed_engine_is_kept() -> None:
    risk = _grounded("Keep exact lookups on the base table, e.g. by order id")
    assert risk["mitigation"] == (
        f"{_FACTS} The DynamoDB schema design suggests “Keep exact lookups on the base "
        "table, e.g. by order id”."
    )
    assert "grounding_note" not in risk


def test_an_abbreviation_stays_in_the_quote() -> None:
    assert _quoted(_mitigation("opensearch", "Add a GSI, e.g. on email, i.e. a key. Done.")) == (
        "Add a GSI, e.g. on email, i.e. a key; Done"
    )


# -- a plain table name in a quote, its quote marks cleaned away (#2655 review) --------


@pytest.mark.parametrize(
    "fix",
    ["Add a GSI on `users` keyed by email", 'Add a GSI on "users" keyed by email'],
)
def test_the_executive_report_points_at_a_fix_naming_a_plain_table(fix: str) -> None:
    from src.report.executive_report import risk_text

    names = {"wp.users", "users"}
    text = risk_text(f"{_FACTS} The DynamoDB schema design suggests “{fix}”.", names)
    assert "users" not in text
    assert text.endswith(
        "The DynamoDB schema design suggests a workaround the engineering report quotes."
    )
    risk = {**_risk("dynamodb", fix), "affected_tables": ["wp.users"]}
    card = _card(_pdf_text(_report_with(risk)))
    assert "suggests a workaround the engineering report quotes." in card
    assert "users" not in card.split("Mitigation:", 1)[1]


@pytest.mark.parametrize(
    "reason",
    ["No index on `users` for this search", 'No index on "users" for this search'],
)
def test_the_executive_report_points_at_a_reason_naming_a_plain_table(reason: str) -> None:
    from src.report.executive_report import risk_text
    from src.shared.design_text import design_quote_sentence

    quoted = design_quote_sentence("OpenSearch", reason)
    text = risk_text(
        f"unsupported pattern: {quoted} OpenSearch has no native equivalent.", {"wp.users", "users"}
    )
    assert "users" not in text
    assert "The OpenSearch schema design gives a reason the engineering report quotes." in text
