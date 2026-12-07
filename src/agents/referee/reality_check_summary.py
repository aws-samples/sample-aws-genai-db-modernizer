# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Keep the reality-check executive summary consistent with the final records (#236).

The summary is written before the steps that can still change the outcome: the LLM
corrections, the re-run Aurora absorption, the sanity sweep, the customer-override
restore and the record reconciliation. In external mode the LLM writes it from the
deterministic preview, before its own corrections are applied. So it can name an
engine as part of the architecture that the final records consolidate away, or call
an engine eliminated that keeps queries.

:func:`finalize_executive_summary` runs once the records are final. It checks the
summary with :func:`check_summary_against_records`: every engine the summary names
as kept must keep queries, and every engine it names as eliminated must have none.
:func:`check_summary_write_claims` checks what it says about writes against the
final assignment's write owners (#1928): an engine named as carrying writes must
carry some, and a synced copy must run from an engine that carries writes.
On a contradiction the customer sees :func:`build_final_summary`, a short narrative
built from the final records, and the LLM text is kept for audit, as synthesis does
for its own summary (#205).

The check is a heuristic over clauses, not a parser. It errs toward rejecting: a
rejected summary is replaced by a correct deterministic one, while an accepted wrong
one reaches the customer.
"""

from __future__ import annotations

import re

from src.agents.referee.reality_check_writes import result_write_ownership
from src.shared import catalog
from src.shared.cutover_wording import cutover_claims
from src.shared.engine_names import display_engine
from src.shared.progress import say
from src.shared.prose_style import collector_identifiers, find_style_hits, replace_dashes

# Engine names as a summary writes them, longest first so "Aurora MySQL" wins over
# "Aurora". The bare "Aurora" means any Aurora engine.
_AURORA_FAMILY = "aurora*"
_ENGINE_ALIASES: list[tuple[str, str]] = [
    (r"aurora\s+postgre(?:sql|s)", "aurora_postgresql"),
    (r"aurora\s+mysql", "aurora_mysql"),
    (r"aurora", _AURORA_FAMILY),
    (r"dynamodb", "dynamodb"),
    (r"documentdb", "documentdb"),
    (r"opensearch", "opensearch"),
    (r"elasticache|redis|valkey|memcached", "elasticache"),
    (r"neptune", "neptune"),
    (r"keyspaces", "keyspaces"),
]
_ENGINE_RE = re.compile(
    "|".join(f"(?P<e{i}>\\b(?:{pattern})\\b)" for i, (pattern, _) in enumerate(_ENGINE_ALIASES)),
    re.IGNORECASE,
)

# Clause boundaries: punctuation and conjunctions that start a new statement. A comma
# inside an engine list ("DocumentDB, OpenSearch are consolidated away") is not one:
# see _clauses.
_CLAUSE_SPLIT = re.compile(
    r"[.;:!?,()]|\b(?:while|whereas|but|so|because|which|although)\b", re.IGNORECASE
)
_LIST_LEFT = re.compile(r"(?:" + _ENGINE_RE.pattern + r")\s*$", re.IGNORECASE)
_LIST_RIGHT = re.compile(
    r"^\s*(?:(?:and|or)\s+)?(?:(?:the|amazon)\s+)*(?:" + _ENGINE_RE.pattern + r")",
    re.IGNORECASE,
)
_CONJUNCTION_START = re.compile(r"^\s*(?:and|or)\b", re.IGNORECASE)
# A parenthetical engine list after "from five engines" or "the initial assignment
# placed 107 queries on 5 engines" names the starting point, not the outcome.
_HISTORY_LIST = re.compile(
    r"(?P<lead>\b(?:from|initial\w*|original\w*|previous\w*|formerly)\b[^.()]*?\bengines\s*)"
    r"\([^()]*\)",
    re.IGNORECASE,
)

# An engine after one of these, in the same clause, is described as eliminated
# ("removing the DocumentDB cluster", "DynamoDB replaces DocumentDB").
_FORWARD_CUES = re.compile(
    r"\b(?:remov(?:e|es|ed|ing)|eliminat\w*|drop(?:s|ped|ping)?|retir(?:e|es|ed|ing)"
    r"|decommission\w*|replac(?:e|es|ed|ing)|absorb(?:s|ing)?|instead\s+of|rather\s+than"
    r"|without|no\s+(?:separate|dedicated|need\s+for|longer\s+need\w*)|consolidation\s+of)\b",
    re.IGNORECASE,
)
# An engine before one of these is described as eliminated ("DocumentDB is retired",
# "OpenSearch folds into Aurora", "a dedicated OpenSearch domain would not justify",
# "OpenSearch is not required", "DocumentDB goes away").
_BACKWARD_CUES = re.compile(
    r"\b(?:(?:is|are|was|were|be|been|being|gets?|got)\s+(?:(?:\w+ly|both|all|also|now|then)\s+){0,2}"
    r"(?:removed|eliminated|dropped|retired|decommissioned|replaced|absorbed|consolidated"
    r"|folded|merged|not\s+needed|no\s+longer\s+needed|unnecessary|not\s+justified)"
    r"|(?:consolidat|fold|merg|absorb)\w*\s+(?:in)?to|(?:consolidat|fold|merg)\w*\s+onto"
    r"|not\s+(?:required|needed|part\s+of)|drop(?:s|ped)?\s+out|go(?:es)?\s+away|went\s+away"
    r"|would\s+(?:not|have)|no\s+longer|unnecessary)\b",
    re.IGNORECASE,
)
# "no OpenSearch domain", "not DocumentDB": the engine right after is eliminated.
_NEGATION_BEFORE = re.compile(
    r"(?:^|\b)(?:no|not)\s+(?:(?:the|a|an|amazon|separate|dedicated|standalone)\s+)*$",
    re.IGNORECASE,
)
# Statements that an engine carries work; they end the reach of an elimination cue.
_KEEP_CUES = re.compile(
    r"\b(?:stay(?:s|ed)?|remain(?:s|ed|ing)?|keep(?:s|ing)?|kept|retain\w*"
    r"|serv(?:e|es|ed|ing)|handl\w*|cover\w*|takes?|carr(?:y|ies)|owns?|hosts?|primary)\b",
    re.IGNORECASE,
)
# Part of an engine's workload moving does not eliminate the engine: "is partially
# consolidated" (in the cue) or "part of Aurora MySQL" (right before the engine).
_PARTIAL_IN_CUE = re.compile(r"\b(?:partial\w*|partly)\b", re.IGNORECASE)
_PARTIAL_BEFORE = re.compile(
    r"\b(?:part|some|most|much)\s+of\s+(?:(?:the|amazon)\s+)*$", re.IGNORECASE
)
# "the 6 DocumentDB queries consolidate into DynamoDB", "OpenSearch's text search":
# the sentence is about the engine's queries, not about the engine.
_QUERY_LEVEL_AFTER = re.compile(r"^\s+(?:[\w-]+\s+){0,2}?quer(?:y|ies)\b", re.IGNORECASE)
_POSSESSIVE_AFTER = re.compile(r"^['’]s\b", re.IGNORECASE)
# A possessive followed by one of these still says the engine stays ("OpenSearch's
# search index stays in the architecture").
_POSSESSIVE_KEEP = re.compile(
    r"\b(?:stay(?:s|ed)?|remain(?:s|ed)?|keeps?|kept|retain(?:s|ed)?|serves?|continues?"
    r"|runs?|hosts?|handles?|carr(?:y|ies)|survives?)\b",
    re.IGNORECASE,
)
_SOURCE_BEFORE = re.compile(r"\b(?:from|off)\s+(?:(?:the|amazon|a|an)\s+)*$", re.IGNORECASE)
# "previously ran on OpenSearch", "formerly assigned to OpenSearch": history, but only
# when the history word governs this preposition ("queries that were formerly on
# Aurora MySQL move to OpenSearch" still keeps OpenSearch).
_HISTORY_BEFORE = re.compile(
    r"\b(?:previously|formerly|originally|initially)\s+(?:[\w-]+\s+){0,2}?"
    r"(?:on|from|to|in|by|with)\s+(?:(?:the|a|an|amazon)\s+)*$",
    re.IGNORECASE,
)
# The destination of a move: kept, whatever cue the clause carries.
_TARGET_BEFORE = re.compile(
    r"\b(?:into|onto|to|by|on|in|with|via)\s+(?:(?:the|a|an|amazon|single|one)\s+)*$",
    re.IGNORECASE,
)


def _engine_key(match: re.Match) -> str:
    for i, (_, key) in enumerate(_ENGINE_ALIASES):
        if match.group(f"e{i}"):
            return key
    raise AssertionError("unreachable: engine regex matched no alias")


def _clauses(text: str) -> list[str]:
    text = _HISTORY_LIST.sub(lambda m: m.group("lead"), text)
    clauses: list[str] = []
    current, pos = "", 0
    for m in _CLAUSE_SPLIT.finditer(text):
        piece = text[pos : m.start()]
        pos = m.end()
        # Keep a comma between two listed engines inside the clause: "A, B" always,
        # "A, and B" only inside a list already open ("A, B, and C"); otherwise ", and"
        # starts a new statement ("... into DynamoDB, and DynamoDB feeds OpenSearch").
        right = _LIST_RIGHT.match(text[pos:])
        if (
            m.group() == ","
            and right
            and _LIST_LEFT.search(current + piece)
            and (current or not _CONJUNCTION_START.match(text[pos:]))
        ):
            current += piece + ","
            continue
        clauses.append(current + piece)
        current = ""
    clauses.append(current + text[pos:])
    return [c for c in clauses if c.strip()]


def _keep_between(clause: str, start: int, end: int) -> bool:
    return bool(_KEEP_CUES.search(clause, start, end)) if start < end else False


def _claims(summary: str) -> tuple[set[str], set[str]]:
    """Engines the summary names as kept and as eliminated."""
    kept: set[str] = set()
    eliminated: set[str] = set()
    for clause in _clauses(summary):
        forward = list(_FORWARD_CUES.finditer(clause))
        backward = list(_BACKWARD_CUES.finditer(clause))
        for m in _ENGINE_RE.finditer(clause):
            engine = _engine_key(m)
            before, after = clause[: m.start()], clause[m.end() :]
            if _QUERY_LEVEL_AFTER.match(after) or _SOURCE_BEFORE.search(before):
                continue
            if _POSSESSIVE_AFTER.match(after) and not _POSSESSIVE_KEEP.search(after):
                continue
            if _HISTORY_BEFORE.search(before):
                continue
            if _NEGATION_BEFORE.search(before):
                eliminated.add(engine)
                continue
            if _TARGET_BEFORE.search(before):
                kept.add(engine)
                continue
            if _PARTIAL_BEFORE.search(before):
                kept.add(engine)
                continue
            gone = any(
                f.end() <= m.start() and not _keep_between(clause, f.end(), m.start())
                for f in forward
            ) or any(
                b.start() >= m.end()
                and not _keep_between(clause, m.end(), b.start())
                and not _PARTIAL_IN_CUE.search(b.group())
                for b in backward
            )
            (eliminated if gone else kept).add(engine)
    return kept, eliminated


def final_outcome(
    before_distribution: dict[str, int],
    after_distribution: dict[str, int],
    consolidations: list[dict],
    eliminated: set[str] | None = None,
) -> tuple[dict[str, int], set[str]]:
    """Engines that keep queries (with their counts) and engines consolidated away.

    ``eliminated``, when given, is the reality check's own settled answer
    (``src.shared.engine_elimination.eliminated_engines``, #235) computed from the
    actual per-query before/after assignments, not re-derived here from
    ``consolidations``' ``action`` field -- the two already agree whenever
    ``consolidations_from_moves`` produced ``consolidations`` (it uses the same
    shared helper, #235), but a caller that already has the authoritative set
    should read it, not keep a second copy that could drift from it.

    ``None`` (the default, used by every caller before this parameter existed)
    re-derives it the original way: an engine is "fully moved" when a
    consolidation record names it as the source of a ``full`` action; eliminated
    is the before-state engines plus every fully-moved one, minus whatever still
    keeps a nonzero count in ``after_distribution``.
    """
    if eliminated is None:
        fully_moved = {
            c["from_engine"] for c in consolidations if c.get("action", "full") == "full"
        }
        kept = {e: n for e, n in after_distribution.items() if n > 0 and e not in fully_moved}
        eliminated = (set(before_distribution) | fully_moved) - set(kept)
        return kept, eliminated
    kept = {e: n for e, n in after_distribution.items() if n > 0 and e not in eliminated}
    return kept, eliminated


def _family(engine: str, engines) -> list[str]:
    if engine == _AURORA_FAMILY:
        return [e for e in engines if e.startswith("aurora")]
    return [engine] if engine in engines else []


def _queries(n: int) -> str:
    return f"{n} {'query' if n == 1 else 'queries'}"


def _move(n: int) -> str:
    return "moves" if n == 1 else "move"


def _moved_count(engine: str, consolidations: list[dict]) -> int:
    return sum(c.get("query_count", 0) for c in consolidations if c["from_engine"] == engine)


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _moves_from(engine: str, consolidations: list[dict]) -> list[str]:
    targets: dict[str, int] = {}
    for c in consolidations:
        if c["from_engine"] == engine:
            targets[c["to_engine"]] = targets.get(c["to_engine"], 0) + c.get("query_count", 0)
    return [display_engine(t) for t in sorted(targets, key=lambda t: (-targets[t], t))]


def check_summary_against_records(
    summary: str,
    before_distribution: dict[str, int],
    after_distribution: dict[str, int],
    consolidations: list[dict],
    eliminated: set[str] | None = None,
) -> list[str]:
    """Contradictions between ``summary`` and the final records; empty when consistent.

    An engine named as kept must keep queries; an engine named as eliminated must
    have none. An engine named both ways passes when the records eliminate it (the
    summary says where its queries went, then that it is gone), and fails when they
    keep it. ``eliminated``: see :func:`final_outcome`.
    """
    kept, eliminated = final_outcome(
        before_distribution, after_distribution, consolidations, eliminated
    )
    said_kept, said_gone = _claims(summary or "")
    findings: list[str] = []
    for engine in sorted(said_gone):
        for real in _family(engine, kept) or []:
            findings.append(
                f"The summary describes {display_engine(real)} as eliminated, but the final "
                f"assignment keeps {_queries(kept[real])} on it."
            )
    in_play = set(before_distribution) | set(after_distribution)
    for engine in sorted(said_kept - said_gone):
        if not _family(engine, in_play):
            # Never assigned any query ("Neptune is not part of the target").
            continue
        if engine == _AURORA_FAMILY:
            if _family(engine, kept) or not _family(engine, eliminated):
                continue
            names = _family(engine, eliminated)
        elif engine in kept:
            continue
        else:
            names = [engine]
        for real in names:
            targets = _moves_from(real, consolidations)
            where = f" (its queries move to {_join(targets)})" if targets else ""
            findings.append(
                f"The summary describes {display_engine(real)} as part of the final "
                f"architecture, but the final assignment leaves it no queries{where}."
            )
    return findings


# #1928: what a clause says about writes and synced copies. A write cue claims the
# nearest engine in its clause as a writer; a copy cue makes the engine after
# "from/on/by" (or before "Streams") the copy's source, and the other engines the
# copy's readers.
_WRITE_SPLIT = re.compile(r"[.;:!?()]|\b(?:while|whereas|but|although)\b", re.IGNORECASE)
_WRITE_CUE = re.compile(r"\b(?:writes?|written|writer|write\s+operations)\b", re.IGNORECASE)
_WRITE_NEGATION_BEFORE = re.compile(
    r"\b(?:no|not|never|zero|without)\s+(?:[\w-]+\s+){0,2}$", re.IGNORECASE
)
_WRITE_EVERY_BEFORE = re.compile(r"\b(?:every|all)\s+(?:[\w-]+\s+){0,2}$", re.IGNORECASE)
_COPY_CUE = re.compile(
    r"\b(?:cop(?:y|ies)|replicas?|replicated|in\s+sync|synced|change\s+data\s+capture|cdc"
    r"|change\s+streams?)\b",
    re.IGNORECASE,
)
_COPY_SOURCE_BEFORE = re.compile(
    r"\b(?:from|on|off|by|of)\s+(?:(?:the|a|an|amazon)\s+)*$", re.IGNORECASE
)
_STREAMS_AFTER = re.compile(r"^\s+streams?\b", re.IGNORECASE)
CACHE_ENGINES = catalog.engine_ids(role="cache")


def _engines_in(clause: str) -> list[re.Match]:
    return [
        m for m in _ENGINE_RE.finditer(clause) if not _HISTORY_BEFORE.search(clause[: m.start()])
    ]


def _write_claims(summary: str) -> dict[str, set[str]]:
    """Engines the summary names as writers, sole writers, non-writers, copy sources
    and copy readers.

    A write cue is read over a statement split at sentence and contrast boundaries
    only, so a list ("carries the joins, aggregations and transactional writes")
    keeps its engine; the copy cues use the finer :func:`_clauses`.
    """
    claims: dict[str, set[str]] = {k: set() for k in ("writer", "sole", "none", "source", "reader")}
    for statement in _WRITE_SPLIT.split(summary):
        near = [
            m for m in _engines_in(statement) if not _SOURCE_BEFORE.search(statement[: m.start()])
        ]
        for cue in _WRITE_CUE.finditer(statement) if near else ():
            m = min(
                near,
                key=lambda e: (
                    e.start() - cue.end() if e.start() >= cue.end() else cue.start() - e.end()
                ),
            )
            engine = _engine_key(m)
            before = statement[: cue.start()]
            if _WRITE_NEGATION_BEFORE.search(before):
                claims["none"].add(engine)
                continue
            claims["writer"].add(engine)
            if _WRITE_EVERY_BEFORE.search(before):
                claims["sole"].add(engine)
    for clause in _clauses(summary):
        if not _COPY_CUE.search(clause):
            continue
        for m in _engines_in(clause):
            engine = _engine_key(m)
            if _COPY_SOURCE_BEFORE.search(clause[: m.start()]) or _STREAMS_AFTER.match(
                clause[m.end() :]
            ):
                claims["source"].add(engine)
            elif engine not in claims["writer"]:
                claims["reader"].add(engine)
    return claims


def check_summary_write_claims(summary: str, ownership: dict | None) -> list[str]:
    """Contradictions between what ``summary`` says about writes and copies and
    ``ownership`` (``reality_check_writes.write_ownership``); empty when consistent
    or when the assignment records no write groups (``None``).

    An engine named as carrying writes must carry some; one named as taking every
    write must be the only writer; one named as taking none must have none; the
    source of a synced copy must carry writes; and an engine named as reading a copy
    must read a table another engine writes (a cache always holds a copy).
    """
    if ownership is None:
        return []
    writes: dict[str, int] = ownership.get("write_engines") or {}
    copy_readers = {e for row in ownership.get("tables") or [] for e in row["replica_engines"]}
    in_play = set(writes) | set(ownership.get("read_only_engines") or [])
    claims = _write_claims(summary or "")
    findings: list[str] = []

    def total(engine: str) -> int:
        return sum(writes.get(e, 0) for e in _family(engine, in_play))

    def named(engine: str) -> str:
        names = _family(engine, in_play)
        return _join([display_engine(e) for e in names]) if names else display_engine(engine)

    def where() -> str:
        if not writes:
            return "no engine carries a write"
        listed = [
            f"{display_engine(e)} ({n})"
            for e, n in sorted(writes.items(), key=lambda i: (-i[1], i[0]))
        ]
        return f"the writes sit on {_join(listed)}"

    for engine in sorted(claims["writer"] | claims["sole"]):
        if (_family(engine, in_play) or engine in CACHE_ENGINES) and not total(engine):
            findings.append(
                f"The summary describes {named(engine)} as carrying writes, but the final "
                f"assignment puts none on it: {where()}."
            )
    for engine in sorted(claims["sole"]):
        others = {e for e in writes if e not in _family(engine, in_play)}
        if total(engine) and others:
            findings.append(
                f"The summary describes {named(engine)} as taking every write, but {where()}."
            )
    for engine in sorted(claims["none"] - claims["writer"]):
        if total(engine):
            findings.append(
                f"The summary describes {named(engine)} as taking no writes, but {where()}."
            )
    for engine in sorted(claims["source"]):
        if _family(engine, in_play) and not total(engine):
            findings.append(
                f"The summary names {named(engine)} as the source of a synced copy, but the "
                f"final assignment puts no write on it: {where()}."
            )
    for engine in sorted(claims["reader"] - claims["source"]):
        real = [e for e in _family(engine, in_play) if e not in CACHE_ENGINES]
        if real and not any(e in copy_readers for e in real):
            findings.append(
                f"The summary describes {named(engine)} as reading a synced copy, but no "
                f"table it reads is written on another engine: {where()}."
            )
    return findings


def build_final_summary(
    before_distribution: dict[str, int],
    after_distribution: dict[str, int],
    consolidations: list[dict],
    eliminated: set[str] | None = None,
) -> str:
    """A short, customer-readable summary of the final records.

    Names engines by display name and states query counts only: no costs, no
    confidence figures. ``eliminated``: see :func:`final_outcome`.
    """
    kept, eliminated = final_outcome(
        before_distribution, after_distribution, consolidations, eliminated
    )
    total = sum(after_distribution.values())
    evaluated = [display_engine(e) for e in before_distribution]
    ranked = sorted(kept, key=lambda e: (-kept[e], e))
    sentences = [
        f"The initial assignment placed {_queries(total)} on {len(evaluated)} "
        f"{'engine' if len(evaluated) == 1 else 'engines'} ({_join(evaluated)})."
    ]
    if len(ranked) == 1:
        sentences.append(f"The final architecture runs all of them on {display_engine(ranked[0])}.")
    elif ranked:
        listed = [f"{display_engine(e)} ({_queries(kept[e])})" for e in ranked]
        sentences.append(f"The final architecture keeps {_join(listed)}.")
    for engine in sorted(eliminated, key=lambda e: (-before_distribution.get(e, 0), e)):
        moved = _moved_count(engine, consolidations)
        targets = _moves_from(engine, consolidations)
        if not moved or not targets:
            continue
        sentences.append(
            f"{display_engine(engine)} is consolidated away: its {_queries(moved)} "
            f"{_move(moved)} to {_join(targets)}."
        )
    for engine in ranked:
        moved = _moved_count(engine, consolidations)
        targets = _moves_from(engine, consolidations)
        if not moved or not targets:
            continue
        sentences.append(
            f"{display_engine(engine)} is reduced in scope: {moved} of its queries "
            f"{_move(moved)} to {_join(targets)}."
        )
    if not consolidations:
        sentences.append("No engine is consolidated: each engine keeps the queries it serves.")
    return " ".join(sentences)


def finalize_executive_summary(result: dict, eliminated: set[str] | None = None) -> None:
    """Make ``result["executive_summary"]`` describe the final records.

    Call once the consolidation records and ``after_distribution`` are final. Sets
    ``executive_summary_llm`` (the summary as received, for audit),
    ``executive_summary_validation_warnings`` and ``executive_summary_source``:
    ``llm`` when the summary is consistent with the records, ``deterministic_fallback``
    when it contradicts them and was replaced by :func:`build_final_summary`, None
    when there is no summary. Mutates ``result``.

    ``eliminated`` (#235): the caller's own settled answer
    (``src.shared.engine_elimination.eliminated_engines``), passed through to
    :func:`check_summary_against_records` and :func:`build_final_summary` instead
    of letting :func:`final_outcome` re-derive it from ``consolidations``. ``None``
    (the default) keeps the original re-derivation.
    """
    # Re-running over an earlier fallback checks the original LLM text again, not the
    # fallback; otherwise executive_summary is the LLM text to check (a new one too).
    if result.get("executive_summary_source") == "deterministic_fallback":
        llm_summary = result.get("executive_summary_llm")
    else:
        llm_summary = result.get("executive_summary")
    result["executive_summary_llm"] = llm_summary
    if not llm_summary:
        result["executive_summary"] = None
        result["executive_summary_source"] = None
        result["executive_summary_validation_warnings"] = []
        return
    before = result["before_distribution"]
    after = result["after_distribution"]
    consolidations = result["consolidations"]
    # #1034: dashes are replaced mechanically; any other item of the plain-prose
    # style list is a finding like a contradicted record, and the terms stay here
    # in the audit trail only.
    identifiers = collector_identifiers(result.get("collector_output"))
    summary_text = replace_dashes(llm_summary, identifiers)
    findings = check_summary_against_records(
        summary_text, before, after, consolidations, eliminated
    )
    # #1928: the summary states who carries the writes as the final assignment has it.
    findings = [
        *findings,
        *check_summary_write_claims(summary_text, result_write_ownership(result)),
    ]
    hits = sorted({f'"{h.term}"' for h in find_style_hits(summary_text, identifiers)})
    if hits:
        findings = [
            *findings,
            "The summary used wording outside the report's plain-language style: "
            + ", ".join(hits),
        ]
    # #2665: a phrase the deliverables never use about the cutover (cutover_claims, the
    # list the schema-design prose pass applies) is a finding too.
    cutover = sorted({f'"{c.label}"' for c in cutover_claims(summary_text)})
    if cutover:
        findings = [*findings, "The summary gave cutover advice: " + ", ".join(cutover)]
    result["executive_summary_validation_warnings"] = findings
    if findings:
        for finding in findings:
            say(f"[reality-check] WARNING: {finding}")
        say("[reality-check] Executive summary replaced by one built from the final records")
        result["executive_summary"] = build_final_summary(before, after, consolidations, eliminated)
        result["executive_summary_source"] = "deterministic_fallback"
    else:
        result["executive_summary"] = summary_text
        result["executive_summary_source"] = "llm"
