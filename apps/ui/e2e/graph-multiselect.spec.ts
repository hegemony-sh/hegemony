// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Multi-selection in the flow graph editor: the toolbar group that appears
 * when two or more nodes are selected, and its clone / delete / shared-tags
 * actions.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { getGraphEditorRegion, openStepSection } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

type SavedNode = {
  id: string;
  name?: string;
  type?: string;
  tags?: Record<string, string>;
  scope_id?: string;
  loop_ref?: string;
  position_x?: number;
  position_y?: number;
  width?: number;
  height?: number;
} & Record<string, unknown>;

type SavedGraph = { nodes?: SavedNode[]; edges?: Array<Record<string, unknown>> };

type ApiNode = { id: string } & Record<string, unknown>;
type EditorGraph = { nodes: ApiNode[]; edges: Array<Record<string, unknown>> };

const MULTI_PANEL = '[data-testid="multi-select-panel"]';
// The shared-tags popover. Chips are scoped to it because the canvas nodes
// render their own `[data-tag]` badges.
const TAGS_POPOVER = '[data-slot="popover-content"]';
// The popover's input; the node editor's field keeps `#step-tags`.
const SHARED_TAGS_INPUT = '#shared-step-tags';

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
 * Start plus three steps, A and B sharing `env=prod`, B alone carrying
 * `risk=high`, C tagged on its own.
 */
