// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';

/**
 * Build an SSE response body with canned container output events.
 * Returns a string matching the text/event-stream format.
 */
function buildSseBody(runId: string, deviceName?: string): string {
  const events: string[] = [];

  // Connected event
  events.push(`event: connected\ndata: ${JSON.stringify({ run_id: runId })}\n\n`);

  // stdout from step-a (optionally labelled with the emitting device, as
  // SSH-based handlers do via attrs.device_name)
  events.push(
    `event: run_event\ndata: ${JSON.stringify({
      id: 'evt-1',
      run_id: runId,
      step_run_id: 'sr-container-a',
      ts: '2026-01-20T10:00:01Z',
      seq: 1,
      kind: 'progress',
      step_id: 'step-a',
      phase: 'IMPLEMENTATION',
      message: 'Hello from step A\nLine 2 from step A',
      attrs: {
        milestone: 'output',
        stream: 'stdout',
        ...(deviceName ? { device_name: deviceName } : {}),
      },
      target_role: null,
      device_id: null,
    })}\n\n`,
  );

  // stderr from step-a
  events.push(
    `event: run_event\ndata: ${JSON.stringify({
      id: 'evt-2',
      run_id: runId,
      step_run_id: 'sr-container-a',
      ts: '2026-01-20T10:00:02Z',
      seq: 2,
      kind: 'progress',
      step_id: 'step-a',
      phase: 'IMPLEMENTATION',
      message: 'Warning from step A',
      attrs: { milestone: 'output', stream: 'stderr' },
      target_role: null,
      device_id: null,
    })}\n\n`,
  );

  // stdout from step-b
  events.push(
    `event: run_event\ndata: ${JSON.stringify({
      id: 'evt-3',
      run_id: runId,
      step_run_id: 'sr-container-b',
      ts: '2026-01-20T10:00:03Z',
      seq: 3,
      kind: 'progress',
      step_id: 'step-b',
      phase: 'IMPLEMENTATION',
      message: 'Output from step B',
      attrs: { milestone: 'output', stream: 'stdout' },
      target_role: null,
      device_id: null,
    })}\n\n`,
  );

  // Complete event
  events.push(
    `event: complete\ndata: ${JSON.stringify({
      run_id: runId,
      status: 'SUCCESS',
      last_seq: 3,
    })}\n\n`,
  );

  return events.join('');
}

/**
 * SSE body where step A runs on two devices and step B on one of them —
 * exercises the per-step and run-wide device filters.
 */
function buildMultiDeviceSseBody(runId: string): string {
  const events: string[] = [];
  events.push(`event: connected\ndata: ${JSON.stringify({ run_id: runId })}\n\n`);

  const outputEvent = (
    id: string,
    seq: number,
    stepRunId: string,
    stepId: string,
    message: string,
    deviceName: string,
  ) =>
    `event: run_event\ndata: ${JSON.stringify({
      id,
      run_id: runId,
      step_run_id: stepRunId,
      ts: `2026-01-20T10:00:0${seq}Z`,
      seq,
      kind: 'progress',
      step_id: stepId,
      phase: 'IMPLEMENTATION',
      message,
      attrs: { milestone: 'output', stream: 'stdout', device_name: deviceName },
      target_role: null,
      device_id: null,
    })}\n\n`;

  events.push(
    outputEvent('evt-1', 1, 'sr-container-a', 'step-a', 'Config applied on r1', 'router-01'),
  );
  events.push(
    outputEvent('evt-2', 2, 'sr-container-a', 'step-a', 'Config applied on r2', 'router-02'),
  );
  events.push(
    outputEvent('evt-3', 3, 'sr-container-b', 'step-b', 'Verify passed on r1', 'router-01'),
  );

  events.push(
    `event: complete\ndata: ${JSON.stringify({ run_id: runId, status: 'SUCCESS', last_seq: 3 })}\n\n`,
  );
  return events.join('');
}

const RUN_ID = '11111111-1111-1111-1111-111111111111';

/** Mock run detail containing two parallel container step runs */
function getRunDetailWithContainerSteps(handler = 'container.run') {
  return {
    run: {
      id: RUN_ID,
      name: 'container-terminal-test',
      status: 'RUNNING',
      flow_id: 'flow-1',
      flow_name: 'Pre-Change Checks',
      flow_definition_version: 1,
      flow_definition_id: 'flow-1',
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
        id: 'sr-container-a',
        run_id: RUN_ID,
        step_id: 'step-a',
        name: 'Container A',
        tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
        handler,
        sequence: 1,
        status: 'RUNNING',
        started_at: '2026-01-20T10:00:00Z',
        finished_at: null,
        attempt: 1,
        max_attempts: 1,
        error: null,
        result_json: null,
      },
      {
        id: 'sr-container-b',
        run_id: RUN_ID,
        step_id: 'step-b',
        name: 'Container B',
        tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
        handler,
        sequence: 2,
        status: 'RUNNING',
        started_at: '2026-01-20T10:00:00Z',
        finished_at: null,
        attempt: 1,
        max_attempts: 1,
        error: null,
        result_json: null,
      },
    ],
    events: [],
    artifacts: [],
    approvals: [],
  };
}

