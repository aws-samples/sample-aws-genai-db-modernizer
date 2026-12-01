#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Maintainer helpers for driving pull requests (#2645).

Each subcommand prints one JSON line (``{"command": ..., "status": ...}``) and exits 0
when it did what it was asked, 1 when it refused or failed, 2 on a usage error
(``watch-disk`` prints ``alert`` and exits 1 on low space, 2 on a large deleted file)::

    uv run python scripts/maint.py add-result --pr N --run e2e-llm --head SHA --note "pass (...)"
    uv run python scripts/maint.py enqueue --pr N
    uv run python scripts/maint.py slot status | take N BRANCH [--base REF | --existing] | free N [--force]
    uv run python scripts/maint.py smoke-pr --pr N
    uv run python scripts/maint.py land-stack PR:WORKTREE:MODULE [...]
    uv run python scripts/maint.py watch-disk [--once]

``add-result`` and ``enqueue`` read the PR body with ``ci/pr_evidence.py``'s own parser,
so they accept exactly what the PR Evidence check accepts. Environment:

* ``MODERNIZER_GH_REPO``: the GitHub repository (default the public one).
* ``MODERNIZER_GH_REMOTE``: the git remote that points at it (default ``origin``).
* ``MODERNIZER_SLOTS_DIR``: the folder that holds the worktree slots and their locks
  (default a ``wt`` folder next to the main clone); ``MODERNIZER_SLOT_COUNT`` (default 4).
* ``MODERNIZER_POST_MERGE_CMD``: a command ``enqueue`` runs after the merge, with the PR
  number as its last argument.
* ``smoke-pr`` passes the environment to the run unchanged: the AWS profile and Region
  come from it (``AWS_PROFILE``, ``AWS_REGION`` or ``AWS_DEFAULT_REGION``).

