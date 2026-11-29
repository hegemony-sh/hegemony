// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Editor interaction for edge waypoints: drag on a selected edge to create a
 * routing point, drag the handle to move it, double-click to remove, reset to
 * automatic routing, persistence in the save payload, and read-only gating.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { edgeKey } from '../src/pages/FlowGraphEditor/mapping';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

// Derived edge key for start_1:start -> end_1, from the same helper the
// editor uses so locators track any future key-format change.
const EDGE_ID = edgeKey({ source: 'start_1', source_outcome: 'start', target: 'end_1' });

type SavedGraph = {
  edges?: Array<{ waypoints?: Array<{ x: number; y: number }> } & Record<string, unknown>>;
};

function flowDefinition(edgeExtras: Record<string, unknown> = {}) {
  return {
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
      edges: [{ source: 'start_1', target: 'end_1', source_outcome: 'start', ...edgeExtras }],
    },
  };
}

async function mockFlowRoutes(
  page: Page,
  options: { readonly?: boolean; edgeExtras?: Record<string, unknown> } = {},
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
  await page.route(
    /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
    (route) => {
      if (route.request().method() !== 'GET') {
        route.fallback();
        return;
      }
      route.fulfill({
        status: 200,
        json: {
          ...mockData.flows.preChangeChecks,
          ...(options.readonly ? { git: { sync_mode: 'readonly' } } : {}),
          definition_json: flowDefinition(options.edgeExtras ?? {}),
        },
      });
    },
  );
}

async function openFlowEditor(page: Page) {
  // The list defaults to its card library now; this helper wants the table,
  // because it reaches the editor through a row's menu.
  await page.goto('/flows?view=table');
  await page.waitForSelector('text=Loading flows...', { state: 'detached' });
  const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
  await flowRow.getByRole('button', { name: 'Open menu' }).click();
  await page.getByRole('menuitem', { name: 'Edit' }).click();
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
  // toBeAttached, not toBeVisible: a perfectly straight horizontal edge has a
  // zero-height bounding box, which Playwright would report as hidden.
  await expect(page.getByTestId(`${EDGE_ID}-edge-path`)).toBeAttached({ timeout: 15000 });
}

/** Screen coordinates of a point ON the edge path (fraction of its length). */
async function pointOnEdge(page: Page, fraction: number): Promise<{ x: number; y: number }> {
  return page.getByTestId(`${EDGE_ID}-edge-path`).evaluate((el, frac) => {
    const path = el as unknown as SVGPathElement;
    const p = path.getPointAtLength(path.getTotalLength() * frac);
    const sp = new DOMPoint(p.x, p.y).matrixTransform(path.getScreenCTM()!);
    return { x: sp.x, y: sp.y };
  }, fraction);
}

