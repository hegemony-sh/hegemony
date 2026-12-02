// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Locator, Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow, createFlowDefinitionJson } from './mocks/factories';
import type { FlowGraphDefinition } from '../src/api/contract';

const FLOW_ID = 'flow-group-drag';
const graph = (page: Page) => page.getByLabel('Graph', { exact: true });
const node = (page: Page, id: string) => graph(page).locator(`.react-flow__node[data-id="${id}"]`);

async function screenPoint(page: Page, x: number, y: number) {
  return graph(page)
    .locator('.react-flow__viewport')
    .evaluate(
      (el, point) => {
        const matrix = new DOMMatrix(getComputedStyle(el).transform);
        const bounds = el.closest('.react-flow')!.getBoundingClientRect();
        return {
          x: bounds.x + matrix.e + point.x * matrix.a,
          y: bounds.y + matrix.f + point.y * matrix.d,
          tolerance: 8 * matrix.a + 2, // Half of the 15-unit snap grid, plus rounding.
        };
      },
      { x, y },
    );
}

async function expectPosition(
  locator: Locator,
  point: { x: number; y: number; tolerance: number },
) {
  await expect(async () => {
    const box = await locator.boundingBox();
    expect(box).not.toBeNull();
    expect(Math.abs(box!.x - point.x)).toBeLessThan(point.tolerance);
    expect(Math.abs(box!.y - point.y)).toBeLessThan(point.tolerance);
  }).toPass({ timeout: 3000 });
}

// Check the node while the mouse is down as well as after dropping it: a
// correct final position alone misses the cursor offset on the second drag.
async function dragNode(page: Page, locator: Locator, x: number, y: number) {
  const box = (await locator.boundingBox())!;
  const target = await screenPoint(page, x, y);
  const grab = { x: box.width / 2, y: box.height / 2 };
  await page.mouse.move(box.x + grab.x, box.y + grab.y);
  await page.mouse.down();
  await page.mouse.move(box.x + grab.x + 2, box.y + grab.y, { steps: 2 });
  await page.mouse.move(target.x + grab.x, target.y + grab.y, { steps: 12 });
  await expectPosition(locator, target);
  await page.mouse.up();
  await expectPosition(locator, target);
}

async function openEditor(
  page: Page,
  nodes: FlowGraphDefinition['nodes'],
  annotations?: FlowGraphDefinition['annotations'],
  edges: FlowGraphDefinition['edges'] = [],
) {
  const flow = createFlow({
    id: FLOW_ID,
    name: 'Group drag regression',
    definition_json: createFlowDefinitionJson({ graph: { nodes, edges, annotations } }),
  });
  await setupApiMocks(page, { flows: [flow] });
  // Persist the actual save payload so reloading exercises the same ordering.
  let current = flow;
  let saved: FlowGraphDefinition | undefined;
  await page.route(new RegExp(`/api/flows/${FLOW_ID}(\\?.*)?$`), async (route) => {
    if (route.request().method() === 'PUT') {
      saved = route.request().postDataJSON().graph;
      current = { ...current, definition_json: { ...current.definition_json, graph: saved! } };
    } else if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({ json: current });
  });
  await page.goto(`/flows/${FLOW_ID}/edit`);
  await expect(node(page, 'end')).toBeVisible({ timeout: 15000 });
  return () => saved;
}

const terminals: FlowGraphDefinition['nodes'] = [
  { id: 'start', type: 'start', name: 'Start', position_x: 0, position_y: 0 },
  {
    id: 'end',
    type: 'terminal',
    name: 'End',
    terminal_status: 'success',
    position_x: 900,
    position_y: 500,
  },
];

