// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/**
 * Risk assessment as the Python deliverables show it (#373).
 *
 * `synthesis.risk_assessment` carries `overall_risk_level`, `risks` and
 * `resolved_risks`. Severity is always one of `CRITICAL`, `HIGH`, `MEDIUM`,
 * `LOW` (`src/contracts/synthesis_output.py::Risk.severity`). A risk's
 * description carries its engine as a leading `[engine]` tag (there is no
 * separate `engine` field on an open risk) -- `splitRiskDescription` mirrors
 * `src/report/risks.py::_risk_engine_and_body` so the UI shows the same
 * engine/body split the decision and engineering reports do.
 *
 * `filterRisksWithContent` mirrors `risks.py::filtered_risks` /
 * `_risk_has_content`: a defensive guard against a risk whose description is
 * empty (or only `"unknown:"`) after its `[engine]` prefix is removed, so this
 * view's risk count can never disagree with the decision/engineering reports'
 * (#201).
 *
 * Severity styling follows the retired HTML decision report's: CRITICAL is at
 * least as severe as HIGH (both map to `error`/red), never downgraded to a
 * plain warning (#270: the deleted `ReportResults.js` page's bug, where
 * CRITICAL fell back to the same styling as a warning and had no tab of its
 * own).
 *
 * A severity outside the four known ones (`UNRATED`) is its own bucket and
 * status, matching the executive report's `UNRATED` handling -- it
 * used to fold into `LOW`, which told a reader an unrated risk was known to
 * be low severity rather than simply unrated (#270 round-1 review).
 */

/** Severities in the order every severity-based view should show them. */
export const RISK_SEVERITIES = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW'];

/** A risk whose severity is none of `RISK_SEVERITIES`, mirroring the executive report's UNRATED. */
export const UNRATED = 'UNRATED';

/**
 * The translation key of a severity's sentence-case label (#2322): "Critical", "High",
 * "Medium", "Low", and "Unrated" for anything else. The report stores upper-case ids
 * ("CRITICAL"); the screen says the label, from the locale file, so a screen reader
 * reads a word and no CSS text-transform is involved.
 */
export function riskSeverityLabelKey(severity) {
  const sev = String(severity || '').toUpperCase();
  const known = RISK_SEVERITIES.includes(sev) ? sev.toLowerCase() : 'unrated';
  return `analysis-results.risk-assessment.severity.${known}`;
}

/** The sentence-case label of a severity, through `t` (#2322). */
export function riskSeverityLabel(severity, t) {
  return t(riskSeverityLabelKey(severity));
}

const TITLE_MAX = 140;

/**
 * A one-line title for a risk (#2322): its description's first sentence (after the `[engine]` tag), cut at a word
 * boundary with an ellipsis when it runs past 140 characters. It only shortens the
 * stored text for a header; the full description stays in the risk's body.
 */
export function riskTitle(risk) {
  const whole = String(risk?.description ?? '');
  const text = whole.replace(/^\[[^\]]*\]\s*/, '').replace(/\s+/g, ' ').trim();
  // The first sentence never stops inside a design's quoted words (#2609, #2655:
  // `design_quote_text` in src/shared/design_text.py keeps an abbreviation's full stop).
  let first = text;
  let open = false;
  for (let i = 1; i < text.length; i += 1) {
    const c = text[i - 1];
    if (c === '\u201c') open = true;
    else if (c === '\u201d') open = false;
    else if (!open && '.!?'.includes(c) && text[i] === ' ') {
      first = text.slice(0, i);
      break;
    }
  }
  if (first.length <= TITLE_MAX) return first;
  const cut = first.slice(0, TITLE_MAX);
  const space = cut.lastIndexOf(' ');
  const short = `${(space > 40 ? cut.slice(0, space) : cut).replace(/[\s,;:.]+$/, '')}\u2026`;
  // A title cut inside the quote closes it.
  return short.lastIndexOf('\u201c') > short.lastIndexOf('\u201d') ? `${short}\u201d` : short;
}

/** The key a risk keeps its open or closed state under: its id, else its place in its severity (#2322). */
export function riskKey(severity, risk, index) {
  return risk && risk.risk_id ? `risk-${risk.risk_id}` : `risk-${severity}-${index}`;
}

/** `"[dynamodb] some text"` -> `{ engine: 'dynamodb', body: 'some text' }`. */
export function splitRiskDescription(description) {
  const text = String(description ?? '').trim();
  if (text.startsWith('[')) {
    const close = text.indexOf(']');
    if (close !== -1) {
      const engine = text.slice(1, close).trim() || '(general)';
      return { engine, body: text.slice(close + 1).trim() };
    }
  }
  return { engine: '(general)', body: text };
}

/** True when a risk has real text after its `[engine]` prefix is removed. */
export function riskHasContent(description) {
  let { body } = splitRiskDescription(description);
  if (body.toLowerCase().startsWith('unknown:')) {
    body = body.slice('unknown:'.length).trim();
  }
  return body.length > 0;
}

/** The one risk list this view renders and counts from -- mirrors `filtered_risks`. */
export function filterRisksWithContent(risks) {
  return (risks || []).filter((r) => r && typeof r === 'object' && riskHasContent(r.description));
}

/**
 * Cloudscape status/alert type for a severity: CRITICAL and HIGH both read as
 * `error`. An unrated severity reads as `stopped` (a neutral grey, matching
 * the deck's muted `UNRATED` accent) -- not `success`, which would read an
 * unrated risk as known to be low severity rather than simply unrated.
 */
export function riskSeverityStatus(severity) {
  const sev = String(severity || '').toUpperCase();
  if (sev === 'CRITICAL' || sev === 'HIGH') return 'error';
  if (sev === 'MEDIUM') return 'warning';
  if (sev === 'LOW') return 'success';
  return 'stopped';
}

/**
 * Groups the (already content-filtered) open risks by severity, one bucket
 * per `RISK_SEVERITIES` entry present even when empty, so a severity with no
 * open risk still gets its own (empty) tab rather than disappearing (#373
 * suggested fix). A risk with a severity outside the four known ones gets its
 * own `UNRATED` bucket -- added only when at least one such risk exists, the
 * same "only when present" rule the deck's `UNRATED` bar follows -- instead
 * of silently counting as `LOW`.
 */
export function groupRisksBySeverity(risks) {
  const groups = { CRITICAL: [], HIGH: [], MEDIUM: [], LOW: [] };
  (risks || []).forEach((r) => {
    const sev = String(r?.severity || '').toUpperCase();
    if (groups[sev]) {
      groups[sev].push(r);
    } else {
      (groups[UNRATED] || (groups[UNRATED] = [])).push(r);
    }
  });
  return groups;
}

/** True when `mitigation` repeats text already in `description` (mirrors `_repeats`). */
export function mitigationRepeatsDescription(mitigation, description) {
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const m = norm(mitigation);
  const d = norm(description);
  return Boolean(m) && d.includes(m);
}

/**
 * The earlier risk whose mitigation `risk` shares word for word, or null (#1510): the
 * results payload's `mitigation_refs` (src/report/risks.py `shared_mitigation_refs`),
 * the one computation the engineering and executive reports read too, so all three
 * say "as for" the same risk. This only looks it up.
 */
export function sharedMitigationRef(refs, risk) {
  if (!refs || typeof refs !== 'object' || !risk || !risk.risk_id) return null;
  const ref = refs[risk.risk_id];
  return typeof ref === 'string' && ref ? ref : null;
}
