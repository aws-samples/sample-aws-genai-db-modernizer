#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# Headless /modernize run + deliverable checks + quality judge.
# Usage: ci/e2e-llm.sh <chat|ui|both> <wordpress|discourse>
#
# Needs model access: CLAUDE_CODE_USE_BEDROCK=1 + AWS credentials + AWS_REGION,
# or ANTHROPIC_API_KEY. Not needed at all in dry-run mode (see below).
#
# Env vars read:
#   E2E_OUTPUT             - root for everything this script writes. Default: test-results/.
#   E2E_LLM_ARTIFACT_ROOT  - dry-run only: artifact root the deliverable checks
#                            read. Default: $REPO_ROOT/artifacts. Outside dry-run
#                            anything else is an error (exit 2): the headless
#                            run's scripts default to ./artifacts, the permission
#                            allowlist only lets it write artifacts/**, and
#                            MODERNIZER_CI_SANDBOX refuses roots outside the repo,
#                            so a different root would just check the wrong job.
#   E2E_LLM_TIMEOUT        - wall-clock timeout (seconds) for the claude call. Default: 3600.
#   E2E_LLM_MAX_TURNS      - only passed as --max-turns if the installed CLI's
#                            --help mentions that flag (see "CLI flag
#                            feature-detection" below). Default: 200.
#   E2E_LLM_MAX_BUDGET_USD - only passed as --max-budget-usd if --help mentions
#                            it. Default: 50 (a discourse run costs about $18-20, plus
#                            $3-5 when the DynamoDB merge needs a fix round; scoped to
#                            dynamodb,aurora_postgresql it costs about $56, so raise it).
#   E2E_LLM_TARGET_DATABASES - optional comma-separated engine ids (for example
#                            dynamodb,aurora_postgresql): the customer's engine scope,
#                            passed as /modernize --target-databases. Unset: every engine.
#   CLAUDE_BIN             - the claude CLI to invoke. Default: claude.
#   CLAUDE_CODE_VERSION    - npm version to install when $CLAUDE_BIN is missing.
#                            Default: 2.1.288 (pinned; bump deliberately).
#   ANTHROPIC_MODEL        - model id for the headless run. After the run, the
#                            check-model step reads the model the transcript records
#                            (the init record, else modelUsage) and fails when it is
#                            another one: a claude wrapper script on PATH can choose its
#                            own model, and CLAUDE_BIN pointing at the CLI itself fixes it.
#   JUDGE_MODEL            - judge model id. Default: pinned in ci/llm/judge.py
#                            (the Bedrock or Anthropic API id of the same model).
#   JUDGE_SAMPLES          - judge samples per run, median reported. Default: 3.
#   E2E_LLM_JUDGE_BASELINE - optional saved main judge.json; compared only when it
#                            has the same rubric_version, and the judge step then fails
#                            on a 2-point drop in one criterion or 1 point in two.
#   E2E_LLM_JOB_BUDGET     - seconds, from this script's start, by which the report and
#                            UI test steps must end (#1593). Default per fixture
#                            (e2e_llm_default_job_budget in ci/lib.sh, #2378): 4800
#                            (80 minutes) for wordpress, which keeps its job inside 90
#                            minutes as before, and 6600 (110 minutes) for discourse.
#                            Both leave the results step and the artifact upload time
#                            inside the mirror's 2-hour job limit. A test step still
#                            running at the deadline is stopped and recorded as failed
#                            (124); one that would start after it is skipped (124).
#   E2E_LLM_DRY_RUN        - "1" skips the claude call entirely (see below).
#   E2E_LLM_TRANSCRIPT     - required when E2E_LLM_DRY_RUN=1: path to a transcript
#                            .jsonl file to use in place of a real claude run.
#   E2E_LLM_EXPLORE_TRANSCRIPT - dry-run only, optional: a saved /explore session
#                            transcript for the explore step; unset, a dry run skips it.
#   E2E_LLM_EXPLORE_TIMEOUT - wall-clock timeout (seconds) for the /explore call. Default: 600.
#   E2E_LLM_EXPLORE_MAX_TURNS, E2E_LLM_EXPLORE_MAX_BUDGET_USD - the /explore session's own
#                            --max-turns and --max-budget-usd (each only when the CLI lists
#                            the flag). Defaults: 15 and 2.
#
# CLI flag feature-detection: the locally installed CLI build at the time this
# script was written (v2.1.288, an internal build) does not list --max-turns
# in its --help output; CI installs the public @anthropic-ai/claude-code npm
# package, which does. Rather than hardcode either behavior, this script
# captures `"$CLAUDE_BIN" --help` once and only adds --max-turns,
# --max-budget-usd, --setting-sources project, --strict-mcp-config and
# --verbose if the help text mentions them (warning when --max-turns is
# missing: the budget and wall-clock timeout are then the only caps), logging
# the flags it chose into $OUT/claude-flags.txt alongside `claude --version`
# in $OUT/claude-version.txt.
#
# Sandbox: the claude process (and so every Bash tool call it makes) runs with
# MODERNIZER_CI_SANDBOX=1, which makes the allowlisted scripts refuse paths
# outside the repo and unsafe --db/--job-id values (scripts/_sandbox.py).
#
# results.json is always written: every step after the preflight goes through
# step(), and if the script exits before the results step (a preflight
# failure such as missing credentials, an npm install or unzip error), the
# EXIT trap writes {"schema_version": 2, "pass": false, "error": "<step>
# failed before the run"}.
#
# Dry-run mode (E2E_LLM_DRY_RUN=1): skips the claude invocation and copies
# $E2E_LLM_TRANSCRIPT to $OUT/transcript.jsonl instead, so the rest of this
# script -- check-transcript, the deliverable checks, the judge (still a real
# subprocess call, typically pointed at a stub via CLAUDE_BIN), and results.json
# -- can be exercised locally without model access. The transcript's own
# MODERNIZE_RESULT line must name a job/db that actually exists under
# $E2E_LLM_ARTIFACT_ROOT (e.g. produced by tests/e2e/pipeline.py's
# run_pipeline()) and must match the <mode>/<fixture> arguments given here.
source "$(dirname "$0")/lib.sh"

