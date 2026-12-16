# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Engine buckets for the migration-waves sequencing rule (#225).

Single source of truth for which engines play which role in the wave
sequence (cache, key-value, search/analytics read model, document, retained
relational). Before this module existed, ``src.agents.referee.migration_waves``
(the builder), ``src.report.waves`` (the legacy on-the-fly fallback for
reports written before #225) and the retired executive deck (accents)
each kept their own hand-written copy of these sets, and nothing enforced
that the copies stayed in sync (#225). Importing
from here instead means a new engine added to the rule only has to be added
once.

The cache bucket is the shared cache-layer set from ``src.shared.cache_engines``
(#398), the same one routing, the report's role labels and the UI use. The
relational bucket is deliberately narrower than ``src.report.engine_roles.
_RELATIONAL_ENGINES`` (which also recognizes generic ``aurora`` for whole-report
role classification): the wave rule only ever sequences the six engines
synthesis can target.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from src.shared import catalog

# CACHE_ENGINES: engines that can only ever be a cache layer, never a system of
# record (#296), declared once in src.shared.cache_engines (#398).
from src.shared.cache_engines import CACHE_ENGINES as CACHE_ENGINES

# Each bucket is the routable engines with that catalog ``role`` (src/catalog/engines,
# #492): a scoped job can be routed to a preview engine, so the wave rule must know its
# role as it knows an active engine's (#1582).
# Key-value / point-lookup engine, Wave 2.
KV_ENGINES: frozenset[str] = catalog.engine_ids(status=catalog.ROUTABLE, role="key_value")
# Read-model engines: they index data synced from an owner, never own it (#303).
SEARCH_ENGINES: frozenset[str] = catalog.engine_ids(status=catalog.ROUTABLE, role="search")
# Document-shaped data, kept as an owner engine.
DOCUMENT_ENGINES: frozenset[str] = catalog.engine_ids(status=catalog.ROUTABLE, role="document")
# The source-compatible relational core, retained and carried over 1:1.
RELATIONAL_ENGINES: frozenset[str] = catalog.engine_ids(status=catalog.ROUTABLE, role="relational")

# Every engine the sequencing rule names explicitly; anything else falls into
# "any other direct migration target" (step 3 of the rule).
NAMED_ENGINES: frozenset[str] = (
    CACHE_ENGINES | KV_ENGINES | SEARCH_ENGINES | DOCUMENT_ENGINES | RELATIONAL_ENGINES
)

# Engines that never durably own a table (#317): a cache fronts hot reads only
# (``CACHE_ENGINES``) and a search/read-model engine indexes data synced from a
# real owner (``SEARCH_ENGINES``, #303). A table's ``primary_engine`` must
# always be a system-of-record owner. Single source of truth for the resolver
# (``table_assignments.derive_table_assignments``) and the wave builder's own
# ``migration_wave_tables._durable_owner``. The routable engines the catalog marks
# ``system_of_record = false``; the catalog loader rejects a cache or search engine that
# claims to own, so this is always ``CACHE_ENGINES | SEARCH_ENGINES``.
NON_OWNER_ENGINES: frozenset[str] = catalog.engine_ids(
    status=catalog.ROUTABLE, system_of_record=False
)


def primary_owner_engine(counts: Mapping[str, int], retained_engine: str | None) -> str | None:
    """The owner engine serving most of a table's queries, the table's ``primary_engine``
    (``table_assignments.derive_table_assignments``): cache and search engines skipped
    (``NON_OWNER_ENGINES``), an exact tie to ``retained_engine`` (the least migration),
    then to the engine id, so the pick never depends on dict order. None when no owner
    engine serves the table. The one rule the resolver and the report's owner lines use
    (#212)."""
    owners = {e: n for e, n in counts.items() if e and e not in NON_OWNER_ENGINES}
    if not owners:
        return None
    return min(owners, key=lambda e: (-owners[e], e != retained_engine, e))


# #2171: what a report that prints the wave plan says in place of a staged front
# ("Aurora PostgreSQL in wave 2, then DynamoDB once wave 3 moves these reads"), which its
# wave 2 rationale states.
CACHE_FRONT_REFERENCE = "the engines that own these reads, in the order the wave plan gives"


def cache_front_is_staged(
    retained_engine: str | None, final_owners: Mapping[str, int] | Iterable[str] | None
) -> bool:
    """Whether the cache fronts two stages: wave 2's retained engine, then an owner engine
    wave 3 moves some of its reads to (the data ``cache_front_description`` words)."""
    if not retained_engine:
        return False
    return any(e and e != retained_engine for e in (final_owners or []))


def cache_front_reference(
    retained_engine: str | None, final_owners: Mapping[str, int] | Iterable[str] | None
) -> str:
    """What the cache fronts, where the wave plan is printed too (#2171):
    ``CACHE_FRONT_REFERENCE`` for a staged front (``cache_front_is_staged``), else
    ``cache_front_description``."""
    if cache_front_is_staged(retained_engine, final_owners):
        return CACHE_FRONT_REFERENCE
    return cache_front_description(retained_engine, final_owners)


def cache_front_description(
    retained_engine: str | None, final_owners: Mapping[str, int] | Iterable[str] | None
) -> str:
    """What a cache overlay fronts, worded identically everywhere (#375 review).

    Wave 2 adds the cache in front of the retained relational engine (wave 1
    has already carried the schema there by the time wave 2 runs). If the
    reads it fronts later move to a different engine -- wave 3's own move,
    typically onto DynamoDB -- the cache ends up fronting that engine
    instead, with no change of its own: it still serves the same reads,
    invalidated by whichever engine currently owns the cached table.

    A review of #375 found deliverables disagreeing on which single engine
    the cache fronts: the Recommended architecture table said the final
    owner (correct once every wave has run), the roadmap's wave 2 card said
    the retained relational engine (also correct, but only partway through
    the roadmap) -- each built its own sentence independently, so a reader
    comparing the two saw a straight contradiction. This is the one place
    that sentence is built; every deliverable that names what the cache
    fronts must call this, not write its own version, so they cannot drift
    apart again.

    ``retained_engine`` is the Aurora engine wave 1 reached, or ``None`` when
    there is none (the cache then fronts "its owner engine(s)" instead of a
    named wave). ``final_owners`` is the cache overlay's own ``owners`` (the
    engine(s) actually serving the cached queries once every wave has run) --
    a ``{engine: count}`` dict, or any iterable of engine ids.
    """
    from src.shared.engine_names import display_engine

    owners = sorted({e for e in (final_owners or []) if e})
    relational = display_engine(retained_engine) if retained_engine else None
    if not relational:
        return ", ".join(display_engine(e) for e in owners) or "its owner engine"
    # Queries whose final owner already IS the retained engine need no "then"
    # clause -- only the reads that move again (a mixed final-owner set, some
    # cached reads settling on the retained engine and others moving to
    # DynamoDB, is common once wave 3 only moves some of them) are named there.
    moved_on = [e for e in owners if e != retained_engine]
    if not moved_on:
        return relational
    final_names = ", ".join(display_engine(e) for e in moved_on)
    return f"{relational} in wave 2, then {final_names} once wave 3 moves these reads"
