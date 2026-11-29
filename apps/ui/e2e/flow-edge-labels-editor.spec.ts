// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Editor interaction for edge labels: labels stored in the flow show on the
 * canvas, a label can be added with several lines (Shift+Enter), Escape
 * cancels, a label can be dragged and reset, edits reach the save payload,
 * and read-only flows offer no label controls.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { edgeKey } from '../src/pages/FlowGraphEditor/mapping';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';
import type { FlowGraphDefinition, FlowGraphEdge } from '../src/api/contract';

const EDGE_ID = edgeKey({ source: 'start_1', source_outcome: 'start', target: 'end_1' });

// Save-payload shapes from the generated API contract, so schema changes
// reach these assertions.
type SavedEdge = FlowGraphEdge;
type SavedGraph = Pick<FlowGraphDefinition, 'edges'>;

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

const FLOW_URL = /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/;

async function mockFlowRoutes(
  page: Page,
  options: {
    readonly?: boolean;
    edgeExtras?: Record<string, unknown>;
    definition?: unknown;
  } = {},
): Promise<() => SavedEdge | null> {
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
  let saved: SavedEdge | null = null;
  await page.route(FLOW_URL, (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      route.fulfill({
        status: 200,
        json: {
          ...mockData.flows.preChangeChecks,
          ...(options.readonly ? { git: { sync_mode: 'readonly' } } : {}),
          definition_json: options.definition ?? flowDefinition(options.edgeExtras ?? {}),
        },
      });
      return;
    }
    if (method === 'PUT') {
      const body = route.request().postDataJSON() as { graph?: SavedGraph };
      saved = body.graph?.edges?.[0] ?? null;
      route.fulfill({
        status: 200,
        json: { ...mockData.flows.preChangeChecks, definition_json: { graph: body.graph } },
      });
      return;
    }
    route.fallback();
  });
  return () => saved;
}

async function openFlowEditor(page: Page, waitForEdge = EDGE_ID) {
  await page.goto('/flows?view=table');
  await page.waitForSelector('text=Loading flows...', { state: 'detached' });
  const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
  await flowRow.getByRole('button', { name: 'Open menu' }).click();
  await page.getByRole('menuitem', { name: 'Edit' }).click();
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
  await expect(page.getByTestId(`${waitForEdge}-edge-path`)).toBeAttached({ timeout: 15000 });
}

