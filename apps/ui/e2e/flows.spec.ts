// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { getGraphEditorRegion, openStepSection } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { createFlow, mockData } from './mocks/factories';
import type { CapabilityItem } from '../src/api/contract';

type SavedFlowGraphNode = {
  id: string;
  name?: string;
  type?: string;
  handler?: string;
  params?: Record<string, unknown>;
} & Record<string, unknown>;

type SavedFlowGraphEdge = {
  source: string;
  target: string;
  source_outcome?: string;
} & Record<string, unknown>;

type SavedFlowGraph = {
  nodes?: SavedFlowGraphNode[];
  edges?: SavedFlowGraphEdge[];
};

type SavedFlowCreateRequest = {
  name?: string;
  description?: string;
  graph?: SavedFlowGraph;
};

/**
 * Open the flow list in its table view.
 *
 * The library is the page's default, so the table is now an explicit `?view=`
 * - which is what these tests want: they are about the table's rows and the
 * editor reached from them, not about browsing. The library has its own
 * helper below.
 */
async function openFlowsPage(page: Page) {
  await page.goto('/flows?view=table');
  await page.waitForURL('**/flows?view=table');
  await page.waitForSelector('text=Loading flows...', { state: 'detached' });
  await expect(page.getByRole('heading', { name: 'Flows', exact: true })).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByRole('table')).toBeVisible({ timeout: 15000 });
}

/** Open the flow list in its default (library) view and wait for the cards. */
async function openFlowsLibrary(page: Page) {
  await page.goto('/flows');
  await page.waitForURL('**/flows');
  await page.waitForSelector('text=Loading flows...', { state: 'detached' });
  await expect(page.getByRole('heading', { name: 'Flows', exact: true })).toBeVisible({
    timeout: 15000,
  });
}

/**
 * A flow exists before anything else in the editor can be touched, so every
 * "new flow" journey starts by confirming the name in the header. Returns the
 * name it was created with (the pre-filled suggestion when none is given).
 */
async function createFlowFromHeader(page: Page, name?: string): Promise<string> {
  await page.getByRole('button', { name: '+ New Flow' }).click();
  await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });

  const nameField = page.getByRole('textbox', { name: 'Flow name' });
  await expect(nameField).toBeVisible({ timeout: 15000 });
  if (name !== undefined) {
    await nameField.fill(name);
  }
  const created = await nameField.inputValue();

  // The header's confirm icon and the gate's button are the same action.
  await page.getByRole('button', { name: 'Create flow' }).first().click();
  await expect(page).toHaveURL(/\/flows\/[^/]+\/edit$/, { timeout: 15000 });
  await expect(page.getByRole('tab', { name: 'Graph' })).toBeVisible({ timeout: 15000 });
  return created;
}

/** Rename an open flow from the header - the only place the name is edited. */
async function renameFlowFromHeader(page: Page, name: string): Promise<void> {
  await page.getByRole('button', { name: 'Edit flow name' }).click();
  await page.getByRole('textbox', { name: 'Flow name' }).fill(name);
  await page.getByRole('button', { name: 'Save name' }).click();
}

async function openStepEditor(page: Page, nodeName: string) {
  const node = page.getByRole('application').getByText(nodeName).first();
  await expect(node).toBeVisible({ timeout: 15000 });
  const editButton = page.getByRole('button', { name: 'Edit node' });
  // A freshly added node can receive the click before React Flow has wired up
  // selection, so the toolbar never appears. Retry the select-click until the
  // toolbar's Edit button shows, instead of clicking once and hoping.
  await expect(async () => {
    await node.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
}

async function openNodeEditorByDoubleClick(
  page: Page,
  nodeName: string,
  headingName: RegExp,
  occurrence: 'first' | 'last' = 'first',
) {
  // Normalize the canvas before interacting: an open editor panel steals
  // clicks on nodes beneath it, and adding a node recenters the viewport so
  // the target node may sit off-screen (force-clicks would land on empty
  // chrome). Close the panel and fit the view first.
  const closeEditor = page.getByRole('button', { name: 'Close node editor' }).first();
  if (await closeEditor.isVisible()) {
    await closeEditor.click();
  }
  const fitView = getGraphEditorRegion(page).getByRole('button', { name: 'Fit View' }).first();
  if (await fitView.isVisible()) {
    await fitView.click();
  }

  const graph = page.getByRole('application');
  const textCandidates = graph.getByText(nodeName);
  const titledCandidates = graph.getByTitle(new RegExp(nodeName, 'i'));
  let node = occurrence === 'last' ? textCandidates.last() : textCandidates.first();

  try {
    await expect(node).toBeVisible({ timeout: 2000 });
  } catch {
    node = occurrence === 'last' ? titledCandidates.last() : titledCandidates.first();
    await expect(node).toBeVisible({ timeout: 15000 });
  }

  await node.dblclick({ force: true });

  const heading = page.getByRole('heading', { name: headingName });
  try {
    await expect(heading).toBeVisible({ timeout: 1500 });
  } catch {
    await node.click({ force: true });
    await page.getByRole('button', { name: 'Edit node' }).click();
    await expect(heading).toBeVisible({ timeout: 5000 });
  }
}

async function mockFlowEditorRoutes(page: Page) {
  await page.route('**/api/flows/*/versioning-info', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        committed_version: 1,
        draft_hash: null,
        committed_hash: 'abc123',
        draft_updated_at: null,
        is_dirty: false,
      }),
    }),
  );
  await page.route(
    /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
    (route) => {
      if (route.request().method() !== 'GET') {
        route.fallback();
        return;
      }
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          ...mockData.flows.preChangeChecks,
          definition_json: {
            graph: {
              nodes: [
                { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 200 },
                {
                  id: 'check-ssh',
                  type: 'step',
                  name: 'Check SSH',
                  tags: { phase: 'PREPARE', kind: 'CHECK' },
                  handler: 'probe.connectivity',
                  params: {},
                  position_x: 100,
                  position_y: 300,
                },
                {
                  id: 'terminal_success',
                  type: 'terminal',
                  name: 'End',
                  position_x: 100,
                  position_y: 400,
                },
              ],
              edges: [
                { id: 'e1', source: 'start_1', target: 'check-ssh', source_outcome: 'start' },
                {
                  id: 'e2',
                  source: 'check-ssh',
                  target: 'terminal_success',
                  source_outcome: 'success',
                },
              ],
            },
          },
        }),
      });
    },
  );
}

async function openFlowEditor(page: Page) {
  await openFlowsPage(page);
  await mockFlowEditorRoutes(page);
  const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
  await flowRow.getByRole('button', { name: 'Open menu' }).click();
  await page.getByRole('menuitem', { name: 'Edit' }).click();
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
}

