// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Image-pull progress display for container.run steps.
 *
 * The plugin emits throttled pull_progress run events while the Docker image
 * downloads. The UI folds them: the Events tab shows a single in-place
 * updating row (gone once pull_complete lands), and the run graph shows a
 * determinate progress bar on the pulling step node plus a detailed bar in
 * the step detail panel.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const RUN_ID = '22222222-2222-2222-2222-222222222222';
const RUN_ID_DONE = '33333333-3333-3333-3333-333333333333';
const RUN_ID_FALLBACK = '44444444-4444-4444-4444-444444444444';
const RUN_ID_PAGED = '55555555-5555-5555-5555-555555555555';
// Ceiling for waiting on the window to move, not a sleep: the first history
// page is released by the observed refetch, so the scenario does not depend
// on the run detail poll interval or on runner speed.
const WINDOW_MOVE_TIMEOUT_MS = 15000;
const FLOW_ID = 'flow-pull';
const STEP_ID = 'step-pull';
const STEP_RUN_ID = 'sr-pull';
const IMAGE = 'python:3.12';
const FALLBACK_REASON = 'TLS daemon (DOCKER_TLS_VERIFY set)';
const FALLBACK_MESSAGE = `Streaming pull unavailable (${FALLBACK_REASON}); falling back to docker pull`;

/** Which pull outcome a fixture should describe. */
interface PullScenario {
  completed: boolean;
  /** Engine-API pull failed and the docker CLI finished the job. */
  fallback?: boolean;
}

/** Pull milestone events in the RunEvent REST/SSE shape */
function pullEvents(runId: string, opts: PullScenario): Record<string, unknown>[] {
  const base = {
    run_id: runId,
    step_run_id: STEP_RUN_ID,
    step_id: STEP_ID,
    phase: 'IMPLEMENTATION',
    kind: 'progress',
    target_role: null,
    device_id: null,
  };

  // Failure path: the engine-API pull raised, so the handler announces the
  // downgrade once and the CLI finishes it — no byte progress at all.
  if (opts.fallback) {
    return [
      {
        ...base,
        id: 'evt-fb-1',
        ts: '2026-01-20T10:00:01Z',
        seq: 1,
        message: `Pulling image ${IMAGE}...`,
        attrs: { milestone: 'pull_start', image: IMAGE },
      },
      {
        ...base,
        id: 'evt-fb-2',
        ts: '2026-01-20T10:00:02Z',
        seq: 2,
        message: FALLBACK_MESSAGE,
        attrs: { milestone: 'pull_fallback', image: IMAGE, reason: FALLBACK_REASON },
      },
      {
        ...base,
        id: 'evt-fb-3',
        ts: '2026-01-20T10:00:14Z',
        seq: 3,
        message: 'Image pulled in 12.4s (350 MB)',
        attrs: {
          milestone: 'pull_complete',
          image: IMAGE,
          image_pull_duration_seconds: 12.4,
          image_size_bytes: 350_000_000,
          image_up_to_date: false,
          pull_method: 'cli',
        },
      },
    ];
  }

  const events: Record<string, unknown>[] = [
    {
      ...base,
      id: 'evt-pull-1',
      ts: '2026-01-20T10:00:01Z',
      seq: 1,
      message: `Pulling image ${IMAGE}...`,
      attrs: { milestone: 'pull_start', image: IMAGE },
    },
    {
      ...base,
      id: 'evt-pull-2',
      ts: '2026-01-20T10:00:03Z',
      seq: 2,
      message: `Pulling ${IMAGE}: 25% (87.5/350.0 MB, 2/12 layers)`,
      attrs: {
        milestone: 'pull_progress',
        image: IMAGE,
        phase: 'downloading',
        progress_pct: 25.0,
        bytes_current: 87_500_000,
        bytes_total: 350_000_000,
        layers_complete: 2,
        layers_total: 12,
      },
    },
    {
      ...base,
      id: 'evt-pull-3',
      ts: '2026-01-20T10:00:05Z',
      seq: 3,
      message: `Pulling ${IMAGE}: 60% (210.0/350.0 MB, 6/12 layers)`,
      attrs: {
        milestone: 'pull_progress',
        image: IMAGE,
        phase: 'downloading',
        progress_pct: 60.0,
        bytes_current: 210_000_000,
        bytes_total: 350_000_000,
        layers_complete: 6,
        layers_total: 12,
      },
    },
    {
      ...base,
      id: 'evt-pull-4',
      ts: '2026-01-20T10:00:07Z',
      seq: 4,
      message: `Pulling ${IMAGE}: 90% (extracting, 9/12 layers)`,
      attrs: {
        milestone: 'pull_progress',
        image: IMAGE,
        phase: 'extracting',
        progress_pct: 90.0,
        bytes_current: 350_000_000,
        bytes_total: 350_000_000,
        layers_complete: 9,
        layers_total: 12,
      },
    },
  ];
  if (opts.completed) {
    events.push({
      ...base,
      id: 'evt-pull-5',
      ts: '2026-01-20T10:00:09Z',
      seq: 5,
      message: 'Image pulled in 8.2s (350 MB)',
      attrs: {
        milestone: 'pull_complete',
        image: IMAGE,
        image_pull_duration_seconds: 8.2,
        image_size_bytes: 350_000_000,
        image_up_to_date: false,
        bytes_downloaded: 350_000_000,
        pull_method: 'api',
      },
    });
  }
  return events;
}