MODE="${1:?mode: chat|ui|both}"
FIXTURE="${2:?fixture: wordpress|discourse}"
case "$MODE" in
  chat | ui | both) ;;
  *)
    echo "error: mode must be chat, ui, or both (got '$MODE')" >&2
    exit 2
    ;;
esac
case "$FIXTURE" in
  wordpress | discourse) ;;
  *)
    echo "error: fixture must be wordpress or discourse (got '$FIXTURE')" >&2
    exit 2
    ;;
esac

# The customer's engine scope for a scoped run (#1574): engine ids only, so the value
# can never carry anything else into the prompt.
TARGET_DATABASES="${E2E_LLM_TARGET_DATABASES:-}"
if [ -n "$TARGET_DATABASES" ] && ! [[ "$TARGET_DATABASES" =~ ^[a-z_]+(,[a-z_]+)*$ ]]; then
  echo "error: E2E_LLM_TARGET_DATABASES must be comma-separated engine ids such as" \
    "dynamodb,aurora_postgresql (got '$TARGET_DATABASES')" >&2
  exit 2
fi

OUT="${E2E_OUTPUT:-test-results}/llm-${MODE}-${FIXTURE}"
mkdir -p "$OUT"
# A previous run's outputs in a reused folder (the documented dry run reuses one)
# must never stand in for this run's: a test step the job budget skips or stops
# writes no junit, and results.json would otherwise read the old file (#1593).
# Only these files: a dry run's $E2E_LLM_TRANSCRIPT may live in this folder.
rm -f "$OUT/job.tar.gz" "$OUT/job.findings.json" "$OUT/results.json" "$OUT/steps.json" "$OUT/summary.json" "$OUT/judge.json" \
  "$OUT/reports-junit.xml" "$OUT/ui-junit.xml" "$OUT/explore.json" "$OUT/explore-expected.json" \
  "$OUT/invariants.json"
DRY_RUN="${E2E_LLM_DRY_RUN:-0}"

