// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/**
 * The target databases the create-analysis form and the settings page offer, read from
 * the engine catalog's status (src/catalog/engines, ENGINE_STATUS in the generated
 * module, #724). An active engine is a routing target, ticked by default; a preview one
 * (#1582) is a routing candidate only when the customer's engine scope names it, so it
 * is offered unticked and labelled "Preview"; a future one is a named placeholder
 * (ADR-031 Decision 9) shown disabled as "Coming soon"; a legacy id (the generic
 * "aurora" older reports carry) is not offered at all. A new catalog engine reaches
 * every form with no edit here, whatever its status.
 */
import { CACHE_ENGINE_IDS, ENGINE_LABELS, ENGINE_STATUS } from './engineCatalog.generated';

const CATALOG_ORDER = Object.keys(ENGINE_LABELS);

const withStatus = (status) => CATALOG_ORDER.filter((id) => ENGINE_STATUS[id] === status);

// The routing targets: ticked by the defaults and by "Select all", and the engines
// "every engine ticked" (no scope) means.
export const ACTIVE_TARGET_ENGINES = withStatus('active');

// Offered, labelled "Preview", never ticked by default or by "Select all": routed only
// when the customer ticks it, which makes the request carry an explicit engine scope.
export const PREVIEW_TARGET_ENGINES = withStatus('preview');

// Every engine with a checkbox the customer can tick, in catalog order.
export const SELECTABLE_TARGET_ENGINES = CATALOG_ORDER.filter(
  (id) => ACTIVE_TARGET_ENGINES.includes(id) || PREVIEW_TARGET_ENGINES.includes(id),
);

export const COMING_SOON_TARGET_ENGINES = withStatus('future');

// The selection behind "Select all", "Deselect all" and the form defaults: every active
// engine set to `checked`, every preview engine off. So "Select all" is the default form
// again, the no-scope run, and opting into a preview engine stays a deliberate tick.
export const targetEngineSelection = (checked) => Object.fromEntries(
  SELECTABLE_TARGET_ENGINES.map((id) => [id, checked && ACTIVE_TARGET_ENGINES.includes(id)]),
);

// The new-assessment form's starting selection (#2327): every selectable engine except a
// cache-role one. A cache fronts a database's frequent reads and owns no query, so it is a
// choice to opt in to; its checkbox description says so.
export const defaultTargetSelection = () => Object.fromEntries(
  SELECTABLE_TARGET_ENGINES.map((id) => [
    id,
    // A preview engine starts unticked: it is routed only when the customer asks for
    // it (#1582), so the default form must send no scope at all.
    ACTIVE_TARGET_ENGINES.includes(id) && !CACHE_ENGINE_IDS.includes(id),
  ]),
);

// The ticked engine ids, in catalog order. Only selectable engines count, so a stale
// key (a placeholder, a legacy id) in a saved selection never reaches the request.
export const selectedTargetEngines = (selection) => SELECTABLE_TARGET_ENGINES.filter(
  (id) => selection?.[id] === true,
);

// The request's `target_databases`, the engine scope (#1328): the ticked engines, or null
// when every active engine is ticked and no preview engine is, which is no scope at all
// (every routed engine, today's and any active one the catalog adds), so the default form
// records no customer choice. Ticking a preview engine is a customer choice, so it always
// sends the list (#1582): a preview engine is a candidate only when the scope names it.
export const targetDatabasesScope = (selection) => {
  const everyActiveTicked = ACTIVE_TARGET_ENGINES.every((id) => selection?.[id] === true);
  const anyPreviewTicked = PREVIEW_TARGET_ENGINES.some((id) => selection?.[id] === true);
  return everyActiveTicked && !anyPreviewTicked ? null : selectedTargetEngines(selection);
};

// The engines the multi-select on the offline form offers for "databases the application
// runs today" (#1071): the active catalog engines, as select options. A preview engine is
// a migration target, never a database the application runs today (#1582).
export const enginesInUseOptions = () => ACTIVE_TARGET_ENGINES.map((id) => ({
  label: ENGINE_LABELS[id],
  value: id,
}));

// The request's `engines_in_use`: the chosen engine ids, in catalog order, each once.
// An id that is not an active engine never reaches the request. Empty declares nothing.
export const enginesInUseParam = (selectedOptions) => {
  const chosen = new Set((selectedOptions || []).map((option) => option?.value));
  return ACTIVE_TARGET_ENGINES.filter((id) => chosen.has(id));
};