async function selectEdge(page: Page) {
  await expect(async () => {
    // Click an actual on-path point: the bounding-box center of a curved
    // path can sit off the curve entirely.
    const point = await pointOnEdge(page, 0.3);
    await page.mouse.click(point.x, point.y);
    await expect(page.getByTestId(`${EDGE_ID}-edge-delete`)).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
}

async function dragOnEdge(page: Page, dyPixels: number) {
  const edgePath = page.getByTestId(`${EDGE_ID}-edge-path`);
  const box = await edgePath.boundingBox();
  if (!box) throw new Error('edge path has no bounding box');
  // Grab at 25% along the edge: the delete/reset button row floats over the
  // path midpoint once the edge is selected and would swallow the gesture.
  const startX = box.x + box.width * 0.25;
  const startY = box.y + box.height / 2;
  await page.mouse.move(startX, startY);
  await page.mouse.down();
  // Cross the 4px drag threshold in steps so pointermove events fire.
  await page.mouse.move(startX, startY + dyPixels / 2, { steps: 4 });
  await page.mouse.move(startX, startY + dyPixels, { steps: 4 });
  await page.mouse.up();
}

test.describe('Edge waypoint editing', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('drag on a selected edge creates a snapped waypoint and marks the flow dirty', async ({
    page,
  }) => {
    await mockFlowRoutes(page);

    let savedGraph: SavedGraph | null = null;
    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      (route) => {
        if (route.request().method() !== 'PUT') {
          route.fallback();
          return;
        }
        const body = route.request().postDataJSON() as { graph?: SavedGraph };
        savedGraph = body.graph ?? null;
        route.fulfill({
          status: 200,
          json: { ...mockData.flows.preChangeChecks, definition_json: { graph: body.graph } },
        });
      },
    );

    await openFlowEditor(page);
    await selectEdge(page);
    await dragOnEdge(page, 75);

    const handle = page.getByTestId(`${EDGE_ID}-waypoint-0`);
    await expect(handle).toBeVisible();

    // Waypoints snap to the editor grid (flow coordinates, 15px).
    const cx = Number(await handle.getAttribute('cx'));
    const cy = Number(await handle.getAttribute('cy'));
    expect(cx % 15).toBe(0);
    expect(cy % 15).toBe(0);

    // The rendered path routes through the waypoint.
    const d = await page.getByTestId(`${EDGE_ID}-edge-path`).getAttribute('d');
    expect(d).toContain(`${cx},${cy}`);

    // Waypoint edits are document edits: Save Draft enables and persists them.
    const saveButton = page.getByRole('button', { name: 'Save Draft' });
    await expect(saveButton).toBeEnabled();
    await saveButton.click();
    await expect.poll(() => savedGraph !== null, { timeout: 5000 }).toBe(true);
    const savedEdge = savedGraph!.edges?.[0];
    expect(savedEdge?.waypoints).toHaveLength(1);
    expect(savedEdge?.waypoints?.[0]).toEqual({ x: cx, y: cy });
  });

  test('dragging an existing handle follows the pointer and releases cleanly', async ({ page }) => {
    await mockFlowRoutes(page, { edgeExtras: { waypoints: [{ x: 330, y: 330 }] } });
    await openFlowEditor(page);
    await selectEdge(page);

    const handle = page.getByTestId(`${EDGE_ID}-waypoint-0`);
    await expect(handle).toBeVisible();
    const box = await handle.boundingBox();
    if (!box) throw new Error('waypoint handle has no bounding box');
    const startX = box.x + box.width / 2;
    const startY = box.y + box.height / 2;

    // Long multi-step drag. Regression: a coordinate-keyed handle remounted on
    // the first update, lost its pointer capture, and stopped following.
    await page.mouse.move(startX, startY);
    await page.mouse.down();
    await page.mouse.move(startX + 60, startY - 45, { steps: 3 });
    await page.mouse.move(startX + 120, startY - 90, { steps: 3 });
    await page.mouse.up();

    const cx = Number(await handle.getAttribute('cx'));
    const cy = Number(await handle.getAttribute('cy'));
    // Followed the whole gesture — far beyond the single 15px grid hop the
    // old remounting-handle bug allowed before losing pointer capture.
    expect(cx - 330).toBeGreaterThanOrEqual(60);
    expect(330 - cy).toBeGreaterThanOrEqual(45);

    // Released: hovering (no button held) must not drag the waypoint along.
    await page.mouse.move(startX + 200, startY + 80, { steps: 4 });
    await page.mouse.move(startX - 40, startY - 20, { steps: 4 });
    expect(Number(await handle.getAttribute('cx'))).toBe(cx);
    expect(Number(await handle.getAttribute('cy'))).toBe(cy);

    // Deselect, then sweep across the edge: the route must stay put.
    const edgePath = page.getByTestId(`${EDGE_ID}-edge-path`);
    const dBefore = await edgePath.getAttribute('d');
    const pathBox = await edgePath.boundingBox();
    if (!pathBox) throw new Error('edge path has no bounding box');
    await page.mouse.click(pathBox.x + pathBox.width / 2, pathBox.y + pathBox.height + 150);
    await expect(page.getByTestId(`${EDGE_ID}-edge-delete`)).toBeHidden();
    const midY = pathBox.y + pathBox.height / 2;
    await page.mouse.move(pathBox.x - 30, midY);
    await page.mouse.move(pathBox.x + pathBox.width + 30, midY, { steps: 12 });
    expect(await edgePath.getAttribute('d')).toBe(dBefore);
  });

  test('double-click removes a waypoint; reset restores automatic routing', async ({ page }) => {
    await mockFlowRoutes(page, {
      edgeExtras: {
        waypoints: [
          { x: 330, y: 330 },
          { x: 450, y: 90 },
        ],
      },
    });
    await openFlowEditor(page);
    await selectEdge(page);

    await expect(page.getByTestId(`${EDGE_ID}-waypoint-0`)).toBeVisible();
    await expect(page.getByTestId(`${EDGE_ID}-waypoint-1`)).toBeVisible();

    // Double-click the first handle: its hit circle sits on top of the marker.
    const first = page.getByTestId(`${EDGE_ID}-waypoint-0`);
    const box = await first.boundingBox();
    if (!box) throw new Error('waypoint handle has no bounding box');
    await page.mouse.dblclick(box.x + box.width / 2, box.y + box.height / 2);

    await expect(page.getByTestId(`${EDGE_ID}-waypoint-1`)).toBeHidden();
    await expect(page.getByTestId(`${EDGE_ID}-waypoint-0`)).toBeVisible();

    // Reset the remaining manual routing entirely.
    await page.getByTestId(`${EDGE_ID}-edge-reset-route`).click();
    await expect(page.getByTestId(`${EDGE_ID}-waypoint-0`)).toBeHidden();
    await expect(page.getByTestId(`${EDGE_ID}-edge-reset-route`)).toBeHidden();

    // Back to the automatic bezier (cubic 'C' command, no manual corners).
    const d = await page.getByTestId(`${EDGE_ID}-edge-path`).getAttribute('d');
    expect(d).toContain('C');
    expect(d).not.toContain('330,330');
  });

  test('read-only flows render waypoints but expose no editing affordances', async ({ page }) => {
    await mockFlowRoutes(page, {
      readonly: true,
      edgeExtras: { waypoints: [{ x: 330, y: 330 }] },
    });
    await openFlowEditor(page);

    // The manual route renders (corner point appears in the path)...
    const d = await page.getByTestId(`${EDGE_ID}-edge-path`).getAttribute('d');
    expect(d).toContain('330,330');

    // ...but selecting the edge yields no handles and no delete/reset buttons.
    await page.getByTestId(`${EDGE_ID}-edge-path`).click({ force: true });
    await expect(page.getByTestId(`${EDGE_ID}-waypoint-0`)).toBeHidden();
    await expect(page.getByTestId(`${EDGE_ID}-edge-delete`)).toBeHidden();
    await expect(page.getByTestId(`${EDGE_ID}-edge-reset-route`)).toBeHidden();
  });
});