# PHASE names the preflight step in progress, for the EXIT trap's fallback
# results.json. CLAUDE_STARTED gates the trap's UI cleanup: before the run
# there is nothing of ours to stop (and a developer's own local UI must not be
# touched by a run that never started).
PHASE="setup"
CLAUDE_STARTED=0
# The deadline run_before_deadline (ci/lib.sh) holds the test steps to.
export E2E_LLM_DEADLINE_TS=$(($(date +%s) + ${E2E_LLM_JOB_BUDGET:-$(e2e_llm_default_job_budget "$FIXTURE")}))
on_exit() {
  local rc=$?
  # The fallback results.json first, so collect-job can mark a scan finding in it.
  if [ ! -s "$OUT/results.json" ]; then
    printf '{"schema_version": 2, "pass": false, "error": "%s failed before the run"}\n' \
      "$PHASE" >"$OUT/results.json"
    [ "$rc" -ne 0 ] || rc=1
  fi
  if [ "$CLAUDE_STARTED" = "1" ]; then
    # Only test-results/ is uploaded: copy the run's own logs (the compact
    # run_assessment.py log in artifacts/<db>/<job>/_logs/, the local UI's
    # server logs) into $OUT/job-logs/, each capped at its last 1 MB.
    uv run python ci/llm/run.py collect-logs --artifact-root "$ARTIFACT_ROOT" --out "$OUT" \
      --db "${DB:-}" --job "${JOB:-}" \
      --extra-log "$REPO_ROOT/.local-ui/api.log" --extra-log "$REPO_ROOT/.local-ui/serve.log" \
      >/dev/null 2>&1 || true
    # The job's replay artifacts as one job.tar.gz, so the replay
    # (ci/replay.sh, #1463) has the assignment versions, collector output, triage
    # and the rest, not only the synthesis folder.
    # Only the files the replay reads are archived, and every uploaded file here is
    # scanned too (#2053): a value on one line is redacted; a key, a cloud credential,
    # a file it cannot read or clean withholds that file (and the archive), and a run
    # with any finding withholds its binary uploads. A finding is listed (file, line,
    # kind; never the value) in job.findings.json, fails the run in results.json and
    # fails this job. A scan that cannot finish withholds every upload (fail closed).
    # The JSON (counts only) goes to the job log and the console.
    mkdir -p "$OUT/job-logs"
    if ! uv run python ci/llm/run.py collect-job --artifact-root "$ARTIFACT_ROOT" --out "$OUT" \
      --db "${DB:-}" --job "${JOB:-}" >"$OUT/job-logs/collect-job.json" 2>&1; then
      find "$OUT" \( -type f -o -type l \) ! -path "$OUT/job-logs/collect-job.json" -delete
      printf '{"schema_version": 2, "pass": false, "error": "%s"}\n' \
        "the private scan failed; every upload was withheld" >"$OUT/results.json"
      rc=1
    fi
    echo "collect-job: $(cat "$OUT/job-logs/collect-job.json" 2>/dev/null)" >&2
    if [ -s "$OUT/job.findings.json" ]; then
      echo "error: the private scan found values in the upload; see $OUT/job.findings.json" >&2
      rc=1
    fi
    # The run may have left its own local API/UI up (ui/both modes); stop them
    # via the same allowlisted script /modernize uses, not pkill -- see
    # scripts/start_local_ui.py's module docstring.
    uv run python scripts/start_local_ui.py --stop >/dev/null 2>&1 || true
  fi
  exit "$rc"
}
trap on_exit EXIT

PHASE="artifact-root-check"
DEFAULT_ARTIFACT_ROOT="$REPO_ROOT/artifacts"
mkdir -p "$DEFAULT_ARTIFACT_ROOT"
if [ "$DRY_RUN" = "1" ]; then
  ARTIFACT_ROOT="${E2E_LLM_ARTIFACT_ROOT:-$DEFAULT_ARTIFACT_ROOT}"
else
  ARTIFACT_ROOT="$DEFAULT_ARTIFACT_ROOT"
  if [ -n "${E2E_LLM_ARTIFACT_ROOT:-}" ]; then
    want="$(cd "$DEFAULT_ARTIFACT_ROOT" && pwd -P)"
    got="$( (cd "$E2E_LLM_ARTIFACT_ROOT" 2>/dev/null && pwd -P) || printf '%s' "$E2E_LLM_ARTIFACT_ROOT")"
    if [ "$got" != "$want" ]; then
      echo "error: E2E_LLM_ARTIFACT_ROOT=$E2E_LLM_ARTIFACT_ROOT is only honoured with E2E_LLM_DRY_RUN=1;" \
        "a real run always writes to $DEFAULT_ARTIFACT_ROOT (see ci/README.md)" >&2
      exit 2
    fi
  fi
