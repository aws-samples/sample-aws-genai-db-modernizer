#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Run step 1's AWS DMS stack for ``/move`` from one inputs file (#1886).

Every subcommand prints one JSON line, its result (exit 1 only on ``"status": "error"``); only
``status --until replicating`` prints progress lines before it, so the result line is always last:

- ``steps``, ``summary``, ``plan``: no AWS call. The job's steps; step 1's contract, sizing,
  cost, what it does not move and the customer-responsibility disclaimer; the stack name, the
  parameters and the equivalent ``aws cloudformation deploy`` command, and ``empty_target``:
  the question, before the task starts, whether every step 1 table is empty on Aurora, with a
  read-only query for the customer to run (#2064).
- ``preflight [--confirm <check_id>]``, ``gate``: read-only; they run
  ``scripts/check_dms_step_preflight.py`` and ``scripts/check_dms_step_gate.py`` with the
  inputs file's values and print those scripts' own line. The file's optional
  ``confirmed_checks`` (ids the customer checked themselves) become one ``--confirm`` each,
  next to any ``--confirm`` flag; an id that is not a preflight check id is refused.
- ``status [--until stack|connections|running|replicating --wait-seconds N]``: read-only in
  AWS; the stack, the endpoint connections, the task, its table statistics and its capture
  lag, polled until the condition holds or the time is up. ``running`` waits for the task to
  read running (``/move --until moving``, #1996). ``replicating`` (#2062; the earlier value
  ``caught_up`` is still accepted, and ``current_phase`` maps an earlier line's phase) holds
  once the full load is complete, the task is running and every table has finished its first
  validation; records DMS validates as changes arrive are never waited for. The tables DMS
  has reported ``Validated`` since their full load are kept in ``validation-seen.json`` next
  to the inputs file (the gate reads it). ``replicating`` also stops on
  ``validation_stalled``: the full load is done but DMS validation is not running, or no
  table's first validation progresses (#1995); while it waits it prints one
  ``"status": "progress"`` line per poll before its result line (#1997). The lag comes from
  CloudWatch's ``ListMetrics`` and ``GetMetricData``, the gate's own read calls; a profile that
  may not make them leaves the lag null. Once the task has run, ``source_retention`` (#2060)
  judges the source's change log and free storage from its RDS metrics (``GetMetricData``
  again; thresholds in ``src/tools/data_movement/source_retention.py``), "not measured" for a
  self-managed source or a metric with no datapoint; ``replicating`` also stops when it reads
  ``critical``, and its result line carries ``stopped_for`` whenever the last reading is
  critical, ``reached`` or not; and a ``task_stopped`` line names what the stopped task costs
  the source (``source_retention.stopped_task``).
- ``deploy --approve`` (create and show a change set), ``execute --change-set <name> --approve``,
  ``test --approve`` (test both endpoints), ``start --approve`` (start the task): AWS writes,
  refused without ``--approve`` and under ``MODERNIZER_CI_SANDBOX=1``. A template over
  CloudFormation's inline limit goes to the inputs file's ``template_bucket`` first (deploy
  uploads ``<stack name>/dms-step-1.yaml`` there and creates the change set from its URL).
- ``stop --approve`` (stop the task and wait until the stop has settled) and ``teardown
  --approve`` (delete the step's stack once its task is not running and its stop has settled,
  and wait until it is gone): the writes that end the step (#1896), with the same refusals. DMS
  can read a task stopped and then running again a moment later (#2366), so a stop settles only
  once the task reads not running ``STOP_SETTLE_READS`` polls in a row over
  ``STOP_SETTLE_SECONDS``; a delete DMS refuses because the task "is running" is retried once,
  after the stop settles again. Both are no-ops when there is nothing left
  to do, act only on this job's step stack (exactly the template's six resources, and a task whose
  identifier and ``modernizer:job-id`` tag name this job), wait up to ``--wait-seconds`` (default and maximum 540) and
  print one progress line per poll on stderr. ``teardown``'s line carries ``source_reminder``
  and ``source_followups``: what is left on the source (on PostgreSQL, the replication slot DMS
  leaves behind, with the read-only query to find it and the statement that drops it; #2060).
- ``views`` (#2082): once ``status`` reads the full load at 100% (read-only), write step 1's
  view scripts for the customer to run before the routine scripts: ``views-deploy.sql`` (the
  carried views in dependency order), the read-only ``views-check.sql`` and ``views.md``.
  ``views-check`` (no AWS call): read the customer's ``views-check.tsv`` strictly and write
  ``views-check.json``, which the gate's views check reads. Neither connects to a database.
- ``routines`` (#1947): once ``status`` reads the full load at 100% (read-only), write step 1's
  routine scripts for the customer to run: ``routines-deploy.sql`` (the carried routines in
  dependency order; PostgreSQL triggers created disabled; MySQL triggers and events left to
  the triggers-enable script), the read-only ``routines-check.sql`` and ``routines.md``.
  ``routines-check`` (no AWS call): read the customer's ``routines-check.tsv`` strictly and write
  ``routines-check.json``, which the gate's routines check reads. Neither connects to a database.
- ``proof-target-plan``, ``proof-target-status`` (read-only) and ``proof-target-deploy --approve``,
  ``proof-target-teardown --approve`` (AWS writes; #1946): the throwaway Aurora Serverless v2 test
  cluster the routine proof runs on (``src/tools/data_movement/proof_target.py``), from their own
  inputs file (``data-movement/routine-proof/inputs.json``: region, VPC and private subnet ids).
  All four are refused under ``MODERNIZER_CI_SANDBOX=1`` and with ``--auto`` before any AWS call;
  the plan's ``question`` and ``teardown_question`` name the stack and region. Deploy and
  teardown act only on this job's stack (its ``modernizer:job-id`` and ``modernizer:purpose``
  tags, exactly the template's resources (four, and the cluster parameter group on Aurora MySQL),
  and the cluster's ``modernizer:job-id`` tag).
- ``proof-target-run --approve`` (#1945): the routine proof on that cluster, through the RDS Data
  API only (``src/tools/routines/proof_run.py``): a job-scoped scratch database, the synthetic rows
  and the carried routines, the calls (side by side with the original on a disposable engine of
  the source for a rewritten or repaired routine), then the database dropped, also on failure.
  The result goes into the routine-migration artifact's ``proof`` fields. Refused like the
  other ``proof-target-*`` commands; its question names the stack and the region.
- ``triggers-scripts`` (#1948, renamed in #2113, no AWS call): write the triggers-enable
  script, which turns on the triggers and events step 1 left off, for the customer to run
  (``triggers-enable.sql``: PostgreSQL ``ENABLE TRIGGER`` for each trigger step 1 created
  disabled, or the MySQL triggers and events step 1 left to that script), its read-only
  ``triggers-enable-check.sql`` and ``triggers.md``. ``triggers-check`` (no AWS call): read
  the customer's ``triggers-enable-check.tsv`` strictly and write
  ``triggers-enable-check.json``. ``triggers-scripts --resume`` (Aurora MySQL): after a
  triggers-enable script that stopped part way, write ``triggers-enable-resume.sql`` with
  only the triggers and events ``triggers-enable-check.tsv`` shows missing. ``/move`` never
  runs a script; neither subcommand connects to a database. The names #1948 shipped stay
  accepted as hidden aliases (``LEGACY_COMMANDS``), and a check output saved under its old
  name is still read.
- ``restart-validation --approve`` (#2048): when Prove reports ``validation_stalled``, stop this
  job's step 1 task, wait until it has stopped, start it again with ``resume-processing`` (CDC
  resumes from its checkpoint, nothing reloads) and wait until it runs; this restarts the DMS
  validator. The same refusals and ownership checks as ``stop``; both waits share one
  ``--wait-seconds`` (default and maximum 540); a task that is neither running nor stopped is
  refused, and one that has not stopped by the deadline is not resumed.
- ``resume --approve`` and ``retry --approve`` (#2061): Prove's way on from a task DMS stopped.
  ``resume`` starts this job's stopped task again with ``resume-processing`` only once its full
  load finished (every table ``Table completed``): CDC resumes from its checkpoint and nothing
  reloads. ``retry`` reloads this job's failed task, or a stopped one whose full load did not
  finish, from the start (``reload-target``) only when DMS's statistics show the task never
  wrote to Aurora (every table still ``Before load`` with every counter 0, none reloaded;
  #2365). When neither may run,
  both refuse with ``"kind": "target_may_hold_rows"``, the step's tables and the customer's own
  steps (empty them on Aurora, then reload the task themselves): nothing here connects to a
  database. Each points at the other only when the other would run. Both wait until the task
  runs, with the same refusals and ownership checks as ``stop``.
- ``reload-tables --approve`` and ``revalidate --approve`` (#2064): Prove's way on from a
  ``table_errors`` phase or from validation failures, on this job's running task only.
  ``reload-tables`` reloads the errored tables (``ReloadTables``, ``data-reload``) only when
  DMS's statistics show none of them was ever written to; otherwise it refuses with
  ``"kind": "target_may_hold_rows"`` and the customer's ``table_steps`` (empty them on Aurora,
  then reload them). ``revalidate`` revalidates the tables with failed or suspended records
  (``validate-only``, which reloads no data). The same refusals and ownership checks as ``stop``.
- ``verify-scripts`` and ``verify`` (#1998, optional; no AWS call, never connects to a database):
  write step 1's read-only comparison scripts (``verify-source.sql``, ``verify-target.sql``,
  ``verify.md``) for the customer to run; read their output files strictly and write
  ``verify.json`` (per table match, changing, differ, not_compared or missing). It never
  changes the gate.
- A stack that is not plainly deployed (#2063, ``src/tools/data_movement/stack_states.py``):
  ``status`` reads ``stack_create_failed`` for a create that failed or rolled back,
  ``stack_in_review`` for a change set never executed (``--change-set`` names the one Move just
  executed, which is waited on while CloudFormation starts it) and ``stack_failed`` for a stuck stack,
  each with ``stack_failure`` (the first resource that failed, from ``DescribeStackEvents``,
  read-only, with a fix ``hint`` for a common cause) and ``stack_action`` (what the customer
  can do). A stack whose update rolled back (``UPDATE_ROLLBACK_COMPLETE``) is still deployed:
  its task is judged as usual. ``deploy`` sends no change set to a stack CloudFormation cannot
  update (``"kind": "stack_not_updatable"``); ``teardown`` also ends this job's stack whose
  create never completed, only with this job's own stack tag; no write ever turns termination
  protection off, and ``teardown`` sends no delete while it is on.
- Every line about the task carries ``hint`` (the fix for a failure DMS describes in a known
  way, ``src/tools/data_movement/dms_failures.py``; None for any other). For a failed task whose
  own message names no known failure, ``status`` also matches its CloudWatch task log's recent
  error events (#2364, ``hint_source`` ``task_log``): read-only, bounded, and no log text on the
  line; a read that stopped at its call budget says so in the hint (#2613). ``status``'s line
  carries ``recovery``: ``resume`` or ``retry`` only when that command would run, by the same
  rule they use (``recovery_plan``, with the table states), else None; for a stopped or failed
  task neither may reload, it carries ``recovery_refused``, ``tables_to_empty`` and
  ``customer_steps`` instead. A running task's line carries ``table_problems`` (errored tables
  and validation failures, names and counts only, never a value; ``table_errors.py``); an
  errored table ends ``replicating``'s wait as ``table_errors``, with ``table_recovery``
  (``reload-tables`` only when it would run) or ``table_steps``, and validation failures carry
  ``validation_failures_check`` (read-only SQL on DMS's failure table, for the customer). Credentials that are missing or have expired print
  ``"kind": "credentials"``, with what this run had already changed.

The inputs file (default ``<db>/<job>/data-movement/step-1/inputs.json`` under the artifact
root) holds ids and ARNs only, never a secret's value: an unknown key, such as ``password``,
is refused. Calls use the ambient credentials, or ``read_profile`` (preflight, gate, status)
and ``write_profile`` (deploy, execute, test, start) from the file. The only clients are
CloudFormation, DMS, S3 (that one upload), STS (the caller's account, so the upload
names the bucket's expected owner) and, for status's reads only, CloudWatch and CloudWatch Logs
(a failed task's log, read only to match a fix hint, #2364). No secret is ever read.

Usage:
    uv run python scripts/run_dms_step.py summary --job-id <id> --db <db>
    uv run python scripts/run_dms_step.py plan --job-id <id> --db <db> [--inputs <file>]
    uv run python scripts/run_dms_step.py deploy --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py status --job-id <id> --db <db> --until stack --wait-seconds 540
    uv run python scripts/run_dms_step.py stop --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py restart-validation --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py resume --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py retry --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py teardown --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py proof-target-plan --job-id <id> --db <db>
    uv run python scripts/run_dms_step.py proof-target-deploy --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py proof-target-status --job-id <id> --db <db> --wait-seconds 540
    uv run python scripts/run_dms_step.py proof-target-run --job-id <id> --db <db> --approve
    uv run python scripts/run_dms_step.py proof-target-teardown --job-id <id> --db <db> --approve
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import yaml  # noqa: E402
from pydantic import BaseModel, ConfigDict, Field, ValidationError  # noqa: E402

from src.contracts.dms_preflight import CHECK_ORDER  # noqa: E402
from src.tools.data_movement.proof_target import RESOURCES as _PROOF_RESOURCES  # noqa: E402

if TYPE_CHECKING:
    from src.tools.data_movement.dms_gate import ValidatedTables

STEP_DIR = "data-movement/step-1"
TEMPLATE = "dms-step-1.yaml"
ENDING = ("stop", "teardown")
RESTART = "restart-validation"  # Prove's stop-and-resume of a stalled validator (#2048)
# Prove's end: the full load is complete and replication is in progress (#2062). Earlier
# status lines, and the earlier --until value, named it caught_up.
REPLICATING = "replicating"
LEGACY_PHASES = {"caught_up": REPLICATING}
RESUME, RETRY = "resume", "retry"  # Prove's way on from a stopped or a failed task (#2061)
RECOVER = (RESUME, RETRY)
RELOAD_TABLES, REVALIDATE = "reload-tables", "revalidate"  # Prove's per-table writes (#2064)
TABLE_RECOVER = (RELOAD_TABLES, REVALIDATE)
WRITES = ("deploy", "execute", "test", "start", RESTART, *RECOVER, *TABLE_RECOVER, *ENDING)
WAITS = (*ENDING, RESTART, *RECOVER)  # the writes that wait, by default up to MAX_WAIT_SECONDS
ROUTINES = "routines"  # writes step 1's routine scripts once the full load is done (#1947)
ROUTINES_CHECK = "routines-check"  # reads the customer's check output; no AWS call (#1947)
VIEWS = "views"  # writes step 1's view scripts once the full load is done (#2082)
VIEWS_CHECK = "views-check"  # reads the customer's view check output; no AWS call (#2082)
READS = ("preflight", "gate", "status", VIEWS, ROUTINES)
VERIFY_SCRIPTS, VERIFY = "verify-scripts", "verify"  # optional, no AWS call (#1998)
TRIGGERS_SCRIPTS, TRIGGERS_CHECK = "triggers-scripts", "triggers-check"  # no AWS call (#1948)
# The routine-proof test cluster (#1946): never in a CI sandbox or an --auto run.
PROOF_PLAN, PROOF_DEPLOY = "proof-target-plan", "proof-target-deploy"
PROOF_STATUS, PROOF_TEARDOWN = "proof-target-status", "proof-target-teardown"
PROOF_RUN = "proof-target-run"  # the routine proof itself, on the test cluster (#1945)
#: The repair loop's rounds on the test cluster (run_routine_repair.py --proof test-cluster,
#: #2384): not a subcommand here; it goes through the same refusals (run_on_test_cluster).
PROOF_REPAIR = "proof-target-repair"
PROOF_TARGET = (PROOF_PLAN, PROOF_DEPLOY, PROOF_STATUS, PROOF_RUN, PROOF_TEARDOWN)
PROOF_WRITES = (PROOF_DEPLOY, PROOF_RUN, PROOF_TEARDOWN, PROOF_REPAIR)
PROOF_TARGET_RESOURCES = _PROOF_RESOURCES  # the stack the ownership check accepts
LOB_SIZES = (
    "lob-sizes"  # reads the customer's lob-sizes.tsv, or applies a skip; no AWS call (#2123)
)
#: #1948's names for them (renamed in #2113): accepted, not listed in --help.
LEGACY_COMMANDS = {
    "cutover-scripts": TRIGGERS_SCRIPTS,  # legacy alias
    "cutover-check": TRIGGERS_CHECK,  # legacy alias
}
LOCAL = ("steps", "summary", "plan", VERIFY_SCRIPTS, VERIFY, VIEWS_CHECK, ROUTINES_CHECK,
         TRIGGERS_SCRIPTS, TRIGGERS_CHECK, LOB_SIZES)  # fmt: skip
MAX_TEMPLATE_BODY = 51_200  # CloudFormation's TemplateBody limit (a TemplateURL takes 1 MB)
MAX_WAIT_SECONDS = 540  # under the 600 s Bash timeout a command runs with
TASK_STOPPED = {"failed", "stopped", "failed-move"}
TASK_IDLE = TASK_STOPPED | {"ready"}  # not running: nothing to stop, and the stack may be deleted
TASK_RUNNING = {"running", "starting"}  # stop-replication-task stops these
# DMS can read a task stopped and, moments later, running again (#2366): a stop counts as
# settled only once the task reads not running on this many polls in a row, spanning at least
# this long. A read that it runs again starts the count over.
# In the #2135 WordPress rehearsal, teardown read the task running 79 s after stop's first
# stopped read: the settle is more than twice that gap.
STOP_SETTLE_READS = 3
STOP_SETTLE_SECONDS = 180
# The settle polls at most this far apart, so any --interval-seconds settles within 540 s.
SETTLE_POLL_SECONDS = STOP_SETTLE_SECONDS // (STOP_SETTLE_READS - 1)
# The delete DMS refuses while it still treats the task as running (#2366): teardown waits for
# the stop to settle again and deletes once more, at most once per run.
DELETE_REFUSED_RUNNING = re.compile(r"\bis running\b", re.IGNORECASE)
# Validation judged stalled (#1995): tables still Not enabled this long after the full load
# finished although the task turns validation on, or this many polls over this long in a row
# with no table changing its validation state and no pending record count falling.
VALIDATION_GRACE_SECONDS = 900
STALL_POLLS = 3
STALL_SECONDS = 300
NOT_ENABLED = "Not enabled"  # as DMS spells it, for messages; compared case-folded (#2042)
VALIDATION_FIX = ("check the endpoints' secrets and that the validator can connect to both "
                  "databases (the task's CloudWatch log names the validator's errors)")  # fmt: skip
# One "status": "progress" line per poll of status --until replicating (#1997), these fields.
PROGRESS_FIELDS = ("time", "phase", "full_load_percent", "tables_loaded", "inserts_applied",
                   "updates_applied", "capture_lag_seconds", "apply_lag_seconds",
                   "validated_tables", "pending_tables", "not_enabled_tables",
                   "source_retention", "source_warning", "tables_errored", "errored_tables",
                   "errored_tables_not_shown", "validation_failures",
                   "validation_failures_not_shown")  # fmt: skip
LAG_WINDOW_MINUTES = 5
# What DMS's own task status means, in the words the customer sees (``dms_reports``).
_DMS_WORDS = {"stopped": "stopped (not running)", "failed": "failed (not running)",
              "failed-move": "failed-move (not running)",
              "ready": "never started (ready, not running)", "running": "running",
              "starting": "starting (running)", "stopping": "stopping (still running)"}  # fmt: skip


def dms_reports(task: dict[str, Any] | None) -> str:
    """The task's status exactly as DMS reports it; a failed task carries DMS's reason."""
    if task is None:
        return "DMS has no such task (the task is gone, not running)"
    state = task.get("Status") or "unknown"
    text = f"DMS reports the task {_DMS_WORDS.get(state, state)}"
    if state in ("failed", "failed-move"):
        reasons = [r for r in (task.get("LastFailureMessage"), task.get("StopReason")) if r]
        text += f": {'; '.join(reasons)}" if reasons else ": DMS gives no reason"
    return text


def _task_report(task: dict[str, Any] | None) -> dict[str, Any]:
    """The task fields every ending line carries: DMS's status, its words, its reasons and, for a
    failure the catalog knows, its fix ``hint`` (#2061; None otherwise)."""
    from src.tools.data_movement.dms_failures import failure_hint

    return {"task_status": "deleted" if task is None else task.get("Status"),
            "dms_reports": dms_reports(task),
            "stop_reason": None if task is None else task.get("StopReason"),
            "last_failure": None if task is None else task.get("LastFailureMessage"),
            "hint": failure_hint(task)}  # fmt: skip


def full_load_finished(task: dict[str, Any]) -> bool:
    """The task's own statistics say its full load finished: ``FullLoadProgressPercent`` 100, a
    ``FullLoadFinishDate`` ("the date the replication task full load was completed", DMS API
    Reference, ReplicationTaskStats) and no table loading, queued or errored."""
    stats = task.get("ReplicationTaskStats") or {}
    return (stats.get("FullLoadProgressPercent") == 100
            and stats.get("FullLoadFinishDate") is not None
            and not any(stats.get(k) for k in ("TablesLoading", "TablesQueued", "TablesErrored")))  # fmt: skip


def recovery_plan(
    task: dict[str, Any] | None, tables: list[dict[str, Any]]
) -> tuple[str | None, list[str]]:
    """The one rule ``status``'s ``recovery``, ``resume`` and ``retry`` share (#2061): (plan,
    why). ``resume``: a stopped task whose full load finished (``full_load_finished``) with every
    table ``Table completed``. ``retry``: a failed task, or a stopped one that cannot resume,
    that DMS's statistics show never wrote to Aurora (``_never_wrote``). ``steps``: a failed or
    stopped task that is neither, so Aurora may hold rows and the customer empties the tables
    and reloads themselves; ``why`` says what showed it. None: any other task."""
    if task is None or task.get("Status") not in ("stopped", "failed"):
        return None, []
    unfinished = [f"{r.get('SchemaName')}.{r.get('TableName')} is {r.get('TableState')}"
                  for r in tables
                  if str(r.get("TableState") or "").casefold() != TABLE_COMPLETED]  # fmt: skip
    if task.get("Status") == "stopped" and full_load_finished(task) and not unfinished:
        return RESUME, []
    why = _never_wrote(task, tables)
    if not why:
        return RETRY, []
    return "steps", why + [u for u in unfinished if u not in why]


def recovery(task: dict[str, Any] | None, tables: list[dict[str, Any]]) -> str | None:
    """The command Prove may offer: ``resume``, ``retry`` (each one that would run), or None."""
    plan, _ = recovery_plan(task, tables)
    return plan if plan in RECOVER else None


@dataclass(frozen=True)
class StepsContext:
    """What the customer's own steps name: the task's region and the source engine family."""

    region: str
    family: str | None
    dms_version: str | None = None  # the plan's DMS engine version: where validation fails go
    # plan's empty_target (question and read-only check): what retry asks first (#2365)
    empty_target: dict[str, Any] | None = None


# The logical ids and types dms-step-1.yaml creates: stop and teardown act only on a stack that
# holds exactly these (#1896).
STEP_RESOURCES: dict[str, str] = {
    "SecretsAccessRole": "AWS::IAM::Role",  # pragma: allowlist secret
    "SubnetGroup": "AWS::DMS::ReplicationSubnetGroup",
    "ReplicationInstance": "AWS::DMS::ReplicationInstance",
    "SourceEndpoint": "AWS::DMS::Endpoint",
    "TargetEndpoint": "AWS::DMS::Endpoint",
    "ReplicationTask": "AWS::DMS::ReplicationTask",
}
JOB_TAG = "modernizer:job-id"  # on the stack (deploy) and on every resource (the template)


def stack_tags(job_id: str) -> list[dict[str, str]]:
    """The tags deploy puts on the stack itself, as the template puts them on its resources."""
    return [{"Key": JOB_TAG, "Value": job_id}, {"Key": "modernizer:step", "Value": "1"}]


_ARN = r"^arn:aws[a-z-]*:"
_SECRET = _ARN + r"secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@-]+$"
_CERT = r"^$|" + _ARN + r"dms:[a-z0-9-]+:\d{12}:cert:[A-Za-z0-9-]+$"
_KMS = r"^$|" + _ARN + r"kms:[a-z0-9-]+:\d{12}:key/[A-Za-z0-9-]+$"
_NAME = r"^[A-Za-z0-9_.-]+$"
# AWS CLI profile names may hold + = , . @ / : (e.g. "team+account-ReadOnly"); no spaces or quotes.
_PROFILE = r"^[A-Za-z0-9_.+=,@/:-]{1,128}$"
# An S3 bucket name without dots: the template URL is virtual-hosted, and a dotted name breaks TLS.
_BUCKET = r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$"


class MoveInputs(BaseModel):
    """The ids and ARNs step 1's preflight, stack and gate take. Never a secret's value."""

    model_config = ConfigDict(extra="forbid")

    region: str = Field(..., pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")
    aurora_cluster_id: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9-]{0,62}$")
    source_kind: Literal["rds_instance", "aurora_cluster", "self_managed"] = "self_managed"
    source_id: str | None = Field(None, pattern=r"^[A-Za-z][A-Za-z0-9-]{0,62}$")
    source_secret_arn: str = Field(..., pattern=_SECRET)
    target_secret_arn: str = Field(..., pattern=_SECRET)
    source_certificate_arn: str = Field("", pattern=_CERT)
    target_certificate_arn: str = Field("", pattern=_CERT)
    subnet_ids: list[str] = Field(..., min_length=1)
    security_group_ids: list[str] = Field(..., min_length=1)
    source_secret_kms_key_arn: str = Field("", pattern=_KMS)
    target_secret_kms_key_arn: str = Field("", pattern=_KMS)
    replication_kms_key_arn: str = Field("", pattern=_KMS)
    secrets_manager_endpoint_override: str = Field("", pattern=r"^$|^[A-Za-z0-9.-]+$")
    instance_class: str | None = Field(None, pattern=r"^dms\.[a-z0-9]+\.[a-z0-9]+$")
    allocated_storage: int | None = Field(None, ge=5, le=6144)
    multi_az: bool | None = None
    source_database_name: str | None = Field(None, pattern=r"^[A-Za-z0-9_$-]{1,63}$")
    target_database_name: str | None = Field(None, pattern=r"^[A-Za-z0-9_$-]{1,63}$")
    stack_name: str | None = Field(None, pattern=r"^[A-Za-z][-A-Za-z0-9]{0,127}$")
    read_profile: str | None = Field(None, pattern=_PROFILE)
    write_profile: str | None = Field(None, pattern=_PROFILE)
    confirmed_checks: list[str] = Field(default_factory=list)
    template_bucket: str | None = Field(None, pattern=_BUCKET)
    # #2123: "skip" only when the customer chose not to measure the LOB tables the collection did
    # not: each then runs at the catalog's lob.skipped_max_kb (lob-sizes applies it).
    lob_sizes: Literal["measure", "skip"] = "measure"

    def model_post_init(self, _context: Any) -> None:
        unknown = sorted(set(self.confirmed_checks) - set(CHECK_ORDER))
        if unknown:
            raise ValueError(
                f"confirmed_checks {', '.join(map(repr, unknown))}: not a preflight check id; "
                f"the ids are {', '.join(CHECK_ORDER)}"
            )
        for name, prefix in (("subnet_ids", "subnet-"), ("security_group_ids", "sg-")):
            bad = [v for v in getattr(self, name) if not v.startswith(prefix) or not v.isascii()]
            if bad:
                raise ValueError(f"{name}: {', '.join(bad)} is not a {prefix}... id")
        if self.source_kind != "self_managed" and not self.source_id:
            raise ValueError(f"source_kind {self.source_kind} needs source_id")


@dataclass(frozen=True)
class MoveClients:
    cloudformation: Any
    dms: Any
    s3: Any | None
    sts: Any | None


@dataclass
class LagReader:
    """status's capture lag (#1997): CloudWatch, read-only, with the gate's own calls; the lag
    metrics listed once per wait. The writes never get a CloudWatch client."""

    cloudwatch: Any
    metrics: dict[str, list[dict[str, str]]] | None = None


@dataclass
class RetentionReader:
    """status's source retention (#2060): the source's RDS metrics in CloudWatch, read-only,
    for the inputs file's source and the step plan's engine family."""

    cloudwatch: Any
    source_kind: str
    source_id: str | None
    family: str | None


@dataclass(frozen=True)
class TaskLogReader:
    """status's read of a failed task's CloudWatch Logs (#2364): read-only and bounded
    (``dms_failures.log_hint``), only for a failed task no fix hint matched. Only the matched
    hint's own text reaches the line, never a log line. The writes never get a Logs client."""

    logs: Any


class MoveError(Exception):
    """A refusal: printed as ``{"status": "error", "message": ...}``."""


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    shown = [*LOCAL, *READS, *WRITES, *PROOF_TARGET]
    p.add_argument("command", choices=[*shown, *LEGACY_COMMANDS],
                   metavar="{" + ",".join(shown) + "}")  # fmt: skip
    p.add_argument("--job-id", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--artifact-root", default=os.environ.get("ARTIFACT_DIR", "./artifacts"))
    p.add_argument("--inputs", help="the inputs file (default: the step's inputs.json)")
    p.add_argument("--approve", action="store_true", help="the customer approved this AWS write")
    p.add_argument("--auto", action="store_true", help="a headless /move --auto run; only the "
                   "proof-target-* commands read it, and they refuse it (the others ignore it)")  # fmt: skip
    p.add_argument("--change-set", help="execute: the change set deploy created; status: the "
                   "change set just executed, so a stack still in review is waited on")  # fmt: skip
    p.add_argument("--confirm", action="append", default=[], metavar="CHECK_ID",
                   help="preflight: a 'confirm' row the customer checked (repeatable)")  # fmt: skip
    p.add_argument(
        "--until", choices=["stack", "connections", "running", REPLICATING, *LEGACY_PHASES,
                            "task_stopped"],
    )  # fmt: skip
    p.add_argument("--wait-seconds", type=int, default=None,
                   help=f"status: default 0; {', '.join(WAITS)}: default {MAX_WAIT_SECONDS}")  # fmt: skip
    p.add_argument(
        "--interval-seconds",
        type=int,
        default=30,
        help="the poll interval (a " "stop's wait and its settle poll at most every 90 s, #2366)",
    )
    p.add_argument("--target-user", help="routines: the Aurora MySQL user the DEFINER clauses "
                   "name (default: the routine-migration artifact's)")  # fmt: skip
    p.add_argument("--target-empty", action="store_true", help="retry: the customer ran plan's "
                   "empty_target check on Aurora and it named no table (#2365)")  # fmt: skip
    p.add_argument("--resume", action="store_true", help="triggers-scripts (Aurora MySQL): write "
                   "triggers-enable-resume.sql with only what triggers-enable-check.tsv shows missing")  # fmt: skip
    return p


def _step_dir(root: str, db: str, job_id: str) -> Path:
    return Path(root) / db / job_id / STEP_DIR


def load_inputs(path: Path) -> MoveInputs:
    if not path.is_file():
        raise MoveError(f"no inputs file at {path}: write it first (see /move, Check)")
    try:
        return MoveInputs.model_validate_json(path.read_text())
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(x) for x in e['loc']) or 'inputs'}: {e['msg']}" for e in exc.errors()
        )
        raise MoveError(f"{path}: {problems}") from None


def stack_name(inputs: MoveInputs, job_id: str) -> str:
    from src.tools.data_movement.dms_step import task_identifier

    return inputs.stack_name or task_identifier(job_id)[:128]


# --- No AWS call -----------------------------------------------------------------------


def steps(root: str, db: str, job_id: str) -> dict[str, Any]:
    from src.contracts.data_movement_plan import DataMovementPlan
    from src.shared.contract_versioning import load_contract

    base = Path(root) / db / job_id / "data-movement"
    found = []
    for path in sorted(base.glob("step-*/plan.json")):
        try:
            plan = load_contract(
                DataMovementPlan, json.loads(path.read_text()), artifact="step plan"
            )
        except (OSError, ValueError) as exc:
            raise MoveError(f"{path}: {exc}") from None
        if plan.step is None:
            continue
        found.append({"step": plan.step, "title": plan.title, "wave": plan.wave,
                      "supported": plan.step == 1})  # fmt: skip
    if not found:
        raise MoveError(f"no step plans under {base}: run scripts/run_data_movement_plan.py first")
    return {"status": "complete", "steps": sorted(found, key=lambda s: s["step"])}


def source_family(root: str, db: str, job_id: str) -> str | None:
    """The step plan's source engine family (``mysql`` or ``postgresql``), or None when the plan
    cannot be read: the source retention rules follow it (#2060)."""
    from src.contracts.data_movement_plan import DataMovementPlan
    from src.shared.contract_versioning import load_contract
    from src.tools.data_movement.source_retention import family_of

    path = _step_dir(root, db, job_id) / "plan.json"
    try:
        plan = load_contract(DataMovementPlan, json.loads(path.read_text()), artifact="step plan")
    except (OSError, ValueError):
        return None
    return family_of(plan.source.engine)


def summary(root: str, db: str, job_id: str) -> dict[str, Any]:
    """Step 1's figures, from the plan, the contract and the collection: quoted, never
    computed here (the not-moved list is ``dms_step.not_moved``, as the DDL header lists it)."""
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import (
        CUSTOMER_RESPONSIBILITY,
        engine_rules,
        load_step1,
        not_moved,
        step1_files,
    )

    # The whole step 1 input, as render_dms_step.py reads it: the not-moved list is the
    # DDL header's, from the same function.
    inputs = load_step1(LocalArtifactStore(base_dir=root), db, job_id)
    plan, contract = inputs.plan, inputs.contract
    replication = plan.replication
    warnings = [f.message for r in contract.rules for f in r.findings if f.severity == "warning"]
    blocked = [r.source_table for r in contract.rules if r.status == "blocked"]
    not_moved_tables = [{"table": n.table_id, "reason": n.reason} for n in inputs.not_moved]
    files = {
        name: f"{db}/{job_id}/{STEP_DIR}/{name}"
        for name in step1_files(contract.target.engine, inputs)
    }
    missing = [n for n in files if not (Path(root) / files[n]).is_file()]
    return {
        "status": "complete",
        "title": plan.title,
        "source": {"engine": plan.source.engine, "database": plan.source.database},
        "target_engine": contract.target.engine,
        "table_count": len(contract.rules),
        "contract": {"status": contract.status, "status_reason": contract.status_reason,
                     "sha256": inputs.contract_sha256, "blocked_rules": blocked,
                     "unsupported_count": contract.unsupported_count,
                     "warning_count": len(warnings), "warnings": warnings[:10],
                     "not_moved": not_moved_tables},
        "replication_instance": None if replication is None else {
            "instance_class": replication.sizing.instance_class,
            "allocated_storage_gb": replication.sizing.allocated_storage_gb,
            "engine_version": engine_rules(replication).version,
            "multi_az_default": replication.multi_az_default,
            "reason": replication.sizing.reason},
        "monthly_cost_usd": plan.monthly_cost_usd,
        "cost_assumptions": list(plan.cost_assumptions),
        "notes": list(plan.notes),
        "not_moved": [{"kind": n.kind, "count": n.count, "note": n.note} for n in not_moved(inputs)],
        "files": files,
        "files_missing": missing,
        "disclaimer": CUSTOMER_RESPONSIBILITY,
    }  # fmt: skip


def _template(root: str, db: str, job_id: str) -> tuple[Path, str, dict[str, Any]]:
    path = _step_dir(root, db, job_id) / TEMPLATE
    if not path.is_file():
        raise MoveError(f"no {TEMPLATE} at {path}: run scripts/render_dms_step.py first")
    body = path.read_text()
    params = (yaml.safe_load(body) or {}).get("Parameters") or {}
    return path, body, params


def _target_database(step: Any, inputs: MoveInputs) -> str | None:
    """The inputs' ``target_database_name`` for the scripts that put objects on Aurora,
    refused on an Aurora MySQL step that keeps each source database (#2494)."""
    from src.tools.data_movement.dms_step import checked_target_database

    return checked_target_database(step, inputs.target_database_name)


_PARAMETERS: tuple[tuple[str, str], ...] = (
    ("SubnetIds", "subnet_ids"),
    ("SecurityGroupIds", "security_group_ids"),
    ("SourceSecretArn", "source_secret_arn"),
    ("TargetSecretArn", "target_secret_arn"),
    ("SourceCertificateArn", "source_certificate_arn"),
    ("TargetCertificateArn", "target_certificate_arn"),
    ("SourceSecretKmsKeyArn", "source_secret_kms_key_arn"),
    ("TargetSecretKmsKeyArn", "target_secret_kms_key_arn"),
    ("ReplicationKmsKeyArn", "replication_kms_key_arn"),
    ("SecretsManagerEndpointOverride", "secrets_manager_endpoint_override"),
    ("InstanceClass", "instance_class"),
    ("AllocatedStorage", "allocated_storage"),
    ("MultiAZ", "multi_az"),
    ("SourceDatabaseName", "source_database_name"),
    ("TargetDatabaseName", "target_database_name"),
)


def parameters(inputs: MoveInputs, template_params: dict[str, Any]) -> dict[str, str]:
    """The stack's parameter overrides: only the values the inputs set, only names the rendered
    template declares, and every parameter without a default."""
    out: dict[str, str] = {}
    for name, field in _PARAMETERS:
        value = getattr(inputs, field)
        if value is None or value == "" or value == []:
            continue
        if name not in template_params:
            raise MoveError(f"{field}: the rendered {TEMPLATE} has no {name} parameter")
        if isinstance(value, list):
            out[name] = ",".join(value)
        elif isinstance(value, bool):
            out[name] = "true" if value else "false"
        else:
            out[name] = str(value)
    missing = [n for n, p in template_params.items() if "Default" not in p and n not in out]
    if missing:
        fields = dict(_PARAMETERS)
        raise MoveError("the inputs leave these stack parameters without a value: "
                        + ", ".join(f"{n} ({fields.get(n, n)})" for n in missing))  # fmt: skip
    return out


def empty_target(root: str, db: str, job_id: str) -> dict[str, Any]:
    """``plan``'s ``empty_target`` (#2064): the question the customer answers before the task
    starts, every step 1 table empty on Aurora, with a read-only query for them to run."""
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import contract_tables, load_step1
    from src.tools.data_movement.table_errors import empty_target_check

    try:  # the plan line also serves Ending the step: a contract it cannot read names none
        step = load_step1(LocalArtifactStore(base_dir=root), db, job_id, with_ddl=False)
        tables = sorted(t.table_id for t in contract_tables(step.contract))
    except (OSError, ValueError):  # DmsStepError is a ValueError
        tables = []
    return empty_target_check(source_family(root, db, job_id), tables)


def _status_context(root: str, db: str, job_id: str, region: str) -> StepsContext:
    from src.tools.data_movement.table_errors import dms_version, step_plan

    return StepsContext(region, source_family(root, db, job_id),
                        dms_version(step_plan(root, db, job_id)),
                        empty_target(root, db, job_id))  # fmt: skip


def _lob_sizes_settled(root: str, db: str, job_id: str, inputs: MoveInputs) -> None:
    """Refuse (no AWS call) while a MySQL LOB table of step 1 is unmeasured, or its plan
    disagrees with the inputs file's lob_sizes (#2123): the stack is never deployed with a
    guessed LOB size, nor with a skip the customer took back."""
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_sizing import skipped_lob_tables
    from src.tools.data_movement.dms_step import _replication, load_step1, lob_measure_columns

    step = load_step1(LocalArtifactStore(base_dir=root), db, job_id, with_ddl=False)
    if step.plan.replication is None:
        return
    if columns := lob_measure_columns(step):
        n = len({c.table for c in columns})
        raise MoveError(f"{n} step 1 MySQL table{'' if n == 1 else 's'} {'has' if n == 1 else 'have'} LOB columns "
                        "whose sizes are not measured, so no stack is deployed: run the read-only lob-sizes.sql "
                        "on the source and run_dms_step.py lob-sizes (or, only if you choose to skip measuring, "
                        "set \"lob_sizes\": \"skip\" in inputs.json and run lob-sizes)")  # fmt: skip
    if skipped_lob_tables(_replication(step).lob_tables) and inputs.lob_sizes != "skip":
        raise MoveError("the step 1 plan runs LOB tables at the skipped size, but inputs.json no longer says "
                        "\"lob_sizes\": \"skip\": run run_dms_step.py lob-sizes, then measure")  # fmt: skip


def deploy_plan(root: str, db: str, job_id: str, inputs: MoveInputs) -> dict[str, Any]:
    _lob_sizes_settled(root, db, job_id, inputs)
    path, body, template_params = _template(root, db, job_id)
    params = parameters(inputs, template_params)
    name = stack_name(inputs, job_id)
    command = ["aws", "cloudformation", "deploy", "--template-file", str(path), "--stack-name", name,
               "--capabilities", "CAPABILITY_IAM", "--region", inputs.region, "--parameter-overrides",
               *(f"{k}={v}" for k, v in params.items()),
               "--tags", *(f"{t['Key']}={t['Value']}" for t in stack_tags(job_id))]  # fmt: skip
    if inputs.template_bucket and len(body.encode()) > MAX_TEMPLATE_BODY:
        command += ["--s3-bucket", inputs.template_bucket]
    return {"status": "ready", "stack_name": name, "region": inputs.region, "template": str(path),
            "template_bytes": len(body.encode()), "parameters": params,
            "command": shlex.join(command)}  # fmt: skip


# --- AWS: read-only ----------------------------------------------------------------------


def _stack(clients: MoveClients, name: str) -> dict[str, Any] | None:
    from botocore.exceptions import ClientError

    try:
        stacks = clients.cloudformation.describe_stacks(StackName=name)["Stacks"]
    except ClientError as exc:
        if "does not exist" in str(exc):
            return None
        raise
    first: dict[str, Any] | None = stacks[0] if stacks else None
    return first


def _outputs(stack: dict[str, Any]) -> dict[str, str]:
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs") or []}


def _table_statistics(clients: MoveClients, task_arn: str) -> list[dict[str, Any]]:
    stats: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"ReplicationTaskArn": task_arn}
    while True:
        page = clients.dms.describe_table_statistics(**kwargs)
        stats.extend(page.get("TableStatistics") or [])
        if not page.get("Marker"):
            return stats
        kwargs["Marker"] = page["Marker"]


def status(clients: MoveClients, name: str, lag: LagReader | None = None,
           retention: RetentionReader | None = None,
           steps: StepsContext | None = None, change_set: str | None = None,
           seen: ValidatedTables | None = None,
           task_log: TaskLogReader | None = None) -> dict[str, Any]:  # fmt: skip
    """Where step 1 stands: the stack, both endpoint connections, the task, its tables and,
    with a ``lag`` reader, its capture lag; with a ``retention`` reader, once the task has run,
    the source's change-log retention (#2060). ``seen`` (the tables DMS has reported
    ``Validated`` since their full load, #2062) is updated from the table statistics read.
    With a ``task_log`` reader, a failed task no hint matched gets the hint its CloudWatch task
    log's error events match (#2364)."""
    from src.tools.data_movement.stack_states import stack_kind

    stack = _stack(clients, name)
    kind = stack_kind(None if stack is None else stack["StackStatus"])
    if stack is None or kind == "gone":
        return {"status": "complete", "phase": "no_stack", "stack_name": name}
    out: dict[str, Any] = {"status": "complete", "stack_name": name,
                           "stack_status": stack["StackStatus"],
                           "stack_reason": stack.get("StackStatusReason")}  # fmt: skip
    if kind == "changing" or (kind == "not_created" and _executing(clients, stack, change_set)):
        return {**out, "phase": "stack_in_progress"}
    out.update(_stack_failure(clients, name, stack))
    if kind in ("not_created", "create_failed"):
        return {
            **out,
            "phase": "stack_in_review" if kind == "not_created" else "stack_create_failed",
        }
    outputs = _outputs(stack)
    if kind != "deployed" or not outputs.get("ReplicationTaskArn"):
        return {**out, "phase": "stack_failed"}
    instance = outputs["ReplicationInstanceArn"]
    endpoints = {"source": outputs["SourceEndpointArn"], "target": outputs["TargetEndpointArn"]}
    found = (
        clients.dms.describe_connections(
            Filters=[{"Name": "replication-instance-arn", "Values": [instance]}]
        ).get("Connections")
        or []
    )
    by_arn = {c["EndpointArn"]: c for c in found}
    connections = {role: {"status": by_arn.get(arn, {}).get("Status", "not_tested"),
                          "message": by_arn.get(arn, {}).get("LastFailureMessage")}
                   for role, arn in endpoints.items()}  # fmt: skip
    tasks = (
        clients.dms.describe_replication_tasks(
            Filters=[{"Name": "replication-task-arn", "Values": [outputs["ReplicationTaskArn"]]}]
        ).get("ReplicationTasks")
        or []
    )
    if not tasks:
        raise MoveError(f"stack {name}: its replication task was not found")
    task = tasks[0]
    task_stats = task.get("ReplicationTaskStats") or {}
    out.update({"connections": connections, **_task_report(task), "recovery": None,
                "full_load_percent": task_stats.get("FullLoadProgressPercent"),
                "tables_loaded": task_stats.get("TablesLoaded"),
                "tables_loading": task_stats.get("TablesLoading"),
                "tables_queued": task_stats.get("TablesQueued"),
                "tables_errored": task_stats.get("TablesErrored")})  # fmt: skip
    if task.get("Status") == "ready":
        statuses = {c["status"] for c in connections.values()}
        phase = ("connections_testing" if "testing" in statuses
                 else "connections_failed" if "failed" in statuses
                 else "ready_to_start" if statuses == {"successful"} else "connections_not_tested")  # fmt: skip
        return {**out, "phase": phase}
    if task.get("Status") in TASK_STOPPED:
        out = {**out, "phase": "task_stopped", **_log_hint(clients, task_log, task, instance, out)}
        if task.get("Status") in ("stopped", "failed"):
            tables = _table_statistics(clients, outputs["ReplicationTaskArn"])
            out.update(_recovery_fields(task, tables, steps))
        return _source_retention(out, retention)
    from src.tools.data_movement import dms_gate as gate

    tables = _table_statistics(clients, outputs["ReplicationTaskArn"])
    seen = gate.ValidatedTables() if seen is None else seen
    seen.observe(tables)
    states = [gate.validation_state(t) for t in tables]  # case-folded, as the gate reads them
    validated = [t for t in tables if seen.validated(t)]
    # The tables whose first validation has not finished: what Prove waits for. Records DMS
    # validates as changes arrive, on a table validated since its full load, are not (#2062).
    # A table still loading (a reload of it included) is waited for too.
    first_pass = [t for t in tables if not seen.validated(t) and (
                  gate.validation_state(t) in gate.VALIDATION_PENDING or not gate.table_loaded(t))]  # fmt: skip
    out["validation"] = {
        "tables": len(tables),
        "validated": len(validated),
        "pending_tables": len(first_pass),
        "first_pass_records": sum(int(t.get("ValidationPendingRecords") or 0) for t in first_pass),
        "not_enabled_tables": states.count(gate.NOT_ENABLED),
        "states": _count(t.get("ValidationState") or "unknown" for t in tables),
    }
    out["changes_applied"] = {kind: sum(int(t.get(f"Applied{kind.title()}") or 0) for t in tables)
                              for kind in ("inserts", "updates", "deletes")}  # fmt: skip
    out.update(_capture_lag(clients, task, lag))
    loaded = task_stats.get("FullLoadProgressPercent") == 100
    running = task.get("Status") == "running"
    phase = REPLICATING if loaded and running and not first_pass else (
        "validating" if loaded else "loading")  # fmt: skip
    judged = _table_problems(_judge_validation({**out, "phase": phase}, task, loaded), task,
                             tables, steps)  # fmt: skip
    return _source_retention(judged, retention)


def _log_hint(clients: MoveClients, reader: TaskLogReader | None, task: dict[str, Any],
              instance: str, out: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    """``hint`` (and ``hint_source`` ``task_log``) from the task's CloudWatch log, for a task that
    failed now with no hint from DMS's own message (#2364); nothing otherwise. The replication
    instance's identifier names the log group (``DescribeReplicationInstances``, the gate's own
    read). A profile that may not read either, or a log read to its event cap with no known
    error, leaves the hint None, as before; a read that stopped at its call budget says so
    (#2613, ``dms_failures.LOG_BUDGET_NOTE``). No log text is ever kept or printed."""
    from botocore.exceptions import BotoCoreError, ClientError

    from src.tools.data_movement import dms_failures as df

    if reader is None or out.get("hint") is not None or not df.failed_now(task):
        return {}
    try:
        found = (
            clients.dms.describe_replication_instances(
                Filters=[{"Name": "replication-instance-arn", "Values": [instance]}]
            ).get("ReplicationInstances")
            or []
        )
        identifier = found[0].get("ReplicationInstanceIdentifier") if found else None
        if not identifier:
            return {}
        start, end = df.log_window(task.get("ReplicationTaskStats") or {}, datetime.now(UTC))
        hint = df.log_hint(reader.logs, df.task_log_group(identifier), start, end)
    except (BotoCoreError, ClientError):
        return {}
    return {} if hint is None else {"hint": hint.hint, "hint_source": "task_log"}


def _table_problems(out: dict[str, Any], task: dict[str, Any], tables: list[dict[str, Any]],
                    steps: StepsContext | None) -> dict[str, Any]:  # fmt: skip
    """``table_problems`` (#2064): the tables that did not load and the validation failures,
    names and counts only. A table in an error state makes the phase ``table_errors`` (the load
    cannot finish; a ``Table cancelled`` one does on its second poll, ``CancelWatch``); either
    carries ``table_recovery`` ``reload-tables`` only when that command would run, else the
    customer's ``table_steps``. Validation failures carry the read-only
    ``validation_failures_check``."""
    from src.tools.data_movement import table_errors as te

    problems = te.table_problems(task, tables)
    out = {**out, "tables_errored": problems["tables_errored"], "table_problems": problems}
    family = None if steps is None else steps.family
    if problems["validation_failures"]:
        from src.tools.data_movement.dms_control import task_control_schema

        out["validation_failures_check"] = te.failures_check(
            family,
            task["ReplicationTaskArn"],
            None if steps is None else steps.dms_version,
            task_control_schema(task),
            None if steps is None else steps.region,
        )
    if not problems["errored_tables"]:
        return out
    plan, why, names = te.reload_plan(task, tables)
    if problems["tables_errored"]:
        out["phase"] = "table_errors"
    out["table_recovery"] = RELOAD_TABLES if plan == RELOAD_TABLES else None
    if plan == "steps":
        out["table_recovery_refused"] = "; ".join(why)
        if steps is not None:
            out["table_steps"] = te.table_steps(task["ReplicationTaskArn"], steps.region, names,
                                                _truncate_sql(family, names))  # fmt: skip
    elif plan is None:
        out["table_recovery_refused"] = "; ".join(why)
    return out


def _executing(clients: MoveClients, stack: dict[str, Any], change_set: str | None) -> bool:
    """A ``REVIEW_IN_PROGRESS`` stack that is about to be created (#2063): the change set Move
    just executed (``change_set``) reads ``AVAILABLE`` or ``EXECUTE_IN_PROGRESS``, CloudFormation
    starting its create asynchronously; without one, any of the stack's change sets reads
    ``EXECUTE_IN_PROGRESS``. Any other: the change set was never executed. Read-only."""
    name = stack.get("StackId") or stack["StackName"]
    if change_set:
        found = clients.cloudformation.describe_change_set(StackName=name, ChangeSetName=change_set)
        return found.get("ExecutionStatus") in ("AVAILABLE", "EXECUTE_IN_PROGRESS")
    pages = clients.cloudformation.get_paginator("list_change_sets").paginate(StackName=name)
    return any(s.get("ExecutionStatus") == "EXECUTE_IN_PROGRESS"
               for page in pages for s in page.get("Summaries") or [])  # fmt: skip


MAX_EVENT_PAGES = 10  # DescribeStackEvents pages read for one failure, newest first


def _stack_events(clients: MoveClients, stack: dict[str, Any]) -> Any:
    """The stack's events, newest first, page by page and only as far as they are read."""
    pages = clients.cloudformation.get_paginator("describe_stack_events").paginate(
        StackName=stack.get("StackId") or stack["StackName"],
        PaginationConfig={"MaxItems": MAX_EVENT_PAGES * 100},
    )
    for page in pages:
        yield from page.get("StackEvents") or []


def _stack_failure(clients: MoveClients, name: str, stack: dict[str, Any]) -> dict[str, Any]:
    """``stack_failure`` (the first resource that failed in the latest operation, with its fix
    ``hint``; read-only) and ``stack_action`` (what the customer can do) for a stack that is not
    plainly deployed (#2063); nothing for one that is."""
    from src.tools.data_movement import stack_states as st

    state = stack["StackStatus"]
    action = st.stack_action(state, name, protected=bool(stack.get("EnableTerminationProtection")))
    if action is None:
        return {}
    failure = st.first_failure(_stack_events(clients, stack)) if st.reads_failure(state) else None
    return {"stack_failure": failure, "stack_action": action}


def _recovery_fields(
    task: dict[str, Any], tables: list[dict[str, Any]], steps: StepsContext | None
) -> dict[str, Any]:
    """``recovery`` for a stopped or failed task and, when neither command would run, the
    customer's own steps (``tables_to_empty``, ``customer_steps``) with why (#2061)."""
    plan, why = recovery_plan(task, tables)
    if plan == RETRY:  # it runs once the customer confirms every table is empty (#2365)
        return {"recovery": plan, **_empty_target_fields(steps)}
    if plan != "steps":
        return {"recovery": plan}
    found: dict[str, Any] = {"recovery": None, "recovery_refused": "; ".join(why)}
    if steps is not None:
        found.update(customer_steps(task, tables, steps))
    return found


# Why retry needs the customer's empty-target answer (#2365): DMS restarts every table's
# statistics with each reload, so a reload over rows an earlier attempt left, that failed at
# once, reads like a first start that failed at once (every table Before load at 0).
RETRY_NEEDS = ("DMS's statistics show no table of this attempt loaded a row, but DMS restarts "
               "them with each reload, so they cannot show rows an earlier attempt left on "
               "Aurora")  # fmt: skip


def _empty_target_fields(steps: StepsContext | None) -> dict[str, Any]:
    """``retry_needs`` ``empty_target`` and the check itself: retry runs only once the customer
    has run plan's read-only empty-target check on Aurora and confirmed every table is empty."""
    found: dict[str, Any] = {"retry_needs": "empty_target"}
    if steps is not None and steps.empty_target is not None:
        found["empty_target"] = steps.empty_target
    return found


def _source_retention(out: dict[str, Any], reader: RetentionReader | None) -> dict[str, Any]:
    """``source_retention`` (#2060): the source's change log and free storage, judged; a stopped
    task's line also says what the stop costs the source."""
    if reader is None:
        return out
    from src.tools.data_movement import source_retention as sr

    found = sr.read_source_retention(reader.cloudwatch, source_kind=reader.source_kind,
                                     source_id=reader.source_id, family=reader.family,
                                     now=datetime.now(UTC))  # fmt: skip
    if out["phase"] == "task_stopped":
        found["stopped_task"] = sr.STOPPED_TASK_RISK.get(reader.family or "", " / ".join(
            sr.STOPPED_TASK_RISK.values()))  # fmt: skip
    return {**out, "source_retention": found}


def validation_enabled(task: dict[str, Any]) -> bool | None:
    """The task settings' ``ValidationSettings.EnableValidation``; None when DMS gives none."""
    try:
        settings = json.loads(task.get("ReplicationTaskSettings") or "null")
    except ValueError:
        return None
    flag = ((settings or {}).get("ValidationSettings") or {}).get("EnableValidation")
    return flag if isinstance(flag, bool) else None


def _seconds_since(when: Any) -> int | None:
    if not isinstance(when, datetime):
        return None
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    return int((datetime.now(UTC) - when).total_seconds())


def _judge_validation(out: dict[str, Any], task: dict[str, Any], loaded: bool) -> dict[str, Any]:
    """``validation_running`` (#1995): None while loading or when the task turns validation off;
    False when, long after the full load, tables are still Not enabled with validation on."""
    enabled = validation_enabled(task)
    since = _seconds_since((task.get("ReplicationTaskStats") or {}).get("FullLoadFinishDate"))
    out.update(validation_enabled=enabled, full_load_done_seconds=since if loaded else None,
               validation_running=None if not loaded or enabled is False else True)  # fmt: skip
    not_enabled = out["validation"]["not_enabled_tables"]
    if (
        out["validation_running"]
        and enabled
        and not_enabled
        and (since or 0) >= VALIDATION_GRACE_SECONDS
    ):
        pending = out["validation"]["pending_tables"]
        found = f"{not_enabled} tables {NOT_ENABLED}" + (
            f" and {pending} not validated yet" if pending else ""
        )
        return {**out, "phase": "validation_stalled", "validation_running": False,
                "validation_check": f"{found} {since} s after the full load although the task "
                                    f"turns validation on: {VALIDATION_FIX}"}  # fmt: skip
    return out


def _capture_lag(
    clients: MoveClients, task: dict[str, Any], reader: LagReader | None
) -> dict[str, Any]:
    """The latest CDCLatencySource / CDCLatencyTarget maxima of the last minutes, in seconds.

    The same read-only CloudWatch calls the gate makes; lag is progress, not proof, so a
    profile that may not read CloudWatch, or no datapoint yet, leaves both None."""
    lag: dict[str, Any] = {"capture_lag_seconds": None, "apply_lag_seconds": None}
    if reader is None:
        return lag
    from botocore.exceptions import BotoCoreError, ClientError

    from src.tools.data_movement.dms_gate import LAG_METRICS, GateClients, _latency, _task_metrics

    gate = GateClients(dms=clients.dms, cloudwatch=reader.cloudwatch,
                       cloudformation=clients.cloudformation)  # fmt: skip
    try:
        if reader.metrics is None:
            reader.metrics = _task_metrics(gate, str(task.get("ReplicationTaskArn")),
                                           str(task.get("ReplicationTaskIdentifier")))  # fmt: skip
        points = _latency(gate, reader.metrics, datetime.now(UTC), LAG_WINDOW_MINUTES)
    except (BotoCoreError, ClientError):
        return lag
    for key, metric in zip(lag, LAG_METRICS, strict=True):
        if points.get(metric):
            lag[key] = max(points[metric])[1]
    return lag


def progress_line(current: dict[str, Any]) -> dict[str, Any]:
    """One compact line per poll of status --until replicating (#1997)."""
    validation = current.get("validation") or {}
    applied = current.get("changes_applied") or {}
    retention = current.get("source_retention") or {}
    problems = current.get("table_problems") or {}
    return {"status": "progress", "time": datetime.now(UTC).isoformat(timespec="seconds"),
            "phase": current.get("phase"), "full_load_percent": current.get("full_load_percent"),
            "tables_loaded": current.get("tables_loaded"),
            "inserts_applied": applied.get("inserts"), "updates_applied": applied.get("updates"),
            "capture_lag_seconds": current.get("capture_lag_seconds"),
            "apply_lag_seconds": current.get("apply_lag_seconds"),
            "validated_tables": validation.get("validated"),
            "pending_tables": validation.get("pending_tables"),
            "not_enabled_tables": validation.get("not_enabled_tables"),
            "source_retention": retention.get("level"),
            "source_warning": retention.get("message"),
            "tables_errored": current.get("tables_errored"),
            "errored_tables": [t["table"] for t in problems.get("errored_tables") or []],
            "errored_tables_not_shown": problems.get("errored_tables_not_shown"),
            "validation_failures": problems.get("validation_failures"),
            "validation_failures_not_shown": problems.get("validation_failures_not_shown")}  # fmt: skip


class _StallWatch:
    """No first validation progressing over STALL_POLLS polls and STALL_SECONDS in a row
    (#1995): no table newly validated, the same number still on their first validation and
    their records not falling. Only those tables count: records DMS validates as changes
    arrive, on a table already validated, rise and fall with the write rate (#2062)."""

    def __init__(self) -> None:
        self.last: tuple[Any, int] | None = None
        self.since = 0.0
        self.polls = 0

    def judge(self, current: dict[str, Any], now: float) -> dict[str, Any]:
        if current.get("phase") != "validating" or not current.get("validation_running"):
            self.last = None
            return current
        v = current["validation"]
        seen = ((v["validated"], v["pending_tables"]), v["first_pass_records"])
        moved = self.last is None or seen[0] != self.last[0] or seen[1] < self.last[1]
        self.last = seen
        if moved:
            self.since, self.polls = now, 1
            return current
        self.polls += 1
        quiet = int(now - self.since)
        done = current.get("full_load_done_seconds")
        if (
            self.polls < STALL_POLLS
            or quiet < STALL_SECONDS
            or (done is not None and done < VALIDATION_GRACE_SECONDS)
        ):
            return current
        return {**current, "phase": "validation_stalled", "validation_running": False,
                "validation_check": f"{v['pending_tables']} tables not validated yet, with no "
                                    f"validation progress for {quiet} s: {VALIDATION_FIX}"}  # fmt: skip


def _count(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))


# The phases where no task runs and none will until the customer acts on the stack (#2063).
NO_TASK = ("stack_failed", "stack_create_failed", "stack_in_review", "no_stack")
UNTIL: dict[str, Callable[[dict[str, Any]], bool]] = {
    "stack": lambda s: s["phase"] != "stack_in_progress",
    "connections": lambda s: s["phase"] not in ("stack_in_progress", "connections_testing"),
    "running": lambda s: s.get("task_status") == "running"
    or s["phase"] in ("task_stopped", *NO_TASK),
    REPLICATING: lambda s: s["phase"]
    in (REPLICATING, "validation_stalled", "table_errors", "task_stopped", *NO_TASK),
}


def current_phase(value: str | None) -> str | None:
    """A phase or ``--until`` value in today's name: an earlier status line, or the earlier
    ``--until`` value, says ``caught_up`` for ``replicating`` (#2062)."""
    return LEGACY_PHASES.get(value or "", value)


def wait_status(
    clients: MoveClients,
    name: str,
    until: str | None,
    wait_seconds: int,
    interval: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    on_poll: Callable[[dict[str, Any]], None] | None = None,
    lag: LagReader | None = None,
    retention: RetentionReader | None = None,
    steps: StepsContext | None = None,
    change_set: str | None = None,
    seen: ValidatedTables | None = None,
    task_log: TaskLogReader | None = None,
) -> dict[str, Any]:
    """Poll until ``until`` holds or the time is up. Under ``replicating``, ``on_poll`` gets
    each poll's progress line but the last one (the result line carries it), a first
    validation with no progress over the window ends the wait as ``validation_stalled``, and
    a ``critical`` source retention ends it with ``stopped_for`` ``source_retention`` (#2060).
    ``seen`` keeps the tables validated since their full load across polls (#2062)."""
    from src.tools.data_movement.dms_gate import ValidatedTables

    until = current_phase(until)
    read: Callable[[MoveClients, str], dict[str, Any]] = functools.partial(
        status, lag=lag, retention=retention, steps=steps, change_set=change_set,
        seen=ValidatedTables() if seen is None else seen, task_log=task_log,
    )  # fmt: skip
    done = UNTIL.get(until or "")
    if until == "task_stopped":
        read, done = task_state, lambda s: s["task_stopped"]
    watch = _StallWatch()
    from src.tools.data_movement.table_errors import CancelWatch

    cancels = CancelWatch()  # a Table cancelled seen on two polls in a row (#2064)
    current = read(clients, name)
    if until is None or done is None:
        return current
    now = clock()
    deadline = now + wait_seconds
    if until == REPLICATING:
        current = cancels.judge(watch.judge(current, now))
    while (
        not done(current)
        and not _source_critical(current, until)
        and (now := clock()) + interval <= deadline
    ):
        if on_poll is not None and until == REPLICATING:
            on_poll(progress_line(current))
        sleep(interval)
        current = read(clients, name)
        if until == REPLICATING:
            current = cancels.judge(watch.judge(current, now + interval))  # one interval on
    out = {**current, "until": until, "reached": done(current)}
    if _source_critical(current, until):  # also when reached: a critical reading is never lost
        out["stopped_for"] = "source_retention"
    return out


def _source_critical(current: dict[str, Any], until: str | None) -> bool:
    """Under ``replicating``, a source retention that reads critical ends the wait (#2060)."""
    level = (current.get("source_retention") or {}).get("level")
    return until == REPLICATING and level == "critical"


def task_state(clients: MoveClients, name: str) -> dict[str, Any]:
    """Read-only: whether the stack's replication task is still running, in any stack state.

    The task is read from the stack's resources whatever the stack's status (a failed or
    rolled-back stack included). ``task_stopped`` is true only when DMS reports the task not
    running (stopped, failed or never started) or the task is gone: no stack, no task resource,
    a deleted one, or a task DMS no longer has."""
    out: dict[str, Any] = {"status": "complete", "stack_name": name}
    stack = _stack(clients, name)
    if stack is None:
        return {**out, "phase": "no_stack", **_task_report(None), "task_stopped": True}
    out["stack_status"] = stack["StackStatus"]
    rows = [r for page in clients.cloudformation.get_paginator("list_stack_resources").paginate(
                StackName=name) for r in page.get("StackResourceSummaries") or []
            if r["LogicalResourceId"] == "ReplicationTask"]  # fmt: skip
    arn = rows[0].get("PhysicalResourceId") if rows else None
    if not rows or rows[0].get("ResourceStatus") == "DELETE_COMPLETE" or not arn:
        return {**out, "phase": "task_gone", **_task_report(None), "task_stopped": True}
    task = _task(clients, arn)
    if task is None:
        return {**out, "phase": "task_gone", **_task_report(None), "task_stopped": True}
    state = task.get("Status")
    return {**out, "phase": "task_stopped" if state in TASK_IDLE else "task_running",
            **_task_report(task), "task_stopped": state in TASK_IDLE}  # fmt: skip


# --- AWS: writes, each after the customer's approval -----------------------------------------


def deploy(
    clients: MoveClients,
    root: str,
    db: str,
    job_id: str,
    inputs: MoveInputs,
    *,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """Create a change set for the stack and describe it; nothing is executed."""
    plan = deploy_plan(root, db, job_id, inputs)
    _, body, _ = _template(root, db, job_id)
    large = plan["template_bytes"] > MAX_TEMPLATE_BODY
    if large and not inputs.template_bucket:
        raise MoveError(f"{TEMPLATE} is {plan['template_bytes']} bytes, above CloudFormation's "
                        f"{MAX_TEMPLATE_BODY}-byte inline limit: set template_bucket in the inputs "
                        "file to an S3 bucket you own in the stack's region, and deploy again")  # fmt: skip
    from src.tools.data_movement.stack_states import stack_kind

    name = plan["stack_name"]
    stack = _stack(clients, name)
    state = stack_kind(None if stack is None else stack["StackStatus"])
    if stack is not None and state == "changing":
        raise MoveError(
            f"stack {name} is {stack['StackStatus']}: wait for it with status --until stack"
        )
    if stack is not None and state in ("create_failed", "stuck"):
        return _not_updatable(clients, name, stack)
    kind = "CREATE" if state in ("gone", "not_created") else "UPDATE"
    change_set = f"move-step-1-{now().strftime('%Y%m%d%H%M%S')}"
    template: dict[str, str] = {"TemplateBody": body}
    if large:
        template = {"TemplateURL": _upload(clients, inputs, name, body)}
    clients.cloudformation.create_change_set(
        StackName=name, ChangeSetName=change_set, ChangeSetType=kind, **template,
        Capabilities=["CAPABILITY_IAM"], Tags=stack_tags(job_id),
        Parameters=[{"ParameterKey": k, "ParameterValue": v} for k, v in plan["parameters"].items()],
    )  # fmt: skip
    for _ in range(60):
        described = clients.cloudformation.describe_change_set(
            StackName=name, ChangeSetName=change_set
        )
        if described["Status"] in ("CREATE_COMPLETE", "FAILED"):
            break
        sleep(5)
    else:
        raise MoveError(
            f"change set {change_set} was still not available after 5 minutes: run deploy again"
        )
    if described["Status"] == "FAILED":
        reason = described.get("StatusReason") or ""
        if "didn't contain changes" in reason or "No updates" in reason:
            return {"status": "no_changes", "stack_name": name, "change_set_name": change_set,
                    "message": reason}  # fmt: skip
        raise MoveError(f"change set {change_set} failed: {reason}")
    changes = [{"action": c["ResourceChange"].get("Action"),
                "logical_id": c["ResourceChange"].get("LogicalResourceId"),
                "type": c["ResourceChange"].get("ResourceType"),
                "replacement": c["ResourceChange"].get("Replacement")}
               for c in described.get("Changes") or [] if "ResourceChange" in c]  # fmt: skip
    return {"status": "change_set_ready", "stack_name": name, "change_set_name": change_set,
            "change_set_type": kind, "parameters": plan["parameters"], "changes": changes}  # fmt: skip


def _not_updatable(clients: MoveClients, name: str, stack: dict[str, Any]) -> dict[str, Any]:
    """deploy's refusal of a stack CloudFormation cannot update as it is (#2063): no change set
    is sent; the line names the first failure and what the customer can do."""
    found = _stack_failure(clients, name, stack)
    failure, state = found["stack_failure"], stack["StackStatus"]
    reason = (failure or {}).get("reason") or stack.get("StackStatusReason")
    why = f" ({failure['logical_id']} {failure['status']}: {reason})" if failure else (
        f" ({reason})" if reason else "")  # fmt: skip
    return {"status": "error", "kind": "stack_not_updatable", "stack_name": name,
            "stack_status": state, "stack_reason": stack.get("StackStatusReason"), **found,
            "message": f"stack {name} is {state}{why}; deploy sends no change set. "
                       f"{found['stack_action']}"}  # fmt: skip


def _upload(clients: MoveClients, inputs: MoveInputs, name: str, body: str) -> str:
    """Put the template, and nothing else, in the customer's bucket; return its URL."""
    if clients.sts is None or clients.s3 is None:  # only `deploy` builds these two clients
        raise RuntimeError("the template upload needs the S3 and STS clients, built for deploy")
    bucket, key = str(inputs.template_bucket), f"{name}/{TEMPLATE}"
    account = clients.sts.get_caller_identity()["Account"]
    clients.s3.put_object(Bucket=bucket, Key=key, Body=body.encode(),
                          ServerSideEncryption="AES256", ExpectedBucketOwner=account)  # fmt: skip
    return f"https://{bucket}.s3.{inputs.region}.amazonaws.com/{key}"


def execute(clients: MoveClients, name: str, change_set: str) -> dict[str, Any]:
    described = clients.cloudformation.describe_change_set(StackName=name, ChangeSetName=change_set)
    if described["Status"] != "CREATE_COMPLETE" or described.get("ExecutionStatus") != "AVAILABLE":
        raise MoveError(f"change set {change_set} is {described['Status']}/"
                        f"{described.get('ExecutionStatus')}: run deploy again")  # fmt: skip
    clients.cloudformation.execute_change_set(StackName=name, ChangeSetName=change_set)
    return {"status": "executing", "stack_name": name, "change_set_name": change_set}


def _deployed(clients: MoveClients, name: str) -> dict[str, str]:
    from src.tools.data_movement.stack_states import stack_kind

    stack = _stack(clients, name)
    if stack is None or stack_kind(stack["StackStatus"]) != "deployed":
        state = "missing" if stack is None else stack["StackStatus"]
        raise MoveError(f"stack {name} is {state}: deploy it first (status says what to do)")
    outputs = _outputs(stack)
    if not outputs.get("ReplicationTaskArn"):
        raise MoveError(f"stack {name} has no ReplicationTaskArn output")
    return outputs


def connection_tests(clients: MoveClients, name: str) -> dict[str, Any]:
    outputs = _deployed(clients, name)
    tested = []
    for role in ("Source", "Target"):
        clients.dms.test_connection(ReplicationInstanceArn=outputs["ReplicationInstanceArn"],
                                    EndpointArn=outputs[f"{role}EndpointArn"])  # fmt: skip
        tested.append(role.lower())
    return {"status": "testing", "stack_name": name, "endpoints": tested}


def start(clients: MoveClients, name: str) -> dict[str, Any]:
    current = status(clients, name)
    if current.get("task_status") != "ready":
        raise MoveError(f"the task is {current.get('task_status')}: start-replication starts a task "
                        "that has never run; read status for where it stands")  # fmt: skip
    if current["phase"] != "ready_to_start":
        raise MoveError(f"both endpoint connections must be successful first ({current['phase']}): "
                        "run test, then status --until connections")  # fmt: skip
    arn = _deployed(clients, name)["ReplicationTaskArn"]
    clients.dms.start_replication_task(
        ReplicationTaskArn=arn, StartReplicationTaskType="start-replication"
    )
    return {"status": "starting", "stack_name": name, "task_arn": arn}


# --- AWS: ending the step, each after the customer's approval (#1896) ------------------------


def _progress(command: str, state: str, waited: int, wait_seconds: int) -> None:
    print(f"{command}: the {state} (waited {waited} s of {wait_seconds} s)", file=sys.stderr)


def _step_stack(clients: MoveClients, name: str) -> dict[str, Any] | None:
    """The step's stack, or None when it is gone; refuses one that is changing."""
    stack = _stack(clients, name)
    if (
        stack is not None
        and stack["StackStatus"].endswith("_IN_PROGRESS")
        and (stack["StackStatus"] not in ("DELETE_IN_PROGRESS", "REVIEW_IN_PROGRESS"))
    ):
        raise MoveError(
            f"stack {name} is {stack['StackStatus']}: wait for it with status --until stack"
        )
    return stack


def _stack_tag_is_this_jobs(name: str, stack: dict[str, Any], job_id: str) -> bool:
    """True when the stack carries this job's tag; refuses one that carries another job's."""
    values = [t.get("Value") for t in stack.get("Tags") or [] if t.get("Key") == JOB_TAG]
    if values and values != [job_id]:
        raise _not_the_step(name, f"the stack's {JOB_TAG} tag is {values}, not [{job_id!r}]")
    return values == [job_id]


def _not_the_step(name: str, why: str) -> MoveError:
    return MoveError(f"stack {name} is not this job's step 1 DMS stack: {why}; stop and teardown "
                     "only end the stack dms-step-1.yaml created for this job (end any other "
                     "stack yourself; restart-validation, resume and retry act on that stack's task only)")  # fmt: skip


def _step_resources(
    clients: MoveClients, name: str, *, partial: bool = False
) -> dict[str, dict[str, Any]]:
    """Every resource of the stack, page by page; exactly the six ``dms-step-1.yaml`` creates or,
    ``partial`` (a create that never completed), only some of them and nothing else."""
    return _check_resources(name, _list_resources(clients, name), partial=partial)


def _list_resources(clients: MoveClients, name: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    pages = clients.cloudformation.get_paginator("list_stack_resources").paginate(StackName=name)
    for page in pages:
        for r in page.get("StackResourceSummaries") or []:
            found[r["LogicalResourceId"]] = r
    return found


def _check_resources(
    name: str, found: dict[str, dict[str, Any]], *, partial: bool
) -> dict[str, dict[str, Any]]:
    kinds = {logical: r["ResourceType"] for logical, r in found.items()}
    expected = (
        {k: v for k, v in STEP_RESOURCES.items() if k in kinds} if partial else STEP_RESOURCES
    )
    if kinds != expected:
        extra = sorted(f"{k} ({v})" for k, v in kinds.items() if STEP_RESOURCES.get(k) != v)
        missing = sorted(k for k in expected if kinds.get(k) != expected[k])
        parts = [f"unexpected: {', '.join(extra)}"] if extra else []
        parts += [f"missing: {', '.join(missing)}"] if missing else []
        raise _not_the_step(
            name, f"its resources are not the six of dms-step-1.yaml ({'; '.join(parts)})"
        )
    return found


def _task(clients: MoveClients, arn: str) -> dict[str, Any] | None:
    from botocore.exceptions import ClientError

    try:
        found: list[dict[str, Any]] | None = clients.dms.describe_replication_tasks(
            Filters=[{"Name": "replication-task-arn", "Values": [arn]}]
        ).get("ReplicationTasks")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundFault":
            return None
        raise
    return found[0] if found else None


def _check_task_is_this_jobs(
    clients: MoveClients, name: str, task: dict[str, Any], job_id: str
) -> None:
    """The task's identifier and its ``modernizer:job-id`` tag both name this job."""
    from src.tools.data_movement.dms_step import task_identifier

    expected = task_identifier(job_id)
    if task.get("ReplicationTaskIdentifier") != expected:
        raise _not_the_step(
            name, f"its task is {task.get('ReplicationTaskIdentifier')!r}, not {expected!r}"
        )
    tags = clients.dms.list_tags_for_resource(ResourceArn=task["ReplicationTaskArn"])
    job_tags = [
        t.get("Value") for t in tags.get("TagList") or [] if t.get("Key") == "modernizer:job-id"
    ]
    if job_tags != [job_id]:
        raise _not_the_step(
            name, f"its task's modernizer:job-id tag is {job_tags or 'missing'}, not [{job_id!r}]"
        )


def _live_task(
    clients: MoveClients, name: str, resources: dict[str, dict[str, Any]], job_id: str
) -> dict[str, Any] | None:
    """The stack's task, checked to be this job's; None once the task is gone (or, in a create
    that never completed, was never made)."""
    resource = resources.get("ReplicationTask")
    if resource is None or resource.get("ResourceStatus") == "DELETE_COMPLETE":
        return None
    arn = resource.get("PhysicalResourceId")
    if not arn:
        raise _not_the_step(name, "its ReplicationTask has no physical id")
    task = _task(clients, arn)
    if task is not None:
        _check_task_is_this_jobs(clients, name, task, job_id)
    return task


def _this_jobs_task(
    clients: MoveClients, name: str, job_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(stack, task): the step's stack and its task, both checked to be this job's; each None
    once it is gone."""
    stack = _step_stack(clients, name)
    if stack is None:
        return None, None
    _, resources = _owned_resources(clients, name, stack, job_id)
    return stack, _live_task(clients, name, resources, job_id)


def _owned_resources(
    clients: MoveClients, name: str, stack: dict[str, Any], job_id: str
) -> tuple[bool, dict[str, dict[str, Any]]]:
    """(tagged, resources): no other job's tag on the stack, and its resources exactly the six
    of ``dms-step-1.yaml``. A stack whose create never completed (rolled back, failed, or a
    change set never executed; #2063) may hold fewer, never another, and only with this job's
    own stack tag: the task and the instance and endpoints left are checked as usual."""
    from src.tools.data_movement.stack_states import NEVER_CREATED

    tagged = _stack_tag_is_this_jobs(name, stack, job_id)
    never = stack["StackStatus"] in NEVER_CREATED
    if never and not tagged:
        raise _untagged_failed_create(name, stack)
    found = _list_resources(clients, name)
    if (
        not never
        and stack["StackStatus"] == "DELETE_FAILED"
        and ({k: r["ResourceType"] for k, r in found.items()} != STEP_RESOURCES)
    ):
        # A delete that failed after a failed create (#2063): the stack's own events tell
        # whether its create ever completed; read-only, and only for a stack that is not whole.
        never = _create_never_completed(clients, stack)
    if not never:
        return tagged, _check_resources(name, found, partial=False)
    if not tagged:
        raise _untagged_failed_create(name, stack)
    return tagged, _check_resources(name, found, partial=True)


def _untagged_failed_create(name: str, stack: dict[str, Any]) -> MoveError:
    return _not_the_step(name, f"its create never completed ({stack['StackStatus']}), and such a "
                               f"stack is ended only when its own {JOB_TAG} tag names this job")  # fmt: skip


def _create_never_completed(clients: MoveClients, stack: dict[str, Any]) -> bool:
    """True only when every event of the stack was read (at most ``MAX_EVENT_PAGES`` pages) and
    none says the stack reached a deployed status; a longer history counts as completed."""
    from src.tools.data_movement.stack_states import create_never_completed

    events: list[dict[str, Any]] = []
    pages = clients.cloudformation.get_paginator("describe_stack_events").paginate(
        StackName=stack.get("StackId") or stack["StackName"]
    )
    for count, page in enumerate(pages, start=1):
        events += page.get("StackEvents") or []
        if count >= MAX_EVENT_PAGES and page.get("NextToken"):
            return False
    return create_never_completed(events)


def _wait_task(
    clients: MoveClients,
    arn: str,
    current: dict[str, Any] | None,
    state: str | None,
    settled: Callable[[str | None], bool],
    command: str,
    waited: int,
    wait_seconds: int,
    interval: int,
    sleep: Callable[[float], None],
) -> tuple[dict[str, Any] | None, str | None, int]:
    """Poll the task until ``settled(state)``, the task is gone or ``wait_seconds`` is up, one
    progress line per poll; ``waited`` is what an earlier wait of the same run already used."""
    while not settled(state) and waited + interval <= wait_seconds:
        sleep(interval)
        waited += interval
        current = _task(clients, arn)
        state = "deleted" if current is None else current.get("Status")
        _progress(command, f"task is {state}", waited, wait_seconds)
        if current is None:
            break
    return current, state, waited


class _StopSettle:
    """A ``_wait_task`` predicate (#2366): the task is gone, or it read not running
    (``TASK_IDLE``) on ``STOP_SETTLE_READS`` reads in a row spanning ``STOP_SETTLE_SECONDS``
    at ``interval`` apart. Called once per read; a read that it runs again starts over."""

    def __init__(self, interval: int) -> None:
        self.interval = interval
        self.reads = 0  # the not-running reads in a row so far
        self.flapped = False  # it read not running, then running again
        self.done = False

    def __call__(self, state: str | None) -> bool:
        if state == "deleted":
            self.done = True
            return True
        if state in TASK_IDLE:
            self.reads += 1
        else:
            self.flapped = self.flapped or self.reads > 0
            self.reads = 0
        span = (self.reads - 1) * self.interval
        self.done = self.reads >= STOP_SETTLE_READS and span >= STOP_SETTLE_SECONDS
        return self.done

    def fields(self) -> dict[str, Any]:
        """What the line says about the settle: the reads in a row, and a flap seen."""
        out: dict[str, Any] = {"settled": self.done, "stopped_reads": self.reads}
        if self.flapped:
            out["settle_note"] = ("DMS read the task stopped, then running again a moment later, "
                                  "so the wait went on until it read stopped "
                                  f"{STOP_SETTLE_READS} times in a row over "
                                  f"{STOP_SETTLE_SECONDS} s")  # fmt: skip
        return out


def settle_interval(interval: int) -> int:
    """The poll interval of a stop's wait and its settle: the configured one, at most
    ``SETTLE_POLL_SECONDS``, so a settle of ``STOP_SETTLE_READS`` reads over
    ``STOP_SETTLE_SECONDS`` fits in ``MAX_WAIT_SECONDS`` at any ``--interval-seconds``."""
    return min(interval, SETTLE_POLL_SECONDS)


def recently_stopped(task: dict[str, Any]) -> bool:
    """DMS's ``StopDate`` for the task is at most ``STOP_SETTLE_SECONDS`` ago: a running read now
    may be DMS still settling that stop (#2366), not a task that runs again."""
    since = _seconds_since((task.get("ReplicationTaskStats") or {}).get("StopDate"))
    return since is not None and since <= STOP_SETTLE_SECONDS


def _not_settled(task: dict[str, Any] | None, then: str) -> str:
    """Why a stop is not settled at the deadline, for a task that reads not running, and
    ``then``: what settles it."""
    return (f"{dms_reports(task)}, but not yet on {STOP_SETTLE_READS} reads in a row over "
            f"{STOP_SETTLE_SECONDS} s (DMS can read a stopped task running again a moment later): "
            f"{then}")  # fmt: skip


def _settle(
    clients: MoveClients,
    task: dict[str, Any],
    command: str,
    waited: int,
    wait_seconds: int,
    interval: int,
    sleep: Callable[[float], None],
    *,
    fresh: bool = False,
) -> tuple[dict[str, Any] | None, _StopSettle, int]:
    """Wait until a task that reads not running settles (``_StopSettle``): (the task's last
    read, None once gone; the settle; waited). ``task`` is a read made just now and counts as
    the first read; ``fresh``: it is older, so only the reads from here on count."""
    interval = settle_interval(interval)
    settle = _StopSettle(interval)
    current, _, waited = _wait_task(clients, task["ReplicationTaskArn"], task,
                                    None if fresh else task.get("Status"), settle, command,
                                    waited, wait_seconds, interval, sleep)  # fmt: skip
    if current is None:
        settle.done = True
    return current, settle, waited


def _stop_task(
    clients: MoveClients,
    task: dict[str, Any],
    command: str,
    wait_seconds: int,
    interval: int,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """Stop this job's running task and wait until the stop has settled (``_StopSettle``); a
    task not running is left as is. ``reached`` true: the task read not running on
    ``STOP_SETTLE_READS`` polls in a row over ``STOP_SETTLE_SECONDS``, or it is gone."""
    arn = task["ReplicationTaskArn"]
    state = task.get("Status")
    if state in TASK_IDLE:
        return {"task": task, "already_stopped": True, "reached": True, "waited_seconds": 0}
    if state in TASK_RUNNING:
        clients.dms.stop_replication_task(ReplicationTaskArn=arn)
        state = "stopping"
    elif state != "stopping":
        raise MoveError(f"{dms_reports(task)}: wait until it is running or stopped, then run "
                        f"{command} again (status shows where it stands)")  # fmt: skip
    interval = settle_interval(interval)
    settle = _StopSettle(interval)
    current, state, waited = _wait_task(clients, arn, task, state, settle, command, 0,
                                        wait_seconds, interval, sleep)  # fmt: skip
    reached = current is None or settle.done
    out = {"task": current, "already_stopped": False, "reached": reached,
           "waited_seconds": waited, **settle.fields()}  # fmt: skip
    if current is None:
        out["settled"] = True
    elif not reached and state in TASK_IDLE:
        out["settle_message"] = _not_settled(current, "teardown reads the task until its stop "
                                             "settles before it deletes the stack")  # fmt: skip
    return out


def stop(
    clients: MoveClients,
    name: str,
    job_id: str,
    wait_seconds: int,
    interval: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Stop the step's task and wait until the stop has settled (``_stop_task``); a task not
    running is left as is. ``stopping``: not settled by the deadline (``settle_message`` says so
    when the last read was already not running)."""
    stack, task = _this_jobs_task(clients, name, job_id)
    if stack is None:
        return {"status": "no_stack", "stack_name": name}
    if task is None:
        return {"status": "no_task", "stack_name": name, **_task_report(None)}
    out = {"stack_name": name, "task_arn": task["ReplicationTaskArn"]}
    stopped = _stop_task(clients, task, "stop", wait_seconds, interval, sleep)
    if stopped["already_stopped"]:
        return {"status": "stopped", **out, **_task_report(task), "already_stopped": True}
    settle: dict[str, Any] = {k: stopped[k] for k in ("settled", "stopped_reads", "settle_note", "settle_message")
              if k in stopped}  # fmt: skip
    return {"status": "stopped" if stopped["reached"] else "stopping", **out,
            **_task_report(stopped["task"]), "already_stopped": False,
            "reached": stopped["reached"], "waited_seconds": stopped["waited_seconds"],
            **settle}  # fmt: skip


def _owned_task(clients: MoveClients, name: str, job_id: str, verb: str) -> dict[str, Any]:
    """This job's step task, checked as ``stop`` checks it; an error when there is none."""
    stack, task = _this_jobs_task(clients, name, job_id)
    if stack is None or task is None:
        what = "no stack" if stack is None else "no task"
        raise MoveError(f"stack {name}: {what}, nothing to {verb} (status shows where it stands)")
    return task


def _start_and_wait(
    clients: MoveClients,
    task: dict[str, Any],
    start_type: str,
    command: str,
    waited: int,
    wait_seconds: int,
    interval: int,
    sleep: Callable[[float], None],
) -> tuple[dict[str, Any] | None, str, int]:
    """Start this job's task with ``start_type`` and wait until it runs: (task, outcome, waited).

    Right after the call DMS may still read the task's earlier status, so the wait goes on
    through it and through ``starting``. The outcome is ``running``; ``starting`` (starting, or a
    stopped task still reading stopped, at the deadline); or ``failed`` (it failed, still reads
    failed, went back to its earlier status after it had started, or is gone)."""
    arn, before = task["ReplicationTaskArn"], task.get("Status")
    clients.dms.start_replication_task(ReplicationTaskArn=arn, StartReplicationTaskType=start_type)
    moved = False

    def settled(state: str | None) -> bool:
        nonlocal moved
        moved = moved or state != before
        return moved and state != "starting"

    current, state, waited = _wait_task(clients, arn, task, before, settled, command, waited,
                                        wait_seconds, interval, sleep)  # fmt: skip
    if state == "running":
        return current, "running", waited
    if state == "starting" or (state == before == "stopped" and not moved):
        return current, "starting", waited
    return current, "failed", waited


def _started(outcome: str, names: tuple[str, str, str]) -> str:
    """The line's status for a start's outcome: (running, starting, failed) names."""
    return dict(zip(("running", "starting", "failed"), names, strict=True))[outcome]


def restart_validation(
    clients: MoveClients,
    name: str,
    job_id: str,
    wait_seconds: int,
    interval: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Restart DMS validation (#2048): stop this job's task, then resume it.

    The task is stopped and waited on as ``stop`` does, then started with ``resume-processing``
    (CDC resumes from its checkpoint, no table reloads) and waited on until it runs; both waits
    share ``wait_seconds``. A task a previous run left stopped is only resumed. A task neither
    running nor stopped (failed, never started, changing) is refused, and one that has not
    stopped by the deadline is not resumed: ``stopping``, and the same run again finishes it."""
    task = _owned_task(clients, name, job_id, "restart")
    state = task.get("Status")
    if state not in TASK_RUNNING | {"stopping", "stopped"}:
        raise MoveError(f"{dms_reports(task)}: {RESTART} resumes only a task that was running "
                        "(status shows where it stands)")  # fmt: skip
    out = {"stack_name": name, "task_arn": task["ReplicationTaskArn"]}
    stopped = _stop_task(clients, task, RESTART, wait_seconds, interval, sleep)
    current, waited = stopped["task"], stopped["waited_seconds"]
    if not stopped["reached"] or current is None:
        return {"status": "stopping" if current else "no_task", **out, **_task_report(current),
                "resumed": False, "reached": False, "waited_seconds": waited}  # fmt: skip
    current, outcome, waited = _start_and_wait(clients, current, "resume-processing", RESTART,
                                               waited, wait_seconds, interval, sleep)  # fmt: skip
    return {"status": _started(outcome, ("restarted", "starting", "resume_failed")), **out,
            **_task_report(current), "resumed": True, "reached": outcome == "running",
            "waited_seconds": waited}  # fmt: skip


# DescribeTableStatistics' TableState once a table's full load finished (DMS API Reference,
# TableStatistics: "Table does not exist | Before load | Full load | Table completed | Table
# cancelled | Table error | Table is being reloaded"); compared case-folded.
TABLE_COMPLETED = "table completed"
BEFORE_LOAD = "before load"  # a table DMS has not started to load (#2365)


def _not_this_command(
    command: str,
    task: dict[str, Any],
    plan: str | None,
    why: list[str],
    tables: list[dict[str, Any]],
    steps: StepsContext,
) -> dict[str, Any]:
    """The refusal of a command the shared rule does not name: the customer's steps when neither
    would run, else a pointer to the one that would (never to one that would refuse too)."""
    if plan == "steps":
        return {"status": "error", "kind": "target_may_hold_rows",
                "task_arn": task["ReplicationTaskArn"], **_task_report(task),
                "message": f"DMS may have written rows to Aurora ({'; '.join(why)}), and a "
                           f"{command} over them appends duplicates or hits key errors, so "
                           f"{command} refuses (and so would {RETRY if command == RESUME else RESUME}). "
                           "The modernizer never connects to your databases: empty the step's "
                           "tables on Aurora yourself, then reload the task (customer_steps)",
                **customer_steps(task, tables, steps)}  # fmt: skip
    other = {
        RESUME: "a stopped task whose full load finished: run resume",
        RETRY: "a task DMS's statistics show never wrote to Aurora: run retry",
    }[str(plan)]
    raise MoveError(f"{dms_reports(task)}: {command} does not cover this task; {other}")


def _state_pointer(command: str, task: dict[str, Any]) -> MoveError:
    state = str(task.get("Status"))
    pointer = {"ready": "a task that never ran: run start",
               "stopping": "wait until it has stopped (status --until task_stopped), then run "
                           f"{command} again",
               "running": f"the task is running: nothing to {command}",
               "starting": f"the task is starting: nothing to {command}"}.get(
        state, "status shows where it stands")  # fmt: skip
    return MoveError(f"{dms_reports(task)}: {command} acts only on a stopped or failed task; "
                     f"{pointer}")  # fmt: skip


def _recover(
    command: str,
    clients: MoveClients,
    name: str,
    job_id: str,
    wait_seconds: int,
    interval: int,
    steps: StepsContext,
    sleep: Callable[[float], None],
    target_empty: bool = False,
) -> dict[str, Any]:
    """``resume`` or ``retry``: run it only when ``recovery_plan`` names it (#2061); ``retry``
    also only with ``target_empty``, the customer's confirmation that the empty-target check
    names no table on Aurora (#2365)."""
    task = _owned_task(clients, name, job_id, command)
    if task.get("Status") not in ("stopped", "failed"):
        raise _state_pointer(command, task)
    arn = task["ReplicationTaskArn"]
    rows = _table_statistics(clients, arn)
    plan, why = recovery_plan(task, rows)
    out = {"stack_name": name, "task_arn": arn}
    if plan != command:
        return {**out, **_not_this_command(command, task, plan, why, rows, steps)}
    if command == RETRY and not target_empty:
        return {"status": "error", "kind": "needs_empty_target", **out, **_task_report(task),
                "message": f"{RETRY_NEEDS}: run the empty_target check on Aurora (read-only); "
                           "once it names no table, run retry again with --target-empty. "
                           "retry sent nothing",
                **_empty_target_fields(steps)}  # fmt: skip
    start_type, names = {RESUME: ("resume-processing", ("resumed", "starting", "resume_failed")),
                         RETRY: ("reload-target", ("retried", "starting", "retry_failed"))}[command]  # fmt: skip
    current, outcome, waited = _start_and_wait(clients, task, start_type, command, 0,
                                               wait_seconds, interval, sleep)  # fmt: skip
    return {"status": _started(outcome, names), **out, **_task_report(current),
            "tables_checked": len(rows), "reached": outcome == "running",
            "waited_seconds": waited}  # fmt: skip


def resume(
    clients: MoveClients,
    name: str,
    job_id: str,
    wait_seconds: int,
    interval: int,
    *,
    steps: StepsContext,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Start this job's stopped task again with ``resume-processing`` and wait until it runs
    (#2061), only when ``recovery_plan`` says ``resume``: its full load finished.

    For a full-load-and-cdc task, ``resume-processing`` "replicate[s] the changes from the last
    stop position", but for the full load it "will reload any tables that were partially loaded
    or not yet loaded" (DMS API Reference, StartReplicationTask). Under ``TargetTablePrepMode:
    DO_NOTHING`` such a reload appends duplicates or hits key errors, so any other stopped or
    failed task is refused: with a pointer to ``retry`` when retry would run, otherwise with the
    customer's steps (``target_may_hold_rows``). Only an allowed resume reloads nothing."""
    return _recover(RESUME, clients, name, job_id, wait_seconds, interval, steps, sleep)


def _never_wrote(task: dict[str, Any], rows: list[dict[str, Any]]) -> list[str]:
    """Why the task may have written to Aurora; empty only when DMS's statistics show it never
    did (#2365). Each table decides from its own statistics: it is still ``Before load``, every
    write counter is 0 and it was never reloaded; and the task's own statistics show no full
    load progress and no table loaded, loading or errored. Neither ``FullLoadStartDate`` ("the
    date the replication task full load was started", DMS API Reference, ReplicationTaskStats)
    nor a table's ``FullLoadStartTime`` decides it: DMS sets the first even for a task that fails
    at once, before any table loads, and reports the second as the epoch for a table never
    loaded. Only with no table statistics at all does a started full load still refuse: then
    nothing shows what the full load did. A table is named with what its statistics show, never
    as loaded when it holds no row."""
    stats = task.get("ReplicationTaskStats") or {}
    started = not rows and stats.get("FullLoadStartDate") is not None
    why = ["its full load started" if started else "",
           "its full load made progress" if stats.get("FullLoadProgressPercent") else "",
           *(f"{k} is {stats[k]}" for k in ("TablesLoaded", "TablesLoading", "TablesErrored")
             if stats.get(k))]  # fmt: skip
    from src.tools.data_movement.table_errors import never_wrote, table_name

    for r in rows:
        table = table_name(r)
        why += never_wrote(r)  # the per-table rule reload-tables uses too
        state = str(r.get("TableState") or "")
        if state.casefold() != BEFORE_LOAD:
            why.append(f"{table} is {state or 'in no state DMS names'}")
    return [w for w in why if w]


def _quoted_table(family: str | None, schema: str, table: str) -> str:
    quote = '"' if family == "postgresql" else "`"
    return ".".join(f"{quote}{part.replace(quote, quote * 2)}{quote}" for part in (schema, table))


def _truncate_sql(family: str | None, tables: list[tuple[str, str]]) -> list[str]:
    """The steps that empty ``tables`` on Aurora, each SQL entry SQL only (never run here)."""
    mysql = " ".join(["SET FOREIGN_KEY_CHECKS = 0;",
                      *(f"TRUNCATE TABLE {_quoted_table('mysql', s, t)};" for s, t in tables),
                      "SET FOREIGN_KEY_CHECKS = 1;"])  # fmt: skip
    pg = f"TRUNCATE TABLE {', '.join(_quoted_table('postgresql', s, t) for s, t in tables)};"
    pg_note = ("If PostgreSQL refuses because another table references one of these, add that "
               "table to the same TRUNCATE statement.")  # fmt: skip
    if family == "mysql":
        return ["On Aurora MySQL, run:", mysql]
    if family == "postgresql":
        return ["On Aurora PostgreSQL, run:", pg, pg_note]
    return ["On Aurora MySQL, run:", mysql, "On Aurora PostgreSQL, run:", pg, pg_note]


def customer_steps(
    task: dict[str, Any], tables: list[dict[str, Any]], steps: StepsContext
) -> dict[str, Any]:
    """The customer's own steps when no command may reload: empty every table of the step on
    Aurora, then reload the task themselves. Each SQL entry is SQL only; never run here."""
    names = [(str(r.get("SchemaName")), str(r.get("TableName"))) for r in tables]
    empty = (_truncate_sql(steps.family, names) if names else
             ["Empty every table step-1.ddl.sql created (DMS lists no table for this task)."])  # fmt: skip
    return {"tables_to_empty": [f"{s}.{n}" for s, n in names], "customer_steps": [
        "Fix what stopped the task first (its hint and last_failure): a reload before the fix "
        "fails the same way.",
        "On the Aurora cluster (the target), never on the source, as a user that may truncate "
        "these tables, empty every table of the step:",
        *empty,
        "Then reload the task from the start, with your own credentials: aws dms "
        f"start-replication-task --replication-task-arn {task['ReplicationTaskArn']} "
        f"--start-replication-task-type reload-target --region {steps.region}",
        "Then run /move step-1 again: it goes on at Prove.",
    ]}  # fmt: skip


def retry(
    clients: MoveClients,
    name: str,
    job_id: str,
    wait_seconds: int,
    interval: int,
    *,
    steps: StepsContext,
    sleep: Callable[[float], None] = time.sleep,
    target_empty: bool = False,
) -> dict[str, Any]:
    """Reload this job's failed task, or a stopped one that cannot resume, from the start
    (``reload-target``) and wait until it runs, only when ``recovery_plan`` says ``retry``: DMS's
    statistics show the task never wrote to Aurora (#2061, ``_never_wrote``), and only with
    ``target_empty`` (#2365): those statistics restart with each reload, so the customer's own
    empty-target check on Aurora is what shows no earlier attempt left rows.

    With ``TargetTablePrepMode: DO_NOTHING`` a reload over rows already on Aurora appends
    duplicates or hits key errors, and DMS's table statistics restart with each reload, so
    counters of 0 alone do not prove the tables are empty: any table past ``Before load``, any
    reload and any task-level sign of a full load refuses with the customer's own steps (empty the tables on Aurora, then reload the task themselves), or
    with a pointer to ``resume`` when resume would run. Nothing here connects to a database."""
    return _recover(
        RETRY, clients, name, job_id, wait_seconds, interval, steps, sleep, target_empty
    )


def _running_task(clients: MoveClients, name: str, job_id: str, command: str) -> dict[str, Any]:
    """This job's task, checked as ``stop`` checks it, and running: DMS reloads or revalidates
    the tables of a running task only."""
    task = _owned_task(clients, name, job_id, command)
    if task.get("Status") != "running":
        raise MoveError(f"{dms_reports(task)}: {command} acts only on a running task "
                        "(status shows where it stands)")  # fmt: skip
    return task


def reload_tables(clients: MoveClients, name: str, job_id: str, *,
                  steps: StepsContext) -> dict[str, Any]:  # fmt: skip
    """Reload this job's errored tables (``ReloadTables``, ``data-reload``; #2064), only when
    DMS's statistics show no errored table was ever written to (``table_errors.reload_plan``):
    with ``TargetTablePrepMode: DO_NOTHING`` a reload into a table that holds rows appends
    duplicates or fails on the same keys. Otherwise it refuses with ``target_may_hold_rows``
    and the customer's ``table_steps`` (empty the tables on Aurora, then reload them)."""
    from src.tools.data_movement import table_errors as te

    task = _running_task(clients, name, job_id, RELOAD_TABLES)
    arn = task["ReplicationTaskArn"]
    rows = _table_statistics(clients, arn)
    plan, why, tables = te.reload_plan(task, rows)
    out = {"stack_name": name, "task_arn": arn, **_task_report(task)}
    if plan is None:
        raise MoveError(f"{RELOAD_TABLES}: {'; '.join(why)}, nothing to reload")
    names = [f"{s}.{t}" for s, t in tables]
    if plan == "steps":
        return {"status": "error", "kind": "target_may_hold_rows", **out,
                "tables_to_empty": names,
                "message": f"DMS may have written rows to these tables on Aurora ({'; '.join(why)}), "
                           f"and a reload over them appends duplicates or hits key errors, so "
                           f"{RELOAD_TABLES} refuses. The modernizer never connects to your "
                           "databases: empty the tables on Aurora yourself, then reload them "
                           "(table_steps)",
                "table_steps": te.table_steps(arn, steps.region, tables,
                                              _truncate_sql(steps.family, tables))}  # fmt: skip
    try:
        calls = te.reload(clients.dms, arn, tables, "data-reload")
    except te.PartialReload as exc:
        raise MoveError(str(exc)) from None
    return {"status": "reloading", **out, "tables_reloaded": names, "calls": calls}


def revalidate(clients: MoveClients, name: str, job_id: str) -> dict[str, Any]:
    """Revalidate this job's tables with failed or suspended records (``ReloadTables``,
    ``validate-only``; #2064): DMS validates them again and reloads no data. Refused unless the
    task runs with validation on and such a table exists."""
    from src.tools.data_movement import table_errors as te

    task = _running_task(clients, name, job_id, REVALIDATE)
    if validation_enabled(task) is False:
        raise MoveError(f"{REVALIDATE}: the task turns validation off, nothing to revalidate")
    arn = task["ReplicationTaskArn"]
    tables = te.revalidate_tables(_table_statistics(clients, arn))
    if not tables:
        raise MoveError(f"{REVALIDATE}: no table has failed or suspended validation records")
    try:
        calls = te.reload(clients.dms, arn, tables, "validate-only")
    except te.PartialReload as exc:
        raise MoveError(str(exc)) from None
    return {"status": "revalidating", "stack_name": name, "task_arn": arn, **_task_report(task),
            "tables_revalidated": [f"{s}.{t}" for s, t in tables], "calls": calls}  # fmt: skip


def _resources_are_this_jobs(
    clients: MoveClients, name: str, resources: dict[str, dict[str, Any]], job_id: str
) -> bool:
    """True when the stack's replication instance or endpoints still exist and every one of them
    carries this job's tag; refuses one that carries another job's tag or none."""
    from botocore.exceptions import ClientError

    owned = False
    for logical in ("ReplicationInstance", "SourceEndpoint", "TargetEndpoint"):
        resource = resources.get(logical) or {}
        arn = resource.get("PhysicalResourceId")
        if resource.get("ResourceStatus") == "DELETE_COMPLETE" or not arn:
            continue
        try:
            tags = clients.dms.list_tags_for_resource(ResourceArn=arn).get("TagList") or []
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundFault":
                continue
            raise
        values = [t.get("Value") for t in tags if t.get("Key") == JOB_TAG]
        if values != [job_id]:
            raise _not_the_step(
                name, f"its {logical}'s {JOB_TAG} tag is {values or 'missing'}, not [{job_id!r}]"
            )
        owned = True
    return owned


def teardown(
    clients: MoveClients,
    name: str,
    job_id: str,
    wait_seconds: int,
    interval: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
    family: str | None = None,
) -> dict[str, Any]:
    """``_delete_step_stack``'s line, with what is left on the source (#2060): the stack never
    held the PostgreSQL replication slot DMS made, so deleting it leaves the slot behind."""
    from src.tools.data_movement.source_retention import source_followups

    result = _delete_step_stack(clients, name, job_id, wait_seconds, interval, sleep=sleep)
    return {**result, **source_followups(family)}


def _delete_step_stack(
    clients: MoveClients,
    name: str,
    job_id: str,
    wait_seconds: int,
    interval: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Delete the step's stack once its task is not running and its stop has settled, and wait
    until it is gone.

    Only on the step's own stack, established from AWS state and never from a local file:
    exactly the six resources of ``dms-step-1.yaml``, no other job's tag on the stack, and a
    task whose identifier and tag name this job or, once the task is gone, a replication
    instance or endpoint carrying this job's tag (or this job's stack tag). A stopped or failed
    task is read until its stop settles (``_StopSettle``, #2366) before any delete. One
    ``DeleteStack`` per run, and one more only when that delete fails because DMS still treated
    the task as running (the ``ReplicationTask``'s ``DELETE_FAILED`` event says it "is
    running"): the stop is settled again first. A stack already being deleted is only waited
    on; any other ``DELETE_FAILED`` seen while waiting is reported, so a new delete needs a new
    run (and a new approval)."""
    stack = _step_stack(clients, name)
    if stack is None:
        return {"status": "deleted", "stack_name": name, "already_deleted": True}
    tagged, resources = _owned_resources(clients, name, stack, job_id)
    task = _live_task(clients, name, resources, job_id)
    if task is None and not (_resources_are_this_jobs(clients, name, resources, job_id) or tagged):
        raise _not_the_step(name, "its task is gone and no replication instance, endpoint or "
                                  f"stack tag shows {job_id!r} owns it")  # fmt: skip
    if task is not None and task.get("Status") not in TASK_IDLE and not recently_stopped(task):
        raise MoveError(f"{dms_reports(task)}: run stop first; CloudFormation "
                        "cannot delete a running replication task")  # fmt: skip
    # The stack checked above, by its id: a stack re-created under the same name is not it.
    stack_id = stack.get("StackId") or name
    deleting = stack["StackStatus"] == "DELETE_IN_PROGRESS"
    if not deleting and stack.get("EnableTerminationProtection"):
        from src.tools.data_movement.stack_states import protection_message

        raise MoveError(f"teardown sends no delete: {protection_message(name)}")
    waited, settle_fields = 0, dict[str, Any]()
    if not deleting and task is not None:
        try:
            task, waited, settle_fields = _settled_before_delete(clients, task, waited,
                                                                 wait_seconds, interval, sleep)  # fmt: skip
        except MoveError as exc:
            raise MoveError(f"{exc}; teardown sent no delete for stack {name}") from None
    if not deleting:
        clients.cloudformation.delete_stack(StackName=stack_id)
    state, retried = "DELETE_IN_PROGRESS", None
    # What DMS reported for the task when the delete was decided (gone: no such task).
    out = {"stack_name": name, "stack_id": stack_id, "already_deleted": False,
           **_task_report(task), **settle_fields}  # fmt: skip
    while waited + interval <= wait_seconds:
        sleep(interval)
        waited += interval
        current = _stack(clients, stack_id)
        state = "deleted" if current is None else current["StackStatus"]
        state = "deleted" if state == "DELETE_COMPLETE" else state  # by id, a gone stack stays
        _progress("teardown", f"stack is {state}", waited, wait_seconds)
        if state == "deleted":
            break
        if state != "DELETE_FAILED":
            continue
        refused = None if retried or task is None else _delete_refused_running(clients, current)
        if refused is None or task is None:
            # Not an error: the same state status --until stack reports; a new delete needs a
            # new run and a new approval.
            return {"status": "delete_failed", **out, "reached": False, "waited_seconds": waited,
                    "stack_reason": (current or {}).get("StackStatusReason"),
                    **({"delete_retried": True, "first_delete_failure": retried}
                       if retried else {})}  # fmt: skip
        # DMS refused the delete as running although the task read stopped: settle the stop
        # again, then delete once more (#2366).
        retried = refused
        _progress("teardown", "delete was refused: DMS still treated the task as running; "
                  "waiting for the stop to settle, then deleting again", waited, wait_seconds)  # fmt: skip
        try:
            task, waited, settle_fields = _settled_before_delete(
                clients, task, waited, wait_seconds, interval, sleep, fresh=True
            )
        except MoveError as exc:
            return {"status": "delete_failed", **out, "reached": False, "waited_seconds": waited,
                    "stack_reason": (current or {}).get("StackStatusReason"),
                    "first_delete_failure": refused,
                    "retry_refused": f"{exc}; teardown sent no second delete"}  # fmt: skip
        out.update({**_task_report(task), **settle_fields})
        clients.cloudformation.delete_stack(StackName=stack_id)
        state = "DELETE_IN_PROGRESS"
    reached = state == "deleted"
    return {"status": "deleted" if reached else "deleting", **out, "reached": reached,
            "waited_seconds": waited,
            **({"delete_retried": True, "first_delete_failure": retried} if retried else {})}  # fmt: skip


def _settled_before_delete(
    clients: MoveClients,
    task: dict[str, Any],
    waited: int,
    wait_seconds: int,
    interval: int,
    sleep: Callable[[float], None],
    *,
    fresh: bool = False,
) -> tuple[dict[str, Any] | None, int, dict[str, Any]]:
    """Teardown's wait before a delete (#2366): a task that never started has no stop to settle;
    any other is read until its stop settles, a running read DMS gives within the settle period
    after its stop (``recently_stopped``) included: the decision comes after the settle.
    ``fresh`` (the retry after an "is running" refusal): every task is read again first.
    Refuses, sending no delete, a task that still runs or has not settled by the deadline."""
    if not fresh and task.get("Status") in TASK_IDLE - TASK_STOPPED:  # never started
        return task, waited, {}
    current, settle, waited = _settle(clients, task, "teardown", waited, wait_seconds, interval,
                                      sleep, fresh=fresh)  # fmt: skip
    if settle.done:
        return current, waited, settle.fields()
    if current is not None and current.get("Status") not in TASK_IDLE:
        raise MoveError(f"{dms_reports(current)}: it still reads running after the settle "
                        f"period ({STOP_SETTLE_SECONDS} s); run stop first, then teardown "
                        "(CloudFormation cannot delete a running replication task)")  # fmt: skip
    raise MoveError(_not_settled(current, "run teardown again to finish the wait"))


def _delete_refused_running(clients: MoveClients, stack: dict[str, Any] | None) -> str | None:
    """The reason of a delete that failed because DMS still treated the task as running (the
    ``ReplicationTask``'s failure in the latest operation says it "is running"); else None.
    Read-only (``DescribeStackEvents``)."""
    from src.tools.data_movement.stack_states import first_failure

    if stack is None:
        return None
    failure = first_failure(_stack_events(clients, stack)) or {}
    reason = str(failure.get("reason") or "")
    if failure.get("logical_id") == "ReplicationTask" and DELETE_REFUSED_RUNNING.search(reason):
        return reason
    return None


# --- Verify (#1998): optional scripts the customer runs; nothing connects to a database ---

VERIFY_SHOWN = 50  # tables named on a printed line; verify.json names every one


def verify_step(
    command: str, root: str, db: str, job_id: str, inputs: MoveInputs
) -> dict[str, Any]:
    """``verify-scripts``: write step 1's read-only comparison scripts and ``verify.md``.
    ``verify``: read the customer's output files strictly and write ``verify.json``; a
    refused file, or none yet, removes an earlier result. No AWS call; it never changes the
    gate."""
    from src.contracts.verify_result import VerifyResult
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import load_step1, step_target_database
    from src.tools.data_movement.verify_check import VerifyOutputError, read_verify
    from src.tools.data_movement.verify_scripts import OUTPUTS, write_verify_scripts

    store = LocalArtifactStore(base_dir=root)
    step = load_step1(store, db, job_id, with_ddl=False)
    key = f"{db}/{job_id}/data-movement/step-1/verify.json"
    step_dir = _step_dir(root, db, job_id)
    gate = "verify is optional and does not change the gate"
    if command == VERIFY_SCRIPTS:
        store.delete(key)  # a result read from the earlier scripts' files is stale
        for name in OUTPUTS.values():  # and so are those files: none may decide a result
            (step_dir / name).unlink(missing_ok=True)
        target_db = step_target_database(step, inputs.target_database_name)
        made = write_verify_scripts(step.contract, step.contract_sha256, step_dir,
                                    source_engine=step.plan.source.engine,
                                    target_database=target_db)  # fmt: skip
        return {"status": "ready", "tables": made.tables, "columns": made.columns,
                "not_checked": [{"table_id": t, "reason": r} for t, r in made.not_checked][:VERIFY_SHOWN],
                "files": made.files, "gate": gate}  # fmt: skip
    try:
        result = read_verify(step_dir, step.contract, job_id=job_id, database_name=db,
                             contract_sha=step.contract_sha256)  # fmt: skip
    except VerifyOutputError as exc:
        store.delete(key)
        raise MoveError(f"refused: {exc}") from None
    if result is None:
        store.delete(key)
        return {"status": "no_output", "expected": [str(step_dir / OUTPUTS[(s, 1)]) for s in
                                                    ("source", "target")], "gate": gate}  # fmt: skip
    checked: VerifyResult = result
    store.write_json(key, checked.model_dump(mode="json"))
    counts = {s: sum(1 for t in result.tables if t.status == s)
              for s in ("match", "changing", "differ", "not_compared", "missing")}  # fmt: skip
    named = [{"table_id": t.table_id, "status": t.status, "missing_on": t.missing_on,
              "unhashed_on": t.unhashed_on} for t in result.tables if t.status != "match"]  # fmt: skip
    return {"status": result.status, **counts, "tables": len(result.tables),
            "second_run": result.second_run, "not_matched": named[:VERIFY_SHOWN],
            "not_checked": len(result.not_checked), "result": str(Path(root) / key),
            "gate": gate}  # fmt: skip


# --- Routines (#1947): scripts the customer runs; nothing connects to a database ---------

ROUTINES_SHOWN = 50  # routines named on a printed line; the files name every one


def _not_carried(section: Any) -> list[dict[str, Any]]:
    return [{"routine_id": r.routine_id, "kind": r.kind, "reasons": r.reasons}
            for r in section.routines if r.carry == "not_carried"]  # fmt: skip


def routines(clients: MoveClients, root: str, db: str, job_id: str, inputs: MoveInputs, name: str,
             *, target_user: str | None = None) -> dict[str, Any]:  # fmt: skip
    """Write step 1's routine scripts (``routine_scripts``) once the task's full load is at
    100%: the deploy script, the read-only check script and their instructions, for the
    customer to run. Read-only in AWS (the task's status); it never connects to a database."""
    from src.shared.routine_facts import routine_test_state
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import load_step1
    from src.tools.data_movement.routine_scripts import (
        CASE_DIFFERS,
        CASE_DIFFERS_WHY,
        VIEW_LEFT_OUT,
        VIEW_LEFT_OUT_WHY,
        case_differs_keys,
        proof_line,
        read_migration,
        write_routine_scripts,
    )
    from src.tools.data_movement.routine_test_gate import HELD_WHY, TEST_COMMAND

    store = LocalArtifactStore(base_dir=root)
    step = load_step1(store, db, job_id, with_ddl=False)
    section = step.contract.routines
    if section is None:
        raise MoveError("the step 1 contract has no routines section (written before #1947): run "
                        "Prepare's three commands again")  # fmt: skip
    not_carried = _not_carried(section)
    base = {"carried": section.carried, "not_carried": len(not_carried), "deferred": section.deferred,
            "not_carried_routines": not_carried[:ROUTINES_SHOWN],
            "label": routine_test_state(False)}  # fmt: skip
    if section.carried == 0 and section.deferred == 0:
        return {"status": "nothing_to_deploy", **base}
    now = status(clients, name)
    if now.get("full_load_percent") != 100:
        raise MoveError(f"the routines are created after the full load; the full load is at "
                        f"{now.get('full_load_percent')}% ({now.get('phase')}): run this again when "
                        "status shows full_load_percent 100")  # fmt: skip
    scripts = write_routine_scripts(store, db, job_id, step.contract, step.contract_sha256,
                                    _step_dir(root, db, job_id),
                                    target_database=_target_database(step, inputs),
                                    target_user=target_user)  # fmt: skip
    # A routine left out for a case-only database clash, or for naming one, says why (#2148).
    clashes = case_differs_keys(step.contract, read_migration(store, db, job_id, section),
                                _target_database(step, inputs))  # fmt: skip
    left_out = [{"routine_id": i, "kind": k, "reason": c,
                 **({"why": CASE_DIFFERS_WHY} if c in (CASE_DIFFERS, "depends_on_refused")
                    and (k, i) in clashes else {}),
                 **({"why": VIEW_LEFT_OUT_WHY} if c == VIEW_LEFT_OUT else {}),
                 **({"why": HELD_WHY[c]} if c in HELD_WHY else {})}
                for k, i, c in scripts.refused]  # fmt: skip
    # The deploy gate (#2411): only routines the current test proved are in the scripts. A
    # routine it holds back is listed once, as held back with its reason (#2429).
    held = [r for r in left_out if r["reason"] in HELD_WHY]
    refused = [r for r in left_out if r["reason"] not in HELD_WHY]
    return {"status": "ready", **base, "label": routine_test_state(scripts.proof == "current"),
            "in_script": scripts.in_script, "refused": len(refused),
            "refused_routines": refused[:ROUTINES_SHOWN], "proof": scripts.proof,
            "held_back": len(held), "held_back_routines": held[:ROUTINES_SHOWN],
            "proof_line": proof_line(scripts.proof, scripts.held), "test_with": TEST_COMMAND,
            "files": scripts.files}  # fmt: skip


def _test_label(store: Any, db: str, job_id: str, migration: Any) -> str:
    """The routine test's state in the facts' words (#2429): tested on a test Aurora only
    when a test ran on the job's routines file as it is now."""
    from src.shared.routine_facts import routine_test_state
    from src.tools.data_movement.routine_test_gate import proof_state

    return routine_test_state(
        migration is not None and proof_state(store, db, job_id, migration) == "current"
    )


def routines_check(root: str, db: str, job_id: str, inputs: MoveInputs) -> dict[str, Any]:
    """Read the customer's output of the routine check script (``routines-check.tsv``),
    strictly, and write ``routines-check.json`` for the gate. No AWS call. A refused file
    removes an earlier result, so the gate never reads a check the file contradicts."""
    from src.contracts.routine_check import RoutineCheckResult
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import load_step1
    from src.tools.data_movement.routine_check import RoutineCheckOutputError, read_check
    from src.tools.data_movement.routine_scripts import (
        CASE_DIFFERS_WHY,
        CHECK_OUTPUT,
        RoutineScriptError,
        case_differs_keys,
        read_migration,
    )
    from src.tools.data_movement.routine_test_gate import HELD_WHY, held_routines

    store = LocalArtifactStore(base_dir=root)
    step = load_step1(store, db, job_id, with_ddl=False)
    output = _step_dir(root, db, job_id) / CHECK_OUTPUT
    key = f"{db}/{job_id}/data-movement/step-1/routines-check.json"
    section = step.contract.routines
    migration = None
    if section is not None and section.carried:
        try:
            migration = read_migration(store, db, job_id, section)
        except RoutineScriptError:  # no artifact: the check still reads, with no `why`
            migration = None
    label = _test_label(store, db, job_id, migration)  # one label per state (#2429)
    try:
        result = read_check(output, step.contract, job_id=job_id, database_name=db,
                            contract_sha=step.contract_sha256,
                            target_database=_target_database(step, inputs), label=label)  # fmt: skip
    except RoutineCheckOutputError as exc:
        store.delete(key)
        raise MoveError(f"{output}: refused: {exc}") from None
    if result is None:
        store.delete(key)
        return {"status": "no_output", "expected": str(output), "label": label}
    checked: RoutineCheckResult = result
    store.write_json(key, checked.model_dump(mode="json"))
    # A routine the deploy left out for a case-only database clash, or for naming one, is
    # missing on the target: its line says why, as `routines` did.
    clashes: set[tuple[str, str]] = set()
    held: dict[tuple[str, str], str] = {}
    if migration is not None:
        clashes = case_differs_keys(step.contract, migration, _target_database(step, inputs))
        held = held_routines(store, db, job_id, migration)  # the deploy gate (#2411)

    def why(m: Any) -> dict[str, str]:
        key = (m.kind, m.routine_id)
        if m.problem != "missing":
            return {}
        if key in clashes:
            return {"why": CASE_DIFFERS_WHY}
        return {"why": HELD_WHY[held[key]], "held_back": held[key]} if key in held else {}

    mismatches = [{**m.model_dump(mode="json"), **why(m)}
                  for m in result.mismatches[:ROUTINES_SHOWN]]  # fmt: skip
    return {"status": result.status, "label": result.label, "carried": result.carried,
            "confirmed": result.confirmed, "deferred": result.deferred,
            "mismatches": mismatches,
            "mismatch_count": len(result.mismatches), "not_carried": len(result.not_carried),
            "not_carried_routines": [m.model_dump(mode="json") for m in result.not_carried[:ROUTINES_SHOWN]],
            "result": str(Path(root) / key)}  # fmt: skip


# --- Views (#2082): the customer's scripts; /move never runs them -----------------------


#: What views and views-check say for a contract written before #2082: no stop, no rewrite.
OLD_CONTRACT_VIEWS = ("views: the step 1 contract predates view carrying, so step 1 creates no "
                      "views for this job; go on to Routines")  # fmt: skip
#: What views says about the MySQL views that were SQL SECURITY DEFINER on the source.
DEFINER_NOTE = ("these views were SQL SECURITY DEFINER on the source and are created SQL SECURITY "
                "INVOKER: their readers need SELECT on the views' tables (views.md says how to "
                "keep definer rights)")  # fmt: skip


def _view_rows(rows: Any) -> list[dict[str, Any]]:
    from src.tools.data_movement.step1_views import why

    return [{"view_id": v.view_id, "reasons": v.reasons, "why": why(v.reasons)}
            for v in rows][:ROUTINES_SHOWN]  # fmt: skip


def views(clients: MoveClients, root: str, db: str, job_id: str, inputs: MoveInputs,
          name: str) -> dict[str, Any]:  # fmt: skip
    """Write step 1's view scripts (``view_scripts``) once the task's full load is at 100%:
    the deploy script, the read-only check script and their instructions, for the customer
    to run before the routines deploy script. Read-only in AWS (the task's status); it never
    connects to a database."""
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import load_step1
    from src.tools.data_movement.view_scripts import REFUSED_WHY, write_view_scripts

    store = LocalArtifactStore(base_dir=root)
    step = load_step1(store, db, job_id, with_ddl=False)
    section = step.contract.views_section
    if section is None:  # a job prepared before #2082: nothing to write, never a stop
        return {"status": "nothing_to_deploy", "carried": 0, "not_carried": 0,
                "not_carried_views": [], "note": OLD_CONTRACT_VIEWS}  # fmt: skip
    not_carried = [v for v in section.views if v.carry == "not_carried"]
    base = {"carried": section.carried, "not_carried": len(not_carried),
            "not_carried_views": _view_rows(not_carried)}  # fmt: skip
    if section.carried == 0:
        write_view_scripts(store, db, job_id, step.contract, step.contract_sha256,
                           _step_dir(root, db, job_id))  # removes an earlier run's scripts  # fmt: skip
        return {"status": "nothing_to_deploy", **base}
    now = status(clients, name)
    if now.get("full_load_percent") != 100:
        raise MoveError(f"the views are created after the full load; the full load is at "
                        f"{now.get('full_load_percent')}% ({now.get('phase')}): run this again when "
                        "status shows full_load_percent 100")  # fmt: skip
    scripts = write_view_scripts(store, db, job_id, step.contract, step.contract_sha256,
                                 _step_dir(root, db, job_id),
                                 target_database=_target_database(step, inputs))  # fmt: skip
    refused = [
        {"view_id": i, "reason": c, "why": REFUSED_WHY.get(c, "")} for i, c in scripts.refused
    ]
    definer = {"definer_views": scripts.definer_views[:ROUTINES_SHOWN],
               "definer_note": DEFINER_NOTE} if scripts.definer_views else {}  # fmt: skip
    return {"status": "ready", **base, "in_script": scripts.in_script, "refused": len(refused),
            "refused_views": refused[:ROUTINES_SHOWN], "files": scripts.files, **definer,
            "runs_it": "the customer, before routines-deploy.sql; /move never runs it"}  # fmt: skip


def views_check(root: str, db: str, job_id: str, inputs: MoveInputs) -> dict[str, Any]:
    """Read the customer's output of the view check script (``views-check.tsv``), strictly,
    and write ``views-check.json`` for the gate. No AWS call. A refused file removes an
    earlier result, so the gate never reads a check the file contradicts."""
    from src.contracts.view_check import ViewCheckResult
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import load_step1
    from src.tools.data_movement.routine_check import RoutineCheckOutputError
    from src.tools.data_movement.view_check import read_view_check
    from src.tools.data_movement.view_scripts import CHECK_OUTPUT

    store = LocalArtifactStore(base_dir=root)
    step = load_step1(store, db, job_id, with_ddl=False)
    if step.contract.views_section is None:
        return {"status": "nothing_to_check", "note": OLD_CONTRACT_VIEWS}
    output = _step_dir(root, db, job_id) / CHECK_OUTPUT
    key = f"{db}/{job_id}/data-movement/step-1/views-check.json"
    try:
        result = read_view_check(output, step.contract, job_id=job_id, database_name=db,
                                 contract_sha=step.contract_sha256,
                                 target_database=_target_database(step, inputs))  # fmt: skip
    except RoutineCheckOutputError as exc:
        store.delete(key)
        raise MoveError(f"{output}: refused: {exc}") from None
    if result is None:
        store.delete(key)
        return {"status": "no_output", "expected": str(output)}
    checked: ViewCheckResult = result
    store.write_json(key, checked.model_dump(mode="json"))
    return {"status": result.status, "carried": result.carried, "confirmed": result.confirmed,
            "mismatches": [m.model_dump(mode="json") for m in result.mismatches[:ROUTINES_SHOWN]],
            "mismatch_count": len(result.mismatches), "not_carried": len(result.not_carried),
            "not_carried_views": [m.model_dump(mode="json") for m in result.not_carried[:ROUTINES_SHOWN]],
            "result": str(Path(root) / key)}  # fmt: skip


# --- LOB sizes (#2123): the customer's run of lob-sizes.sql; /move never runs it ----------


def lob_sizes(root: str, db: str, job_id: str, inputs: MoveInputs) -> dict[str, Any]:
    """Size step 1's unmeasured MySQL LOB tables: read the customer's ``lob-sizes.tsv``
    strictly (a bad file is refused whole, its content never repeated), or, only while the
    inputs file says ``"lob_sizes": "skip"``, run them at the catalog's skipped size. Writes
    ``lob-sizes.json`` (the measured lengths, and whether this run skipped), the plans again
    (``plan.write_plans``, with the inputs file's current choice) and step 1's files again.
    No AWS call; it never connects to a database."""
    from src.contracts.lob_sizes import LobSizes
    from src.shared.catalog.dms_sizing import dms_sizing
    from src.shared.contract_versioning import load_contract
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_sizing import skipped_lob_tables
    from src.tools.data_movement.dms_step import (
        _replication,
        load_step1,
        lob_measure_columns,
        write_step1_delivery,
    )
    from src.tools.data_movement.lob_sizes import (
        OUTPUT,
        LobSizesError,
        measured,
        parse_output,
        skipped_choice,
    )
    from src.tools.data_movement.plan import write_plans

    store = LocalArtifactStore(base_dir=root)
    key = f"{db}/{job_id}/data-movement/step-1/lob-sizes.json"
    earlier = (
        load_contract(LobSizes, store.read_json(key), artifact="step 1 LOB sizes")
        if store.exists(key)
        else None
    )
    skip = inputs.lob_sizes == "skip"
    if skip and (earlier is None or earlier.choice != "skipped"):
        choice: LobSizes = skipped_choice(job_id=job_id, database_name=db, earlier=earlier)
        store.write_json(key, choice.model_dump(mode="json"))
    elif not skip and earlier is not None and earlier.choice == "skipped":
        # The customer measures after all: keep what an earlier run measured, drop the record.
        if earlier.columns and earlier.contract_sha256 and earlier.measured_at:
            again: LobSizes = earlier.model_copy(update={"choice": "measured"})
            store.write_json(key, again.model_dump(mode="json"))
        else:
            store.delete(key)
    # The plan follows the inputs file's current choice, whatever an earlier run recorded.
    write_plans(store, db, job_id, lob_skip=skip)
    columns = lob_measure_columns(load_step1(store, db, job_id, with_ddl=False))
    output = _step_dir(root, db, job_id) / OUTPUT
    if columns and not skip:
        if not output.is_file():
            write_step1_delivery(store, db, job_id)  # lob-sizes.sql for exactly these columns
            return {"status": "no_output", "expected": str(output), "tables": len({c.table for c in columns}),
                    "columns": len(columns), "script": str(_step_dir(root, db, job_id) / "lob-sizes.sql")}  # fmt: skip
        step = load_step1(store, db, job_id, with_ddl=False)
        try:
            started, rows = parse_output(output.read_bytes(), name=output.name,
                                         contract_sha=step.contract_sha256, columns=columns)  # fmt: skip
        except LobSizesError as exc:
            write_step1_delivery(store, db, job_id)
            raise MoveError(f"{output}: refused: {exc}") from None
        current = (
            load_contract(LobSizes, store.read_json(key), artifact="step 1 LOB sizes")
            if store.exists(key)
            else None
        )
        read: LobSizes = measured(columns, rows, started, job_id=job_id, database_name=db,
                                  contract_sha=step.contract_sha256, earlier=current)  # fmt: skip
        store.write_json(key, read.model_dump(mode="json"))
        write_plans(store, db, job_id, lob_skip=False)
    delivery = write_step1_delivery(store, db, job_id)
    after = load_step1(store, db, job_id, with_ddl=False)
    replication = _replication(after)
    left = lob_measure_columns(after)
    skipped = skipped_lob_tables(replication.lob_tables)
    out: dict[str, Any] = {
        "status": "skipped" if skipped else ("measured" if not left else "unmeasured"),
        "lob_max_size_kb": replication.lob_max_size_kb,
        "instance_class": replication.sizing.instance_class,
        "tables": [{"table": t.table, "max_size_kb": t.max_size_kb, "size_source": t.size_source}
                   for t in replication.lob_tables][:ROUTINES_SHOWN],
        "unmeasured_tables": len({c.table for c in left}),
        "files": delivery.get("files", []),
        "result": str(Path(root) / key) if store.exists(key) else None,
    }  # fmt: skip
    if skipped:
        out["warning"] = (f"{len(skipped)} LOB table{' runs' if len(skipped) == 1 else 's run'} at "
                          f"{dms_sizing().lob.skipped_max_kb} KB, by your choice: {dms_sizing().lob.skipped_why}")  # fmt: skip
    return out


# --- Triggers enable (#1948, #2113): the customer's scripts; /move never runs them -------


def triggers_scripts(root: str, db: str, job_id: str, inputs: MoveInputs,
                    *, target_user: str | None = None, resume: bool = False) -> dict[str, Any]:  # fmt: skip
    """Write the triggers-enable scripts (``triggers_scripts``) for the customer to run;
    with ``resume``, only ``triggers-enable-resume.sql``, without what the
    customer's ``triggers-enable-check.tsv`` (read strictly) shows on the target. No AWS call; it
    never connects to a database and never runs them."""
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import load_step1
    from src.tools.data_movement.routine_check import RoutineCheckOutputError
    from src.tools.data_movement.triggers_check import check_output, parse_triggers_output
    from src.tools.data_movement.triggers_scripts import EVENT_SCHEDULER, write_triggers_scripts

    store = LocalArtifactStore(base_dir=root)
    step = load_step1(store, db, job_id, with_ddl=False)
    present: set[tuple[str, ...]] | None = None
    if resume:
        output = check_output(_step_dir(root, db, job_id))
        if not output.is_file():
            raise MoveError(f"--resume reads the check output: run triggers-enable-check.sql and save its "
                            f"output at {output} first")  # fmt: skip
        try:
            parsed = parse_triggers_output(output, step.contract, step.contract_sha256,
                                          _target_database(step, inputs))  # fmt: skip
        except RoutineCheckOutputError as exc:
            raise MoveError(f"{output}: refused: {exc}") from None
        present = {k for k in parsed if k != (EVENT_SCHEDULER,)}
    scripts = write_triggers_scripts(store, db, job_id, step.contract, step.contract_sha256,
                                    _step_dir(root, db, job_id),
                                    target_database=_target_database(step, inputs),
                                    target_user=target_user, present=present)  # fmt: skip
    from src.tools.data_movement.routine_scripts import CASE_DIFFERS_TRIGGERS_WHY
    from src.tools.data_movement.routine_test_gate import HELD_WHY, TEST_COMMAND

    left_out = [{"routine_id": i, "kind": k, "reason": c,
                 **({"why": CASE_DIFFERS_TRIGGERS_WHY} if (k, i) in scripts.case_differs else {}),
                 **({"why": HELD_WHY[c]} if c in HELD_WHY else {})}
                for k, i, c in scripts.excluded]  # fmt: skip
    # A trigger or event the deploy gate holds back is listed once, as held back (#2429).
    held = [e for e in left_out if e["reason"] in HELD_WHY]
    excluded = [e for e in left_out if e["reason"] not in HELD_WHY]
    from src.tools.data_movement.routine_scripts import RoutineScriptError, read_migration

    section = step.contract.routines
    try:
        migration = read_migration(store, db, job_id, section) if section is not None else None
    except RoutineScriptError:
        migration = None
    out: dict[str, Any] = {"status": scripts.status, "expected": scripts.expected,
                           "label": _test_label(store, db, job_id, migration),
                           "excluded": len(excluded), "excluded_routines": excluded[:ROUTINES_SHOWN],
                           "held_back": len(held), "held_back_routines": held[:ROUTINES_SHOWN],
                           "test_with": TEST_COMMAND,
                           "runs_it": "the customer; /move never runs it"}  # fmt: skip
    if scripts.status == "ready":
        out.update({"in_script": scripts.in_script, "stays_disabled": scripts.stays_disabled,
                    "events_enabled": scripts.events_enabled,
                    "events_replica_disabled": scripts.events_replica_disabled,
                    "files": scripts.files})  # fmt: skip
        if resume:
            out["already_there"] = scripts.already_there
    return out


def triggers_check(root: str, db: str, job_id: str, inputs: MoveInputs) -> dict[str, Any]:
    """Read the customer's output of the triggers-enable check script (``triggers-enable-check.tsv``),
    strictly, and write ``triggers-enable-check.json``. No AWS call. A refused file removes an
    earlier result, so no result outlives a file that contradicts it."""
    from src.contracts.triggers_enable_check import TriggersEnableCheckResult
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_step import load_step1
    from src.tools.data_movement.routine_check import RoutineCheckOutputError
    from src.tools.data_movement.triggers_check import check_output, read_triggers_check

    store = LocalArtifactStore(base_dir=root)
    step = load_step1(store, db, job_id, with_ddl=False)
    output = check_output(_step_dir(root, db, job_id))
    key = f"{db}/{job_id}/data-movement/step-1/triggers-enable-check.json"
    try:
        result = read_triggers_check(output, step.contract, store, job_id=job_id, database_name=db,
                                    contract_sha=step.contract_sha256,
                                    target_database=_target_database(step, inputs))  # fmt: skip
    except RoutineCheckOutputError as exc:
        store.delete(key)
        raise MoveError(f"{output}: refused: {exc}") from None
    if result is None:
        store.delete(key)
        return {"status": "no_output", "expected_file": str(output)}
    checked: TriggersEnableCheckResult = result
    store.write_json(key, checked.model_dump(mode="json"))
    return {"status": result.status, "expected": result.expected, "confirmed": result.confirmed,
            "mismatches": [m.model_dump(mode="json") for m in result.mismatches[:ROUTINES_SHOWN]],
            "mismatch_count": len(result.mismatches), "not_carried": len(result.not_carried),
            "not_carried_routines": [m.model_dump(mode="json") for m in result.not_carried[:ROUTINES_SHOWN]],
            "left_out": len(result.left_out),
            "left_out_routines": [m.model_dump(mode="json") for m in result.left_out[:ROUTINES_SHOWN]],
            "events_scheduled": result.events_scheduled, "event_scheduler": result.event_scheduler,
            "result": str(Path(root) / key)}  # fmt: skip


# --- Entry point -------------------------------------------------------------------------


# Botocore's errors for credentials that are missing or have run out (#2061).
CREDENTIAL_ERRORS = ("NoCredentialsError", "PartialCredentialsError", "CredentialRetrievalError",
                     "SSOError", "SSOTokenLoadError", "UnauthorizedSSOTokenError",
                     "TokenRetrievalError", "LoginTokenLoadError")  # fmt: skip
CREDENTIAL_CODES = {"ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId",
                    "UnrecognizedClientException"}  # fmt: skip
READ_CALLS = ("Describe", "List", "Get")  # any other call this script makes writes


def _track_writes(clients: MoveClients) -> tuple[list[str], Callable[[], None]]:
    """The AWS writes this run made, in order, and the call that stops recording them."""
    made: list[str] = []

    def record(http_response: Any, model: Any, **_kwargs: Any) -> None:
        if http_response.status_code < 300 and not model.name.startswith(READ_CALLS):
            made.append(model.name)

    targets = [c for c in (clients.cloudformation, clients.dms, clients.s3, clients.sts) if c]
    for client in targets:
        client.meta.events.register("after-call", record)

    def stop() -> None:
        for client in targets:
            client.meta.events.unregister("after-call", record)

    return made, stop


@contextlib.contextmanager
def _validated_tables(root: str, db: str, job_id: str) -> Iterator[ValidatedTables]:
    """The step's recorded validated tables (#2062), saved back when the block ends."""
    from src.storage.local_store import LocalArtifactStore
    from src.tools.data_movement.dms_gate import load_validated, save_validated

    store = LocalArtifactStore(base_dir=root)
    seen = load_validated(store, db, job_id)
    before = dict(seen.marks)
    try:
        yield seen
    finally:
        if seen.marks != before:
            save_validated(store, db, job_id, seen)


def _credential_error(exc: Exception) -> bool:
    from botocore import exceptions
    from botocore.exceptions import ClientError

    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code") in CREDENTIAL_CODES
    return isinstance(exc, tuple(getattr(exceptions, n) for n in CREDENTIAL_ERRORS))


def credentials_error(exc: Exception, made: list[str]) -> dict[str, Any]:
    """``kind`` ``credentials``: what to do, and what this run had already changed."""
    text = (f"the AWS credentials are missing or have expired ({type(exc).__name__}: {exc}): "
            "refresh your credentials and run /move step-1 again")  # fmt: skip
    if made:
        text += (f"; this run already called {', '.join(dict.fromkeys(made))} before the "
                 "credentials ran out, so status shows where the task stands")  # fmt: skip
    else:
        text += "; nothing else changed"
    return {"status": "error", "kind": "credentials", "message": text}


def _print_progress(line: dict[str, Any]) -> None:
    print(json.dumps(line), flush=True)


def _use_profile(profile: str | None) -> None:
    if profile:
        os.environ["AWS_PROFILE"] = profile


def _delegate(command: str, args: argparse.Namespace, inputs: MoveInputs) -> int:
    base = ["--job-id", args.job_id, "--db", args.db, "--artifact-root", args.artifact_root,
            "--region", inputs.region]  # fmt: skip
    if command == "gate":
        from scripts import check_dms_step_gate

        return check_dms_step_gate.main([*base, "--stack-name", stack_name(inputs, args.job_id)])
    from scripts import check_dms_step_preflight

    argv = [*base, "--aurora-cluster-id", inputs.aurora_cluster_id,
            "--source-secret-arn", inputs.source_secret_arn, "--target-secret-arn", inputs.target_secret_arn,
            "--source-kind", inputs.source_kind, "--subnet-ids", ",".join(inputs.subnet_ids),
            "--lob-sizes", inputs.lob_sizes]  # fmt: skip
    for flag, value in (
        ("--source-id", inputs.source_id),
        ("--source-secret-kms-key-arn", inputs.source_secret_kms_key_arn),
        ("--target-secret-kms-key-arn", inputs.target_secret_kms_key_arn),
        ("--instance-class", inputs.instance_class),
        ("--source-certificate-arn", inputs.source_certificate_arn),
        ("--target-certificate-arn", inputs.target_certificate_arn),
        ("--secrets-manager-endpoint-override", inputs.secrets_manager_endpoint_override),
    ):
        if value:
            argv += [flag, value]
    for check in dict.fromkeys([*inputs.confirmed_checks, *args.confirm]):
        argv += ["--confirm", check]
    return check_dms_step_preflight.main(argv)


def _proof_target(args: argparse.Namespace, sleep: Callable[[float], None]) -> dict[str, Any]:
    """The routine-proof test cluster's commands (#1946): refused under the CI sandbox and with
    ``--auto`` before anything is read, and the writes without ``--approve`` before any AWS
    call; the refusal names the stack and the region the question asks about."""
    from scripts._sandbox import SANDBOX_ENV
    from src.shared.database_name import validate_database_name
    from src.shared.job_id import validate_job_id
    from src.tools.data_movement import proof_target as pt

    command = args.command
    if os.environ.get(SANDBOX_ENV) == "1":
        return {"status": "error", "message": f"{command} acts on the routine-proof test cluster "
                f"in AWS: refused under {SANDBOX_ENV}=1 (a headless CI run makes no AWS call here)"}  # fmt: skip
    if args.auto:
        return {"status": "error", "message": f"{command} never runs under --auto: the "
                "routine-proof test cluster is deployed, read and deleted only in a run the "
                "customer attends, after their approval"}  # fmt: skip
    writes = command in PROOF_WRITES
    wait = (
        args.wait_seconds if args.wait_seconds is not None else (MAX_WAIT_SECONDS if writes else 0)
    )
    if not 0 <= wait <= MAX_WAIT_SECONDS or not 10 <= args.interval_seconds <= 300:
        return {"status": "error", "message": f"--wait-seconds must be 0 to {MAX_WAIT_SECONDS}, "
                "--interval-seconds 10 to 300"}  # fmt: skip
    try:
        db, job_id = validate_database_name(args.db), validate_job_id(args.job_id)
        path = (Path(args.inputs) if args.inputs
                else Path(args.artifact_root) / db / job_id / pt.INPUTS_DIR / "inputs.json")  # fmt: skip
        if not path.is_file():
            raise MoveError(f"no inputs file at {path}: write the region, vpc_id and subnet_ids "
                            "(private subnets in two Availability Zones) there first")  # fmt: skip
        try:
            inputs = pt.ProofTargetInputs.model_validate_json(path.read_text())
        except ValidationError as exc:
            raise MoveError(f"{path}: " + "; ".join(
                f"{'.'.join(str(x) for x in e['loc']) or 'inputs'}: {e['msg']}"
                for e in exc.errors())) from None  # fmt: skip
        name = pt.stack_name(inputs, job_id)
        if writes and not args.approve:
            question = (pt.teardown_question(name, inputs.region) if command == PROOF_TEARDOWN
                        else pt.run_question(name, inputs.region) if command == PROOF_RUN
                        else pt.repair_question(name, inputs.region) if command == PROOF_REPAIR
                        else f"Deploy the routine-proof test cluster stack {name} in {inputs.region}?")  # fmt: skip
            return {"status": "error", "message": f"{command} is an AWS write: pass --approve only "
                    f"after the customer approved it ({question})"}  # fmt: skip
        from src.storage.local_store import LocalArtifactStore
        from src.tools.aws.credentials import AWSCredentialManager

        # The planned target, read before any AWS call (plan and deploy only).
        store = LocalArtifactStore(base_dir=args.artifact_root)
        target = (pt.planned_target(store, db, job_id) if command in (PROOF_PLAN, PROOF_DEPLOY)
                  else None)  # fmt: skip
        if command in (PROOF_RUN, PROOF_REPAIR):
            # Read before the status describe calls: a run whose planned target cannot be
            # read is refused before any AWS call.
            pt.planned_target(store, db, job_id)
        if target is not None:
            pt.check_region(target.engine, inputs.region)
        _use_profile(inputs.write_profile if writes else inputs.read_profile)
        cred = AWSCredentialManager(region=inputs.region)
        if command == PROOF_PLAN and target is not None:
            from src.agents.routine_repair.handler import repairable_routines

            planned = pt.plan(
                pt.ProofTargetClients(None, cred.client("rds")), inputs, target, job_id
            )
            # The repair rounds /test-routines may offer before the test (#2384).
            return {**planned, "repairable": repairable_routines(store, db, job_id),
                    "repair_question": pt.repair_question(pt.stack_name(inputs, job_id),
                                                          inputs.region)}  # fmt: skip
        clients = pt.ProofTargetClients(cred.client("cloudformation"), cred.client("rds"))
        if command == PROOF_DEPLOY and target is not None:
            return pt.deploy(clients, inputs, target, job_id, wait, args.interval_seconds,
                             sleep=sleep)  # fmt: skip
        if command == PROOF_STATUS:
            return pt.status(clients, inputs, job_id, wait, args.interval_seconds, sleep=sleep)
        if command == PROOF_RUN:
            return _proof_run(store, db, job_id, clients, inputs, cred, sleep)
        if command == PROOF_REPAIR:
            return _proof_repair(clients, inputs, job_id, cred, sleep, args.on_cluster)
        done = pt.teardown(clients, inputs, job_id, wait, args.interval_seconds, sleep=sleep)
        if done.get("status") in ("deleted", "deleting"):
            # A run killed before its cleanup left its runner secret: none outlives the stack.
            from src.tools.routines.data_api_target import delete_runner_secrets

            count, left = delete_runner_secrets(_secrets(cred), job_id=job_id)
            done.update(runner_secrets_deleted=count, runner_secrets_left=left)
        return done
    except (MoveError, ValueError) as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:  # noqa: BLE001 - this script must always print JSON
        if _credential_error(exc):
            return credentials_error(exc, [])
        return {"status": "error", "message": f"{type(exc).__name__}: {exc}"}


def _data_api(cred: Any) -> Any:
    """The RDS Data API client the routine proof calls (a test replaces it)."""
    return cred.client("rds-data")


def _secrets(cred: Any) -> Any:
    """The Secrets Manager client for the MySQL proof's runner secret (a test replaces it)."""
    return cred.client("secretsmanager")


def _proof_run(store: Any, db: str, job_id: str, clients: Any, inputs: Any, cred: Any,
               sleep: Callable[[float], None]) -> dict[str, Any]:  # fmt: skip
    """``proof-target-run`` (#1945): the routine proof on this job's test cluster, through
    the RDS Data API only. The cluster is read with ``proof-target-status``'s ownership
    checks first; a stack that is not this job's, not created, or whose cluster is not
    available is refused before any statement."""
    from src.tools.data_movement import proof_target as pt
    from src.tools.routines.proof_run import run_proof

    state = pt.status(clients, inputs, job_id, 0, 10, sleep=sleep)
    cluster = state.get("cluster") or {}
    if state.get("status") != "deployed" or cluster.get("status") != "available":
        return {"status": "error", "message": f"proof-target-run needs this job's test cluster "
                f"deployed and available (stack {state.get('stack_name')} is "
                f"{state.get('stack_status') or state.get('status')}, cluster "
                f"{cluster.get('status') or 'none'}): run proof-target-deploy first"}  # fmt: skip
    out = run_proof(store, db, job_id, data_api=_data_api(cred), cluster=cluster,
                    secrets_client=_secrets(cred))  # fmt: skip
    return {**out, "stack_name": state.get("stack_name"), "region": inputs.region,
            "teardown_question": state.get("teardown_question")}  # fmt: skip


def _proof_repair(clients: Any, inputs: Any, job_id: str, cred: Any,
                  sleep: Callable[[float], None],
                  on_cluster: Callable[..., dict[str, Any]]) -> dict[str, Any]:  # fmt: skip
    """The repair loop's rounds on this job's test cluster (#2384): the cluster is read with
    ``proof-target-status``'s ownership checks first, as ``proof-target-run`` reads it, and
    ``on_cluster`` runs the loop on it (``cluster``, ``data_api``, ``secrets_client``)."""
    from src.tools.data_movement import proof_target as pt

    state = pt.status(clients, inputs, job_id, 0, 10, sleep=sleep)
    cluster = state.get("cluster") or {}
    if state.get("status") != "deployed" or cluster.get("status") != "available":
        return {"status": "error", "message": "--proof test-cluster needs this job's test cluster "
                f"deployed and available (stack {state.get('stack_name')} is "
                f"{state.get('stack_status') or state.get('status')}, cluster "
                f"{cluster.get('status') or 'none'}): run /test-routines to deploy it first"}  # fmt: skip
    return on_cluster(cluster=cluster, data_api=_data_api(cred), secrets_client=_secrets(cred))


def run_on_test_cluster(*, artifact_root: str, db: str, job_id: str, approve: bool,
                        on_cluster: Callable[..., dict[str, Any]], inputs: str | None = None,
                        sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:  # fmt: skip
    """Run ``on_cluster`` on this job's deployed test cluster with the refusals of every
    ``proof-target-*`` write (#2384, for ``run_routine_repair.py --proof test-cluster``):
    refused under the CI sandbox, without ``--approve`` (the customer's yes to the repair
    question), without the inputs file, or with a cluster that is not this job's, deployed
    and available; one status line, as JSON."""
    args = argparse.Namespace(command=PROOF_REPAIR, auto=False, approve=approve,
                              wait_seconds=None, interval_seconds=30, db=db, job_id=job_id,
                              inputs=inputs, artifact_root=artifact_root, on_cluster=on_cluster)  # fmt: skip
    return _proof_target(args, sleep)


def main(argv: list[str] | None = None, *, clients: MoveClients | None = None,
         sleep: Callable[[float], None] = time.sleep, cloudwatch: Any = None,
         logs: Any = None) -> int:  # fmt: skip
    args = _parser().parse_args(argv)
    args.command = LEGACY_COMMANDS.get(args.command, args.command)
    from scripts._sandbox import PATH_ARGS, SANDBOX_ENV, sandbox_violation
    from src.shared.database_name import validate_database_name
    from src.shared.job_id import validate_job_id

    def emit(result: dict[str, Any]) -> int:
        print(json.dumps(result))
        return 1 if result.get("status") == "error" else 0

    violation = sandbox_violation(args, path_args=(*PATH_ARGS, "inputs"))
    if violation:
        return emit({"status": "error", "message": violation})
    if args.command in PROOF_TARGET:
        return emit(_proof_target(args, sleep))
    if args.command in WRITES and os.environ.get(SANDBOX_ENV) == "1":
        return emit({"status": "error", "message": f"{args.command} is an AWS write: refused under "
                     f"{SANDBOX_ENV}=1 (a headless CI run makes no AWS write)"})  # fmt: skip
    if args.command in WRITES and not args.approve:
        return emit({"status": "error", "message": f"{args.command} is an AWS write: pass --approve "
                     "only after the customer approved it"})  # fmt: skip
    if args.wait_seconds is None:
        args.wait_seconds = MAX_WAIT_SECONDS if args.command in WAITS else 0
    if not 0 <= args.wait_seconds <= MAX_WAIT_SECONDS:
        return emit(
            {"status": "error", "message": f"--wait-seconds must be 0 to {MAX_WAIT_SECONDS}"}
        )
    if not 10 <= args.interval_seconds <= 300:
        return emit({"status": "error", "message": "--interval-seconds must be 10 to 300"})
    if args.until and args.command != "status":
        return emit(
            {"status": "error", "message": f"--until is a status option, not one of {args.command}"}
        )
    if args.command == "execute" and not args.change_set:
        return emit({"status": "error", "message": "execute needs --change-set <name> from deploy"})
    made: list[str] = []
    untrack: Callable[[], None] = lambda: None  # noqa: E731
    try:
        db, job_id = validate_database_name(args.db), validate_job_id(args.job_id)
        args.db, args.job_id = db, job_id
        if args.command == "steps":
            return emit(steps(args.artifact_root, db, job_id))
        if args.command == "summary":
            return emit(summary(args.artifact_root, db, job_id))
        inputs_path = (
            Path(args.inputs)
            if args.inputs
            else _step_dir(args.artifact_root, db, job_id) / "inputs.json"
        )
        inputs = load_inputs(inputs_path)
        if args.command == "plan":
            return emit({**deploy_plan(args.artifact_root, db, job_id, inputs),
                         "empty_target": empty_target(args.artifact_root, db, job_id)})  # fmt: skip
        if args.command in (VERIFY_SCRIPTS, VERIFY):
            return emit(verify_step(args.command, args.artifact_root, db, job_id, inputs))
        if args.command == VIEWS_CHECK:
            return emit(views_check(args.artifact_root, db, job_id, inputs))
        if args.command == ROUTINES_CHECK:
            return emit(routines_check(args.artifact_root, db, job_id, inputs))
        if args.command == TRIGGERS_SCRIPTS:
            return emit(triggers_scripts(args.artifact_root, db, job_id, inputs,
                                        target_user=args.target_user, resume=args.resume))  # fmt: skip
        if args.command == TRIGGERS_CHECK:
            return emit(triggers_check(args.artifact_root, db, job_id, inputs))
        if args.command == LOB_SIZES:
            return emit(lob_sizes(args.artifact_root, db, job_id, inputs))
        if (
            args.command == "deploy"
        ):  # before any AWS client: no stack with a guessed LOB size (#2123)
            _lob_sizes_settled(args.artifact_root, db, job_id, inputs)
        _use_profile(inputs.write_profile if args.command in WRITES else inputs.read_profile)
        if args.command in ("preflight", "gate"):
            return _delegate(args.command, args, inputs)
        if clients is None:
            from src.tools.aws.credentials import AWSCredentialManager

            cred = AWSCredentialManager(region=inputs.region)
            uploads = args.command == "deploy"  # only deploy may upload a large template
            clients = MoveClients(cloudformation=cred.client("cloudformation"),
                                  dms=cred.client("dms"),
                                  s3=cred.client("s3") if uploads else None,
                                  sts=cred.client("sts") if uploads else None)  # fmt: skip
            if args.command == "status":
                cloudwatch = cred.client("cloudwatch")
                logs = cred.client("logs")  # a failed task's log, for its fix hint (#2364)
        name = stack_name(inputs, job_id)
        made, untrack = _track_writes(clients)
        if args.command == "status":
            retention = None if cloudwatch is None else RetentionReader(
                cloudwatch, inputs.source_kind, inputs.source_id,
                source_family(args.artifact_root, db, job_id))  # fmt: skip
            with _validated_tables(args.artifact_root, db, job_id) as seen:
                return emit(wait_status(clients, name, args.until, args.wait_seconds,
                                        args.interval_seconds, sleep=sleep,
                                        on_poll=_print_progress,
                                        lag=None if cloudwatch is None else LagReader(cloudwatch),
                                        retention=retention, change_set=args.change_set,
                                        task_log=None if logs is None else TaskLogReader(logs),
                                        steps=_status_context(args.artifact_root, db, job_id,
                                                              inputs.region), seen=seen))  # fmt: skip
        if args.command == VIEWS:
            return emit(views(clients, args.artifact_root, db, job_id, inputs, name))
        if args.command == ROUTINES:
            return emit(routines(clients, args.artifact_root, db, job_id, inputs, name,
                                 target_user=args.target_user))  # fmt: skip
        if args.command == "deploy":
            return emit(deploy(clients, args.artifact_root, db, job_id, inputs, sleep=sleep))
        if args.command == "execute":
            return emit(execute(clients, name, args.change_set))
        if args.command == "test":
            return emit(connection_tests(clients, name))
        if args.command == "stop":
            return emit(stop(clients, name, job_id, args.wait_seconds, args.interval_seconds,
                             sleep=sleep))  # fmt: skip
        if args.command == RESTART:
            return emit(restart_validation(clients, name, job_id, args.wait_seconds,
                                           args.interval_seconds, sleep=sleep))  # fmt: skip
        if args.command == RETRY:  # reloads every table: nothing validated before counts
            with _validated_tables(args.artifact_root, db, job_id) as seen:
                seen.clear()
        if args.command in RECOVER:
            command = resume if args.command == RESUME else retry
            context = StepsContext(
                inputs.region,
                source_family(args.artifact_root, db, job_id),
                empty_target=empty_target(args.artifact_root, db, job_id),
            )
            extra = {"target_empty": args.target_empty} if args.command == RETRY else {}
            return emit(command(clients, name, job_id, args.wait_seconds, args.interval_seconds,
                                steps=context, sleep=sleep, **extra))  # fmt: skip
        if args.command == RELOAD_TABLES:
            context = StepsContext(inputs.region, source_family(args.artifact_root, db, job_id))
            result = reload_tables(clients, name, job_id, steps=context)
            with _validated_tables(args.artifact_root, db, job_id) as seen:
                seen.forget(result.get("tables_reloaded") or [])  # loaded and validated again
            return emit(result)
        if args.command == REVALIDATE:
            result = revalidate(clients, name, job_id)
            with _validated_tables(args.artifact_root, db, job_id) as seen:
                seen.forget(result.get("tables_revalidated") or [])  # validated again from now
            return emit(result)
        if args.command == "teardown":
            return emit(
                teardown(clients, name, job_id, args.wait_seconds, args.interval_seconds,
                         sleep=sleep, family=source_family(args.artifact_root, db, job_id))  # fmt: skip
            )
        return emit(start(clients, name))
    except (MoveError, ValueError) as exc:
        return emit({"status": "error", "message": str(exc)})
    except Exception as exc:  # noqa: BLE001 - this script must always print JSON
        if _credential_error(exc):
            return emit(credentials_error(exc, made))
        return emit({"status": "error", "message": f"{type(exc).__name__}: {exc}"})
    finally:
        untrack()


if __name__ == "__main__":
    sys.exit(main())
