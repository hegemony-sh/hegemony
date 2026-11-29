// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Projected trigger nodes in the flow graph editor: a render-time-only
 * overlay showing how a flow gets started (Manual, schedules, webhooks),
 * attached to the Start node by dashed edges. Covers the trigger side panel
 * actions, the Triggers visibility toggle (localStorage-persisted), and the
 * safety guarantees — projections never dirty the editor, never reach save
 * payloads, and cannot be deleted from the canvas.
 *
 * Projected nodes pre-declare their measured size (they are render-time-only
 * and never enter React Flow state, so a DOM measurement could not persist
 * onto them); the editor's reveal gate settles normally with the overlay on,
 * and these tests interact with the canvas through real clicks.
 */
import { test, expect } from './fixtures/base';
import type { Locator, Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import {
  createFlow,
  createRunListItem,
  createSchedule,
  createWebhookEndpoint,
  mockData,
} from './mocks/factories';

const SCHEDULE_ID = 'a0000000-0000-4000-8000-000000000201';
const WEBHOOK_ID = 'webhook-trigger-1';

const MANUAL_NODE = '.react-flow__node[data-id="__trigger:manual"]';
const SCHEDULE_NODE = `.react-flow__node[data-id="__trigger:schedule:${SCHEDULE_ID}"]`;
const WEBHOOK_NODE = `.react-flow__node[data-id="__trigger:webhook:${WEBHOOK_ID}"]`;
const ANY_TRIGGER_NODE = '.react-flow__node[data-id^="__trigger"]';

type SavedFlowGraph = {
  nodes?: Array<{ id: string } & Record<string, unknown>>;
  edges?: Array<Record<string, unknown>>;
};

type SavedFlowRequest = {
  name?: string;
  graph?: SavedFlowGraph;
} & Record<string, unknown>;

function seedSchedule() {
  return createSchedule({
    id: SCHEDULE_ID,
    name: 'Nightly Checks',
    flow_id: 'flow-1',
    flow_name: 'Pre-Change Checks',
    schedule_type: 'recurring',
    status: 'active',
    run_at: null,
    cron_expression: '0 2 * * *',
    interval_seconds: null,
    timezone: 'UTC',
    next_run_at: new Date(Date.now() + 7200000).toISOString(),
  });
}

function seedWebhook() {
  return createWebhookEndpoint({
    id: WEBHOOK_ID,
    name: 'Deploy Hook',
    flow_id: 'flow-1',
    flow_name: 'Pre-Change Checks',
    auth_mode: 'hmac_sha256',
  });
}

async function openFlowEditor(page: Page) {
  await page.goto('/flows/flow-1/edit');
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
  // Projected trigger nodes arrive once the schedules/webhooks queries land —
  // after the initial fitView, so the topmost trigger can sit outside the
  // viewport under the page header. Refit so every node is clickable.
  await expect(page.locator(MANUAL_NODE)).toBeAttached({ timeout: 15000 });
  await page.getByRole('button', { name: 'Fit View' }).click();
}

/** Open a projected trigger node's side panel and wait for its content.
 *  Clicks toward the card's bottom-right corner: after fitView the topmost
 *  trigger node can sit under the floating editor toolbar, which would
 *  intercept a center click. */
async function openTriggerPanel(page: Page, nodeSelector: string, panelProbe: Locator) {
  const node = page.locator(nodeSelector);
  await expect(node).toBeAttached({ timeout: 15000 });
  // openFlowEditor fits as soon as the Manual node attaches; the schedule and
  // webhook queries can land after that, leaving their cards outside the fitted
  // viewport. Refit now that this specific node exists.
  await page.getByRole('button', { name: 'Fit View' }).click();
  await expect(node).toBeVisible({ timeout: 15000 });
  await expect(async () => {
    // Relative to the rendered card: with many triggers, fitView zooms out and
    // the card is drawn smaller than its 256x64 layout size.
    const box = await node.boundingBox();
    const position = box ? { x: box.width * 0.7, y: box.height * 0.85 } : undefined;
    await node.click({ position, timeout: 2000 });
    await expect(panelProbe).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
}

test.describe('Flow trigger projection', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page, { schedules: [seedSchedule()], webhooks: [seedWebhook()] });
  });

  test('editor shows Manual, schedule, and webhook trigger nodes with dashed edges', async ({
    page,
  }) => {
    await openFlowEditor(page);

    const manualNode = page.locator(MANUAL_NODE);
    await expect(manualNode).toContainText('Manual');
    await expect(manualNode).toContainText('UI / API start');

    const scheduleNode = page.locator(SCHEDULE_NODE);
    await expect(scheduleNode).toBeAttached();
    await expect(scheduleNode).toContainText('Nightly Checks');
    await expect(scheduleNode).toContainText('Cron (UTC): 0 2 * * *');

    const webhookNode = page.locator(WEBHOOK_NODE);
    await expect(webhookNode).toBeAttached();
    await expect(webhookNode).toContainText('Deploy Hook');
    await expect(webhookNode).toContainText('Webhook · HMAC');

    // Each trigger hangs off the Start node by a dashed projected edge.
    for (const triggerId of [
      '__trigger:manual',
      `__trigger:schedule:${SCHEDULE_ID}`,
      `__trigger:webhook:${WEBHOOK_ID}`,
    ]) {
      const edge = page.locator(`.react-flow__edge[data-id="__trigger-edge:${triggerId}"]`);
      await expect(edge).toBeAttached();
      await expect(edge.locator('path').first()).toHaveAttribute('style', /stroke-dasharray/);
    }
  });

  test('flow detail Graph tab shows the projected trigger nodes read-only', async ({ page }) => {
    await page.goto('/flows/flow-1');
    await expect(page.getByRole('tab', { name: 'Graph' })).toBeVisible({ timeout: 15000 });

    await expect(page.locator(MANUAL_NODE)).toBeAttached({ timeout: 15000 });
    await expect(page.locator(SCHEDULE_NODE)).toContainText('Nightly Checks');
    await expect(page.locator(WEBHOOK_NODE)).toContainText('Deploy Hook');

    // Read-only views get the same Triggers toggle, default on.
    const toggle = page.locator('button[aria-pressed]').filter({ hasText: 'Triggers' });
    await expect(toggle).toHaveAttribute('aria-pressed', 'true');
  });

  test('schedule trigger panel pauses the schedule and the node shows the Paused chip', async ({
    page,
  }) => {
    await openFlowEditor(page);

    const panelHeading = page.getByRole('heading', { name: 'Nightly Checks' });
    await openTriggerPanel(page, SCHEDULE_NODE, panelHeading);

    // Header carries the status badge; the panel lists cadence and next run.
    await expect(panelHeading.locator('..')).toContainText('active');
    await expect(page.getByText('Next run', { exact: true })).toBeVisible();
    await expect(page.getByRole('link', { name: 'View' })).toHaveAttribute(
      'href',
      `/schedules/${SCHEDULE_ID}`,
    );
    await expect(page.getByRole('link', { name: 'Edit', exact: true })).toHaveAttribute(
      'href',
      `/schedules/${SCHEDULE_ID}/edit`,
    );

    const patchRequest = page.waitForRequest(
      (request) =>
        request.method() === 'PATCH' && request.url().includes(`/api/schedules/${SCHEDULE_ID}`),
    );
    await page.getByRole('button', { name: 'Pause', exact: true }).click();
    expect((await patchRequest).postDataJSON()).toEqual({ enabled: false });

    // The mock store reflects the PATCH, so the refetched list projects the
    // node as paused and the panel flips to Resume.
    await expect(page.locator(SCHEDULE_NODE)).toContainText('Paused', { timeout: 15000 });
    await expect(page.getByRole('button', { name: 'Resume', exact: true })).toBeVisible();
    await expect(panelHeading.locator('..')).toContainText('disabled');
  });

  test('webhook trigger panel shows the trigger URL and can disable the endpoint', async ({
    page,
  }) => {
    await openFlowEditor(page);

    const panelHeading = page.getByRole('heading', { name: 'Deploy Hook' });
    await openTriggerPanel(page, WEBHOOK_NODE, panelHeading);

    await expect(panelHeading.locator('..')).toContainText('Enabled');
    // The trigger URL comes from the on-demand detail fetch (path_token is
    // not in the list payload).
    await expect(page.getByText(new RegExp(`/api/hooks/tok-${WEBHOOK_ID}$`))).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('button', { name: 'Copy trigger URL' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'View' })).toHaveAttribute(
      'href',
      `/webhooks/${WEBHOOK_ID}`,
    );

    const patchRequest = page.waitForRequest(
      (request) =>
        request.method() === 'PATCH' && request.url().includes(`/api/webhooks/${WEBHOOK_ID}`),
    );
    await page.getByRole('button', { name: 'Disable', exact: true }).click();
    expect((await patchRequest).postDataJSON()).toEqual({ enabled: false });

    await expect(page.locator(WEBHOOK_NODE)).toContainText('Paused', { timeout: 15000 });
    await expect(page.getByRole('button', { name: 'Enable', exact: true })).toBeVisible();
  });

  test('manual trigger panel offers run start and trigger creation shortcuts', async ({ page }) => {
    await openFlowEditor(page);

    const panelHeading = page.getByRole('heading', { name: 'Manual', exact: true });
    await openTriggerPanel(page, MANUAL_NODE, panelHeading);

    // Committed version exists (v1 in the default versioning mock), so the
    // run shortcut is enabled.
    await expect(page.getByRole('button', { name: 'Start a run' })).toBeEnabled();
    await expect(page.getByRole('button', { name: 'Add schedule' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Add webhook' })).toBeVisible();

    await page.getByRole('button', { name: 'Close', exact: true }).click();
    await expect(panelHeading).not.toBeVisible();
  });

  test('manual trigger panel turns manual runs off and the node shows the Off chip', async ({
    page,
  }) => {
    await openFlowEditor(page);

    const panelHeading = page.getByRole('heading', { name: 'Manual', exact: true });
    await openTriggerPanel(page, MANUAL_NODE, panelHeading);

    await expect(panelHeading.locator('..')).toContainText('on');

    const patchRequest = page.waitForRequest(
      (request) =>
        request.method() === 'PATCH' && request.url().includes('/api/flows/flow-1/manual-runs'),
    );
    await page.getByRole('button', { name: 'Turn off', exact: true }).click();
    expect((await patchRequest).postDataJSON()).toEqual({ manual_runs_enabled: false });

    // The mock store reflects the PATCH, so the refetched list re-projects the
    // card as inactive - "Off" rather than the schedule's "Paused", because
    // there is no cadence to resume.
    await expect(page.locator(MANUAL_NODE)).toContainText('Off', { timeout: 15000 });
    await expect(page.locator(MANUAL_NODE)).toContainText('Turned off for this flow');
    await expect(page.getByRole('button', { name: 'Turn on', exact: true })).toBeVisible();
    // And the flow stops being hand-startable from here.
    await expect(page.getByRole('button', { name: 'Start a run' })).toBeDisabled();
  });

  test('turning Manual off warns when only a paused schedule remains', async ({ page }) => {
    // The count behind this warning must mean "could actually start the flow".
    // A paused schedule is still projected, so counting cards rather than
    // effective triggers would skip the warning for the flow that needs it.
    await setupApiMocks(page, {
      schedules: [{ ...seedSchedule(), status: 'disabled', next_run_at: null }],
      webhooks: [],
    });
    await openFlowEditor(page);

    const panelHeading = page.getByRole('heading', { name: 'Manual', exact: true });
    await openTriggerPanel(page, MANUAL_NODE, panelHeading);
    await page.getByRole('button', { name: 'Turn off', exact: true }).click();

    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('nothing would be able to start it');

    const patchRequest = page.waitForRequest(
      (request) =>
        request.method() === 'PATCH' && request.url().includes('/api/flows/flow-1/manual-runs'),
    );
    await dialog.getByRole('button', { name: 'Turn off', exact: true }).click();
    expect((await patchRequest).postDataJSON()).toEqual({ manual_runs_enabled: false });
    await expect(page.locator(MANUAL_NODE)).toContainText('Off', { timeout: 15000 });
  });

  test('turning Manual off does not warn while an active schedule remains', async ({ page }) => {
    // The other half of the rule: an active schedule does count, so the switch
    // applies straight away with no confirmation.
    await openFlowEditor(page);

    const panelHeading = page.getByRole('heading', { name: 'Manual', exact: true });
    await openTriggerPanel(page, MANUAL_NODE, panelHeading);

    const patchRequest = page.waitForRequest(
      (request) =>
        request.method() === 'PATCH' && request.url().includes('/api/flows/flow-1/manual-runs'),
    );
    await page.getByRole('button', { name: 'Turn off', exact: true }).click();
    expect((await patchRequest).postDataJSON()).toEqual({ manual_runs_enabled: false });
    await expect(page.getByRole('dialog')).toHaveCount(0);
  });

  test('a flow that refuses manual runs disables its Run buttons', async ({ page }) => {
    await setupApiMocks(page, {
      schedules: [seedSchedule()],
      webhooks: [seedWebhook()],
      flows: [createFlow({ id: 'flow-1', name: 'Pre-Change Checks', manual_runs_enabled: false })],
    });

    // The library card's primary action.
    await page.goto('/flows');
    const runButton = page.getByRole('button', { name: 'Run', exact: true }).first();
    await expect(runButton).toBeDisabled({ timeout: 15000 });

    // And the flow detail header's.
    await page.goto('/flows/flow-1');
    await expect(page.getByRole('button', { name: 'Run', exact: true })).toBeDisabled({
      timeout: 15000,
    });
  });

  test('Backspace or Delete on a selected trigger node never deletes it', async ({ page }) => {
    await openFlowEditor(page);

    const panelHeading = page.getByRole('heading', { name: 'Nightly Checks' });
    await openTriggerPanel(page, SCHEDULE_NODE, panelHeading);

    await page.keyboard.press('Backspace');
    await page.keyboard.press('Delete');

    await expect(page.getByText('Delete Node')).toHaveCount(0);
    await expect(page.locator(SCHEDULE_NODE)).toBeAttached();

    // Double-click must not open the node editor panel for trigger nodes.
    await page.locator(SCHEDULE_NODE).dblclick();
    await expect(page.getByRole('button', { name: 'Close node editor' })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: /Edit step/i })).toHaveCount(0);
  });

  test('Triggers toggle hides the projection and persists across reload', async ({ page }) => {
    // Start with the overlay off to also cover the persisted-off load path.
    await page.addInitScript(() => {
      window.localStorage.setItem('flowGraphEditor.showTriggers', 'false');
    });
    await page.goto('/flows/flow-1/edit');
    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

    const toggle = page.locator('button[aria-pressed]').filter({ hasText: 'Triggers' });
    await expect(toggle).toBeVisible({ timeout: 15000 });
    await expect(toggle).toHaveAttribute('aria-pressed', 'false');
    await expect(page.locator(ANY_TRIGGER_NODE)).toHaveCount(0);

    // Toggling on projects the triggers.
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator(MANUAL_NODE)).toBeAttached({ timeout: 15000 });
    await expect(page.locator(SCHEDULE_NODE)).toBeAttached({ timeout: 15000 });
    expect(
      await page.evaluate(() => window.localStorage.getItem('flowGraphEditor.showTriggers')),
    ).toBe('true');

    // Toggling off hides them and persists the choice.
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-pressed', 'false');
    await expect(page.locator(ANY_TRIGGER_NODE)).toHaveCount(0);
    expect(
      await page.evaluate(() => window.localStorage.getItem('flowGraphEditor.showTriggers')),
    ).toBe('false');

    // After a reload the projection stays hidden (localStorage).
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
    await expect(page.locator('.react-flow__node[data-id="start"]')).toBeAttached({
      timeout: 15000,
    });
    await expect(toggle).toHaveAttribute('aria-pressed', 'false');
    await expect(page.locator(ANY_TRIGGER_NODE)).toHaveCount(0);

    // Toggling back shows them again.
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator(MANUAL_NODE)).toBeAttached({ timeout: 15000 });
  });

  test('projection leaves the editor clean and stays out of draft save payloads', async ({
    page,
  }) => {
    await openFlowEditor(page);

    // With trigger nodes present and nothing edited, the versioning toolbar
    // must show no unsaved-changes state.
    const saveDraft = page.getByRole('button', { name: 'Save Draft' });
    await expect(saveDraft).toBeDisabled();

    let savedRequest: SavedFlowRequest | null = null;
    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      async (route) => {
        if (route.request().method() !== 'PUT') {
          await route.fallback();
          return;
        }
        savedRequest = route.request().postDataJSON() as SavedFlowRequest;
        await route.fulfill({
          status: 200,
          json: {
            ...mockData.flows.preChangeChecks,
            name: savedRequest.name ?? mockData.flows.preChangeChecks.name,
            definition_json: { graph: savedRequest.graph ?? {} },
          },
        });
      },
    );

    // A real edit (rename in the header) marks the editor dirty; the trigger
    // projection itself never does.
    await page.getByRole('button', { name: 'Edit flow name' }).click();
    await page.getByRole('textbox', { name: 'Flow name' }).fill('Pre-Change Checks Renamed');
    await page.getByRole('button', { name: 'Save name' }).click();
    await expect(saveDraft).toBeEnabled();

    await saveDraft.click();
    await expect(saveDraft).toBeDisabled();

    expect(savedRequest).not.toBeNull();
    if (!savedRequest) {
      throw new Error('Expected flow update request to be captured');
    }
    // No projected trigger id anywhere in the payload.
    expect(JSON.stringify(savedRequest)).not.toContain('__trigger');
    const savedNodeIds = ((savedRequest as SavedFlowRequest).graph?.nodes ?? []).map(
      (node) => node.id,
    );
    expect(savedNodeIds.sort()).toEqual(['end', 'start']);
  });
});

