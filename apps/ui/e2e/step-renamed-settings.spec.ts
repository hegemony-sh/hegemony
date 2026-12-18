// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step settings a handler has renamed. Its config schema lists a field's
 * earlier names in `x_legacy_keys` (general.sleep's `duration_seconds` was
 * `seconds`), and the step editor shows a value stored under one of them in
 * the field. Once the field is changed or cleared, the step must carry the
 * current name only: an old value left behind would come back when the field
 * is cleared, and the handler would read it again.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { getGraphEditorRegion, openStepHandlerTab } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

type SavedGraphNode = { id: string; params?: Record<string, unknown> } & Record<string, unknown>;
type SavedFlowRequest = { graph?: { nodes?: SavedGraphNode[] } } & Record<string, unknown>;

/** Open the editor on a flow whose sleep step stores its duration as `seconds`. */
async function openSleepStepHandler(page: Page, onSave: (request: SavedFlowRequest) => void) {
  const flow = {
    ...mockData.flows.preChangeChecks,
    definition_json: {
      graph: {
        nodes: [
          { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 200 },
          {
            id: 'settle',
            type: 'step',
            name: 'Let It Settle',
            handler: 'general.sleep',
            params: { seconds: 45 },
            position_x: 100,
            position_y: 320,
          },
          { id: 'end', type: 'terminal', name: 'End', position_x: 100, position_y: 460 },
        ],
        edges: [
          { id: 'e1', source: 'start_1', target: 'settle', source_outcome: 'start' },
          { id: 'e2', source: 'settle', target: 'end', source_outcome: 'success' },
        ],
      },
    },
  };
  await setupApiMocks(page);

  await page.route('**/api/flows/*/versioning-info', async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        committed_version: 1,
        draft_hash: null,
        committed_hash: 'abc123',
        draft_updated_at: null,
        is_dirty: false,
      },
    });
  });

  await page.route(
    /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
    async (route) => {
      const method = route.request().method();
      if (method === 'PUT') {
        onSave(route.request().postDataJSON() as SavedFlowRequest);
        await route.fulfill({ status: 200, json: flow });
        return;
      }
      if (method !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: flow });
    },
  );

  await page.goto('/flows/flow-1/edit');
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

  const node = page.getByRole('application').getByText('Let It Settle').first();
  await expect(node).toBeVisible({ timeout: 15000 });
  const editButton = page.getByRole('button', { name: 'Edit node' });
  await expect(async () => {
    await node.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
  await openStepHandlerTab(page);

  return getGraphEditorRegion(page)
    .getByRole('region', { name: 'Handler', exact: true })
    .getByLabel('Duration (seconds)');
}

async function saveAndReadSleepParams(page: Page, saved: () => SavedFlowRequest | null) {
  await page.getByRole('button', { name: 'Save Draft' }).click();
  await expect.poll(() => saved() !== null, { timeout: 10000 }).toBe(true);
  return saved()?.graph?.nodes?.find((candidate) => candidate.id === 'settle')?.params;
}

test.describe('Renamed step settings', () => {
  test('changing a value stored under an earlier name stores it under the current one', async ({
    page,
  }) => {
    let saved: SavedFlowRequest | null = null;
    const duration = await openSleepStepHandler(page, (request) => {
      saved = request;
    });
    await expect(duration).toHaveValue('45');

    await duration.fill('60');
    await duration.blur();

    expect(await saveAndReadSleepParams(page, () => saved)).toEqual({ duration_seconds: 60 });
  });

  test('clearing the field does not bring the earlier value back', async ({ page }) => {
    let saved: SavedFlowRequest | null = null;
    const duration = await openSleepStepHandler(page, (request) => {
      saved = request;
    });
    await expect(duration).toHaveValue('45');

    await duration.fill('');
    await duration.blur();

    // The field falls back to the handler's default, not the old 45.
    await expect(duration).toHaveValue('30');
    const params = await saveAndReadSleepParams(page, () => saved);
    expect(params ?? {}).not.toHaveProperty('seconds');
    expect(params ?? {}).not.toHaveProperty('duration_seconds');
  });
});