/**
 * Set up mocks specific to the unified terminal test:
 * - SSE endpoint for run event streaming
 * - Run detail with container step runs
 * - BFF ticket endpoint
 */
async function setupTerminalMocks(
  page: Page,
  handler?: string,
  deviceName?: string,
  sseBody?: string,
) {
  await setupApiMocks(page);

  // BFF ticket endpoint
  await page.route('**/api/auth/bff/ticket', async (route) => {
    await route.fulfill({
      status: 200,
      json: { ticket: 'e2e-test-ticket', expires_in: 30 },
    });
  });

  // SSE endpoint — return canned SSE data
  await page.route(/\/api\/bff\/runs\/.*\/events\/stream/, async (route) => {
    const body = sseBody ?? buildSseBody(RUN_ID, deviceName);
    await route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      headers: {
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
      },
      body,
    });
  });

  // Run detail with container step runs (specific route overrides the catch-all)
  await page.route(`**/api/runs/${RUN_ID}`, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: getRunDetailWithContainerSteps(handler),
      });
    } else {
      await route.fallback();
    }
  });

  // Monitors and approvals for this specific run
  await page.route(`**/api/runs/${RUN_ID}/monitors`, (route) =>
    route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
  );

  await page.route(`**/api/runs/${RUN_ID}/approvals`, (route) =>
    route.fulfill({ status: 200, json: [] }),
  );
}

test.describe('Unified Terminal - Container Output Streaming @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupTerminalMocks(page);
  });

  test('renders terminal with container output lines', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('container-terminal-test')).toBeVisible({ timeout: 15000 });

    // Switch to the Logs tab where terminal output lives
    await page.getByRole('tab', { name: /logs/i }).click();

    // Terminal should render with stdout lines from both steps
    await expect(page.getByText('Hello from step A').first()).toBeVisible({ timeout: 10000 });
    await expect(page.getByText('Line 2 from step A').first()).toBeVisible();
    await expect(page.getByText('Output from step B').first()).toBeVisible();

    // Stderr line should be visible
    await expect(page.getByText('Warning from step A').first()).toBeVisible();
  });

  test('shows step badge labels in multi-step mode', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('container-terminal-test')).toBeVisible({ timeout: 15000 });

    // Switch to the Logs tab
    await page.getByRole('tab', { name: /logs/i }).click();

    // Wait for output to render
    await expect(page.getByText('Hello from step A').first()).toBeVisible({ timeout: 10000 });

    // Step prefixes should appear in multi-step unified terminal
    await expect(page.getByText('[Container A]').first()).toBeVisible();
    await expect(page.getByText('[Container B]').first()).toBeVisible();
  });

  test('shows stdout and stderr toggle checkboxes', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await page.getByRole('tab', { name: /logs/i }).click();
    await expect(page.getByText('Hello from step A').first()).toBeVisible({ timeout: 15000 });

    // Stream toggle labels should be visible
    await expect(page.getByText('stdout').first()).toBeVisible();
    await expect(page.getByText('stderr').first()).toBeVisible();
  });

  test('shows copy button', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await page.getByRole('tab', { name: /logs/i }).click();
    await expect(page.getByText('Hello from step A').first()).toBeVisible({ timeout: 15000 });

    // Copy button should be present
    await expect(page.getByRole('button', { name: 'Copy' }).first()).toBeVisible();
  });
});

test.describe('Unified Terminal - Non-container step output @smoke', () => {
  test.beforeEach(async ({ page }) => {
    // Same output events, but the emitting steps use an SSH handler: the
    // Logs tab keys on the events (attrs.milestone === 'output'), not on
    // the step's handler id. Step A's events carry attrs.device_name, as
    // SSH handlers emit for multi-device steps.
    await setupTerminalMocks(page, 'netcli.execute', 'router-01');
  });

  test('streams output from SSH-handler steps into the Logs tab', async ({ page }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('container-terminal-test')).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: /logs/i }).click();

    await expect(page.getByText('Hello from step A').first()).toBeVisible({ timeout: 10000 });
    await expect(page.getByText('Warning from step A').first()).toBeVisible();
    await expect(page.getByText('Output from step B').first()).toBeVisible();

    // Lanes resolve step names from step_runs regardless of handler;
    // per-device output lines are labelled [step @ device]
    await expect(page.getByText('[Container A @ router-01]').first()).toBeVisible();
    await expect(page.getByText('[Container B]').first()).toBeVisible();
  });
});

