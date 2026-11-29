// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Recovering output the live buffer dropped.
 *
 * The Logs tab holds a bounded buffer of streamed lines. Past that bound it
 * drops its oldest, and the lines it drops are the head of a long build —
 * the part a failure usually starts in. They stay stored server-side, so the
 * tab pages them back over REST and splices them in front of the live tail.
 *
 * That path is only reachable once the buffer has genuinely trimmed, which
 * is why the E2E dev server runs with a small HEGEMONY_UI_MAX_TERMINAL_LINES
 * (see playwright.config.ts). This spec streams past it on purpose.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';
import { E2E_MAX_TERMINAL_LINES } from '../playwright.config';

const RUN_ID = '66666666-6666-6666-6666-666666666666';
const FLOW_ID = 'flow-logs-history';
const STEP_ID = 'step-logs-history';
const STEP_RUN_ID = 'sr-logs-history';

/** Comfortably past the buffer, so the trim is unambiguous. */
const TOTAL_LINES = E2E_MAX_TERMINAL_LINES + 50;

/**
 * Lines per event. Real container output arrives in chunks, not one event per
 * line, and a chunk size that does not divide the overflow evenly leaves the
 * buffer holding the *tail* of an event whose earlier lines were dropped —
 * the case the backward cursor has to include rather than page past. It also
 * keeps the fixture to a few dozen renders instead of a few hundred.
 */
const LINES_PER_EVENT = 7;
const EVENT_COUNT = Math.ceil(TOTAL_LINES / LINES_PER_EVENT);

/** Distinctive per-line text so an assertion names exactly one line. */
function lineText(line: number): string {
  return `build-step-${String(line).padStart(4, '0')}`;
}

/** Chunked output events; line N lands in event ceil(N / LINES_PER_EVENT). */
function outputEvents(): Record<string, unknown>[] {
  return Array.from({ length: EVENT_COUNT }, (_, index) => {
    const seq = index + 1;
    const first = index * LINES_PER_EVENT + 1;
    const lines: string[] = [];
    for (let line = first; line < first + LINES_PER_EVENT && line <= TOTAL_LINES; line += 1) {
      lines.push(lineText(line));
    }
    return {
      id: `evt-out-${seq}`,
      run_id: RUN_ID,
      step_run_id: STEP_RUN_ID,
      step_id: STEP_ID,
      phase: 'IMPLEMENTATION',
      kind: 'log',
      target_role: null,
      device_id: null,
      ts: '2026-01-20T10:00:00Z',
      seq,
      message: lines.join('\n'),
      attrs: { milestone: 'output', stream: 'stdout' },
    };
  });
}

function buildSseBody(events: Record<string, unknown>[]): string {
  const frames = [`event: connected\ndata: ${JSON.stringify({ run_id: RUN_ID })}\n\n`];
  for (const event of events) {
    frames.push(`event: run_event\ndata: ${JSON.stringify(event)}\n\n`);
  }
  frames.push(
    `event: complete\ndata: ${JSON.stringify({ run_id: RUN_ID, status: 'SUCCESS', last_seq: EVENT_COUNT })}\n\n`,
  );
  return frames.join('');
}

function runDetail(events: Record<string, unknown>[]) {
  return {
    run: {
      id: RUN_ID,
      name: 'logs-history-test',
      status: 'RUNNING',
      flow_id: FLOW_ID,
      flow_name: 'Logs History Flow',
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
        run_id: RUN_ID,
        step_id: STEP_ID,
        name: 'Build Step',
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
    // The run payload's own window carries only the newest few, as the real
    // endpoint does — the tab must not be able to satisfy the assertion from
    // here.
    events: events.slice(-5),
    artifacts: [],
    approvals: [],
  };
}

interface HistoryRequest {
  output: string | null;
  beforeSeq: string | null;
}

/** Records what the terminal's copy button writes, without OS clipboard access. */
async function stubClipboard(page: Page): Promise<void> {
  await page.addInitScript(() => {
    Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async (text: string) => {
          (window as typeof window & { __copiedText?: string }).__copiedText = text;
        },
      },
    });
  });
}