test.describe('Version-scoped trigger projection', () => {
  test('a trigger pinned to another version is hidden and counted in the Manual panel', async ({
    page,
  }) => {
    // Mock flow-1 has committed_version 1; pin the schedule to v2 so it no
    // longer applies to the version the editor represents.
    await setupApiMocks(page, {
      schedules: [{ ...seedSchedule(), flow_definition_version: 2 }],
      webhooks: [seedWebhook()],
    });
    await openFlowEditor(page);

    await expect(page.locator(WEBHOOK_NODE)).toBeAttached();
    await expect(page.locator(SCHEDULE_NODE)).toHaveCount(0);

    const panelProbe = page.getByText('Runs started by a person from the UI');
    await openTriggerPanel(page, MANUAL_NODE, panelProbe);
    await expect(
      page.getByText('1 trigger is pinned to other flow versions and not shown here.'),
    ).toBeVisible();
  });

  test('a pinned trigger that matches the committed version shows its version chip', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      schedules: [{ ...seedSchedule(), flow_definition_version: 1 }],
      webhooks: [],
    });
    await openFlowEditor(page);

    const scheduleNode = page.locator(SCHEDULE_NODE);
    await expect(scheduleNode).toBeAttached();
    await expect(scheduleNode).toContainText('v1');
  });
});