Headless pipeline runs never call this script (it has no entry in
``.claude/settings.ci.json``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess  # nosec B404 -- runs gh, git, uv and npm with argv lists, never a shell
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ci import needs_llm_run, pr_evidence  # noqa: E402

DEFAULT_GH_REPO = "aws-samples/sample-aws-genai-db-modernizer"
RUNS = pr_evidence.RUNS
GUARD = pr_evidence._REJECT
SERVICE_UNAVAILABLE = "ServiceUnavailable"
# Server processes whose data directory a local test run removes when it finishes.
_MYSQL_SERVERS = frozenset({"mysqld", "mariadbd"})
_SERVERS = _MYSQL_SERVERS | {"postgres"}


class Refused(Exception):
    """A precondition does not hold; nothing was changed."""

    def __init__(self, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.extra = extra


class Failed(Exception):
    """A step failed after work started."""

    def __init__(self, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.extra = extra


def _run(
    argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Every outside command goes through here (the tests' seam)."""
    return subprocess.run(  # nosec B603 -- argv list from this module, no shell
        argv, cwd=cwd, env=env, capture_output=True, text=True, check=False
    )


_sleep: Callable[[float], None] = time.sleep


def _must(argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    res = _run(argv, cwd, env)
    if res.returncode != 0:
        tail = (res.stderr or res.stdout or "").strip()[-300:]
        raise Failed(f"{' '.join(argv[:3])} failed (exit {res.returncode}): {tail}")
    return res.stdout


def gh_repo() -> str:
    repo = os.environ.get("MODERNIZER_GH_REPO", DEFAULT_GH_REPO)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or ".." in repo:
        raise Refused(f"MODERNIZER_GH_REPO is not owner/name: {repo!r}")
    return repo


def gh_remote() -> str:
    return os.environ.get("MODERNIZER_GH_REMOTE", "origin")


def _child_env() -> dict[str, str]:
    """The environment for a command run in another worktree: its own venv, not ours."""
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    return env


# ---------------------------------------------------------------------------
# add-result
# ---------------------------------------------------------------------------


def _check_note(run: str, note: str) -> None:
    if "\n" in note or "\r" in note:
        raise Refused("the note must be one line")
    hit = GUARD.search(note)
    if hit:
        raise Refused(
            f"the note holds the guard word {hit.group(0)!r}: the PR Evidence check reads "
            "the line as not a pass"
        )
    if not pr_evidence.is_pass(run, note):
        raise Refused(f"the note must begin with {pr_evidence.ACCEPTED_TEXT}")


def place_result(body: str, run: str, note: str, replace: bool = False) -> str:
    """``body`` with ``<run> result: <note>`` on the line after the last own-line
    ``<run>: required`` verdict that the check reads (outside fences, indented code and
    comments). With ``replace``, the run's existing result lines go; without it, an
    existing one is refused."""
    _check_note(run, note)
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    at: int | None = None
    for index, shown in pr_evidence.visible_lines(text):
        m = pr_evidence._VERDICT.match(shown)
        if m and m.group(1) == run and m.group(2) == "required":
            at = index
    if at is None:
        raise Refused(
            f"the body has no own-line '{run}: required' verdict outside code and comments"
        )
    existing: list[int] = []
    for index, shown in pr_evidence.visible_lines(text, keep_spans=True):
        exact = pr_evidence._RESULT.match(shown)
        loose = pr_evidence._LOOSE_RESULT.match(shown)
        if (exact and exact.group(1) == run) or (loose and loose.group(1).lower() == run):
            if lines[index].strip() != shown.strip():
                raise Refused(f"line {index + 1} mixes a result with a comment: edit it by hand")
            existing.append(index)
    if existing and not replace:
        raise Refused(
            f"the body already has a '{run} result' line: pass --replace to swap it",
            line=lines[existing[0]].strip(),
        )
    new = [f"{run} result: {note}" if i == at else None for i in range(len(lines))]
    out: list[str] = []
    for i, line in enumerate(lines):
        if i in existing:
            continue
        out.append(line)
        if new[i] is not None:
            out.append(new[i])  # type: ignore[arg-type]
    placed = "\n".join(out)
    if pr_evidence.stated_results(placed).get(run) != [note] or pr_evidence.near_miss_results(
        placed
    ).get(run):
        raise Failed("the placed line does not read back as the run's only result")
    return placed


def _pr_head_and_body(pr: int) -> tuple[str, str]:
    data = json.loads(
        _must(["gh", "pr", "view", str(pr), "-R", gh_repo(), "--json", "headRefOid,body"]),
        strict=False,
    )
    return data.get("headRefOid") or "", data.get("body") or ""


def _same_head(given: str, head: str) -> bool:
    return (
        len(given) >= 7 and re.fullmatch(r"[0-9a-f]+", given) is not None and head.startswith(given)
    )


def _write_body(pr: int, body: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(body)
        path = f.name
    try:
        _must(["gh", "pr", "edit", str(pr), "-R", gh_repo(), "--body-file", path])
    finally:
        os.unlink(path)


def cmd_add_result(args: argparse.Namespace) -> dict[str, Any]:
    _check_note(args.run, args.note)
    head, body = _pr_head_and_body(args.pr)
    if not _same_head(args.head.lower(), head):
        raise Refused(
            f"PR #{args.pr}'s head is {head[:12]}, not {args.head}: the run tested another head",
            pr_head=head,
        )
    new = place_result(body, args.run, args.note, args.replace)
    _write_body(args.pr, new)
    after, written = _pr_head_and_body(args.pr)
    if after != head:
        # The line would now stand for a head the run never tested: put the body back.
        _write_body(args.pr, body)
        raise Refused(
            f"PR #{args.pr}'s head moved to {after[:12]} while the line was written; "
            "the previous body is restored",
            pr_head=after,
            restored=True,
        )
    if pr_evidence.stated_results(written).get(args.run) != [args.note]:
        raise Failed("the PR body does not read back with the new result line")
    return {"pr": args.pr, "run": args.run, "head": head, "line": f"{args.run} result: {args.note}"}


# ---------------------------------------------------------------------------
# enqueue
# ---------------------------------------------------------------------------

_PR_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{pullRequest(number:$number){id state isInMergeQueue mergeStateStatus body}}}"
)
_ENQUEUE = (
    "mutation($id:ID!){enqueuePullRequest(input:{pullRequestId:$id})" "{mergeQueueEntry{position}}}"
)


def pr_state(pr: int) -> dict[str, Any]:
    owner, name = gh_repo().split("/")
    out = _must(
        ["gh", "api", "graphql", "-f", f"query={_PR_QUERY}", "-f", f"owner={owner}",
         "-f", f"name={name}", "-F", f"number={pr}"]
    )  # fmt: skip
    data = json.loads(out, strict=False)
    pull = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pull:
        raise Failed(f"PR #{pr} not found in {gh_repo()}")
    return dict(pull)


def required_checks(pr: int) -> tuple[str, list[str]]:
    """``pass``, ``fail`` or ``pending``, and the names of the failing checks."""
    res = _run(
        ["gh", "pr", "checks", str(pr), "-R", gh_repo(), "--required", "--json", "bucket,name"]
    )
    try:
        rows = json.loads(res.stdout or "[]", strict=False)
    except json.JSONDecodeError:
        return "pending", []
    bad = [r.get("name", "?") for r in rows if r.get("bucket") in ("fail", "cancel")]
    if bad:
        return "fail", bad
    if rows and all(r.get("bucket") in ("pass", "skipping") for r in rows):
        return "pass", []
    return "pending", []


# What claims.resolve reads in a checkout: pytest's settings and the test files.
_CLAIM_TREE = ("pyproject.toml", "tests", "src/ui/src")


def pr_changes(pr: int, into: Path) -> list[str]:
    """The PR's changed paths against main (as ``ci/needs_llm_run.py`` diffs them), with
    the PR head's test tree exported into ``into`` for the Claims check."""
    clone, remote = main_clone(), gh_remote()
    ref = f"refs/maint/enqueue/{pr}"
    git = ["git", "-C", str(clone)]
    _must([*git, "fetch", "-q", remote, f"+pull/{pr}/head:{ref}",
           f"+refs/heads/main:refs/remotes/{remote}/main"])  # fmt: skip
    try:
        out = _must([*git, "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames",
                     "-z", f"{remote}/main...{ref}"])  # fmt: skip
        changed = [p for p in out.split("\0") if p]
        _export(git, ref, into)
    finally:
        _run([*git, "update-ref", "-d", ref])
    return changed


def _export(git: list[str], ref: str, into: Path) -> None:
    """Write the ref's ``_CLAIM_TREE`` paths under ``into``: files through ``git show``,
    folders read into a scratch index that git checks out with ``into`` as its prefix."""
    listing = _must([*git, "ls-tree", ref, "--", *_CLAIM_TREE])
    env = {**os.environ, "GIT_INDEX_FILE": str(into / ".maint-index")}
    folders = []
    for row in listing.splitlines():
        meta, _, path = row.partition("\t")
        kind = meta.split()[1] if len(meta.split()) > 1 else ""
        if kind == "blob":
            (into / path).parent.mkdir(parents=True, exist_ok=True)
            (into / path).write_text(_must([*git, "show", f"{ref}:{path}"]), encoding="utf-8")
        elif kind == "tree":
            folders.append(path)
    if not folders:
        return
    _must([*git, "read-tree", "--empty"], env=env)
    for path in folders:
        _must([*git, "read-tree", f"--prefix={path}/", f"{ref}:{path}"], env=env)
    _must([*git, "checkout-index", "-a", f"--prefix={into}/"], env=env)
    (into / ".maint-index").unlink(missing_ok=True)


def result_problems(body: str, changed: list[str], root: Path) -> list[str]:
    """What the merge queue's PR Evidence results job would fail on: the verdict from the
    diff, every required run's result line, and the Claims table."""
    verdict = needs_llm_run.verdict(changed)
    return pr_evidence.check(body, verdict, require_results=True) + pr_evidence.check_claims(
        body, changed, root
    )


def _queue_problems(pr: int, body: str) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="maint-enqueue-") as tmp:
        return result_problems(body, pr_changes(pr, Path(tmp)), Path(tmp))


def _post_merge(pr: int) -> dict[str, Any]:
    cmd = os.environ.get("MODERNIZER_POST_MERGE_CMD", "").strip()
    if not cmd:
        return {}
    try:
        res = _run([*shlex.split(cmd), str(pr)])
    except (ValueError, OSError) as exc:
        raise Failed(
            f"PR #{pr} merged; MODERNIZER_POST_MERGE_CMD could not run: {exc}", merged=True
        ) from None
    return {"post_merge_exit": res.returncode}


def enqueue_and_wait(pr: int, interval: float, check_polls: int, merge_polls: int) -> dict:
    queued = False
    last_error = ""
    for _ in range(check_polls):
        st = pr_state(pr)
        if st["state"] == "MERGED":
            return {"pr": pr, "merged": True, **_post_merge(pr)}
        if st["state"] == "CLOSED":
            raise Failed(f"PR #{pr} is closed")
        if st.get("isInMergeQueue"):
            queued = True
            break
        if st.get("mergeStateStatus") == "DIRTY":
            raise Failed(f"PR #{pr} conflicts with its base")
        checks, bad = required_checks(pr)
        if checks == "fail":
            raise Failed(f"required checks failed: {', '.join(bad)}", failed=bad)
        if checks == "pass":
            problems = _queue_problems(pr, st.get("body") or "")
            if problems:
                raise Refused(
                    f"the merge queue would dequeue PR #{pr}: {problems[0]}", problems=problems
                )
            res = _run(["gh", "api", "graphql", "-f", f"query={_ENQUEUE}", "-f", f"id={st['id']}"])
            if res.returncode == 0 or "already in the queue" in (res.stderr + res.stdout):
                queued = True
                break
            last_error = (res.stderr or res.stdout).strip()[-300:]
        _sleep(interval)
    if not queued:
        raise Failed(f"PR #{pr} was never enqueued{': ' + last_error if last_error else ''}")
    misses = 0
    for _ in range(merge_polls):
        _sleep(interval)
        st = pr_state(pr)
        if st["state"] == "MERGED":
            return {"pr": pr, "merged": True, **_post_merge(pr)}
        if st["state"] == "CLOSED":
            raise Failed(f"PR #{pr} was closed in the queue")
        misses = 0 if st.get("isInMergeQueue") else misses + 1
        if misses >= 2:
            raise Failed(f"PR #{pr} was removed from the merge queue: read its failing check")
    raise Failed(f"PR #{pr} did not merge in time")


def cmd_enqueue(args: argparse.Namespace) -> dict[str, Any]:
    out = enqueue_and_wait(args.pr, args.interval, args.check_polls, args.merge_polls)
    if out.get("post_merge_exit", 0) != 0:
        raise Failed("the post-merge command failed", **out)
    return out


# ---------------------------------------------------------------------------
# slot
# ---------------------------------------------------------------------------


def main_clone() -> Path:
    """The main clone (the worktrees' common repository), wherever this runs from."""
    common = _must(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=REPO
    ).strip()
    return Path(common).parent


def slots_dir() -> Path:
    env = os.environ.get("MODERNIZER_SLOTS_DIR")
    return Path(env).expanduser() if env else main_clone().parent / "wt"


def _slot_count() -> int:
    try:
        return max(1, int(os.environ.get("MODERNIZER_SLOT_COUNT", "4")))
    except ValueError:
        return 4


def _slot(n: int) -> tuple[Path, Path]:
    if not 1 <= n <= _slot_count():
        raise Refused(f"slot {n} is not between 1 and {_slot_count()}")
    root = slots_dir()
    return root / f"slot-{n}", root / f".lock-{n}"


def _holder(lock: Path, name: str) -> str | None:
    try:
        return (lock / name).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def sync_deps(tree: Path) -> list[str]:
    """``uv sync`` (and the AWS Transform SDK when the tree lists it); ``npm ci`` only
    when ``src/ui/package-lock.json`` differs from the one last installed."""
    env = _child_env()
    done = ["uv sync"]
    _must(["uv", "sync", "-q", "--extra", "dev", "--extra", "e2e", "--extra", "docs"], tree, env)
    sdk = tree / "src" / "atx_orchestrator" / "requirements-sdk.txt"
    if sdk.is_file():
        _must(["uv", "pip", "install", "-q", "-r", str(sdk)], tree, env)
        done.append("sdk")
    lockfile = tree / "src" / "ui" / "package-lock.json"
    if lockfile.is_file():
        want = hashlib.sha256(lockfile.read_bytes()).hexdigest()
        stamp = tree / "src" / "ui" / "node_modules" / ".lock-sha"
        if not stamp.is_file() or stamp.read_text(encoding="utf-8").strip() != want:
            _must(["npm", "ci", "--silent", "--no-audit", "--no-fund"], lockfile.parent, env)
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(want, encoding="utf-8")
            done.append("npm ci")
    return done


def _short_head(tree: Path) -> str:
    return _must(["git", "-C", str(tree), "rev-parse", "--short", "HEAD"]).strip()


def slot_status() -> dict[str, Any]:
    rows = []
    for n in range(1, _slot_count() + 1):
        tree, lock = _slot(n)
        if not tree.is_dir():
            rows.append({"slot": n, "path": str(tree), "missing": True})
            continue
        branch = _run(["git", "-C", str(tree), "branch", "--show-current"]).stdout.strip()
        rows.append(
            {
                "slot": n,
                "path": str(tree),
                "missing": False,
                "branch": branch or None,
                "busy": lock.is_dir(),
                "holder": _holder(lock, "branch"),
            }
        )
    return {"slots": rows}


def _discard(tree: Path) -> list[str]:
    """Reset the worktree to its HEAD and remove untracked files; returns what was
    discarded (``git status --porcelain`` lines), so the JSON line can name it."""
    git = ["git", "-C", str(tree)]
    lost = [ln for ln in _must([*git, "status", "--porcelain"]).splitlines() if ln.strip()]
    _must([*git, "reset", "-q", "--hard"])
    _must([*git, "clean", "-fdq"])
    return lost


def slot_take(n: int, branch: str, base: str | None, existing: bool) -> dict[str, Any]:
    tree, lock = _slot(n)
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock.mkdir()
    except FileExistsError:
        raise Refused(f"slot-{n} is busy", holder=_holder(lock, "branch")) from None
    try:
        (lock / "branch").write_text(branch, encoding="utf-8")
        if not tree.is_dir():
            raise Failed(f"{tree} is not a worktree: add it once with git worktree add --detach")
        remote = gh_remote()
        _must(["git", "-C", str(tree), "fetch", "-q", remote])
        discarded = _discard(tree)
        start = f"{remote}/{branch}" if existing else (base or f"{remote}/main")
        _must(["git", "-C", str(tree), "switch", "-q", "-C", branch, start])
        synced = sync_deps(tree)
    except (Failed, OSError) as exc:
        shutil.rmtree(lock, ignore_errors=True)
        reason = exc.reason if isinstance(exc, Failed) else str(exc)
        raise Failed(f"slot-{n}: take failed: {reason}", lock_released=True) from None
    return {
        "slot": n,
        "branch": branch,
        "head": _short_head(tree),
        "synced": synced,
        "discarded": discarded,
    }


def slot_free(n: int, force: bool = False) -> dict[str, Any]:
    tree, lock = _slot(n)
    if not lock.is_dir():
        raise Refused(f"slot-{n} is not taken: nothing to free")
    holder = _holder(lock, "branch")
    current = _run(["git", "-C", str(tree), "branch", "--show-current"]).stdout.strip()
    if holder != current and not force:
        raise Refused(
            f"slot-{n} is held for {holder!r} but is on {current or 'a detached HEAD'!r}: "
            "pass --force to free it anyway",
            holder=holder,
            branch=current or None,
        )
    remote = gh_remote()
    _must(["git", "-C", str(tree), "fetch", "-q", remote])
    discarded = _discard(tree)
    _must(["git", "-C", str(tree), "switch", "-q", "--detach", f"{remote}/main"])
    shutil.rmtree(lock, ignore_errors=True)
    return {"slot": n, "head": _short_head(tree), "discarded": discarded}


def cmd_slot(args: argparse.Namespace) -> dict[str, Any]:
    if args.action == "status":
        return slot_status()
    if args.action == "take":
        return slot_take(args.n, args.branch, args.base, args.existing)
    return slot_free(args.n, args.force)


# ---------------------------------------------------------------------------
# smoke-pr
# ---------------------------------------------------------------------------


def _assessment_input(tree: Path) -> Path:
    """The wordpress sample, unzipped, with its sample routine set (as e2e-llm uses it)."""
    into = tree / ".smoke-in"
    shutil.rmtree(into, ignore_errors=True)
    into.mkdir()
    with zipfile.ZipFile(tree / "docs" / "examples" / "wordpress" / "wordpress.zip") as z:
        z.extractall(into)  # nosec B202 -- the repository's own sample archive
    found = sorted(into.glob("*.json"))
    if not found:
        raise Failed("the wordpress sample holds no collection JSON")
    _must(
        ["uv", "run", "python", "ci/llm/sample_routines.py", str(found[0]), "wordpress"],
        tree,
        _child_env(),
    )
    return found[0]


def smoke_pr(pr: int, attempts: int, wait: float) -> dict[str, Any]:
    if not (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")):
        raise Refused("set AWS_REGION (and AWS_PROFILE if needed) in the environment")
    root = slots_dir()
    lock = root / ".lock-smoke"
    root.mkdir(parents=True, exist_ok=True)
    try:
        lock.mkdir()
    except FileExistsError:
        raise Refused("another smoke is running", holder=_holder(lock, "pr")) from None
    ref = f"refs/maint/smoke/{pr}"
    clone: Path | None = None
    try:
        (lock / "pr").write_text(str(pr), encoding="utf-8")
        clone = main_clone()
        _must(["git", "-C", str(clone), "fetch", "-q", gh_remote(), f"+pull/{pr}/head:{ref}"])
        tree = root / "smoke"
        if not tree.is_dir():
            _must(["git", "-C", str(clone), "worktree", "add", "-q", "--detach", str(tree), ref])
        _must(["git", "-C", str(tree), "switch", "-q", "--detach", ref])
        _must(["git", "-C", str(tree), "clean", "-fdq"])
        head = _must(["git", "-C", str(tree), "rev-parse", "HEAD"]).strip()
        _must(["uv", "sync", "-q", "--extra", "dev"], tree, _child_env())
        collection = _assessment_input(tree)
        status_file = tree / ".smoke-status.jsonl"
        run = ["uv", "run", "python", "scripts/run_assessment.py", "--file", str(collection),
               "--all", "-y", "--llm-mode=bedrock"]  # fmt: skip
        tried = 0
        for tried in range(1, attempts + 1):
            res = _run(run, tree, _child_env())
            status_file.write_text(res.stdout + res.stderr, encoding="utf-8")
            if res.returncode == 0:
                break
            if SERVICE_UNAVAILABLE not in res.stdout + res.stderr or tried == attempts:
                break
            _sleep(wait)
        check = _run(
            ["uv", "run", "python", "ci/bedrock_smoke.py", str(status_file)], tree, _child_env()
        )
        out = {
            "pr": pr,
            "head": head,
            "attempts": tried,
            "result": "pass" if check.returncode == 0 else "fail",
            "check": (check.stdout + check.stderr).strip()[-500:],
        }
    finally:
        if clone is not None:
            _run(["git", "-C", str(clone), "update-ref", "-d", ref])
        shutil.rmtree(lock, ignore_errors=True)
    if out["result"] != "pass":
        raise Failed("the Bedrock smoke did not pass", **out)
    return out


def cmd_smoke_pr(args: argparse.Namespace) -> dict[str, Any]:
    return smoke_pr(args.pr, args.attempts, args.wait)


# ---------------------------------------------------------------------------
# land-stack
# ---------------------------------------------------------------------------


_CONTRACT_DIRS = ("src/contracts", "tests/contract")
# What scripts/resolve_contract_versions.py writes: the contracts (and the pending files it
# deletes) and the two snapshots. Nothing else goes into the amended commit.
RESOLVER_WRITES = (
    "src/contracts",
    "tests/contract/schema_snapshot.json",
    "tests/contract/value_set_snapshot.json",
)


def _lock_root() -> Path:
    return Path(tempfile.gettempdir())


_SPEC = re.compile(r"(\d+):(.+):([\w.-]+)")


def _parse_spec(spec: str) -> tuple[int, Path, str]:
    m = _SPEC.fullmatch(spec)
    if not m:
        raise Refused(f"not PR:WORKTREE:MODULE: {spec!r}")
    return int(m.group(1)), Path(m.group(2)).expanduser(), m.group(3)


def _lock(path: Path, polls: int, interval: float) -> None:
    for _ in range(polls):
        try:
            path.mkdir()
            return
        except FileExistsError:
            _sleep(interval)
    raise Failed(f"{path} stayed locked")


def land_one(pr: int, tree: Path, module: str, interval: float) -> dict[str, Any]:
    for _ in range(60):
        st = pr_state(pr)
        if st["state"] == "MERGED":
            return {"pr": pr, "outcome": "already merged"}
        if st["state"] == "OPEN" and not st.get("isInMergeQueue"):
            break
        _sleep(interval)
    else:
        raise Failed(f"PR #{pr} stayed in the merge queue")
    lock = _lock_root() / f"maint-contract-lock-{module}"
    _lock(lock, 120, interval / 2)
    try:
        git = ["git", "-C", str(tree)]
        # Leftover resolve output from an earlier run is regenerated below; say what goes.
        status = _must([*git, "status", "--porcelain", "--", *_CONTRACT_DIRS])
        discarded = [ln for ln in status.splitlines() if ln.strip()]
        _run([*git, "reset", "-q"])
        _run([*git, "checkout", "-q", "--", *_CONTRACT_DIRS])
        try:
            return {**_land_rebased(pr, tree, interval), "discarded": discarded}
        except Failed as exc:
            exc.extra["discarded"] = discarded
            raise
    finally:
        shutil.rmtree(lock, ignore_errors=True)


def _land_rebased(pr: int, tree: Path, interval: float) -> dict[str, Any]:
    remote = gh_remote()
    git = ["git", "-C", str(tree)]
    _must([*git, "fetch", "-q", remote])
    if _run([*git, "rebase", "-q", f"{remote}/main"]).returncode != 0:
        _run([*git, "rebase", "--abort"])
        raise Failed(f"PR #{pr}: the rebase onto {remote}/main conflicts")
    env = _child_env()
    _must(["uv", "run", "python", "scripts/resolve_contract_versions.py",
           "--base", f"{remote}/main"], tree, env)  # fmt: skip
    _must([*git, "add", "-A", "--", *RESOLVER_WRITES])
    _must([*git, "commit", "-q", "--amend", "--no-edit"])  # hooks run
    _must(["uv", "run", "python", "scripts/resolve_contract_versions.py", "--check",
           "--refuse-pending-major"], tree, env)  # fmt: skip
    upstream = _must([*git, "rev-parse", "--abbrev-ref", "@{u}"]).strip()
    branch = upstream.split("/", 1)[1] if upstream.startswith(f"{remote}/") else upstream
    _must([*git, "push", "-q", "--force-with-lease", remote, f"HEAD:{branch}"])
    head = _must([*git, "rev-parse", "HEAD"]).strip()
    landed = _must([*git, "ls-remote", remote, branch]).split()
    if not landed or landed[0] != head:
        raise Failed(f"PR #{pr}: the push did not land")
    merged = enqueue_and_wait(pr, interval, 150, 180)
    if merged.get("post_merge_exit", 0) != 0:
        raise Failed(f"PR #{pr}: the post-merge command failed")
    return {"pr": pr, "outcome": "merged", "head": head}


def cmd_land_stack(args: argparse.Namespace) -> dict[str, Any]:
    specs = [_parse_spec(s) for s in args.specs]
    done: list[dict[str, Any]] = []
    for pr, tree, module in specs:
        try:
            done.append(land_one(pr, tree, module, args.interval))
        except (Failed, Refused) as exc:
            done.append({"pr": pr, "outcome": "stopped", "reason": exc.reason, **exc.extra})
            raise Failed(f"stopped at PR #{pr}: {exc.reason}", prs=done) from None
    return {"prs": done}


# ---------------------------------------------------------------------------
# watch-disk
# ---------------------------------------------------------------------------


def default_disk_path() -> str:
    """The volume local runs write to: macOS keeps user data on the Data volume."""
    if sys.platform == "darwin" and os.path.isdir("/System/Volumes/Data"):
        return "/System/Volumes/Data"
    return "/"


def _free_bytes(path: str) -> int:
    return shutil.disk_usage(path).free


def _deleted_open_files() -> list[tuple[str, int, int]]:
    """``(command, size, pid)`` for every open file with no link left (``lsof +L1``)."""
    if not shutil.which("lsof"):
        return []
    res = _run(["lsof", "-nP", "+L1"])
    rows = []
    for line in res.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 9 and parts[1].isdigit() and parts[6].isdigit():
            rows.append((parts[0], int(parts[6]), int(parts[1])))
    return rows


def _proc_argv(pid: int) -> list[str] | None:
    """The process's exact argv from ``/proc`` (Linux), else None."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    args = raw.decode("utf-8", "surrogateescape").split("\0")
    return args[:-1] if args and args[-1] == "" else args or None


def _proc_cwd(pid: int) -> str | None:
    """The process's working directory: ``/proc/<pid>/cwd`` (Linux) or ``lsof`` (macOS)."""
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        pass
    if not shutil.which("lsof"):
        return None
    res = _run(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"])
    names = [ln[1:] for ln in res.stdout.splitlines() if ln.startswith("n")]
    return names[0] if res.returncode == 0 and len(names) == 1 and names[0] else None


def _db_servers() -> list[tuple[int, list[str] | None, bool, str]]:
    """``(pid, argv, exact, command)`` for each local MySQL, MariaDB or PostgreSQL server.
    ``exact`` is True when argv comes from ``/proc``; otherwise it is ``shlex`` over the
    ``ps`` line, which has lost the original quoting (None when that does not parse)."""
    res = _run(["ps", "-eo", "pid=,command="])
    found: list[tuple[int, list[str] | None, bool, str]] = []
    for line in res.stdout.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        command = command.strip()
        if not pid_text.isdigit() or os.path.basename(command.split(" ", 1)[0]) not in _SERVERS:
            continue
        pid = int(pid_text)
        argv = _proc_argv(pid)
        if argv:
            found.append((pid, argv, True, command))
            continue
        try:
            found.append((pid, shlex.split(command), False, command))
        except ValueError:
            found.append((pid, None, False, command))
    return found


def data_dir_option(argv: list[str]) -> tuple[str | None, str | None, int]:
    """``(value, doubt, index)``: the server's data-dir option and the index of the token
    that held it. mysqld and mariadbd: ``--datadir=X`` or ``--datadir X`` (their ``-D`` is
    ``--daemonize``). postgres: ``-D X``, ``-DX``, ``--pgdata=X`` or ``--pgdata X``.
    ``value`` is None with no option (``doubt`` None) or when it is unclear (``doubt``
    says why)."""
    name = os.path.basename(argv[0]) if argv else ""
    found: list[tuple[str, int]] = []
    i = 1
    while i < len(argv):
        a = argv[i]
        if name in _MYSQL_SERVERS:
            long, short = "--datadir", None
        else:
            long, short = "--pgdata", "-D"
        if a.startswith(long + "="):
            found.append((a[len(long) + 1 :], i))
        elif a == long or (short and a == short):
            if i + 1 >= len(argv):
                return None, f"{a} has no value", i
            found.append((argv[i + 1], i + 1))
            i += 1
        elif short and a.startswith(short) and not a.startswith("--"):
            found.append((a[len(short) :], i))
        i += 1
    if not found:
        return None, None, 0
    if len({v for v, _ in found}) > 1:
        return None, "several data-dir options", 0
    value, at = found[-1]
    if not value:
        return None, "an empty data-dir option", at
    return value, None, at


def judge_server(
    pid: int, argv: list[str] | None, exact: bool, command: str = ""
) -> tuple[str, str]:
    """``("stop", dir)`` when the server's data directory is certainly gone,
    ``("keep", dir)`` when it is there or the server names none, ``("unsure", why)``."""
    if argv is None:
        return "unsure", "the command line does not parse"
    value, doubt, at = data_dir_option(argv)
    if doubt:
        return "unsure", doubt
    if value is None:
        return "keep", ""
    if not exact:
        # ps prints argv joined by spaces: quotes, or a word after the value that is not
        # an option, may be part of a path ps cannot show as one.
        if any(q in (command or " ".join(argv)) for q in "\"'\\"):
            return "unsure", "ps shows quotes in the command line"
        if at + 1 < len(argv) and not argv[at + 1].startswith("-"):
            return "unsure", f"the data dir may contain a space ({value} {argv[at + 1]})"
    path = value
    if not os.path.isabs(path):
        cwd = _proc_cwd(pid)
        if not cwd:
            return "unsure", f"relative data dir {value} and the server's cwd is unknown"
        path = os.path.join(cwd, value)
    return ("keep", path) if os.path.lexists(path) else ("stop", path)


def _stop(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(5):
            _sleep(1)
            os.kill(pid, 0)
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return


def watch_round(path: str, min_free: float, max_deleted: float) -> dict[str, Any]:
    stopped: list[dict[str, Any]] = []
    unsure: list[dict[str, Any]] = []
    for pid, argv, exact, command in _db_servers():
        verdict, detail = judge_server(pid, argv, exact, command)
        if verdict == "stop":
            print(f"watch-disk: stopping pid {pid}, its data dir {detail} is gone", file=sys.stderr)
            _stop(pid)
            stopped.append({"pid": pid, "data_dir": detail})
        elif verdict == "unsure":
            unsure.append({"pid": pid, "reason": detail, "command": command[:200]})
    free = _free_bytes(path)
    big = [
        {"command": c, "pid": p, "gb": round(s / 1024**3, 1)}
        for c, s, p in _deleted_open_files()
        if s > max_deleted * 1024**3
    ]
    out: dict[str, Any] = {
        "free_gb": round(free / 1024**3, 1),
        "stopped": stopped,
        "left_alone": unsure,
    }
    if free < min_free * 1024**3:
        out.update(alert="low_free_space", code=1)
    elif big:
        out.update(alert="deleted_open_file", code=2, files=big)
    return out


def cmd_watch_disk(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    path = args.path or default_disk_path()
    stopped: list[dict[str, Any]] = []
    while True:
        rnd = watch_round(path, args.min_free_gb, args.max_deleted_gb)
        stopped += rnd.pop("stopped")
        if "alert" in rnd:
            code = rnd.pop("code")
            reason = rnd.pop("alert")
            return code, {
                "status": "alert",
                "reason": reason,
                "path": path,
                "stopped": stopped,
                **rnd,
            }
        if args.once:
            return 0, {"status": "ok", "path": path, "stopped": stopped, **rnd}
        _sleep(args.interval)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # one JSON line, even for a usage error
        raise SystemExit(json.dumps({"command": self.prog, "status": "error", "reason": message}))


def _parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="maint", description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    p = sub.add_parser("add-result", help="write a run's result line into the PR body")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--run", choices=RUNS, required=True)
    p.add_argument("--head", required=True, help="the head SHA the run tested")
    p.add_argument("--note", required=True, help="the text after 'result: ', e.g. 'pass (...)'")
    p.add_argument("--replace", action="store_true", help="swap an existing result line")

    p = sub.add_parser("enqueue", help="wait for required checks, enqueue, wait for the merge")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--interval", type=float, default=60)
    p.add_argument("--check-polls", type=int, default=150)
    p.add_argument("--merge-polls", type=int, default=180)

    p = sub.add_parser("slot", help="fixed worktree slots")
    acts = p.add_subparsers(dest="action", required=True, parser_class=_Parser)
    acts.add_parser("status")
    t = acts.add_parser("take")
    t.add_argument("n", type=int)
    t.add_argument("branch")
    g = t.add_mutually_exclusive_group()
    g.add_argument("--base", help="start a new branch here (default <remote>/main)")
    g.add_argument("--existing", action="store_true", help="check out <remote>/<branch>")
    f = acts.add_parser("free")
    f.add_argument("n", type=int)
    f.add_argument("--force", action="store_true", help="free a slot held for another branch")

    p = sub.add_parser("smoke-pr", help="the Bedrock smoke on a PR head")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--attempts", type=int, default=3)
    p.add_argument("--wait", type=float, default=120)

    p = sub.add_parser("land-stack", help="rebase, resolve contracts, push, enqueue, one at a time")
    p.add_argument("specs", nargs="+", metavar="PR:WORKTREE:MODULE")
    p.add_argument("--interval", type=float, default=60)

    p = sub.add_parser("watch-disk", help="stop orphaned test servers; exit on a disk alert")
    p.add_argument("--once", action="store_true")
    p.add_argument("--interval", type=float, default=60)
    p.add_argument("--min-free-gb", type=float, default=50)
    p.add_argument("--max-deleted-gb", type=float, default=5)
    p.add_argument("--path", help="the volume to watch (default the data volume)")
    return ap


COMMANDS: dict[str, Callable[[argparse.Namespace], dict[str, Any]]] = {
    "add-result": cmd_add_result,
    "enqueue": cmd_enqueue,
    "slot": cmd_slot,
    "smoke-pr": cmd_smoke_pr,
    "land-stack": cmd_land_stack,
}


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        if args.cmd == "land-stack":
            for spec in args.specs:
                if not _SPEC.fullmatch(spec):
                    raise SystemExit(
                        json.dumps(
                            {"command": "land-stack", "status": "error",
                             "reason": f"not PR:WORKTREE:MODULE: {spec!r}"}
                        )  # fmt: skip
                    )
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(exc.code)
            return 2
        raise
    try:
        if args.cmd == "watch-disk":
            code, out = cmd_watch_disk(args)
            print(json.dumps({"command": args.cmd, **out}))
            return code
        result = COMMANDS[args.cmd](args)
        print(json.dumps({"command": args.cmd, "status": "ok", **result}))
        return 0
    except Refused as exc:
        print(
            json.dumps(
                {"command": args.cmd, "status": "refused", "reason": exc.reason, **exc.extra}
            )
        )
    except Failed as exc:
        print(
            json.dumps({"command": args.cmd, "status": "error", "reason": exc.reason, **exc.extra})
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