test.describe('Flows Page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('displays flows list with name and description', async ({ page }) => {
    await openFlowsPage(page);
    await expect(page.getByText('Pre-Change Checks')).toBeVisible();
    await expect(page.getByText('Post-Change Verification')).toBeVisible();
  });

  test('shows flow descriptions', async ({ page }) => {
    await openFlowsPage(page);

    // Flow descriptions should be visible
    await expect(page.getByText('Collect baseline evidence before changes')).toBeVisible();
    await expect(page.getByText('Verify changes were successful')).toBeVisible();
  });

  test('shows flow rows in table', async ({ page }) => {
    await openFlowsPage(page);

    // Should have table rows with flows
    const flowRows = page.locator('table tbody tr');
    await expect(flowRows).toHaveCount(2);
  });

  test('table shows timestamps and folds the version into the name', async ({ page }) => {
    await openFlowsPage(page);

    await expect(page.getByRole('columnheader', { name: 'Created' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Updated' })).toBeVisible();
    // Version and step count no longer get their own columns.
    await expect(page.getByRole('columnheader', { name: 'Version' })).toHaveCount(0);
    await expect(page.getByRole('columnheader', { name: 'Steps' })).toHaveCount(0);

    // The committed version reads as a suffix on the flow name instead.
    const firstRow = page.locator('table tbody tr').first();
    await expect(firstRow).toContainText('Pre-Change Checks');
    await expect(firstRow).toContainText('(v1)');
  });

  test('can sort the flow list by the created column', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        mockData.flows.preChangeChecks,
        createFlow({
          id: 'flow-older',
          name: 'Older Flow',
          created_at: '2025-06-01T08:00:00Z',
        }),
      ],
    });
    await page.goto('/flows?view=table');

    const names = () => page.locator('table tbody tr td:first-child');

    // First click sorts oldest-first, the second flips to newest-first.
    await page.getByRole('button', { name: 'Created' }).click();
    await expect(names().first()).toContainText('Older Flow');

    await page.getByRole('button', { name: 'Created' }).click();
    await expect(names().first()).toContainText('Pre-Change Checks');
  });

  test('search narrows the flow list and stays in the URL', async ({ page }) => {
    await openFlowsPage(page);
    const search = page.getByRole('searchbox', { name: 'Search flows' });

    await search.fill('baseline evidence');
    await expect(page.locator('table tbody tr')).toHaveCount(1);
    await expect(page.getByText('Pre-Change Checks')).toBeVisible();
    // The query string carries the search, so the view survives a reload.
    await expect(page).toHaveURL(/[?&]q=baseline/);
    await page.reload();
    await expect(page.locator('table tbody tr')).toHaveCount(1);

    await page.getByRole('button', { name: 'Clear search' }).click();
    await expect(page.locator('table tbody tr')).toHaveCount(2);
    // A default is never written back: clearing the search drops `q` and
    // leaves only the explicit view this test opened with.
    await expect(page).toHaveURL(/\/flows\?view=table$/);

    // A search matching nothing offers its own way back to the full list.
    await search.fill('no such flow anywhere');
    await expect(page.getByText('No flows match your search')).toBeVisible();
    await page.getByRole('button', { name: 'Show all flows' }).click();
    await expect(page.locator('table tbody tr')).toHaveCount(2);
  });

  test('a search in the URL stays clearable on an org with no flows', async ({ page }) => {
    await setupApiMocks(page, { flows: [] });
    await page.goto('/flows?q=nothing');

    // The list is genuinely empty, so it says so rather than blaming the
    // search - but the search that is still in the URL has to remain visible,
    // or there is no way left to clear it.
    await expect(page.getByText('No flows yet')).toBeVisible();
    const search = page.getByRole('searchbox', { name: 'Search flows' });
    await expect(search).toHaveValue('nothing');

    await page.getByRole('button', { name: 'Clear search' }).click();
    await expect(page).toHaveURL(/\/flows$/);
  });

  test('grouping by name prefix collects flows under collapsible headings', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({ id: 'flow-backup', name: 'network/backup config' }),
        createFlow({ id: 'flow-restore', name: 'network/restore config' }),
        createFlow({ id: 'flow-loose', name: 'Standalone check' }),
      ],
    });
    await page.goto('/flows?view=table');

    await page.getByRole('combobox', { name: 'Group flows by' }).click();
    await page.getByRole('option', { name: 'Name prefix' }).click();
    await expect(page).toHaveURL(/[?&]group=prefix/);

    const networkGroup = page.getByRole('button', { name: 'network (2)' });
    await expect(networkGroup).toBeVisible();
    // Names without a separator collect in one trailing group.
    await expect(page.getByRole('button', { name: 'No prefix (1)' })).toBeVisible();

    // Collapsing hides the group's rows; the heading and its count remain.
    await networkGroup.click();
    await expect(networkGroup).toHaveAttribute('aria-expanded', 'false');
    await expect(page.getByText('network/backup config')).toHaveCount(0);
    await expect(page.getByText('Standalone check')).toBeVisible();
  });

  test('grouping by a tag key buckets flows by that tag value', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({ id: 'flow-a', name: 'Backup config', tags: { team: 'netops' } }),
        createFlow({ id: 'flow-b', name: 'Audit VLANs', tags: { team: 'netops' } }),
        createFlow({ id: 'flow-c', name: 'Rack power check', tags: { team: 'datacentre' } }),
        createFlow({ id: 'flow-d', name: 'Untagged sweep' }),
      ],
    });
    await page.goto('/flows?view=table');

    // Tags are shown on the row, not only used for grouping.
    await expect(page.getByText('datacentre')).toBeVisible();

    // The selector offers the keys in use, and nothing else.
    await page.getByRole('combobox', { name: 'Group flows by' }).click();
    await page.getByRole('option', { name: 'Tag: team' }).click();
    await expect(page).toHaveURL(/[?&]group=tag%3Ateam/);

    await expect(page.getByRole('button', { name: 'netops team (2)' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'datacentre team (1)' })).toBeVisible();
    // A half-tagged list still reads: flows missing the key collect at the end.
    await expect(page.getByRole('button', { name: 'No team tag (1)' })).toBeVisible();
  });

  test('the group-by selector keeps the chosen tag key across a tab switch', async ({ page }) => {
    await setupApiMocks(page);
    // The shared mock serves one list for both tabs; this test needs them to
    // differ, so that only the active tab carries the `team` key.
    const tagged = createFlow({ id: 'flow-a', name: 'Backup config', tags: { team: 'netops' } });
    const untaggedDeleted = createFlow({
      id: 'flow-gone',
      name: 'Old sweep',
      deleted_at: '2026-01-20T09:00:00Z',
    });
    await page.route(/\/api\/flows(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      const deletedOnly = route.request().url().includes('deleted_only=true');
      await route.fulfill({ status: 200, json: deletedOnly ? [untaggedDeleted] : [tagged] });
    });
    await page.goto('/flows?group=tag%3Ateam');

    const selector = page.getByRole('combobox', { name: 'Group flows by' });
    await expect(selector).toContainText('Tag: team');

    // Nothing on the deleted tab carries the key, but the selector must still
    // show what the list is grouped by rather than rendering blank.
    await page.getByRole('tab', { name: /Deleted/ }).click();
    await expect(selector).toContainText('Tag: team');
  });

  test('search matches a flow by its tags', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({ id: 'flow-a', name: 'Backup config', tags: { team: 'netops' } }),
        createFlow({ id: 'flow-b', name: 'Rack power check', tags: { team: 'datacentre' } }),
      ],
    });
    await page.goto('/flows?view=table');

    await page.getByRole('searchbox', { name: 'Search flows' }).fill('team=datacentre');
    await expect(page.locator('table tbody tr')).toHaveCount(1);
    await expect(page.getByText('Rack power check')).toBeVisible();
  });

  test('the library view shows cards with stats and a run action', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({
          id: 'flow-ready',
          name: 'Backup config',
          description: 'Archive the running config of every switch in a site.',
          tags: { team: 'netops' },
          schedule_count: 2,
          last_run_id: 'run-1',
          last_run_status: 'SUCCESS',
          last_run_at: '2026-01-12T15:30:00Z',
        }),
        createFlow({ id: 'flow-draft', name: 'Never committed', committed_version: null }),
      ],
    });
    await page.goto('/flows?view=table');

    await page
      .getByRole('group', { name: 'List view' })
      .getByRole('button', { name: 'Library' })
      .click();
    // Library is the default, so choosing it drops the parameter rather than
    // writing one - the same rule the search and grouping follow.
    await expect(page).toHaveURL(/\/flows$/);
    await expect(page.getByRole('table')).toHaveCount(0);

    // The card carries what a table row cannot: schedules, last run, tags.
    await expect(page.getByText('2 schedules')).toBeVisible();
    await expect(page.getByText('success')).toBeVisible();
    await expect(page.getByText('netops')).toBeVisible();

    // Runs execute committed versions, so a draft-only flow cannot start one.
    const runButtons = page.getByRole('button', { name: 'Run' });
    await expect(runButtons.first()).toBeEnabled();
    await expect(runButtons.nth(1)).toBeDisabled();

    await runButtons.first().click();
    await expect(page).toHaveURL(/\/runs\/new\?flowId=flow-ready/);
  });

  test('pinning a flow moves it to its own shelf', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({ id: 'flow-one', name: 'Everyday backup' }),
        createFlow({ id: 'flow-two', name: 'Rare migration' }),
      ],
    });
    await openFlowsLibrary(page);

    await expect(page.getByRole('heading', { name: 'Pinned' })).toHaveCount(0);
    await page.getByRole('button', { name: 'Pin Everyday backup' }).click();

    await expect(page.getByRole('heading', { name: 'Pinned' })).toBeVisible();
    // Pinned flows stay in their own group too, so the list never looks shorter.
    await expect(page.getByRole('link', { name: 'Everyday backup' })).toHaveCount(2);

    // The pin is the flow's own state now, so a reload reads it back from the
    // server rather than from this browser.
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Pinned' })).toBeVisible();
  });

  test('pinning a flow writes it to the flow, not to the browser', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [createFlow({ id: 'flow-one', name: 'Everyday backup' })],
    });
    await openFlowsLibrary(page);

    const [request] = await Promise.all([
      page.waitForRequest((r) => r.url().includes('/flows/flow-one/pin') && r.method() === 'PATCH'),
      page.getByRole('button', { name: 'Pin Everyday backup' }).click(),
    ]);
    expect(request.postDataJSON()).toEqual({ pinned: true });

    // Nothing is kept in local storage: a bundle import has to be able to
    // ship a pinned flow, which a per-browser pin could never do.
    const stored = await page.evaluate(() => window.localStorage.getItem('flows.pinned'));
    expect(stored).toBeNull();
  });

  test('a flow that arrives pinned is already on the shelf', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({ id: 'flow-lab', name: 'Provision the lab', pinned: true }),
        createFlow({ id: 'flow-two', name: 'Rare migration' }),
      ],
    });
    await openFlowsLibrary(page);

    // No click needed: this is the demo-data case, where the bundle carried
    // the pin in with the flow.
    await expect(page.getByRole('heading', { name: 'Pinned' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Provision the lab' })).toHaveCount(2);
    await expect(page.getByRole('link', { name: 'Rare migration' })).toHaveCount(1);
  });

  test('the library is the default view and the toggle sits before the tabs', async ({ page }) => {
    await setupApiMocks(page, { flows: [createFlow({ id: 'flow-one', name: 'Everyday backup' })] });
    await page.goto('/flows');
    await page.waitForURL('**/flows');

    // Cards, not rows, with nothing in the query string saying so.
    await expect(page.getByRole('table')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Run' })).toBeVisible();

    // The toggle and the tabs read as one control, the toggle first.
    const toggle = page.getByRole('group', { name: 'List view' });
    const tabs = page.getByRole('tablist');
    await expect(toggle).toBeVisible();
    await expect(tabs).toBeVisible();
    const order = await toggle.evaluate(
      (node, tablist) =>
        node.compareDocumentPosition(tablist as Node) & Node.DOCUMENT_POSITION_FOLLOWING,
      await tabs.elementHandle(),
    );
    expect(order).toBeGreaterThan(0);
  });

  test('the library can be sorted by name, newest, or recently updated', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({
          id: 'flow-a',
          name: 'Alpha sweep',
          created_at: '2025-01-01T00:00:00Z',
          updated_at: '2025-01-02T00:00:00Z',
        }),
        createFlow({
          id: 'flow-z',
          name: 'Zulu sweep',
          created_at: '2026-05-01T00:00:00Z',
          updated_at: '2025-01-01T00:00:00Z',
        }),
      ],
    });
    await openFlowsLibrary(page);

    const cardNames = () => page.getByRole('link', { name: /sweep$/ });

    // Name is the default, so it is not written to the URL.
    await expect(cardNames().first()).toHaveText('Alpha sweep');
    await expect(page).toHaveURL(/\/flows$/);

    await page.getByRole('combobox', { name: 'Sort flows by' }).click();
    await page.getByRole('option', { name: 'Newest' }).click();
    await expect(page).toHaveURL(/[?&]sort=created/);
    await expect(cardNames().first()).toHaveText('Zulu sweep');

    // Recently updated reads updated_at, which orders these the other way.
    await page.getByRole('combobox', { name: 'Sort flows by' }).click();
    await page.getByRole('option', { name: 'Recently updated' }).click();
    await expect(page).toHaveURL(/[?&]sort=updated/);
    await expect(cardNames().first()).toHaveText('Alpha sweep');

    // The order survives a reload, because the URL carries it.
    await page.reload();
    await expect(cardNames().first()).toHaveText('Alpha sweep');
  });

  test('the table view offers no sort control of its own', async ({ page }) => {
    await openFlowsPage(page);

    // Columns sort the table; a second control would be two ways to say one
    // thing, and they could disagree.
    await expect(page.getByRole('combobox', { name: 'Sort flows by' })).toBeHidden();
  });

  test('the deleted tab stays a table, with no view toggle', async ({ page }) => {
    await openFlowsPage(page);
    await page.getByRole('tab', { name: /Deleted/ }).click();

    await expect(page.getByRole('group', { name: 'List view' })).toBeHidden();
  });

  test('grouping by source separates git-backed flows from local ones', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({
          id: 'flow-in-git',
          name: 'Backup config',
          git: {
            git_repo_id: 'gitrepo-1',
            git_repo_name: 'infra-configs',
            git_path: 'flows/backup/backup-config.yaml',
            git_branch: 'main',
            sync_mode: 'synced',
            auto_commit: true,
          },
        }),
        createFlow({ id: 'flow-local-only', name: 'Local only' }),
      ],
    });
    // Deep link: the group mode is read straight out of the query string.
    await page.goto('/flows?group=source&view=table');

    await expect(
      page.getByRole('button', { name: 'infra-configs flows/backup (1)' }),
    ).toBeVisible();
    await expect(page.getByRole('button', { name: 'Local not in git (1)' })).toBeVisible();
    // Grouped tables show everything at once instead of paging.
    await expect(page.getByText('Showing all 2 results in 2 groups')).toBeVisible();
  });

  test('a new flow is gated on naming and creating it first', async ({ page }) => {
    await openFlowsPage(page);

    await page.getByRole('button', { name: '+ New Flow' }).click();

    await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('link', { name: 'Back to Flows' })).toBeVisible({
      timeout: 15000,
    });

    // The name is pre-filled and is the only thing on offer: no tabs, no
    // canvas, no versioning toolbar until the flow exists.
    await expect(page.getByRole('textbox', { name: 'Flow name' })).toHaveValue(
      /^New Flow [0-9a-f]{6}$/,
    );
    await expect(page.getByRole('heading', { name: 'Name this flow to start' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Graph' })).toBeHidden();
    await expect(page.getByRole('application')).toBeHidden();
    await expect(page.getByRole('button', { name: 'Save Draft' })).toBeHidden();
    await expect(page.getByRole('button', { name: 'Commit' })).toBeHidden();

    await page.getByRole('button', { name: 'Create flow' }).first().click();

    // Creating unlocks the whole editor, on the flow's own edit route.
    await expect(page).toHaveURL(/\/flows\/[^/]+\/edit$/, { timeout: 15000 });
    await expect(page.getByRole('tab', { name: 'Graph' })).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('application')).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('button', { name: 'Save Draft' })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('button', { name: 'Commit' })).toBeVisible({ timeout: 15000 });
  });

  test('new step IDs auto-generate from the name and show the auto value as placeholder', async ({
    page,
  }) => {
    await openFlowsPage(page);

    await createFlowFromHeader(page, 'Auto Step IDs');

    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Step' }).click();

    // A new step opens its editor in the handler browser; close it to edit the step.
    const handlerBrowser = page.getByRole('dialog', { name: 'Choose a handler' });
    await expect(handlerBrowser).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(handlerBrowser).toBeHidden();
    await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible();

    // The name, its automatic ID and the ID override share the Step card.
    await openStepSection(page, 'Step');
    await expect(page.getByText(/Node ID:\s*new-step/)).toBeVisible();

    const nodeIdOverrideInput = page.locator('#node-id-override');
    await expect(nodeIdOverrideInput).toHaveValue('');
    await expect(nodeIdOverrideInput).toHaveAttribute('placeholder', 'new-step');

    await page.locator('#node-name').fill('Check SSH');

    await expect(page.getByText(/Node ID:\s*check-ssh/)).toBeVisible();
    await expect(nodeIdOverrideInput).toHaveValue('');
    await expect(nodeIdOverrideInput).toHaveAttribute('placeholder', 'check-ssh');
  });

  test('start, approval, terminal, fork, and join nodes use auto-managed IDs', async ({ page }) => {
    // Builds and edits a whole graph: on a loaded CI runner it needs more than the default 30 s.
    test.setTimeout(90000);
    await openFlowsPage(page);

    // The flow is created before the graph is touched, so the node ids under
    // test travel on the draft update, not on the create.
    let updateRequest: SavedFlowCreateRequest | null = null;
    let savedFlow: {
      id: string;
      name: string;
      description: string | null;
      version: number;
      step_count: number;
      has_draft_changes: boolean;
      created_at: string;
      draft_revision: string;
      definition_json: Record<string, unknown>;
    } | null = null;

    await page.route(/\/api\/flows$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      const createRequest = route.request().postDataJSON() as SavedFlowCreateRequest;
      savedFlow = {
        id: 'flow-auto-node-ids',
        name: String(createRequest.name),
        description:
          typeof createRequest.description === 'string' ? createRequest.description : null,
        version: 1,
        step_count: 0,
        has_draft_changes: false,
        created_at: '2026-01-10T10:00:00Z',
        draft_revision: 'rev-created',
        definition_json: {
          graph: createRequest.graph,
        },
      };

      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(savedFlow),
      });
    });

    await page.route(/\/api\/flows\/flow-auto-node-ids(\?.*)?$/, async (route) => {
      const method = route.request().method();

      if (method === 'PUT') {
        updateRequest = route.request().postDataJSON() as SavedFlowCreateRequest;
        savedFlow = {
          ...savedFlow!,
          name: String(updateRequest.name),
          definition_json: { graph: updateRequest.graph },
        };
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(savedFlow),
        });
        return;
      }

      if (method !== 'GET' || !savedFlow) {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(savedFlow),
      });
    });

    await createFlowFromHeader(page, 'Auto Node IDs');

    await openNodeEditorByDoubleClick(page, 'Start', /Edit start/i);
    await expect(page.getByText(/Node ID:\s*start_1/)).toBeVisible();

    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Approval' }).click();
    await openNodeEditorByDoubleClick(page, 'Approval Gate', /Edit approval/i);
    await expect(page.getByText(/Node ID:\s*approval-gate/)).toBeVisible();
    await page.getByRole('button', { name: 'Advanced Options' }).click();
    await expect(page.locator('#node-id-override')).toHaveAttribute('placeholder', 'approval-gate');
    await page.locator('#approval-name').fill('Manual Review');
    await expect(page.getByText(/Node ID:\s*manual-review/)).toBeVisible();

    await openNodeEditorByDoubleClick(page, 'Success', /Edit terminal/i);
    await expect(page.getByText(/Node ID:\s*terminal_success/)).toBeVisible();
    await expect(page.locator('#terminal-name')).toHaveValue('Success');
    await page.getByRole('radio', { name: 'Failure' }).click();
    await expect(page.locator('#terminal-name')).toHaveValue('Failure');
    await expect(page.getByText(/Node ID:\s*failure/)).toBeVisible();
    await page.getByRole('radio', { name: 'Success' }).click();
    await expect(page.locator('#terminal-name')).toHaveValue('Success');
    await expect(page.getByText(/Node ID:\s*success/)).toBeVisible();
    await page.getByRole('button', { name: 'Advanced Options' }).click();
    await page.locator('#terminal-name').fill('Done');
    await expect(page.getByText(/Node ID:\s*done/)).toBeVisible();

    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Fork' }).click();
    await openNodeEditorByDoubleClick(page, 'Fork', /Edit fork/i);
    await expect(page.getByText(/Node ID:\s*fork/)).toBeVisible();
    await page.getByRole('button', { name: 'Advanced Options' }).click();
    await page.locator('#fork-name').fill('Parallel Split');
    await expect(page.getByText(/Node ID:\s*parallel-split/)).toBeVisible();

    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Join' }).click();
    await openNodeEditorByDoubleClick(page, 'Join All', /Edit join/i);
    await expect(page.getByText(/Node ID:\s*join-all/)).toBeVisible();
    await page.getByRole('button', { name: 'Advanced Options' }).click();
    await page.locator('#join-name').fill('Wait For Both');
    await expect(page.getByText(/Node ID:\s*wait-for-both/)).toBeVisible();

    await page.getByRole('button', { name: 'Save Draft' }).click();

    await expect.poll(() => updateRequest, { timeout: 15000 }).not.toBeNull();
    if (!updateRequest) {
      throw new Error('Expected flow update request to be captured');
    }

    const savedGraphNodes: SavedFlowGraphNode[] =
      (updateRequest as SavedFlowCreateRequest).graph?.nodes ?? [];

    expect(savedGraphNodes).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ id: 'start_1', name: 'Start' }),
        expect.objectContaining({ id: 'manual-review', name: 'Manual Review' }),
        expect.objectContaining({ id: 'done', name: 'Done' }),
        expect.objectContaining({ id: 'parallel-split', name: 'Parallel Split' }),
        expect.objectContaining({ id: 'wait-for-both', name: 'Wait For Both' }),
      ]),
    );
  });

  test('adding multiple success terminals creates success and success-1 instead of reusing the same node id', async ({
    page,
  }) => {
    await openFlowsPage(page);

    let updateRequest: SavedFlowCreateRequest | null = null;
    let savedFlow: Record<string, unknown> | null = null;

    await page.route(/\/api\/flows$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      const createRequest = route.request().postDataJSON() as SavedFlowCreateRequest;
      savedFlow = {
        id: 'flow-terminal-dedupe',
        name: createRequest.name,
        description: createRequest.description ?? null,
        version: 1,
        step_count: 0,
        has_draft_changes: false,
        created_at: '2026-01-10T10:00:00Z',
        draft_revision: 'rev-created',
        definition_json: {
          graph: createRequest.graph,
        },
      };
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(savedFlow),
      });
    });

    await page.route(/\/api\/flows\/flow-terminal-dedupe(\?.*)?$/, async (route) => {
      const method = route.request().method();

      if (method === 'PUT') {
        updateRequest = route.request().postDataJSON() as SavedFlowCreateRequest;
        savedFlow = {
          ...savedFlow!,
          name: updateRequest.name,
          definition_json: { graph: updateRequest.graph },
        };
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(savedFlow),
        });
        return;
      }

      if (method !== 'GET' || !savedFlow) {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(savedFlow),
      });
    });

    await createFlowFromHeader(page, 'Terminal Dedup');

    for (let i = 0; i < 2; i += 1) {
      await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
      await page.getByRole('menuitem', { name: 'Terminal' }).click();
    }

    await page.getByRole('button', { name: 'Save Draft' }).click();

    await expect.poll(() => updateRequest, { timeout: 15000 }).not.toBeNull();
    if (!updateRequest) {
      throw new Error('Expected flow update request to be captured');
    }

    const terminalNodes: SavedFlowGraphNode[] = (
      (updateRequest as SavedFlowCreateRequest).graph?.nodes ?? []
    ).filter((node: SavedFlowGraphNode) => node.type === 'terminal');

    expect(terminalNodes).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ id: 'terminal_success', name: 'Success' }),
        expect.objectContaining({ id: 'success', name: 'Success' }),
        expect.objectContaining({ id: 'success-1', name: 'Success' }),
      ]),
    );
  });

  test('a new flow cannot be created without a name', async ({ page }) => {
    await openFlowsPage(page);

    let createAttempts = 0;

    await page.route(/\/api\/flows$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      createAttempts += 1;
      await route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Create flow should not have been called' }),
      });
    });

    await page.getByRole('button', { name: '+ New Flow' }).click();
    await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });

    // Clearing the suggested name leaves nothing to create the flow with.
    await page.getByRole('textbox', { name: 'Flow name' }).fill('  ');

    await expect(page.getByRole('button', { name: 'Create flow' }).first()).toBeDisabled();
    await expect(page.getByRole('button', { name: 'Create flow' }).last()).toBeDisabled();
    await expect(page.getByText('Enter a name in the header first.')).toBeVisible();
    await expect(page).toHaveURL(/\/flows\/new$/);
    expect(createAttempts).toBe(0);
  });

  // Names land in table cells, node boxes and the editor header, none of
  // which can break inside an unbroken run of characters. The API rejects
  // such a name; the header says so before the round trip.
  test('a new flow rejects an unwrappable name', async ({ page }) => {
    await openFlowsPage(page);

    let createAttempts = 0;
    await page.route(/\/api\/flows$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }
      createAttempts += 1;
      await route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Create flow should not have been called' }),
      });
    });

    await page.getByRole('button', { name: '+ New Flow' }).click();
    await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });

    const nameField = page.getByRole('textbox', { name: 'Flow name' });
    await nameField.fill('x'.repeat(65));

    await expect(page.getByText(/word longer than 64 characters/)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Create flow' }).first()).toBeDisabled();
    expect(createAttempts).toBe(0);

    // Breaking the run into words clears it — the cap is per word, not a
    // second, stricter total-length limit.
    await nameField.fill(`${'x'.repeat(40)} ${'y'.repeat(40)}`);
    await expect(page.getByText(/word longer than 64 characters/)).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Create flow' }).first()).toBeEnabled();
  });

  // The field stops the overflow before a request is ever made.
  test('the flow name field caps its length at the API limit', async ({ page }) => {
    await openFlowsPage(page);
    await page.getByRole('button', { name: '+ New Flow' }).click();
    await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });

    const nameField = page.getByRole('textbox', { name: 'Flow name' });
    await nameField.fill(`${'word '.repeat(40)}`.trim());

    expect((await nameField.inputValue()).length).toBe(128);
  });

  // The cap counts code points, the unit the API counts in. The native
  // maxLength attribute counts UTF-16 code units, so it would have cut a
  // name of 128 code points that uses characters outside the Basic
  // Multilingual Plane — a name the API accepts.
  test('the flow name cap counts code points, not UTF-16 units', async ({ page }) => {
    await openFlowsPage(page);
    await page.getByRole('button', { name: '+ New Flow' }).click();
    await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });

    const nameField = page.getByRole('textbox', { name: 'Flow name' });
    // 64 two-unit code points in words of one, so the word cap stays clear:
    // 64 code points, but 191 UTF-16 units with the separating spaces.
    const astral = Array(64).fill('😀').join(' ');
    expect([...astral].length).toBeLessThanOrEqual(128);
    expect(astral.length).toBeGreaterThan(128);

    await nameField.fill(astral);

    // Survives intact: nothing was trimmed off the end.
    expect(await nameField.inputValue()).toBe(astral);
    await expect(page.getByRole('button', { name: 'Create flow' }).first()).toBeEnabled();
  });

  // Whitespace is typed input: disabling the button without saying why is
  // the same silent dead end the field is meant to avoid.
  test('a whitespace-only flow name says why it is rejected', async ({ page }) => {
    await openFlowsPage(page);
    await page.getByRole('button', { name: '+ New Flow' }).click();
    await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });

    await page.getByRole('textbox', { name: 'Flow name' }).fill('   ');

    await expect(page.getByText('Flow name is required')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Create flow' }).first()).toBeDisabled();
  });

  test('can click Edit to open flow editor', async ({ page }) => {
    await openFlowsPage(page);

    // Mock the flow detail API call for editing
    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      (route) => {
        if (route.request().method() === 'GET') {
          route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
              ...mockData.flows.preChangeChecks,
              definition_json: {
                graph: {
                  nodes: [
                    {
                      id: 'start_1',
                      type: 'start',
                      name: 'Start',
                      position_x: 100,
                      position_y: 200,
                    },
                    {
                      id: 'check-ssh',
                      type: 'step',
                      name: 'Check SSH',
                      tags: { phase: 'PREPARE', kind: 'CHECK' },
                      handler: 'probe.connectivity',
                      params: {},
                      position_x: 100,
                      position_y: 300,
                    },
                    {
                      id: 'terminal_success',
                      type: 'terminal',
                      name: 'End',
                      position_x: 100,
                      position_y: 400,
                    },
                  ],
                  edges: [
                    { id: 'e1', source: 'start_1', target: 'check-ssh', source_outcome: 'start' },
                    {
                      id: 'e2',
                      source: 'check-ssh',
                      target: 'terminal_success',
                      source_outcome: 'success',
                    },
                  ],
                },
              },
            }),
          });
        } else {
          route.fallback();
        }
      },
    );

    // Also mock versioning info endpoint
    await page.route('**/api/flows/*/versioning-info', (route) => {
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          committed_version: 1,
          draft_hash: null,
          committed_hash: 'abc123',
          draft_updated_at: null,
          is_dirty: false,
        }),
      });
    });

    // Find the RowActions menu for a flow and click Edit
    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    // Editor should open - check for graph application and back link.
    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('application')).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('link', { name: 'Back to Flow detail' })).toBeVisible({
      timeout: 15000,
    });

    await expect(page.getByRole('tab', { name: 'Git' })).toBeVisible({ timeout: 15000 });
    await page.getByRole('tab', { name: 'Git' }).click();
    await expect(page.getByText('No Git integration configured.')).toBeVisible();
    await page.getByLabel('Git integration mode').click();
    await page.getByRole('option', { name: 'Synced (pull and push)' }).click();
    await expect(page.getByLabel('Flow path')).toHaveValue('flows/pre-change-checks');
    await expect(
      page.getByText(/use Configuration Exchange when you need repository export operations/),
    ).toBeVisible();
  });

  test('selecting a child flow in the run_flow handler persists the selection and loads its contract', async ({
    page,
  }) => {
    // Builds and edits a whole graph: on a loaded CI runner it needs more than the default 30 s.
    test.setTimeout(90000);
    await openFlowsPage(page);

    // Set inside a route callback, which TypeScript does not track: typed this
    // way so the reads after the save are not narrowed to `null`.
    let savedUpdateRequest = null as SavedFlowCreateRequest | null;
    const deviceInterfaceGraph = {
      nodes: [
        {
          id: 'section-1',
          kind: 'section',
          position_x: 0,
          position_y: 0,
          data: { label: 'Targets' },
        },
        {
          id: 'field-parent-device',
          kind: 'field',
          parent_id: 'section-1',
          position_x: 10,
          position_y: 10,
          data: {
            field_id: 'target_router',
            field_type: 'inventory.device',
            label: 'Target Router',
            required: true,
            config: {
              role: 'target_router',
              option_source: { kind: 'inventory.devices' },
            },
          },
        },
      ],
      edges: [],
    };

    let parentFlow: {
      target_roles: Array<{
        role: string;
        required: boolean;
        multiple: boolean;
        description?: string | null;
      }>;
      // The form comes from the /interface route below, not from the flow.
      definition_json: { graph: SavedFlowGraph };
    } & Record<string, unknown> = {
      ...mockData.flows.preChangeChecks,
      target_roles: [
        {
          role: 'target_router',
          required: true,
          multiple: false,
          description: 'Parent target router',
        },
      ],
      definition_json: {
        graph: {
          nodes: [
            {
              id: 'start_1',
              type: 'start',
              name: 'Start',
              position_x: 100,
              position_y: 200,
            },
            {
              id: 'nested-child',
              type: 'step',
              name: 'Nested Child',
              tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
              handler: 'flow.run',
              params: {
                wait_for_completion: true,
              },
              position_x: 100,
              position_y: 320,
            },
            {
              id: 'terminal_success',
              type: 'terminal',
              name: 'End',
              position_x: 100,
              position_y: 460,
            },
          ],
          edges: [
            { id: 'e1', source: 'start_1', target: 'nested-child', source_outcome: 'start' },
            {
              id: 'e2',
              source: 'nested-child',
              target: 'terminal_success',
              source_outcome: 'success',
            },
          ],
        },
      },
    };

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          committed_version: 1,
          draft_hash: null,
          committed_hash: 'abc123',
          draft_updated_at: null,
          is_dirty: false,
        }),
      });
    });

    await page.unroute(/\/api\/flows\/[^/]+\/interface(\?.*)?$/);
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          graph: deviceInterfaceGraph,
          compiled_contract: {
            fields: {
              target_router: {
                label: 'Target Router',
                required: true,
                multiple: false,
                routes_to: 'related_targets',
                role: 'target_router',
              },
            },
          },
        }),
      });
    });

    await page.route('**/api/flows/*/launch-contract*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          flow_id: mockData.flows.postChangeVerification.id,
          version: 1,
          compiled_contract: {
            fields: {
              change_ticket: {
                label: 'Change Ticket',
                required: true,
                routes_to: 'inputs',
              },
            },
          },
        }),
      });
    });

    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      async (route) => {
        if (route.request().method() === 'PUT') {
          savedUpdateRequest = route.request().postDataJSON() as SavedFlowCreateRequest;
          parentFlow = {
            ...parentFlow,
            name: savedUpdateRequest.name ?? parentFlow.name,
            description:
              typeof savedUpdateRequest.description === 'string'
                ? savedUpdateRequest.description
                : parentFlow.description,
            definition_json: {
              ...parentFlow.definition_json,
              graph: savedUpdateRequest.graph ?? parentFlow.definition_json.graph,
            },
          };

          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(parentFlow),
          });
          return;
        }
        if (route.request().method() !== 'GET') {
          await route.fallback();
          return;
        }

        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(parentFlow),
        });
      },
    );

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await openStepEditor(page, 'Nested Child');
    await openStepSection(page, 'Handler');

    const handlerPanel = getGraphEditorRegion(page).getByRole('region', {
      name: 'Handler',
      exact: true,
    });
    const flowSelect = handlerPanel.getByRole('combobox').first();

    await flowSelect.click();
    await page.getByRole('option', { name: 'Post-Change Verification' }).click();

    await expect(flowSelect).toContainText('Post-Change Verification');
    await expect(handlerPanel.getByText('Latest committed v1')).toBeVisible();
    await expect(
      handlerPanel.locator('input[value="{{ run_name }}_{{ some_random_short_hash }}"]'),
    ).toBeVisible();
    await expect(handlerPanel.getByText('Change Ticket')).toBeVisible();

    await page.getByRole('button', { name: 'Save Draft' }).click();

    expect(savedUpdateRequest).not.toBeNull();
    if (!savedUpdateRequest) {
      throw new Error('Expected flow update request to be captured');
    }

    const savedNestedChild = (savedUpdateRequest.graph?.nodes ?? []).find(
      (node) => node.id === 'nested-child',
    );
    expect(savedNestedChild).toEqual(
      expect.objectContaining({
        params: expect.objectContaining({
          flow_id: mockData.flows.postChangeVerification.id,
          run_name: '{{ run_name }}_{{ some_random_short_hash }}',
          wait_for_completion: true,
        }),
      }),
    );

    await page.reload();
    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await openStepEditor(page, 'Nested Child');
    await openStepSection(page, 'Handler');

    const reloadedHandlerPanel = getGraphEditorRegion(page).getByRole('region', {
      name: 'Handler',
      exact: true,
    });
    const reloadedFlowSelect = reloadedHandlerPanel.getByRole('combobox').first();

    await expect(reloadedFlowSelect).toContainText('Post-Change Verification');
    await expect(reloadedHandlerPanel.getByText('Latest committed v1')).toBeVisible();
    await expect(
      reloadedHandlerPanel.locator('input[value="{{ run_name }}_{{ some_random_short_hash }}"]'),
    ).toBeVisible();
  });

  test('run_flow handler excludes the current flow from child flow options', async ({ page }) => {
    await openFlowsPage(page);

    const parentFlow: {
      definition_json: {
        graph: SavedFlowGraph;
      };
    } & Record<string, unknown> = {
      ...mockData.flows.preChangeChecks,
      definition_json: {
        graph: {
          nodes: [
            {
              id: 'start_1',
              type: 'start',
              name: 'Start',
              position_x: 100,
              position_y: 200,
            },
            {
              id: 'nested-child',
              type: 'step',
              name: 'Nested Child',
              tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
              handler: 'flow.run',
              params: {
                wait_for_completion: true,
              },
              position_x: 100,
              position_y: 320,
            },
            {
              id: 'terminal_success',
              type: 'terminal',
              name: 'End',
              position_x: 100,
              position_y: 460,
            },
          ],
          edges: [
            { id: 'e1', source: 'start_1', target: 'nested-child', source_outcome: 'start' },
            {
              id: 'e2',
              source: 'nested-child',
              target: 'terminal_success',
              source_outcome: 'success',
            },
          ],
        },
      },
    };

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          committed_version: 1,
          draft_hash: null,
          committed_hash: 'abc123',
          draft_updated_at: null,
          is_dirty: false,
        }),
      });
    });

    await page.route('**/api/flows/*/launch-contract*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          flow_id: mockData.flows.postChangeVerification.id,
          version: 1,
          compiled_contract: {
            fields: {
              child_target_router: {
                label: 'Child Target Router',
                required: false,
                routes_to: 'related_targets',
                role: 'target_router',
              },
            },
          },
        }),
      });
    });

    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      async (route) => {
        if (route.request().method() !== 'GET') {
          await route.fallback();
          return;
        }

        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(parentFlow),
        });
      },
    );

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await openStepEditor(page, 'Nested Child');
    await openStepSection(page, 'Handler');

    const handlerPanel = getGraphEditorRegion(page).getByRole('region', {
      name: 'Handler',
      exact: true,
    });
    const flowSelect = handlerPanel.getByRole('combobox').first();

    await flowSelect.click();
    const listbox = page.getByRole('listbox');
    await expect(listbox.getByRole('option', { name: 'Post-Change Verification' })).toBeVisible();
    await expect(listbox.getByRole('option', { name: 'Pre-Change Checks' })).toHaveCount(0);
    await page.getByRole('option', { name: 'Post-Change Verification' }).click();
  });

  test('flow settings validate invalid output IDs client-side', async ({ page }) => {
    await openFlowsPage(page);

    const flowDetail: {
      definition_json: {
        graph: SavedFlowGraph;
        outputs: Record<string, { label: string; type: string; expression: string }>;
      };
    } & Record<string, unknown> = {
      ...mockData.flows.preChangeChecks,
      definition_json: {
        graph: {
          nodes: [
            {
              id: 'start_1',
              type: 'start',
              name: 'Start',
              position_x: 100,
              position_y: 200,
            },
            {
              id: 'terminal_success',
              type: 'terminal',
              name: 'End',
              position_x: 100,
              position_y: 320,
            },
          ],
          edges: [
            {
              id: 'e1',
              source: 'start_1',
              target: 'terminal_success',
              source_outcome: 'start',
            },
          ],
        },
        outputs: {
          ticket: {
            label: 'Ticket',
            type: 'string',
            expression: '{{ run.name }}',
          },
        },
      },
    };

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          committed_version: 1,
          draft_hash: null,
          committed_hash: 'abc123',
          draft_updated_at: null,
          is_dirty: false,
        }),
      });
    });

    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      async (route) => {
        if (route.request().method() !== 'GET') {
          await route.fallback();
          return;
        }

        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flowDetail),
        });
      },
    );

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: 'Settings' }).click();

    const outputIdInput = page.locator('input[value="ticket"]').first();
    await outputIdInput.fill('1bad-id');
    await page.getByPlaceholder('Enter flow description').click();

    await expect(
      page.getByText(
        'Flow output IDs must start with a letter and contain only letters, numbers, or underscores',
      ),
    ).toBeVisible();
    await expect(page.locator('input[value="ticket"]').first()).toBeVisible();
    await expect(page.locator('input[value="1bad-id"]')).toHaveCount(0);
  });

  test('step tags save as one map; phase and kind are ordinary keys', async ({ page }) => {
    await openFlowsPage(page);

    // Set inside a route callback (see savedUpdateRequest above).
    let savedGraph = null as {
      nodes?: Array<{ id: string; tags?: Record<string, string> }>;
    } | null;

    let flowDetail: {
      name: string;
      description: string | null;
      definition_json: { graph: Record<string, unknown> };
    } & Record<string, unknown> = {
      ...mockData.flows.preChangeChecks,
      definition_json: {
        graph: {
          nodes: [
            {
              id: 'start_1',
              type: 'start',
              name: 'Start',
              position_x: 100,
              position_y: 100,
            },
            {
              id: 'check_ssh',
              type: 'step',
              name: 'Check SSH',
              handler: 'probe.connectivity',
              tags: { phase: 'PREPARE' },
              position_x: 100,
              position_y: 240,
            },
          ],
          edges: [{ id: 'e1', source: 'start_1', target: 'check_ssh', source_outcome: 'start' }],
        },
      },
    };

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          committed_version: 1,
          draft_hash: null,
          committed_hash: 'abc123',
          draft_updated_at: null,
          is_dirty: false,
        }),
      });
    });

    await page.route('**/api/flows/step-tag-keys', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          keys: [
            {
              key: 'phase',
              builtin: true,
              values: ['PREPARE', 'IMPLEMENTATION', 'VERIFY', 'CLEANUP'],
            },
            { key: 'env', builtin: false, values: ['prod'] },
          ],
        }),
      });
    });

    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      async (route) => {
        const method = route.request().method();

        if (method === 'GET') {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(flowDetail),
          });
          return;
        }

        if (method === 'PUT') {
          const body = route.request().postDataJSON() as {
            name: string;
            description?: string;
            graph?: typeof savedGraph;
          };
          savedGraph = body.graph ?? null;
          flowDetail = {
            ...flowDetail,
            definition_json: {
              graph: (body.graph as Record<string, unknown>) ?? flowDetail.definition_json.graph,
            },
          };
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(flowDetail),
          });
          return;
        }

        await route.fallback();
      },
    );

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();
    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await openStepEditor(page, 'Check SSH');
    await openStepSection(page, 'Step');

    // The existing phase tag shows up as a chip: it is a tag like any other.
    const tags = page.locator('#step-tags');
    await expect(page.getByText('phase', { exact: true }).first()).toBeVisible();

    // Whitespace around the '=' is normalized before validation, so it cannot
    // be used to slip a duplicate key past the check.
    await tags.fill('phase = VERIFY');
    await tags.press('Enter');
    await expect(page.getByText(/already set/)).toBeVisible();

    // The API's contract is checked here too, so a bad key is refused at the
    // chip instead of by a rejected save.
    await tags.fill('my key=x');
    await tags.press('Enter');
    await expect(page.getByText(/must start with a letter or digit/)).toBeVisible();

    // No key is held to a vocabulary: an unconventional key and value pass.
    await tags.fill('');
    await tags.fill('stage=rollout');
    await tags.press('Enter');
    await tags.fill('env=prod');
    await tags.press('Enter');
    await tags.fill('kind=CHECK');
    await tags.press('Enter');

    await page.getByRole('button', { name: 'Save Draft' }).click();

    await expect.poll(() => savedGraph, { timeout: 15000 }).not.toBeNull();
    const step = savedGraph?.nodes?.find((node) => node.id === 'check_ssh');
    // One map: phase and kind sit in it as ordinary keys, and the editor never
    // writes them anywhere else.
    expect(step?.tags).toEqual({ phase: 'PREPARE', stage: 'rollout', env: 'prod', kind: 'CHECK' });
    expect(step).not.toHaveProperty('phase');
    expect(step).not.toHaveProperty('kind');
    expect(step).not.toHaveProperty('labels');
  });

  test('renaming a step ID rewrites graph edges and step references before save', async ({
    page,
  }) => {
    await openFlowsPage(page);

    // Set inside a route callback (see savedUpdateRequest above).
    let savedGraph = null as {
      nodes?: Array<{ id: string; params?: Record<string, unknown> }>;
      edges?: Array<{ source: string; target: string }>;
    } | null;

    let flowDetail: {
      name: string;
      description: string | null;
      definition_json: {
        graph: Record<string, unknown>;
      };
    } & Record<string, unknown> = {
      ...mockData.flows.preChangeChecks,
      definition_json: {
        graph: {
          nodes: [
            {
              id: 'start_1',
              type: 'start',
              name: 'Start',
              position_x: 100,
              position_y: 200,
            },
            {
              id: 'check_ssh',
              type: 'step',
              name: 'Check SSH',
              tags: { phase: 'PREPARE', kind: 'CHECK' },
              handler: 'probe.connectivity',
              params: {},
              position_x: 100,
              position_y: 300,
            },
            {
              id: 'render-results',
              type: 'step',
              name: 'Render Results',
              tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
              handler: 'container.run',
              params: {
                image: 'alpine:3.20',
                command: ['echo {{ steps.check_ssh.summary }}'],
                mounted_artifacts: ['check_ssh'],
                artifact_step_id: 'check_ssh',
              },
              position_x: 100,
              position_y: 420,
            },
            {
              id: 'terminal_success',
              type: 'terminal',
              name: 'End',
              position_x: 100,
              position_y: 560,
            },
          ],
          edges: [
            { id: 'e1', source: 'start_1', target: 'check_ssh', source_outcome: 'start' },
            {
              id: 'e2',
              source: 'check_ssh',
              target: 'render-results',
              source_outcome: 'success',
            },
            {
              id: 'e3',
              source: 'render-results',
              target: 'terminal_success',
              source_outcome: 'success',
            },
          ],
        },
      },
    };

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          committed_version: 1,
          draft_hash: null,
          committed_hash: 'abc123',
          draft_updated_at: null,
          is_dirty: false,
        }),
      });
    });

    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      async (route) => {
        const method = route.request().method();

        if (method === 'GET') {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(flowDetail),
          });
          return;
        }

        if (method === 'PUT') {
          const body = route.request().postDataJSON() as {
            name: string;
            description?: string;
            graph?: {
              nodes?: Array<{ id: string; params?: Record<string, unknown> }>;
              edges?: Array<{ source: string; target: string }>;
            };
          };

          savedGraph = body.graph ?? null;
          flowDetail = {
            ...flowDetail,
            name: body.name,
            description: body.description ?? null,
            definition_json: {
              graph: body.graph ?? flowDetail.definition_json.graph,
            },
          };

          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(flowDetail),
          });
          return;
        }

        await route.fallback();
      },
    );

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await openStepEditor(page, 'Check SSH');
    await openStepSection(page, 'Step');

    const nodeIdOverrideInput = page.locator('#node-id-override');
    await expect(nodeIdOverrideInput).toHaveValue('check_ssh');
    await nodeIdOverrideInput.fill('check-connectivity');
    await page.locator('#node-name').click();

    await expect(page.getByText(/Node ID:\s*check-connectivity/)).toBeVisible();

    await page.getByRole('button', { name: 'Save Draft' }).click();

    expect(savedGraph).not.toBeNull();
    const savedNodes = savedGraph?.nodes ?? [];
    const savedEdges = savedGraph?.edges ?? [];
    const renamedNode = savedNodes.find((node) => node.id === 'check-connectivity');
    const renderResultsNode = savedNodes.find((node) => node.id === 'render-results');

    expect(renamedNode).toBeDefined();
    expect(savedEdges).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ source: 'start_1', target: 'check-connectivity' }),
        expect.objectContaining({ source: 'check-connectivity', target: 'render-results' }),
      ]),
    );
    expect(renderResultsNode?.params).toMatchObject({
      mounted_artifacts: ['check-connectivity'],
      artifact_step_id: 'check-connectivity',
    });
    expect(renderResultsNode?.params?.command).toEqual([
      "echo {{ steps['check-connectivity'].summary }}",
    ]);
  });

  test('saved drafts stop behaving like unsaved edits', async ({ page }) => {
    await openFlowsPage(page);

    let versioningInfo: {
      committed_version: number | null;
      draft_hash: string | null;
      committed_hash: string | null;
      draft_updated_at: string | null;
      is_dirty: boolean;
    } = {
      committed_version: 1,
      draft_hash: null,
      committed_hash: 'abc123',
      draft_updated_at: null,
      is_dirty: false,
    };

    let flowDetail: {
      name: string;
      description: string | null;
      definition_json: {
        graph: Record<string, unknown>;
      };
    } & Record<string, unknown> = {
      ...mockData.flows.preChangeChecks,
      definition_json: {
        graph: {
          nodes: [
            {
              id: 'start_1',
              type: 'start',
              name: 'Start',
              position_x: 100,
              position_y: 200,
            },
            {
              id: 'check-ssh',
              type: 'step',
              name: 'Check SSH',
              tags: { phase: 'PREPARE', kind: 'CHECK' },
              handler: 'probe.connectivity',
              params: {},
              position_x: 100,
              position_y: 300,
            },
            {
              id: 'terminal_success',
              type: 'terminal',
              name: 'End',
              position_x: 100,
              position_y: 400,
            },
          ],
          edges: [
            { id: 'e1', source: 'start_1', target: 'check-ssh', source_outcome: 'start' },
            {
              id: 'e2',
              source: 'check-ssh',
              target: 'terminal_success',
              source_outcome: 'success',
            },
          ],
        },
      },
    };

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(versioningInfo),
      });
    });

    await page.route('**/api/flows/*', async (route) => {
      const method = route.request().method();

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flowDetail),
        });
        return;
      }

      if (method === 'PUT') {
        const body = route.request().postDataJSON() as {
          name: string;
          description?: string;
          graph?: Record<string, unknown>;
        };

        flowDetail = {
          ...flowDetail,
          name: body.name,
          description: body.description ?? null,
          definition_json: {
            graph: body.graph ?? flowDetail.definition_json.graph,
          },
        };
        versioningInfo = {
          ...versioningInfo,
          draft_hash: 'draft-123',
          draft_updated_at: '2026-01-10T12:00:00Z',
          is_dirty: true,
        };

        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flowDetail),
        });
        return;
      }

      await route.fallback();
    });

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await renameFlowFromHeader(page, 'Pre-Change Checks Updated');

    await page.getByRole('link', { name: 'Back to Flow detail' }).click();
    await expect(page.getByText('Discard unsaved changes?')).toBeVisible();
    await page.getByRole('button', { name: 'Stay on page' }).click();

    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect(page.getByRole('button', { name: 'Save Draft' })).toBeDisabled();

    await page.getByRole('link', { name: 'Back to Flow detail' }).click();
    await expect(page).toHaveURL(/\/flows\/flow-1$/);
    await expect(page.getByText('Discard unsaved changes?')).not.toBeVisible();
  });

  test('one Save Draft is enough when the server fills in node defaults', async ({ page }) => {
    await openFlowsPage(page);

    // The backend stores each node through its schema, so a node saved
    // without `config` or `mounted_files` reads back with the defaults filled
    // in. The editor reloads that copy after the save; it must count as saved.
    const withServerDefaults = (node: Record<string, unknown>) => ({
      config: {},
      mounted_files: null,
      target_selectors: [],
      ...node,
    });

    let flowDetail = {
      ...mockData.flows.preChangeChecks,
      definition_json: {
        graph: {
          nodes: [
            { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 200 },
            {
              id: 'terminal_success',
              type: 'terminal',
              name: 'End',
              position_x: 100,
              position_y: 400,
            },
          ],
          edges: [
            {
              id: 'e1',
              source: 'start_1',
              target: 'terminal_success',
              source_outcome: 'start',
            },
          ],
        } as Record<string, unknown>,
      },
    };
    let versioningInfo = {
      committed_version: 1,
      draft_hash: null as string | null,
      committed_hash: 'abc123',
      draft_updated_at: null as string | null,
      is_dirty: false,
    };
    let putCount = 0;

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(versioningInfo),
      });
    });

    await page.route('**/api/flows/*', async (route) => {
      const method = route.request().method();

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flowDetail),
        });
        return;
      }

      if (method === 'PUT') {
        putCount += 1;
        const body = route.request().postDataJSON() as {
          name: string;
          graph: { nodes: Record<string, unknown>[]; edges: unknown[] };
        };
        flowDetail = {
          ...flowDetail,
          name: body.name,
          definition_json: {
            graph: { ...body.graph, nodes: body.graph.nodes.map(withServerDefaults) },
          },
        };
        versioningInfo = {
          ...versioningInfo,
          draft_hash: 'draft-123',
          draft_updated_at: '2026-01-10T12:00:00Z',
          is_dirty: true,
        };
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flowDetail),
        });
        return;
      }

      await route.fallback();
    });

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();
    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await renameFlowFromHeader(page, 'Pre-Change Checks Updated');

    const saveDraft = page.getByRole('button', { name: 'Save Draft' });
    await expect(saveDraft).toBeEnabled();
    await saveDraft.click();

    await expect(saveDraft).toBeDisabled();
    expect(putCount).toBe(1);
    await expect(page.getByRole('button', { name: 'Commit' })).toBeEnabled();

    await page.getByRole('link', { name: 'Back to Flow detail' }).click();
    await expect(page).toHaveURL(/\/flows\/flow-1$/);
    await expect(page.getByText('Discard unsaved changes?')).not.toBeVisible();
  });

  test('committing a flow exits edit mode', async ({ page }) => {
    await openFlowsPage(page);

    let committedVersion = 1;
    let flowDetail: {
      name: string;
      description: string | null;
      committed_version: number | null;
      definition_json: {
        graph: Record<string, unknown>;
      };
    } & Record<string, unknown> = {
      ...mockData.flows.preChangeChecks,
      committed_version: committedVersion,
      definition_json: {
        graph: {
          nodes: [
            {
              id: 'start_1',
              type: 'start',
              name: 'Start',
              position_x: 100,
              position_y: 200,
            },
            {
              id: 'check-ssh',
              type: 'step',
              name: 'Check SSH',
              tags: { phase: 'PREPARE', kind: 'CHECK' },
              handler: 'probe.connectivity',
              params: {},
              position_x: 100,
              position_y: 300,
            },
            {
              id: 'terminal_success',
              type: 'terminal',
              name: 'End',
              position_x: 100,
              position_y: 400,
            },
          ],
          edges: [
            { id: 'e1', source: 'start_1', target: 'check-ssh', source_outcome: 'start' },
            {
              id: 'e2',
              source: 'check-ssh',
              target: 'terminal_success',
              source_outcome: 'success',
            },
          ],
        },
      },
    };

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          committed_version: committedVersion,
          draft_hash: 'mock-flow-hash',
          committed_hash: 'mock-flow-hash',
          draft_updated_at: null,
          is_dirty: false,
        }),
      });
    });

    await page.route('**/api/flows/*/commit', async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      committedVersion += 1;
      flowDetail = { ...flowDetail, committed_version: committedVersion };

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          version: committedVersion,
          message: 'Version 2',
          committed_at: '2026-01-10T12:05:00Z',
          warnings: [],
          git_push: null,
        }),
      });
    });

    await page.route('**/api/flows/*', async (route) => {
      const method = route.request().method();

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flowDetail),
        });
        return;
      }

      if (method === 'PUT') {
        const body = route.request().postDataJSON() as {
          name: string;
          description?: string;
          graph?: Record<string, unknown>;
        };

        flowDetail = {
          ...flowDetail,
          name: body.name,
          description: body.description ?? null,
          definition_json: {
            graph: body.graph ?? flowDetail.definition_json.graph,
          },
        };

        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flowDetail),
        });
        return;
      }

      await route.fallback();
    });

    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    await renameFlowFromHeader(page, 'Pre-Change Checks Committed');
    await page.getByRole('button', { name: 'Commit' }).click();
    await page.getByRole('button', { name: 'Commit v2' }).click();

    await expect(page).toHaveURL(/\/flows\/flow-1$/);
    // Exact names: the editor stays mounted until the lazy detail route
    // resolves, and its own "Edit Flow" heading and "Cancel edit" button
    // would otherwise satisfy these substring matches.
    await expect(page.getByRole('heading', { name: 'Flow', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('Pre-Change Checks Committed').first()).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('button', { name: 'Commit' })).not.toBeVisible();
    await expect(page.getByText('Discard unsaved changes?')).not.toBeVisible();
  });

  // "Cancel edit" is a second way out of the editor alongside the back link,
  // and it deliberately does NOT bypass the unsaved-changes blocker. Both
  // halves need pinning: that the clean path actually leaves, and that the
  // dirty path cannot leave without the user saying so.
  // A save that fails must stay dirty. The editor marks its draft clean once
  // the page's save resolves, so a swallowed error would disable Save Draft
  // and disarm the navigate-away guard while nothing had been persisted.
  test('a failed draft save leaves the editor dirty', async ({ page }) => {
    await openFlowEditor(page);

    await page.route(/\/api\/flows\/flow-1(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'PUT') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Storage is unavailable' }),
      });
    });

    await renameFlowFromHeader(page, 'Pre-Change Checks Renamed');

    const saveDraft = page.getByRole('button', { name: 'Save Draft' });
    await expect(saveDraft).toBeEnabled();
    await saveDraft.click();

    // Reported twice on purpose: the page's banner, and the toolbar's toast
    // now that the save rejects instead of resolving quietly.
    await expect(page.getByText(/Storage is unavailable/).first()).toBeVisible({ timeout: 15000 });
    // Still dirty: the edit is still unsaved, so both the button and the
    // unsaved-changes guard have to stay live.
    await expect(saveDraft).toBeEnabled();

    await page.getByRole('link', { name: 'Back to Flow detail' }).click();
    await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });
  });

  test('Cancel edit leaves a clean flow editor for the flow detail page', async ({ page }) => {
    await openFlowEditor(page);

    await page.getByRole('button', { name: 'Cancel edit' }).click();

    await expect(page).toHaveURL(/\/flows\/flow-1$/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
  });

  test('Cancel edit keeps a dirty flow editor open until the user discards', async ({ page }) => {
    await openFlowEditor(page);

    await renameFlowFromHeader(page, 'Pre-Change Checks Updated');

    await page.getByRole('button', { name: 'Cancel edit' }).click();

    await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });
    await page.getByRole('button', { name: 'Stay on page' }).click();
    // Staying means staying: still in the editor, still on the edit URL.
    await expect(page).toHaveURL(/\/flows\/flow-1\/edit$/);
    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible();

    await page.getByRole('button', { name: 'Cancel edit' }).click();
    await page.getByRole('button', { name: 'Discard changes' }).click();
    await expect(page).toHaveURL(/\/flows\/flow-1$/);
  });

  test('Cancel edit returns a new flow editor to the flow list', async ({ page }) => {
    await openFlowsPage(page);
    await page.getByRole('button', { name: '+ New Flow' }).click();
    await expect(page.getByRole('heading', { name: 'New Flow' })).toBeVisible({ timeout: 15000 });

    await page.getByRole('button', { name: 'Cancel edit' }).click();

    // A new flow has no detail page to fall back to.
    await expect(page).toHaveURL(/\/flows$/);
  });

  test('can delete a flow', async ({ page }) => {
    await openFlowsPage(page);

    // Find RowActions menu for a flow and click Delete
    const flowRow = page.locator('table tbody tr').filter({ hasText: 'Post-Change Verification' });
    await flowRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Delete' }).click();

    // Confirm deletion dialog
    await page.getByRole('button', { name: 'Delete' }).click();

    // The flow should be removed from the list
    await expect(page.getByText('Post-Change Verification')).not.toBeVisible();
  });
});