fi
mkdir -p "$ARTIFACT_ROOT"

# step() runs a command, records its exit code, and -- unlike a bare command
# under this script's `set -e` (inherited from lib.sh) -- always continues to
# the next step. Reviewers need results.json even when an earlier step (the
# claude run, a pytest invocation, the judge) failed, so the script collects
# every step's outcome and only exits non-zero at the very end.
#
# Parallel arrays (STEP_NAMES/STEP_CODES), not an associative array: macOS's
# shipped /bin/bash is 3.2, which has no `declare -A` (that needs bash 4+).
STEP_NAMES=()
STEP_CODES=()

step() {  # step NAME CMD...
  local name="$1" rc
  shift
  log "step: $name"
  if "$@"; then
    rc=0
  else
    rc=$?
    echo "warning: step '$name' failed (exit $rc)" >&2
  fi
  STEP_NAMES+=("$name")
  STEP_CODES+=("$rc")
}

step_status() {  # step_status NAME -- prints the recorded exit code, or nothing if NAME never ran
  local name="$1" i
  for i in "${!STEP_NAMES[@]}"; do
    if [ "${STEP_NAMES[$i]}" = "$name" ]; then
      echo "${STEP_CODES[$i]}"
      return 0
    fi
  done
  return 1
}

write_steps_json() {
  {
    echo "{"
    local first=1 i
    for i in "${!STEP_NAMES[@]}"; do
      [ "$first" -eq 1 ] || echo ","
      first=0
      printf '  "%s": %s' "${STEP_NAMES[$i]}" "${STEP_CODES[$i]}"
    done
    echo
    echo "}"
  } >"$OUT/steps.json"
}

# --- UI bundle (ui/both) -----------------------------------------------------

# Built before the claude call, not inside it: scripts/start_local_ui.py only
# builds when src/ui/build/ is missing, and an npm ci + react-scripts build
# inside one Bash tool call would race the tool's timeout. The UI smoke tests
# below reuse the same bundle.
if [ "$MODE" != "chat" ]; then
  step build-ui build_ui
fi

# --- the headless /modernize run (or its dry-run stand-in) -----------------

if [ "$DRY_RUN" = "1" ]; then
  PHASE="dry-run-transcript"
  : "${E2E_LLM_TRANSCRIPT:?E2E_LLM_DRY_RUN=1 requires E2E_LLM_TRANSCRIPT=<path to a transcript .jsonl>}"
  run_claude() {
    log "dry run: using fixture transcript $E2E_LLM_TRANSCRIPT (no claude call, no model access needed)"
    cp "$E2E_LLM_TRANSCRIPT" "$OUT/transcript.jsonl"
    echo "claude exit=0 duration=0s (dry run)" | tee "$OUT/claude-exit.txt" >/dev/null
  }
  CLAUDE_STARTED=1
  step claude run_claude
