// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A step in a for-each loop targets one device of a role per pass: the
 * target picker's "Devices of <role>" value turns the role selector into a
 * `role_member` selector, which the worker narrows to the devices the value
 * names when the step runs.
 */

import { expect, type Page } from '@playwright/test';

import type { FlowGraphDefinition } from '../src/api/contract';
import { test } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import {
  createDeviceFieldInterface,
  createFlow,
  createFlowDefinitionJson,
} from './mocks/factories';
import { openStepSection } from './helpers/graph-editor';

const FLOW_ID = 'flow-rolling-change';

const ROLLING_CHANGE_NODES: FlowGraphDefinition['nodes'] = [
  { id: 'start', type: 'start', name: 'Start', position_x: 0, position_y: 160 },
  {
    id: 'each_switch',
    type: 'loop',
    name: 'Each switch',
    loop_mode: 'for_each',
    items_expr: "targets.switches | map(attribute='name') | list",
    position_x: 200,
    position_y: 40,
    width: 520,
    height: 260,
  },
  {
    id: 'change',
    type: 'step',
    name: 'Apply config',
    handler: 'netcli.execute',
    scope_id: 'each_switch',
    position_x: 40,
    position_y: 100,
    target_selectors: [{ type: 'role', role: 'switches' }],
    params: { commands: ['show version'] },
  },
  {
    id: 'loop_end',
    type: 'loop_end',
    name: 'Loop End',
    loop_ref: 'each_switch',
    scope_id: 'each_switch',
    position_x: 420,
    position_y: 120,
  },
  {
    id: 'end',
    type: 'terminal',
    name: 'Done',
    terminal_status: 'success',
    position_x: 820,
    position_y: 160,
  },
];

const EDGES: FlowGraphDefinition['edges'] = [
  { source: 'start', source_outcome: 'start', target: 'each_switch', type: 'execution' },
  { source: 'each_switch', source_outcome: 'iterate', target: 'change', type: 'execution' },
  { source: 'change', source_outcome: 'success', target: 'loop_end', type: 'execution' },
  { source: 'each_switch', source_outcome: 'done', target: 'end', type: 'execution' },
];

const graphNode = (page: Page, id: string) =>
  page.getByLabel('Graph', { exact: true }).locator(`.react-flow__node[data-id="${id}"]`);

async function openEditor(page: Page, nodes = ROLLING_CHANGE_NODES) {
  const { form, compiled_contract } = createDeviceFieldInterface({
    fieldId: 'switches',
    role: 'switches',
    label: 'Switches',
    multiple: true,
  });
  const flow = createFlow({
    id: FLOW_ID,
    name: 'Rolling Nexus change',
    definition_json: createFlowDefinitionJson({ graph: { nodes, edges: EDGES }, form }),
  });
  await setupApiMocks(page, { flows: [flow] });
  await page.route(new RegExp(`/api/flows/${FLOW_ID}(\\?.*)?$`), async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({ json: flow });
  });
  await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, (route) =>
    route.fulfill({ json: { graph: form, compiled_contract } }),
  );
  await page.goto(`/flows/${FLOW_ID}/edit`);
  await expect(graphNode(page, 'change')).toBeVisible({ timeout: 15000 });
  await graphNode(page, 'change').click({ position: { x: 30, y: 10 } });
  await page.getByRole('button', { name: 'Edit node' }).click();
  await openStepSection(page, 'Handler');
}

test.describe('step targets one device of a role per pass', () => {
  test('"Use loop item" narrows the role to {{ loop.item }} @smoke', async ({ page }) => {
    await openEditor(page);

    const device = page.getByLabel('Devices of switches');
    await expect(device).toHaveValue('');
    await expect(device).toHaveAttribute('placeholder', 'All devices of the role');

    await page.getByRole('button', { name: 'Use loop item' }).click();

    await expect(device).toHaveValue('{{ loop.item }}');
    await expect(
      page.getByText('Each run of this step targets only the switches devices this names.', {
        exact: false,
      }),
    ).toBeVisible();
    await expect(page.getByRole('button', { name: 'Use loop item' })).toHaveCount(0);

    // Clearing the value targets the whole role again.
    await device.fill('');
    await expect(page.getByRole('button', { name: 'Use loop item' })).toBeVisible();
  });

  test('a stored role_member selector shows its device value', async ({ page }) => {
    const nodes = ROLLING_CHANGE_NODES.map((node) =>
      node.id === 'change'
        ? {
            ...node,
            target_selectors: [
              { type: 'role_member', role: 'switches', device: '{{ loop.item }}' },
            ],
          }
        : node,
    ) as FlowGraphDefinition['nodes'];
    await openEditor(page, nodes);

    await expect(page.getByLabel('Devices of switches')).toHaveValue('{{ loop.item }}');
    await expect(page.getByRole('button', { name: 'switches', exact: true })).toBeVisible();
  });
});
