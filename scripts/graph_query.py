#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Ask a job's context graph a catalog question from the command line (#307).

The questions are the entries of the graph query catalog (``src/graph/catalog.py``):
fixed, read-only, bounded Cypher. This script never takes Cypher.

Usage:
    uv run python scripts/graph_query.py list
    uv run python scripts/graph_query.py params <id> [--job-id <job>]
    uv run python scripts/graph_query.py run <id> --job-id <job> [--param name=value ...]
        [--offset <n>] [--expand <column>] [--db <db>] [--artifact-root <dir>]
        [--format json|md]

Each command prints one compact JSON line (``--format md`` prints Markdown);
errors, usage errors included, print ``{"status": "error", "message": ...}``
and exit 1 (``--help`` prints help and exits 0). ``--clean`` removes the job's
CLI copy of the graph (``graph/cli/``) after answering. ``--db`` is
found from the job id when only one database folder holds that job.

The job's graph is opened read-only, with the read timeout and the entry's
row bound. When the API's graph (``<db>/<job>/graph/context.lbug``) is current
it is read as it is; otherwise the script builds its own copy
(``graph/cli/context.lbug``) under a file lock and reads that, so it never
writes the file the API serves (``src/graph/job_graph.py``). The copy is
removed when a later run finds the API's graph current again. On Windows the
script always uses its own copy (reading the API's file while the API replaces
it needs POSIX rename semantics).