test('existing node stays under the cursor when dropped into a new resized group and dragged again', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1600, height: 1000 });
  const saved = await openEditor(page, terminals);
  const warnings: string[] = [];
  page.on('console', (message) => {
    if (message.text().includes('Parent node')) warnings.push(message.text());
  });

  // Add through the palette's native drop path, at a non-zero canvas origin.
  const transfer = await page.evaluateHandle(() => new DataTransfer());
  await page.getByRole('button', { name: 'Add Node' }).click();
  await page
    .getByRole('menuitem', { name: 'Group', exact: true })
    .dispatchEvent('dragstart', { dataTransfer: transfer });
  const drop = await screenPoint(page, 350, 120);
  await graph(page).locator('.react-flow__pane').dispatchEvent('drop', {
    dataTransfer: transfer,
    clientX: drop.x,
    clientY: drop.y,
  });
  const group = graph(page).locator('.react-flow__node-groupNode');
  await expect(group).toBeVisible();
  const groupId = (await group.getAttribute('data-id'))!;
  await group.getByText('Group', { exact: true }).click();
  const handle = group.locator('.react-flow__resize-control.handle.bottom.right');
  const handleBox = (await handle.boundingBox())!;
  const bigger = await screenPoint(page, 850, 470);
  await page.mouse.move(handleBox.x + handleBox.width / 2, handleBox.y + handleBox.height / 2);
  await page.mouse.down();
  await page.mouse.move(bigger.x, bigger.y, { steps: 10 });
  await page.mouse.up();
  const groupBox = (await group.boundingBox())!;
  const origin = await screenPoint(page, 350, 120);
  expect(groupBox.width).toBeGreaterThan((bigger.x - origin.x) * 0.9);

  await dragNode(page, node(page, 'end'), 420, 240);
  await dragNode(page, node(page, 'end'), 480, 285);
  await page.getByRole('button', { name: 'Save Draft' }).click();
  await expect.poll(() => saved()?.nodes.find((n) => n.id === 'end')?.scope_id).toBe(groupId);
  const persisted = saved()!.nodes.find((n) => n.id === 'end')!;
  const persistedGroup = saved()!.nodes.find((n) => n.id === groupId)!;
  expect(Math.abs(persisted.position_x + persistedGroup.position_x - 480)).toBeLessThan(8);
  expect(Math.abs(persisted.position_y + persistedGroup.position_y - 285)).toBeLessThan(8);

  await page.reload();
  await expect(node(page, 'end')).toBeVisible({ timeout: 15000 });
  await expectPosition(node(page, 'end'), await screenPoint(page, 480, 285));
  // Detach and drag once more; coordinates must return to canvas space.
  await dragNode(page, node(page, 'end'), 150, 240);
  await dragNode(page, node(page, 'end'), 180, 285);
  await page.getByRole('button', { name: 'Save Draft' }).click();
  await expect.poll(() => saved()?.nodes.find((n) => n.id === 'end')?.scope_id).toBeUndefined();
  expect(warnings).toEqual([]);
});

test('loads child-first nested groups and reparents a child to the outer group without jumping', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1600, height: 1000 });
  const warnings: string[] = [];
  page.on('console', (message) => {
    if (message.text().includes('Parent node')) warnings.push(message.text());
  });
  const saved = await openEditor(page, [
    terminals[0],
    { ...terminals[1], scope_id: 'inner', position_x: 60, position_y: 75 },
    {
      id: 'inner',
      type: 'group',
      name: 'Inner',
      scope_id: 'outer',
      position_x: 60,
      position_y: 90,
      width: 300,
      height: 240,
    },
    {
      id: 'outer',
      type: 'group',
      name: 'Outer',
      position_x: 300,
      position_y: 150,
      width: 600,
      height: 450,
    },
  ]);
  await expectPosition(node(page, 'end'), await screenPoint(page, 420, 315));
  await dragNode(page, node(page, 'end'), 450, 345);
  await dragNode(page, node(page, 'end'), 750, 450);
  await page.getByRole('button', { name: 'Save Draft' }).click();
  await expect.poll(() => saved()?.nodes.find((n) => n.id === 'end')?.scope_id).toBe('outer');
  expect(saved()!.nodes.find((n) => n.id === 'end')).toMatchObject({
    position_x: 450,
    position_y: 300,
  });
  expect(warnings).toEqual([]);
});

async function dropPaletteNode(page: Page, name: string, x: number, y: number) {
  const transfer = await page.evaluateHandle(() => new DataTransfer());
  await page.getByRole('button', { name: 'Add Node' }).click();
  await page
    .getByRole('menuitem', { name, exact: true })
    .dispatchEvent('dragstart', { dataTransfer: transfer });
  const drop = await screenPoint(page, x, y);
  // Exercise the native canvas drop handler with the palette drag payload.
  await graph(page).locator('.react-flow__pane').dispatchEvent('drop', {
    dataTransfer: transfer,
    clientX: drop.x,
    clientY: drop.y,
  });
  if (name === 'Step') {
    // A new step opens its editor in the handler browser; close both to get
    // back to the canvas the editor panel would otherwise cover.
    const handlerBrowser = page.getByRole('dialog', { name: 'Choose a handler' });
    await expect(handlerBrowser).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(handlerBrowser).toBeHidden();
    await page.getByRole('button', { name: 'Close node editor' }).click();
  }
}