test.describe('Run detail trigger visualization', () => {
  const RUN_ID = 'run-trigger-viz';

  test('run graph dims applicable triggers and highlights the actual schedule', async ({
    page,
  }) => {
    const run = createRunListItem({
      id: RUN_ID,
      name: 'nightly-run',
      flow_id: 'flow-1',
      flow_name: 'Pre-Change Checks',
      flow_definition_version: 1,
      schedule_id: SCHEDULE_ID,
      schedule_name: 'Nightly Checks',
    });
    await setupApiMocks(page, {
      runs: [run],
      schedules: [seedSchedule()],
      webhooks: [seedWebhook()],
    });

    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByRole('tab', { name: 'Graph' })).toBeVisible({ timeout: 15000 });

    // The actual trigger is highlighted; the other applicable triggers render dimmed.
    const scheduleNode = page.locator(SCHEDULE_NODE);
    await expect(scheduleNode).toBeAttached({ timeout: 15000 });
    await expect(scheduleNode).toContainText('This run');
    await expect(page.locator(MANUAL_NODE)).toBeAttached();
    await expect(page.locator(WEBHOOK_NODE)).toBeAttached();

    // The actual trigger's edge is solid; the dimmed ones stay dashed.
    const actualEdge = page.locator(
      `.react-flow__edge[data-id="__trigger-edge:__trigger:schedule:${SCHEDULE_ID}"]`,
    );
    await expect(actualEdge).toBeAttached();
    await expect(actualEdge.locator('path').first()).not.toHaveAttribute(
      'style',
      /stroke-dasharray/,
    );
    const dimmedEdge = page.locator('.react-flow__edge[data-id="__trigger-edge:__trigger:manual"]');
    await expect(dimmedEdge.locator('path').first()).toHaveAttribute('style', /stroke-dasharray/);

    // The panel names the schedule as this run's trigger.
    const panelHeading = page.getByRole('heading', { name: 'Nightly Checks' });
    await openTriggerPanel(page, SCHEDULE_NODE, panelHeading);
    await expect(page.getByText('This trigger started the run you are viewing.')).toBeVisible();
  });

  test('a deleted actual trigger renders from run provenance', async ({ page }) => {
    const run = createRunListItem({
      id: RUN_ID,
      name: 'orphan-hook-run',
      flow_id: 'flow-1',
      flow_definition_version: 1,
      webhook_endpoint_id: 'webhook-gone',
      webhook_endpoint_name: 'Old Deploy Hook',
    });
    await setupApiMocks(page, { runs: [run], schedules: [], webhooks: [] });

    await page.goto(`/runs/${RUN_ID}`);
    const missingNode = page.locator('.react-flow__node[data-id="__trigger:webhook:webhook-gone"]');
    await expect(missingNode).toBeAttached({ timeout: 15000 });
    await expect(missingNode).toContainText('Old Deploy Hook');
    await expect(missingNode).toContainText('This run');
    await expect(missingNode).toContainText('Deleted');
  });

  test('a subflow-started run shows the Called-by parent node linking to the parent run', async ({
    page,
  }) => {
    const run = createRunListItem({
      id: RUN_ID,
      name: 'child-run',
      flow_id: 'flow-1',
      flow_definition_version: 1,
      parent_run_id: 'run-1',
      parent_run_name: 'upgrade-router-2026-01-17-001',
      parent_flow_name: 'Parent Flow',
    });
    await setupApiMocks(page, { runs: [run], schedules: [], webhooks: [] });

    await page.goto(`/runs/${RUN_ID}`);
    const subflowNode = page.locator('.react-flow__node[data-id="__trigger:subflow"]');
    await expect(subflowNode).toBeAttached({ timeout: 15000 });
    await expect(subflowNode).toContainText('Parent Flow');
    await expect(subflowNode).toContainText('This run');

    const panelHeading = page.getByRole('heading', { name: 'Parent Flow' });
    await openTriggerPanel(page, '.react-flow__node[data-id="__trigger:subflow"]', panelHeading);
    await expect(page.getByRole('link', { name: 'View parent run' })).toHaveAttribute(
      'href',
      '/runs/run-1',
    );
  });
});

