// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Decision node in the flow editor: one output per option plus Expired,
 * options edited in the node panel, and the edge on an option's handle
 * following that option when its id changes (or going away with it).
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { edgeKey } from '../src/pages/FlowGraphEditor/mapping';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

const FLOW_URL = /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/;
const EDGE_A = edgeKey({ source: 'pick', source_outcome: 'case:a', target: 'end_ok' });

type SavedGraph = {
  nodes: Array<{ id: string } & Record<string, unknown>>;
  edges: Array<{ source: string; source_outcome: string; target: string }>;
};

/** start -> pick (decision a/b); a -> end_ok, b -> end_fail, expired -> end_fail. */
function decisionFlow() {
  return {
    graph: {
      nodes: [
        { id: 'start_1', type: 'start', name: 'Start', position_x: 60, position_y: 200 },
        {
          id: 'pick',
          type: 'decision',
          name: 'Pick path',
          handler: 'control.decision',
          params: {},
          options: [
            { id: 'a', label: 'Option A' },
            { id: 'b', label: 'Option B' },
          ],
          position_x: 280,
          position_y: 180,
        },
        {
          id: 'end_ok',
          type: 'terminal',
          name: 'Done',
          terminal_status: 'success',
          position_x: 660,
          position_y: 120,
        },
        {
          id: 'end_fail',
          type: 'terminal',
          name: 'Failed',
          terminal_status: 'failure',
          position_x: 660,
          position_y: 360,
        },
      ],
      edges: [
        { source: 'start_1', source_outcome: 'start', target: 'pick' },
        { source: 'pick', source_outcome: 'case:a', target: 'end_ok' },
        { source: 'pick', source_outcome: 'case:b', target: 'end_fail' },
        { source: 'pick', source_outcome: 'expired', target: 'end_fail' },
      ],
    },
  };
}

type SaveCapture = { get: () => SavedGraph | null; clear: () => void };

type NodeShape = SavedGraph['nodes'][number];

/** Serves decisionFlow(), its decision node first passed through `pick` when given. */
async function mockFlowRoutes(
  page: Page,
  pick?: (node: NodeShape) => NodeShape,
): Promise<SaveCapture> {
  const base = decisionFlow();
  const flow = pick
    ? {
        graph: {
          ...base.graph,
          nodes: base.graph.nodes.map((n): NodeShape => (n.id === 'pick' ? pick(n) : n)),
        },
      }
    : base;
  await page.route('**/api/flows/*/versioning-info', (route) =>
    route.fulfill({
      status: 200,
      json: {
        committed_version: 1,
        draft_hash: null,
        committed_hash: 'abc123',
        draft_updated_at: null,
        is_dirty: false,
      },
    }),
  );
  let saved: SavedGraph | null = null;
  await page.route(FLOW_URL, (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      route.fulfill({
        status: 200,
        json: { ...mockData.flows.preChangeChecks, definition_json: flow },
      });
      return;
    }
    if (method === 'PUT') {
      const body = route.request().postDataJSON() as { graph?: SavedGraph };
      saved = body.graph ?? null;
      route.fulfill({
        status: 200,
        json: { ...mockData.flows.preChangeChecks, definition_json: { graph: body.graph } },
      });
      return;
    }
    route.fallback();
  });
  return {
    get: () => saved,
    clear: () => {
      saved = null;
    },
  };
}

async function openFlowEditor(page: Page) {
  await page.goto('/flows?view=table');
  await page.waitForSelector('text=Loading flows...', { state: 'detached' });
  const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
  await flowRow.getByRole('button', { name: 'Open menu' }).click();
  await page.getByRole('menuitem', { name: 'Edit' }).click();
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
  await expect(page.getByTestId(`${EDGE_A}-edge-path`)).toBeAttached({ timeout: 15000 });
}

function graphNode(page: Page, nodeId: string) {
  return page
    .getByRole('tabpanel', { name: 'Graph' })
    .locator(`.react-flow__node[data-id="${nodeId}"]`);
}

async function save(page: Page, saved: SaveCapture): Promise<SavedGraph> {
  saved.clear();
  const saveButton = page.getByRole('button', { name: 'Save Draft' });
  await expect(saveButton).toBeEnabled();
  await saveButton.click();
  await expect.poll(() => saved.get() !== null, { timeout: 5000 }).toBe(true);
  return saved.get()!;
}