function threeStepsGraph(): EditorGraph {
  return {
    nodes: [
      { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
      {
        id: 'step_a',
        type: 'step',
        name: 'Step A',
        handler: 'probe.connectivity',
        tags: { env: 'prod' },
        position_x: 100,
        position_y: 260,
      },
      {
        id: 'step_b',
        type: 'step',
        name: 'Step B',
        handler: 'probe.connectivity',
        tags: { env: 'prod', risk: 'high' },
        position_x: 400,
        position_y: 260,
      },
      {
        id: 'step_c',
        type: 'step',
        name: 'Step C',
        handler: 'probe.connectivity',
        tags: { owner: 'ops' },
        position_x: 700,
        position_y: 260,
      },
    ],
    edges: [
      { id: 'e1', source: 'start_1', target: 'step_a', source_outcome: 'start' },
      { id: 'e2', source: 'step_a', target: 'step_b', source_outcome: 'success' },
      { id: 'e3', source: 'step_b', target: 'step_c', source_outcome: 'success' },
    ],
  };
}

/**
 * Start, a loop whose body is the step "Body" (its position is relative to
 * the loop frame, as the editor stores container children), and "Step C"
 * outside the loop.
 */
function loopGraph(): EditorGraph {
  return {
    nodes: [
      { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
      {
        id: 'loop_1',
        type: 'loop',
        name: 'Loop',
        loop_mode: 'count',
        count: 2,
        position_x: 100,
        position_y: 240,
        width: 380,
        height: 240,
      },
      {
        id: 'body_1',
        type: 'step',
        name: 'Body',
        handler: 'probe.connectivity',
        scope_id: 'loop_1',
        position_x: 40,
        position_y: 60,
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
      {
        id: 'step_c',
        type: 'step',
        name: 'Step C',
        handler: 'probe.connectivity',
        position_x: 600,
        position_y: 260,
      },
    ],
    edges: [{ id: 'e1', source: 'start_1', target: 'loop_1', source_outcome: 'start' }],
  };
}

/**
 * Mock the editor's routes around a fixed graph and capture the graph the
 * editor PUTs on Save Draft.
 */
async function mockEditorRoutes(
  page: Page,
  graph: EditorGraph = threeStepsGraph(),
): Promise<{ saved: () => SavedGraph | null }> {
  let savedGraph: SavedGraph | null = null;

  let flowDetail: { definition_json: { graph: Record<string, unknown> } } & Record<
    string,
    unknown
  > = {
    ...mockData.flows.preChangeChecks,
    definition_json: { graph },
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
        const body = route.request().postDataJSON() as { graph?: SavedGraph };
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

  return { saved: () => savedGraph };
}

async function openEditor(page: Page) {
  const flowRow = page.locator('table tbody tr').filter({ hasText: 'Pre-Change Checks' });
  await flowRow.getByRole('button', { name: 'Open menu' }).click();
  await page.getByRole('menuitem', { name: 'Edit' }).click();
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
}

function graphNode(page: Page, name: string) {
  return page.getByRole('application').getByText(name, { exact: true }).first();
}

/** Select `first`, then ctrl-click `second`, and wait for the multi-selection group. */
async function selectPair(page: Page, first: string, second: string) {
  const nodeA = graphNode(page, first);
  const nodeB = graphNode(page, second);
  await expect(nodeA).toBeVisible({ timeout: 15000 });
  await expect(nodeB).toBeVisible();

  // A freshly rendered node can take the click before React Flow has wired
  // up selection, so retry the single select until its toolbar shows.
  await expect(async () => {
    await nodeA.click({ force: true });
    await expect(page.getByRole('button', { name: 'Edit node' })).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });

  // One node selected: no multi-selection group.
  await expect(page.locator(MULTI_PANEL)).toHaveCount(0);

  await nodeB.click({ modifiers: ['Control'], force: true });
  const panel = page.locator(MULTI_PANEL);
  await expect(panel).toBeVisible({ timeout: 5000 });
  await expect(panel).toContainText('2 selected');
  return panel;
}

async function saveDraft(page: Page, saved: () => SavedGraph | null) {
  await page.getByRole('button', { name: 'Save Draft' }).click();
  await expect.poll(saved, { timeout: 15000 }).not.toBeNull();
  return saved() as SavedGraph;
}

function nodesByName(graph: SavedGraph) {
  return new Map((graph.nodes ?? []).map((node) => [node.name, node]));
}

test.describe('Graph editor multi-selection', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('shared tags edit applies to every selected step and leaves the rest alone', async ({
    page,
  }) => {
    await openFlowsPage(page);
    const { saved } = await mockEditorRoutes(page);
    await openEditor(page);

    const panel = await selectPair(page, 'Step A', 'Step B');
    await panel.getByRole('button', { name: 'Edit tags of selected steps' }).click();

    // The shared pair shows as a chip; the pair only B carries is listed
    // read-only with its count.
    const popover = page.locator(TAGS_POPOVER);
    await expect(popover.locator('[data-tag="env=prod"]')).toBeVisible({ timeout: 5000 });
    await expect(popover.getByText('Only on some steps')).toBeVisible();
    await expect(popover.getByText('risk=high')).toBeVisible();
    await expect(popover.getByText('(1/2)')).toBeVisible();
    await expect(popover.locator('[data-tag="risk=high"]')).toHaveCount(0);

    const input = popover.locator(SHARED_TAGS_INPUT);
    await input.fill('team=net');
    await input.press('Enter');
    await expect(popover.locator('[data-tag="team=net"]')).toBeVisible();

    // Close the popover before reaching for the header's Save Draft.
    await page.keyboard.press('Escape');
    await expect(page.locator(SHARED_TAGS_INPUT)).toHaveCount(0);

    const graph = await saveDraft(page, saved);
    const byId = new Map((graph.nodes ?? []).map((node) => [node.id, node]));
    expect(byId.get('step_a')?.tags).toEqual({ env: 'prod', team: 'net' });
    expect(byId.get('step_b')?.tags).toEqual({ env: 'prod', risk: 'high', team: 'net' });
    expect(byId.get('step_c')?.tags).toEqual({ owner: 'ops' });
  });

  test('removing a shared chip drops that key from every selected step', async ({ page }) => {
    await openFlowsPage(page);
    const { saved } = await mockEditorRoutes(page);
    await openEditor(page);

    const panel = await selectPair(page, 'Step A', 'Step B');
    await panel.getByRole('button', { name: 'Edit tags of selected steps' }).click();
    const popover = page.locator(TAGS_POPOVER);
    await expect(popover.locator('[data-tag="env=prod"]')).toBeVisible({ timeout: 5000 });
    await popover.getByRole('button', { name: 'Remove env=prod' }).click();
    await expect(popover.locator('[data-tag="env=prod"]')).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(popover).toHaveCount(0);

    const graph = await saveDraft(page, saved);
    const byId = new Map((graph.nodes ?? []).map((node) => [node.id, node]));
    expect(byId.get('step_a')?.tags).toBeUndefined();
    expect(byId.get('step_b')?.tags).toEqual({ risk: 'high' });
    expect(byId.get('step_c')?.tags).toEqual({ owner: 'ops' });
  });

  test('a shared add is refused when it would push one selected step past the cap', async ({
    page,
  }) => {
    await openFlowsPage(page);
    // B carries the shared `env=prod` plus eleven of its own: twelve, the
    // limit. The popover shows one chip, so the cap must count B's own tags.
    const graph = threeStepsGraph();
    const stepB = graph.nodes.find((node) => node.id === 'step_b') as ApiNode;
    stepB.tags = {
      env: 'prod',
      ...Object.fromEntries(
        Array.from({ length: 11 }, (_, i) => [`k${String(i + 1).padStart(2, '0')}`, 'v']),
      ),
    };
    const { saved } = await mockEditorRoutes(page, graph);
    await openEditor(page);

    const panel = await selectPair(page, 'Step A', 'Step B');
    await panel.getByRole('button', { name: 'Edit tags of selected steps' }).click();
    const popover = page.locator(TAGS_POPOVER);
    await expect(popover.locator('[data-tag="env=prod"]')).toBeVisible({ timeout: 5000 });

    const input = popover.locator(SHARED_TAGS_INPUT);
    await input.fill('team=net');
    await input.press('Enter');
    await expect(
      popover.getByText('Adding this tag would give "Step B" more than 12 tags'),
    ).toBeVisible();
    // The pair stays in the slot, not as a chip, and nothing reaches the graph.
    await expect(popover.locator('[data-tag="team=net"]')).toHaveCount(0);
    await expect(input).toHaveValue('team=net');
    await expect(page.getByRole('button', { name: 'Save Draft' })).toBeDisabled();
    expect(saved()).toBeNull();
  });

  test('a shared add undone by a remove leaves the editor clean, and key order survives a save', async ({
    page,
  }) => {
    await openFlowsPage(page);
    const { saved } = await mockEditorRoutes(page);
    await openEditor(page);

    const saveButton = page.getByRole('button', { name: 'Save Draft' });
    const panel = await selectPair(page, 'Step A', 'Step B');
    await expect(saveButton).toBeDisabled();
    await panel.getByRole('button', { name: 'Edit tags of selected steps' }).click();
    const popover = page.locator(TAGS_POPOVER);
    const input = popover.locator(SHARED_TAGS_INPUT);
    await expect(popover.locator('[data-tag="env=prod"]')).toBeVisible({ timeout: 5000 });

    await input.fill('team=net');
    await input.press('Enter');
    await expect(popover.locator('[data-tag="team=net"]')).toBeVisible();
    await expect(saveButton).toBeEnabled();

    // Taking the pair back leaves every node's map as loaded, same key order
    // included, so there is nothing to save.
    await popover.getByRole('button', { name: 'Remove team=net' }).click();
    await expect(popover.locator('[data-tag="team=net"]')).toHaveCount(0);
    await expect(saveButton).toBeDisabled();

    // Added for good: the pair goes last and B's own `risk` keeps its place
    // between the shared `env` and the new key.
    await input.fill('team=net');
    await input.press('Enter');
    await expect(popover.locator('[data-tag="team=net"]')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(popover).toHaveCount(0);

    const graph = await saveDraft(page, saved);
    const byId = new Map((graph.nodes ?? []).map((node) => [node.id, node]));
    expect(Object.keys(byId.get('step_a')?.tags ?? {})).toEqual(['env', 'team']);
    expect(Object.keys(byId.get('step_b')?.tags ?? {})).toEqual(['env', 'risk', 'team']);
  });

  test('the node editor and the shared-tags popover can be open together', async ({ page }) => {
    await openFlowsPage(page);
    // B sits under A: the editor's side panel covers the right of the canvas
    // once it opens, and a click there would land on the panel.
    const graph = threeStepsGraph();
    const stepB = graph.nodes.find((node) => node.id === 'step_b') as ApiNode;
    stepB.position_x = 100;
    stepB.position_y = 420;
    await mockEditorRoutes(page, graph);
    await openEditor(page);

    // Open A's editor, then extend the selection to B: the editor stays.
    const nodeA = graphNode(page, 'Step A');
    await expect(nodeA).toBeVisible({ timeout: 15000 });
    await expect(async () => {
      await nodeA.click({ force: true });
      await expect(page.getByRole('button', { name: 'Edit node' })).toBeVisible({ timeout: 1000 });
    }).toPass({ timeout: 15000 });
    await page.getByRole('button', { name: 'Edit node' }).click();
    await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
    await openStepSection(page, 'Step');
    const editorInput = page.locator('#step-tags');
    await expect(editorInput).toBeVisible();

    await graphNode(page, 'Step B').click({ modifiers: ['Control'], force: true });
    const panel = page.locator(MULTI_PANEL);
    await expect(panel).toContainText('2 selected', { timeout: 5000 });
    const popover = page.locator(TAGS_POPOVER);
    const sharedInput = popover.locator(SHARED_TAGS_INPUT);
    // React Flow's selection frame focuses itself for keyboard use; on a slow
    // render that focus can land after the popover opened and dismiss it, so
    // opening is retried until the field is up.
    await expect(async () => {
      await panel.getByRole('button', { name: 'Edit tags of selected steps' }).click();
      await expect(sharedInput).toBeVisible({ timeout: 1500 });
    }).toPass({ timeout: 15000 });

    // Two fields, two ids: each label and locator addresses its own input.
    await expect(page.locator('#step-tags')).toHaveCount(1);
    await expect(page.locator(SHARED_TAGS_INPUT)).toHaveCount(1);
    await expect(editorInput).toBeVisible();

    await sharedInput.fill('team=net');
    await sharedInput.press('Enter');
    await expect(popover.locator('[data-tag="team=net"]')).toBeVisible();
    // A's editor shows A's map, which just gained the pair.
    await expect(editorInput.locator('xpath=..').locator('[data-tag="team=net"]')).toBeVisible();
  });

  test('Clone duplicates every selected node and selects the copies', async ({ page }) => {
    await openFlowsPage(page);
    const { saved } = await mockEditorRoutes(page);
    await openEditor(page);

    const panel = await selectPair(page, 'Step A', 'Step B');
    await panel.getByRole('button', { name: 'Clone selected nodes' }).click();

    const graph = getGraphEditorRegion(page);
    await expect(graph.getByText('Step A (copy)', { exact: true })).toBeVisible({ timeout: 5000 });
    await expect(graph.getByText('Step B (copy)', { exact: true })).toBeVisible();
    await expect(graph.getByText(/\(copy\)$/)).toHaveCount(2);
    // The selection moved onto the copies, so the group stays up for them.
    await expect(panel).toContainText('2 selected');

    const savedGraph = await saveDraft(page, saved);
    const steps = (savedGraph.nodes ?? []).filter((node) => node.type === 'step');
    expect(steps).toHaveLength(5);
    const copies = steps.filter((node) => node.name?.endsWith('(copy)'));
    expect(copies.map((node) => node.name).sort()).toEqual(['Step A (copy)', 'Step B (copy)']);
    // Copies keep their source's tags and get no edges.
    expect(copies.find((node) => node.name === 'Step B (copy)')?.tags).toEqual({
      env: 'prod',
      risk: 'high',
    });
    const copyIds = new Set(copies.map((node) => node.id));
    expect(
      (savedGraph.edges ?? []).filter(
        (edge) => copyIds.has(edge.source as string) || copyIds.has(edge.target as string),
      ),
    ).toHaveLength(0);
  });

  test('Clone of a loop with its body keeps the body inside the loop copy', async ({ page }) => {
    await openFlowsPage(page);
    const { saved } = await mockEditorRoutes(page, loopGraph());
    await openEditor(page);

    const panel = await selectPair(page, 'Loop', 'Body');
    await panel.getByRole('button', { name: 'Clone selected nodes' }).click();

    const graph = getGraphEditorRegion(page);
    await expect(graph.getByText('Loop (copy)', { exact: true })).toBeVisible({ timeout: 5000 });
    await expect(graph.getByText('Body (copy)', { exact: true })).toBeVisible();
    // The loop's fresh end port is an implicit companion, never selected.
    await expect(panel).toContainText('2 selected');

    const byName = nodesByName(await saveDraft(page, saved));
    const loopCopy = byName.get('Loop (copy)');
    const bodyCopy = byName.get('Body (copy)');
    expect(loopCopy).toBeDefined();
    expect(bodyCopy).toBeDefined();
    // The frame takes the offset and keeps its size; the body is a child of
    // the copy at its original position within the frame, so it lands where
    // it sat in the original — not at canvas coordinates near the origin.
    expect([loopCopy?.position_x, loopCopy?.position_y]).toEqual([150, 290]);
    expect([loopCopy?.width, loopCopy?.height]).toEqual([380, 240]);
    expect(bodyCopy?.scope_id).toBe(loopCopy?.id);
    expect([bodyCopy?.position_x, bodyCopy?.position_y]).toEqual([40, 60]);
    // The copy has its own docked end port.
    const ends = (byName.size ? [...byName.values()] : []).filter(
      (node) => node.type === 'loop_end' && node.scope_id === loopCopy?.id,
    );
    expect(ends).toHaveLength(1);
    expect(ends[0].loop_ref).toBe(loopCopy?.id);
    // The original is untouched.
    expect(byName.get('Body')?.scope_id).toBe('loop_1');
  });

  test('Clone of a loop body without its loop keeps the copy in the same loop', async ({
    page,
  }) => {
    await openFlowsPage(page);
    const { saved } = await mockEditorRoutes(page, loopGraph());
    await openEditor(page);

    const panel = await selectPair(page, 'Body', 'Step C');
    await panel.getByRole('button', { name: 'Clone selected nodes' }).click();

    const graph = getGraphEditorRegion(page);
    await expect(graph.getByText('Body (copy)', { exact: true })).toBeVisible({ timeout: 5000 });
    await expect(graph.getByText('Step C (copy)', { exact: true })).toBeVisible();

    const byName = nodesByName(await saveDraft(page, saved));
    const bodyCopy = byName.get('Body (copy)');
    const stepCCopy = byName.get('Step C (copy)');
    // Still a child of the original loop, offset within the frame.
    expect(bodyCopy?.scope_id).toBe('loop_1');
    expect([bodyCopy?.position_x, bodyCopy?.position_y]).toEqual([90, 110]);
    // A top-level node clones top-level, offset on the canvas.
    expect(stepCCopy?.scope_id).toBeUndefined();
    expect([stepCCopy?.position_x, stepCCopy?.position_y]).toEqual([650, 310]);
  });

  test('Delete removes every selected node after one confirmation', async ({ page }) => {
    await openFlowsPage(page);
    const { saved } = await mockEditorRoutes(page);
    await openEditor(page);

    const panel = await selectPair(page, 'Step A', 'Step B');
    await panel.getByRole('button', { name: 'Delete selected nodes' }).click();

    const dialog = page.getByRole('dialog');
    await expect(dialog.getByText('Delete 2 nodes')).toBeVisible({ timeout: 5000 });
    await expect(dialog).toContainText('3 connection(s)');
    await dialog.getByRole('button', { name: 'Delete' }).click();

    const graph = getGraphEditorRegion(page);
    await expect(graph.getByText('Step A', { exact: true })).toHaveCount(0);
    await expect(graph.getByText('Step B', { exact: true })).toHaveCount(0);
    await expect(graph.getByText('Step C', { exact: true })).toBeVisible();
    await expect(page.locator(MULTI_PANEL)).toHaveCount(0);

    const savedGraph = await saveDraft(page, saved);
    const ids = (savedGraph.nodes ?? []).map((node) => node.id);
    expect(ids).not.toContain('step_a');
    expect(ids).not.toContain('step_b');
    expect(ids).toContain('step_c');
    expect(ids).toContain('start_1');
    // Every edge touching a removed node went with it.
    expect(savedGraph.edges ?? []).toHaveLength(0);
  });
});
