// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** Open the flow editor on one step's settings, and read what a save sends for them. */
import { expect } from '../fixtures/base';
import type { Locator, Page } from '@playwright/test';
import { setupApiMocks } from '../mocks/api';
import { mockData } from '../mocks/factories';
import { getGraphEditorRegion, openStepHandlerTab } from './graph-editor';

type SavedGraphNode = { id: string; params?: Record<string, unknown> } & Record<string, unknown>;
type SavedFlowRequest = { graph?: { nodes?: SavedGraphNode[] } } & Record<string, unknown>;

export interface OpenStepSettings {
  /** The step panel's Handler card, which holds the settings. */
  handlerCard: Locator;
  /** Save the draft and return the step's params from the request. */
  saveAndReadParams: () => Promise<Record<string, unknown> | undefined>;
}

/** Open the editor on a flow with one step that stores `params`. */
export async function openStepSettings(
  page: Page,
  handler: string,
  params: Record<string, unknown>,
): Promise<OpenStepSettings> {
  const stepName = 'Step Under Test';
  let saved: SavedFlowRequest | null = null;
  const flow = {
    ...mockData.flows.preChangeChecks,
    definition_json: {
      graph: {
        nodes: [
          { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 200 },
          {
            id: 'tested',
            type: 'step',
            name: stepName,
            handler,
            params,
            position_x: 100,
            position_y: 320,
          },
          { id: 'end', type: 'terminal', name: 'End', position_x: 100, position_y: 460 },
        ],
        edges: [
          { id: 'e1', source: 'start_1', target: 'tested', source_outcome: 'start' },
          { id: 'e2', source: 'tested', target: 'end', source_outcome: 'success' },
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
        saved = route.request().postDataJSON() as SavedFlowRequest;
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

  const node = page.getByRole('application').getByText(stepName).first();
  await expect(node).toBeVisible({ timeout: 15000 });
  const editButton = page.getByRole('button', { name: 'Edit node' });
  await expect(async () => {
    await node.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
  await openStepHandlerTab(page);

  return {
    handlerCard: getGraphEditorRegion(page).getByRole('region', { name: 'Handler', exact: true }),
    saveAndReadParams: async () => {
      await page.getByRole('button', { name: 'Save Draft' }).click();
      await expect.poll(() => saved !== null, { timeout: 10000 }).toBe(true);
      return saved?.graph?.nodes?.find((candidate) => candidate.id === 'tested')?.params;
    },
  };
}