for (const [label, type] of [
  ['Step', 'stepNode'],
  ['Note', 'annotationNode'],
  ['Loop', 'loopNode'],
  ['Group', 'groupNode'],
]) {
  test(`palette ${label} joins a selected existing group and persists relative coordinates`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1600, height: 1000 });
    const saved = await openEditor(page, [
      ...terminals,
      {
        id: 'group',
        type: 'group',
        name: 'Existing group',
        position_x: 300,
        position_y: 150,
        width: 600,
        height: 450,
      },
    ]);
    await node(page, 'group').getByText('Existing group', { exact: true }).click();
    await dropPaletteNode(page, label, 420, 300);
    const added = graph(page).locator(`.react-flow__node-${type}`).last();
    await expect(added).toBeVisible();
    const id = (await added.getAttribute('data-id'))!;
    await expectPosition(added, await screenPoint(page, 420, 300));
    // A selected parent must not cover its new child or intercept its clicks.
    await expect
      .poll(() =>
        added.evaluate((el) => {
          const box = el.getBoundingClientRect();
          return document
            .elementFromPoint(box.x + 20, box.y + 15)
            ?.closest('.react-flow__node')
            ?.getAttribute('data-id');
        }),
      )
      .toBe(id);
    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect
      .poll(() =>
        label === 'Note'
          ? saved()?.annotations?.find((n) => n.id === id)?.scope_id
          : saved()?.nodes.find((n) => n.id === id)?.scope_id,
      )
      .toBe('group');
    const persisted =
      label === 'Note'
        ? saved()!.annotations!.find((n) => n.id === id)
        : saved()!.nodes.find((n) => n.id === id);
    expect(persisted).toMatchObject({ position_x: 120, position_y: 150 });
    if (label === 'Loop') {
      expect(saved()!.nodes.find((n) => n.type === 'loop_end')).toMatchObject({
        scope_id: id,
        loop_ref: id,
      });
    }
    await page.reload();
    await expectPosition(node(page, id), await screenPoint(page, 420, 300));
  });
}

test('palette drops use the innermost nested loop and leave outside drops on the canvas', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1600, height: 1000 });
  const saved = await openEditor(page, [
    ...terminals,
    {
      id: 'outer',
      type: 'group',
      name: 'Outer',
      position_x: 300,
      position_y: 150,
      width: 600,
      height: 450,
    },
    {
      id: 'inner',
      type: 'loop',
      name: 'Inner',
      scope_id: 'outer',
      position_x: 60,
      position_y: 90,
      width: 380,
      height: 240,
    },
  ]);
  await dropPaletteNode(page, 'Step', 420, 300);
  const inside = graph(page).locator('.react-flow__node-stepNode').last();
  const insideId = (await inside.getAttribute('data-id'))!;
  await dropPaletteNode(page, 'Step', 100, 300);
  const outside = graph(page).locator('.react-flow__node-stepNode').last();
  const outsideId = (await outside.getAttribute('data-id'))!;
  await page.getByRole('button', { name: 'Save Draft' }).click();
  await expect.poll(() => saved()?.nodes.find((n) => n.id === insideId)?.scope_id).toBe('inner');
  expect(saved()!.nodes.find((n) => n.id === insideId)).toMatchObject({
    position_x: 60,
    position_y: 60,
  });
  expect(saved()!.nodes.find((n) => n.id === outsideId)?.scope_id).toBeUndefined();
});

test('selected notes and groups stay below edges and nodes on canvas and inside groups', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1600, height: 1000 });
  await openEditor(
    page,
    [
      terminals[0],
      { ...terminals[1], scope_id: 'inner', position_x: 90, position_y: 120 },
      {
        id: 'inner',
        type: 'group',
        name: 'Inner',
        scope_id: 'outer',
        position_x: 60,
        position_y: 90,
        width: 380,
        height: 300,
      },
      {
        id: 'outer',
        type: 'group',
        name: 'Outer',
        position_x: 300,
        position_y: 150,
        width: 600,
        height: 450,
      },
    ],
    [
      {
        id: 'root-note',
        kind: 'text',
        text: 'Canvas note',
        color: 'yellow',
        position_x: 500,
        position_y: 200,
        width: 300,
        height: 300,
      },
      {
        id: 'child-note',
        kind: 'text',
        text: 'Child note',
        color: 'yellow',
        scope_id: 'inner',
        position_x: 30,
        position_y: 60,
        width: 300,
        height: 200,
      },
    ],
    [{ source: 'start', source_outcome: 'start', target: 'end', type: 'execution' }],
  );
  const z = (id: string) => node(page, id).evaluate((el) => Number(getComputedStyle(el).zIndex));
  const verifyLayers = async () =>
    expect(async () => {
      const edgeZ = await graph(page)
        .locator('.react-flow__edge')
        .first()
        .evaluate((el) => Number(getComputedStyle(el.closest('svg')!).zIndex));
      expect(await z('outer')).toBeLessThan(await z('inner'));
      for (const id of ['root-note', 'child-note']) {
        expect(await z('inner')).toBeLessThan(await z(id));
        expect(await z(id)).toBeLessThan(edgeZ);
      }
      expect(edgeZ).toBeLessThan(await z('end'));
      expect(
        await node(page, 'end').evaluate((el) => {
          const b = el.getBoundingClientRect();
          return document
            .elementFromPoint(b.x + b.width / 2, b.y + b.height / 2)
            ?.closest('.react-flow__node')
            ?.getAttribute('data-id');
        }),
      ).toBe('end');
    }).toPass({ timeout: 3000 });
  await verifyLayers();
  for (const [id, x, y] of [
    ['root-note', 780, 210],
    ['child-note', 400, 310],
    ['inner', 380, 250],
    ['outer', 320, 160],
  ] as const) {
    const point = await screenPoint(page, x, y);
    await page.mouse.click(point.x, point.y);
    await expect(node(page, id)).toHaveClass(/selected/);
    await verifyLayers();
  }
});