else
  export ANTHROPIC_MODEL="${ANTHROPIC_MODEL:-global.anthropic.claude-sonnet-5-5}"
  export DISABLE_AUTOUPDATER=1 DISABLE_TELEMETRY=1
  # #2175: in `claude -p`, Claude Code stops every background task still running this long
  # after the session's last turn and ends the session (default 600000 = 10 minutes). It is
  # CLI internals, not in the public docs: verified in 2.1.288 (a part killed 600 s after the
  # last turn, batch11121152) and in the 2.1.304 binary (the variable, its 600000 default and
  # its "stopping them" message). 30 minutes is the Stop hook's hung limit
  # (scripts/hooks/require_modernize_result.py), so the CLI never cuts a run off first and,
  # after a `failed` line, holds the session no longer than that.
  export CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="${CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS:-1800000}"
  PHASE="require-env"
  if [ -z "${ANTHROPIC_API_KEY:-}" ]; then
    require_env CLAUDE_CODE_USE_BEDROCK AWS_REGION
  fi

  CLAUDE_BIN="${CLAUDE_BIN:-claude}"
  CLAUDE_CODE_VERSION="${CLAUDE_CODE_VERSION:-2.1.288}"
  if ! command -v "$CLAUDE_BIN" >/dev/null 2>&1; then
    PHASE="install-claude"
    log "installing Claude Code (@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION})"
    npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"
  fi
  PHASE="claude-version"
  "$CLAUDE_BIN" --version </dev/null | tee "$OUT/claude-version.txt"

  HELP_TEXT="$("$CLAUDE_BIN" --help </dev/null 2>&1 || true)"
  CLAUDE_FLAGS=(--output-format stream-json --settings "$REPO_ROOT/.claude/settings.ci.json" --permission-mode dontAsk)
  if grep -q -- '--max-turns' <<<"$HELP_TEXT"; then
    CLAUDE_FLAGS+=(--max-turns "${E2E_LLM_MAX_TURNS:-200}")
  else
    echo "warning: $CLAUDE_BIN --help does not list --max-turns; the run is capped only by" \
      "--max-budget-usd (if supported) and the ${E2E_LLM_TIMEOUT:-3600}s wall-clock timeout" >&2
  fi
  if grep -q -- '--max-budget-usd' <<<"$HELP_TEXT"; then
    CLAUDE_FLAGS+=(--max-budget-usd "${E2E_LLM_MAX_BUDGET_USD:-50}")
  fi
  if grep -q -- '--setting-sources' <<<"$HELP_TEXT"; then
    CLAUDE_FLAGS+=(--setting-sources project)
  fi
  if grep -q -- '--strict-mcp-config' <<<"$HELP_TEXT"; then
    CLAUDE_FLAGS+=(--strict-mcp-config)
  fi
  if grep -q -- '--verbose' <<<"$HELP_TEXT"; then
    CLAUDE_FLAGS+=(--verbose)
  fi
  # Hook lifecycle events (system/hook_response) in the stream, so check-transcript can flag a
  # PreToolUse hook that ended in a non-blocking error (#747).
  if grep -q -- '--include-hook-events' <<<"$HELP_TEXT"; then
    CLAUDE_FLAGS+=(--include-hook-events)
  fi
  {
    printf 'flags:'
    printf ' %q' "${CLAUDE_FLAGS[@]}"
    printf '\n'
  } | tee "$OUT/claude-flags.txt"

  PHASE="prepare-input"
  log "prepare input"
  WORK="$OUT/input"
  mkdir -p "$WORK"
  unzip -o -q "$REPO_ROOT/docs/examples/$FIXTURE/$FIXTURE.zip" -d "$WORK"
  # The sample's synthetic routine set (#2385), as the deterministic e2e adds it, so the
  # headless run checks routines and reaches a routine repair round (Phase 6f).
  uv run python ci/llm/sample_routines.py "$WORK/$FIXTURE-collection.json" "$FIXTURE" \
    >"$OUT/sample-routines.json"
  # This is the job cursor the orchestrator reads/writes, not a data source of
  # truth -- removing it only resets which job the NEXT run picks up from, and
  # never touches anything under $ARTIFACT_ROOT. See ci/README.md.
  rm -f "$REPO_ROOT/.modernizer-state.json"

  TIMEOUT_BIN=""
  if command -v timeout >/dev/null 2>&1; then
    TIMEOUT_BIN="timeout"
  elif command -v gtimeout >/dev/null 2>&1; then
    TIMEOUT_BIN="gtimeout"
  else
    log "no timeout/gtimeout found on PATH; running claude with no wall-clock timeout"
  fi

  CLAUDE_CMD=(env MODERNIZER_CI_SANDBOX=1)
  [ -n "$TIMEOUT_BIN" ] && CLAUDE_CMD+=("$TIMEOUT_BIN" "${E2E_LLM_TIMEOUT:-3600}")
  PROMPT="/modernize $WORK/$FIXTURE-collection.json --auto --mode $MODE"
  if [ -n "$TARGET_DATABASES" ]; then
    PROMPT="$PROMPT --target-databases $E2E_LLM_TARGET_DATABASES"
  fi
  CLAUDE_CMD+=("$CLAUDE_BIN" -p "$PROMPT" "${CLAUDE_FLAGS[@]}")

  run_claude() {
    local start_ts rc
    start_ts=$(date +%s)
    # </dev/null: `claude -p` reads stdin as extra prompt input; never let it
    # block on (or swallow) the CI runner's stdin.
    if "${CLAUDE_CMD[@]}" >"$OUT/transcript.jsonl" </dev/null; then
      rc=0
    else
      rc=$?
    fi
    echo "claude exit=$rc duration=$(($(date +%s) - start_ts))s" | tee "$OUT/claude-exit.txt" >/dev/null
    return "$rc"
  }
  log "headless /modernize ($MODE, $FIXTURE)"
  CLAUDE_STARTED=1
  step claude run_claude
