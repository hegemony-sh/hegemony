// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Editor interaction for moved ports: a selected node shows a grip by each
 * movable port; dragging it snaps the port to one of the node's compass
 * points, the port's edges follow, and the save payload carries it. Also
 * dropping back on the usual place, double-click reset, points another port
 * holds, read-only gating, the fixed iterate port, and waypoints following
 * nodes dragged together.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { edgeKey } from '../src/pages/FlowGraphEditor/mapping';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

const FLOW_URL = /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/;
const FAILURE_EDGE = edgeKey({ source: 'deploy', source_outcome: 'failure', target: 'end_fail' });
const SUCCESS_EDGE = edgeKey({ source: 'deploy', source_outcome: 'success', target: 'end_ok' });

type SavedGraph = {
  nodes: Array<{ id: string; port_anchors?: Record<string, string> } & Record<string, unknown>>;
  edges: Array<{ waypoints?: Array<{ x: number; y: number }> } & Record<string, unknown>>;
};

/** start -> deploy; deploy success -> end_ok, failure -> end_fail. */
function stepFlow(ports: Record<string, Record<string, string>> = {}) {
  const node = (n: Record<string, unknown>) => ({
    ...n,
    ...(ports[n.id as string] && { port_anchors: ports[n.id as string] }),
  });
  return {
    graph: {
      nodes: [
        node({ id: 'start_1', type: 'start', name: 'Start', position_x: 60, position_y: 200 }),
        node({
          id: 'deploy',
          type: 'step',
          name: 'Deploy',
          handler: 'probe.connectivity',
          position_x: 280,
          position_y: 180,
        }),
        node({
          id: 'end_ok',
          type: 'terminal',
          name: 'Done',
          terminal_status: 'success',
          position_x: 660,
          position_y: 120,
        }),
        node({
          id: 'end_fail',
          type: 'terminal',
          name: 'Failed',
          terminal_status: 'failure',
          position_x: 440,
          position_y: 420,
        }),
      ],
      edges: [
        { source: 'start_1', source_outcome: 'start', target: 'deploy' },
        { source: 'deploy', source_outcome: 'success', target: 'end_ok' },
        { source: 'deploy', source_outcome: 'failure', target: 'end_fail' },
      ],
    },
  };
}

async function mockFlowRoutes(
  page: Page,
  options: { readonly?: boolean; definition?: Record<string, unknown> } = {},
) {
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
  await page.route(FLOW_URL, (route) => {
    if (route.request().method() !== 'GET') {
      route.fallback();
      return;
    }
    route.fulfill({
      status: 200,
      json: {
        ...mockData.flows.preChangeChecks,
        ...(options.readonly ? { git: { sync_mode: 'readonly' } } : {}),
        definition_json: options.definition ?? stepFlow(),
      },
    });
  });
}

/** Capture the graph sent by Save Draft. */
async function captureSave(page: Page): Promise<() => SavedGraph | null> {
  let saved: SavedGraph | null = null;
  await page.route(FLOW_URL, (route) => {
    if (route.request().method() !== 'PUT') {
      route.fallback();
      return;
    }
    const body = route.request().postDataJSON() as { graph?: SavedGraph };
    saved = body.graph ?? null;
    route.fulfill({
      status: 200,
      json: { ...mockData.flows.preChangeChecks, definition_json: { graph: body.graph } },
    });
  });
  return () => saved;
}

async function save(page: Page, saved: () => SavedGraph | null): Promise<SavedGraph> {
  const saveButton = page.getByRole('button', { name: 'Save Draft' });
  await expect(saveButton).toBeEnabled();
  await saveButton.click();
  await expect.poll(() => saved() !== null, { timeout: 5000 }).toBe(true);
  return saved()!;
}

async function openFlowEditor(page: Page, edgeId: string) {
  await page.goto('/flows?view=table');
  await page.waitForSelector('text=Loading flows...', { state: 'detached' });
  const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
  await flowRow.getByRole('button', { name: 'Open menu' }).click();
  await page.getByRole('menuitem', { name: 'Edit' }).click();
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
  await expect(page.getByTestId(`${edgeId}-edge-path`)).toBeAttached({ timeout: 15000 });
}

function graphNode(page: Page, nodeId: string) {
  return page
    .getByRole('tabpanel', { name: 'Graph' })
    .locator(`.react-flow__node[data-id="${nodeId}"]`);
}

/** A node's port handle: its outcome id, or the unnamed input for 'in'. */
function portHandle(page: Page, nodeId: string, port: string) {
  const node = graphNode(page, nodeId);
  return port === 'in'
    ? node.locator('.react-flow__handle.target:not([data-handleid])')
    : node.locator(`.react-flow__handle[data-handleid="${port}"]`);
}