async function setupLogsMocks(page: Page): Promise<HistoryRequest[]> {
  const events = outputEvents();
  const historyRequests: HistoryRequest[] = [];

  await stubClipboard(page);
  await setupApiMocks(page, {
    flows: [createFlow({ id: FLOW_ID, name: 'Logs History Flow' })],
  });

  await page.route('**/api/auth/bff/ticket', (route) =>
    route.fulfill({ status: 200, json: { ticket: 'e2e-test-ticket', expires_in: 30 } }),
  );

  await page.route(/\/api\/bff\/runs\/.*\/events\/stream/, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      headers: { 'Cache-Control': 'no-cache', Connection: 'keep-alive' },
      body: buildSseBody(events),
    }),
  );

  await page.route(`**/api/runs/${RUN_ID}`, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({ status: 200, json: runDetail(events) });
  });

  // Stands in for the real endpoint's output filter and backward cursor.
  await page.route(`**/api/runs/${RUN_ID}/events*`, (route) => {
    const params = new URL(route.request().url()).searchParams;
    const output = params.get('output');
    const beforeSeq = params.get('before_seq');
    historyRequests.push({ output, beforeSeq });

    let matching = events;
    if (output === 'exclude') matching = [];
    if (beforeSeq != null) matching = matching.filter((e) => (e.seq as number) < Number(beforeSeq));

    return route.fulfill({
      status: 200,
      json: { events: matching, next_seq: null, has_more: false },
    });
  });

  await page.route(`**/api/runs/${RUN_ID}/monitors`, (route) =>
    route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
  );
  await page.route(`**/api/runs/${RUN_ID}/approvals`, (route) =>
    route.fulfill({ status: 200, json: [] }),
  );

  return historyRequests;
}

test.describe('Logs history backfill @smoke', () => {
  test('recovers output the live buffer dropped', async ({ page }) => {
    const historyRequests = await setupLogsMocks(page);

    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('logs-history-test')).toBeVisible({ timeout: 15000 });
    await page.getByRole('tab', { name: /logs/i }).click();

    // The tail is live-streamed, so it proves the stream ran to the end.
    await expect(page.getByText(lineText(TOTAL_LINES))).toBeVisible({ timeout: 15000 });

    // Only the output half is requested, and from below the buffer's
    // low-water mark — the tab never pays for milestones it does not render.
    await expect
      .poll(() => historyRequests.filter((r) => r.output === 'only').length, { timeout: 15000 })
      .toBeGreaterThan(0);
    const backfill = historyRequests.find((request) => request.output === 'only');
    expect(backfill?.beforeSeq, 'backfill must page backward from the live tail').not.toBeNull();

    // The first line was dropped by the trim, so it can only be on screen if
    // the history was paged back in and spliced ahead of the live tail. Rows
    // are virtualized, so scroll to the top to mount it — re-asserting the
    // scroll on each poll, since history landing in front of the tail moves
    // every row down and a scroll issued before it would end up elsewhere.
    const terminal = page.getByRole('group', { name: 'Step output' });
    const firstLine = page.getByText(lineText(1));
    await expect
      .poll(
        async () => {
          await terminal.evaluate((el) => {
            el.scrollTop = 0;
          });
          return firstLine.isVisible();
        },
        { timeout: 15000 },
      )
      .toBe(true);

    // Copy serialises every line the terminal holds, mounted or not, so it
    // checks the whole splice at once: the dropped head is back, the event the
    // buffer had only the tail of is neither lost nor repeated, and the order
    // across the seam is unbroken.
    await terminal.locator('..').getByRole('button', { name: 'Copy', exact: true }).click();
    const copied = await page.evaluate(
      () => (window as typeof window & { __copiedText?: string }).__copiedText ?? '',
    );
    // Each copied line is "<time> [<step>] <text>"; the text carries no spaces.
    const copiedText = copied.split('\n').map((line) => line.trim().split(' ').pop());
    expect(copiedText).toEqual(Array.from({ length: TOTAL_LINES }, (_, i) => lineText(i + 1)));
  });
});