async function selectEdge(page: Page, expectedButton: string) {
  await expect(async () => {
    const point = await page.getByTestId(`${EDGE_ID}-edge-path`).evaluate((el) => {
      const path = el as unknown as SVGPathElement;
      const p = path.getPointAtLength(path.getTotalLength() * 0.2);
      const sp = new DOMPoint(p.x, p.y).matrixTransform(path.getScreenCTM()!);
      return { x: sp.x, y: sp.y };
    });
    await page.mouse.click(point.x, point.y);
    await expect(page.getByTestId(`${EDGE_ID}-${expectedButton}`)).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
}

test.describe('Edge label editing', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('a label stored in the flow shows on the canvas with its line breaks', async ({ page }) => {
    await mockFlowRoutes(page, { edgeExtras: { label: 'Nightly\nor on demand' } });
    await openFlowEditor(page);
    const label = page.getByTestId(`${EDGE_ID}-edge-label`);
    await expect(label).toBeVisible();
    // innerText keeps the line break only because the label preserves it.
    expect(await label.evaluate((el) => (el as HTMLElement).innerText)).toBe(
      'Nightly\nor on demand',
    );
  });

  test('add a two-line label with Shift+Enter and save it', async ({ page }) => {
    const savedEdge = await mockFlowRoutes(page);
    await openFlowEditor(page);
    await selectEdge(page, 'edge-edit-label');

    await page.getByTestId(`${EDGE_ID}-edge-edit-label`).click();
    const input = page.getByTestId(`${EDGE_ID}-edge-label-input`);
    await expect(input).toBeFocused();
    await input.pressSequentially('Nightly');
    await input.press('Shift+Enter');
    await input.pressSequentially('or on demand');
    await input.press('Enter');

    await expect(input).toBeHidden();
    await expect(page.getByTestId(`${EDGE_ID}-edge-label`)).toBeVisible();

    const saveButton = page.getByRole('button', { name: 'Save Draft' });
    await expect(saveButton).toBeEnabled();
    await saveButton.click();
    await expect.poll(() => savedEdge()?.label, { timeout: 5000 }).toBe('Nightly\nor on demand');
  });

  test('Escape cancels editing and keeps the old label', async ({ page }) => {
    await mockFlowRoutes(page, { edgeExtras: { label: 'Keep me' } });
    await openFlowEditor(page);

    await page.getByTestId(`${EDGE_ID}-edge-label`).dblclick();
    const input = page.getByTestId(`${EDGE_ID}-edge-label-input`);
    await expect(input).toBeFocused();
    await input.fill('Changed');
    await input.press('Escape');

    await expect(input).toBeHidden();
    await expect(page.getByTestId(`${EDGE_ID}-edge-label`)).toHaveText('Keep me');
  });

  test('drag a label to move it, then reset it to the middle', async ({ page }) => {
    const savedEdge = await mockFlowRoutes(page, { edgeExtras: { label: 'Move me' } });
    await openFlowEditor(page);

    const label = page.getByTestId(`${EDGE_ID}-edge-label`);
    const before = (await label.boundingBox())!;
    const cx = before.x + before.width / 2;
    const cy = before.y + before.height / 2;
    await page.mouse.move(cx, cy);
    await page.mouse.down();
    await page.mouse.move(cx, cy + 40, { steps: 4 });
    await page.mouse.move(cx, cy + 80, { steps: 4 });
    await page.mouse.up();

    const after = (await label.boundingBox())!;
    expect(after.y - before.y).toBeGreaterThan(40);

    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect
      .poll(() => savedEdge()?.label_offset?.y ?? 0, { timeout: 5000 })
      .toBeGreaterThan(20);

    // Reset puts it back in the middle and drops the offset.
    await selectEdge(page, 'edge-reset-label');
    await page.getByTestId(`${EDGE_ID}-edge-reset-label`).click();
    await expect.poll(async () => (await label.boundingBox())!.y).toBeCloseTo(before.y, 0);
  });

  test('opening the label editor and leaving it empty changes nothing', async ({ page }) => {
    await mockFlowRoutes(page);
    await openFlowEditor(page);
    await selectEdge(page, 'edge-edit-label');

    await page.getByTestId(`${EDGE_ID}-edge-edit-label`).click();
    const input = page.getByTestId(`${EDGE_ID}-edge-label-input`);
    await expect(input).toBeFocused();
    await input.blur();

    await expect(input).toBeHidden();
    await expect(page.getByTestId(`${EDGE_ID}-edge-label`)).toBeHidden();
    // No edit happened, so there is nothing to save.
    await expect(page.getByRole('button', { name: 'Save Draft' })).toBeDisabled();
  });

  test('decision edges show default labels without storing them', async ({ page }) => {
    const pickEdge = edgeKey({ source: 'pick', source_outcome: 'case:a', target: 'end_1' });
    const expiredEdge = edgeKey({ source: 'pick', source_outcome: 'expired', target: 'end_1' });
    await mockFlowRoutes(page, {
      definition: {
        graph: {
          nodes: [
            { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 200 },
            {
              id: 'pick',
              type: 'decision',
              name: 'Pick',
              handler: 'control.decision',
              params: {},
              options: [{ id: 'a', label: 'Option A' }],
              position_x: 300,
              position_y: 180,
            },
            {
              id: 'end_1',
              type: 'terminal',
              name: 'End',
              terminal_status: 'success',
              position_x: 700,
              position_y: 200,
            },
          ],
          edges: [
            { source: 'start_1', source_outcome: 'start', target: 'pick' },
            { source: 'pick', source_outcome: 'case:a', target: 'end_1' },
            { source: 'pick', source_outcome: 'expired', target: 'end_1' },
          ],
        },
      },
    });
    await openFlowEditor(page, pickEdge);

    await expect(page.getByTestId(`${pickEdge}-edge-label`)).toHaveText('Option A');
    await expect(page.getByTestId(`${expiredEdge}-edge-label`)).toHaveText('Expired');
    // Showing a default is not an edit.
    await expect(page.getByRole('button', { name: 'Save Draft' })).toBeDisabled();
  });

  test('read-only flows show labels but offer no label controls', async ({ page }) => {
    await mockFlowRoutes(page, { readonly: true, edgeExtras: { label: 'Read only' } });
    await openFlowEditor(page);

    const label = page.getByTestId(`${EDGE_ID}-edge-label`);
    await expect(label).toBeVisible();
    await label.dblclick();
    await expect(page.getByTestId(`${EDGE_ID}-edge-label-input`)).toBeHidden();
    await page.getByTestId(`${EDGE_ID}-edge-path`).click({ force: true });
    await expect(page.getByTestId(`${EDGE_ID}-edge-edit-label`)).toBeHidden();
  });
});
