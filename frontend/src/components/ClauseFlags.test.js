import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { ClauseFlags } from './ClauseFlags';
import { RiskBadge } from './RiskBadge';
import { RISK_LEVELS, clauseFlags, riskScore } from '../lib/riskLevels';

const flag = (over = {}) => ({
  ruleId: 'unlimited_liability',
  category: 'uncapped_liability',
  title: 'Uncapped liability',
  severity: 'critical',
  explanation: 'Removes any ceiling.',
  recommendation: 'Ask for a cap.',
  excerpt: "Supplier's liability is unlimited.",
  source: 'rule',
  ...over,
});
const contract = (flags) => ({ id: 'c1', riskAssessment: { level: 'critical', score: 90, flags } });

let container;
let root;
const render = (el) => act(() => root.render(el));
const all = (id) => [...container.querySelectorAll(`[data-testid="${id}"]`)];

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.body.appendChild(document.createElement('div'));
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe('RiskBadge', () => {
  test('each level has its own label and colours', () => {
    render(<>{RISK_LEVELS.map((l) => <RiskBadge key={l} level={l} />)}</>);
    const badges = [...container.querySelectorAll('[data-risk]')];
    expect(badges.map((b) => b.textContent)).toEqual(['Low', 'Medium', 'High', 'Critical']);
    expect(new Set(badges.map((b) => b.className)).size).toBe(4);
  });

  test.each([[null], [undefined], ['unknown'], [{ a: 1 }]])('%p shows as not assessed, never low', (level) => {
    render(<RiskBadge level={level} />);
    expect(container.textContent).toBe('Not assessed');
  });
});

describe('ClauseFlags', () => {
  test('shows severity, the triggering wording and a recommendation', () => {
    render(<ClauseFlags contract={contract([flag(), flag({ title: 'One-way indemnity', severity: 'medium', source: 'ai' })])} />);
    expect(container.textContent).toContain('2 clauses to review');
    const [first, second] = all('clause-flag').map((el) => el.textContent);
    expect(first).toContain('Critical');
    expect(first).toContain("Supplier's liability is unlimited.");
    expect(first).toContain('Ask for a cap.');
    expect(second).toContain('Found by AI');
  });

  test('says nothing was spotted only when the contract was scanned', () => {
    render(<ClauseFlags contract={contract([])} />);
    expect(all('clause-flags-empty')).toHaveLength(1);
    render(<ClauseFlags contract={{ id: 'old' }} />);
    expect(container.textContent).toBe('');
  });

  test('contract text is rendered as text, not markup', () => {
    render(<ClauseFlags contract={contract([flag({ excerpt: '<img src=x onerror=alert(1)>' })])} />);
    expect(container.querySelector('img')).toBeNull();
  });
});

test('malformed assessments are ignored', () => {
  expect(clauseFlags({ riskAssessment: { flags: [null, 'x', { title: 'No severity' }, flag()] } })).toHaveLength(1);
  expect(clauseFlags({ riskAssessment: { flags: 'x' } })).toEqual([]);
  expect(clauseFlags(null)).toEqual([]);
  expect(riskScore({ riskAssessment: { score: null } })).toBeNull();
});
