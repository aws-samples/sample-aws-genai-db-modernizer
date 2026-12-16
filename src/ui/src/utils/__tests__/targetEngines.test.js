// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/**
 * #724: the target databases a form offers come from the engine catalog's status, so a
 * placeholder engine (ADR-031 Decision 9) can never be ticked and a new active engine
 * appears with no edit to the forms. #1582 adds the third routable status: a preview
 * engine is offered unticked, "Select all" leaves it off, and ticking it is what turns
 * the default "no scope" (null) into an explicit engine scope.
 */
import fs from 'fs';
import path from 'path';
import en from '../../locales/en.json';
import { ENGINE_LABELS, ENGINE_STATUS } from '../engineCatalog.generated';
import {
  ACTIVE_TARGET_ENGINES,
  COMING_SOON_TARGET_ENGINES,
  PREVIEW_TARGET_ENGINES,
  SELECTABLE_TARGET_ENGINES,
  enginesInUseOptions,
  selectedTargetEngines,
  targetDatabasesScope,
  targetEngineSelection,
  defaultTargetSelection,
} from '../targetEngines';

const catalogIds = (status) => Object.keys(ENGINE_LABELS).filter((id) => ENGINE_STATUS[id] === status);

test('the active engines are exactly the active catalog engines, in catalog order', () => {
  expect(ACTIVE_TARGET_ENGINES).toEqual(catalogIds('active'));
  expect(ACTIVE_TARGET_ENGINES).toEqual(
    expect.arrayContaining(['dynamodb', 'documentdb', 'opensearch', 'elasticache', 'aurora_mysql', 'aurora_postgresql']),
  );
});

test('the tickable engines are the active and the preview ones, in catalog order', () => {
  expect(SELECTABLE_TARGET_ENGINES).toEqual(
    Object.keys(ENGINE_LABELS).filter((id) => ['active', 'preview'].includes(ENGINE_STATUS[id])),
  );
  expect(PREVIEW_TARGET_ENGINES).toEqual(catalogIds('preview'));
  // The three offered-or-not groups never overlap, whatever the catalog says.
  PREVIEW_TARGET_ENGINES.forEach((id) => {
    expect(ACTIVE_TARGET_ENGINES).not.toContain(id);
    expect(COMING_SOON_TARGET_ENGINES).not.toContain(id);
    expect(SELECTABLE_TARGET_ENGINES).toContain(id);
  });
});

test('placeholders are coming soon, and the legacy generic aurora id is offered nowhere', () => {
  expect(COMING_SOON_TARGET_ENGINES.sort()).toEqual(['keyspaces', 'neptune']);
  expect(SELECTABLE_TARGET_ENGINES).not.toContain('aurora');
  expect(COMING_SOON_TARGET_ENGINES).not.toContain('aurora');
  COMING_SOON_TARGET_ENGINES.forEach((id) => expect(SELECTABLE_TARGET_ENGINES).not.toContain(id));
});

test('select all turns on every active engine and no placeholder or preview engine', () => {
  const all = targetEngineSelection(true);
  expect(Object.keys(all)).toEqual(SELECTABLE_TARGET_ENGINES);
  ACTIVE_TARGET_ENGINES.forEach((id) => expect(all[id]).toBe(true));
  PREVIEW_TARGET_ENGINES.forEach((id) => expect(all[id]).toBe(false));
  expect(all.neptune).toBeUndefined();
  expect(all.keyspaces).toBeUndefined();
  expect(Object.values(targetEngineSelection(false)).some(Boolean)).toBe(false);
});

// #2327: the forms start with every engine but the cache, which the user opts in to.
test('the default selection is every selectable engine except ElastiCache', () => {
  const start = defaultTargetSelection();
  expect(Object.keys(start)).toEqual(SELECTABLE_TARGET_ENGINES);
  expect(start.elasticache).toBe(false);
  expect(selectedTargetEngines(start)).toEqual(SELECTABLE_TARGET_ENGINES.filter((id) => id !== 'elasticache'));
  expect(en['create-analysis.target-databases.elasticache-description']).toMatch(/off by default/);
});

test('a stale saved key (placeholder or legacy id) never reaches the request', () => {
  const stale = { dynamodb: true, neptune: true, keyspaces: true, aurora: true, aurora_mysql: false };
  expect(selectedTargetEngines(stale)).toEqual(['dynamodb']);
  expect(selectedTargetEngines({})).toEqual([]);
  expect(selectedTargetEngines(undefined)).toEqual([]);
});

// The Settings page and its settings.* keys were removed in #437.
test.each([
  'create-analysis.target-databases',
])('every offered engine has a %s description', (prefix) => {
  SELECTABLE_TARGET_ENGINES.forEach((id) => {
    const text = en[`${prefix}.${id}-description`];
    expect(text).toEqual(expect.any(String));
    expect(text).not.toMatch(/coming soon/i);
  });
  // #2327: a future placeholder is not offered, so it has no description and no label.
  COMING_SOON_TARGET_ENGINES.forEach((id) => {
    expect(en[`${prefix}.${id}-description`]).toBeUndefined();
  });
  expect(en['create-analysis.target-databases.coming-soon']).toBeUndefined();
});

const PAGE_SOURCES = {
  'CreateAnalysis.js': fs.readFileSync(path.resolve(__dirname, '../../pages/CreateAnalysis.js'), 'utf8'),
};

test.each(Object.keys(PAGE_SOURCES))('%s keeps no hand-written target-engine list', (page) => {
  const source = PAGE_SOURCES[page];
  expect(source).toMatch(/<TargetEngineCheckboxes/);
  expect(source).not.toMatch(/\bneptune\s*:/);
  expect(source).not.toMatch(/\bkeyspaces\s*:/);
  expect(source).not.toMatch(/\baurora\s*:/);
});

