# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Assignment Resolver — Auto-generates query→engine mappings from analysis results.

Implements the assignment resolution algorithm:
  1. Build signal-based overrides from triage (query-level pattern→engine mapping)
  2. Build anti-pattern penalties from analysis (query-level demotions)
  3. Build co-dependency groups from significant JOIN relationships
  4. Score each query against each engine (0–100), adjusted by signals + anti-patterns
  5. Assign co-dependent groups atomically (all queries → best engine for group)
  6. Assign remaining queries individually (highest adjusted score wins)
  7. Fallback to aurora for queries with no scores
  8. Mark the cache overlay (hot reads ElastiCache can front, #296)
  9. Derive table assignments, dropping source_tables noise the SQL parser
     introduced that is not a table or view the collector saw (#316)

Only system-of-record engines own queries (#296): ElastiCache is a cache layer
(``cache_overlay.CACHE_OVERLAY_ENGINES``) and never owns one, and an engine that
is not a system of record never owns a write. Exact score ties go to the
source-compatible engine; any other tie has no ADR-031 rule and is reported as
unresolved rather than decided by table traffic, query count or name (#503).

The key insight: assignment happens QUERY BY QUERY, not table by table.
Triage signals like text_search→opensearch override table-level averages
because the signal is about the query's workload pattern, not the table's
general suitability.

Every engine ``resolve()`` sets goes through ``move_ledger.apply`` (#616), which
records a Move (pass, rule, score, runner-up, candidate ladder) on
``Assignment.moves``; replaying them rebuilds the assignment exactly. A utility
statement carries two Moves: its scored pick (which counts in the settled
workload later ties read) and then the utility pin.

``resolve()`` accepts an optional ``routing_trace: RoutingTrace`` (#497), off by
default, that records each query's full per-engine score ladder for
``tests/e2e/routing_snapshot.py``'s per-query regression snapshot. See
``routing_trace.RoutingTrace``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

from src.agents.referee import write_groups as write_groups_module
from src.agents.referee.aurora_choice import (
    AURORA_ENGINES,
    choose_heterogeneous_engine,
    detect_heterogeneous_features,
    fallback_aurora_engine,
    pick_aurora_engine,
    pick_aurora_engine_with_tie,
    source_database_engine,
)
from src.agents.referee.cache_overlay import apply_cache_overlay, can_own, overlay_summary
from src.agents.referee.co_dependency import (
    build_co_dependency_groups,
    group_engine_scores,
    is_significant_join,
)
from src.agents.referee.engine_scope import (
    check_in_scope,
    preview_engines_left_out,
    scope_aurora_choice,
    scope_of,
    unservable_gates,
    unservable_record,
    without_opted_out_engines,
    without_unservable_groups,
)
from src.agents.referee.move_ledger import (
    UNSERVABLE,
    MoveLedger,
    apply,
    apply_unservable,
    best_other,
    candidate_ladder,
    check_replay,
    group_key,
    state_of,
)
from src.agents.referee.query_scoring import (
    GATE_KIND_CAPABILITY,
    GATE_KIND_WRITE,
    EngineScore,
    ScoringContext,
    compute_query_confidence,
    explained_breakdown,
    score_query_for_engine,
    waiver_table,
)
from src.agents.referee.reality_check import justification_verdicts
from src.agents.referee.routine_units import (
    ROUTINE_UNIT_LABEL,
    RoutineFollowers,
    build_routine_units,
    follow_reason,
    routine_unit_label,
    routine_unit_members,
    unplaced_reason,
    without_unservable_routine_units,
)
from src.agents.referee.routing_trace import RoutingTrace
from src.agents.referee.table_assignments import derive_table_assignments, retained_engine_for
from src.agents.referee.table_resolution import SourceScope, TableNameResolver
from src.agents.referee.tie_break import (
    TIE_KIND_SOURCE_COMPATIBLE,
    TIE_KIND_STABILITY,
    break_tie,
    pick_unresolved_tie_placeholder,
)
from src.agents.referee.triage import SOURCE_ENGINE_TO_AURORA
from src.agents.referee.utility_statements import is_utility_statement, procedure_internal_reason
from src.agents.referee.write_groups import (
    WRITE_GROUP_LABEL,
    build_write_groups,
    placement_groups,
    unit_call_weights,
    write_group_tables,
)
from src.contracts.assignment_models import (
    Assignment,
    AssignmentSource,
    AssignmentStatus,
    AuroraEngineChoice,
    CacheOverlaySummary,
    QueryAssignment,
    RoutineUnit,
    UnservableQueryAssignment,
)
from src.contracts.move_ledger import (
    CapabilityWaiver,
    GroupGate,
    MoveEvidence,
    MovePass,
    ReasonCode,
)
from src.shared import catalog
from src.shared.engine_names import PLACEHOLDER_ENGINES, display_engine, without_placeholder_engines
from src.shared.move_reasons import render_group_gates
from src.shared.placeholder_tables import is_placeholder_table
from src.shared.progress import say
from src.shared.signal_labels import signal_noun
from src.tools.sql.view_lineage import access_text

# Callers import these from here; they live in the modules imported above.
__all__ = [
    "AssignmentResolver",
    "RoutingTrace",
    "break_owner_tie",
    "build_co_dependency_groups",
    "derive_table_assignments",
    "is_significant_join",
    "retained_engine_for",
]

# Triage signals that strongly indicate an engine is the RIGHT fit for a query.
# When a signal maps query→engine and that engine was selected by triage,
# the query should go to that engine regardless of table-level confidence.
# Cache signals (leaderboard_pattern, session_store) are not here: ElastiCache
# never owns a query, so they are only cache-overlay hints for hot reads (#296,
# ``cache_overlay.CACHE_HINT_SIGNALS``).
# The overrides are the triage signal files' ``override_engine``
# (``src/catalog/triage_signals.toml``, ADR-031 Decision 8, #921).
SIGNAL_ENGINE_OVERRIDES: dict[str, str] = {
    name: signal.override_engine
    for name, signal in catalog.triage_signals().items()
    if signal.override_engine
}

# Engines excluded from the SIGNAL_ENGINE_OVERRIDES entry above unless the
# #326 justification floor agrees the signal is real (#475): a text_search
# signal alone pinned any `LIKE`, including a parameterized `LIKE ?` with no
# visible wildcard, to OpenSearch regardless of traffic or search depth --
# exactly the mechanism that kept 4 shallow, low-traffic admin-search queries
# on a standing OpenSearch domain in a maintainer's run (#326). Reusing
# ``reality_check_floors.justification_verdicts`` keeps the override and the
# reality-check floor applying the same rule, instead of two copies that can
# drift. Scoped by override engine, not by signal name, so a future signal
# that also maps to opensearch gets the same gate for free: the engine file's
# ``override_needs_justification`` (#921).
JUSTIFICATION_GATED_OVERRIDE_ENGINES: frozenset[str] = frozenset(
    e.id for e in catalog.engines() if e.override_needs_justification
)

# The move-ledger rule each signal override records (#616): the signal file's
# ``override_reason_code``. An override onto a placeholder engine (neptune) has
# none: it is never selected (ADR-031 Decision 9), so that override cannot fire.
SIGNAL_OVERRIDE_REASON_CODES: dict[str, ReasonCode] = {
    name: ReasonCode(signal.override_reason_code)
    for name, signal in catalog.triage_signals().items()
    if signal.override_reason_code
}


class AssignmentResolver:
    """Generates default query→engine assignments from analysis outputs."""

    def resolve(
        self,
        triage: dict,
        analysis_outputs: dict[str, dict],
        collector_output: dict,
        *,
        routing_trace: RoutingTrace | None = None,
        sources_of_truth: Mapping[str, str] | None = None,
        score_dimensions: dict[str, dict[str, EngineScore]] | None = None,
    ) -> Assignment:
        """Produce initial assignment based on query-level scoring.

        ``score_dimensions`` (#1471), when given, is filled with ``{query_id: {engine:
        EngineScore}}``: each score the passes compare, explained by the very scorer call
        that computed it (``score_query_for_engine(..., explain=True)``), for the
        assignment's access-pattern record. A gated engine has no entry. Nothing here
        reads it, and explaining a score never changes it, so it changes no routing.

        ``sources_of_truth`` (``{table: engine}``) overrides the sources of truth the
        capability waivers read (Step 6d, ADR-031 Decision 2 Amendment 12, #377): the
        reality check passes its input version's, so the routing trace it reads scores
        each waived query against that version's writes. ``None``, the default, reads
        them from this run's own placement of the writes.

        Every query's pattern dimension is its own access-pattern class score
        (``ScoringContext.from_pipeline``'s pattern model, ADR-031 Decision 14
        Amendment 5, #728).

        For each query:
        1. Check if triage signals mandate a specific engine (override)
        2. Compute per-engine confidence adjusted by anti-pattern penalties
        3. Pick the engine with highest adjusted score

        Respects co-dependent query groups (queries sharing significant
        JOINs on the same tables stay together).
        """
        # Local copy: this method mutates ``analysis_outputs`` (#381, Step 4b below)
        # when it collapses two competing Aurora engines to one, and the caller's own
        # dict is also handed to ``AssignmentValidator`` afterwards -- it must see every
        # engine it originally analyzed, not this method's internal decision.
        # ADR-031 Decision 9: a placeholder engine is never a candidate, and a preview
        # engine is one only when the job's engine scope names it (Amendment 23, #1582),
        # so an analysis output for a preview engine nobody opted into is dropped here,
        # before any query is scored.
        opted_out = preview_engines_left_out(scope_of(triage))
        analysis_outputs = without_opted_out_engines(
            without_placeholder_engines(analysis_outputs), scope_of(triage)
        )

        queries = collector_output.get("queries", {}).get("query_patterns", [])
        tables = collector_output.get("database_schema", {}).get("tables", [])
        # selected_agents can be a list of strings or dicts with agent_type
        raw_selected = triage.get("selected_agents", [])
        selected_engines = (
            {a["agent_type"] if isinstance(a, dict) else a for a in raw_selected}
            - PLACEHOLDER_ENGINES
            - opted_out
        )
        # Computed early (moved up from Step 4b below, #475) so Step 1 can gate
        # a justification-gated signal override by the same source engine the
        # #326 justification floor itself keys off.
        source_engine = source_database_engine(collector_output)
        source_scope = SourceScope.from_collector(collector_output)

        # Step 1: Build signal-based overrides from triage
        signal_overrides = self._build_signal_overrides(
            triage, selected_engines, queries, source_engine
        )

        # Step 2/3b: One shared context (``ScoringContext.from_pipeline``,
        # #549 round-2 review) builds the anti-pattern penalty map and the
        # per-query capability map -- triage's own ``query_capabilities``
        # (built from the collector's signals, #338 follow-up, review of
        # #375 finding 8: a bare COUNT(*)/FOUND_ROWS()/SQL_CALC_FOUND_ROWS
        # query, or a SHOW/SET statement before the resolver's own utility
        # pin runs, needs this gate so it never wins the v1 confidence-
        # scoring path onto an engine that cannot run it), falling back to
        # ``triage.detect_query_capabilities`` run against the collector
        # with triage's own signals (never a fresh re-detection of the
        # signals themselves) only when triage.json itself has no
        # ``query_capabilities`` key at all. This is the SAME context
        # ``score_query_for_engine`` (Step 4 below) and every other per-query
        # scorer (``cache_overlay.fallback_owner``, #549) build theirs with,
        # so a gate or the penalty can never drift out of agreement between
        # this method and another caller.
        scoring_ctx = ScoringContext.from_pipeline(analysis_outputs, triage, collector_output)
        anti_pattern_map = scoring_ctx.anti_pattern_map
        anti_pattern_notes = scoring_ctx.anti_pattern_notes

        # Step 3: Build co-dependency groups, and each written table's write
        # group (ADR-031 Amendment 9, #992): all of a table's writes and locking
        # reads land on one engine, its source of truth. The two kinds merge
        # where they share a query, and each merged unit moves as one.
        query_by_id_early = {q["query_id"]: q for q in queries}
        # A procedure's statements, and a trigger's with the writes that fire it, run
        # together in the routine on the source: each routine unit (#1654, ADR-031
        # Decision 4 Amendment 21) is the merge's third source, and moves as one too.
        co_dep_groups = build_co_dependency_groups(queries, tables)
        write_groups = build_write_groups(queries, source_engine, source_scope)
        routine_units = build_routine_units(
            queries, source_scope, collector_output.get("database_schema") or {}, source_engine
        )
        routine_members = routine_unit_members(routine_units)
        placement_units = placement_groups(co_dep_groups, write_groups, routine_members)
        if routine_members:
            # No cap on how far a routine merges (#1654): the size of the largest unit a
            # routine merged, and its tables, are logged so a run shows how large they get.
            routine_ids = {q for members in routine_members.values() for q in members}
            merged = [u for u in placement_units if set(u) & routine_ids]
            if merged:
                largest = max(merged, key=len)
                largest_tables = {
                    str(t)
                    for qid in largest
                    for t in (query_by_id_early.get(qid) or {}).get("tables_accessed") or []
                }
                say(
                    f"[assignment] Routine units: {len(merged)} placement unit(s) merged "
                    f"by {len(routine_members)} routine(s); the largest holds "
                    f"{len(largest)} statement(s) over {len(largest_tables)} table(s)"
                )
        write_members = set(write_group_tables(write_groups))
        routines_of: dict[str, list[str]] = {}
        for rid, members in routine_members.items():
            for qid in members:
                routines_of.setdefault(qid, []).append(rid)
        query_by_id = {q["query_id"]: q for q in queries}
        # A write unit's engine is its call-rate-weighted mean (#992, ADR-031
        # Amendment 9); other units keep the plain mean.
        unit_weights = unit_call_weights(placement_units, write_groups, query_by_id)

        def _group_label(qid: str) -> str:
            if qid in write_members:
                return WRITE_GROUP_LABEL
            if qid in routines_of:
                return routine_unit_label(routines_of[qid])
            return "co-dependency group"

        def _group_rule(qid: str) -> ReasonCode:
            """The ledger rule a unit member is placed by: its table's write group, else
            its routine unit (#1654), else its co-dependency group."""
            if qid in write_members:
                return ReasonCode.WRITE_GROUP
            if qid in routines_of:
                return ReasonCode.ROUTINE
            return ReasonCode.GROUP_MEAN

        # Step 4: Score each query against each engine (adjusted), via the
        # one shared pipeline (``score_query_for_engine``): the hard
        # exclusion gate, the hard capability gate, the base confidence and
        # the anti-pattern penalty, clamped at 0. A gated ``None`` still
        # needs a 0 recorded in ``scores`` here -- unlike a caller comparing
        # a few candidates, this method must give EVERY analyzed engine an
        # entry for Step 5/6 below to look up -- and its ``gate_reason``
        # becomes the human-readable ``exclusion_notes`` entry directly, with
        # no second run of the gates to find out why (#549 round-2 review,
        # Suggestion 1).
        scores: dict[str, dict[str, int]] = {}
        # query_id -> list of exclusion notes. Each note keeps the raw ``engine`` id
        # and ``gate`` kind (``EngineScore.gate_kind``, never a text match on
        # ``gate_reason`` -- #572) separately from its ``customer_text``: the
        # routing trace (Step 7c) and the homogeneous-Aurora pruning below only
        # ever need to match on engine/gate, never on rendered prose. ``gate_reason``
        # is already customer-safe prose -- display_engine, the exclusion's
        # customer-facing ``customer_message``, a capability label, never the raw
        # engine id, a rule_id tag or the technical, log-only ``description`` --
        # built that way in ``query_scoring.score_query_for_engine`` itself (#572),
        # so every caller of that one shared pipeline gets it for free.
        exclusion_notes: dict[str, list[dict[str, str]]] = {}
        for engine in analysis_outputs:
            for query in queries:
                qid = query["query_id"]
                scores.setdefault(qid, {})

                result = (
                    score_query_for_engine(query, engine, scoring_ctx)
                    if score_dimensions is None
                    else score_query_for_engine(query, engine, scoring_ctx, explain=True)
                )
                if result.score is None:
                    scores[qid][engine] = 0
                    # A gated EngineScore always carries its reason and kind (see
                    # score_query_for_engine's own contract); the "if" is just
                    # mypy narrowing, never expected to be False.
                    if result.gate_reason is not None:
                        exclusion_notes.setdefault(qid, []).append(
                            {
                                "engine": engine,
                                "gate": result.gate_kind or "",
                                "customer_text": result.gate_reason,
                            }
                        )
                    continue

                scores[qid][engine] = int(result.score)
                if score_dimensions is not None:
                    score_dimensions.setdefault(qid, {})[engine] = result

        # Step 4b: Collapse a heterogeneous source's two competing Aurora engines to
        # one (#381). A source with no Aurora dialect of its own (SQL Server, Oracle,
        # DB2) has triage select both aurora_mysql and aurora_postgresql, and both were
        # just scored above like any other candidate. Compare the total adjusted score
        # each would earn across every query -- the design's "winner takes all
        # relational queries" -- before any query is actually assigned, and drop the
        # losing engine from this method's own ``analysis_outputs``/``scores`` so every
        # step after this one (co-dependency groups, ties, the Aurora fallback, the
        # utility-statement pin, table derivation) only ever sees the winner, the same
        # as a homogeneous source only ever had one Aurora candidate to begin with.
        aurora_engine_choice: AuroraEngineChoice | None = None
        both_aurora = AURORA_ENGINES & set(analysis_outputs)
        # A statement on temporary objects that follows its routine (#1891, ADR-031
        # Decision 4 Amendment 20) is never placed by its own score: it counts in no
        # total below and joins no unit, and is placed after the rest (Step 7b), on its
        # routine's engine. The same predicate every later pass reads, whatever the
        # engine scope.
        followers = RoutineFollowers.of(queries, source_scope)
        if source_engine not in SOURCE_ENGINE_TO_AURORA and len(both_aurora) == 2:
            totals = {
                engine: float(
                    sum(
                        scores.get(q["query_id"], {}).get(engine, 0)
                        for q in queries
                        if q["query_id"] not in followers
                    )
                )
                for engine in both_aurora
            }
            features = detect_heterogeneous_features(collector_output, source_engine)
            winner, trace = choose_heterogeneous_engine(sorted(both_aurora), totals, features)
            loser = next(e for e in both_aurora if e != winner)
            analysis_outputs = {e: a for e, a in analysis_outputs.items() if e != loser}
            for qid_scores in scores.values():
                qid_scores.pop(loser, None)
            for explained in (score_dimensions or {}).values():
                explained.pop(loser, None)
            aurora_engine_choice = AuroraEngineChoice(
                source_engine=source_engine,
                engine=winner,
                totals=trace["totals"],
                margin=trace["margin"],
                deciding_features=trace["deciding_features"],
                reason=trace["reason"],
            )

        # The "retained Aurora engine" passed to ``derive_table_assignments`` below,
        # the same role ``retained_engine_for`` plays for every other caller (#317):
        # the source's own dialect when it has one, else the #381 winner just computed,
        # else ``None`` (no source engine at all, or no Aurora candidate selected --
        # unaffected by this change). Computed here, rather than by calling
        # ``retained_engine_for(collector_output)`` again, because that helper only
        # knows ``SOURCE_ENGINE_TO_AURORA`` -- it has no way to see the #381 choice
        # this method just made.
        # A customer's engine scope (#1327, ADR-031 Decision 2 Amendment 14) that left
        # exactly one Aurora engine in, not the source's own, made the choice: recorded
        # like #381's, so wave 1 and the gap check name the in-scope engine.
        scope = scope_of(triage)
        if aurora_engine_choice is None:
            aurora_engine_choice = scope_aurora_choice(source_engine, analysis_outputs, scope)
        effective_relational_engine = (
            aurora_engine_choice.engine if aurora_engine_choice else None
        ) or SOURCE_ENGINE_TO_AURORA.get(source_engine)

        # Capability guarantee for a homogeneous source (review of #474, round 3):
        # this exact query already ran on the source database, so the
        # source-compatible Aurora engine (MySQL/MariaDB -> aurora_mysql,
        # PostgreSQL -> aurora_postgresql) is always ownable and serviceable for
        # it -- never hard-excluded (``check_exclusions``) or capability-zeroed
        # (``can_engine_serve_capability``) the way a purpose-built engine can
        # be, even if a future rule would otherwise drop it. This is a presence
        # guarantee, not a score override: it still competes on its own
        # confidence score below, and a clearly higher-scoring engine still
        # wins. An exact tie already goes to it, via the resolver's existing
        # source-compatible tie-break (``break_owner_tie``'s first rule) -- not
        # duplicated here. A heterogeneous source (#381, no entry in
        # ``SOURCE_ENGINE_TO_AURORA``) has no such guarantee: ``aurora_engine_
        # choice``'s winner, if any, is only a normal scored candidate here.
        homogeneous_aurora = SOURCE_ENGINE_TO_AURORA.get(source_engine)
        if homogeneous_aurora and homogeneous_aurora in analysis_outputs:
            analysis = analysis_outputs[homogeneous_aurora]
            for query in queries:
                qid = query["query_id"]
                # The call explains itself when the dimensions are recorded (#1471).
                guarantee_trace: dict[str, object] | None = (
                    {} if score_dimensions is not None else None
                )
                base_score = compute_query_confidence(
                    qid,
                    query,
                    homogeneous_aurora,
                    analysis,
                    pattern_model=scoring_ctx.pattern_model,
                    cost_score=scoring_ctx.cost_score(query, homogeneous_aurora),
                    trace=guarantee_trace,
                )
                penalty = anti_pattern_map.get((qid, homogeneous_aurora), 0)
                scores.setdefault(qid, {})[homogeneous_aurora] = max(0, base_score - penalty)
                if score_dimensions is not None and guarantee_trace is not None:
                    guarantee_trace.update(gate=None, fit=max(0, base_score - penalty))
                    score_dimensions.setdefault(qid, {})[homogeneous_aurora] = EngineScore(
                        score=float(max(0, base_score - penalty)),
                        breakdown=explained_breakdown(guarantee_trace),
                        penalty=penalty,
                    )
                if qid in exclusion_notes:
                    exclusion_notes[qid] = [
                        n for n in exclusion_notes[qid] if n["engine"] != homogeneous_aurora
                    ]
                    if not exclusion_notes[qid]:
                        del exclusion_notes[qid]

        # Step 5: Assign co-dependent groups atomically. Only engines that may own
        # every query of the group compete (cache engines never own; engines that
        # are not a system of record own no write, #296).
        query_by_id = {q["query_id"]: q for q in queries}
        # The move ledger (#616): every engine this method sets goes through
        # ``move_ledger.apply``, which records a Move with the query's candidate
        # ladder. ``ledger.engines`` is the query -> engine map; a query waiting
        # for a tie-break or the Aurora fallback has no entry yet (``handled``).
        ledger = MoveLedger()
        handled: set[str] = set()
        # Followers (#1891) are placed in Step 7b, after every other query.
        handled.update(followers.routine_of)
        # The scorer's hard gate per (query, engine), read from the exclusion
        # notes above (after the homogeneous-Aurora pruning), never re-run.
        gates_by_query: dict[str, dict[str, str]] = {
            qid: {n["engine"]: n["gate"] for n in notes} for qid, notes in exclusion_notes.items()
        }

        def _score(qid: str, engine: str) -> float | None:
            """The score the passes compare, ``None`` when a hard gate excluded the engine."""
            if gates_by_query.get(qid, {}).get(engine):
                return None
            return scores.get(qid, {}).get(engine)

        def _ownable_scores(query: dict) -> dict[str, float]:
            """Scores of the engines that may own ``query`` and were not gated."""
            qid = query["query_id"]
            return {
                e: s
                for e, s in scores.get(qid, {}).items()
                if can_own(e, query, source_engine) and _score(qid, e) is not None
            }

        def _evidence(
            query: dict,
            *,
            group_scores: Mapping[str, float] | None = None,
            signal: str | None = None,
            replaced_engine: str | None = None,
            source_compatible: bool | None = None,
            group_gates: Iterable[GroupGate] = (),
        ) -> MoveEvidence:
            """The query's candidate ladder (every analyzed engine), plus what the pass saw."""
            qid = query["query_id"]
            ladder = candidate_ladder(
                analysis_outputs,
                scores.get(qid, {}),
                gates_by_query.get(qid, {}),
                [e for e in analysis_outputs if not can_own(e, query, source_engine)],
            )
            return MoveEvidence(
                candidates=ladder,
                group_scores=dict(group_scores or {}),
                group_gates=list(group_gates),
                signal=signal,
                replaced_engine=replaced_engine,
                source_compatible=source_compatible,
            )

        def _group_gates(group: Iterable[str]) -> list[GroupGate]:
            """Per analyzed engine, the first member (by id) it cannot take, and why (#787)."""
            out: list[GroupGate] = []
            for engine in sorted(analysis_outputs):
                for qid in sorted(group):
                    if not can_own(engine, query_by_id.get(qid), source_engine):
                        gate = GATE_KIND_WRITE
                    elif _score(qid, engine) is None:
                        gate = gates_by_query.get(qid, {}).get(engine) or "gated"
                    else:
                        continue
                    out.append(GroupGate(engine=engine, query_id=qid, gate=gate))
                    break
            return out

        assigned_reason: dict[str, str] = {}
        assigned_signal: dict[str, str] = {}

        # Queries left for the Aurora fallback. The engine is chosen once the
        # rest are assigned, since it can depend on how many queries each
        # Aurora engine already serves (#288).
        fallback_qids: list[str] = []
        # The ledger rule (and co-dependency group key) of each fallback query.
        fallback_reason: dict[str, ReasonCode] = {}
        fallback_group: dict[str, str] = {}
        # A fallback group's gates (#787): why no engine could host it.
        fallback_group_gates: dict[str, list[GroupGate]] = {}
        # Exact score ties, resolved once every untied query is placed:
        # source-compatible wins, otherwise reported as unresolved (#503).
        # The last item is what the tie was ranked on (the group's mean scores,
        # or the query's own), kept for the Move's runner-up.
        tied: list[tuple[list[str], list[str], int, str, dict[str, float]]] = []

        for group in placement_units:
            # A unit holding a table's write group is placed by the write-group
            # rule (Amendment 9); its engine comes from the same group mean.
            # Each member says why it moved: a write of a written table by the
            # write-group rule, any other member (a read of a JOIN group the
            # write group merged with) by the co-dependency rule.
            # ADR-031 Decision 2 steps 2-3 (#766): an engine is a candidate for
            # the group only if it may own every member AND no hard gate
            # excluded it for any member -- the group moves as one unit
            # (Decision 4), so an engine that cannot run one member cannot host
            # the group, and never joins its tie at a gated score of 0.
            # ADR-031 Decision 4, Amendment 4 (#727): the group's score on
            # each such engine is the mean of its members' own scores
            # (``co_dependency.group_engine_scores``, the one rule every pass
            # that places a group uses).
            group_score = group_engine_scores(
                group,
                analysis_outputs,
                lambda qid, e: (
                    _score(qid, e) if can_own(e, query_by_id.get(qid), source_engine) else None
                ),
                unit_weights,
            )
            candidates = list(group_score)
            if not candidates:
                # No engine can serve every member (#787): the reason, set once
                # the fallback engine is known, names the gates, and so does the
                # Move's evidence -- never "no analysis available" for a member
                # with real scores of its own.
                gates = _group_gates(group)
                # Still a group (#877): later passes find its members through
                # the trace's group entry and move them as one (Decision 4).
                if routing_trace is not None:
                    routing_trace.record_group(
                        group,
                        {},
                        fallback=ReasonCode.FALLBACK_NO_GROUP_OWNER.value,
                        weights=unit_weights,
                    )
                for qid in group:
                    fallback_qids.append(qid)
                    fallback_reason[qid] = ReasonCode.FALLBACK_NO_GROUP_OWNER
                    fallback_group[qid] = group_key(group)
                    fallback_group_gates[qid] = gates
                    handled.add(qid)
                continue
            if routing_trace is not None:
                routing_trace.record_group(group, group_score, weights=unit_weights)
            top = max(group_score.values())
            best = [e for e in candidates if group_score[e] == top]
            if len(best) > 1:
                tied.append((list(group), best, 0, "group", group_score))
                handled.update(group)
                continue
            for qid in group:
                apply(
                    ledger,
                    qid,
                    best[0],
                    pass_=MovePass.CO_DEPENDENCY,
                    reason_code=_group_rule(qid),
                    score_after=_score(qid, best[0]),
                    runner_up=best_other(group_score, best[0]),
                    evidence=_evidence(query_by_id[qid], group_scores=group_score),
                    group_key=group_key(group),
                )
                assigned_reason[qid] = f"{_group_label(qid)} → {display_engine(best[0])}"

        source_aurora = SOURCE_ENGINE_TO_AURORA.get(source_engine)

        def _individual_best(query: dict) -> tuple[int, list[str]] | None:
            """Step 6's rule: the highest adjusted score among the engines that may own
            ``query`` and passed the hard gates, and every engine at that score."""
            query_scores = _ownable_scores(query)
            if not query_scores:
                return None
            top = max(query_scores.values())
            return int(top), [e for e in query_scores if query_scores[e] == top]

        def _decide_tie(
            qids: list[str], best: list[str], settled: Mapping[str, int]
        ) -> tuple[str, str, str, ReasonCode]:
            """Step 6b's rule for an exact tie: ``break_owner_tie`` seeded with the
            sorted member ids, and the ledger rule that decided it."""
            hash_seed = ",".join(sorted(qids))
            winner, why, tie_kind = break_owner_tie(
                best, source_aurora, settled_counts=settled, query_id=hash_seed
            )
            return winner, why, tie_kind, _tie_reason_code(tie_kind, best, settled, hash_seed)

        def _waiver_candidate(query: dict) -> bool:
            """A lone query a capability waiver could reach (#377): its one table is
            written, and some engine's capability gate on it is waived when that
            engine is the table's source of truth. Placed in Step 6d, once the
            writes are, so its first-assignment Move is the one it keeps."""
            table = waiver_table(query)
            if table is None or table not in write_groups:
                return False
            return any(
                gate == GATE_KIND_CAPABILITY
                and scoring_ctx.with_sources_of_truth({table: engine}).capability_waivers(
                    query, engine
                )
                for engine, gate in gates_by_query.get(query["query_id"], {}).items()
            )

        # Waiver candidates Step 6d places, and the engine Step 6 would have given
        # each untied one: the settled-workload snapshot counts it there, as it
        # counted every lone query before #377, so no other tie changes.
        deferred: list[dict] = []
        deferred_settled: dict[str, str] = {}

        # Step 6: Assign remaining queries individually
        for query in queries:
            qid = query["query_id"]
            if qid in handled or qid in ledger.engines:
                continue

            # Check signal override first. A listed override skips ADR-031
            # Decision 2 steps 3-5, never step 2 (#766): an override onto an
            # engine the hard gate excluded is not applied, and the query is
            # scored below like any other.
            override_engine = signal_overrides.get(qid, {}).get("engine")
            if (
                override_engine
                and can_own(override_engine, query, source_engine)
                and _score(qid, override_engine) is not None
            ):
                engine = signal_overrides[qid]["engine"]
                signal = signal_overrides[qid]["signal"]
                apply(
                    ledger,
                    qid,
                    engine,
                    pass_=MovePass.SIGNAL_OVERRIDE,
                    reason_code=SIGNAL_OVERRIDE_REASON_CODES[signal],
                    score_after=_score(qid, engine),
                    runner_up=best_other(_ownable_scores(query), engine),
                    evidence=_evidence(query, signal=signal),
                )
                # #584: readable signal and engine names; the raw signal
                # travels as data in ``signal_override`` (assigned_signal).
                assigned_reason[qid] = (
                    f"signal override: {signal_noun(signal)} → {display_engine(engine)}"
                )
                assigned_signal[qid] = signal
                continue

            # Otherwise pick the highest adjusted score among the engines that may
            # own it and passed the hard gates. A gated engine is not a candidate
            # (ADR-031 Decision 2 step 2, #766): its recorded 0 must never join an
            # exact tie and win it through ``break_tie``. When no engine passes,
            # the query takes the Aurora fallback below.
            picked = _individual_best(query)
            if picked is not None and _waiver_candidate(query):
                deferred.append(query)
                if len(picked[1]) == 1:
                    deferred_settled[qid] = picked[1][0]
                handled.add(qid)
                continue
            if picked is not None:
                top_score, best = picked
                if len(best) > 1:
                    tied.append(([qid], best, top_score, "individual", _ownable_scores(query)))
                    handled.add(qid)
                    continue
                apply(
                    ledger,
                    qid,
                    best[0],
                    pass_=MovePass.SCORE,
                    reason_code=ReasonCode.HIGHEST_SCORE,
                    score_after=_score(qid, best[0]),
                    runner_up=best_other(_ownable_scores(query), best[0]),
                    evidence=_evidence(query),
                )
                assigned_reason[qid] = f"highest fit for {display_engine(best[0])}"
            else:
                # Step 7: Fallback to aurora engine from triage
                fallback_qids.append(qid)
                fallback_reason[qid] = ReasonCode.FALLBACK_NO_SCORE
                handled.add(qid)
                assigned_reason[qid] = "no engine scored this query"

        # Step 6b: Resolve exact ties (ADR-031 Decision 2, #503). ``settled_counts``
        # is a snapshot of every non-tied query's engine, taken once here, before
        # this loop resolves ANY tie -- so one tie's placeholder pick never feeds
        # the settled-workload count another tie in the same batch is judged
        # against (that would make the result depend on the order ``tied`` happens
        # to be in, which #503 explicitly rules out). Computed unconditionally
        # (not only ``if tied:``) and persisted onto ``routing_trace`` (#503): the
        # reality check reuses this SAME snapshot -- rather than recomputing its
        # own, later,
        # from the final v1 assignment (after the Aurora fallback, the utility
        # pin and signal overrides have filled in more queries) -- so a tie that
        # is otherwise unchanged can never silently re-pick between the same two
        # engines just because the two stages measured "settled" differently.
        settled_counts = Counter(ledger.engines.values())
        settled_counts.update(deferred_settled.values())
        if routing_trace is not None:
            routing_trace.record_settled_counts(settled_counts)
        if tied:
            for qids, best, _top_score, kind, ranked in tied:
                # Sorted member ids (#503): the hash fallback's seed must not
                # depend on ``qids``'s own input order,
                # which here comes from ``build_co_dependency_groups``'s (or the
                # query list's) incidental order, not a stable identifier.
                winner, why, tie_kind, tie_reason = _decide_tie(qids, best, settled_counts)
                is_group = kind != "individual"
                for qid in qids:
                    if routing_trace is not None:
                        routing_trace.record_tie(qid, tie_kind)
                    unresolved = tie_kind == "tie_unresolved"
                    apply(
                        ledger,
                        qid,
                        winner,
                        pass_=MovePass.TIE,
                        reason_code=tie_reason,
                        score_after=_score(qid, winner),
                        runner_up=best_other(ranked, winner),
                        evidence=(
                            _evidence(query_by_id[qid], group_scores=ranked)
                            if is_group
                            else _evidence(query_by_id[qid])
                        ),
                        group_key=group_key(qids) if is_group else None,
                        tied_engines=best if unresolved else (),
                    )
                    if kind == "individual":
                        assigned_reason[qid] = f"highest fit for {display_engine(winner)} ({why})"
                    else:
                        assigned_reason[qid] = (
                            f"{_group_label(qid)} → {display_engine(winner)} ({why})"
                        )

        if fallback_qids:
            # #381 review: still ``selected_engines`` (the fallback must use whichever
            # Aurora engine triage selected, whether or not it was ever analyzed -- the
            # pre-#381 contract this fallback has always had), but with the Step 4b
            # loser explicitly excluded, so a heterogeneous source's fallback only ever
            # sees the engine the resolver actually chose, the same restriction every
            # other step after Step 4b already respects. A two-Aurora-engine
            # ``fallback_pool`` is reachable here (#550 review, Important 4): triage can
            # select both for a heterogeneous source while fewer than two actually got
            # analyzed, which skips the Step 4b collapse above and leaves both in
            # ``selected_engines`` -- see
            # ``test_fallback_reaches_the_shared_tie_break_with_both_aurora_engines``.
            fallback_pool = selected_engines - (
                {e for e in AURORA_ENGINES if e != aurora_engine_choice.engine}
                if aurora_engine_choice
                else set()
            )
            # #550 review (Critical 1/2): the SAME settled-workload snapshot Step 6b
            # just used (``settled_counts``, taken before any tie -- including this
            # one -- was resolved), never a fresh recount of ``assigned`` that would
            # fold Step 6b's own placeholder picks back in; and a tie key built from
            # these specific queries' own ids, the same way Step 6b's ``hash_seed`` is,
            # so this fallback's tie-break is not a constant, workload-independent
            # name preference.
            aurora_fallback, fallback_tie_kind = _resolve_aurora_fallback(
                fallback_pool,
                source_engine,
                settled_counts,
                prior_choice=aurora_engine_choice.engine if aurora_engine_choice else None,
                tie_key=",".join(sorted(fallback_qids)),
            )
            fallback_tied = sorted(AURORA_ENGINES & fallback_pool)
            # #1329 (ADR-031 Decision 2 Amendment 15): the fallback engine is outside
            # the customer's engine scope, so no engine in it can serve these queries.
            # Each is a Move to ``unservable``, never forced onto that engine, and
            # leaves the assignment's queries; a group goes as one, as it would have
            # fallen back as one (Decision 4, Amendment 9).
            if scope is not None and aurora_fallback not in scope:
                for qid in fallback_qids:
                    apply_unservable(
                        ledger,
                        qid,
                        reason_code=fallback_reason[qid],
                        closest_engine=aurora_fallback,
                        evidence=_evidence(
                            query_by_id[qid], group_gates=fallback_group_gates.get(qid, ())
                        ),
                        group_key=fallback_group.get(qid),
                    )
                fallback_qids = []
            for qid in fallback_qids:
                apply(
                    ledger,
                    qid,
                    aurora_fallback,
                    pass_=MovePass.AURORA_FALLBACK,
                    reason_code=fallback_reason[qid],
                    score_after=_score(qid, aurora_fallback),
                    evidence=_evidence(
                        query_by_id[qid], group_gates=fallback_group_gates.get(qid, ())
                    ),
                    group_key=fallback_group.get(qid),
                    tied_engines=fallback_tied if fallback_tie_kind == "tie_unresolved" else (),
                )
                if qid in fallback_group_gates:
                    assigned_reason[qid] = group_fallback_reason(
                        aurora_fallback, fallback_group_gates[qid]
                    )
                if fallback_tie_kind == "tie_unresolved":
                    if routing_trace is not None:
                        routing_trace.record_tie(qid, fallback_tie_kind)

        # Step 6d: Key-scoped counts (ADR-031 Decision 2 Amendment 12, #377). A
        # capability waiver (``gates.toml`` ``[[waivers]]``) lifts a gate for an engine
        # only when the query's table has its source of truth there, so its candidates
        # wait until the writes are placed: each written table's source of truth is
        # read from the ledger (or given, by the reality check), the engine a waiver
        # now lets serve the query is scored by the shared scorer, and the query is
        # placed once, by the Step 6 / 6b rule (``_individual_best``, ``_decide_tie``,
        # the same settled snapshot). A signal override was applied in Step 6 and a
        # placement unit in Step 5, so neither waits here.
        sources = (
            sources_of_truth
            if sources_of_truth is not None
            else write_groups_module.sources_of_truth(write_groups, ledger.engines)
        )
        waiver_ctx = scoring_ctx.with_sources_of_truth(sources)
        waivers_by_query: dict[str, dict[str, list[CapabilityWaiver]]] = {}
        for query in deferred:
            qid = query["query_id"]
            lifted: dict[str, list[CapabilityWaiver]] = {}
            for engine, gate_kind in list(gates_by_query.get(qid, {}).items()):
                waived = waiver_ctx.capability_waivers(query, engine)
                if gate_kind != GATE_KIND_CAPABILITY or not waived:
                    continue
                result = (
                    score_query_for_engine(query, engine, waiver_ctx)
                    if score_dimensions is None
                    else score_query_for_engine(query, engine, waiver_ctx, explain=True)
                )
                if result.score is None:
                    continue
                table = str(waiver_table(query))
                lifted[engine] = [
                    CapabilityWaiver(
                        rule_id=w.rule_id,
                        capability=w.capability,
                        table=table,
                        source_of_truth=sources[table],
                    )
                    for w in waived
                ]
                scores.setdefault(qid, {})[engine] = int(result.score)
                if score_dimensions is not None:
                    score_dimensions.setdefault(qid, {})[engine] = result
                exclusion_notes[qid] = [n for n in exclusion_notes[qid] if n["engine"] != engine]
                if not exclusion_notes[qid]:
                    del exclusion_notes[qid]
                del gates_by_query[qid][engine]
            if lifted:
                waivers_by_query[qid] = lifted
            picked = _individual_best(query)
            if picked is None:  # pragma: no cover - a lifted gate only adds a candidate
                raise RuntimeError(f"waiver candidate {qid!r} lost every candidate")
            top_score, best = picked
            count_tie: str | None = None
            why = ""
            if len(best) == 1:
                winner = best[0]
                reason_code = (
                    ReasonCode.KEY_SCOPED_COUNT if winner in lifted else ReasonCode.HIGHEST_SCORE
                )
            else:
                winner, why, count_tie, reason_code = _decide_tie([qid], best, settled_counts)
                if routing_trace is not None:
                    routing_trace.record_tie(qid, count_tie)
            moved_evidence = _evidence(query)
            moved_evidence.capability_waivers = lifted.get(winner, [])
            apply(
                ledger,
                qid,
                winner,
                pass_=MovePass.TIE if count_tie else MovePass.SCORE,
                reason_code=reason_code,
                score_after=_score(qid, winner),
                runner_up=best_other(_ownable_scores(query), winner),
                evidence=moved_evidence,
                tied_engines=best if count_tie == "tie_unresolved" else (),
            )
            reason = f"highest fit for {display_engine(winner)}"
            if why:
                reason += f" ({why})"
            if winner in lifted:
                reason += (
                    f"; key-scoped count of {lifted[winner][0].table}, whose writes are on "
                    f"{display_engine(winner)}"
                )
            assigned_reason[qid] = reason

        # Step 6c: Surface a reduced capability-redesign penalty's reason
        # (#477) in the assignment reason -- but only on the engine the note
        # is actually about, and only when the query ended up assigned to
        # that engine. Attaching it regardless of the winner (as an earlier
        # version of this fix did) would show up on, say, an Aurora win's
        # reason and misleadingly read as if Aurora were the one that needed
        # the redesign; checking the ledger's engine here means the note only
        # ever describes the engine the query actually landed on.
        for qid, engine in ledger.engines.items():
            note = anti_pattern_notes.get((qid, engine))
            if note:
                assigned_reason[qid] = f"{assigned_reason[qid]} | {note}"
            # A query whose engine's score is the redesigned one says which keys routing
            # assumed there (#1231).
            redesign_note = scoring_ctx.redesign_notes.get((qid, engine))
            if redesign_note:
                assigned_reason[qid] = f"{assigned_reason[qid]} | {redesign_note}"

        # Step 7b: Utility and metadata statements never enter engine routing
        # (#327). SHOW/SET/DESCRIBE/EXPLAIN/CREATE/ALTER/DROP and catalog
        # lookups (information_schema, pg_catalog) are database-administration
        # traffic, not an application access pattern a target engine needs to
        # serve -- a purpose-built engine like DynamoDB has no concept of a
        # column list to SHOW or a session variable to SET. They are pinned to
        # the source-compatible relational engine, overriding whatever the
        # confidence-scoring path above picked, so every other artifact still
        # accounts for every collected query. If no Aurora engine is in play,
        # the earlier assignment is left as-is rather than left unset; since
        # only Aurora passes the sql_admin gate (#766), that is the Aurora
        # fallback.
        # A follower (#1891) goes to the engine its routine's other statements are now
        # all on; with none, or several, or one that may not own it, the pin below is
        # its last resort.
        follow_targets = {
            qid: target
            for qid in followers.routine_of
            if (target := followers.target(qid, ledger.engines)) is not None
        }
        utility_qids = [
            query["query_id"]
            for query in queries
            if query["query_id"] not in follow_targets
            and is_utility_statement(access_text(query), query.get("tables_accessed"), source_scope)
        ]
        procedure_internal_reasons = {
            query["query_id"]: internal_reason
            for query in queries
            if (
                internal_reason := procedure_internal_reason(
                    access_text(query), query.get("tables_accessed"), source_scope
                )
            )
        }
        # #550 review: the pre-tie ``settled_counts`` snapshot (Critical 2), never a
        # fresh recount of ``assigned``, which by now also folds in Step 6b's own
        # placeholder picks and the Aurora fallback just above; and a tie key built
        # from these specific utility queries' own ids (Critical 1), the same way
        # the fallback above and Step 6b's own ``hash_seed`` are. This candidate pool
        # (``analysis_outputs.keys()``) cannot actually hold both Aurora engines by
        # the time this runs though (Important 4): Step 4b above always collapses
        # them to one when the source is heterogeneous and both were analyzed, and a
        # homogeneous source's own dialect always resolves ``pick_aurora_engine``
        # before a tie would ever matter -- so, unlike the fallback above, this stays
        # on the plain, tie-kind-less ``pick_aurora_engine`` rather than building out
        # ``tied_engines``/``record_tie`` bookkeeping for a tie this pool cannot
        # produce today.
        utility_engine = pick_aurora_engine(
            analysis_outputs.keys(),
            source_engine,
            settled_counts,
            prior_choice=aurora_engine_choice.engine if aurora_engine_choice else None,
            tie_key=",".join(sorted(utility_qids)),
        )
        if utility_engine:
            for qid in utility_qids:
                apply(
                    ledger,
                    qid,
                    utility_engine,
                    pass_=MovePass.UTILITY_PIN,
                    reason_code=ReasonCode.OVERRIDE_UTILITY,
                    score_after=_score(qid, utility_engine),
                    runner_up=best_other(_ownable_scores(query_by_id[qid]), utility_engine),
                    evidence=_evidence(
                        query_by_id[qid],
                        replaced_engine=ledger.engine_of(qid),
                        # Only the source's own Aurora dialect is source-compatible; a
                        # heterogeneous source has none (#1292).
                        source_compatible=SOURCE_ENGINE_TO_AURORA.get(source_engine)
                        == utility_engine,
                    ),
                )
                # Only the source's own Aurora dialect is source-compatible; for a
                # heterogeneous source it is the chosen engine (ADR-031 Decision 6
                # Amendment 1, #710).
                compatible = SOURCE_ENGINE_TO_AURORA.get(source_engine) == utility_engine
                # A statement on temp tables or table variables only says so (#1876): it
                # is kept with the utility statements, not routed on its own.
                kind = procedure_internal_reasons.get(qid, "utility/metadata statement")
                assigned_reason[qid] = (
                    f"{kind}, kept on the "
                    f"{'source-compatible' if compatible else 'chosen'} "
                    f"relational engine ({display_engine(utility_engine)})"
                )
                assigned_signal.pop(qid, None)
                # The pin settles the query, so an unresolved tie it went
                # through earlier (Step 6b or the Aurora fallback) leaves no
                # customer choice open: the pin's Move records no tie, which
                # clears it in the ledger.
        for qid, target in follow_targets.items():
            routine = followers.routine_of[qid]
            # Not scored on its own: the Move records its routine's statements' mean
            # score on the engine.
            leader_scores = [
                float(c)
                for leader in followers.leaders[routine]
                if ledger.engines.get(leader) == target
                and (c := ledger.confidence_of(leader)) is not None
            ]
            apply(
                ledger,
                qid,
                target,
                pass_=MovePass.CO_DEPENDENCY,
                reason_code=ReasonCode.ROUTINE_FOLLOW,
                score_after=(sum(leader_scores) / len(leader_scores) if leader_scores else None),
                # No candidate ladder: it was not placed by its own scores.
                evidence=MoveEvidence(),
            )
            assigned_reason[qid] = follow_reason(procedure_internal_reasons[qid], routine, target)
        # The last resort with no relational engine to pin to (an engine scope that
        # leaves Aurora out): no engine in the scope can serve it, as for any query whose
        # fallback is out of scope (#1329). Never a scored pick or a tie.
        unplaced_followers = {
            qid: followers.routine_of[qid]
            for qid in followers.routine_of
            if qid not in follow_targets and not utility_engine
        }
        for qid in unplaced_followers:
            apply_unservable(
                ledger,
                qid,
                reason_code=ReasonCode.FALLBACK_NO_SCORE,
                closest_engine=None,
            )

        # Step 7c: Populate the opt-in routing trace (#497), off by default
        # (``routing_trace is None``). Reads ``exclusion_notes``, ``anti_pattern_map``
        # and ``assigned``/``assigned_reason`` as finalized above. The score recorded
        # for a non-gated engine is always ``scores[qid][engine]`` -- the value
        # Step 5/6 above actually compared when choosing an engine, including #381's
        # Aurora-engine collapse and the #474 homogeneous-engine guarantee -- never a
        # recompute. ``base`` (a fresh, pure, side-effect-free
        # ``compute_query_confidence`` call) and ``penalty`` are kept alongside as
        # diagnostics; a gap between the used score and ``max(0, base - penalty)``
        # (there should never be one, but a future change to either side could
        # silently open one) is recorded as ``adj`` rather than raised, so the
        # snapshot and its diff -- not a crash -- are what surface it (#497 review).
        if routing_trace is not None:
            for query in queries:
                qid = query["query_id"]
                notes = exclusion_notes.get(qid, [])
                ladder: dict[str, object] = {}
                for engine, analysis in analysis_outputs.items():
                    gate = None
                    for excl_note in notes:
                        if excl_note["engine"] == engine:
                            gate = excl_note["gate"]
                            break
                    if gate:
                        ladder[engine] = {"gate": gate}
                        continue
                    base = compute_query_confidence(
                        qid,
                        query,
                        engine,
                        analysis,
                        pattern_model=scoring_ctx.pattern_model,
                        cost_score=scoring_ctx.cost_score(query, engine),
                    )
                    penalty = anti_pattern_map.get((qid, engine), 0)
                    used = scores.get(qid, {}).get(engine, 0)
                    adj = used - max(0, base - penalty)
                    if not can_own(engine, query, source_engine):
                        entry: dict[str, object] = {
                            "gate": GATE_KIND_WRITE,
                            "base": base,
                            "used": used,
                        }
                        if adj:
                            entry["adj"] = adj
                        ladder[engine] = entry
                    elif penalty or adj:
                        entry = {"base": base, "penalty": penalty, "used": used}
                        if adj:
                            entry["adj"] = adj
                        ladder[engine] = entry
                    else:
                        ladder[engine] = used
                payload: dict[str, object] = {
                    "engines": ladder,
                    "assigned_engine": ledger.engines.get(qid, ""),
                    "assigned_reason": assigned_reason.get(qid, ""),
                    # The class the query's pattern dimension came from (#728).
                    "access_class": scoring_ctx.pattern_model.classification(query).name,
                }
                group_info = routing_trace.group_by_query.get(qid)
                if group_info is not None:
                    payload["group"] = group_info
                signal = assigned_signal.get(qid)
                if signal is not None:
                    payload["signal"] = signal
                tie_rule = routing_trace.tie_break_by_query.get(qid)
                if tie_rule is not None:
                    payload["tie_break"] = tie_rule
                # The capabilities a waiver lifted, per engine (#377): the reality
                # check's eligibility reads them with the scores above.
                if qid in waivers_by_query:
                    payload["capability_waivers"] = {
                        e: [w.model_dump() for w in ws] for e, ws in waivers_by_query[qid].items()
                    }
                routing_trace.record(qid, payload)

        # Step 8: Cache overlay (#296): hot bounded reads get cache_engine; the
        # owner stays the engine assigned above.
        # #1329: a query with no engine in the scope is not assigned, so it is left
        # out of the overlay and of every view below.
        servable = [q for q in queries if ledger.engines[q["query_id"]] != UNSERVABLE]
        overlay_dicts = apply_cache_overlay(
            [
                {"query_id": q["query_id"], "assigned_engine": ledger.engines[q["query_id"]]}
                for q in servable
            ],
            servable,
            analysis_outputs.keys(),
            source_database_engine(collector_output),
        )
        overlay_by_id = {o["query_id"]: o for o in overlay_dicts}

        # Build query→tables lookup
        query_tables: dict[str, list[str]] = {}
        for query in queries:
            qid = query["query_id"]
            # A pinned procedure-internal statement has no source table (#1876): it lists
            # none. With no Aurora engine to pin it to, it keeps its collected tables like
            # any other routed query. A placeholder (the collector's ``unknown``, a dummy
            # ``DUAL``) is no table, so no query lists one (#2147): a query whose tables
            # did not resolve lists none.
            query_tables[qid] = (
                []
                if qid in procedure_internal_reasons and (utility_engine or qid in followers)
                else [
                    str(t)
                    for t in query.get("tables_accessed") or []
                    if not is_placeholder_table(t)
                ]
            )

        # Build query assignments
        query_assignments: list[QueryAssignment] = []
        unservable: list[UnservableQueryAssignment] = []
        for query in queries:
            qid = query["query_id"]
            engine = ledger.engines[qid]
            if engine == UNSERVABLE:
                # #1329: no engine in the scope; its record names the gates and the
                # out-of-scope engine the fallback rule would have used.
                move = next(m for m in reversed(ledger.moves) if m.query_id == qid)
                record = unservable_record(
                    qid,
                    query_tables.get(qid, []),
                    rule=move.reason_code.value,
                    scope=scope or (),
                    closest_engine=move.evidence.closest_engine,
                    gates=unservable_gates(move.evidence.candidates, move.evidence.group_gates),
                    group_key=move.group_key,
                    group=(
                        (
                            "write group"
                            if qid in write_members
                            else ROUTINE_UNIT_LABEL if qid in routines_of else "co-dependency group"
                        )
                        if move.group_key
                        else None
                    ),
                )
                if qid in unplaced_followers:
                    record["reason"] = unplaced_reason(
                        procedure_internal_reasons[qid], unplaced_followers[qid]
                    )
                unservable.append(UnservableQueryAssignment.model_validate(record))
                continue
            # The query's score on its engine, set by its Moves (#1373): a
            # utility pin or a fallback reads its engine's score like any other.
            confidence = ledger.confidence_of(qid)
            reason = assigned_reason.get(qid, f"highest fit for {display_engine(engine)}")

            # Append exclusion notes to the reason if this query was excluded from other engines
            if qid in exclusion_notes:
                reason = (
                    reason + " | " + "; ".join(n["customer_text"] for n in exclusion_notes[qid])
                )

            query_assignments.append(
                QueryAssignment(
                    query_id=qid,
                    assigned_engine=engine,
                    confidence=confidence,
                    source_tables=query_tables.get(qid, []),
                    assignment_reason=reason,
                    signal_override=assigned_signal.get(qid),
                    cache_engine=overlay_by_id[qid]["cache_engine"],
                    cache_pattern=overlay_by_id[qid]["cache_pattern"],
                    cache_reason=overlay_by_id[qid]["cache_reason"],
                    tied_engines=ledger.tied_of(qid),
                    pinned=ledger.pinned_of(qid),
                )
            )

        # Step 9: Derive table assignments. Noise the SQL parser can put in
        # source_tables (CTE aliases, catalogs, sequences, keywords, columns)
        # is dropped first (#316), scoped to the tables and views the
        # collector actually saw. A table's primary_engine must always be a
        # durable owner (#317), so pass the retained source-compatible engine
        # as the fallback for tables with no owner engine among their
        # assigned engines.
        table_assignments, unresolved_table_names = derive_table_assignments(
            query_assignments,
            known_tables=TableNameResolver.from_collector(collector_output),
            retained_engine=effective_relational_engine,
            write_groups=write_groups,
        )

        # Flatten co-dep groups to list of lists of query_ids. A group (and a table's
        # write group) is unservable as one unit (#1329), so a group with no assigned
        # member is left out: every view of the groups reads assigned queries only.
        co_dep_lists, write_groups = without_unservable_groups(
            co_dep_groups, write_groups, unservable
        )
        routine_units = without_unservable_routine_units(routine_units, unservable)

        # #616 (ADR-031 Amendment 3): v1 must replay from its own Moves, the same
        # write-time check every later version passes; an unservable query replays to
        # ``unservable`` (#1329).
        check_replay(ledger.moves, {}, state_of(query_assignments, unservable), "first assignment")
        # #1327: no engine outside the customer's engine scope is ever assigned; a
        # query only an out-of-scope engine (the Aurora fallback) would take is
        # unservable (#1329), with no engine for this check to refuse.
        check_in_scope(query_assignments, scope, "first assignment")

        return Assignment(
            job_id=collector_output.get("job_id", "unknown"),
            version=1,
            status=AssignmentStatus.AUTO_GENERATED,
            source=AssignmentSource.ASSIGNMENT_RESOLUTION,
            timestamp=datetime.now(tz=UTC),
            query_assignments=query_assignments,
            table_assignments=table_assignments,
            co_dependency_groups=co_dep_lists,
            write_groups=write_groups,
            routine_units=[RoutineUnit.model_validate(u) for u in routine_units],
            validation_warnings=[],
            cache_overlay=_overlay_model(overlay_summary(overlay_dicts, queries)),
            unresolved_table_names=unresolved_table_names,
            aurora_engine_choice=aurora_engine_choice,
            unservable_queries=unservable,
            moves=ledger.moves,
        )

    def _build_signal_overrides(
        self,
        triage: dict,
        selected_engines: set[str],
        queries: list[dict],
        source_engine: str,
    ) -> dict[str, dict]:
        """Build query_id → {engine, signal} overrides from triage signals.

        Only creates overrides when:
        - The signal type has a known engine mapping (SIGNAL_ENGINE_OVERRIDES)
        - The target engine was selected by triage (available for assignment)
        - The signal has specific query_ids attached
        - For a ``JUSTIFICATION_GATED_OVERRIDE_ENGINES`` target (opensearch,
          #475): the #326 justification floor
          (``reality_check_floors.justification_verdicts``) agrees, per query,
          that the signal reflects real search depth and enough traffic or
          corpus size -- a signal alone (e.g. any ``LIKE``, including a
          parameterized ``LIKE ?`` with no visible wildcard) is not enough to
          pin a standing engine regardless of load. A query the floor
          rejects is not forced anywhere; it falls through to normal
          confidence scoring instead.
        """
        overrides: dict[str, dict] = {}
        query_map: dict[str, dict] | None = None
        for signal in triage.get("signals", []):
            signal_name = signal.get("signal", "")
            override_engine = SIGNAL_ENGINE_OVERRIDES.get(signal_name)
            if not override_engine:
                continue
            if override_engine not in selected_engines:
                continue
            qids = list(signal.get("query_ids", []))
            if override_engine in JUSTIFICATION_GATED_OVERRIDE_ENGINES:
                if query_map is None:
                    query_map = {q["query_id"]: q for q in queries}
                # Grouped by the SIGNAL's own query_ids, not by whatever
                # OpenSearch ends up owning (#475 review, suggestion 1): no
                # assignment exists yet at this point in the resolver, only
                # candidates for the override, so the traffic/corpus floor is
                # judged against exactly the queries this signal is deciding
                # for -- never diluted or inflated by a query that might
                # independently win OpenSearch on its own score, or by one
                # this signal has nothing to do with. The reality check's own
                # mandatory-engine floor (below, ``justification_verdicts``
                # called with ``current_qas``) asks a different, later
                # question -- does the engine's CURRENT, possibly-absorbed
                # workload still earn its place -- so it groups by actual
                # ownership instead; the two are intentionally not the same
                # population.
                verdicts = justification_verdicts(
                    override_engine, [{"query_id": qid} for qid in qids], query_map, source_engine
                )
                qids = [qid for qid in qids if verdicts.get(qid, (False, ""))[0]]
            for qid in qids:
                overrides[qid] = {
                    "engine": override_engine,
                    "signal": signal_name,
                }
        return overrides


# ---------------------------------------------------------------------------
# Owner tie-break (#296, #503)
# ---------------------------------------------------------------------------


def _overlay_model(summary: dict | None) -> CacheOverlaySummary | None:
    return CacheOverlaySummary(**summary) if summary else None


def _tie_reason_code(
    tie_kind: str,
    tied: list[str],
    settled_counts: Mapping[str, int],
    hash_seed: str,
) -> ReasonCode:
    """The ledger rule that decided a first-assignment tie (#616).

    For an unresolved tie, which of Decision 12's two placeholder rules
    decided it: ``pick_unresolved_tie_placeholder`` is pure and is called with
    exactly the arguments ``break_owner_tie`` passed it, so it reports the
    same rule that picked the winner.
    """
    if tie_kind == TIE_KIND_SOURCE_COMPATIBLE:
        return ReasonCode.TIE_SOURCE_COMPATIBLE
    if tie_kind == TIE_KIND_STABILITY:
        return ReasonCode.TIE_STABILITY
    _, by_workload_share = pick_unresolved_tie_placeholder(tied, settled_counts, hash_seed)
    return (
        ReasonCode.TIE_PLACEHOLDER_SETTLED_WORKLOAD
        if by_workload_share
        else ReasonCode.TIE_PLACEHOLDER_HASH
    )


def break_owner_tie(
    engines: list[str],
    source_aurora: str | None,
    *,
    settled_counts: Mapping[str, int] | None = None,
    query_id: str = "",
) -> tuple[str, str, str]:
    """Pick the owner among engines with the same score, and say why
    (ADR-031 Decision 2, #503).

    1. the source-compatible engine (the Aurora engine of the source's
       dialect), when it is one of the tied engines;
    2. otherwise there is no ADR-031 rule for this tie: a deterministic
       engine is still returned (``pick_unresolved_tie_placeholder``'s
       maintainer-decided placeholder, via ``break_tie``), but it is
       reported honestly, in customer-facing wording, as an unresolved tie
       rather than a real rule.

    The returned ``reason`` is the WHOLE customer-facing explanation, not a
    fragment a caller wraps in its own sentence with a raw engine code
    (#503): no raw engine code, no internal ``ADR-031``/issue reference, and
    the pick is never called a "preference" or "non-preferential" either way.

    Table traffic and the engine's name are never the reason a non-Aurora
    tie is decided (#503) -- this is the same ``break_tie`` the reality
    check's placement step uses, so the two cannot drift back out of
    agreement on what a tie means. ``settled_counts``/``query_id`` feed the
    unresolved-tie placeholder only; they never affect the source-compatible
    rule above.

    Cache engines are never in ``engines`` (they own nothing), so a tie can
    never tip a query, hot or not, onto the cache. The first assignment has
    no "current engine" for a query yet (nothing is assigned before this
    runs), so ``break_tie``'s stability rule never fires here -- only in the
    reality check, where a query already has one.

    Returns ``(winner, reason, tie_kind)``.
    """
    winner, tie_kind = break_tie(
        engines, set(), source_aurora, settled_counts=settled_counts, query_id=query_id
    )
    others = ", ".join(display_engine(e) for e in sorted(engines) if e != winner)
    if tie_kind == "source_compatible":
        return (
            winner,
            f"scores tie with {others}; {display_engine(winner)} is the source-compatible "
            "relational engine",
            tie_kind,
        )
    return (
        winner,
        f"scores tie with {others}; no routing rule decides between them; "
        f"listed under {display_engine(winner)} pending your choice",
        tie_kind,
    )


# ---------------------------------------------------------------------------
# Co-dependency group fallback reason (#787)
# ---------------------------------------------------------------------------


def group_fallback_reason(engine: str, gates: Iterable[GroupGate]) -> str:
    """The reason of a co-dependency group member that took the Aurora fallback.

    The group fell back because no analyzed engine can serve every member
    (ADR-031 Decisions 2 and 4); ``gates`` (``MoveEvidence.group_gates``) say,
    per engine, which member and gate ruled it out. The clause comes from the
    move ledger's renderer (:func:`src.shared.move_reasons.render_group_gates`),
    so the assignment reason and the rendered Move word the gates the same way.
    """
    detail = render_group_gates(gates) or "no engine was analyzed"
    return (
        f"co-dependency group → {display_engine(engine)} (fallback: no analyzed engine "
        f"can serve every member; {detail})"
    )


# ---------------------------------------------------------------------------
# Aurora fallback resolution
# ---------------------------------------------------------------------------


def _resolve_aurora_fallback(
    selected_engines: set[str],
    source_engine: str = "",
    query_counts: Mapping[str, int] | None = None,
    *,
    prior_choice: str | None = None,
    tie_key: str = "",
) -> tuple[str, str | None]:
    """Determine which Aurora engine to use as fallback, and the tie kind
    when the pick stayed unresolved (``None`` otherwise, #550 Important 3).

    Uses the Aurora engine selected by triage. When both are selected, the one
    matching the source database's dialect wins, then the shared ADR-031
    tie-break on the recorded SETTLED workload decides (``pick_aurora_engine_
    with_tie``, #288, #550). If no Aurora engine was selected, uses the shared
    fallback rule (:func:`src.agents.referee.aurora_choice.fallback_aurora_engine`,
    #786): the source-compatible Aurora engine, else the generic ``aurora``
    placeholder, and no tie -- the same engine ``cache_overlay.owner_decision``
    falls back to.

    ``prior_choice`` (#381 review) is ``Assignment.aurora_engine_choice.engine``
    when the resolver already made that choice this run -- passed through so
    a 0/0-count tie here never overrides it. ``query_counts`` must be a
    genuine settled count (the resolver's own pre-tie snapshot, never a raw
    recount of the current, possibly already-tied, assignment) and
    ``tie_key`` a stable identifier for the queries this call is deciding --
    see :func:`src.agents.referee.aurora_choice.pick_aurora_engine_with_tie`.
    """
    winner, tie_kind = pick_aurora_engine_with_tie(
        selected_engines,
        source_engine,
        query_counts,
        prior_choice=prior_choice,
        tie_key=tie_key,
    )
    return winner or fallback_aurora_engine(source_engine), tie_kind
