// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Live countdown on a running general.sleep step.
 *
 * When the sleep timer starts, the worker stamps its end (`waiting_until`)
 * and length (`sleep_seconds`) on the step run's result output. The run
 * graph shows the time left and a filling bar on the step node, and the step
 * detail panel shows the same with the wake-up time.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const RUN_ID = '66666666-6666-6666-6666-666666666666';
const FLOW_ID = 'flow-sleep';
const STEP_ID = 'step-sleep';
const SLEEP_SECONDS = 300;
const ELAPSED_SECONDS = 72;

function sleepFlow() {
  return createFlow({
    id: FLOW_ID,
    name: 'Sleep Countdown Flow',
    definition_json: {
      graph: {
        nodes: [
          { id: 'start', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
          {
            id: STEP_ID,
            type: 'step',
            name: 'Wait for BGP',
            handler: 'general.sleep',
            config: { duration_seconds: SLEEP_SECONDS },
            position_x: 100,
            position_y: 250,
          },
          {
            id: 'end',
            type: 'terminal',
            name: 'End',
            terminal_status: 'success',
            position_x: 100,
            position_y: 450,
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

function runDetail(waitingUntil: string, startedAt: string) {
  return {
    run: {
      id: RUN_ID,
      name: 'sleep-countdown-test',
      status: 'RUNNING',
      flow_id: FLOW_ID,
      flow_name: 'Sleep Countdown Flow',
      flow_definition_version: 1,
      flow_definition_id: FLOW_ID,
      display_targets_json: null,
      params_json: null,
      related_targets_json: null,
      started_at: startedAt,
      finished_at: null,
      duration: null,
      created_at: startedAt,
      updated_at: startedAt,
    },
    step_runs: [
      {
        id: 'sr-sleep',
        run_id: RUN_ID,
        step_id: STEP_ID,
        name: 'Wait for BGP',
        tags: { phase: 'IMPLEMENTATION' },
        handler: 'general.sleep',
        sequence: 1,
        status: 'RUNNING',
        started_at: startedAt,
        finished_at: null,
        attempt: 1,
        max_attempts: 1,
        error: null,
        result_json: {
          summary: 'Waiting for BGP to converge',
          output: { waiting_until: waitingUntil, sleep_seconds: SLEEP_SECONDS },
        },
      },
    ],
    events: [],
    artifacts: [],
    approvals: [],
  };
}

async function setupSleepMocks(page: Page) {
  await setupApiMocks(page, { flows: [sleepFlow()] });
  const now = Date.now();
  const startedAt = new Date(now - ELAPSED_SECONDS * 1000).toISOString();
  const waitingUntil = new Date(now + (SLEEP_SECONDS - ELAPSED_SECONDS) * 1000).toISOString();

  await page.route('**/api/auth/bff/ticket', (route) =>
    route.fulfill({ status: 200, json: { ticket: 'e2e-test-ticket', expires_in: 30 } }),
  );
  await page.route(/\/api\/bff\/runs\/.*\/events\/stream/, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      body: `event: connected\ndata: ${JSON.stringify({ run_id: RUN_ID })}\n\n`,
    }),
  );
  await page.route(`**/api/runs/${RUN_ID}`, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: runDetail(waitingUntil, startedAt) });
    } else {
      await route.fallback();
    }
  });
  await page.route(`**/api/runs/${RUN_ID}/events*`, (route) =>
    route.fulfill({ status: 200, json: { events: [], next_seq: null, has_more: false } }),
  );
  await page.route(`**/api/runs/${RUN_ID}/monitors`, (route) =>
    route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
  );
  await page.route(`**/api/runs/${RUN_ID}/approvals`, (route) =>
    route.fulfill({ status: 200, json: [] }),
  );
}

test.describe('Sleep step countdown', () => {
  test.beforeEach(async ({ page }) => {
    await setupSleepMocks(page);
  });

  test('graph node and detail panel count down the sleep', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('sleep-countdown-test')).toBeVisible({ timeout: 15000 });

    // Compact countdown on the running sleep node (graph is the default tab):
    // about 3:48 of 5:00 left, and the bar a quarter full.
    const nodeBar = page.getByRole('progressbar', { name: 'Sleep progress' }).first();
    await expect(nodeBar).toBeVisible({ timeout: 10000 });
    await expect(nodeBar).toHaveAttribute('aria-valuetext', /^3:4\d left$/);
    const pct = Number(await nodeBar.getAttribute('aria-valuenow'));
    expect(pct).toBeGreaterThanOrEqual(24);
    expect(pct).toBeLessThanOrEqual(30);

    // It ticks: the time left changes within a couple of seconds.
    const first = await nodeBar.getAttribute('aria-valuetext');
    await expect(nodeBar).not.toHaveAttribute('aria-valuetext', first ?? '', { timeout: 3000 });

    // The step detail panel shows the full countdown with the wake-up time
    // (force: the running node's pulse animation never settles Playwright's
    // stability check).
    await page.getByText('Wait for BGP', { exact: true }).first().click({ force: true });
    await expect(page.getByRole('heading', { name: 'Sleeping' })).toBeVisible({ timeout: 10000 });
    await expect(page.getByText('of 5:00')).toBeVisible();
    await expect(page.getByText(/^Wakes up at \d\d:\d\d:\d\d$/)).toBeVisible();
  });
});