test.describe('Flow Detail — notification assignments', () => {
  const SUBSCRIPTION = {
    id: 'sub-1',
    flow_id: 'flow-1',
    destination_id: 'dest-1',
    event: 'run.failed',
    enabled: true,
    filters_json: {},
    created_at: '2026-01-11T09:00:00Z',
    destination_name: 'Ops Slack',
    destination_type: 'slack',
  };

  test('recovers notification assignments after a failed load is retried', async ({ page }) => {
    await setupApiMocks(page, { flows: [mockData.flows.preChangeChecks] });

    // 404 is the failure that actually bites here — the flow renders while its
    // org-scoped sub-resources refuse — and a 4xx is not auto-retried, so the
    // error state is reached without waiting out the backoff ladder.
    let failing = true;
    await page.route('**/api/flows/*/notifications/subscriptions', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      if (failing) {
        await route.fulfill({ status: 404, json: { detail: 'Flow not found' } });
      } else {
        await route.fulfill({ status: 200, json: [SUBSCRIPTION] });
      }
    });

    await page.goto('/flows/flow-1');
    await page.getByRole('tab', { name: /Configuration/ }).click();

    // The failure names its cause rather than a bare "failed to load", and the
    // tab withholds a count instead of claiming zero assignments.
    await expect(page.getByText(/Failed to load notification assignments/)).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('tab', { name: /Configuration \(/ })).toHaveCount(0);

    failing = false;
    await page.getByRole('button', { name: 'Retry' }).click();

    await expect(page.getByRole('link', { name: 'Ops Slack' })).toBeVisible();
    await expect(page.getByText('run.failed')).toBeVisible();
    await expect(page.getByText(/Failed to load notification assignments/)).toHaveCount(0);
  });
});

