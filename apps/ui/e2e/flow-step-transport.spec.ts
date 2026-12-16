// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { getGraphEditorRegion } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

/** A step's device-transport override, and the step that has none. */
interface SavedNode {
  id: string;
  transport?: string | null;
}

const FLOW_ID = mockData.flows.preChangeChecks.id;

async function openFlowWithStep(
  page: Page,
  stepTransport?: string,
  pluginsFail = false,
): Promise<SavedNode[][]> {
  await setupApiMocks(page);

  // Two device-transport plugins installed beside netmiko.
  await page.route('**/api/settings/plugins', (route) =>
    pluginsFail
      ? route.fulfill({ status: 500, json: { detail: 'boom' } })
      : route.fulfill({
          status: 200,
          json: {
            groups: [
              {
                group: 'hegemony.device_transports',
                label: 'Device transports',
                plugins: [],
                types: [
                  { type_name: 'netmiko', display_name: 'Netmiko' },
                  { type_name: 'asyncssh', display_name: 'Asyncssh' },
                  { type_name: 'scrapli', display_name: 'Scrapli' },
                ],
              },
            ],
          },
        }),
  );

  const saved: SavedNode[][] = [];
  let graph = {
    nodes: [
      { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
      {
        id: 'show-step',
        type: 'step',
        name: 'Show Version',
        tags: {},
        handler: 'netcli.collect_evidence',
        params: { commands: ['show version'] },
        ...(stepTransport && { transport: stepTransport }),
        position_x: 100,
        position_y: 240,
      },
      { id: 'end', type: 'terminal', name: 'End', position_x: 100, position_y: 380 },
    ],
    edges: [
      { id: 'e1', source: 'start_1', target: 'show-step', source_outcome: 'start' },
      { id: 'e2', source: 'show-step', target: 'end', source_outcome: 'success' },
    ],
  };
  await page.route(new RegExp(`/api/flows/${FLOW_ID}(\\?.*)?$`), async (route) => {
    const method = route.request().method();
    if (method === 'PUT') {
      const body = route.request().postDataJSON() as { graph: typeof graph };
      saved.push(body.graph.nodes as SavedNode[]);
      graph = body.graph;
    } else if (method !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: { ...mockData.flows.preChangeChecks, definition_json: { graph } },
    });
  });

  await page.goto(`/flows/${FLOW_ID}/edit`);
  const node = page.getByRole('application').getByText('Show Version').first();
  await expect(node).toBeVisible({ timeout: 30000 });
  await node.click({ force: true });
  await page.getByRole('button', { name: 'Edit node' }).click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
  await getGraphEditorRegion(page)
    .getByRole('tabpanel', { name: 'General' })
    .getByRole('button', { name: 'Advanced Options' })
    .click();
  return saved;
}

function transportSelect(page: Page) {
  return getGraphEditorRegion(page).getByRole('combobox', { name: 'Device Transport' });
}

test.describe('@smoke Step device transport', () => {
  test('a step without an override keeps each device transport', async ({ page }) => {
    await openFlowWithStep(page);
    await expect(transportSelect(page)).toHaveText("Use each device's transport");
  });

  test('a failed plugin list says only netmiko is offered', async ({ page }) => {
    await openFlowWithStep(page, undefined, true);
    await expect(
      getGraphEditorRegion(page).getByRole('alert').filter({ hasText: 'only netmiko is offered' }),
    ).toBeVisible();
  });

  test('picking a transport saves it on the step', async ({ page }) => {
    const saved = await openFlowWithStep(page);

    await transportSelect(page).click();
    await page.getByRole('option', { name: 'asyncssh' }).click();
    await page.getByRole('button', { name: 'Save Draft' }).click();

    await expect.poll(() => saved.length, { timeout: 15000 }).toBeGreaterThan(0);
    expect(saved[0].find((n) => n.id === 'show-step')?.transport).toBe('asyncssh');
  });

  test('clearing a saved override drops it from the step', async ({ page }) => {
    const saved = await openFlowWithStep(page, 'scrapli');
    await expect(transportSelect(page)).toHaveText('scrapli');

    await transportSelect(page).click();
    await page.getByRole('option', { name: "Use each device's transport" }).click();
    await page.getByRole('button', { name: 'Save Draft' }).click();

    await expect.poll(() => saved.length, { timeout: 15000 }).toBeGreaterThan(0);
    expect(saved[0].find((n) => n.id === 'show-step')).not.toHaveProperty('transport');
  });
});
