# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Every ``scripts/graph_query.py`` answer is short enough to read inline (#2666).

A Claude Code session shows a command's output inline up to 30,000 characters and
saves a longer one to a file, which a headless ``/explore`` session cannot read. On
the largest saved job (``real_runs/discourse-both``: 830 queries, a 1,000-row
version diff, an 857-query wave) the catalog's raw rows reach 211 KB, and
``engine_destinations`` for one engine is a single row of 27 to 41 KB. The CLI prints
long lists as their first items plus ``<column>_total`` and fits the rows to
``MAX_OUTPUT_CHARS``, so this test measures every printed page of every entry, for
every parameter choice on that job, and checks that the pages and ``--expand`` give
back the whole result with exact counts.
"""

from __future__ import annotations

import itertools
import json
from collections import Counter
from pathlib import Path

import pytest

from ci.llm import replay
from scripts import graph_query
from src.graph import catalog
from src.graph.populators import rebuild_graph
from src.graph.schema import initialize_schema
from src.graph.store import GraphStore
from src.storage.local_store import LocalArtifactStore

REPO = Path(__file__).resolve().parents[2]
LARGEST = REPO / "tests" / "fixtures" / "real_runs" / "discourse-both"
INLINE_LIMIT = 30_000
ENTRIES = catalog.entries()


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    """The largest saved job's graph, unpacked and rebuilt once for the module."""
    run = json.loads((LARGEST / "run.json").read_text())
    db = str(run["db"])
    base = tmp_path_factory.mktemp("largest") / "artifacts"
    job = base / db / "job"
    replay._unpack_tree(LARGEST / "job", job)
    synthesis = job / "synthesis" / f"v{int(run['synthesis_version'])}"
    synthesis.mkdir(parents=True)
    for name in replay.SYNTHESIS_FILES:
        (synthesis / name).write_text(replay.fixture_text(LARGEST, name))
    graph = GraphStore(str(base.parent / "graph.lbug"))
    initialize_schema(graph)
    rebuild_graph(db, "job", LocalArtifactStore(str(base)), graph)
    yield graph
    graph.close()


def _bindings(store: GraphStore, entry: catalog.CatalogEntry) -> list[dict[str, str]]:
    """Every parameter combination on the job: each choice of each parameter."""
    lists = [list(catalog.param_choices(store, p)) for p in entry.params]
    return [
        {p.name: v for p, v in zip(entry.params, combo, strict=True)}
        for combo in itertools.product(*lists)
    ]


def _skeleton(entry: catalog.CatalogEntry, params: dict, result: catalog.CatalogResult) -> dict:
    """``cmd_run``'s fields before ``page``, with a long graph path, as the CLI fills them."""
    out: dict = {
        "status": "ok",
        "entry": entry.id,
        "db": "discourse",
        "job_id": "b5dd22c9",
        "params": params,
        "truncated": result.truncated,
        "max_rows": entry.max_rows,
        "graph": {"source": "cli", "rebuilt": True, "path": "/" + "p" * 200},
    }
    if not result.rows:
        out["unmet_needs"] = [catalog.need_summary(n) for n in catalog.NEEDS]
        out["explanation"] = catalog.explain_empty(list(catalog.NEEDS))
    return out


def _pages(entry, params, result, expand=None) -> list[dict]:
    """Every page ``run`` prints for this result, following ``next_offset``."""
    pages, offset = [], 0
    while True:
        out = graph_query.page(
            entry, _skeleton(entry, params, result), result.rows, offset=offset, expand=expand
        )
        pages.append(out)
        if out["next_offset"] is None:
            return pages
        assert out["next_offset"] > offset, entry.id
        offset = out["next_offset"]


def _list_columns(rows: list[dict]) -> list[str]:
    return [c for c in (rows[0] if rows else {}) if any(isinstance(r.get(c), list) for r in rows)]


def _key(value: object) -> str:
    return json.dumps(value, default=str, sort_keys=True)


def test_the_output_bound_leaves_room_under_the_inline_limit() -> None:
    assert graph_query.MAX_OUTPUT_CHARS <= INLINE_LIMIT * 2 // 3