``run`` and ``params`` fit their line to ``MAX_OUTPUT_CHARS`` (#2666), the part of a
Claude Code session's inline output limit they may take: a longer output is saved to a
file a headless ``/explore`` session cannot read. ``run`` prints a list cell of more
than ``LIST_ITEMS_SHOWN`` items as its first items plus ``<column>_total``, the exact
length, a text of more than ``TEXT_CHARS_SHOWN`` characters as its first characters
plus ``<column>_chars``, and as many rows from ``--offset`` (default 0) as fit. A page
holds at least one row, so a row still over the bound after those cuts prints whole;
``tests/graph/test_graph_query_output_size.py`` measures every page on the largest
saved job. ``row_count`` is always the whole result's, and ``more`` says how to get
the rest: ``--offset <next_offset>`` for the next rows, ``--expand <column>`` for one
row per item of a list column. Paging reads the same bounded result again: it never
reaches past the entry's row bound. ``params`` lists as many choices as fit and sets
``truncated`` when it leaves some out.

``run`` checks each value against its parameter's choices on the job's graph,
as the API does (a one-row lookup, so also past the listed choices' bound): an
unknown value is the error "<name> is not a known table" (or query, engine, ...),
never an empty result. Under ``MODERNIZER_CI_SANDBOX=1`` the artifact root must
be the pipeline's own (``<repo>/artifacts``, or ``$ARTIFACT_DIR`` when set), so
the copy it builds and ``--clean`` removes never land in another folder of the
repo, such as the tracked ``tests/fixtures/``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import NoReturn

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._sandbox import pipeline_artifact_root_violation, sandbox_violation  # noqa: E402
from src.graph import catalog, job_graph  # noqa: E402
from src.report.escaping import md_cell  # noqa: E402
from src.shared.database_name import validate_database_name  # noqa: E402
from src.shared.job_id import validate_job_id  # noqa: E402
from src.storage.local_store import LocalArtifactStore  # noqa: E402

#: A Claude Code session shows up to 30,000 characters of a command's output inline
#: and saves a longer output to a file (#2666). A printed line stays under this.
MAX_OUTPUT_CHARS = 20_000

#: A list cell longer than this prints its first items and ``<column>_total``.
LIST_ITEMS_SHOWN = 10

#: A text cell longer than this prints its first characters and ``<column>_chars``, so
#: one row with a long description still fits a page.
TEXT_CHARS_SHOWN = 2_000

#: Characters kept for ``more`` and the page fields when rows are fitted.
_PAGE_RESERVE_CHARS = 1_000


class UsageError(ValueError):
    """A bad command line: printed as the JSON error."""


class _JsonArgumentParser(argparse.ArgumentParser):
    """An ``ArgumentParser`` whose usage errors become the JSON error line (exit 1)."""

    def error(self, message: str) -> NoReturn:
        raise UsageError(f"{self.prog}: {message}")


def _parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_JsonArgumentParser)

    def job_args(p: argparse.ArgumentParser, required: bool) -> None:
        p.add_argument("--job-id", required=required)
        p.add_argument("--db", default=None, help="database folder (default: found from the job)")
        p.add_argument(
            "--artifact-root",
            default=os.environ.get("ARTIFACT_DIR", "./artifacts"),
            help="Root directory for local artifacts (default: $ARTIFACT_DIR or ./artifacts)",
        )
        p.add_argument("--format", choices=("json", "md"), default="json")
        p.add_argument(
            "--clean",
            action="store_true",
            help="afterwards, remove this job's CLI copy of the graph (graph/cli/)",
        )

    job_args(sub.add_parser("list", help="every catalog entry"), required=False)
    params = sub.add_parser("params", help="an entry's parameters (and their choices for a job)")
    params.add_argument("entry")
    job_args(params, required=False)
    run = sub.add_parser("run", help="run one entry on a job's graph")
    run.add_argument("entry")
    run.add_argument("--param", action="append", default=[], metavar="NAME=VALUE")
    run.add_argument(
        "--offset",
        type=_offset,
        default=0,
        help="print the rows from this one on (the line's next_offset)",
    )
    run.add_argument(
        "--expand",
        default=None,
        metavar="COLUMN",
        help="print one row per item of this list column, with the row's key columns",
    )
    job_args(run, required=True)
    return parser


def _offset(value: str) -> int:
    try:
        offset = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if offset < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return offset


def _entry(entry_id: str) -> catalog.CatalogEntry:
    try:
        return catalog.get_entry(entry_id)
    except KeyError:
        raise UsageError("unknown catalog entry; run 'graph_query.py list' for the ids") from None


def _params(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not name:
            raise UsageError("--param must be NAME=VALUE")
        out[name] = value
    return out


_KIND_NAMES = {
    catalog.ParamKind.TABLE: "table",
    catalog.ParamKind.ENGINE: "engine",
    catalog.ParamKind.QUERY: "query",
    catalog.ParamKind.ACCESS_PATTERN: "access pattern",
    catalog.ParamKind.VERSION: "assignment version",
}


def _check_values(graph: object, entry: catalog.CatalogEntry, params: dict[str, str]) -> None:
    """Refuse a value that is not one of its parameter's choices on this job's graph,
    with the API's check (``catalog.unlisted_params``: a one-row lookup, so a value past
    the listed choices' bound is still checked). The message never repeats the value."""
    unlisted = set(catalog.unlisted_params(graph, entry, params))  # type: ignore[arg-type]
    if unlisted:
        named = ", ".join(
            f"{p.name} is not a known {_KIND_NAMES.get(p.kind, p.kind.value)}"
            for p in entry.params
            if p.name in unlisted
        )
        raise UsageError(
            f"{named} on this assessment's graph; run 'graph_query.py params {entry.id} "
            "--job-id <job>' for its choices"
        )


def _resolve_db(root: str, db: str | None, job_id: str) -> str:
    if db is not None:
        db = validate_database_name(db)
        if not (Path(root) / db / job_id).is_dir():
            raise UsageError("no job with this id in that database folder")
        return db
    found = sorted(
        d.name
        for d in Path(root).iterdir()
        if d.is_dir() and not d.name.startswith(".") and (d / job_id).is_dir()
    ) if Path(root).is_dir() else []  # fmt: skip
    if not found:
        raise UsageError("no job with this id under the artifact root")
    if len(found) > 1:
        raise UsageError("several database folders hold this job id; pass --db")
    return validate_database_name(found[0])


def _entry_summary(entry: catalog.CatalogEntry) -> dict:
    return {
        "id": entry.id,
        "ref": entry.ref,
        "title": entry.title,
        "question": entry.question,
        "params": [p.name for p in entry.params],
        "needs": [n.id for n in entry.needs],
        "max_rows": entry.max_rows,
    }


def cmd_list(args: argparse.Namespace) -> dict:
    return {"status": "ok", "entries": [_entry_summary(e) for e in catalog.entries()]}


def cmd_params(args: argparse.Namespace) -> dict:
    entry = _entry(args.entry)
    params: list[dict[str, object]] = [
        {
            "name": p.name,
            "kind": p.kind.value,
            "description": p.description,
            "example": p.example,
        }
        for p in entry.params
    ]
    out: dict = {"status": "ok", "entry": entry.id, "params": params}
    if args.job_id is None:
        return out
    job_id = validate_job_id(args.job_id)
    db = _resolve_db(args.artifact_root, args.db, job_id)
    store = LocalArtifactStore(base_dir=args.artifact_root)
    with job_graph.open_job_graph(store, args.artifact_root, db, job_id) as (graph, info):
        for item, param in zip(params, entry.params, strict=True):
            choices = catalog.param_choices(graph, param)
            item["choices"] = list(choices)
            item["truncated"] = choices.truncated
    out.update(db=db, job_id=job_id, graph=info)
    return fit_choices(out)


def _size(value: object) -> int:
    return len(json.dumps(value, default=str, separators=(",", ":")))


def fit_choices(out: dict) -> dict:
    """``params``' line with each parameter's choices cut to what fits in
    ``MAX_OUTPUT_CHARS``, the budget shared evenly; a cut list says ``truncated``,
    which already means a value named exactly may still be run."""
    params = out["params"]
    listed = [p for p in params if "choices" in p]
    if not listed:
        return out
    room = (
        MAX_OUTPUT_CHARS
        - _PAGE_RESERVE_CHARS
        - _size({**out, "params": [{k: v for k, v in p.items() if k != "choices"} for p in params]})
    )
    share = max(room // len(listed), 0)
    for p in listed:
        kept: list[str] = []
        used = 0
        for value in p["choices"]:
            used += _size(value) + 1
            if used > share:
                break
            kept.append(value)
        if len(kept) < len(p["choices"]):
            p["choices"] = kept
            p["truncated"] = True
    return out


def cmd_run(args: argparse.Namespace) -> dict:
    entry = _entry(args.entry)
    params = _params(args.param)
    catalog.check_params(entry, params)
    job_id = validate_job_id(args.job_id)
    db = _resolve_db(args.artifact_root, args.db, job_id)
    store = LocalArtifactStore(base_dir=args.artifact_root)
    with job_graph.open_job_graph(store, args.artifact_root, db, job_id) as (graph, info):
        _check_values(graph, entry, params)
        result = catalog.run_entry(graph, entry, params)
        unmet = catalog.unmet_needs(graph, entry) if not result.rows else []
    out: dict = {
        "status": "ok",
        "entry": entry.id,
        "db": db,
        "job_id": job_id,
        "params": params,
        "truncated": result.truncated,
        "max_rows": entry.max_rows,
        "graph": info,
    }
    if not result.rows:
        out["unmet_needs"] = [catalog.need_summary(n) for n in unmet]
        out["explanation"] = catalog.explain_empty(unmet)
    return page(entry, out, result.rows, offset=args.offset, expand=args.expand)


def _expanded(entry: catalog.CatalogEntry, rows: list[dict], column: str) -> list[dict]:
    """One row per item of ``column``'s lists, each with its row's key columns
    (``row_key``, else every column that is not a list)."""
    if not rows:
        return []
    if column not in rows[0] or not any(isinstance(r.get(column), list) for r in rows):
        lists = [c for c in rows[0] if any(isinstance(r.get(c), list) for r in rows)]
        raise UsageError(
            f"--expand takes a list column of this entry's rows: {', '.join(lists) or 'none'}"
        )
    keys = [c for c in entry.row_key if c != column and c in rows[0]] or [
        c for c in rows[0] if c != column and not any(isinstance(r.get(c), list) for r in rows)
    ]
    return [
        {**{k: row.get(k) for k in keys}, column: item}
        for row in rows
        for item in _ordered(_list(row.get(column)))
    ]


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def _ordered(items: list) -> list:
    """A list's items in one fixed order, so a printed list, a cut list's first items and
    the pages of ``--expand`` are the same on every run: the graph's ``collect`` order
    changes from run to run, and this order replaces it (also where an entry picked its
    items in an order, such as ``decisions_summary``'s examples, the set is the same).

    Objects that carry counts (``target_counts``' ``{id, queries, cache_queries}``) come
    largest first, by their whole-number fields in the object's order, so a cut keeps the
    objects that serve the most queries and never drops the busiest for ten one-query
    ones. Ties, and lists of plain names, follow the item's JSON text."""
    return sorted(items, key=_order_key)


def _order_key(item: object) -> tuple[tuple[int, ...], str]:
    counts: tuple[int, ...] = ()
    if isinstance(item, dict):
        counts = tuple(-v for v in item.values() if isinstance(v, int) and not isinstance(v, bool))
    return counts, json.dumps(item, default=str, sort_keys=True)


def _shown(row: dict) -> tuple[dict, list[str], list[str]]:
    """The row with each list in one fixed order and, over ``LIST_ITEMS_SHOWN`` items,
    cut to its first items with its exact length as ``<column>_total``, each text over
    ``TEXT_CHARS_SHOWN`` characters cut to its first characters with ``<column>_chars``;
    and the list columns and the text columns it cut."""
    shown: dict = {}
    cut: list[str] = []
    texts: list[str] = []
    for column, value in row.items():
        if isinstance(value, str) and len(value) > TEXT_CHARS_SHOWN:
            shown[column] = value[:TEXT_CHARS_SHOWN] + " [cut]"
            shown[f"{column}_chars"] = len(value)
            texts.append(column)
            continue
        if not isinstance(value, list):
            shown[column] = value
            continue
        shown[column] = _ordered(value)[:LIST_ITEMS_SHOWN]
        if len(value) > LIST_ITEMS_SHOWN:
            shown[f"{column}_total"] = len(value)
            cut.append(column)
    return shown, cut, texts


def page(
    entry: catalog.CatalogEntry,
    out: dict,
    rows: list[dict],
    *,
    offset: int = 0,
    expand: str | None = None,
) -> dict:
    """``run``'s line, within ``MAX_OUTPUT_CHARS``: long lists cut to their first items
    (with the exact ``<column>_total``), long texts cut (with ``<column>_chars``), and the
    rows from ``offset`` that fit. A page holds at least one row, so a single row still
    over the bound after those cuts is printed whole.
    ``row_count`` is the whole result's; ``more`` says how to get what is not shown."""
    if expand is not None:
        rows = _expanded(entry, rows, expand)
        out["expanded"] = expand
    if offset and offset >= len(rows):
        raise UsageError(f"--offset is past the last row: the result has {len(rows)} rows")
    out["columns"] = list(rows[0]) if rows else []
    out.update(rows=[], row_count=len(rows), offset=offset, shown_rows=0, next_offset=None)
    room = MAX_OUTPUT_CHARS - _PAGE_RESERVE_CHARS - _size(out)
    shown: list[dict] = []
    cut: list[str] = []
    texts: list[str] = []
    used = 0
    for row in rows[offset:]:
        row_shown, row_cut, row_texts = _shown(row)
        used += _size(row_shown) + 1
        if shown and used > room:
            break
        shown.append(row_shown)
        cut += [c for c in row_cut if c not in cut]
        texts += [c for c in row_texts if c not in texts]
    end = offset + len(shown)
    out.update(rows=shown, shown_rows=len(shown))
    more: list[str] = []
    if end < len(rows):
        out["next_offset"] = end
        more.append(
            f"Rows {offset + 1:,} to {end:,} of {len(rows):,} are shown: run the same "
            f"command with --offset {end} for the next rows."
        )
    elif offset:
        more.append(f"Rows {offset + 1:,} to {end:,} of {len(rows):,} are shown: the last rows.")
    if cut:
        more.append(
            f"A list of more than {LIST_ITEMS_SHOWN} items shows its first {LIST_ITEMS_SHOWN} "
            "and its exact length as <column>_total: run the same command with --expand "
            f"<column> for every item ({', '.join(cut)})."
        )
    if texts:
        more.append(
            f"A text of more than {TEXT_CHARS_SHOWN:,} characters shows its first "
            f"{TEXT_CHARS_SHOWN:,}, ending in [cut], and its length as <column>_chars "
            f"({', '.join(texts)})."
        )
    if more:
        out["more"] = more
    return out


def _cell(value: object, total: object = None) -> str:
    if isinstance(value, list):
        shown = [v for v in value if v is not None]
        value = ", ".join(str(v) for v in shown)
        if isinstance(total, int) and total > len(shown):
            value += f" (first {len(shown)} of {total:,})"
    return md_cell("" if value is None else value)


def to_markdown(command: str, out: dict) -> str:
    """The same result as Markdown, for a person reading the terminal."""
    if out["status"] != "ok":
        return f"Error: {out['message']}\n"
    if command == "list":
        lines = ["| Ref | Id | Question | Parameters |", "|---|---|---|---|"]
        lines += [
            f"| {e['ref']} | `{e['id']}` | {_cell(e['question'])} | {_cell(e['params'])} |"
            for e in out["entries"]
        ]
        return "\n".join(lines) + "\n"
    entry = catalog.get_entry(out["entry"])
    lines = [f"### {entry.ref}. {entry.title}", "", entry.question, ""]
    if command == "params":
        for p in out["params"]:
            line = f"- `{p['name']}` ({p['kind']}): {p['description']} Example `{p['example']}`."
            if "choices" in p:
                more = " (more not shown)" if p["truncated"] else ""
                line += f" Choices: {_cell(p['choices'][:20])}{more}"
            lines.append(line)
        return "\n".join(lines) + "\n"
    if not out["rows"]:
        return "\n".join(lines + [out["explanation"]]) + "\n"
    columns = out["columns"]
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("|" + "---|" * len(columns))
    lines += [
        "| " + " | ".join(_cell(r.get(c), r.get(f"{c}_total")) for c in columns) + " |"
        for r in out["rows"]
    ]
    if out["truncated"]:
        lines += ["", f"The entry stops at its first {out['max_rows']:,} rows."]
    lines += [f"\n{m}" for m in out.get("more", [])]
    return "\n".join(lines) + "\n"


def render(command: str, out: dict, fmt: str) -> str:
    """The text ``main`` prints for ``out``: one JSON line, or Markdown."""
    if fmt == "md":
        return to_markdown(command, out)
    return json.dumps(out, default=str, separators=(",", ":")) + "\n"


COMMANDS = {"list": cmd_list, "params": cmd_params, "run": cmd_run}


def _clean(args: argparse.Namespace, out: dict) -> None:
    """``--clean``: remove the job's CLI copy once the command has answered."""
    if not getattr(args, "clean", False) or not out.get("job_id"):
        return
    job_graph.remove_cli_dir(args.artifact_root, out["db"], out["job_id"])
    out["cleaned"] = True


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except UsageError as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, separators=(",", ":")))
        return 1
    fmt = getattr(args, "format", "json")
    violation = sandbox_violation(args) or pipeline_artifact_root_violation(
        getattr(args, "artifact_root", None)
    )
    if violation:
        out: dict = {"status": "error", "message": violation}
    else:
        try:
            out = COMMANDS[args.command](args)
            _clean(args, out)
        except (UsageError, ValueError) as exc:
            out = {"status": "error", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - this script must always print JSON
            out = {"status": "error", "message": f"{type(exc).__name__}: {exc}"}
    sys.stdout.write(render(args.command, out, fmt))
    return 0 if out["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