/** SSE body feeding the same pull milestones into useRunEventStream */
function buildSseBody(runId: string, opts: PullScenario): string {
  const events = pullEvents(runId, opts);
  const frames = [`event: connected\ndata: ${JSON.stringify({ run_id: runId })}\n\n`];
  for (const event of events) {
    frames.push(`event: run_event\ndata: ${JSON.stringify(event)}\n\n`);
  }
  if (opts.completed) {
    // Derived, not hardcoded: scenarios emit different event counts, and a
    // complete frame claiming a seq the stream never sent is a cursor that
    // could mask reconnect bugs.
    const lastSeq = Math.max(...events.map((event) => event.seq as number));
    frames.push(
      `event: complete\ndata: ${JSON.stringify({ run_id: runId, status: 'SUCCESS', last_seq: lastSeq })}\n\n`,
    );
  }
  return frames.join('');
}

/** Flow with one container step node so the run graph renders it */
function pullFlow() {
  return createFlow({
    id: FLOW_ID,
    name: 'Pull Progress Flow',
    definition_json: {
      graph: {
        nodes: [
          { id: 'start', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
          { id: STEP_ID, type: 'step', name: 'Pull Step', position_x: 100, position_y: 250 },
          {
            id: 'end',
            type: 'terminal',
            name: 'End',
            terminal_status: 'success',
            position_x: 100,
            position_y: 400,
          },
        ],
        edges: [
          { source: 'start', source_outcome: 'start', target: STEP_ID, type: 'execution' },
          { source: STEP_ID, source_outcome: 'success', target: 'end', type: 'execution' },
        ],
      },
    },
  });
}

function runDetail(runId: string, name: string, opts: PullScenario) {
  return {
    run: {
      id: runId,
      name,
      status: 'RUNNING',
      flow_id: FLOW_ID,
      flow_name: 'Pull Progress Flow',
      flow_definition_version: 1,
      flow_definition_id: FLOW_ID,
      display_targets_json: { primary: ['router-01'] },
      params_json: null,
      related_targets_json: null,
      started_at: '2026-01-20T10:00:00Z',
      finished_at: null,
      duration: null,
      created_at: '2026-01-20T10:00:00Z',
      updated_at: '2026-01-20T10:00:00Z',
    },
    step_runs: [
      {
        id: STEP_RUN_ID,
        run_id: runId,
        step_id: STEP_ID,
        name: 'Pull Step',
        tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
        handler: 'container.run',
        sequence: 1,
        status: 'RUNNING',
        started_at: '2026-01-20T10:00:00Z',
        finished_at: null,
        attempt: 1,
        max_attempts: 1,
        error: null,
        result_json: null,
      },
    ],
    events: pullEvents(runId, opts),
    artifacts: [],
    approvals: [],
  };
}

async function setupPullMocks(page: Page): Promise<() => boolean> {
  await setupApiMocks(page, { flows: [pullFlow()] });

  await page.route('**/api/auth/bff/ticket', async (route) => {
    await route.fulfill({
      status: 200,
      json: { ticket: 'e2e-test-ticket', expires_in: 30 },
    });
  });

  const scenarios = [
    { runId: RUN_ID, name: 'pull-in-progress-test', opts: { completed: false } },
    { runId: RUN_ID_DONE, name: 'pull-completed-test', opts: { completed: true } },
    {
      runId: RUN_ID_FALLBACK,
      name: 'pull-fallback-test',
      opts: { completed: true, fallback: true },
    },
  ] satisfies { runId: string; name: string; opts: PullScenario }[];

  // SSE endpoint — each run streams the milestones its scenario describes
  await page.route(/\/api\/bff\/runs\/.*\/events\/stream/, async (route) => {
    const url = route.request().url();
    const scenario = scenarios.find((s) => url.includes(s.runId)) ?? scenarios[0];
    await route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      headers: {
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
      },
      body: buildSseBody(scenario.runId, scenario.opts),
    });
  });

  for (const { runId, name, opts } of scenarios) {
    await page.route(`**/api/runs/${runId}`, async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ status: 200, json: runDetail(runId, name, opts) });
      } else {
        await route.fallback();
      }
    });
    // The Events tab pages the full history from here on open. Serving the
    // whole run in one page exercises that loader end to end.
    await page.route(`**/api/runs/${runId}/events*`, (route) =>
      route.fulfill({
        status: 200,
        json: {
          events: pullEvents(runId, opts),
          next_seq: null,
          has_more: false,
        },
      }),
    );
    await page.route(`**/api/runs/${runId}/monitors`, (route) =>
      route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
    );
    await page.route(`**/api/runs/${runId}/approvals`, (route) =>
      route.fulfill({ status: 200, json: [] }),
    );
  }

  return setupPagedHistoryMocks(page);
}

