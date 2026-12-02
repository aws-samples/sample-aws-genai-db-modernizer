// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/**
 * #724: the target-database checkboxes come from the engine catalog's status. Active
 * engines (both Aurora engines among them) can be ticked; Neptune and Keyspaces are
 * future placeholders (ADR-031 Decision 9), not offered (#2327), and
 * "Select all" never turns them on, so the request never names them. The legacy
 * generic "aurora" id is not offered. The page and the English strings are real;
 * Cloudscape components are plain DOM stand-ins, as in CreateAnalysis.credentials.test.js.
 *
 * #1582 adds the preview status: a preview engine gets an enabled checkbox of its own,
 * unticked and labelled "Preview", and ticking it turns the form's default "no scope"
 * into an explicit `target_databases` list. The live catalog has no preview engine yet
 * (Keyspaces stays `future` until #1584), so the generated catalog module is mocked
 * below with the real tables plus one synthetic id at status `preview` -- the same
 * injection point `targetEngines.test.js` uses. Every assertion keys on the status,
 * never on an engine id, so the rule still has teeth once a real engine takes it. The
 * tests above it read the catalog through that mock as well, and see the real engines
 * unchanged.
 */
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import en from '../locales/en.json';
import ApiManager from '../classes/ApiManager';
import CreateAnalysis from '../pages/CreateAnalysis';
import { ENGINE_LABELS, ENGINE_STATUS } from '../utils/engineCatalog.generated';

const PREVIEW_ID = 'synthetic_preview';

// The factory runs while the imports above are resolved, before PREVIEW_ID exists, so the
// synthetic id and label are literals here.
jest.mock('../utils/engineCatalog.generated', () => {
  const actual = jest.requireActual('../utils/engineCatalog.generated');
  return {
    ...actual,
    ENGINE_LABELS: { ...actual.ENGINE_LABELS, synthetic_preview: 'Synthetic Preview' },
    ENGINE_STATUS: { ...actual.ENGINE_STATUS, synthetic_preview: 'preview' },
  };
});

jest.mock('react-i18next', () => {
  const strings = jest.requireActual('../locales/en.json');
  const t = (key, vars = {}) => (strings[key] ?? key).replace(/\{\{(\w+)\}\}/g, (_, name) => vars[name]);
  return { useTranslation: () => ({ t }) };
});
jest.mock('react-router-dom', () => ({ useNavigate: () => jest.fn() }));
jest.mock('../classes/ApiManager', () => ({ __esModule: true, default: jest.fn() }));
jest.mock('../components/AppHeader', () => ({ __esModule: true, default: () => null }));
// #2327: an API that is not local, so the page offers the live-database Wizard too.
jest.mock('../utils/apiRuntime', () => ({ readApiLocal: () => Promise.resolve(false) }));
jest.mock('../config/GlobalConfigurations', () => ({
  SideNavigationConfigurations: {},
  ApiConfigurations: { baseUrl: 'http://localhost:8000/api/v1/' },
}));

const mockDiv = ({ children }) => <div>{children}</div>;
jest.mock('@cloudscape-design/components/app-layout', () => ({
  __esModule: true,
  default: ({ breadcrumbs, content }) => <div>{breadcrumbs}{content}</div>,
}));
jest.mock('@cloudscape-design/components/breadcrumb-group', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/wizard', () => ({
  __esModule: true,
  default: ({ steps, onSubmit }) => (
    <div>
      {steps.map((step) => <section key={step.title}>{step.content}<p className="step-error">{step.errorText}</p></section>)}
      <button type="button" data-testid="submit" onClick={onSubmit}>submit</button>
    </div>
  ),
}));
jest.mock('@cloudscape-design/components/form', () => ({ __esModule: true, default: ({ children }) => <div>{children}</div> }));
jest.mock('@cloudscape-design/components/space-between', () => ({ __esModule: true, default: (p) => mockDiv(p) }));
jest.mock('@cloudscape-design/components/button', () => ({
  __esModule: true,
  default: ({ children, onClick }) => <button type="button" onClick={onClick}>{children}</button>,
}));
jest.mock('@cloudscape-design/components/form-field', () => ({
  __esModule: true,
  default: ({ label, description, constraintText, errorText, children }) => (
    <div data-field={label}>
      <span>{label}</span>
      <p>{description}</p>
      <p>{constraintText}</p>
      <p className="error">{errorText}</p>
      {children}
    </div>
  ),
}));
jest.mock('@cloudscape-design/components/multiselect', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/select', () => ({ __esModule: true, default: () => <select /> }));
jest.mock('@cloudscape-design/components/input', () => ({
  __esModule: true,
  default: ({ value, onChange, type, placeholder, disabled }) => (
    <input
      type={type || 'text'}
      placeholder={placeholder}
      value={value ?? ''}
      disabled={disabled}
      onChange={(e) => onChange && onChange({ detail: { value: e.target.value } })}
    />
  ),
}));
jest.mock('@cloudscape-design/components/radio-group', () => ({
  __esModule: true,
  default: ({ items, value, onChange }) => (
    <div role="radiogroup">
      {items.map((item) => (
        <label key={item.value}>
          <input
            type="radio"
            value={item.value}
            checked={value === item.value}
            onChange={() => onChange({ detail: { value: item.value } })}
          />
          {item.label}
          <span>{item.description}</span>
        </label>
      ))}
    </div>
  ),
}));
jest.mock('@cloudscape-design/components/toggle', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/slider', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/checkbox', () => ({
  __esModule: true,
  default: ({ checked, disabled, onChange, description, children }) => (
    <label data-checkbox={typeof children === 'string' ? children : ''}>
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange && onChange({ detail: { checked: e.target.checked } })}
      />
      {children}
      <span className="description">{description}</span>
    </label>
  ),
}));
jest.mock('@cloudscape-design/components/expandable-section', () => ({ __esModule: true, default: (p) => mockDiv(p) }));
jest.mock('@cloudscape-design/components/textarea', () => ({ __esModule: true, default: () => <textarea /> }));
jest.mock('@cloudscape-design/components/side-navigation', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/flashbar', () => ({
  __esModule: true,
  default: ({ items }) => (
    <div data-testid="flashbar">
      {items.map((item) => <p key={item.id}>{item.header}: {item.content}</p>)}
    </div>
  ),
}));
jest.mock('@cloudscape-design/components/tiles', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/box', () => ({ __esModule: true, default: (p) => mockDiv(p) }));
jest.mock('@cloudscape-design/components/file-upload', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/container', () => ({ __esModule: true, default: (p) => mockDiv(p) }));
jest.mock('@cloudscape-design/components/header', () => ({ __esModule: true, default: (p) => mockDiv(p) }));
jest.mock('@cloudscape-design/components/progress-bar', () => ({ __esModule: true, default: () => null }));
jest.mock('@cloudscape-design/components/status-indicator', () => ({ __esModule: true, default: (p) => mockDiv(p) }));
jest.mock('@cloudscape-design/components/alert', () => ({ __esModule: true, default: (p) => mockDiv(p) }));
jest.mock('@cloudscape-design/components/column-layout', () => ({ __esModule: true, default: (p) => mockDiv(p) }));

global.IS_REACT_ACT_ENVIRONMENT = true;

const SECRET_ARN = 'arn:aws:secretsmanager:us-east-1:123456789012:secret:app-AbCdEf'; // pragma: allowlist secret

let container;
let root;
let execute;

beforeEach(async () => {
  execute = jest.fn().mockResolvedValue({ 'create-assessment': { success: true, job_id: 'job-1' } });
  ApiManager.mockImplementation(() => ({ execute }));
  jest.spyOn(console, 'log').mockImplementation(() => {});
  jest.spyOn(console, 'error').mockImplementation(() => {});
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => { root.render(<CreateAnalysis />); });
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  jest.restoreAllMocks();
});

const targetField = () => container.querySelector(`[data-field="${en['create-analysis.target-databases.label']}"]`);
const checkbox = (label) => targetField().querySelector(`[data-checkbox="${label}"]`);
const box = (label) => checkbox(label).querySelector('input');
const button = (text) => [...container.querySelectorAll('button')].find((b) => b.textContent === text);

function type(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

function fillSource() {
  const field = (label) => container.querySelector(`[data-field="${label}"] input`);
  type(field(en['create-analysis.source.host.label']), 'db.example.internal');
  type(field(en['create-analysis.source.port.label']), '3306');
  type(field(en['create-analysis.source.database-name.label']), 'app');
  type(field(en['create-analysis.source.secret-arn.label']), SECRET_ARN);
}

async function submit() {
  await act(async () => {
    container.querySelector('[data-testid="submit"]').click();
  });
}

async function submitValidForm() {
  fillSource();
  await submit();
  return execute.mock.calls[0][0][0].params.target_databases;
}

const ids = (status) => Object.keys(ENGINE_LABELS).filter((id) => ENGINE_STATUS[id] === status);
const comingSoon = (id) => `${ENGINE_LABELS[id]} (Coming soon)`;
const preview = (id) => `${ENGINE_LABELS[id]} (Preview)`;

test('every active catalog engine is offered and enabled, both Aurora engines included', () => {
  expect(ids('active')).toEqual(expect.arrayContaining(['aurora_mysql', 'aurora_postgresql']));
  ids('active').forEach((id) => {
    expect(box(ENGINE_LABELS[id]).disabled).toBe(false);
  });
});

// #2327: a future placeholder is not offered at all, not even as a disabled box.
test('Neptune and Keyspaces are not offered, and nothing says Coming soon', () => {
  expect(ids('future').sort()).toEqual(['keyspaces', 'neptune']);
  ids('future').forEach((id) => {
    expect(checkbox(ENGINE_LABELS[id])).toBeNull();
    expect(checkbox(comingSoon(id))).toBeNull();
  });
  expect(container.textContent).not.toMatch(/coming soon/i);
});

test('Aurora is no longer described as Coming soon, and the legacy generic id is not offered', () => {
  ['aurora_mysql', 'aurora_postgresql'].forEach((id) => {
    expect(checkbox(ENGINE_LABELS[id]).textContent).not.toMatch(/coming soon/i);
  });
  expect(checkbox('Aurora')).toBeNull();
  expect(checkbox(comingSoon('aurora'))).toBeNull();
});

test('Select all ticks every active engine and never a placeholder', async () => {
  act(() => button(en['create-analysis.target-databases.deselect-all']).click());
  act(() => button(en['create-analysis.target-databases.select-all']).click());

  ids('active').forEach((id) => expect(box(ENGINE_LABELS[id]).checked).toBe(true));
  ids('future').forEach((id) => expect(checkbox(comingSoon(id))).toBeNull());
  // #1328: every engine ticked is no scope at all (null), the same run as no setting.
  expect(await submitValidForm()).toBeNull();
});

// #1328: the selection is the scope the analysis applies, sent as target_databases.
// #2327: the form starts with every engine but ElastiCache, a cache the user opts in to.
test('the default form sends every engine but ElastiCache', async () => {
  expect(box('ElastiCache').checked).toBe(false);
  expect(await submitValidForm()).toEqual(ids('active').filter((id) => id !== 'elasticache'));
});

test('ticking ElastiCache too, every engine ticked, sends no scope', async () => {
  act(() => box('ElastiCache').click());
  expect(await submitValidForm()).toBeNull();
});

test('unticking one engine sends the scope of the rest', async () => {
  act(() => box('DynamoDB').click());
  expect(await submitValidForm()).toEqual(ids('active').filter((id) => id !== 'elasticache' && id !== 'dynamodb'));
});

test('the request names only the engines the user left ticked', async () => {
  act(() => button(en['create-analysis.target-databases.deselect-all']).click());
  act(() => box('DynamoDB').click());
  act(() => box('Aurora MySQL').click());

  expect(await submitValidForm()).toEqual(['dynamodb', 'aurora_mysql']);
});

test('with every engine deselected the form refuses to submit', async () => {
  fillSource();
  act(() => button(en['create-analysis.target-databases.deselect-all']).click());
  await submit();
  expect(execute).not.toHaveBeenCalled();
  expect(targetField().querySelector('.error').textContent).toMatch(/at least one target engine/);
});

// The same behaviour with literal ids, independent of the generated catalog module.
test('a scope with both Aurora engines names them and no placeholder or legacy id', async () => {
  act(() => button(en['create-analysis.target-databases.select-all']).click());
  act(() => box('DynamoDB').click());
  const sent = await submitValidForm();
  expect(sent).toEqual(expect.arrayContaining(['aurora_mysql', 'aurora_postgresql']));
  expect(sent).not.toContain('dynamodb');
  expect(sent).not.toContain('neptune');
  expect(sent).not.toContain('keyspaces');
  expect(sent).not.toContain('aurora');
});

// #1582: a preview engine is a routing candidate only when the engine scope names it, so
// the form offers it unticked and ticking it is the customer's opt-in.
describe('a preview engine', () => {
  test('the injected catalog entry is a preview engine, neither active nor a placeholder', () => {
    expect(ids('preview')).toEqual([PREVIEW_ID]);
    expect(ids('active')).not.toContain(PREVIEW_ID);
    expect(ids('future')).not.toContain(PREVIEW_ID);
  });

  test('it is offered as an enabled, unticked checkbox labelled Preview', () => {
    ids('preview').forEach((id) => {
      expect(box(preview(id)).disabled).toBe(false);
      expect(box(preview(id)).checked).toBe(false);
      // Labelled "Preview", not the plain name and not "Coming soon".
      expect(checkbox(ENGINE_LABELS[id])).toBeNull();
      expect(checkbox(comingSoon(id))).toBeNull();
      expect(checkbox(preview(id)).textContent).toMatch(/preview/i);
    });
  });

  test('Select all ticks the active engines only, and still sends no scope', async () => {
    act(() => button(en['create-analysis.target-databases.select-all']).click());

    ids('active').forEach((id) => expect(box(ENGINE_LABELS[id]).checked).toBe(true));
    ids('preview').forEach((id) => expect(box(preview(id)).checked).toBe(false));
    expect(await submitValidForm()).toBeNull();
  });

  test('ticking it sends an explicit scope naming it, never null', async () => {
    // Start from every active engine ticked, which on its own sends no scope (the test
    // above): a preview tick is what turns that same form into an explicit scope. The
    // default form leaves the cache engine unticked (#2327), so Select all first.
    act(() => button(en['create-analysis.target-databases.select-all']).click());
    act(() => box(preview(PREVIEW_ID)).click());
    expect(box(preview(PREVIEW_ID)).checked).toBe(true);

    const sent = await submitValidForm();
    expect(sent).not.toBeNull();
    expect(sent).toEqual([...ids('active'), PREVIEW_ID]);
  });

  test('ticking it on its own sends a scope of just that engine', async () => {
    act(() => button(en['create-analysis.target-databases.deselect-all']).click());
    act(() => box(preview(PREVIEW_ID)).click());

    expect(await submitValidForm()).toEqual([PREVIEW_ID]);
  });

  test('it counts as a chosen target database, so the form submits with only it ticked', async () => {
    fillSource();
    act(() => button(en['create-analysis.target-databases.deselect-all']).click());
    act(() => box(preview(PREVIEW_ID)).click());
    await submit();
    expect(execute).toHaveBeenCalled();
    expect(targetField().querySelector('.error').textContent).toBe('');
  });
});

test('no Aurora checkbox says Coming soon', () => {
  const aurora = [...targetField().querySelectorAll('[data-checkbox]')]
    .filter((node) => /aurora/i.test(node.textContent));
  expect(aurora.length).toBeGreaterThan(0);
  aurora.forEach((node) => expect(node.textContent).not.toMatch(/coming soon/i));
});
