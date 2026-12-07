// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/**
 * Renderers only format, JavaScript side (#748, ADR-032).
 *
 * Synthesis computes every customer-facing figure once into report.json's
 * `facts`; the UI reads it (reportFacts.js) and formats it. This is the JavaScript twin of
 * tests/unit/report/test_renderers_only_format.py and follows the same rule:
 * no UI code counts, totals or does arithmetic on a figure the facts layer
 * owns.
 *
 * Why a jest test over a real parse (@babel/parser, shipped with
 * react-scripts) rather than a Python test: Python has no JavaScript parser,
 * and a regex over the source cannot follow `const risks = ra.risks.filter(..)`
 * to `risks.length` three lines later. The checker is a small per-function
 * taint check over the AST, the same shape as the Python one:
 *
 * - the owned keys are every figure field of the ReportFacts contract (read
 *   from tests/contract/schema_snapshot.json, so a new fact is owned the
 *   moment it joins the contract), plus the report.json inputs the facts are
 *   computed from (INPUT_KEYS); in the graph explorer's files (EXPLORER_UI_FILES,
 *   #308) also the explorer API's own figure fields (EXPLORER_FIGURE_KEYS);
 * - a source is a read of an owned key (`x.risks`, `x['risks']`), any field
 *   read off the facts block (`synthesis.facts.*`, a name assigned from it,
 *   `waveFacts(...)`), a call to a helper that returns a facts-owned list,
 *   any name assigned from an expression holding one, and the parameter of a
 *   callback run over one (`risks.forEach(r => ...)`);
 * - a sink is `.length` / `.size` of a source, `reduce`, `Math.max/min` over
 *   a source, arithmetic with a source operand, an assignment-arithmetic of a
 *   source, and any accumulator (`n++`, `n += 1`, `d[k] = (d[k] || 0) + 1`)
 *   inside a loop or array callback that walks a source.
 *
 * An emptiness check (`xs.length > 0`, `!xs.length`, `xs.length === 0`) shows
 * no figure and is not a sink. Counting what a list *shows* (a page count of
 * the explorer's own patterns, the "+N more" after 20 names) never touches an
 * owned key and is not flagged. A line that genuinely computes on a fact for
 * presentation only says so with `// facts: presentation (<reason>)`; a
 * pragma with no reason is itself a violation and the exemptions in use are
 * pinned in PINNED_EXEMPTIONS so a new one is reviewed.
 *
 * Allowed as presentation, narrowly: a comparison of a count with a number
 * (`rs.length > 3`, "show the first N"), a sort comparator subtracting one
 * field of its two parameters (`(a, b) => b.score - a.score`), and scaling an
 * element's `score` by 100. Anything else, a `+ 1` or `engine_count - 1` in the
 * same places included, is still flagged; read the pragma rule above before
 * reaching for it.
 *
 * Object destructuring is followed (`const { risks } = ra`,
 * `const { engine_count } = facts`, `const { facts: { views } } = synthesis`,
 * `const { length } = fact.list`).
 *
 * Known limits, deliberately not traced: `%`, aliasing through a function
 * argument (a fact list handed to `count = xs => xs.length`, or any value that
 * crosses a function boundary under another name), a fact object held under a
 * name nothing taints (`Object.keys(fact).length`).
 */

const fs = require('fs');
const path = require('path');
const { parse } = require('@babel/parser');
const t = require('@babel/types');

const REPO = path.resolve(__dirname, '../../../../..');
const UI_SRC = path.join(REPO, 'src', 'ui', 'src');
const SNAPSHOT = path.join(REPO, 'tests', 'contract', 'schema_snapshot.json');

// report.json fields the facts are computed from: reading one is fine,
// computing on it is the facts layer's job (same list as the Python guard).
const INPUT_KEYS = new Set([
  'table_count', 'table_owners', 'owned_counts_by_engine', 'table_counts_by_engine',
  'cost_breakdown', 'monthly_cost_usd', 'workload_percent', 'cache_overlay_queries',
  'cache_call_share_percent', 'tied_queries', 'risks', 'resolved_risks',
  'table_mappings', 'post_schema_reroutes', 'ranking', 'trade_offs', 'query_traces',
  // #2325: the per-table query rows the Table design shows.
  'table_queries',
]);
// Fields of the engine analysis artifact (#1312; the pattern analysis page that read them was removed in #2300). Kept apart from
// INPUT_KEYS, which the Python guard (src/report) must mirror exactly.
const ANALYSIS_INPUT_KEYS = new Set(['table_recommendations', 'patterns_detected', 'anti_patterns_detected', 'signals']);
// Facts fields whose name the UI also uses for an unrelated value (a wave's
// engine ids, a wave object, its number, a list position). Read off the facts block itself they
// are still owned.
// `count` and `step` are generic names a facts sub-record uses (facts.results_tab_counts[].count,
// the slice plan's step): owning them by name flags every local `count` or `step` in the UI.
// Their figures stay owned through their parents and helpers (resultsTabCountOf, stepGateOf).
const NOT_A_FIGURE = new Set(['engines', 'waves', 'wave', 'index', 'count', 'step']);
// Helpers that return a facts-owned list or record.
const LIST_HELPERS = new Set([
  'waveFacts', 'realityCheckDecisions', 'currentTradeOffs', 'filterRisksWithContent',
  'groupRisksBySeverity', 'splitRankingByRole', 'cacheLayerCostBreakdown', 'accessPatternTotals',
  // #1801: step 1's gate evidence (facts.step_gate).
  'stepGateOf',
  // #2363: a results tab's count (facts.results_tab_counts).
  'resultsTabCountOf',
]);
const ARRAY_WALKERS = new Set([
  'forEach', 'map', 'filter', 'some', 'every', 'find', 'findIndex', 'flatMap', 'reduce', 'sort',
]);
const ARITHMETIC = new Set(['+', '-', '*', '/']);
const COMPARISONS = new Set(['<', '<=', '>', '>=', '===', '!==', '==', '!=']);
const ASSIGN_ARITHMETIC = new Set(['+=', '-=', '*=', '/=']);
const PRAGMA = /\/\/\s*facts:\s*presentation\b(?:\s*\(([^)]*)\))?/;

// Every `// facts: presentation` exemption in use, by file and reason.
const PINNED_EXEMPTIONS = new Set([
  // #2326: the Sankey's height grows with its engine nodes; no figure is shown.
  'src/ui/src/pages/AssignmentGate.js|the chart is 120 px tall per engine node',
]);

// The files the guard covers: every non-test UI source file that renders or
// reads report.json.
// Files not listed here must not read an owned key (checked below).
const GUARDED_UI_FILES = [
  'pages/AnalysisResults.js',
  // #2326: the assignment review gate (GATE_UI_FILES below).
  'pages/AssignmentGate.js',
  'components/CostBreakdown.js',
  'components/AssumptionsTable.js',
  'components/AssumptionsPanel.js',
  'pages/JobMonitoringSummary.js',
  'utils/reportFacts.js',
  'utils/resultsTabs.js',
  'utils/riskAssessment.js',
  'utils/tcoAnalysis.js',
  'utils/cacheLayer.js',
  'utils/assignmentSummary.js',
  'utils/postSchemaReroutes.js',
  'utils/workloadFitLabels.js',
  'utils/optimizationLabels.js',
  'utils/auroraDesign.js',
  // #2325: the Table design's table of tables and its panel.
  'components/AuroraDesignTables.js',
  'components/AuroraTableDetailPanel.js',
  'utils/sectionStates.js',
  'utils/summaryFallback.js',
  'components/ChartSankey.js',
  'components/SummaryFallbackNotice.js',
  'components/QueryDecisionTrace.js',
  // #1801: step 1's gate evidence, from facts.step_gate.
  'components/StepGateEvidence.js',
  // #2323: the trade-off decisions list and one decision.
  'components/TradeOffDecisions.js',
  'components/TradeOffDecision.js',
  // #2322: one open risk.
  'components/RiskCard.js',
  // #2315: the executive summary: the decision and its five figures.
  'components/ExecutiveSummary.js',
  'components/ExecutiveSummaryStats.js',
  // #308: every experimental graph explorer file (EXPLORER_UI_FILES below).
  'pages/GraphExplorer.js',
  'components/ExploreGraphButton.js',
  'components/GraphExplorerCanvas.js',
  'components/GraphExplorerLegendCard.js',
  'components/graphExplorerPhysics.js',
  'components/GraphExplorerQueryList.js',
  'components/GraphExplorerQueryPanel.js',
  'components/GraphExplorerQuestions.js',
  'components/GraphExplorerSidePanel.js',
  'components/GraphExplorerToolbar.js',
  'components/GraphExplorerViewBar.js',
  'components/GraphExplorerWalkthroughs.js',
  'hooks/useGraphExplorerFlag.js',
  'utils/explorerLayout.js',
  'utils/graphExplorer.js',
  'utils/graphExplorerFlag.js',
  'utils/nodeIcons.js',
  'components/QueryRoutingTable.js',
  // #2446: the access patterns folded into the query table, and the source tables.
  'components/QueryDetailPanel.js',
  'components/AccessPatternDetail.js',
  'components/SourceTablesSection.js',
  'utils/accessPatterns.js',
  'components/CloseCallCallout.js',
  'components/TradeOffTopicGroups.js',
  'components/UnservableQueriesCallout.js',
  'utils/queryRouting.js',
  'utils/migrationWaves.js',
  'components/MigrationWavePlan.js',
  // #1132: the adoption paths, the waves' stages and the one-step option.
  'utils/adoptionPaths.js',
  'components/AdoptionPathPanel.js',
  'components/WaveStages.js',
  'components/RoutineMigrationSection.js',
  'components/ExecutiveSummaryStats.js',
  'components/DeliverablesPanel.js',
  'components/TableOwnersCallout.js',
  'utils/tableOwnerRows.js',
  'components/DynamoDBMergeConflictsCallout.js',
  'components/DynamoDBMergeReviewsCallout.js',
];

function figureFields(schema, out) {
  // schema: the contract snapshot's node (kind scalar/array/object/anyOf).
  if (!schema) return;
  if (schema.kind === 'anyOf') {
    schema.members.forEach(m => figureFields(m, out));
  } else if (schema.kind === 'array') {
    figureFields(schema.items, out);
  } else if (schema.kind === 'object' && schema.properties) {
    Object.entries(schema.properties).forEach(([name, f]) => {
      if (isFigure(f.schema)) out.add(name);
      figureFields(f.schema, out);
    });
  }
}

function isFigure(schema) {
  const kinds = schema.kind === 'anyOf' ? schema.members : [schema];
  return kinds.some(k => {
    if (k.kind === 'scalar') return k.type === 'integer' || k.type === 'number';
    if (k.kind === 'object') {
      if (k.additional) return k.additional.kind === 'scalar' && ['integer', 'number'].includes(k.additional.type);
      return true; // a nested record
    }
    if (k.kind === 'array') return k.items && k.items.kind === 'object';
    return false;
  });
}

function loadOwnedKeys() {
  const snap = JSON.parse(fs.readFileSync(SNAPSHOT, 'utf8'));
  const fields = snap['synthesis_output.SynthesisOutputContract'].fields;
  const out = new Set();
  figureFields(fields.facts.schema, out);
  NOT_A_FIGURE.forEach(k => out.delete(k));
  INPUT_KEYS.forEach(k => out.add(k));
  ANALYSIS_INPUT_KEYS.forEach(k => out.add(k));
  return out;
}

const OWNED_KEYS = loadOwnedKeys();

// #308: the experimental graph explorer's own figures. Its API (src/api/models/
// graph_explorer_responses.py) computes them from the context graph at read time
// (ADR-032 Decision 1, the explorer's family) or reads them from report.json; the
// explorer UI may only format them. Owned in the explorer files only: other pages
// use some of these names for their own values.
const EXPLORER_FIGURE_KEYS = new Set([
  'query_count', 'calls_per_second', 'total_bundles', 'hidden_count', 'unit_size',
  'workload_percent', 'monthly_cost_usd', 'table_count', 'group_total', 'busiest_tables',
  'confidence',
  // The Questions tab (the graph query catalog, #1789): its result's figures.
  'row_count', 'max_rows', 'max_choices',
]);
// Every explorer UI file (#308): GUARDED_UI_FILES lists them all, and the explorer's
// figure keys are owned in each.
const EXPLORER_UI_FILES = [
  'pages/GraphExplorer.js',
  'components/ExploreGraphButton.js',
  'components/GraphExplorerCanvas.js',
  'components/GraphExplorerLegendCard.js',
  'components/graphExplorerPhysics.js',
  'components/GraphExplorerQueryList.js',
  'components/GraphExplorerQueryPanel.js',
  'components/GraphExplorerQuestions.js',
  'components/GraphExplorerSidePanel.js',
  'components/GraphExplorerToolbar.js',
  'components/GraphExplorerViewBar.js',
  'components/GraphExplorerWalkthroughs.js',
  'hooks/useGraphExplorerFlag.js',
  'utils/explorerLayout.js',
  'utils/graphExplorer.js',
  'utils/graphExplorerFlag.js',
  'utils/nodeIcons.js',
];
const EXPLORER_OWNED_KEYS = new Set([...OWNED_KEYS, ...EXPLORER_FIGURE_KEYS]);

// #2326: the assignment review gate's own figures. The assignments API computes them
// (`gate_facts`, src/shared/gate_facts.py's gate_block_facts, the chat gate's source too);
// the gate may only format them. Also owned there: the inputs they are computed from, the
// reality check's distributions and the collector's tables, so the page cannot total a
// distribution or count the tables instead of reading the facts.
const GATE_FIGURE_KEYS = new Set([
  'gate_facts', 'total_after', 'total_before', 'query_total_count', 'source_table_count',
  'unservable_query_count', 'read_count', 'share_percent', 'calls_per_second',
  'call_share_percent', 'before_distribution', 'after_distribution', 'tables',
]);
const GATE_UI_FILES = ['pages/AssignmentGate.js', 'utils/assignmentSummary.js'];
const GATE_OWNED_KEYS = new Set([...OWNED_KEYS, ...GATE_FIGURE_KEYS]);

function ownedKeysFor(label) {
  if (GATE_UI_FILES.some(f => label === `src/ui/src/${f}`)) return GATE_OWNED_KEYS;
  return EXPLORER_UI_FILES.some(f => label === `src/ui/src/${f}`) ? EXPLORER_OWNED_KEYS : OWNED_KEYS;
}

// The owned keys of the file being checked (violationsIn sets it).
let activeOwnedKeys = OWNED_KEYS;

function parseSource(code) {
  return parse(code, {
    sourceType: 'unambiguous',
    plugins: ['jsx', 'optionalChaining', 'classProperties'],
    errorRecovery: false,
  });
}

function children(node) {
  const keys = t.VISITOR_KEYS[node.type] || [];
  const out = [];
  keys.forEach(k => {
    const v = node[k];
    if (Array.isArray(v)) v.forEach(c => c && out.push(c));
    else if (v) out.push(v);
  });
  return out;
}

function* walk(node) {
  const stack = [node];
  while (stack.length) {
    const n = stack.pop();
    yield n;
    stack.push(...children(n));
  }
}

// Like walk, minus lookup keys: in `x[k]` the key selects a value and is not
// the value, so a tainted key does not make the value a fact.
function* walkData(node) {
  const stack = [node];
  while (stack.length) {
    const n = stack.pop();
    yield n;
    if (t.isMemberExpression(n) || t.isOptionalMemberExpression(n)) {
      stack.push(n.object);
      if (n.computed && !t.isStringLiteral(n.property) && !t.isNumericLiteral(n.property)) continue;
    } else if (t.isFunction(n)) {
      // A function value is not its body: what it returns is only known when
      // it is called (a callback over a source is handled where it is passed).
      continue;
    } else if ((t.isCallExpression(n) || t.isOptionalCallExpression(n)) && calleeName(n) === 'useMemo'
      && n.arguments.length && t.isFunction(n.arguments[0])) {
      // useMemo(() => expr, deps): the value is what the callback returns.
      const cb = n.arguments[0];
      if (t.isBlockStatement(cb.body)) {
        for (const r of walk(cb.body)) if (t.isReturnStatement(r) && r.argument) stack.push(r.argument);
      } else {
        stack.push(cb.body);
      }
    } else {
      stack.push(...children(n));
    }
  }
}

function propName(m) {
  if (!m.computed && t.isIdentifier(m.property)) return m.property.name;
  if (m.computed && t.isStringLiteral(m.property)) return m.property.value;
  return null;
}

function calleeName(call) {
  const c = call.callee;
  if (t.isIdentifier(c)) return c.name;
  if (t.isMemberExpression(c) || t.isOptionalMemberExpression(c)) return propName(c);
  return null;
}

const STRING_CALLS = new Set([
  'String', 'join', 'toFixed', 'toLocaleString', 'toUpperCase', 'toLowerCase', 'slice',
  'substring', 'charAt', 'trim', 'replace', 't',
]);

// A string, template, join or concatenation holding one: `+` on it formats.
function stringy(n) {
  if (t.isStringLiteral(n) || t.isTemplateLiteral(n)) return true;
  if (t.isBinaryExpression(n) && n.operator === '+') return stringy(n.left) || stringy(n.right);
  if (t.isConditionalExpression(n)) return stringy(n.consequent) || stringy(n.alternate);
  if (t.isLogicalExpression(n)) return stringy(n.left) && stringy(n.right);
  if (t.isParenthesizedExpression(n)) return stringy(n.expression);
  if (t.isCallExpression(n) || t.isOptionalCallExpression(n)) {
    const name = calleeName(n) || '';
    return STRING_CALLS.has(name) || /(Html|Badge|Label|Text)$/.test(name);
  }
  return false;
}

const isMember = n => t.isMemberExpression(n) || t.isOptionalMemberExpression(n);
const isCall = n => t.isCallExpression(n) || t.isOptionalCallExpression(n);
const isFn = n => t.isFunction(n);

// The nodes of one function's own body: nested functions are their own scope
// (analyzed with the names this scope has tainted), so a loop variable called
// `a` in one callback does not make an unrelated `a` in another a fact.
function* walkOwn(root) {
  const stack = [root];
  while (stack.length) {
    const n = stack.pop();
    yield n;
    for (const c of children(n)) {
      if (!isFn(c)) stack.push(c);
    }
  }
}

class Analysis {
  constructor(code, fnNode, parent, parents) {
    this.code = code;
    this.parents = parents;
    this.fn = fnNode;
    this.facts = new Set(parent ? parent.facts : ['facts']);
    this.tainted = new Set(parent ? parent.tainted : []);
    this.callbackParams = new Map();
    if (parent && parent.callbackParams.has(fnNode)) {
      parent.callbackParams.get(fnNode).forEach(x => this.tainted.add(x));
    }
    this.nodes = [...walkOwn(fnNode)];
    this.run();
  }

  text(n) {
    return this.code.slice(n.start, n.end);
  }

  // The facts block: `x.facts`, `waveFacts(...)`, a name assigned from either,
  // or a `facts` identifier / parameter.
  isFactsBlock(n) {
    if (t.isIdentifier(n)) return this.facts.has(n.name);
    if (isMember(n)) return propName(n) === 'facts';
    if (isCall(n)) return LIST_HELPERS.has(calleeName(n)) && calleeName(n) === 'waveFacts';
    if (t.isLogicalExpression(n)) return this.isFactsBlock(n.left) || this.isFactsBlock(n.right);
    if (t.isConditionalExpression(n)) return this.isFactsBlock(n.consequent) || this.isFactsBlock(n.alternate);
    if (t.isParenthesizedExpression(n) || t.isTSNonNullExpression(n)) return this.isFactsBlock(n.expression);
    return false;
  }

  isSource(n) {
    if (t.isIdentifier(n)) return this.tainted.has(n.name);
    if (isMember(n)) {
      if (this.isFactsBlock(n.object)) return true;
      const k = propName(n);
      return k !== null && activeOwnedKeys.has(k);
    }
    if (isCall(n)) return LIST_HELPERS.has(calleeName(n));
    return false;
  }

  contains(n) {
    for (const x of walkData(n)) if (this.isSource(x)) return true;
    return false;
  }

  run() {
    const nodes = this.nodes;
    let changed = true;
    while (changed) {
      const before = this.tainted.size + this.facts.size;
      for (const n of nodes) {
        if (t.isVariableDeclarator(n) && n.init && t.isObjectPattern(n.id)) {
          this.destructure(n.id, this.isFactsBlock(n.init), this.contains(n.init));
        } else if (t.isVariableDeclarator(n) && n.init) {
          const names = bound(n.id);
          if (this.isFactsBlock(n.init)) names.forEach(x => this.facts.add(x));
          if (this.contains(n.init)) names.forEach(x => this.tainted.add(x));
        } else if (t.isAssignmentExpression(n) && n.operator === '=') {
          const names = bound(n.left);
          if (this.isFactsBlock(n.right)) names.forEach(x => this.facts.add(x));
          if (this.contains(n.right)) names.forEach(x => this.tainted.add(x));
        } else if (t.isAssignmentExpression(n) && ASSIGN_ARITHMETIC.has(n.operator)) {
          if (!stringy(n.right) && this.contains(n.right)) bound(n.left).forEach(x => this.tainted.add(x));
        } else if ((t.isForOfStatement(n) || t.isForInStatement(n)) && this.contains(n.right)) {
          bound(t.isVariableDeclaration(n.left) ? n.left.declarations[0].id : n.left).forEach(x => this.tainted.add(x));
          this.collectInto(n.body);
        } else if (isCall(n) && isMember(n.callee) && ARRAY_WALKERS.has(propName(n.callee))
          && this.contains(n.callee.object)) {
          n.arguments.filter(isFn).forEach(cb => {
            // The element is the first parameter (the second of a reduce);
            // the index and the array are positions, not data.
            const element = propName(n.callee) === 'reduce' ? cb.params[1] : cb.params[0];
            const names = element ? bound(element) : [];
            this.callbackParams.set(cb, new Set(names));
            this.collectInto(cb.body);
          });
        }
      }
      changed = this.tainted.size + this.facts.size !== before;
    }
  }

  // `const { risks } = ra`, `const { engine_count } = facts`,
  // `const { facts: { views } } = synthesis`, `const { length } = fact.list`:
  // a name bound off the facts block, off a source, or under an owned key is a
  // source; `facts` under any key is the facts block.
  destructure(pattern, inFacts, inSource) {
    for (const prop of pattern.properties) {
      if (t.isRestElement(prop)) {
        if (inFacts || inSource) bound(prop.argument).forEach(x => this.tainted.add(x));
        continue;
      }
      const key = t.isIdentifier(prop.key) && !prop.computed ? prop.key.name
        : (t.isStringLiteral(prop.key) ? prop.key.value : null);
      const value = t.isAssignmentPattern(prop.value) ? prop.value.left : prop.value;
      const owned = inFacts || inSource || (key !== null && activeOwnedKeys.has(key));
      const isFactsKey = key === 'facts';
      if (owned) bound(value).forEach(x => this.tainted.add(x));
      if (isFactsKey && t.isIdentifier(value)) this.facts.add(value.name);
      if (t.isObjectPattern(value)) this.destructure(value, inFacts || isFactsKey, owned || isFactsKey);
    }
  }

  // A list or set filled from what a loop walks is counted like the loop
  // itself (`highs.push(r)` then `highs.length`).
  collectInto(body) {
    for (const n of walk(body)) {
      if (isCall(n) && isMember(n.callee) && ['push', 'add', 'unshift'].includes(propName(n.callee))) {
        // `highs.push(r)`, `bySeverity[sev].push(r)`: the collection it fills.
        let root = n.callee.object;
        while (isMember(root)) root = root.object;
        if (t.isIdentifier(root)) this.tainted.add(root.name);
      }
    }
  }

  // True when `node` (a count, or a logical expression holding one) is only tested for being
  // empty: `!xs.length`, `if (xs.length)`, `xs.length ? a : b`, `Boolean(xs.length)`,
  // `xs.length && <List/>`, `xs.length || <Empty/>` (the right side is not a number), a
  // comparison with a number, or any of these around `ok && xs.length`. `xs.length || 0`,
  // `xs.length ?? 0` and a count used as a value yield the figure and are not checks.
  isEmptinessCheck(node) {
    const parent = this.parents.get(node);
    if (!parent) return false;
    if (t.isParenthesizedExpression(parent)) return this.isEmptinessCheck(parent);
    if (t.isUnaryExpression(parent) && parent.operator === '!') return true;
    if (t.isIfStatement(parent) && parent.test === node) return true;
    if (t.isConditionalExpression(parent) && parent.test === node) return true;
    if (t.isCallExpression(parent) && t.isIdentifier(parent.callee, { name: 'Boolean' })
      && parent.arguments[0] === node) return true;
    // A comparison with a number (`xs.length === 0`, `rs.length > 3`) shows no figure.
    if (t.isBinaryExpression(parent) && COMPARISONS.has(parent.operator)) {
      return t.isNumericLiteral(parent.left === node ? parent.right : parent.left);
    }
    if (t.isLogicalExpression(parent)) {
      if (parent.operator === '&&' && parent.left === node) return true;
      if (parent.operator === '||' && parent.left === node) {
        const r = parent.right;
        const numeric = t.isNumericLiteral(r)
          || (t.isUnaryExpression(r) && t.isNumericLiteral(r.argument));
        if (!numeric) return true;
      }
      // `ok && xs.length`, `xs.length ?? 0`, `xs.length || 0`: the value, unless the whole
      // expression is itself only a test.
      return this.isEmptinessCheck(parent);
    }
    return false;
  }

  // Arithmetic that is presentation, narrowly: a sort comparator subtracting the
  // same field of its two parameters (`(a, b) => b.score - a.score`) and scaling
  // an element's score to a percentage (`x.score * 100`).
  isPresentationArithmetic(n, parents) {
    const member = x => isMember(x) && !x.computed && t.isIdentifier(x.object);
    if (n.operator === '*') {
      const [a, b] = [n.left, n.right];
      return (member(a) && propName(a) === 'score' && t.isNumericLiteral(b, { value: 100 }))
        || (member(b) && propName(b) === 'score' && t.isNumericLiteral(a, { value: 100 }));
    }
    if (n.operator !== '-' || !member(n.left) || !member(n.right)
      || propName(n.left) !== propName(n.right)) return false;
    let fn = parents.get(n);
    while (fn && !isFn(fn)) fn = parents.get(fn);
    const call = fn && parents.get(fn);
    if (!call || !isCall(call) || !isMember(call.callee) || propName(call.callee) !== 'sort') return false;
    const params = fn.params.filter(p => t.isIdentifier(p)).map(p => p.name);
    const used = [n.left.object.name, n.right.object.name].sort();
    return params.length === 2 && used.join() === [...params].sort().join();
  }

  violations() {
    const hits = [];
    const parents = this.parents;
    const arithmetic = n => t.isBinaryExpression(n) && ARITHMETIC.has(n.operator)
      && !stringy(n.left) && !stringy(n.right);

    for (const n of this.nodes) {
      if (isMember(n) && ['length', 'size'].includes(propName(n)) && this.contains(n.object)
        && !this.isEmptinessCheck(n)) {
        hits.push(n);
      } else if (t.isVariableDeclarator(n) && t.isObjectPattern(n.id) && n.init && this.contains(n.init)
        && n.id.properties.some(p => t.isObjectProperty(p) && ['length', 'size'].includes(
          t.isIdentifier(p.key) ? p.key.name : p.key.value))) {
        hits.push(n); // `const { length } = fact.list` is `fact.list.length`
      } else if (isCall(n) && isMember(n.callee) && propName(n.callee) === 'reduce' && this.contains(n.callee.object)) {
        hits.push(n);
      } else if (isCall(n) && isMember(n.callee) && t.isIdentifier(n.callee.object, { name: 'Math' })
        && ['max', 'min'].includes(propName(n.callee)) && n.arguments.some(a => this.contains(a))) {
        hits.push(n);
      } else if (arithmetic(n) && (this.contains(n.left) || this.contains(n.right))
        && !this.isPresentationArithmetic(n, parents)) {
        hits.push(n);
      } else if (t.isAssignmentExpression(n) && ASSIGN_ARITHMETIC.has(n.operator)
        && !(n.operator === '+=' && stringy(n.right)) && this.contains(n.right)) {
        hits.push(n);
      } else if ((t.isForOfStatement(n) || t.isForInStatement(n)) && this.contains(n.right)) {
        hits.push(...this.accumulators(n.body));
      } else if (isCall(n) && isMember(n.callee) && ARRAY_WALKERS.has(propName(n.callee))
        && this.contains(n.callee.object)) {
        n.arguments.filter(isFn).forEach(cb => hits.push(...this.accumulators(cb.body)));
      }
    }
    return hits;
  }

  // Counting what the loop walks: `n++`, `n += 1`, `d[k] = (d[k] || 0) + 1`.
  accumulators(body) {
    const out = [];
    for (const n of walk(body)) {
      if (t.isUpdateExpression(n)) out.push(n);
      else if (t.isAssignmentExpression(n) && ASSIGN_ARITHMETIC.has(n.operator)
        && !stringy(n.right)) {
        out.push(n);
      } else if (t.isAssignmentExpression(n) && n.operator === '=' && t.isBinaryExpression(n.right)
        && ARITHMETIC.has(n.right.operator)) {
        const target = this.text(n.left);
        const objText = isMember(n.left) ? this.text(n.left.object) : null;
        const reads = [...walk(n.right)].some(x => isMember(x) && (this.text(x) === target
          || (objText !== null && this.text(x.object) === objText)))
          || [...walk(n.right)].some(x => t.isIdentifier(x) && x.name === target);
        if (reads) out.push(n);
      }
    }
    return out;
  }
}

// The plain names a binding target introduces (`a`, `[a, ...b]`, `{ k: a, ...b }`);
// `x.y = ...` binds nothing new.
function bound(target) {
  if (!target) return [];
  if (t.isIdentifier(target)) return [target.name];
  if (t.isAssignmentPattern(target)) return bound(target.left);
  if (t.isRestElement(target)) return bound(target.argument);
  if (t.isArrayPattern(target)) return target.elements.flatMap(bound);
  if (t.isObjectPattern(target)) {
    return target.properties.flatMap(p => (t.isRestElement(p) ? bound(p.argument) : bound(p.value)));
  }
  return [];
}

function violationsIn(code, label, owned = ownedKeysFor(label)) {
  activeOwnedKeys = owned;
  const ast = parseSource(code);
  const lines = code.split('\n');
  const found = new Map();
  const parents = new Map();
  for (const n of walk(ast.program)) children(n).forEach(c => parents.set(c, n));
  const analyze = (scope, parent) => {
    const a = new Analysis(code, scope, parent, parents);
    a.violations().forEach(hit => {
      const line = hit.loc.start.line;
      const m = PRAGMA.exec(lines[line - 1]);
      if (m && (m[1] || '').trim()) return;
      found.set(`${line}:${code.slice(hit.start, hit.end).replace(/\s+/g, ' ').slice(0, 100)}`, line);
    });
    a.nodes.flatMap(n => children(n)).filter(isFn).forEach(child => analyze(child, a));
  };
  analyze(ast.program, null);
  return [...found.entries()].sort((a, b) => a[1] - b[1]).map(([k]) => `${label}:${k}`);
}

function guardedSources() {
  return GUARDED_UI_FILES.map(f => [`src/ui/src/${f}`, `${UI_SRC}/${f}`]);
}

// ---------------------------------------------------------------------------
// Strings Python already words (#1164, ADR-032)
// ---------------------------------------------------------------------------
// The same customer-facing string built in two places drifts: the UI added a "." to
// a retired engine's reason without stripping a trailing one while Python stripped it
// (#1127). Fields below carry text that synthesis (or an agent) already wrote, so UI code
// shows them as they are. A mechanical scan, not a proof: it flags a read of one of these
// fields (or a name bound to one, or a destructured key) that is trimmed, sliced or
// replaced, or followed by more text (`reason + '.'`, `${reason}.`): the shape of #1127.
// A prefix label (`': ' + reason`), case changes, `.includes` (search) and a whole-value
// fallback (`row.reason || ''`) are not flagged.
const TEXT_FIELDS = new Set([
  'reason', 'no_saving_reason', 'description', 'description_now', 'mitigation', 'rationale',
  'explanation', 'redesign_hint', 'executive_summary', 'detail',
]);
const TRIMMING_CALLS = new Set([
  'replace', 'replaceAll', 'trim', 'trimEnd', 'trimStart', 'slice', 'substring', 'substr',
  'concat', 'padEnd', 'padStart', 'charAt',
]);

// The places the scan lets a UI file reshape a field Python words, by `file|code`, each with
// the reason. A new one is reviewed: prefer a fact written by synthesis (src/shared/report_facts.py).
const TEXT_ALLOWLIST = new Map([
  ['src/ui/src/components/ExecutiveSummaryStats.js|`${reason}.`',
    'a retired engine\'s reason, worded as src/report/formatting.py _retired_in_use_lines words it (trimmed, one closing period, nothing when empty); the UI does it in retiredReason() because report.json stores the reality check\'s sentence as written, and storing the closing form is a facts-layer change'],
  ['src/ui/src/components/ExecutiveSummaryStats.js|String(row.reason ?? \'\').trim().replace(/\\.+$/, \'\')',
    'the same retiredReason() helper: trims and strips closing periods the way the Python rows do (strip, then rstrip(".")), so the two agree on "x. " and on a blank reason'],
  ['src/ui/src/pages/AnalysisResults.js|tradeOff.description.replace(/^\\[PE note\\]\\s*/, \'\')',
    'drops the "[PE note]" tag the schema agents prepend to a note\'s description (src/tools/schema/base_schema_agent.py); the tab already splits notes from decisions on that tag. Python\'s counterpart (design_text_item, src/shared/design_text.py) strips any [tag] or "PE note:" marker and the trailing period, so the UI and the engineering report still differ on those forms; a stored kind would need a contract change, out of scope for #1164'],
  ['src/ui/src/utils/riskAssessment.js|whole.replace(/^\\[[^\\]]*\\]\\s*/, \'\').replace(/\\s+/g, \' \').trim()',
    'the risk card header title (#2322): riskTitle shortens a risk\'s description to its first sentence, at most 140 characters with an ellipsis at a word boundary, so the header reads at a glance. The full description stays in the card body, so no text is lost or reworded; Python has no counterpart because the reports print the whole description. A stored title would be a facts-layer change'],
  ['src/ui/src/utils/riskAssessment.js|text.slice(0, i)',
    'the same riskTitle() helper: the first sentence, read past any sentence end inside a design quote (#2655, see the entry above)'],
  ['src/ui/src/utils/riskAssessment.js|first.slice(0, TITLE_MAX)',
    'the same riskTitle() helper: the 140-character cut of the first sentence (see the entry above)'],
  ['src/ui/src/utils/riskAssessment.js|`${(space > 40 ? cut.slice(0, space) : cut).replace(/[\\s,;:.]+$/, \'\')}\\u2026`',
    'the same riskTitle() helper: the word-boundary cut and its closing ellipsis (see the entry above)'],
]);

// Reads that are not report text: an event's or caught error's own `reason` / `detail`
// (a promise rejection, an API error message), whatever they are named in the handler.
const NOT_REPORT_RECEIVERS = new Set(['e', 'ev', 'evt', 'event', 'err', 'error', 'rejection']);
const ERROR_CONSTRUCTORS = new Set(['Error', 'TypeError', 'RangeError']);

// Hits of the text-field scan in one source (#1164). Names are tracked per function: a name
// bound to a text field taints that function and the ones inside it, not the rest of the file.
function textFieldHits(code) {
  const ast = parseSource(code);
  const isText = n => isMember(n) && TEXT_FIELDS.has(propName(n))
    && !(t.isIdentifier(n.object) && NOT_REPORT_RECEIVERS.has(n.object.name));
  // The value of n is (a form of) a text field: the read itself, a name bound to one, either side
  // of a fallback or branch, or String(...) / a string method called on one. A list, a count or
  // a value passed to another call is not.
  const holdsText = (n, tainted) => {
    if (!n) return false;
    if (isText(n)) return true;
    if (t.isIdentifier(n)) return tainted.has(n.name);
    if (t.isLogicalExpression(n)) return holdsText(n.left, tainted) || holdsText(n.right, tainted);
    if (t.isConditionalExpression(n)) {
      return holdsText(n.consequent, tainted) || holdsText(n.alternate, tainted);
    }
    if (t.isParenthesizedExpression(n)) return holdsText(n.expression, tainted);
    if (isCall(n)) {
      if (t.isIdentifier(n.callee, { name: 'String' })) return holdsText(n.arguments[0], tainted);
      return isMember(n.callee) && TRIMMING_CALLS.has(propName(n.callee))
        && holdsText(n.callee.object, tainted);
    }
    return false;
  };
  // Source ranges the scan leaves alone: React keys and the message of an Error.
  const skipped = [];
  for (const n of walk(ast.program)) {
    if (t.isJSXAttribute(n) && t.isJSXIdentifier(n.name, { name: 'key' })) skipped.push(n);
    if ((t.isNewExpression(n) || t.isCallExpression(n)) && t.isIdentifier(n.callee)
      && ERROR_CONSTRUCTORS.has(n.callee.name)) skipped.push(n);
  }
  const hits = [];
  const visitScope = (fn, inherited) => {
    const own = [...walkOwn(fn)];
    // A parameter or destructured name shadows an inherited one.
    const tainted = new Set(inherited);
    if (isFn(fn)) {
      fn.params.forEach(p => [...walk(p)].filter(x => t.isIdentifier(x)).forEach(x => tainted.delete(x.name)));
    }
    own.filter(n => t.isVariableDeclarator(n) && t.isIdentifier(n.id)).forEach(n => tainted.delete(n.id.name));
    let size = -1;
    while (size !== tainted.size) {
      size = tainted.size;
      for (const n of own) {
        if (t.isVariableDeclarator(n) && t.isIdentifier(n.id) && holdsText(n.init, tainted)) {
          tainted.add(n.id.name);
        }
        if (t.isObjectPattern(n)) {
          n.properties.filter(p => t.isObjectProperty(p) && t.isIdentifier(p.key) && TEXT_FIELDS.has(p.key.name))
            .forEach(p => {
              const v = t.isAssignmentPattern(p.value) ? p.value.left : p.value;
              if (t.isIdentifier(v)) tainted.add(v.name);
            });
        }
      }
    }
    const text = n => holdsText(n, tainted);
    for (const n of own) {
      if (isCall(n) && isMember(n.callee) && TRIMMING_CALLS.has(propName(n.callee)) && text(n.callee.object)) {
        hits.push(n);
      } else if (isCall(n) && isMember(n.callee) && propName(n.callee) === 'join'
        && t.isArrayExpression(n.callee.object)
        && n.callee.object.elements.slice(0, -1).some(text)) {
        hits.push(n);
      } else if (t.isBinaryExpression(n) && n.operator === '+' && text(n.left)) {
        hits.push(n);
      } else if (t.isTemplateLiteral(n)
        && n.expressions.some((e, i) => text(e) && n.quasis[i + 1].value.cooked !== '')) {
        hits.push(n);
      } else if (t.isJSXElement(n) || t.isJSXFragment(n)) {
        // `{row.reason}.` : more text right after the field in JSX.
        n.children.forEach((c, i) => {
          const next = n.children[i + 1];
          if (t.isJSXExpressionContainer(c) && text(c.expression)
            && next && ((t.isJSXText(next) && next.value.trim() !== '')
              || (t.isJSXExpressionContainer(next) && t.isStringLiteral(next.expression)
                && next.expression.value.trim() !== ''))) hits.push(c);
        });
      }
    }
    own.flatMap(n => children(n)).filter(isFn).forEach(child => visitScope(child, tainted));
  };
  visitScope(ast.program, new Set());
  const inside = (h, o) => o !== h && o.start <= h.start && h.end <= o.end;
  return hits
    .filter(h => !skipped.some(o => inside(h, o) || (o.start === h.start && o.end === h.end)))
    // Keep the outermost hit: a call inside a template is reported once.
    .filter(h => !hits.some(o => inside(h, o)))
    .map(h => ({ line: h.loc.start.line, code: code.slice(h.start, h.end).replace(/\s+/g, ' ') }));
}

function nonTestUiFiles() {
  const out = [];
  const visit = dir => fs.readdirSync(dir, { withFileTypes: true }).forEach(e => {
    const p = `${dir}/${e.name}`;
    if (e.isDirectory()) {
      if (!['__tests__', 'locales', 'node_modules'].includes(e.name)) visit(p);
    } else if (/\.jsx?$/.test(e.name)) {
      out.push([`src/ui/src/${path.relative(UI_SRC, p)}`, p]);
    }
  });
  visit(UI_SRC);
  return out;
}

function textViolations(files) {
  return files.flatMap(([label, file]) => textFieldHits(fs.readFileSync(file, 'utf8'))
    .filter(h => !TEXT_ALLOWLIST.has(`${label}|${h.code}`))
    .map(h => `${label}:${h.line}: ${h.code.slice(0, 100)}`));
}

describe('renderers only format (#748, ADR-032)', () => {
  test('no UI code does arithmetic on a figure the facts layer owns', () => {
    const found = guardedSources().flatMap(([label, file]) => violationsIn(fs.readFileSync(file, 'utf8'), label));
    expect(found).toEqual([]);
  });

  test('the owned keys come from the facts contract', () => {
    [
      'open_risk_count', 'open_risks_by_severity', 'resolved_risk_count', 'engine_count',
      'migration_wave_count', 'projected_monthly_cost_usd', 'tables_migrate', 'tied_query_count',
      'post_schema_reroute_count', 'views', 'tables_only', 'table_basis', 'no_migration',
      'moving_tables', 'kept_in_sync', 'served_tables', 'reality_check_decisions',
    ].forEach(k => expect(OWNED_KEYS.has(k)).toBe(true));
    NOT_A_FIGURE.forEach(k => expect(OWNED_KEYS.has(k)).toBe(false));
  });

  // #308 review: the guard covers every explorer file and the explorer API's own figures.
  test('every graph explorer UI file is guarded with the explorer figures owned', () => {
    const explorerNamed = nonTestUiFiles()
      .map(([label]) => label.replace('src/ui/src/', ''))
      .filter(f => /graphExplorer|GraphExplorer|ExploreGraph|explorerLayout|nodeIcons/.test(f));
    expect(explorerNamed.filter(f => !EXPLORER_UI_FILES.includes(f))).toEqual([]);
    EXPLORER_UI_FILES.forEach(f => {
      expect(GUARDED_UI_FILES).toContain(f);
      expect(fs.existsSync(`${UI_SRC}/${f}`)).toBe(true);
      expect(ownedKeysFor(`src/ui/src/${f}`)).toBe(EXPLORER_OWNED_KEYS);
    });
    expect(ownedKeysFor('src/ui/src/pages/AnalysisResults.js')).toBe(OWNED_KEYS);
  });

  test('a total or arithmetic on an explorer figure is caught', () => {
    const walkthrough = `export function StepText({ step }) {
  const total = step.busiest_tables.reduce((sum, r) => sum + r.calls_per_second, 0) * 2;
  return total;
}`;
    const page = `export default function GraphExplorer({ lastLinks, below }) {
  return lastLinks.total_bundles + 1 + below.hidden_count * 2;
}`;
    const bundle = `const label = (b) => b.query_count - 1;`;
    expect(violationsIn(walkthrough, 'src/ui/src/components/GraphExplorerWalkthroughs.js').length).toBeGreaterThan(0);
    expect(violationsIn(page, 'src/ui/src/pages/GraphExplorer.js').join(' ')).toMatch('lastLinks.total_bundles + 1');
    expect(violationsIn(page, 'src/ui/src/pages/GraphExplorer.js').join(' ')).toMatch('below.hidden_count * 2');
    expect(violationsIn(bundle, 'src/ui/src/utils/graphExplorer.js').length).toBeGreaterThan(0);
    // The Questions tab (#308): its result's row count and bound are the API's.
    const questions = `export default function Q({ result }) {
  return result.max_rows - result.row_count + result.rows.length;
}`;
    expect(violationsIn(questions, 'src/ui/src/components/GraphExplorerQuestions.js').join(' ')).toMatch('result.max_rows - result.row_count');
    // Formatting one is fine.
    expect(violationsIn(`const s = (b) => t('x', { count: b.query_count });`, 'src/ui/src/utils/graphExplorer.js')).toEqual([]);
  });

  // #2326: the gate's figures come from the API's gate facts; totalling a distribution or
  // counting the collector's tables on the page is caught.
  test('every assignment gate file is guarded with the gate figures owned', () => {
    GATE_UI_FILES.forEach(f => {
      expect(GUARDED_UI_FILES).toContain(f);
      expect(ownedKeysFor(`src/ui/src/${f}`)).toBe(GATE_OWNED_KEYS);
    });
    expect(ownedKeysFor('src/ui/src/pages/AnalysisResults.js')).toBe(OWNED_KEYS);
  });

  test('a total of the distributions or a count of the tables on the gate is caught', () => {
    const gate = 'src/ui/src/pages/AssignmentGate.js';
    const total = `export function Gate({ realityCheck }) {
  return Object.values(realityCheck.after_distribution).reduce((a, b) => a + b, 0);
}`;
    const tables = `export function Gate({ collectorData }) {
  const tables = collectorData?.database_schema?.tables || [];
  return tables.length;
}`;
    const facts = `export function Gate({ gateFacts }) {
  return gateFacts.total_after - gateFacts.unservable_query_count;
}`;
    expect(violationsIn(total, gate).length).toBeGreaterThan(0);
    expect(violationsIn(tables, gate).length).toBeGreaterThan(0);
    expect(violationsIn(facts, gate).length).toBeGreaterThan(0);
    expect(violationsIn(total, 'src/ui/src/utils/assignmentSummary.js').length).toBeGreaterThan(0);
    // Formatting a fact is fine.
    expect(violationsIn(`const s = (f) => t('x', { count: f.total_after });`, gate)).toEqual([]);
  });

  test('presentation exemptions carry a reason and are pinned', () => {
    const found = new Set();
    guardedSources().forEach(([label, file]) => {
      fs.readFileSync(file, 'utf8').split('\n').forEach((line, i) => {
        const m = PRAGMA.exec(line);
        if (m) {
          const reason = (m[1] || '').trim();
          if (!reason) throw new Error(`${label}:${i + 1}: '// facts: presentation' needs a reason`);
          found.add(`${label}|${reason}`);
        }
      });
    });
    expect(found).toEqual(PINNED_EXEMPTIONS);
  });

  test('every other UI source file reads no owned figure', () => {
    // A new file that renders report.json joins GUARDED_UI_FILES with the code.
    const listed = new Set(GUARDED_UI_FILES.map(f => `${UI_SRC}/${f}`));
    const stray = [];
    const visit = dir => fs.readdirSync(dir, { withFileTypes: true }).forEach(e => {
      const p = `${dir}/${e.name}`;
      if (e.isDirectory()) {
        if (!['__tests__', 'locales', 'node_modules'].includes(e.name)) visit(p);
      } else if (/\.jsx?$/.test(e.name) && !listed.has(p)) {
        const ast = parseSource(fs.readFileSync(p, 'utf8'));
        const reads = [...walk(ast.program)].filter(n => isMember(n)
          && ['risks', 'resolved_risks', 'cost_breakdown', 'table_mappings', 'ranking', 'tied_queries',
            'table_owners', 'owned_counts_by_engine', 'facts'].includes(propName(n)));
        if (reads.length) stray.push(path.relative(UI_SRC, p));
      }
    });
    visit(UI_SRC);
    expect(stray).toEqual([]);
  });

  test('the wave-headline rule is not in any UI code: waves read facts.waves only', () => {
    // #581 came back for old reports because the HTML exports (since removed)
    // each subtracted table_owners from table_count. The inputs of that rule are
    // read nowhere on the UI side now.
    const withRule = guardedSources().filter(([, file]) => /table_owners|owned_counts_by_engine/.test(fs.readFileSync(file, 'utf8')));
    expect(withRule.map(([label]) => label)).toEqual([]);
  });

  describe('UI code does not build or trim a string Python already words (#1164)', () => {
    test('no UI file reshapes a customer-facing text field outside the allowlist', () => {
      expect(textViolations(nonTestUiFiles())).toEqual([]);
    });

    test('every allowlisted reshaping carries a reason, still exists, and occurs once', () => {
      const keys = nonTestUiFiles().flatMap(([label, file]) => textFieldHits(fs.readFileSync(file, 'utf8'))
        .map(h => `${label}|${h.code}`));
      TEXT_ALLOWLIST.forEach((reason, key) => {
        expect([key, reason.trim().length > 20]).toEqual([key, true]);
        expect([key, keys.filter(k => k === key).length]).toEqual([key, 1]);
      });
    });

    test('flags trimming, concatenating and wrapping a text field, nothing else', () => {
      const code = `
function render(row, tradeOff, t) {
  const { reason: why, mitigation } = row;
  const a = row.reason.replace(/\\.$/, '') + '.';
  const b = \`\${row.description}.\`;
  const c = row.no_saving_reason + ' (see below)';
  const d = why.trim();
  const e = mitigation.slice(0, 80);
  const text = row.rationale || '';
  const f = text + '!';
  const ok1 = row.reason;
  const ok2 = row.reason || '';
  const ok3 = row.description?.toLowerCase().includes('x');
  const ok4 = \`\${row.reason}\`;
  const ok5 = t('key', { reason: row.reason });
  const ok6 = row.engine + '.';
  const ok7 = row.title.trim();
  const ok8 = \`: \${row.reason}\`;
  const ok9 = 'Why: ' + row.reason;
  return [a, b, c, d, e, f, ok1, ok2, ok3, ok4, ok5, ok6, ok7, ok8, ok9];
}`;
      const lines = code.split('\n');
      const flagged = new Set(textFieldHits(code).map(h => h.line));
      const lineOf = text => lines.findIndex(l => l.includes(text)) + 1;
      ['const a =', 'const b =', 'const c =', 'const d =', 'const e =', 'const f =']
        .forEach(text => expect([text, flagged.has(lineOf(text))]).toEqual([text, true]));
      ['const ok1', 'const ok2', 'const ok3', 'const ok4', 'const ok5', 'const ok6', 'const ok7', 'const ok8', 'const ok9', 'const text =']
        .forEach(text => expect([text, flagged.has(lineOf(text))]).toEqual([text, false]));
    });

    test('flags JSX text after the field, a variable suffix and a join', () => {
      const code = [
        'function render(row, dot) {',
        '  const a = row.reason + dot;',
        "  const b = [row.reason, '.'].join('');",
        "  return (<div><Box>{row.reason}.</Box><Box>{row.description} (see below)</Box><Box>{row.mitigation}{'.'}</Box></div>);",
        '}',
      ].join('\n');
      expect(textFieldHits(code).map(h => h.line).sort()).toEqual([2, 3, 4, 4, 4]);
      const ok = [
        'function render(row) {',
        "  const a = ['Why', row.reason].join(': ');",
        '  return (<div><Box>{row.reason}</Box><Box>Why: {row.reason}</Box></div>);',
        '}',
      ].join('\n');
      expect(textFieldHits(ok)).toEqual([]);
    });

    test('leaves React keys, Error messages and an event\'s own reason alone', () => {
      const code = [
        'function render(rows, data, res) {',
        "  window.addEventListener('unhandledrejection', (event) => {",
        "    log(String(event.reason) + ' (unhandled)');",
        '  });',
        '  const fail = () => { throw new Error(`${data.detail} (HTTP ${res.status})`); };',
        '  return rows.map((r, i) => <li key={`${r.reason}-${i}`}>{r.title}</li>);',
        '}',
      ].join('\n');
      expect(textFieldHits(code)).toEqual([]);
      // the same shape on a report row is still caught
      expect(textFieldHits('function f(row) { return row.reason + "."; }').length).toBe(1);
    });

    test('names are tracked per function, not per file', () => {
      const code = [
        'function a(row) {',
        '  const reason = row.reason;',
        '  return reason.trim();',
        '}',
        'function b(items, reason) {',
        "  const label = reason + '-x';",
        '  return [items, label];',
        '}',
        'function c(row) {',
        '  const reason = row.reason;',
        "  return () => { const reason = 3; return reason + '-y'; };",
        '}',
      ].join('\n');
      expect(textFieldHits(code).map(h => h.line)).toEqual([3]);
    });

    test('the retired-engine reason is caught when it is not allowlisted (#1127)', () => {
      const file = 'components/ExecutiveSummaryStats.js';
      const real = fs.readFileSync(`${UI_SRC}/${file}`, 'utf8');
      const keys = textFieldHits(real).map(h => `src/ui/src/${file}|${h.code}`);
      expect(keys.length).toBeGreaterThan(0);
      keys.forEach(k => expect(TEXT_ALLOWLIST.has(k)).toBe(true));
      // Reshaping the text differently is a hit nothing allowlists.
      const from = "String(row.reason ?? '').trim()";
      expect(real).toContain(from);
      const mutated = textFieldHits(real.replace(from, `${from}.slice(0, 80)`))
        .map(h => `src/ui/src/${file}|${h.code}`);
      expect(mutated.some(k => !TEXT_ALLOWLIST.has(k))).toBe(true);
    });
  });

  describe('the guard itself', () => {
    const PROBE = `
function render(synthesis, wave) {
  const ra = synthesis.risk_assessment || {};
  const risks = (ra.risks || []).filter(r => r);
  const a = risks.length;
  const facts = synthesis.facts;
  const b = facts.engines.length;
  const wf = waveFacts(synthesis, wave);
  const c = wf.moving_tables + wf.kept_in_sync_tables;
  const d = Object.keys(facts.open_risks_by_severity).length;
  let n = 0;
  risks.forEach(r => { n++; });
  const by = {};
  risks.forEach(r => { by[r.severity] = (by[r.severity] || 0) + 1; });
  const total = (synthesis.tco_analysis.cost_breakdown || []).reduce((s, cb) => s + cb.monthly_cost_usd, 0);
  const highs = [];
  for (const r of risks) { highs.push(r); }
  const e = highs.length;
  const f = Math.max(...Object.values(facts.open_risks_by_severity));
  const label = '(' + risks.length + ')';
  const bare = risks.length; // facts: presentation
  const ok = risks.length > 0;
  const ok2 = !facts.engines.length;
  const shown = ra.names.slice(0, 20);
  const more = ra.names.length - 20;
  const read = facts.open_risk_count + ' open';
  return [a, b, c, d, n, by, total, e, f, label, bare, ok, ok2, shown, more, read];
}
`;
    test('flags every counting shape and nothing else', () => {
      const lines = PROBE.split('\n');
      const flagged = new Set(violationsIn(PROBE, 'probe').map(v => Number(v.split(':')[1])));
      const lineOf = text => lines.findIndex(l => l.includes(text)) + 1;
      const expected = new Set([
        lineOf('const a = risks.length'),
        lineOf('const b = facts.engines.length'),
        lineOf('const c = wf.moving_tables'),
        lineOf('const d = Object.keys'),
        lineOf('n++'),
        lineOf('|| 0) + 1'),
        lineOf('.reduce('),
        lineOf('const e = highs.length'),
        lineOf('const f = Math.max'),
        lineOf("const label = '(' + risks.length"),
        lineOf('const bare = risks.length'),
      ]);
      expect([...flagged].sort()).toEqual([...expected].sort());
    });

    // #2363: a tab's count is read through resultsTabCountOf, in a guarded file.
    test('arithmetic on a results tab count is flagged in resultsTabs.js', () => {
      const real = fs.readFileSync(`${UI_SRC}/utils/resultsTabs.js`, 'utf8');
      expect(violationsIn(real, 'src/ui/src/utils/resultsTabs.js')).toEqual([]);
      const mutated = real.replace('number: formatCount(n)', 'number: formatCount(n + 1)');
      expect(mutated).not.toBe(real);
      expect(violationsIn(mutated, 'src/ui/src/utils/resultsTabs.js').join(' ')).toMatch('n + 1');
    });

    // #2325: a table's query figure is the fact's: counting the rows is flagged, reading them is not.
    test('counting the per-table query rows is flagged, reading them is not', () => {
      const flagged = `
function figure(synthesis) {
  const rows = synthesis.facts.query_group_counts.table_queries;
  return rows.length;
}`;
      expect(violationsIn(flagged, 'probe').join(' ')).toMatch('rows.length');
      const read = `
function rowsOf(synthesis) {
  const rows = synthesis.facts.query_group_counts.table_queries;
  return rows.filter((r) => r.engine === 'aurora_mysql');
}`;
      expect(violationsIn(read, 'probe')).toEqual([]);
      const real = fs.readFileSync(`${UI_SRC}/utils/reportFacts.js`, 'utf8');
      expect(violationsIn(real, 'src/ui/src/utils/reportFacts.js')).toEqual([]);
    });

    const flaggedLines = (code) => new Set(violationsIn(code, 'probe').map(v => Number(v.split(':')[1])));
    const lineIn = (code, text) => code.split('\n').findIndex(l => l.includes(text)) + 1;

    test('object destructuring carries the taint (#748 round 2)', () => {
      const code = `
function render(synthesis, ra) {
  const { risks } = synthesis.risk_assessment;
  const a = risks.length;
  const { open_risk_count, engine_count } = synthesis.facts;
  const b = open_risk_count + engine_count;
  const { facts: { tables_migrate } } = synthesis;
  const c = tables_migrate + 1;
  const { length } = synthesis.risk_assessment.risks;
  const d = length;
  const { risks: openRisks = [] } = ra.risk_assessment;
  const e = openRisks.length;
  const { overall_risk_level, title } = ra;
  const ok = title.length + 1;
  return [a, b, c, d, e, overall_risk_level, ok];
}`;
      const flagged = flaggedLines(code);
      ['const a = risks.length', 'const b = open_risk_count', 'const c = tables_migrate', 'const { length } =', 'const e = openRisks.length']
        .forEach(text => expect([text, flagged.has(lineIn(code, text))]).toEqual([text, true]));
      expect(flagged.has(lineIn(code, 'const ok'))).toBe(false);
    });

    test('a comparison against a number, a sort comparator and score scaling are presentation; recomputing is not', () => {
      const allowed = `
function render(synthesis) {
  const rs = synthesis.risk_assessment.risks;
  const many = rs.length > 3;
  const few = 3 >= rs.length;
  const sorted = [...synthesis.ranking].sort((a, b) => b.score - a.score);
  const pct = synthesis.ranking.map(x => Math.round(x.score * 100));
  return [many, few, sorted, pct];
}`;
      expect(violationsIn(allowed, 'probe')).toEqual([]);
      const caught = `
function render(synthesis, facts) {
  const rs = synthesis.risk_assessment.risks;
  const a = rs.length + 1;
  const b = [...synthesis.ranking].sort((x, y) => facts.engine_count - rs.length);
  const c = synthesis.ranking.map(x => x.workload_percent * 100);
  const d = synthesis.ranking.length * 100;
  const e = [...synthesis.ranking].sort((x, y) => x.score + y.score);
  return [a, b, c, d, e];
}`;
      const flagged = flaggedLines(caught);
      ['const a =', 'const b =', 'const c =', 'const d =', 'const e ='].forEach(text =>
        expect([text, flagged.has(lineIn(caught, text))]).toEqual([text, true]));
    });

    test('an emptiness test is allowed; a count used as a value is a figure (#1319)', () => {
      const allowed = `
function render(synthesis, loaded) {
  const rs = synthesis.risk_assessment.risks;
  const a = loaded && rs.length && <List/>;
  if (loaded && rs.length) { go(); }
  const b = (loaded && rs.length) ? 1 : 2;
  const c = Boolean(loaded && rs.length);
  const d = rs.length || <Empty/>;
  const e = rs.length && <List/>;
  const f = !rs.length || rs.length === 0;
  const g = rs.length ? <List/> : null;
  if (rs.length) { go(); }
  const h = !(loaded && rs.length);
  const i = (rs.length || loaded) ? 1 : 2;
  return [a, b, c, d, e, f, g, h, i];
}`;
      expect(violationsIn(allowed, 'probe')).toEqual([]);
      const caught = `
function render(synthesis, loaded) {
  const rs = synthesis.risk_assessment.risks;
  const a = rs.length || 0;
  const b = rs.length ?? 0;
  const c = loaded && rs.length;
  const d = rs.length || -1;
  const e = { n: rs.length };
  const f = (loaded && rs.length) || 0;
  return [a, b, c, d, e, f];
}`;
      const flagged = flaggedLines(caught);
      ['const a =', 'const b =', 'const c =', 'const d =', 'const e =', 'const f ='].forEach(text =>
        expect([text, flagged.has(lineIn(caught, text))]).toEqual([text, true]));
    });

    // Each real file passes as shipped; putting back the count the facts layer
    // owns makes the guard fail, so the passing run above is not vacuous.
    test.each([
      ['src/ui/src/pages/AnalysisResults.js', 'count: severityCount }', 'count: risksAtSeverity.length }'],
      ['src/ui/src/pages/AnalysisResults.js', 'count: resolvedRiskCountOf(synthesis, resolvedRisksList)', 'count: resolvedRisksList.length'],
      ['src/ui/src/pages/AnalysisResults.js', 'const explorerTotal = patternTotals.listed;', 'const explorerTotal = totalAccessPatterns + cachePatternCount;'],
      ['src/ui/src/pages/AnalysisResults.js', 'const totalAccessPatterns = patternTotals.owned;', 'const totalAccessPatterns = patternTotals.owned + patternTotals.cacheLayer;'],
      ['src/ui/src/pages/JobMonitoringSummary.js', 'queryCount: s.query_count ?? 0,', 'queryCount: s.query_ids?.length || 0,'],
      ['src/ui/src/pages/JobMonitoringSummary.js', 'signalCount: triageFacts.signal_count ?? 0,', 'signalCount: (res.triage.signals || []).length,'],
      ['src/ui/src/utils/cacheLayer.js', 'finite(facts?.projected_monthly_cost_usd);', 'finite(facts?.projected_monthly_cost_usd) ?? items.reduce((s, cb) => s + cb.monthly_cost_usd, 0);'],
      // #2308: the design tab shows the report's table count, not one the page picks.
      ['src/ui/src/utils/sectionStates.js', 'const count = reported ?? loaded;', 'const count = Math.max(reported || 0, loaded);'],
      // #1801: the gate's table count and its findings beyond those listed are stored.
      ['src/ui/src/components/StepGateEvidence.js', '{ count: gate.table_count }', '{ count: tables.length }'],
      ['src/ui/src/components/StepGateEvidence.js', '{ count: gate.gate_findings_not_shown }', '{ count: gate.gate_findings.length - findings.length }'],
    ])('%s: %s is caught when it is a recomputation', (file, fact, recomputed) => {
      const real = fs.readFileSync(`${REPO}/${file}`, 'utf8');
      expect(violationsIn(real, file)).toEqual([]);
      expect(real).toContain(fact);
      expect(violationsIn(real.replace(fact, recomputed), file).length).toBeGreaterThan(0);
    });
  });
});