test.describe('Unified Terminal - Device filters @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupTerminalMocks(page, 'netcli.execute', undefined, buildMultiDeviceSseBody(RUN_ID));
    await page.goto(`/runs/${RUN_ID}`);
    await page.getByRole('tab', { name: /logs/i }).click();
    await expect(page.getByText('Config applied on r1')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('Config applied on r2')).toBeVisible();
    await expect(page.getByText('Verify passed on r1')).toBeVisible();
  });

  test('run-wide device filter hides a device across all steps', async ({ page }) => {
    await page.getByRole('button', { name: 'Filter devices', exact: true }).click();
    await page.getByRole('menuitemcheckbox', { name: 'router-01' }).click();

    // router-01 lines disappear from both steps; router-02 stays.
    await expect(page.getByText('Config applied on r1')).toBeHidden();
    await expect(page.getByText('Verify passed on r1')).toBeHidden();
    await expect(page.getByText('Config applied on r2')).toBeVisible();

    // Re-enable via "Show all devices"
    await page.getByRole('menuitem', { name: 'Show all devices' }).click();
    await expect(page.getByText('Config applied on r1')).toBeVisible();
    await expect(page.getByText('Verify passed on r1')).toBeVisible();
  });

  test('per-step device filter hides a device only within that step', async ({ page }) => {
    // Only step A saw two devices, so only its badge gets the chevron.
    await expect(page.getByRole('button', { name: 'Filter devices for Container B' })).toHaveCount(
      0,
    );
    await page.getByRole('button', { name: 'Filter devices for Container A' }).click();
    await page.getByRole('menuitemcheckbox', { name: 'router-01' }).click();

    // Step A's router-01 line is hidden; step B's router-01 line stays.
    await expect(page.getByText('Config applied on r1')).toBeHidden();
    await expect(page.getByText('Verify passed on r1')).toBeVisible();
    await expect(page.getByText('Config applied on r2')).toBeVisible();
  });
});

/** SSE body with one stdout event carrying ANSI colors, as Ansible prints. */
function buildAnsiSseBody(runId: string): string {
  const event = {
    id: 'evt-1',
    run_id: runId,
    step_run_id: 'sr-container-a',
    ts: '2026-01-20T10:00:01Z',
    seq: 1,
    kind: 'progress',
    step_id: 'step-a',
    phase: 'IMPLEMENTATION',
    message: '\x1b[0;32mok: [router-01]\x1b[0m\n\x1b[1;31mfatal: unreachable\x1b[0m\n',
    attrs: { milestone: 'output', stream: 'stdout' },
    target_role: null,
    device_id: null,
  };
  return [
    `event: connected\ndata: ${JSON.stringify({ run_id: runId })}\n\n`,
    `event: run_event\ndata: ${JSON.stringify(event)}\n\n`,
    `event: complete\ndata: ${JSON.stringify({ run_id: runId, status: 'SUCCESS', last_seq: 1 })}\n\n`,
  ].join('');
}

test.describe('Unified Terminal - ANSI colors @smoke', () => {
  test('colors output and copies it as plain text', async ({ page }) => {
    await page.addInitScript(() => {
      Object.defineProperty(window, 'isSecureContext', {
        configurable: true,
        value: true,
      });
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async (text: string) => {
            (window as typeof window & { __copiedText?: string }).__copiedText = text;
          },
        },
      });
    });
    await setupTerminalMocks(page, undefined, undefined, buildAnsiSseBody(RUN_ID));
    await page.goto(`/runs/${RUN_ID}`);
    await page.getByRole('tab', { name: /logs/i }).click();

    const ok = page.getByText('ok: [router-01]', { exact: true });
    await expect(ok).toBeVisible({ timeout: 15000 });
    await expect(ok).toHaveClass(/text-ansi-green/);
    const fatal = page.getByText('fatal: unreachable', { exact: true });
    await expect(fatal).toHaveClass(/text-ansi-red/);
    await expect(fatal).toHaveClass(/font-bold/);
    await expect(page.getByRole('group', { name: 'Step output' })).not.toContainText('[0;32m');

    await page.getByRole('button', { name: 'Copy' }).click();
    await expect
      .poll(() =>
        page.evaluate(() => (window as typeof window & { __copiedText?: string }).__copiedText),
      )
      .toMatch(/\[Container A\] ok: \[router-01\]\n.*\[Container A\] fatal: unreachable$/);
    const copied = await page.evaluate(
      () => (window as typeof window & { __copiedText?: string }).__copiedText,
    );
    expect(copied).not.toContain('\x1b');
  });
});