/**
 * A run whose history must be paged, and whose payload window slides exactly
 * once while the first page is still in flight.
 *
 * `GET /runs/{id}` serves only the newest two events. It advances by one on
 * the first poll that lands *after* the backfill has started — sequencing it
 * off the request rather than off a call count, since the run detail poll and
 * the SSE refetch both fire well before the Events tab is even opened — and
 * then holds still forever. That is the shape that used to lose data: one
 * change cancels the in-flight pass, and with the window quiet afterwards
 * nothing ever schedules a successor.
 *
 * The oldest event exists *only* in the first history page, so it renders if
 * and only if that page survives the change.
 */
async function setupPagedHistoryMocks(page: Page): Promise<() => boolean> {
  const events = pullEvents(RUN_ID_PAGED, { completed: true });
  let backfillStarted = false;
  let windowAdvanced = false;

  await page.route(`**/api/runs/${RUN_ID_PAGED}`, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    if (backfillStarted) windowAdvanced = true;
    const window = windowAdvanced ? events.slice(3, 5) : events.slice(2, 4);
    const detail = runDetail(RUN_ID_PAGED, 'pull-paged-test', { completed: true });
    await route.fulfill({ status: 200, json: { ...detail, events: window } });
  });

  await page.route(`**/api/runs/${RUN_ID_PAGED}/events*`, async (route) => {
    const afterSeq = new URL(route.request().url()).searchParams.get('after_seq');
    if (afterSeq == null) {
      backfillStarted = true;
      // Hold the page until the window has actually moved. A fixed sleep
      // would pass for the wrong reason if the poll interval ever changed:
      // the refetch is the thing under test, not the delay.
      await expect.poll(() => windowAdvanced, { timeout: WINDOW_MOVE_TIMEOUT_MS }).toBe(true);
      await route.fulfill({
        status: 200,
        json: { events: events.slice(0, 2), next_seq: 2, has_more: true },
      });
      return;
    }
    await route.fulfill({
      status: 200,
      json: { events: events.slice(2), next_seq: null, has_more: false },
    });
  });

  await page.route(`**/api/runs/${RUN_ID_PAGED}/monitors`, (route) =>
    route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
  );
  await page.route(`**/api/runs/${RUN_ID_PAGED}/approvals`, (route) =>
    route.fulfill({ status: 200, json: [] }),
  );

  return () => windowAdvanced;
}