test.describe('Flow Detail — soft-deleted flow', () => {
  const DELETED_FLOW = {
    ...mockData.flows.preChangeChecks,
    deleted_at: '2026-01-12T09:00:00Z',
  };

  const ATTACHMENT = {
    id: 'att-deleted-1',
    flow_id: DELETED_FLOW.id,
    filename: 'backup.py',
    size_bytes: 15,
    content_hash: 'hash-backup',
    created_at: '2026-01-11T09:00:00Z',
    created_by: 'dev',
  };

  test('serves the Files tab for a soft-deleted flow', async ({ page }) => {
    // The detail page loads deleted flows on purpose so they can be reviewed
    // and restored, and soft delete keeps the attachment rows — so the flow's
    // sub-resources answer here exactly as they do for a live flow.
    await setupApiMocks(page, { flows: [DELETED_FLOW] });
    await page.route('**/api/flows/*/attachments', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: [ATTACHMENT] });
    });

    await page.goto(`/flows/${DELETED_FLOW.id}`);
    await page.getByRole('tab', { name: /Files/ }).click();

    await expect(page.getByText('Failed to load files.')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'backup.py', exact: true })).toBeVisible();
    // The count only appears once the request actually resolved.
    await expect(page.getByRole('tab', { name: 'Files (1)' })).toBeVisible();
  });
});