// #1328: the request's target_databases is the engine scope the analysis applies.
describe('targetDatabasesScope', () => {
  test('every engine ticked is no scope (null): every engine, as with no setting', () => {
    expect(targetDatabasesScope(targetEngineSelection(true))).toBeNull();
    // A stale placeholder key does not turn "every engine" into a scope.
    expect(targetDatabasesScope({ ...targetEngineSelection(true), neptune: true, aurora: true })).toBeNull();
  });

  test('a subset is the scope, in catalog order', () => {
    const selection = { ...targetEngineSelection(false), aurora_postgresql: true, dynamodb: true };
    expect(targetDatabasesScope(selection)).toEqual(
      SELECTABLE_TARGET_ENGINES.filter((id) => id === 'dynamodb' || id === 'aurora_postgresql'),
    );
  });

  test('one engine short of all is still a scope', () => {
    const selection = { ...targetEngineSelection(true), elasticache: false };
    expect(targetDatabasesScope(selection)).toEqual(SELECTABLE_TARGET_ENGINES.filter((id) => id !== 'elasticache'));
  });

  test('nothing ticked is an empty list, which the forms refuse before sending', () => {
    expect(targetDatabasesScope(targetEngineSelection(false))).toEqual([]);
  });
});

// #1582: the preview rule. The live catalog has no preview engine yet (Keyspaces stays
// `future` until #1584), so these tests inject a synthetic one where the module reads the
// catalog: the generated module is mocked (the real tables plus one id at status
// `preview`) and `targetEngines` is required again in isolation, so its module-level lists
// are rebuilt from it. Nothing keys on an engine id, so the rule still has teeth once a
// real engine takes the status.
const PREVIEW_ID = 'synthetic_preview';

const withPreviewEngine = (assertions) => {
  jest.resetModules();
  jest.doMock('../engineCatalog.generated', () => {
    const actual = jest.requireActual('../engineCatalog.generated');
    return {
      ...actual,
      ENGINE_LABELS: { ...actual.ENGINE_LABELS, [PREVIEW_ID]: 'Synthetic Preview' },
      ENGINE_STATUS: { ...actual.ENGINE_STATUS, [PREVIEW_ID]: 'preview' },
    };
  });
  try {
    // eslint-disable-next-line global-require
    assertions(require('../targetEngines'));
  } finally {
    jest.dontMock('../engineCatalog.generated');
    jest.resetModules();
  }
};

describe('a preview engine, from a synthetic catalog entry', () => {
  test('the catalog drives the groups: it is tickable, not active, not coming soon', () => {
    withPreviewEngine((mod) => {
      expect(mod.PREVIEW_TARGET_ENGINES).toEqual([PREVIEW_ID]);
      expect(mod.SELECTABLE_TARGET_ENGINES).toEqual([...mod.ACTIVE_TARGET_ENGINES, PREVIEW_ID]);
      expect(mod.ACTIVE_TARGET_ENGINES).not.toContain(PREVIEW_ID);
      expect(mod.COMING_SOON_TARGET_ENGINES).not.toContain(PREVIEW_ID);
    });
  });

  test('it is offered unticked, and Select all ticks the active engines only', () => {
    withPreviewEngine((mod) => {
      const all = mod.targetEngineSelection(true);
      // Offered: it has a checkbox of its own. Unticked: Select all and the form
      // defaults leave it off.
      expect(Object.keys(all)).toContain(PREVIEW_ID);
      expect(all[PREVIEW_ID]).toBe(false);
      mod.ACTIVE_TARGET_ENGINES.forEach((id) => expect(all[id]).toBe(true));
      expect(mod.selectedTargetEngines(all)).toEqual(mod.ACTIVE_TARGET_ENGINES);
    });
  });

  test('every active engine ticked and no preview one is the no-scope case (null)', () => {
    withPreviewEngine((mod) => {
      expect(mod.targetDatabasesScope(mod.targetEngineSelection(true))).toBeNull();
      // A stale placeholder or legacy key does not make it a scope either.
      expect(mod.targetDatabasesScope({
        ...mod.targetEngineSelection(true), neptune: true, aurora: true,
      })).toBeNull();
    });
  });

  test('ticking the preview engine sends an explicit scope naming it, never null', () => {
    withPreviewEngine((mod) => {
      const everything = { ...mod.targetEngineSelection(true), [PREVIEW_ID]: true };
      expect(mod.targetDatabasesScope(everything)).toEqual(
        [...mod.ACTIVE_TARGET_ENGINES, PREVIEW_ID],
      );
      // On its own, or with some active engines: still the ticked list, in catalog order.
      const alone = { ...mod.targetEngineSelection(false), [PREVIEW_ID]: true };
      expect(mod.targetDatabasesScope(alone)).toEqual([PREVIEW_ID]);
      const withOne = { ...alone, dynamodb: true };
      expect(mod.targetDatabasesScope(withOne)).toEqual(['dynamodb', PREVIEW_ID]);
    });
  });

  test('"databases the application runs today" never offers a preview engine', () => {
    withPreviewEngine((mod) => {
      expect(mod.enginesInUseOptions().map((o) => o.value)).toEqual(mod.ACTIVE_TARGET_ENGINES);
      expect(mod.enginesInUseParam([{ value: PREVIEW_ID }])).toEqual([]);
    });
  });
});

test('engines in use offers the active engines, as select options', () => {
  expect(enginesInUseOptions().map((o) => o.value)).toEqual(ACTIVE_TARGET_ENGINES);
});