test.describe('Parent flow callers', () => {
  function parentFlow(overrides: {
    id: string;
    name: string;
    nodeId: string;
    nodeName: string;
    settings: Record<string, unknown>;
    /** Further flow.run steps in the same parent. */
    moreSteps?: Array<{ nodeId: string; nodeName: string; settings: Record<string, unknown> }>;
    committed_version?: number;
  }) {
    const steps = [
      { nodeId: overrides.nodeId, nodeName: overrides.nodeName, settings: overrides.settings },
      ...(overrides.moreSteps ?? []),
    ];
    return createFlow({
      id: overrides.id,
      name: overrides.name,
      committed_version: overrides.committed_version ?? 3,
      definition_json: {
        schema_version: 2,
        graph: {
          nodes: [
            { id: 'start_1', type: 'start', name: 'Start', position_x: 0, position_y: 0 },
            ...steps.map((step, index) => ({
              id: step.nodeId,
              type: 'step',
              name: step.nodeName,
              handler: 'flow.run',
              config: step.settings,
              position_x: 200 * (index + 1),
              position_y: 0,
            })),
          ],
          edges: [],
        },
      } as never,
    });
  }

  test('flows that call this one appear as trigger nodes, by id and by name', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        mockData.flows.preChangeChecks,
        parentFlow({
          id: 'flow-parent-1',
          name: 'Nightly maintenance wrapper',
          nodeId: 'call_child',
          nodeName: 'Run pre-change checks',
          settings: { flow_id: 'flow-1', version: 1 },
        }),
        parentFlow({
          id: 'flow-parent-2',
          name: 'Weekly audit',
          nodeId: 'audit_child',
          nodeName: 'Audit via child flow',
          settings: { flow_name: 'Pre-Change Checks' },
        }),
      ],
    });
    await openFlowEditor(page);

    // Matched by flow_id, with the step's child-version pin on the card.
    const byId = page.locator('.react-flow__node[data-id="__trigger:caller:flow-parent-1"]');
    await expect(byId).toBeAttached();
    await expect(byId).toContainText('Nightly maintenance wrapper');
    await expect(byId).toContainText('flow.run · Run pre-change checks');
    await expect(byId).toContainText('v1');

    // Matched by flow_name, unpinned.
    const byName = page.locator('.react-flow__node[data-id="__trigger:caller:flow-parent-2"]');
    await expect(byName).toBeAttached();
    await expect(byName).toContainText('Weekly audit');
  });

  test('a caller pinned to another version is hidden', async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        mockData.flows.preChangeChecks,
        parentFlow({
          id: 'flow-parent-1',
          name: 'Nightly maintenance wrapper',
          nodeId: 'call_child',
          nodeName: 'Run pre-change checks',
          // flow-1 is committed at v1, so a step pinned to v2 does not start it.
          settings: { flow_id: 'flow-1', version: 2 },
        }),
      ],
    });
    await openFlowEditor(page);

    await expect(page.locator(MANUAL_NODE)).toBeAttached();
    await expect(
      page.locator('.react-flow__node[data-id="__trigger:caller:flow-parent-1"]'),
    ).toHaveCount(0);
  });

  test('the caller panel confirms the call against the parent committed version', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      flows: [
        mockData.flows.preChangeChecks,
        parentFlow({
          id: 'flow-parent-1',
          name: 'Nightly maintenance wrapper',
          nodeId: 'call_child',
          nodeName: 'Run pre-change checks',
          settings: { flow_id: 'flow-1', version: 1 },
        }),
      ],
    });
    await openFlowEditor(page);

    const panelProbe = page.getByText('Calling step', { exact: true });
    await openTriggerPanel(
      page,
      '.react-flow__node[data-id="__trigger:caller:flow-parent-1"]',
      panelProbe,
    );
    await expect(page.getByText('Run pre-change checks').last()).toBeVisible();
    await expect(page.getByText('v1 (pinned)')).toBeVisible();
    await expect(page.getByText("In the parent's committed version")).toBeVisible();
    await expect(page.getByRole('link', { name: 'Open parent flow' })).toHaveAttribute(
      'href',
      '/flows/flow-parent-1',
    );
  });

  test('a parent calling from several steps is one card whose panel lists every step', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      flows: [
        mockData.flows.preChangeChecks,
        parentFlow({
          id: 'flow-parent-1',
          name: 'CA manual request',
          nodeId: 'mark_running',
          nodeName: 'Mark operation running',
          settings: { flow_id: 'flow-1' },
          moreSteps: [
            {
              nodeId: 'record_failure',
              nodeName: 'Record failure in NetBox',
              settings: { flow_id: 'flow-1' },
            },
            {
              nodeId: 'record_skip',
              nodeName: 'Record skip in NetBox',
              settings: { flow_name: 'Pre-Change Checks' },
            },
          ],
        }),
      ],
    });
    await openFlowEditor(page);

    const card = '.react-flow__node[data-id="__trigger:caller:flow-parent-1"]';
    await expect(page.locator(card)).toContainText('CA manual request');
    await expect(page.locator(card)).toContainText('3 flow.run steps');
    await expect(page.locator('.react-flow__node[data-id^="__trigger:caller:"]')).toHaveCount(1);

    await openTriggerPanel(page, card, page.getByText('Calling steps (3)', { exact: true }));
    for (const step of [
      'Mark operation running',
      'Record failure in NetBox',
      'Record skip in NetBox',
    ]) {
      await expect(page.getByText(step, { exact: true })).toBeVisible();
    }
    await expect(page.getByText('Yes — all 3 steps committed in v3')).toBeVisible();
  });

  test('many parent flows fold into one grouped, filterable overflow list', async ({ page }) => {
    const parents = Array.from({ length: 16 }, (_, index) => {
      const n = String(index + 1).padStart(2, '0');
      return parentFlow({
        id: `flow-parent-${n}`,
        name: `Parent ${n}`,
        nodeId: 'call_child',
        nodeName: `Call checks ${n}`,
        settings: { flow_id: 'flow-1' },
      });
    });
    // Sorts last, so it always lands in the overflow list.
    const zeta = parentFlow({
      id: 'flow-parent-zeta',
      name: 'Zeta CA wrapper',
      nodeId: 'issue',
      nodeName: 'Issue certificate',
      settings: { flow_id: 'flow-1' },
      moreSteps: [
        { nodeId: 'revoke', nodeName: 'Revoke certificate', settings: { flow_id: 'flow-1' } },
      ],
    });
    await setupApiMocks(page, { flows: [mockData.flows.preChangeChecks, ...parents, zeta] });
    await openFlowEditor(page);

    const overflowCard = '.react-flow__node[data-id="__trigger:overflow"]';
    await expect(page.locator(overflowCard)).toContainText('parent flows');
    await openTriggerPanel(page, overflowCard, page.getByText('More triggers', { exact: true }));

    // Parent flows are their own section, link to the parent flow, and name
    // the calling steps under it.
    const parentSection = page.getByRole('region', { name: 'Parent flows' });
    const zetaLink = parentSection.getByRole('link', { name: /Zeta CA wrapper/ });
    await expect(zetaLink).toHaveAttribute('href', '/flows/flow-parent-zeta');
    await expect(zetaLink).toContainText('Issue certificate · Revoke certificate');

    // A step name narrows the list to the parent that calls from it.
    const filter = page.getByRole('searchbox', { name: 'Filter triggers' });
    await filter.fill('revoke');
    await expect(parentSection.getByRole('link')).toHaveCount(1);
    await expect(zetaLink).toBeVisible();

    await filter.fill('no such trigger');
    await expect(
      page.getByText('No trigger in this list matches.', { exact: false }),
    ).toBeVisible();
  });
});