@pytest.mark.parametrize("entry", ENTRIES, ids=[e.id for e in ENTRIES])
def test_every_printed_page_fits_inline_and_gives_back_the_whole_result(store, entry) -> None:
    """Each page, JSON and Markdown, of each entry for each parameter choice is within
    ``MAX_OUTPUT_CHARS``. The pages hold every row in order, each scalar as the entry
    returned it, each list's exact length as ``<column>_total`` when it is cut, and
    ``--expand`` gives back every item of every list column."""
    bindings = _bindings(store, entry) if entry.params else [{}]
    assert bindings, f"{entry.id}: no parameter choices on the largest job"
    limit = graph_query.MAX_OUTPUT_CHARS
    for params in bindings:
        result = catalog.run_entry(store, entry, params)
        pages = _pages(entry, params, result)
        for out in pages:
            for fmt in ("json", "md"):
                size = len(graph_query.render("run", out, fmt))
                assert size <= limit, (entry.id, params, fmt, out["offset"], size)
            assert out["row_count"] == len(result.rows) <= entry.max_rows
        shown = [row for out in pages for row in out["rows"]]
        assert len(shown) == len(result.rows), (entry.id, params)
        for row, full in zip(shown, result.rows, strict=True):
            for column, value in full.items():
                if isinstance(value, list) and len(value) > graph_query.LIST_ITEMS_SHOWN:
                    assert row[f"{column}_total"] == len(value)
                    assert len(row[column]) == graph_query.LIST_ITEMS_SHOWN
                    assert row[column] == graph_query._ordered(value)[: len(row[column])]
                elif isinstance(value, str) and len(value) > graph_query.TEXT_CHARS_SHOWN:
                    assert row[f"{column}_chars"] == len(value)
                    assert row[column] == value[: graph_query.TEXT_CHARS_SHOWN] + " [cut]"
                elif isinstance(value, list):
                    assert row[column] == graph_query._ordered(value), (entry.id, column)
                else:
                    assert row[column] == value, (entry.id, column)
        for column in _list_columns(result.rows):
            expanded = _pages(entry, params, result, expand=column)
            for out in expanded:
                for fmt in ("json", "md"):
                    size = len(graph_query.render("run", out, fmt))
                    assert size <= limit, (entry.id, params, column, fmt, out["offset"], size)
            items = Counter(_key(r[column]) for out in expanded for r in out["rows"])
            wanted = Counter(_key(v) for r in result.rows for v in r.get(column) or [])
            assert items == wanted, (entry.id, params, column)
            assert expanded[0]["row_count"] == sum(wanted.values())


def test_the_dynamodb_destinations_answer_keeps_its_counts(store) -> None:
    """The #2666 row: one row for DynamoDB, about 27 KB as the entry returns it. Printed,
    it is a few KB, its ``queries`` is the entry's own count, every cut list carries its
    exact length, and ``more`` names the ``--expand`` that lists the source tables."""
    entry = catalog.get_entry("engine_destinations")
    result = catalog.run_entry(store, entry, {"engine": "dynamodb"})
    (full,) = result.rows
    assert len(json.dumps(full)) > INLINE_LIMIT * 3 // 4
    out = graph_query.page(entry, _skeleton(entry, {"engine": "dynamodb"}, result), result.rows)
    assert len(graph_query.render("run", out, "json")) < 5_000
    (row,) = out["rows"]
    assert (row["destination"], row["queries"]) == ("dynamodb", full["queries"])
    assert row["source_tables_total"] == len(full["source_tables"]) > 100
    assert row["target_counts_total"] == len(full["target_counts"])
    assert out["next_offset"] is None and out["shown_rows"] == out["row_count"] == 1
    assert any("--expand <column>" in m and "source_tables" in m for m in out["more"])


def test_a_cut_list_is_its_first_items_in_the_expanded_order(store) -> None:
    """The cut list's items are the first page of ``--expand``, so the two agree on
    every run."""
    entry = catalog.get_entry("engine_destinations")
    result = catalog.run_entry(store, entry, {"engine": "dynamodb"})
    skeleton = _skeleton(entry, {"engine": "dynamodb"}, result)
    (row,) = graph_query.page(entry, dict(skeleton), result.rows)["rows"]
    expanded = graph_query.page(entry, dict(skeleton), result.rows, expand="source_tables")
    first = [r["source_tables"] for r in expanded["rows"][: graph_query.LIST_ITEMS_SHOWN]]
    assert row["source_tables"] == first
    assert all(r["destination"] == "dynamodb" for r in expanded["rows"])


