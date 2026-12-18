// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step-tag suggestions in the node editor.
 *
 * The suggestions must actually surface: as a list under the input while the
 * author types (not only as a hint sentence), drawn from the org's saved flows
 * and from the other steps of the graph being edited, and refreshed after a
 * save so a tag written a moment ago is on offer straight away.
 */
import { test, expect } from './fixtures/base';
import type { Locator, Page } from '@playwright/test';
import { openStepSection } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

const STEP_TAG_KEYS = {
  keys: [
    {
      key: 'phase',
      builtin: true,
      values: ['PREPARE', 'IMPLEMENTATION', 'VERIFY', 'CLEANUP'],
    },
    { key: 'kind', builtin: true, values: ['CHECK', 'ACTION', 'WAIT', 'TRANSFER', 'EXECUTE'] },
    { key: 'env', builtin: false, values: ['prod', 'staging'] },
  ],
};

type SavedGraph = {
  nodes?: Array<{ id: string; tags?: Record<string, string> }>;
};

async function openFlowsPage(page: Page) {
  await page.goto('/flows?view=table');
  await page.waitForURL('**/flows?view=table');
  await page.waitForSelector('text=Loading flows...', { state: 'detached' });
  await expect(page.getByRole('heading', { name: 'Flows', exact: true })).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByRole('table')).toBeVisible({ timeout: 15000 });
}

/**
 * The chip for `key=value` inside the tags editor. The same tag is also drawn
 * on the canvas node, so a bare text lookup would be ambiguous.
 */
function tagChip(page: Page, key: string, value: string) {
  return page.locator('#step-tags').locator('xpath=..').locator(`[data-tag="${key}=${value}"]`);
}

async function openStepEditor(page: Page, nodeName: string) {
  const node = page.getByRole('application').getByText(nodeName).first();
  await expect(node).toBeVisible({ timeout: 15000 });
  const editButton = page.getByRole('button', { name: 'Edit node' });
  await expect(async () => {
    await node.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
  // Tags live in the Step card.
  await openStepSection(page, 'Step');
}

/**
 * Paste `text` into the input the way the clipboard would: the chip input
 * reads the event's clipboard data, so the keyboard shortcut alone (whose
 * clipboard the browser under test does not hold) would not do.
 */
async function pasteInto(input: Locator, text: string) {
  await input.evaluate((element, value) => {
    const data = new DataTransfer();
    data.setData('text', value);
    element.dispatchEvent(
      new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }),
    );
  }, text);
}

/**
 * Mock the editor's routes for a flow of two steps, B already tagged
 * `team=net` and `constructor=acme`. Returns counters for the suggestion
 * requests and the graphs PUT back on save.
 */