test.describe('Container image pull progress @smoke', () => {
  let windowMoved: () => boolean;

  test.beforeEach(async ({ page }) => {
    windowMoved = await setupPullMocks(page);
  });

  test('events tab folds pull_progress into a single updating row', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('pull-in-progress-test')).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: /events/i }).click();

    // pull_start row and only the LATEST progress row are visible
    await expect(page.getByText(`Pulling image ${IMAGE}...`)).toBeVisible({ timeout: 10000 });
    await expect(page.getByText(/90% \(extracting, 9\/12 layers\)/)).toBeVisible();
    await expect(page.getByText(/25%/)).toHaveCount(0);
    await expect(page.getByText(/60%/)).toHaveCount(0);
  });

  test('events tab hides progress rows after pull_complete', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID_DONE}`);
    await expect(page.getByText('pull-completed-test')).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: /events/i }).click();

    // pull_start + pull_complete remain; every progress row is folded away
    await expect(page.getByText(`Pulling image ${IMAGE}...`)).toBeVisible({ timeout: 10000 });
    await expect(page.getByText('Image pulled in 8.2s (350 MB)')).toBeVisible();
    await expect(page.getByText(/90%/)).toHaveCount(0);
    await expect(page.getByText(/25%/)).toHaveCount(0);
  });

  test('events tab surfaces a pull that fell back to the docker CLI', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID_FALLBACK}`);
    await expect(page.getByText('pull-fallback-test')).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: /events/i }).click();

    // The downgrade is stated outright, not silently swallowed, and the pull
    // still reports completion afterwards
    await expect(page.getByText(FALLBACK_MESSAGE)).toBeVisible({ timeout: 10000 });
    await expect(page.getByText('Image pulled in 12.4s (350 MB)')).toBeVisible();
    // No byte progress on this path — nothing to fold into a percent row
    await expect(page.getByText(/Pulling python:3\.12: \d+%/)).toHaveCount(0);
    await expect(page.getByRole('progressbar')).toHaveCount(0);
  });

  test('events tab pages in milestones without downloading output', async ({ page }) => {
    const historyRequests: string[] = [];
    page.on('request', (request) => {
      const url = request.url();
      // The SSE stream lives under /api/bff/... and is not this endpoint
      if (url.includes(`/api/runs/${RUN_ID}/events?`)) historyRequests.push(url);
    });

    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('pull-in-progress-test')).toBeVisible({ timeout: 15000 });
    await page.getByRole('tab', { name: /events/i }).click();
    await expect(page.getByText(`Pulling image ${IMAGE}...`)).toBeVisible({ timeout: 10000 });

    expect(historyRequests.length).toBeGreaterThan(0);
    // Output lines are the Logs tab's business and dominate a noisy run's
    // event count; fetching them here only to discard them is the waste this
    // filter exists to remove.
    for (const url of historyRequests) {
      expect(url).toContain('output=exclude');
    }
  });

  test('events arriving mid-backfill do not truncate the history', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID_PAGED}`);
    await expect(page.getByText('pull-paged-test')).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: /events/i }).click();

    // The window's own rows show immediately; the run detail poll then slides
    // the window while the first history page is still in flight.
    await expect(page.getByText('Image pulled in 8.2s (350 MB)')).toBeVisible({ timeout: 15000 });

    // This row is only ever delivered by that first page. A backfill aborted
    // by the window moving would drop it and never come back for it.
    await expect(page.getByText(`Pulling image ${IMAGE}...`)).toBeVisible({ timeout: 20000 });

    // Without this the test could pass having never exercised the refetch.
    expect(windowMoved(), 'the run window must move during the backfill').toBe(true);
  });

  test('graph node shows progress bar and detail panel shows bytes', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('pull-in-progress-test')).toBeVisible({ timeout: 15000 });

    // Compact bar on the running step node (graph is the default tab); the
    // displayed value is the latest SSE pull_progress percent
    const nodeBar = page.getByRole('progressbar').first();
    await expect(nodeBar).toBeVisible({ timeout: 10000 });
    await expect(nodeBar).toHaveAttribute('aria-valuenow', '90');

    // Click the node to open the step detail panel with the full bar
    // (force: the running node's pulse animation never settles Playwright's
    // stability check)
    await page.getByText('Pull Step', { exact: true }).first().click({ force: true });
    await expect(page.getByText('Pulling Image')).toBeVisible({ timeout: 10000 });
    await expect(page.getByText(IMAGE, { exact: true }).first()).toBeVisible();
    await expect(page.getByText(/9\/12 layers/).first()).toBeVisible();
  });

  test('graph nodes stay visible while a status update lands', async ({ page }) => {
    // A node hidden even for one frame lets a click fall through to the
    // canvas, so record every node that is switched to hidden. Nodes that
    // mount hidden before their first measurement are not style changes and
    // do not count.
    await page.addInitScript(() => {
      const hidden: string[] = [];
      (window as unknown as { hiddenNodes: string[] }).hiddenNodes = hidden;
      new MutationObserver((records) => {
        for (const { target } of records) {
          if (
            target instanceof HTMLElement &&
            target.classList.contains('react-flow__node') &&
            target.style.visibility === 'hidden'
          ) {
            hidden.push(target.dataset.id ?? '');
          }
        }
      }).observe(document, { subtree: true, attributes: true, attributeFilter: ['style'] });
    });

    let stepStatus = 'RUNNING';
    await page.route(`**/api/runs/${RUN_ID}`, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      const detail = runDetail(RUN_ID, 'pull-in-progress-test', { completed: false });
      const step_runs = detail.step_runs.map((sr) => ({ ...sr, status: stepStatus }));
      await route.fulfill({ status: 200, json: { ...detail, step_runs } });
    });

    await page.goto(`/runs/${RUN_ID}`);
    const stepNode = page.locator('.react-flow__node').filter({ hasText: 'Pull Step' });
    await expect(stepNode.getByText('running', { exact: true })).toBeVisible({ timeout: 15000 });

    // The next run detail poll delivers the new status to the open graph
    stepStatus = 'SUCCESS';
    await expect(stepNode.getByText('success', { exact: true })).toBeVisible({ timeout: 10000 });

    const hiddenNodes = await page.evaluate(
      () => (window as unknown as { hiddenNodes: string[] }).hiddenNodes,
    );
    expect(hiddenNodes).toEqual([]);
  });
});