function pickEdges(graph: SavedGraph) {
  return graph.edges
    .filter((e) => e.source === 'pick')
    .map((e) => `${e.source_outcome}->${e.target}`)
    .sort();
}

test.describe('Decision node', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('renders one handle per option plus expired', async ({ page }) => {
    await mockFlowRoutes(page);
    await openFlowEditor(page);

    const node = graphNode(page, 'pick');
    await expect(node.locator('.react-flow__handle[data-handleid="case:a"]')).toHaveCount(1);
    await expect(node.locator('.react-flow__handle[data-handleid="case:b"]')).toHaveCount(1);
    await expect(node.locator('.react-flow__handle[data-handleid="expired"]')).toHaveCount(1);
    await expect(node.getByText('Option A')).toBeVisible();
  });

  test('renaming an option id moves its edge; deleting an option drops it', async ({ page }) => {
    const saved = await mockFlowRoutes(page);
    await openFlowEditor(page);

    await graphNode(page, 'pick').dblclick({ position: { x: 30, y: 10 } });
    await expect(page.getByRole('heading', { name: 'Edit decision' })).toBeVisible();

    // A label edit re-derives an id that still follows its label.
    await page.getByLabel('Option 1 label').fill('Roll back');
    await expect(page.getByLabel('Option 1 id')).toHaveValue('roll_back');

    // A hand-set id sticks, and the edge on that handle moves with it.
    const idField = page.getByLabel('Option 2 id');
    await idField.fill('keep');
    await idField.press('Enter');
    // The moved edges are drawn from the renamed handles.
    for (const [outcome, target] of [
      ['case:roll_back', 'end_ok'],
      ['case:keep', 'end_fail'],
    ]) {
      const key = edgeKey({ source: 'pick', source_outcome: outcome, target });
      await expect(page.getByTestId(`${key}-edge-path`)).toBeAttached();
    }

    await page.getByRole('button', { name: 'Add option' }).click();
    await expect(page.getByLabel('Option 3 label')).toHaveValue('Option C');

    let graph = await save(page, saved);
    const pick = graph.nodes.find((n) => n.id === 'pick');
    expect(pick?.options).toEqual([
      { id: 'roll_back', label: 'Roll back' },
      { id: 'keep', label: 'Option B' },
      { id: 'c', label: 'Option C' },
    ]);
    expect(pickEdges(graph)).toEqual([
      'case:keep->end_fail',
      'case:roll_back->end_ok',
      'expired->end_fail',
    ]);

    // Deleting an option removes the edge wired to it.
    await page.getByRole('button', { name: 'Delete option 1' }).click();
    graph = await save(page, saved);
    expect(pickEdges(graph)).toEqual(['case:keep->end_fail', 'expired->end_fail']);
  });

  test('Jira can decide the node: its settings land in params.external', async ({ page }) => {
    const saved = await mockFlowRoutes(page);
    await openFlowEditor(page);

    await graphNode(page, 'pick').dblclick({ position: { x: 30, y: 10 } });
    await expect(page.getByRole('heading', { name: 'Edit decision' })).toBeVisible();

    const decidedBy = page.getByRole('combobox', { name: 'Decided by' });
    await expect(decidedBy).toHaveText('People in Hegemony');
    await decidedBy.click();
    await page.getByRole('option', { name: 'Jira' }).click();

    const fields = page.getByTestId('external-approval-fields');
    await fields.getByLabel(/Jira URL/).fill('https://jira.example.com');
    await fields.getByLabel(/API Token/).fill("{{ secret('vault://orgs/acme/secrets/jira') }}");
    await fields.getByLabel(/Issue Key/).fill('OPS-42');
    // Username shows only for Basic authentication, the default.
    await expect(fields.getByLabel(/Username/)).toBeVisible();
    await fields.getByLabel(/Check every/).fill('10');
    await expect(
      fields.getByText('Jira is checked no more often than every 15 seconds.'),
    ).toBeVisible();
    await fields.getByLabel(/Check every/).fill('120');
    // A list of statuses is one per line, saved as a list; a status name may
    // hold spaces.
    await fields.getByLabel(/Approve Statuses/).fill('Approved\n\nReady for Change');
    await fields.getByLabel(/Approve Statuses/).blur();
    await fields.getByLabel(/Option Statuses/).fill('Ready for Change=a\nRejected=b');
    await fields.getByLabel(/Option Statuses/).blur();
    // An invalid interval stays visible with an error and keeps the saved one.
    await fields.getByLabel(/Check every/).fill('0');
    await expect(fields.getByText(/Enter a whole number of seconds/)).toBeVisible();
    await expect(fields.getByLabel(/Check every/)).toHaveValue('0');

    let graph = await save(page, saved);
    expect(graph.nodes.find((n) => n.id === 'pick')?.params).toEqual({
      external: {
        provider: 'jira',
        config: {
          url: 'https://jira.example.com',
          api_token: "{{ secret('vault://orgs/acme/secrets/jira') }}",
          issue_key: 'OPS-42',
          approve_statuses: ['Approved', 'Ready for Change'],
          option_statuses: { 'Ready for Change': 'a', Rejected: 'b' },
        },
        poll_interval_seconds: 120,
      },
    });

    // Back to people: the external setting goes away.
    await decidedBy.click();
    await page.getByRole('option', { name: 'People in Hegemony' }).click();
    await expect(fields.getByLabel(/Issue Key/)).toHaveCount(0);
    graph = await save(page, saved);
    expect(graph.nodes.find((n) => n.id === 'pick')?.params ?? {}).toEqual({});
  });

  test('an older config.external is shown, and saved under params on edit', async ({ page }) => {
    const saved = await mockFlowRoutes(page, (pick) => ({
      ...pick,
      config: {
        keep: 'me',
        external: { provider: 'jira', config: { issue_key: 'OPS-7' } },
      },
    }));
    await openFlowEditor(page);

    await graphNode(page, 'pick').dblclick({ position: { x: 30, y: 10 } });
    const decidedBy = page.getByRole('combobox', { name: 'Decided by' });
    await expect(decidedBy).toHaveText('Jira');
    const fields = page.getByTestId('external-approval-fields');
    await expect(fields.getByLabel(/Issue Key/)).toHaveValue('OPS-7');

    // People decide now: neither params nor config may keep Jira deciding.
    // The rest of config is saved under params, the one canonical key.
    await decidedBy.click();
    await page.getByRole('option', { name: 'People in Hegemony' }).click();
    const graph = await save(page, saved);
    const pick = graph.nodes.find((n) => n.id === 'pick');
    expect(pick?.params ?? {}).toEqual({ keep: 'me' });
    expect(pick?.config ?? {}).toEqual({});
  });

  test("the provider fields' variable picker knows the flow", async ({ page }) => {
    await mockFlowRoutes(page);
    // The picker asks for the variables of this flow, drawn from the graph in
    // the editor, so earlier steps' outputs can be offered for the issue key.
    let contextBody: Record<string, unknown> | null = null;
    await page.route('**/api/variable-contexts', async (route) => {
      if (route.request().method() !== 'POST') return route.fallback();
      contextBody = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({ status: 200, json: { scopes: [] } });
    });
    await openFlowEditor(page);

    await graphNode(page, 'pick').dblclick({ position: { x: 30, y: 10 } });
    await page.getByRole('combobox', { name: 'Decided by' }).click();
    await page.getByRole('option', { name: 'Jira' }).click();
    const fields = page.getByTestId('external-approval-fields');
    await fields.getByLabel('Insert variable').first().click();

    await expect.poll(() => contextBody).not.toBeNull();
    expect(contextBody).toMatchObject({
      flow_id: mockData.flows.preChangeChecks.id,
      node_id: 'pick',
    });
    expect(contextBody!.definition_json).toBeTruthy();
  });

  test('a duplicate id is refused and the option keeps its id', async ({ page }) => {
    await mockFlowRoutes(page);
    await openFlowEditor(page);

    await graphNode(page, 'pick').dblclick({ position: { x: 30, y: 10 } });
    const idField = page.getByLabel('Option 2 id');
    await idField.fill('a');
    await idField.press('Enter');

    await expect(page.getByText('Another option already uses "a".')).toBeVisible();
    await expect(idField).toHaveValue('b');
  });
});