async function selectNode(page: Page, nodeId: string, at = { x: 30, y: 10 }) {
  await graphNode(page, nodeId).click({ position: at });
  await expect(graphNode(page, nodeId)).toHaveClass(/selected/);
}

async function nodeBox(page: Page, nodeId: string) {
  const box = await graphNode(page, nodeId).boundingBox();
  if (!box) throw new Error(`node ${nodeId} has no bounding box`);
  return box;
}

async function centerOf(locator: ReturnType<Page['locator']>): Promise<{ x: number; y: number }> {
  const box = await locator.boundingBox();
  if (!box) throw new Error('element has no bounding box');
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

/** Drag a port's grip to a screen point; `inspect` runs while still held. */
async function dragGrip(
  page: Page,
  nodeId: string,
  port: string,
  to: { x: number; y: number },
  inspect?: () => Promise<void>,
) {
  const start = await centerOf(page.getByTestId(`${nodeId}-port-${port}-grip`));
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  await page.mouse.move(start.x + 10, start.y + 10, { steps: 4 });
  await page.mouse.move(to.x, to.y, { steps: 8 });
  await inspect?.();
  await page.mouse.up();
}

/** A point of an edge's path in screen coordinates, at a fraction of its length. */
async function edgePoint(page: Page, edgeId: string, at: number) {
  return page.getByTestId(`${edgeId}-edge-path`).evaluate((el, fraction) => {
    const path = el as unknown as SVGPathElement;
    const p = path.getPointAtLength(path.getTotalLength() * fraction);
    const sp = new DOMPoint(p.x, p.y).matrixTransform(path.getScreenCTM()!);
    return { x: sp.x, y: sp.y };
  }, at);
}

/** A node's canvas position, read from React Flow's transform. */
async function nodeFlowPosition(page: Page, nodeId: string): Promise<{ x: number; y: number }> {
  const transform = await graphNode(page, nodeId).evaluate(
    (el) => (el as HTMLElement).style.transform,
  );
  const m = /translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)/.exec(transform);
  if (!m) throw new Error(`unexpected node transform: ${transform}`);
  return { x: Number(m[1]), y: Number(m[2]) };
}