async function mockTaggedFlow(page: Page) {
  const state = { suggestionRequests: 0, savedGraphs: [] as SavedGraph[] };

  let flowDetail: Record<string, unknown> = {
    ...mockData.flows.preChangeChecks,
    definition_json: {
      graph: {
        nodes: [
          { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
          {
            id: 'step_a',
            type: 'step',
            name: 'Step A',
            handler: 'probe.connectivity',
            position_x: 100,
            position_y: 240,
          },
          {
            id: 'step_b',
            type: 'step',
            name: 'Step B',
            handler: 'probe.connectivity',
            tags: { team: 'net', constructor: 'acme' },
            position_x: 100,
            position_y: 380,
          },
        ],
        edges: [
          { id: 'e1', source: 'start_1', target: 'step_a', source_outcome: 'start' },
          { id: 'e2', source: 'step_a', target: 'step_b', source_outcome: 'success' },
        ],
      },
    },
  };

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

  await page.route('**/api/flows/step-tag-keys', async (route) => {
    state.suggestionRequests += 1;
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(STEP_TAG_KEYS),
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
        const body = route.request().postDataJSON() as { graph?: SavedGraph };
        state.savedGraphs.push(body.graph ?? {});
        flowDetail = {
          ...flowDetail,
          definition_json: {
            graph:
              (body.graph as Record<string, unknown>) ??
              (flowDetail.definition_json as { graph: Record<string, unknown> }).graph,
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

  return state;
}

test.describe('Step tag suggestions', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
    await openFlowsPage(page);
  });

  test('keys from the org complete while typing, then their values', async ({ page }) => {
    await mockTaggedFlow(page);
    await openStepEditor(page, 'Step A');

    const tags = page.locator('#step-tags');
    const listbox = page.getByRole('listbox', { name: 'Suggestions' });

    await tags.fill('e');
    await expect(listbox).toBeVisible();
    await expect(listbox.getByRole('option')).toHaveText(['env=']);

    // Taking a key fills it in and moves on to its values.
    await tags.press('ArrowDown');
    await tags.press('Enter');
    await expect(tags).toHaveValue('env=');
    await expect(listbox.getByRole('option')).toHaveText(['env=prod', 'env=staging']);

    // Taking a value commits the pair as a chip.
    await tags.press('ArrowDown');
    await tags.press('Enter');
    await expect(tags).toHaveValue('');
    await expect(listbox).toHaveCount(0);
    await expect(tagChip(page, 'env', 'prod')).toBeVisible();
  });

  test('the other steps of the graph suggest their tags, saved or not', async ({ page }) => {
    await mockTaggedFlow(page);
    await openStepEditor(page, 'Step A');

    const tags = page.locator('#step-tags');
    const listbox = page.getByRole('listbox', { name: 'Suggestions' });

    // The server never returned `team`; it comes from Step B in the canvas.
    await tags.fill('t');
    await expect(listbox.getByRole('option')).toHaveText(['team=']);

    // A key named like a property every object inherits is a key like any
    // other: not "already present" on the untagged step, not a builtin.
    await tags.fill('c');
    await expect(listbox.getByRole('option')).toHaveText(['constructor=']);

    await tags.fill('team=');
    await expect(listbox.getByRole('option')).toHaveText(['team=net']);

    // A click takes a suggestion too, and the blur it would cause must not
    // commit the half-typed text first.
    await listbox.getByRole('option', { name: 'team=net' }).click();
    await expect(tagChip(page, 'team', 'net')).toBeVisible();
  });

  test('saving a draft refreshes the suggestions', async ({ page }) => {
    const state = await mockTaggedFlow(page);
    await openStepEditor(page, 'Step A');

    await expect.poll(() => state.suggestionRequests).toBeGreaterThan(0);
    const before = state.suggestionRequests;

    const tags = page.locator('#step-tags');
    await tags.fill('owner=core');
    await tags.press('Enter');

    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect.poll(() => state.savedGraphs.length, { timeout: 15000 }).toBe(1);
    expect(state.savedGraphs[0].nodes?.find((node) => node.id === 'step_a')?.tags).toEqual({
      owner: 'core',
    });

    // The save invalidates the cached answer: a fresh request follows the PUT.
    await expect.poll(() => state.suggestionRequests, { timeout: 15000 }).toBeGreaterThan(before);
  });

  test('Escape closes the list and a typed pair still commits', async ({ page }) => {
    await mockTaggedFlow(page);
    await openStepEditor(page, 'Step A');

    const tags = page.locator('#step-tags');
    const listbox = page.getByRole('listbox', { name: 'Suggestions' });

    await tags.fill('p');
    await expect(listbox).toBeVisible();
    await tags.press('Escape');
    await expect(listbox).toHaveCount(0);
    // The editor itself stays open: the first Escape only took the list.
    await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible();
    await expect(tags).toHaveValue('p');

    await tags.fill('');
    await tags.fill('stage=rollout');
    await tags.press('Enter');
    await expect(tags).toHaveValue('');
    await expect(tagChip(page, 'stage', 'rollout')).toBeVisible();
  });
});

/**
 * The chip input takes a pasted list too. Each pasted pair is checked
 * against the chips before it — the pasted ones included — so neither a
 * duplicate key nor the cap can slip through inside one paste.
 */
test.describe('Step tag paste', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
    await openFlowsPage(page);
  });

  test('pasted pairs are checked against each other and against the cap', async ({ page }) => {
    await mockTaggedFlow(page);
    await openStepEditor(page, 'Step A');

    const tags = page.locator('#step-tags');
    const chips = tags.locator('xpath=..').locator('[data-tag]');

    // The second pair repeats the first's key: it stays in the slot with the
    // duplicate-key message rather than silently replacing the first.
    await pasteInto(tags, 'team=net, team=core');
    await expect(chips).toHaveCount(1);
    await expect(tagChip(page, 'team', 'net')).toBeVisible();
    await expect(tags).toHaveValue('team=core');
    await expect(page.getByText(/already set/)).toBeVisible();

    // Thirteen pairs into an empty field: twelve land, the last is refused.
    await page.getByRole('button', { name: 'Remove team=net' }).click();
    await tags.fill('');
    await expect(chips).toHaveCount(0);
    const thirteen = Array.from(
      { length: 13 },
      (_, i) => `k${String(i + 1).padStart(2, '0')}=v`,
    ).join(', ');
    await pasteInto(tags, thirteen);
    await expect(chips).toHaveCount(12);
    await expect(tags).toHaveValue('k13=v');
    await expect(page.getByText('A step may carry at most 12 tags')).toBeVisible();
  });
});
