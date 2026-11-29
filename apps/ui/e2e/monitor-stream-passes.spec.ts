// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Each pass of a monitor step in a loop is its own monitor.
 *
 * The passes share the step's monitor_id, so the Monitors tab must tell them
 * apart by database id: a live `monitor_status` event for the first pass must
 * not mark the second one ended too, and selecting a pass must show that
 * pass, not the first one with the same monitor_id.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const RUN_ID = '88888888-8888-8888-8888-888888888888';
const FLOW_ID = 'flow-monitor-passes';
const FIRST_PASS = '11111111-1111-1111-1111-111111111111';
const SECOND_PASS = '22222222-2222-2222-2222-222222222222';

function monitor(id: string, stepRunId: string, status = 'running'): Record<string, unknown> {
  return {
    id,
    run_id: RUN_ID,
    step_id: 'mon',
    step_run_id: stepRunId,
    monitor_id: 'mon',
    check_id: 'tcp_connect',
    status,
    config_json: {},
    resolved_targets_json: [],
    labels: {},
    created_at: '2026-10-05T10:00:00Z',
    started_at: '2026-10-05T10:00:00Z',
    stopped_at: null,
    total_ticks: 3,
    total_samples: 3,
  };
}

function stepRun(id: string, name: string): Record<string, unknown> {
  return {
    id,
    run_id: RUN_ID,
    step_id: 'mon',
    name,
    tags: {},
    handler: 'monitor.connectivity',
    sequence: 1,
    status: 'RUNNING',
    started_at: '2026-10-05T10:00:00Z',
    finished_at: null,
    attempt: 1,
    max_attempts: 1,
    error: null,
    result_json: null,
  };
}

interface MockOptions {
  /** Status each pass has in the monitor list. */
  statuses: [string, string];
  /** `monitor_status` events the live stream sends after connecting. */
  streamStatuses: Record<string, unknown>[];
}

async function setupMocks(page: Page, options: MockOptions): Promise<void> {
  await setupApiMocks(page, {
    flows: [createFlow({ id: FLOW_ID, name: 'Monitor Passes Flow' })],
  });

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
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: {
        run: {
          id: RUN_ID,
          name: 'monitor-passes-test',
          status: 'RUNNING',
          flow_id: FLOW_ID,
          flow_name: 'Monitor Passes Flow',
          flow_definition_version: 1,
          flow_definition_id: FLOW_ID,
          display_targets_json: {},
          params_json: null,
          related_targets_json: null,
          started_at: '2026-10-05T10:00:00Z',
          finished_at: null,
          duration: null,
          created_at: '2026-10-05T10:00:00Z',
          updated_at: '2026-10-05T10:00:00Z',
        },
        step_runs: [stepRun('sr-pass-1', 'Watch #1'), stepRun('sr-pass-2', 'Watch #2')],
        events: [],
        artifacts: [],
        approvals: [],
      },
    });
  });
  await page.route(`**/api/runs/${RUN_ID}/events*`, (route) =>
    route.fulfill({ status: 200, json: { events: [], next_seq: null, has_more: false } }),
  );
  await page.route(`**/api/runs/${RUN_ID}/approvals`, (route) =>
    route.fulfill({ status: 200, json: [] }),
  );

  await page.route(`**/api/runs/${RUN_ID}/monitors`, (route) =>
    route.fulfill({
      status: 200,
      json: {
        monitors: [
          monitor(FIRST_PASS, 'sr-pass-1', options.statuses[0]),
          monitor(SECOND_PASS, 'sr-pass-2', options.statuses[1]),
        ],
      },
    }),
  );
  await page.route(`**/api/runs/${RUN_ID}/monitors/mon/samples*`, (route) =>
    route.fulfill({ status: 200, json: { samples: [], total: 0, has_more: false } }),
  );
  await page.route(/\/api\/runs\/[^/]+\/monitors\/stream/, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      body:
        `event: connected\ndata: ${JSON.stringify({ run_id: RUN_ID })}\n\n` +
        options.streamStatuses
          .map((data) => `event: monitor_status\ndata: ${JSON.stringify(data)}\n\n`)
          .join(''),
    }),
  );
}

async function openMonitors(page: Page): Promise<void> {
  await page.goto(`/runs/${RUN_ID}`);
  await expect(page.getByText('monitor-passes-test')).toBeVisible({ timeout: 15000 });
  await page.getByRole('tab', { name: /monitors/i }).click();
}

test.describe('Monitor stream with loop passes', () => {
  test('a pass ending leaves the other pass running', async ({ page }) => {
    // Both passes are still running as far as the list knows; the live
    // stream reports the first pass ended.
    await setupMocks(page, {
      statuses: ['running', 'running'],
      streamStatuses: [
        { id: FIRST_PASS, monitor_id: 'mon', status: 'completed', total_samples: 12 },
      ],
    });
    await openMonitors(page);

    const tabs = page.locator('.monitor-tab');
    await expect(tabs).toHaveCount(2);
    // One snapshot of both tabs at a time: the event must have reached the
    // first pass while the second one still shows as running.
    await expect
      .poll(() => tabs.evaluateAll((elements) => elements.map((el) => el.className)))
      .toEqual([
        expect.stringContaining('status-success'),
        expect.stringContaining('status-running'),
      ]);
  });

  test('selecting a pass shows that pass', async ({ page }) => {
    await setupMocks(page, { statuses: ['running', 'completed'], streamStatuses: [] });
    await openMonitors(page);

    const first = page.getByRole('button', { name: 'Watch #1' });
    const second = page.getByRole('button', { name: 'Watch #2' });
    const status = page.locator('.monitor-detail .status-badge');

    await expect(first).toHaveClass(/\bactive\b/);
    await expect(second).not.toHaveClass(/\bactive\b/);
    await expect(status).toHaveText('running');

    await second.click();
    await expect(second).toHaveClass(/\bactive\b/);
    await expect(first).not.toHaveClass(/\bactive\b/);
    await expect(status).toHaveText('completed');

    await first.click();
    await expect(first).toHaveClass(/\bactive\b/);
    await expect(status).toHaveText('running');
  });
});