fi
PHASE="after-claude"

# --- the model that answered (#1574) ------------------------------------------

if [ "$DRY_RUN" != "1" ]; then
  # A claude wrapper script on PATH can run another model than ANTHROPIC_MODEL; the
  # transcript records the one it ran.
  run_check_model() {
    uv run python ci/llm/run.py check-model "$OUT/transcript.jsonl" --expected "$ANTHROPIC_MODEL" \
      >"$OUT/model.json"
  }
  step check-model run_check_model
fi

# --- transcript health + mode assertion -------------------------------------

run_check_transcript() {
  uv run python ci/llm/run.py check-transcript "$OUT/transcript.jsonl" --mode "$MODE" >"$OUT/summary.json"
}
step check-transcript run_check_transcript

DB=""
JOB=""
if [ -s "$OUT/summary.json" ]; then
  DB_JOB="$(
    uv run python - "$OUT/summary.json" <<'PYEOF' || true
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    print(d.get("db") or "", d.get("job_id") or "")
except Exception:
    print("", "")
PYEOF
  )"
  read -r DB JOB <<<"$DB_JOB"
fi

TOKEN_USAGE_ARGS=()
EXPLORE_ARGS=()
INVARIANTS_ARGS=()

# --- deliverable checks + judge, only if we have a job to point them at -----