test.describe('Run trigger snapshot', () => {
  test("the run graph shows the triggers recorded with the run, not today's", async ({ page }) => {
    // The run recorded a schedule that has since been renamed and a webhook
    // that has since been deleted; live config also gained a schedule that
    // did not exist when the run ran.
    const run = createRunListItem({
      id: 'run-snapshot',
      name: 'snapshot-run',
      flow_id: 'flow-1',
      flow_name: 'Pre-Change Checks',
      flow_definition_version: 1,
      schedule_id: SCHEDULE_ID,
      schedule_name: 'Nightly Checks (as recorded)',
      triggers_snapshot_json: {
        captured_at: '2026-08-01T10:00:00Z',
        committed_version: 1,
        triggers: [
          {
            kind: 'schedule',
            id: SCHEDULE_ID,
            name: 'Nightly Checks (as recorded)',
            active: true,
            version_pin: 1,
            summary: 'Cron (UTC): 0 2 * * *',
          },
          {
            kind: 'webhook',
            id: 'webhook-gone',
            name: 'Retired Deploy Hook',
            active: true,
            version_pin: null,
            summary: 'Webhook · HMAC',
          },
        ],
      },
    } as never);

    await setupApiMocks(page, {
      runs: [run],
      // Live config today: the schedule was renamed, and a new one appeared.
      schedules: [
        { ...seedSchedule(), name: 'Nightly Checks (renamed since)' },
        createSchedule({
          id: 'a0000000-0000-4000-8000-000000000999',
          name: 'Added after the run',
          flow_id: 'flow-1',
          flow_name: 'Pre-Change Checks',
          schedule_type: 'recurring',
          status: 'active',
          run_at: null,
          cron_expression: '0 5 * * *',
          interval_seconds: null,
          flow_definition_version: 1,
        }),
      ],
      webhooks: [],
    });

    await page.goto('/runs/run-snapshot');
    const scheduleNode = page.locator(SCHEDULE_NODE);
    await expect(scheduleNode).toBeAttached({ timeout: 15000 });

    // The recorded name wins over the current one.
    await expect(scheduleNode).toContainText('Nightly Checks (as recorded)');
    await expect(scheduleNode).toContainText('This run');

    // The webhook that existed then is shown even though it is gone now...
    const retiredWebhook = page.locator(
      '.react-flow__node[data-id="__trigger:webhook:webhook-gone"]',
    );
    await expect(retiredWebhook).toContainText('Retired Deploy Hook');

    // ...and a schedule created after the run does not appear on it.
    await expect(
      page.locator(
        '.react-flow__node[data-id="__trigger:schedule:a0000000-0000-4000-8000-000000000999"]',
      ),
    ).toHaveCount(0);

    // A recorded trigger that no longer exists opens a read-only panel.
    await openTriggerPanel(
      page,
      '.react-flow__node[data-id="__trigger:webhook:webhook-gone"]',
      page.getByText('No longer exists'),
    );
    await expect(page.getByText('recorded with the run', { exact: false })).toBeVisible();
  });
});
