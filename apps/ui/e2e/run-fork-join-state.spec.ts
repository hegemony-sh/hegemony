// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Fork and join nodes in the run graph take their state from the run detail's
 * `fork_states` / `join_states`, not from its events.
 *
 * Run detail carries only the newest 50 events, so on a long run the early
 * fork/join events are gone from it. These mocks reproduce that: the events
 * window is empty, yet the fork and the join must still show as done.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const RUN_ID = '77777777-7777-7777-7777-777777777777';
const FLOW_ID = 'flow-fork-join-state';
const FORK = '.react-flow__node[data-id="fork"] [title^="Fork -"]';
const JOIN = '.react-flow__node[data-id="join"] [title^="Join All"]';
const JOIN_ANY = '.react-flow__node[data-id="join"] [title^="Join Any"]';

/** start -> fork -> (left, right) -> join -> end */
function forkJoinFlow(joinMode: 'all' | 'any') {
  const step = (id: string, name: string, x: number) => ({
    id,
    type: 'step' as const,
    name,
    handler: 'flow.noop',
    position_x: x,
    position_y: 250,
  });
  return createFlow({
    id: FLOW_ID,
    name: 'Fork Join Flow',
    definition_json: {
      graph: {
        nodes: [
          { id: 'start', type: 'start', name: 'Start', position_x: 200, position_y: 0 },
          { id: 'fork', type: 'fork', name: 'Split', position_x: 200, position_y: 120 },
          step('left', 'Left Branch', 50),
          step('right', 'Right Branch', 350),
          {
            id: 'join',
            type: 'join',
            name: 'Merge',
            join_mode: joinMode,
            failure_policy: 'propagate',
            cancel_policy: 'wait',
            position_x: 200,
            position_y: 400,
          },
          {
            id: 'end',
            type: 'terminal',
            name: 'End',
            terminal_status: 'success',
            position_x: 200,
            position_y: 520,
          },
        ],
        edges: [
          { source: 'start', source_outcome: 'start', target: 'fork', type: 'execution' },
          { source: 'fork', source_outcome: 'fork', target: 'left', type: 'execution' },
          { source: 'fork', source_outcome: 'fork', target: 'right', type: 'execution' },
          { source: 'left', source_outcome: 'success', target: 'join', type: 'execution' },
          { source: 'right', source_outcome: 'success', target: 'join', type: 'execution' },
          { source: 'join', source_outcome: 'joined', target: 'end', type: 'execution' },
        ],
      },
    },
  });
}

function stepRun(stepId: string, name: string, sequence: number) {
  return {
    id: `sr-${stepId}`,
    run_id: RUN_ID,
    step_id: stepId,
    name,
    handler: 'flow.noop',
    sequence,
    status: 'SUCCESS',
    started_at: '2026-01-20T10:00:00Z',
    finished_at: '2026-01-20T10:00:05Z',
    attempt: 1,
    max_attempts: 1,
    error: null,
    result_json: null,
  };
}

function runDetail(joinState: Record<string, unknown>) {
  return {
    run: {
      id: RUN_ID,
      name: 'fork-join-state-test',
      status: 'SUCCESS',
      flow_id: FLOW_ID,
      flow_name: 'Fork Join Flow',
      flow_definition_version: 1,
      flow_definition_id: FLOW_ID,
      display_targets_json: null,
      params_json: null,
      related_targets_json: null,
      started_at: '2026-01-20T10:00:00Z',
      finished_at: '2026-01-20T10:00:05Z',
      duration: 5,
      created_at: '2026-01-20T10:00:00Z',
      updated_at: '2026-01-20T10:00:05Z',
    },
    step_runs: [stepRun('left', 'Left Branch', 1), stepRun('right', 'Right Branch', 2)],
    // The fork/join events have scrolled out of the newest-50 window.
    events: [],
    events_truncated: true,
    artifacts: [],
    approvals: [],
    fork_states: [{ node_id: 'fork', branch_count: 2 }],
    join_states: [{ node_id: 'join', expected: 2, ...joinState }],
  };
}

async function setupRunMocks(
  page: Page,
  joinState: Record<string, unknown>,
  joinMode: 'all' | 'any' = 'all',
) {
  await setupApiMocks(page, { flows: [forkJoinFlow(joinMode)] });

  await page.route(`**/api/runs/${RUN_ID}`, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: runDetail(joinState) });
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

test.describe('Run graph fork/join state', () => {
  test('fork and join stay done when their events left the events window', async ({ page }) => {
    await setupRunMocks(page, { arrived: 2, complete: true, result: 'joined' });
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('fork-join-state-test')).toBeVisible({ timeout: 15000 });

    const join = page.locator(JOIN);
    await expect(join.getByText('2/2', { exact: true })).toBeVisible({ timeout: 10000 });
    // The 'success' status style; a node the run never reached gets 'pending'.
    await expect(join).toHaveClass(/border-green-500/);
    await expect(page.locator(FORK)).toHaveClass(/border-green-500/);
  });

  test('a join still waiting shows its arrivals so far', async ({ page }) => {
    await setupRunMocks(page, { arrived: 1, complete: false, result: null });
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('fork-join-state-test')).toBeVisible({ timeout: 15000 });

    const join = page.locator(JOIN);
    await expect(join.getByText('1/2', { exact: true })).toBeVisible({ timeout: 10000 });
    await expect(join).toHaveClass(/border-amber-400/);
  });

  test('an any-mode join whose branches were all cancelled shows as cancelled', async ({
    page,
  }) => {
    await setupRunMocks(page, { arrived: 2, complete: true, result: 'cancelled' }, 'any');
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('fork-join-state-test')).toBeVisible({ timeout: 15000 });

    const join = page.locator(JOIN_ANY);
    await expect(join.getByText('2/2', { exact: true })).toBeVisible({ timeout: 10000 });
    // The 'cancelled' status style, not 'failed' ('border-destructive' alone).
    await expect(join).toHaveClass(/border-destructive\/50/);
    // It took neither exit, so its join_failed handle stays unlit.
    const failedHandle = page.locator(
      '.react-flow__node[data-id="join"] [data-handleid="join_failed"]',
    );
    await expect(failedHandle).toHaveClass(/bg-gray-300/);
  });
});