if [ -n "$DB" ] && [ -n "$JOB" ]; then
  log "deliverable checks for db=$DB job=$JOB"

  # The judge goes first (#1593): it needs only the job's deliverables, and after the
  # browser tests a slow UI step once left it no time before the job limit. The
  # deliverables are rendered first the way the report tests' external-job fixture
  # renders them (tests/e2e/pipeline.py from_existing_job), so the judge grades the
  # same files the tests check.
  run_render() {
    uv run python scripts/run_report.py --job-id "$JOB" --db "$DB" --artifact-root "$ARTIFACT_ROOT" >/dev/null
  }
  step render run_render

  # The ADR invariants as queries over the run's own saved artifacts (#2143): every
  # assignment version, design, design split and report. No model; a failing check
  # fails the run through results.json's required `invariants` check.
  run_invariants() {
    uv run python scripts/check_invariants.py "$ARTIFACT_ROOT/$DB/$JOB" --out "$OUT/invariants.json" >/dev/null
  }
  step invariants run_invariants
  INVARIANTS_ARGS=(--invariants "$OUT/invariants.json")

  run_judge() {
    # Median of $JUDGE_SAMPLES (default 3) samples by the pinned judge model
    # ($JUDGE_MODEL overrides it); with E2E_LLM_JUDGE_BASELINE (a saved main
    # judge.json of the same rubric_version) a regression fails the judge step.
    if [ -n "${E2E_LLM_JUDGE_BASELINE:-}" ]; then
      uv run python ci/llm/judge.py --artifact-root "$ARTIFACT_ROOT" --db "$DB" --job "$JOB" --out "$OUT/judge.json" --baseline "$E2E_LLM_JUDGE_BASELINE"
    else
      uv run python ci/llm/judge.py --artifact-root "$ARTIFACT_ROOT" --db "$DB" --job "$JOB" --out "$OUT/judge.json"
    fi
  }
  step judge run_judge

  # /explore (#307), right after the judge (#1977): every model call of the run ends
  # before the long browser tests, so a run that outlives its CI job's model
  # credentials still has them for /explore. It stays under the job budget and its own
  # timeout, so it cannot hold the browser tests past those (#1593). One fixed question
  # about the job, in plain words rather than the catalog's, that needs a parameter (the
  # engine). It runs in its own headless session with the same CLI,
  # permissions and sandbox as /modernize and a small budget and turn cap of its own.
  # The check compares the answer with the catalog entry's own result, which this
  # script runs itself (no model): the session must have run that entry on the job with
  # engine=dynamodb, and the answer must tie the engine's query count (the entry's one row
  # for DynamoDB, not a per-design-object count) to that engine. A dry
  # run skips it unless given a saved session (E2E_LLM_EXPLORE_TRANSCRIPT), and so does
  # an engine scope without DynamoDB.
  EXPLORE_ENTRY="engine_destinations"
  EXPLORE_PARAM="engine=dynamodb"
  EXPLORE_QUESTION="How many queries does DynamoDB serve, and from which source tables?"
  if [ -n "$TARGET_DATABASES" ] && ! [[ ",$TARGET_DATABASES," == *,dynamodb,* ]]; then
    log "the engine scope leaves out DynamoDB: skipping the /explore step"
  elif [ "$DRY_RUN" = "1" ]; then
    if [ -n "${E2E_LLM_EXPLORE_TRANSCRIPT:-}" ]; then
      run_explore() {
        [ "$E2E_LLM_EXPLORE_TRANSCRIPT" -ef "$OUT/explore-transcript.jsonl" ] ||
          cp "$E2E_LLM_EXPLORE_TRANSCRIPT" "$OUT/explore-transcript.jsonl"
      }
    else
      log "dry run: no E2E_LLM_EXPLORE_TRANSCRIPT, skipping the /explore step"
    fi
  else
    # The /modernize flags, with the explore session's own caps in place of its turn
    # and budget caps (each only there when the CLI lists the flag).
    EXPLORE_FLAGS=()
    prev=""
    for flag in "${CLAUDE_FLAGS[@]}"; do
      case "$prev" in
        --max-turns) flag="${E2E_LLM_EXPLORE_MAX_TURNS:-15}" ;;
        --max-budget-usd) flag="${E2E_LLM_EXPLORE_MAX_BUDGET_USD:-2}" ;;
      esac
      EXPLORE_FLAGS+=("$flag")
      prev="$flag"
    done
    EXPLORE_CMD=(env MODERNIZER_CI_SANDBOX=1)
    [ -n "$TIMEOUT_BIN" ] && EXPLORE_CMD+=("$TIMEOUT_BIN" "${E2E_LLM_EXPLORE_TIMEOUT:-600}")
    EXPLORE_CMD+=("$CLAUDE_BIN" -p "/explore --job-id $JOB $EXPLORE_QUESTION" "${EXPLORE_FLAGS[@]}")
    run_explore() {
      "${EXPLORE_CMD[@]}" >"$OUT/explore-transcript.jsonl" </dev/null
    }
  fi
  if declare -F run_explore >/dev/null; then
    run_explore_expected() {
      uv run python scripts/graph_query.py run "$EXPLORE_ENTRY" --job-id "$JOB" --db "$DB" \
        --param "$EXPLORE_PARAM" --artifact-root "$ARTIFACT_ROOT" >"$OUT/explore-expected.json"
    }
    step explore-expected run_explore_expected
    step explore run_before_deadline run_explore
    run_check_explore() {
      uv run python ci/llm/run.py check-explore "$OUT/explore-transcript.jsonl" \
        --expected "$OUT/explore-expected.json" --entry "$EXPLORE_ENTRY" --job-id "$JOB" \
        --param "$EXPLORE_PARAM" --names destination,source_tables --count queries --rows top \
        >"$OUT/explore.json"
    }
    step check-explore run_check_explore
    EXPLORE_ARGS=(--explore "$OUT/explore.json")
  fi

  # The headless run may have left its own local API/UI up (ui/both); the e2e
  # fixtures below start their own on the same ports, so stop any leftovers first.
  uv run python scripts/start_local_ui.py --stop >/dev/null 2>&1 || true

  run_install_browsers() {
    # The shared helpers from lib.sh (#1363): retry with a watchdog, and apt only when a
    # browser cannot launch (the all-in-one install flag stalled whole jobs on a slow mirror, #1375).
    playwright_install_with_retry chromium webkit
    if [ "${CI:-}" = "true" ]; then
      playwright_ensure_deps chromium webkit
    fi
  }
  step install-browsers run_install_browsers

  # test_docs_site.py checks the help site, not this run's deliverables; ci/e2e.sh
  # builds the site and runs it (Chromium only).
  run_report_tests() {
    E2E_ARTIFACT_ROOT="$ARTIFACT_ROOT" E2E_DB="$DB" E2E_JOB="$JOB" E2E_OUTPUT="$OUT" \
      uv run pytest tests/e2e -m "e2e and not deterministic" -p no:xdist --fail-on-skip \
      --ignore=tests/e2e/test_ui.py --ignore=tests/e2e/test_docs_site.py \
      --browser chromium --browser webkit \
      --output="$OUT/pw-reports" --junitxml="$OUT/reports-junit.xml" -q
  }
  step report-tests run_before_deadline run_report_tests

  if [ "$MODE" != "chat" ]; then
    run_ui_tests() {
      E2E_ARTIFACT_ROOT="$ARTIFACT_ROOT" E2E_DB="$DB" E2E_JOB="$JOB" E2E_OUTPUT="$OUT" \
        uv run pytest tests/e2e/test_ui.py -m e2e -p no:xdist --fail-on-skip --browser chromium \
        --output="$OUT/pw-ui" --junitxml="$OUT/ui-junit.xml" -q
    }
    step ui-tests run_before_deadline run_ui_tests
  fi