test.describe("Flow Detail — actions follow the caller's permissions", () => {
  const DELETED_FLOW = {
    ...mockData.flows.preChangeChecks,
    deleted_at: '2026-01-12T09:00:00Z',
  };

  /** Deny the given routes; every other route stays allowed (the mock fails open). */
  async function denyRoutes(page: Page, items: { method: string; path: string; policy: string }[]) {
    const denied: CapabilityItem[] = items.map((item) => ({
      ...item,
      allowed: false,
      scope: 'org',
    }));
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: { items: denied } });
    });
  }

  test('an editor gets Edit, Duplicate and Delete', async ({ page }) => {
    await setupApiMocks(page, { flows: [mockData.flows.preChangeChecks] });
    await page.goto('/flows/flow-1');
    for (const name of ['Edit', 'Duplicate', 'Delete']) {
      await expect(page.getByRole('button', { name, exact: true })).toBeEnabled({
        timeout: 15000,
      });
    }
  });

  test('an operator sees Edit, Duplicate and Delete locked but can still run the flow', async ({
    page,
  }) => {
    await setupApiMocks(page, { flows: [mockData.flows.preChangeChecks] });
    await denyRoutes(page, [
      { method: 'PUT', path: '/flows/{flow_id}', policy: 'editor' },
      { method: 'POST', path: '/flows/{flow_id}/duplicate', policy: 'editor' },
      { method: 'DELETE', path: '/flows/{flow_id}', policy: 'editor' },
    ]);
    await page.goto('/flows/flow-1');

    for (const name of ['Edit', 'Duplicate', 'Delete']) {
      await expect(page.getByRole('button', { name, exact: true })).toBeDisabled({
        timeout: 15000,
      });
    }
    await expect(page.getByRole('button', { name: 'Run', exact: true })).toBeEnabled();
    // A disabled button takes no pointer events; its wrapper drives the tooltip.
    await page.getByRole('button', { name: 'Edit', exact: true }).locator('..').hover();
    await expect(page.getByRole('tooltip')).toHaveText(
      'Requires the “editor” role in this organization.',
    );
  });

  test('on a deleted flow, Restore asks for editor and Permanently Delete for admin', async ({
    page,
  }) => {
    await setupApiMocks(page, { flows: [DELETED_FLOW] });
    await denyRoutes(page, [
      { method: 'POST', path: '/flows/{flow_id}/restore', policy: 'editor' },
      { method: 'DELETE', path: '/flows/{flow_id}/permanent', policy: 'admin' },
    ]);
    await page.goto(`/flows/${DELETED_FLOW.id}`);

    const restore = page.getByRole('button', { name: 'Restore', exact: true });
    const purge = page.getByRole('button', { name: 'Permanently Delete', exact: true });
    await expect(restore).toBeDisabled({ timeout: 15000 });
    await expect(purge).toBeDisabled();
    await purge.locator('..').hover();
    await expect(page.getByRole('tooltip')).toHaveText(
      'Requires the “admin” role in this organization.',
    );
  });
});
