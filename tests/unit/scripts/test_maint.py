# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The maintainer CLI, ``scripts/maint.py`` (#2645).

Every outside call goes through ``maint._run`` (and every wait through ``maint._sleep``),
so these tests answer ``gh`` from a fake and run ``git`` for real in scratch
repositories under ``tmp_path``: no network, no AWS, no real pull request.
"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 -- builds scratch git repositories with fixed argv
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

from ci import claims, needs_llm_run, pr_evidence
from scripts import maint

ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
HEAD = "a" * 40
OTHER = "b" * 40

Handler = Callable[[list[str], Path | None], "tuple[int, str, str] | None"]


class Fake:
    """Records every ``_run`` call and answers it from the handlers, in order; a call no
    handler answers runs for real (``git`` in a scratch repository)."""

    def __init__(self, *handlers: Handler) -> None:
        self.handlers = list(handlers)
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        for handler in self.handlers:
            answer = handler(list(argv), cwd)
            if answer is not None:
                rc, out, err = answer
                return subprocess.CompletedProcess(argv, rc, out, err)
        if argv[0] != "git":
            raise AssertionError(f"unexpected call {argv}")
        return subprocess.run(  # nosec B603 B607 -- git in a scratch repository
            argv, cwd=cwd, capture_output=True, text=True, check=False, env=env
        )

    def ran(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


def _cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    rc = maint.main(list(argv))
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(lines) == 1, lines
    return rc, json.loads(lines[0])


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(maint, "_sleep", waits.append)
    monkeypatch.delenv("MODERNIZER_POST_MERGE_CMD", raising=False)
    monkeypatch.delenv("MODERNIZER_GH_REPO", raising=False)
    monkeypatch.delenv("MODERNIZER_GH_REMOTE", raising=False)
    return waits


@pytest.fixture(autouse=True)
def diff(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The PR's changed paths ``enqueue`` judges the body against (``maint.pr_changes``
    fetches them from the PR head; its own test runs it on a scratch repository)."""
    paths = ["scripts/maint.py"]  # no run needed for this diff
    monkeypatch.setattr(maint, "pr_changes", lambda pr, into: list(paths))
    return paths


# ---------------------------------------------------------------------------
# add-result
# ---------------------------------------------------------------------------


def _evidence_body(*evidence: str) -> str:
    """The PR template, filled in, with ``evidence`` lines after its Evidence comment."""
    head, rest = TEMPLATE.split("## Checklist", 1)
    return head.rstrip("\n") + "\n\n" + "\n".join(evidence) + "\n\n## Checklist" + rest


class _PrView:
    """``gh pr view`` and ``gh pr edit`` on one PR; ``state["body"]`` is its body."""

    def __init__(self, body: str, head: str = HEAD) -> None:
        self.head = head
        self.state = {"body": body}

    def __call__(self, argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps({"headRefOid": self.head, "body": self.state["body"]}), ""
        if argv[:3] == ["gh", "pr", "edit"]:
            path = Path(argv[argv.index("--body-file") + 1])
            self.state["body"] = path.read_text(encoding="utf-8")
            return 0, "", ""
        return None


def _pr_view(body: str, head: str = HEAD) -> _PrView:
    return _PrView(body, head)


def _check_cli(tmp_path: Path, body: str, monkeypatch: pytest.MonkeyPatch, changed: list[str]):
    """Run ``ci/pr_evidence.py check`` on ``body`` with ``changed`` as the diff."""
    monkeypatch.setattr(needs_llm_run, "changed_paths", lambda base: changed)
    f = tmp_path / "body.md"
    f.write_text(body, encoding="utf-8")
    return pr_evidence.main(["check", "--body-file", str(f)])


def test_add_result_writes_after_the_verdict_and_the_check_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body("e2e-llm: required", "bedrock-smoke: not required")
    view = _pr_view(body)
    monkeypatch.setattr(maint, "_run", Fake(view))
    rc, out = _cli(
        capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD[:8],
        "--note", "pass (judge 3.9, $3.74)",
    )  # fmt: skip
    assert (rc, out["status"]) == (0, "ok"), out
    new = view.state["body"]
    lines = new.split("\n")
    i = lines.index("e2e-llm: required")
    assert lines[i + 1] == "e2e-llm result: pass (judge 3.9, $3.74)"
    assert pr_evidence.stated_results(new) == {"e2e-llm": ["pass (judge 3.9, $3.74)"]}
    capsys.readouterr()
    assert _check_cli(tmp_path, new, monkeypatch, ["ci/e2e-llm.sh"]) == 0
    assert "pending" not in capsys.readouterr().out


def test_add_result_skips_verdicts_in_a_fence_and_a_comment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The template's comment holds a verdict example; a fence below the real verdict
    holds another. The line goes after the real one, never inside either."""
    body = _evidence_body(
        "e2e-llm: required",
        "bedrock-smoke: not required",
        "",
        "```text",
        "e2e-llm: required",
        "```",
        "<!--",
        "e2e-llm: required",
        "-->",
    )
    assert "e2e-llm: required | nightly" in body  # the template's own comment example
    view = _pr_view(body)
    monkeypatch.setattr(maint, "_run", Fake(view))
    rc, out = _cli(
        capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD, "--note", "pass"
    )
    assert rc == 0, out
    lines = view.state["body"].split("\n")
    at = lines.index("e2e-llm result: pass")
    assert lines[at - 1] == "e2e-llm: required"
    assert lines[at + 1] == "bedrock-smoke: not required"
    assert lines.count("e2e-llm result: pass") == 1


def test_add_result_goes_after_the_last_of_two_verdict_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body(
        "- e2e-llm: required", "", "### Evidence (rerun)", "", "e2e-llm: required", "tail"
    )
    view = _pr_view(body)
    monkeypatch.setattr(maint, "_run", Fake(view))
    rc, _ = _cli(
        capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD, "--note", "pass"
    )
    assert rc == 0
    lines = view.state["body"].split("\n")
    assert lines[lines.index("tail") - 1] == "e2e-llm result: pass"
    assert lines[lines.index("tail") - 2] == "e2e-llm: required"


def test_add_result_refuses_a_missing_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the template's comment and a fence name the verdict: nothing is written."""
    body = _evidence_body("```", "bedrock-smoke: required", "```", "bedrock-smoke: nightly")
    fake = Fake(_pr_view(body))
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(
        capsys, "add-result", "--pr", "7", "--run", "bedrock-smoke", "--head", HEAD,
        "--note", "pass (errors: [])",
    )  # fmt: skip
    assert (rc, out["status"]) == (1, "refused")
    assert "bedrock-smoke: required" in out["reason"]
    assert not fake.ran("gh", "pr", "edit")


@pytest.mark.parametrize(
    "note", ["pass, not the latest head", "pass (will rerun)", "pass, pending judge", "failed"]
)
def test_add_result_refuses_a_guard_word(
    note: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake(_pr_view(_evidence_body("e2e-llm: required")))
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(
        capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD, "--note", note
    )
    assert (rc, out["status"]) == (1, "refused")
    assert not fake.ran("gh", "pr", "edit")
    assert not pr_evidence.is_pass("e2e-llm", note)  # the check would refuse it too


def test_add_result_refuses_another_head(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The run tested a head that has since been replaced (#2590)."""
    fake = Fake(_pr_view(_evidence_body("e2e-llm: required"), head=OTHER))
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(
        capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD[:10],
        "--note", "pass",
    )  # fmt: skip
    assert (rc, out["status"]) == (1, "refused")
    assert out["pr_head"] == OTHER
    assert not fake.ran("gh", "pr", "edit")


def test_add_result_restores_the_body_when_the_head_moves_during_the_write(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A push lands between the head check and the edit: the pass line must not stay
    in the body, where the queue would read it for a head the run never tested."""
    body = _evidence_body("e2e-llm: required", "bedrock-smoke: not required")
    view = _pr_view(body)
    edits: list[str] = []

    def push_during_edit(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[:3] == ["gh", "pr", "edit"]:
            view.head = OTHER
            edits.append(Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8"))
        return None

    monkeypatch.setattr(maint, "_run", Fake(push_during_edit, view))
    rc, out = _cli(
        capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD, "--note", "pass"
    )
    assert (rc, out["status"], out["restored"], out["pr_head"]) == (1, "refused", True, OTHER)
    assert len(edits) == 2 and "e2e-llm result: pass" in edits[0]
    assert view.state["body"] == body
    assert pr_evidence.stated_results(view.state["body"]) == {}


def test_add_result_takes_exactly_the_notes_the_check_passes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A MODERNIZE_RESULT complete line is a pass for the check, so it is written; a note
    that is neither is refused."""
    complete = "MODERNIZE_RESULT: complete job_id=j db=wordpress mode=both"
    for note, rc_want in ((complete, 0), ("complete (judge 3.9)", 1), ("ok", 1)):
        view = _pr_view(_evidence_body("e2e-llm: required"))
        monkeypatch.setattr(maint, "_run", Fake(view))
        rc, out = _cli(
            capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD, "--note", note
        )
        assert rc == rc_want, (note, out)
        assert (rc == 0) == pr_evidence.is_pass("e2e-llm", note)


def test_add_result_refuses_a_head_too_short_to_name_a_commit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maint, "_run", Fake(_pr_view(_evidence_body("e2e-llm: required"))))
    rc, out = _cli(
        capsys, "add-result", "--pr", "7", "--run", "e2e-llm", "--head", "aaa", "--note", "pass"
    )
    assert (rc, out["status"]) == (1, "refused")


def test_add_result_replaces_an_existing_line_only_with_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body(
        "e2e-llm: required", "e2e-llm result: pass (judge 3.1)", "bedrock-smoke: not required"
    )
    view = _pr_view(body)
    fake = Fake(view)
    monkeypatch.setattr(maint, "_run", fake)
    args = ["add-result", "--pr", "7", "--run", "e2e-llm", "--head", HEAD, "--note", "pass (4.0)"]
    rc, out = _cli(capsys, *args)
    assert (rc, out["status"]) == (1, "refused")
    assert not fake.ran("gh", "pr", "edit")
    rc, out = _cli(capsys, *args, "--replace")
    assert rc == 0, out
    new = view.state["body"]
    assert pr_evidence.stated_results(new) == {"e2e-llm": ["pass (4.0)"]}
    assert _check_cli(tmp_path, new, monkeypatch, ["ci/e2e-llm.sh"]) == 0


def test_add_result_leaves_the_other_runs_result_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body(
        "e2e-llm: required",
        "e2e-llm result: pass (judge 3.9)",
        "bedrock-smoke: required",
    )
    view = _pr_view(body)
    monkeypatch.setattr(maint, "_run", Fake(view))
    rc, _ = _cli(
        capsys, "add-result", "--pr", "7", "--run", "bedrock-smoke", "--head", HEAD,
        "--note", "pass (errors: [])", "--replace",
    )  # fmt: skip
    assert rc == 0
    assert pr_evidence.stated_results(view.state["body"]) == {
        "e2e-llm": ["pass (judge 3.9)"],
        "bedrock-smoke": ["pass (errors: [])"],
    }


def test_place_result_keeps_every_other_line() -> None:
    body = _evidence_body("e2e-llm: required", "bedrock-smoke: nightly")
    new = maint.place_result(body, "e2e-llm", "pass")
    removed = [ln for ln in new.split("\n") if ln != "e2e-llm result: pass"]
    assert removed == body.split("\n")


# ---------------------------------------------------------------------------
# enqueue
# ---------------------------------------------------------------------------


def _github(
    body: str,
    checks: list[list[str]],
    states: list[dict],
    enqueue: tuple[int, str] = (0, ""),
) -> Handler:
    """``gh`` for enqueue: ``checks`` and ``states`` are consumed one per call (the last
    repeats)."""

    def handler(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[:3] == ["gh", "pr", "checks"]:
            buckets = checks.pop(0) if len(checks) > 1 else checks[0]
            return (
                0,
                json.dumps([{"bucket": b, "name": f"c{i}"} for i, b in enumerate(buckets)]),
                "",
            )
        if argv[:2] == ["gh", "api"] and any("enqueuePullRequest" in a for a in argv):
            rc, err = enqueue
            return rc, "{}" if rc == 0 else "", err
        if argv[:2] == ["gh", "api"]:
            state = states.pop(0) if len(states) > 1 else states[0]
            pr = {"id": "PR_1", "body": body, "mergeStateStatus": "CLEAN", **state}
            return 0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), ""
        return None

    return handler


OPEN = {"state": "OPEN", "isInMergeQueue": False}
QUEUED = {"state": "OPEN", "isInMergeQueue": True}
MERGED = {"state": "MERGED", "isInMergeQueue": False}


def test_enqueue_refuses_a_required_run_with_no_result_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], diff: list[str]
) -> None:
    diff[:] = ["ci/e2e-llm.sh"]
    body = _evidence_body("e2e-llm: required", "bedrock-smoke: not required")
    fake = Fake(_github(body, [["pass"]], [OPEN]))
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"]) == (1, "refused")
    assert "e2e-llm" in out["reason"]
    assert not [c for c in fake.calls if any("enqueuePullRequest" in a for a in c)]


def test_enqueue_waits_for_checks_then_enqueues_and_waits_for_the_merge(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _no_waits: list[float],
    diff: list[str],
) -> None:
    diff[:] = ["ci/e2e-llm.sh"]
    body = _evidence_body(
        "e2e-llm: required", "e2e-llm result: pass", "bedrock-smoke: not required"
    )
    fake = Fake(
        _github(
            body, [["pending", "pass"], ["pass", "pass", "skipping"]], [OPEN, OPEN, QUEUED, MERGED]
        )
    )
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(capsys, "enqueue", "--pr", "7", "--interval", "5")
    assert (rc, out["status"], out["merged"]) == (0, "ok", True), out
    assert len([c for c in fake.calls if any("enqueuePullRequest" in a for a in c)]) == 1
    assert _no_waits and set(_no_waits) == {5}


def test_enqueue_treats_already_in_the_queue_as_enqueued(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    gh = _github(
        body, [["pass"]], [OPEN, QUEUED, MERGED], enqueue=(1, "GraphQL: PR is already in the queue")
    )
    monkeypatch.setattr(maint, "_run", Fake(gh))
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"], out["merged"]) == (0, "ok", True), out


def test_enqueue_stops_on_a_failed_required_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    monkeypatch.setattr(maint, "_run", Fake(_github(body, [["pass", "fail"]], [OPEN])))
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"]) == (1, "error")
    assert "c1" in out["reason"]


def test_enqueue_reports_a_pr_the_queue_removed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    gh = _github(body, [["pass"]], [OPEN, QUEUED, OPEN, OPEN])
    monkeypatch.setattr(maint, "_run", Fake(gh))
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"]) == (1, "error")
    assert "removed from the merge queue" in out["reason"]


def test_enqueue_runs_the_post_merge_command_with_the_pr_number(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    post: list[list[str]] = []

    def cleanup(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[0] == "my-cleanup":
            post.append(argv)
            return 0, "", ""
        return None

    monkeypatch.setattr(maint, "_run", Fake(cleanup, _github(body, [["pass"]], [OPEN, MERGED])))
    monkeypatch.setenv("MODERNIZER_POST_MERGE_CMD", "my-cleanup --quiet")
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert rc == 0, out
    assert post == [["my-cleanup", "--quiet", "7"]]
    assert out["post_merge_exit"] == 0


def test_enqueue_without_a_post_merge_command_runs_nothing_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    fake = Fake(_github(body, [["pass"]], [OPEN, MERGED]))
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert rc == 0
    assert "post_merge_exit" not in out
    assert {c[0] for c in fake.calls} == {"gh"}


def test_enqueue_judges_the_verdict_from_the_diff_not_the_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], diff: list[str]
) -> None:
    """A body that says 'not required' on a prompt-tier diff is what the queue refuses."""
    diff[:] = ["ci/e2e-llm.sh"]
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    fake = Fake(_github(body, [["pass"]], [OPEN]))
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"]) == (1, "refused")
    assert "e2e-llm: required" in out["reason"]
    assert not [c for c in fake.calls if any("enqueuePullRequest" in a for a in c)]


def test_enqueue_runs_the_claims_check_like_the_queue(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], diff: list[str]
) -> None:
    diff[:] = ["docs/explore-the-graph.md"]
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    monkeypatch.setattr(maint, "_run", Fake(_github(body, [["pass"]], [OPEN])))
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"]) == (1, "refused")
    assert "Claims table" in out["reason"]


def test_pr_changes_reads_the_diff_and_exports_the_heads_tests(
    smoke_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real fetch, diff and archive on a scratch repository: pull/7/head adds the
    sample zip and a test file on top of main."""
    monkeypatch.undo()  # the real pr_changes, not the autouse stand-in
    monkeypatch.setattr(maint, "main_clone", lambda: smoke_tree)
    monkeypatch.setattr(maint, "_run", Fake())
    monkeypatch.setenv("MODERNIZER_GH_REMOTE", "origin")
    into = tmp_path / "tree"
    into.mkdir()
    changed = maint.pr_changes(7, into)
    assert changed == [
        "docs/examples/wordpress/wordpress.zip",
        "pyproject.toml",
        "tests/unit/test_x.py",
    ]
    assert "testpaths" in (into / "pyproject.toml").read_text()
    assert claims.resolve("tests/unit/test_x.py::test_x", into) is None
    assert (into / "tests" / "unit" / "test_x.py").read_text() == "def test_x():\n    pass\n"
    assert not (into / "docs").exists()
    refs = _git(smoke_tree, "for-each-ref", "refs/maint")
    assert refs == ""


def test_a_post_merge_command_that_cannot_run_is_one_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _evidence_body("e2e-llm: not required", "bedrock-smoke: not required")
    monkeypatch.setattr(maint, "_run", Fake(_github(body, [["pass"]], [OPEN, MERGED])))
    monkeypatch.setenv("MODERNIZER_POST_MERGE_CMD", "cleanup 'unbalanced")
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"], out["merged"]) == (1, "error", True)
    assert "MODERNIZER_POST_MERGE_CMD" in out["reason"]

    def missing(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[0] == "no-such-cleanup":
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        return None

    gh = _github(body, [["pass"]], [OPEN, MERGED])
    monkeypatch.setattr(maint, "_run", Fake(missing, gh))
    monkeypatch.setenv("MODERNIZER_POST_MERGE_CMD", "no-such-cleanup")
    rc, out = _cli(capsys, "enqueue", "--pr", "7")
    assert (rc, out["status"]) == (1, "error")


# ---------------------------------------------------------------------------
# slot
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 -- git in a scratch repository
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bare "GitHub" remote with a main branch, a clone, and slot-1 as its worktree."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
        _git(clone, "config", k, v)
    (clone / "README.md").write_text("x\n")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "-q", "-m", "init")
    _git(clone, "push", "-q", "origin", "HEAD:main")
    _git(clone, "fetch", "-q", "origin")
    wt = tmp_path / "wt"
    _git(clone, "worktree", "add", "-q", "--detach", str(wt / "slot-1"), "origin/main")
    monkeypatch.setenv("MODERNIZER_SLOTS_DIR", str(wt))
    monkeypatch.setenv("MODERNIZER_GH_REMOTE", "origin")
    return wt


def _deps(record: list[list[str]], fail: bool = False) -> Handler:
    def handler(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[0] in ("uv", "npm"):
            record.append(argv)
            return (1, "", "resolution failed") if fail else (0, "", "")
        return None

    return handler


def test_slot_take_checks_out_a_new_branch_and_syncs(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    deps: list[list[str]] = []
    monkeypatch.setattr(maint, "_run", Fake(_deps(deps)))
    (slots / "slot-1" / "leftover.txt").write_text("from the last PR")
    rc, out = _cli(capsys, "slot", "take", "1", "feat/1-x")
    assert (rc, out["status"]) == (0, "ok"), out
    assert _git(slots / "slot-1", "branch", "--show-current") == "feat/1-x"
    assert not (slots / "slot-1" / "leftover.txt").exists()
    assert (slots / ".lock-1").is_dir()
    assert deps and deps[0][:2] == ["uv", "sync"]


def test_slot_take_refuses_a_busy_slot(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maint, "_run", Fake(_deps([])))
    assert _cli(capsys, "slot", "take", "1", "feat/1-x")[0] == 0
    rc, out = _cli(capsys, "slot", "take", "1", "feat/2-y")
    assert (rc, out["status"]) == (1, "refused")
    assert out["holder"] == "feat/1-x"
    assert _git(slots / "slot-1", "branch", "--show-current") == "feat/1-x"


def test_a_failed_take_releases_the_lock(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maint, "_run", Fake(_deps([], fail=True)))
    rc, out = _cli(capsys, "slot", "take", "1", "feat/1-x")
    assert (rc, out["status"]) == (1, "error")
    assert out["lock_released"] is True
    assert not (slots / ".lock-1").exists()
    rc, out = _cli(capsys, "slot", "take", "1", "feat/1-x", "--base", "origin/nope")
    assert rc == 1 and not (slots / ".lock-1").exists()


def test_slot_free_detaches_at_main_and_releases(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maint, "_run", Fake(_deps([])))
    _cli(capsys, "slot", "take", "1", "feat/1-x")
    rc, out = _cli(capsys, "slot", "free", "1")
    assert (rc, out["status"]) == (0, "ok"), out
    assert not (slots / ".lock-1").exists()
    assert _git(slots / "slot-1", "branch", "--show-current") == ""
    rc, out = _cli(capsys, "slot", "status")
    assert rc == 0
    first = out["slots"][0]
    assert (first["slot"], first["busy"], first["branch"]) == (1, False, None)
    assert out["slots"][1]["missing"] is True


def test_take_and_free_discard_tracked_edits_and_say_so(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A modified tracked file must not ride along into the next PR's branch."""
    monkeypatch.setattr(maint, "_run", Fake(_deps([])))
    tree = slots / "slot-1"
    (tree / "README.md").write_text("edited by the last PR\n")
    rc, out = _cli(capsys, "slot", "take", "1", "feat/1-x")
    assert rc == 0, out
    assert out["discarded"] == [" M README.md"]
    assert (tree / "README.md").read_text() == "x\n"
    (tree / "README.md").write_text("edited again\n")
    (tree / "new.txt").write_text("untracked\n")
    rc, out = _cli(capsys, "slot", "free", "1")
    assert rc == 0, out
    assert out["discarded"] == [" M README.md", "?? new.txt"]
    assert _git(tree, "status", "--porcelain") == ""


def test_slot_free_refuses_a_slot_nobody_took(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake(_deps([]))
    monkeypatch.setattr(maint, "_run", fake)
    (slots / "slot-1" / "work.txt").write_text("someone's work\n")
    rc, out = _cli(capsys, "slot", "free", "1")
    assert (rc, out["status"]) == (1, "refused")
    assert (slots / "slot-1" / "work.txt").exists()


def test_slot_free_refuses_a_lock_held_for_another_branch_unless_forced(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maint, "_run", Fake(_deps([])))
    assert _cli(capsys, "slot", "take", "1", "feat/1-x")[0] == 0
    _git(slots / "slot-1", "switch", "-q", "-c", "feat/other")
    rc, out = _cli(capsys, "slot", "free", "1")
    assert (rc, out["status"], out["holder"], out["branch"]) == (
        1,
        "refused",
        "feat/1-x",
        "feat/other",
    )
    assert (slots / ".lock-1").is_dir()
    rc, out = _cli(capsys, "slot", "free", "1", "--force")
    assert (rc, out["status"]) == (0, "ok"), out
    assert not (slots / ".lock-1").exists()


def test_a_lock_whose_branch_file_cannot_be_written_is_released(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maint, "_run", Fake(_deps([])))
    real = Path.write_text

    def refuse(self: Path, *a: object, **k: object) -> int:
        if self.name == "branch":
            raise OSError("disk full")
        return real(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", refuse)
    rc, out = _cli(capsys, "slot", "take", "1", "feat/1-x")
    assert (rc, out["lock_released"]) == (1, True)
    assert not (slots / ".lock-1").exists()


def test_slot_take_refuses_a_slot_number_out_of_range(
    slots: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maint, "_run", Fake(_deps([])))
    rc, out = _cli(capsys, "slot", "take", "9", "feat/1-x")
    assert (rc, out["status"]) == (1, "refused")
    assert not (slots / ".lock-9").exists()


def test_npm_ci_runs_only_when_the_lockfile_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ui = tmp_path / "src" / "ui"
    ui.mkdir(parents=True)
    (ui / "package-lock.json").write_text('{"v": 1}')
    deps: list[list[str]] = []

    def npm(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[0] == "npm":
            (ui / "node_modules").mkdir(exist_ok=True)
        return None

    monkeypatch.setattr(maint, "_run", Fake(npm, _deps(deps)))
    maint.sync_deps(tmp_path)
    maint.sync_deps(tmp_path)
    assert [c[0] for c in deps].count("npm") == 1
    (ui / "package-lock.json").write_text('{"v": 2}')
    maint.sync_deps(tmp_path)
    assert [c[0] for c in deps].count("npm") == 2


def test_default_slots_dir_is_a_wt_folder_next_to_the_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MODERNIZER_SLOTS_DIR", raising=False)
    assert maint.slots_dir() == maint.main_clone().parent / "wt"


# ---------------------------------------------------------------------------
# smoke-pr
# ---------------------------------------------------------------------------


@pytest.fixture
def smoke_tree(slots: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """slot-1's repository stands in for the clone; the PR's head is a commit on its
    remote's main, fetched as ``pull/7/head``; the smoke worktree is made on first use."""
    clone = tmp_path / "clone"
    (clone / "docs" / "examples" / "wordpress").mkdir(parents=True)
    with zipfile.ZipFile(clone / "docs/examples/wordpress/wordpress.zip", "w") as z:
        z.writestr("wordpress.json", "{}")
    (clone / "tests" / "unit").mkdir(parents=True)
    (clone / "tests" / "unit" / "test_x.py").write_text("def test_x():\n    pass\n")
    (clone / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _git(clone, "add", "docs", "tests", "pyproject.toml")
    _git(clone, "commit", "-q", "-m", "sample")
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/7/head")
    monkeypatch.setattr(maint, "main_clone", lambda: clone)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    return clone


STATUS_OK = "\n".join(
    [
        '{"phase": "schema_design", "status": "complete"}',
        '{"phase": "synthesis", "status": "complete"}',
        '{"phase": "report", "status": "complete", "errors": []}',
        '{"log": "artifacts/x/_logs/run_assessment.log"}',
    ]
)


def _assessment(outputs: list[tuple[int, str]], seen: list[list[str]]) -> Handler:
    def handler(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[:2] == ["uv", "sync"] or "sample_routines.py" in " ".join(argv):
            return 0, "", ""
        if "run_assessment.py" in " ".join(argv):
            seen.append(argv)
            return (*outputs.pop(0), "")[:3]  # type: ignore[return-value]
        if "bedrock_smoke.py" in " ".join(argv):
            status = Path(argv[-1]).read_text(encoding="utf-8")
            ok = '"report"' in status
            return (0, "bedrock-smoke: pass\n", "") if ok else (1, "", "missing report")
        return None

    return handler


def test_smoke_pr_reports_the_head_it_tested(
    smoke_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[list[str]] = []
    fake = Fake(_assessment([(0, STATUS_OK)], seen))
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(capsys, "smoke-pr", "--pr", "7")
    assert (rc, out["status"], out["result"]) == (0, "ok", "pass"), out
    assert out["head"] == _git(smoke_tree, "rev-parse", "HEAD")
    assert out["attempts"] == 1
    assert seen[0][-1] == "--llm-mode=bedrock"  # run_assessment.py owns the mode check
    assert not (smoke_tree.parent / "wt" / ".lock-smoke").exists()


def test_smoke_pr_retries_only_on_service_unavailable(
    smoke_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _no_waits: list[float],
) -> None:
    seen: list[list[str]] = []
    busy = (1, "botocore.errorfactory.ServiceUnavailableException: ServiceUnavailable")
    monkeypatch.setattr(maint, "_run", Fake(_assessment([busy, busy, (0, STATUS_OK)], seen)))
    rc, out = _cli(capsys, "smoke-pr", "--pr", "7")
    assert (rc, out["result"], out["attempts"]) == (0, "pass", 3), out
    assert len(_no_waits) == 2

    seen.clear()
    other = (1, '{"phase": "analysis", "status": "error", "message": "AccessDenied"}')
    monkeypatch.setattr(maint, "_run", Fake(_assessment([other, (0, STATUS_OK)], seen)))
    rc, out = _cli(capsys, "smoke-pr", "--pr", "7")
    assert (rc, out["result"], out["attempts"]) == (1, "fail", 1), out
    assert len(seen) == 1


def test_smoke_pr_needs_a_region_from_the_environment(
    smoke_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    fake = Fake()
    monkeypatch.setattr(maint, "_run", fake)
    rc, out = _cli(capsys, "smoke-pr", "--pr", "7")
    assert (rc, out["status"]) == (1, "refused")
    assert fake.calls == []


def test_smoke_pr_refuses_while_another_smoke_runs(
    smoke_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = smoke_tree.parent / "wt" / ".lock-smoke"
    lock.mkdir()
    (lock / "pr").write_text("5")
    monkeypatch.setattr(maint, "_run", Fake())
    rc, out = _cli(capsys, "smoke-pr", "--pr", "7")
    assert (rc, out["status"], out["holder"]) == (1, "refused", "5")
    assert lock.is_dir()


def test_no_profile_or_region_is_written_into_the_cli() -> None:
    text = (ROOT / "scripts" / "maint.py").read_text(encoding="utf-8")
    assert "AWS_PROFILE=" not in text and "--profile" not in text
    assert "us-east-1" not in text and "us-west-2" not in text


# ---------------------------------------------------------------------------
# land-stack
# ---------------------------------------------------------------------------


def test_land_stack_rejects_a_malformed_spec(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = _cli(capsys, "land-stack", "7:/some/path")
    assert (rc, out["status"]) == (2, "error")


def _land_fake(
    states: dict[str, list[dict]], order: list[str], rebase_rc: int = 0, dirty: str = ""
) -> Handler:
    """``gh`` answers per PR from ``states`` (consumed, the last repeats); ``git -C``
    answers by subcommand and is recorded in ``order``; ``uv`` runs are recorded too."""

    def handler(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        if argv[:3] == ["gh", "pr", "checks"]:
            return 0, json.dumps([{"bucket": "pass", "name": "test"}]), ""
        if argv[:2] == ["gh", "api"] and any("enqueuePullRequest" in a for a in argv):
            order.append("enqueue")
            return 0, "{}", ""
        if argv[:2] == ["gh", "api"]:
            number = next(a.split("=", 1)[1] for a in argv if a.startswith("number="))
            queue = states[number]
            state = queue.pop(0) if len(queue) > 1 else queue[0]
            body = "e2e-llm: not required\nbedrock-smoke: not required\n"
            pr = {"id": "x", "body": body, "mergeStateStatus": "CLEAN", **state}
            return 0, json.dumps({"data": {"repository": {"pullRequest": pr}}}), ""
        if argv[0] == "git" and argv[1] == "-C":
            sub = argv[3]
            order.append(" ".join(argv[3:5]) if sub == "rebase" else sub)
            if sub == "rebase" and argv[4] != "--abort":
                return rebase_rc, "", "CONFLICT (content)" if rebase_rc else ""
            if sub == "rev-parse":
                return 0, ("origin/feat/8-x\n" if "@{u}" in argv else HEAD + "\n"), ""
            if sub == "ls-remote":
                return 0, f"{HEAD}\trefs/heads/feat/8-x\n", ""
            if sub == "status":
                return 0, dirty, ""
            return 0, "", ""
        if argv[0] == "uv":
            order.append(" ".join(argv[3:]))
            return 0, "", ""
        return None

    return handler


def test_land_stack_skips_a_merged_pr_and_stops_on_a_failed_rebase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    order: list[str] = []
    fake = Fake(_land_fake({"7": [MERGED], "8": [OPEN]}, order, rebase_rc=1))
    monkeypatch.setattr(maint, "_run", fake)
    monkeypatch.setattr(maint, "_lock_root", lambda: tmp_path)
    rc, out = _cli(capsys, "land-stack", f"7:{tmp_path}:m", f"8:{tmp_path}:m", f"9:{tmp_path}:m")
    assert (rc, out["status"]) == (1, "error"), out
    assert [r["pr"] for r in out["prs"]] == [7, 8]
    assert out["prs"][0]["outcome"] == "already merged"
    assert "rebase" in out["prs"][1]["reason"]
    assert order[-1] == "rebase --abort"
    assert "push" not in order
    assert not (tmp_path / "maint-contract-lock-m").exists()


def test_land_stack_resolves_amends_with_hooks_pushes_and_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    order: list[str] = []
    fake = Fake(_land_fake({"8": [OPEN, OPEN, OPEN, MERGED]}, order))
    monkeypatch.setattr(maint, "_run", fake)
    monkeypatch.setattr(maint, "_lock_root", lambda: tmp_path)
    rc, out = _cli(capsys, "land-stack", f"8:{tmp_path}:aurora")
    assert (rc, out["status"]) == (0, "ok"), out
    assert out["prs"] == [{"pr": 8, "outcome": "merged", "head": HEAD, "discarded": []}]
    want = ["rebase -q", "scripts/resolve_contract_versions.py --base origin/main", "commit",
            "scripts/resolve_contract_versions.py --check --refuse-pending-major", "push",
            "ls-remote", "enqueue"]  # fmt: skip
    assert [o for o in order if o in want] == want
    commit = next(c for c in fake.calls if c[:1] == ["git"] and c[3:4] == ["commit"])
    assert "--amend" in commit and "--no-verify" not in commit
    push = next(c for c in fake.calls if c[:1] == ["git"] and c[3:4] == ["push"])
    assert push[-3:] == ["--force-with-lease", "origin", "HEAD:feat/8-x"]
    assert not (tmp_path / "maint-contract-lock-aurora").exists()


def test_land_stack_reports_discarded_contract_edits_and_stages_only_resolver_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import resolve_contract_versions as resolver

    order: list[str] = []
    dirty = " M src/contracts/x.py\n?? tests/contract/leftover.json\n"
    fake = Fake(_land_fake({"8": [OPEN, OPEN, OPEN, MERGED]}, order, dirty=dirty))
    monkeypatch.setattr(maint, "_run", fake)
    monkeypatch.setattr(maint, "_lock_root", lambda: tmp_path)
    rc, out = _cli(capsys, "land-stack", f"8:{tmp_path}:m")
    assert rc == 0, out
    assert out["prs"][0]["discarded"] == [
        " M src/contracts/x.py",
        "?? tests/contract/leftover.json",
    ]
    add = next(c for c in fake.calls if c[:1] == ["git"] and c[3:4] == ["add"])
    assert add[add.index("--") + 1 :] == list(maint.RESOLVER_WRITES)
    assert set(maint.RESOLVER_WRITES) == {
        "src/contracts",
        resolver.SCHEMA_SNAPSHOT,
        resolver.VALUE_SNAPSHOT,
    }
    assert "docs" not in add


def test_land_stack_reports_discarded_edits_when_it_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake(_land_fake({"8": [OPEN]}, [], rebase_rc=1, dirty=" M src/contracts/x.py\n"))
    monkeypatch.setattr(maint, "_run", fake)
    monkeypatch.setattr(maint, "_lock_root", lambda: tmp_path)
    rc, out = _cli(capsys, "land-stack", f"8:{tmp_path}:m")
    assert rc == 1
    assert out["prs"][0]["discarded"] == [" M src/contracts/x.py"]


def test_land_stack_waits_for_a_held_contract_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "maint-contract-lock-m").mkdir()
    monkeypatch.setattr(maint, "_run", Fake(_land_fake({"8": [OPEN]}, [])))
    monkeypatch.setattr(maint, "_lock_root", lambda: tmp_path)
    rc, out = _cli(capsys, "land-stack", f"8:{tmp_path}:m")
    assert (rc, out["status"]) == (1, "error")
    assert "locked" in out["reason"]
    assert (tmp_path / "maint-contract-lock-m").is_dir()  # another run's lock is kept


# ---------------------------------------------------------------------------
# watch-disk
# ---------------------------------------------------------------------------

GB = 1024**3


def _disk(monkeypatch: pytest.MonkeyPatch, free_gb: float, deleted: list[tuple[str, int, int]]):
    monkeypatch.setattr(maint, "_free_bytes", lambda path: int(free_gb * GB))
    monkeypatch.setattr(maint, "_deleted_open_files", lambda: deleted)
    monkeypatch.setattr(maint, "_db_servers", lambda: [])


def test_watch_disk_passes_above_both_thresholds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _disk(monkeypatch, 50.5, [("mysqld", 4 * GB, 11)])
    rc, out = _cli(capsys, "watch-disk", "--once")
    assert (rc, out["status"]) == (0, "ok"), out


def test_watch_disk_stops_on_low_free_space(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _disk(monkeypatch, 49.9, [])
    rc, out = _cli(capsys, "watch-disk", "--once")
    assert (rc, out["status"], out["reason"]) == (1, "alert", "low_free_space")
    _disk(monkeypatch, 99, [])
    rc, out = _cli(capsys, "watch-disk", "--once", "--min-free-gb", "100")
    assert rc == 1


def test_watch_disk_stops_on_a_large_deleted_but_open_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _disk(monkeypatch, 500, [("mysqld", 6 * GB, 4242)])
    rc, out = _cli(capsys, "watch-disk", "--once")
    assert (rc, out["status"], out["reason"]) == (2, "alert", "deleted_open_file")
    assert out["files"][0]["pid"] == 4242


def test_watch_disk_loops_until_an_alert(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _no_waits: list[float]
) -> None:
    free = iter([80, 70, 10])
    monkeypatch.setattr(maint, "_free_bytes", lambda path: next(free) * GB)
    monkeypatch.setattr(maint, "_deleted_open_files", lambda: [])
    monkeypatch.setattr(maint, "_db_servers", lambda: [])
    rc, out = _cli(capsys, "watch-disk", "--interval", "30")
    assert (rc, out["reason"]) == (1, "low_free_space")
    assert _no_waits == [30, 30]


def test_watch_disk_stops_a_server_whose_data_dir_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    ps = (
        f"  101 /usr/sbin/mysqld --datadir={tmp_path / 'gone'} --port=3307\n"
        f"  102 /usr/lib/postgresql/bin/postgres -D {live}\n"
        "  103 /usr/bin/vim notes.txt\n"
    )

    def handler(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        return (0, ps, "") if argv[0] == "ps" else None

    monkeypatch.setattr(maint, "_run", Fake(handler))
    monkeypatch.setattr(maint, "_proc_argv", lambda pid: None)  # ps only, as on macOS
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(maint.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(maint, "_free_bytes", lambda path: 500 * GB)
    monkeypatch.setattr(maint, "_deleted_open_files", lambda: [])
    rc, out = _cli(capsys, "watch-disk", "--once")
    assert rc == 0, out
    assert out["stopped"] == [{"pid": 101, "data_dir": str(tmp_path / "gone")}]
    assert {pid for pid, _ in killed} == {101}


@pytest.mark.parametrize(
    ("command", "cwd", "proc", "want"),
    [
        # mysqld's -D is --daemonize: the data dir is the --datadir that follows it.
        ("/usr/sbin/mysqld -D --datadir={live} --port=3307", None, None, "keep"),
        ("/usr/sbin/mysqld -D --datadir={gone} --port=3307", None, None, "stop"),
        ("/usr/sbin/mysqld --daemonize --datadir {live}", None, None, "keep"),
        ("/usr/sbin/mariadbd --datadir {gone} --user=me", None, None, "stop"),
        ("/usr/sbin/mysqld -D", None, None, "keep"),  # no data-dir option at all
        # A relative postgres data dir is read against the server's own cwd.
        ("postgres -D data", "{root}", None, "keep"),
        ("postgres -D data", "{gone}", None, "stop"),
        ("postgres -D data", None, None, "unsure"),
        ("/usr/lib/postgresql/bin/postgres --pgdata={gone}", None, None, "stop"),
        ("/usr/lib/postgresql/bin/postgres -D{live}", None, None, "keep"),
        # ps loses quoting, so a quoted or spaced path is never guessed at.
        ('/usr/sbin/mysqld --datadir="{gone}"', None, None, "unsure"),
        ("/usr/sbin/mysqld --datadir={root}/my data --port=1", None, None, "unsure"),
        ("postgres -D {root}/my data", None, None, "unsure"),
        # /proc gives the exact argv: a path with a space is one argument.
        ("/usr/sbin/mysqld --datadir={root}/my data", None, ["mysqld", "--datadir={spaced}"],
         "keep"),  # fmt: skip
        ("postgres -D {root}/gone dir", None, ["postgres", "-D", "{root}/gone dir"], "stop"),
        ("/usr/sbin/mysqld --datadir={live} --datadir={gone}", None, None, "unsure"),
        ("/usr/sbin/mysqld --datadir='{live}", None, None, "unsure"),  # does not parse
    ],
)
def test_watch_disk_reads_each_servers_own_data_dir_option(
    command: str,
    cwd: str | None,
    proc: list[str] | None,
    want: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "live").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "my data").mkdir()
    names = {"live": tmp_path / "live", "gone": tmp_path / "gone", "root": tmp_path,
             "spaced": tmp_path / "my data"}  # fmt: skip
    line = command.format(**names)
    argv = [a.format(**names) for a in proc] if proc else None
    where = cwd.format(**names) if cwd else None

    def handler(a: list[str], c: Path | None) -> tuple[int, str, str] | None:
        return (0, f"  4242 {line}\n", "") if a[0] == "ps" else None

    monkeypatch.setattr(maint, "_run", Fake(handler))
    monkeypatch.setattr(maint, "_proc_argv", lambda pid: argv)
    monkeypatch.setattr(maint, "_proc_cwd", lambda pid: where)
    killed: list[int] = []
    monkeypatch.setattr(maint.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(maint, "_free_bytes", lambda path: 500 * GB)
    monkeypatch.setattr(maint, "_deleted_open_files", lambda: [])
    rc, out = _cli(capsys, "watch-disk", "--once")
    assert rc == 0, out
    got = "stop" if out["stopped"] else "unsure" if out["left_alone"] else "keep"
    assert got == want, out
    assert bool(killed) == (want == "stop")
    if want == "unsure":
        assert out["left_alone"][0]["pid"] == 4242 and out["left_alone"][0]["reason"]


def test_a_servers_cwd_comes_from_lsof_without_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(maint.os, "readlink", lambda p: (_ for _ in ()).throw(OSError(p)))
    monkeypatch.setattr(maint.shutil, "which", lambda name: "/usr/sbin/lsof")
    seen: list[list[str]] = []

    def lsof(argv: list[str], cwd: Path | None) -> tuple[int, str, str] | None:
        seen.append(argv)
        return 0, "p4242\nfcwd\nn/var/db/pg\n", ""

    monkeypatch.setattr(maint, "_run", Fake(lsof))
    assert maint._proc_cwd(4242) == "/var/db/pg"
    assert seen == [["lsof", "-a", "-d", "cwd", "-p", "4242", "-Fn"]]


def test_lsof_output_is_read_into_size_and_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    lsof = (
        "COMMAND   PID USER   FD   TYPE DEVICE   SIZE/OFF NLINK     NODE NAME\n"
        "mysqld  4242 me    5w   REG    1,4 6442450944     0 12345 /tmp/x/error.log\n"
        "python   77 me    3r   REG    1,4       1024     0 12346 /tmp/y\n"
    )
    monkeypatch.setattr(maint.shutil, "which", lambda name: "/usr/sbin/lsof")
    monkeypatch.setattr(maint, "_run", Fake(lambda argv, cwd: (0, lsof, "")))
    assert maint._deleted_open_files() == [("mysqld", 6442450944, 4242), ("python", 1024, 77)]


def test_free_space_reads_the_data_volume_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(maint.sys, "platform", "darwin")
    monkeypatch.setattr(maint.os.path, "isdir", lambda p: p == "/System/Volumes/Data")
    assert maint.default_disk_path() == "/System/Volumes/Data"
    monkeypatch.setattr(maint.sys, "platform", "linux")
    assert maint.default_disk_path() == "/"
    assert abs(maint._free_bytes("/") - shutil.disk_usage("/").free) < GB


def test_headless_runs_cannot_call_the_cli() -> None:
    settings = (ROOT / ".claude" / "settings.ci.json").read_text(encoding="utf-8")
    assert "maint.py" not in settings