def test_a_cut_count_list_keeps_the_busiest_objects(store) -> None:
    """Review of #2669: a cut ``target_counts`` keeps the objects that serve the most
    queries, ties by id, for every engine; on DynamoDB ``users@v4`` (the busiest table,
    over 100 queries) stays in, where an alphabetical cut kept ten one-query indexes."""
    entry = catalog.get_entry("engine_destinations")
    shown_ids: dict[str, list[str]] = {}
    for engine in catalog.param_choices(store, entry.params[0]):
        result = catalog.run_entry(store, entry, {"engine": engine})
        (full,) = result.rows
        out = graph_query.page(entry, _skeleton(entry, {"engine": engine}, result), result.rows)
        (row,) = out["rows"]
        busiest = sorted(full["target_counts"], key=lambda t: (-t["queries"], _key(t)))
        n = min(len(busiest), graph_query.LIST_ITEMS_SHOWN)
        assert [t["queries"] for t in row["target_counts"]] == [
            t["queries"] for t in busiest[:n]
        ], engine
        shown_ids[engine] = [t["id"] for t in row["target_counts"]]
        ties = [t for t in row["target_counts"] if t["queries"] == busiest[n - 1]["queries"]]
        assert [t["id"] for t in ties] == sorted(t["id"] for t in ties), engine
    assert "dynamodb:table:users@v4" in shown_ids["dynamodb"]
    # A list of plain names keeps its fixed (sorted) order.
    dynamodb = catalog.run_entry(store, entry, {"engine": "dynamodb"})
    skeleton = _skeleton(entry, {"engine": "dynamodb"}, dynamodb)
    plain = graph_query.page(entry, skeleton, dynamodb.rows)["rows"][0]["source_tables"]
    assert plain == sorted(dynamodb.rows[0]["source_tables"])[: len(plain)]


def test_a_long_text_is_cut_with_a_marker_and_its_length() -> None:
    """A text over ``TEXT_CHARS_SHOWN`` prints its first characters ending in ``[cut]``
    and its length as ``<column>_chars``, so a row with a long description still fits."""
    entry = catalog.get_entry("risk_register")
    long_text = "x" * (graph_query.MAX_OUTPUT_CHARS * 2)
    rows = [{"risk_id": "r1", "description": long_text, "severity": "HIGH"}]
    result = catalog.CatalogResult(rows=rows, truncated=False)
    out = graph_query.page(entry, _skeleton(entry, {}, result), rows)
    (row,) = out["rows"]
    assert row["description"].endswith(" [cut]") and row["description_chars"] == len(long_text)
    assert len(row["description"]) == graph_query.TEXT_CHARS_SHOWN + len(" [cut]")
    assert any("<column>_chars" in m and "description" in m for m in out["more"])
    assert not any("--expand" in m for m in out["more"])
    for fmt in ("json", "md"):
        assert len(graph_query.render("run", out, fmt)) <= graph_query.MAX_OUTPUT_CHARS


@pytest.mark.passes_on_main
def test_no_total_column_hides_a_column_the_entry_returns(store) -> None:
    """``<column>_total`` is a new key: no entry returns a column of that name."""
    for entry in ENTRIES:
        bindings = _bindings(store, entry)[:1] if entry.params else [{}]
        for params in bindings:
            rows = catalog.run_entry(store, entry, params).rows
            columns = set(rows[0]) if rows else set()
            assert not {f"{c}_total" for c in _list_columns(rows)} & columns, entry.id


@pytest.mark.parametrize(
    "entry", [e for e in ENTRIES if e.params], ids=[e.id for e in ENTRIES if e.params]
)
def test_every_params_answer_fits_inline(store, entry) -> None:
    """``params`` lists as many choices as fit, in their order, and says ``truncated``
    when it leaves some out (a value named exactly may still be run)."""
    choices = [catalog.param_choices(store, p) for p in entry.params]
    out = {
        "status": "ok",
        "entry": entry.id,
        "params": [
            {
                "name": p.name,
                "kind": p.kind.value,
                "description": p.description,
                "example": p.example,
                "choices": list(c),
                "truncated": c.truncated,
            }
            for p, c in zip(entry.params, choices, strict=True)
        ],
        "db": "discourse",
        "job_id": "b5dd22c9",
        "graph": {"source": "cli", "rebuilt": True, "path": "/" + "p" * 200},
    }
    fitted = graph_query.fit_choices(json.loads(json.dumps(out)))
    for fmt in ("json", "md"):
        assert len(graph_query.render("params", fitted, fmt)) <= graph_query.MAX_OUTPUT_CHARS
    for item, full in zip(fitted["params"], choices, strict=True):
        assert item["choices"] == list(full)[: len(item["choices"])] and item["choices"]
        assert item["truncated"] is (len(item["choices"]) < len(full) or full.truncated)