test.describe('Moving ports', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('dragging a grip moves the port, its edge follows, and it saves', async ({ page }) => {
    await mockFlowRoutes(page);
    const saved = await captureSave(page);
    await openFlowEditor(page, FAILURE_EDGE);

    // Grips show only while the node is selected, one per movable port.
    await expect(page.getByTestId('deploy-port-failure-grip')).toHaveCount(0);
    await selectNode(page, 'deploy');
    for (const port of ['in', 'success', 'failure']) {
      await expect(page.getByTestId(`deploy-port-${port}-grip`)).toBeVisible();
    }

    const node = await nodeBox(page, 'deploy');
    const bottom = { x: node.x + node.width / 2, y: node.y + node.height - 1 };
    await dragGrip(page, 'deploy', 'failure', bottom, async () => {
      // While dragging, the node's 32 points show and the nearest is active.
      await expect(page.getByTestId('deploy-port-ring')).toBeAttached();
      await expect(page.locator('[data-testid^="deploy-port-anchor-"]')).toHaveCount(32);
      await expect(page.getByTestId('deploy-port-anchor-S')).toHaveAttribute('data-active', 'true');
    });
    await expect(page.getByTestId('deploy-port-ring')).toHaveCount(0);

    // The red port itself now sits in the middle of the bottom edge, and its
    // edge leaves from there, straight down.
    const handle = portHandle(page, 'deploy', 'failure');
    await expect(handle).toHaveAttribute('data-port-anchor', 'S');
    await expect(async () => {
      const h = await centerOf(handle);
      expect(Math.abs(h.x - bottom.x)).toBeLessThan(3);
      expect(Math.abs(h.y - (node.y + node.height))).toBeLessThan(3);
      const first = await edgePoint(page, FAILURE_EDGE, 0);
      expect(Math.abs(first.x - h.x)).toBeLessThan(3);
      expect(first.y).toBeGreaterThan(h.y);
      expect(first.y - h.y).toBeLessThan(15);
    }).toPass({ timeout: 5000 });
    // The success port stays where it was.
    await expect(portHandle(page, 'deploy', 'success')).not.toHaveAttribute('data-port-anchor');

    const graph = await save(page, saved);
    expect(graph.nodes.find((n) => n.id === 'deploy')?.port_anchors).toEqual({ failure: 'S' });
    expect(graph.nodes.find((n) => n.id === 'end_ok')).not.toHaveProperty('port_anchors');
    for (const edge of graph.edges) {
      expect(Object.keys(edge).some((key) => key.includes('anchor'))).toBe(false);
    }
  });

  test('dropping a port back on its usual place puts it back', async ({ page }) => {
    await mockFlowRoutes(page, { definition: stepFlow({ deploy: { failure: 'S' } }) });
    const saved = await captureSave(page);
    await openFlowEditor(page, FAILURE_EDGE);
    await selectNode(page, 'deploy');

    const handle = portHandle(page, 'deploy', 'failure');
    await expect(handle).toHaveAttribute('data-port-anchor', 'S');
    const home = await centerOf(
      graphNode(page, 'deploy').locator('[data-port-placeholder="failure"]'),
    );
    await dragGrip(page, 'deploy', 'failure', home, async () => {
      await expect(page.getByTestId('deploy-port-home')).toHaveAttribute('data-active', 'true');
    });
    await expect(handle).not.toHaveAttribute('data-port-anchor');
    await expect(graphNode(page, 'deploy').locator('[data-port-placeholder]')).toHaveCount(0);

    const graph = await save(page, saved);
    expect(graph.nodes.find((n) => n.id === 'deploy')).not.toHaveProperty('port_anchors');
  });

  test('double-clicking a grip puts its port back', async ({ page }) => {
    await mockFlowRoutes(page, { definition: stepFlow({ deploy: { in: 'N', failure: 'S' } }) });
    await openFlowEditor(page, FAILURE_EDGE);
    await selectNode(page, 'deploy');

    await expect(portHandle(page, 'deploy', 'in')).toHaveAttribute('data-port-anchor', 'N');
    const grip = await centerOf(page.getByTestId('deploy-port-in-grip'));
    await page.mouse.dblclick(grip.x, grip.y);
    await expect(portHandle(page, 'deploy', 'in')).not.toHaveAttribute('data-port-anchor');
    // Only that port went back.
    await expect(portHandle(page, 'deploy', 'failure')).toHaveAttribute('data-port-anchor', 'S');
  });

  test("a port skips the point another of the node's ports holds", async ({ page }) => {
    await mockFlowRoutes(page, { definition: stepFlow({ deploy: { success: 'S' } }) });
    await openFlowEditor(page, FAILURE_EDGE);
    await selectNode(page, 'deploy');

    const node = await nodeBox(page, 'deploy');
    await dragGrip(
      page,
      'deploy',
      'failure',
      { x: node.x + node.width / 2, y: node.y + node.height - 1 },
      async () => {
        await expect(page.getByTestId('deploy-port-anchor-S')).toHaveAttribute(
          'data-taken',
          'true',
        );
        await expect(page.getByTestId('deploy-port-anchor-S')).not.toHaveAttribute('data-active');
      },
    );
    const anchor = await portHandle(page, 'deploy', 'failure').getAttribute('data-port-anchor');
    expect(['SbE', 'SbW']).toContain(anchor);
    await expect(portHandle(page, 'deploy', 'success')).toHaveAttribute('data-port-anchor', 'S');
  });

  test('read-only flows draw moved ports but offer no grips', async ({ page }) => {
    await mockFlowRoutes(page, { readonly: true, definition: stepFlow({ end_ok: { in: 'N' } }) });
    await openFlowEditor(page, SUCCESS_EDGE);

    // The moved input: the edge into it arrives from above.
    const handle = portHandle(page, 'end_ok', 'in');
    await expect(handle).toHaveAttribute('data-port-anchor', 'N');
    await expect(async () => {
      const h = await centerOf(handle);
      const last = await edgePoint(page, SUCCESS_EDGE, 1);
      expect(Math.abs(last.x - h.x)).toBeLessThan(3);
      expect(last.y).toBeLessThan(h.y);
    }).toPass({ timeout: 5000 });

    await graphNode(page, 'end_ok').click();
    await expect(page.locator('[data-testid$="-grip"]')).toHaveCount(0);
  });

  test("a loop's iterate port has no grip and ignores a stored anchor", async ({ page }) => {
    const iterateEdge = edgeKey({ source: 'loop_1', source_outcome: 'iterate', target: 'body_1' });
    await mockFlowRoutes(page, {
      definition: {
        graph: {
          nodes: [
            // Level with the loop's input, so no edge crosses the frame's header.
            { id: 'start_1', type: 'start', name: 'Start', position_x: 0, position_y: 200 },
            {
              id: 'loop_1',
              type: 'loop',
              name: 'Loop',
              loop_mode: 'count',
              count: 2,
              position_x: 260,
              position_y: 100,
              width: 380,
              height: 240,
              // Only an import or the API can store this; it must not pull
              // the iterate edge out to the frame's outline.
              port_anchors: { iterate: 'S' },
            },
            {
              id: 'body_1',
              type: 'step',
              name: 'Body',
              handler: 'probe.connectivity',
              scope_id: 'loop_1',
              position_x: 40,
              position_y: 90,
            },
            {
              id: 'loop_end_1',
              type: 'loop_end',
              name: 'Loop End',
              loop_ref: 'loop_1',
              scope_id: 'loop_1',
              position_x: 300,
              position_y: 190,
            },
          ],
          edges: [
            { source: 'start_1', source_outcome: 'start', target: 'loop_1' },
            { source: 'loop_1', source_outcome: 'iterate', target: 'body_1' },
          ],
        },
      },
    });
    await openFlowEditor(page, iterateEdge);
    await expect(portHandle(page, 'loop_1', 'iterate')).not.toHaveAttribute('data-port-anchor');

    await selectNode(page, 'loop_1', { x: 190, y: 10 });
    await expect(page.getByTestId('loop_1-port-done-grip')).toBeVisible();
    await expect(page.getByTestId('loop_1-port-in-grip')).toBeVisible();
    await expect(page.getByTestId('loop_1-port-iterate-grip')).toHaveCount(0);
  });

  test('waypoints follow nodes dragged together, not a node dragged alone', async ({ page }) => {
    const route = (waypoints: Array<{ x: number; y: number }>) => ({
      graph: {
        nodes: [
          { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 200 },
          {
            id: 'end_1',
            type: 'terminal',
            name: 'End',
            terminal_status: 'success',
            position_x: 560,
            position_y: 200,
          },
        ],
        edges: [{ source: 'start_1', source_outcome: 'start', target: 'end_1', waypoints }],
      },
    });
    const edge = edgeKey({ source: 'start_1', source_outcome: 'start', target: 'end_1' });
    await mockFlowRoutes(page, { definition: route([{ x: 330, y: 330 }]) });
    const saved = await captureSave(page);
    await openFlowEditor(page, edge);

    // Box-select both nodes (Shift + drag on the empty canvas above and below them).
    const a = await nodeBox(page, 'start_1');
    const b = await nodeBox(page, 'end_1');
    await page.keyboard.down('Shift');
    await page.mouse.move(a.x - 30, a.y - 80);
    await page.mouse.down();
    await page.mouse.move(b.x + b.width + 30, b.y + b.height + 200, { steps: 8 });
    await page.mouse.up();
    await page.keyboard.up('Shift');

    const before = await nodeFlowPosition(page, 'start_1');
    const grab = { x: b.x + b.width / 2, y: b.y + b.height / 2 };
    await page.mouse.move(grab.x, grab.y);
    await page.mouse.down();
    await page.mouse.move(grab.x + 40, grab.y + 30, { steps: 4 });
    await page.mouse.move(grab.x + 90, grab.y + 60, { steps: 4 });
    await page.mouse.up();
    const after = await nodeFlowPosition(page, 'start_1');
    const dx = after.x - before.x;
    const dy = after.y - before.y;
    expect(dx).not.toBe(0);
    expect(dy).not.toBe(0);

    const graph = await save(page, saved);
    expect(graph.edges[0]?.waypoints).toEqual([{ x: 330 + dx, y: 330 + dy }]);
  });

  test('dragging one end node alone leaves the waypoints in place', async ({ page }) => {
    const edge = edgeKey({ source: 'deploy', source_outcome: 'success', target: 'end_ok' });
    const definition = stepFlow();
    (definition.graph.edges[1] as Record<string, unknown>).waypoints = [{ x: 500, y: 330 }];
    await mockFlowRoutes(page, { definition });
    const saved = await captureSave(page);
    await openFlowEditor(page, edge);

    const b = await nodeBox(page, 'end_ok');
    const grab = { x: b.x + b.width / 2, y: b.y + b.height / 2 };
    await page.mouse.move(grab.x, grab.y);
    await page.mouse.down();
    await page.mouse.move(grab.x + 45, grab.y + 30, { steps: 4 });
    await page.mouse.move(grab.x + 90, grab.y + 60, { steps: 4 });
    await page.mouse.up();

    const graph = await save(page, saved);
    expect(graph.edges.find((e) => e.target === 'end_ok')?.waypoints).toEqual([{ x: 500, y: 330 }]);
  });
});