else
  log "no job_id/db parsed from the transcript (check-transcript failed) -- skipping deliverable checks and judge"
fi

# --- per-phase and per-agent token usage (#676, #763) ------------------------

# After the /explore session, so its turns and cost are a row of the same table.
# A failed step still leaves token_usage.json (with an error) or no file at all;
# either way results.json reports token_usage_error.
if [ -n "$DB" ] && [ -n "$JOB" ]; then
  TOKEN_USAGE_EXPLORE=()
  if [ "${#EXPLORE_ARGS[@]}" -gt 0 ] && [ -s "$OUT/explore-transcript.jsonl" ]; then
    TOKEN_USAGE_EXPLORE=(--explore "$OUT/explore-transcript.jsonl")
  fi
  run_token_usage() {
    uv run python ci/llm/token_usage.py "$OUT/transcript.jsonl" \
      --artifact-root "$ARTIFACT_ROOT" --db "$DB" --job "$JOB" \
      "${TOKEN_USAGE_EXPLORE[@]+"${TOKEN_USAGE_EXPLORE[@]}"}"
  }
  step token-usage run_token_usage
  TOKEN_USAGE_ARGS=(--token-usage "$ARTIFACT_ROOT/$DB/$JOB/_logs/token_usage.json")
fi

# --- merge everything into results.json -------------------------------------

JUNIT_ARGS=("$OUT/reports-junit.xml")
[ "$MODE" != "chat" ] && JUNIT_ARGS+=("$OUT/ui-junit.xml")

PHASE="results"
run_results() {
  uv run python ci/llm/run.py results --out "$OUT/results.json" \
    --transcript-summary "$OUT/summary.json" \
    --pytest-junit "${JUNIT_ARGS[@]}" \
    --judge "$OUT/judge.json" \
    --mode "$MODE" --fixture "$FIXTURE" \
    --claude-exit "$OUT/claude-exit.txt" \
    "${TOKEN_USAGE_ARGS[@]+"${TOKEN_USAGE_ARGS[@]}"}" \
    "${EXPLORE_ARGS[@]+"${EXPLORE_ARGS[@]}"}" \
    "${INVARIANTS_ARGS[@]+"${INVARIANTS_ARGS[@]}"}"
}
step results run_results

write_steps_json
cat "$OUT/results.json" 2>/dev/null || echo "(no results.json produced)"

EXIT_CODE=0
[ "$(step_status claude)" = "0" ] || EXIT_CODE=1
[ "$(step_status results)" = "0" ] || EXIT_CODE=1
if step_status check-model >/dev/null; then
  [ "$(step_status check-model)" = "0" ] || EXIT_CODE=1
fi
if [ "$EXIT_CODE" -ne 0 ]; then
  log "e2e-llm failed -- see $OUT/steps.json and $OUT/results.json"
fi
exit "$EXIT_CODE"
