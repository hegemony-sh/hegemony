// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The Events tab is framed like the Logs terminal.
 *
 * It pages in a run's whole milestone history, which on a long run is far
 * more than a screenful, so it scrolls inside a bounded frame rather than
 * growing the page — and, like the terminal, it follows the newest event and
 * offers a Copy button that yields everything it holds, not just what happens
 * to be in view.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const RUN_ID = '77777777-7777-7777-7777-777777777777';
const FLOW_ID = 'flow-events-frame';
const STEP_ID = 'step-events-frame';
const STEP_RUN_ID = 'sr-events-frame';
const STEP_NAME = 'Configure Device';

/** Comfortably more than one screenful of rows. */
const TOTAL_EVENTS = 200;

/** Distinctive per-event text so an assertion names exactly one row. */
function eventText(seq: number): string {
  return `milestone-${String(seq).padStart(4, '0')}`;
}

function milestoneEvents(): Record<string, unknown>[] {
  return Array.from({ length: TOTAL_EVENTS }, (_, index) => {
    const seq = index + 1;
    return {
      id: `evt-${seq}`,
      run_id: RUN_ID,
      step_run_id: STEP_RUN_ID,
      step_id: STEP_ID,
      phase: 'IMPLEMENTATION',
      kind: 'progress',
      target_role: null,
      device_id: null,
      ts: '2026-01-20T10:00:00Z',
      seq,
      message: eventText(seq),
      attrs: { milestone: 'step_progress' },
    };
  });
}

/** Records what the Copy button writes, without OS clipboard access. */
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

function runDetail(events: Record<string, unknown>[]) {
  return {
    run: {
      id: RUN_ID,
      name: 'events-frame-test',
      status: 'RUNNING',
      flow_id: FLOW_ID,
      flow_name: 'Events Frame Flow',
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
        name: STEP_NAME,
        tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
        handler: 'ssh.command',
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
    // As the real endpoint does, the run payload carries only the newest few;
    // everything older has to come from the paged history.
    events: events.slice(-5),
    artifacts: [],
    approvals: [],
  };
}

/**
 * One more event than the fixture starts with, to stand in for a running flow
 * producing its next milestone.
 */
function lateEvent(): Record<string, unknown> {
  const [first] = milestoneEvents();
  return {
    ...first,
    id: `evt-${TOTAL_EVENTS + 1}`,
    seq: TOTAL_EVENTS + 1,
    message: eventText(TOTAL_EVENTS + 1),
  };
}

interface EventMocks {
  /**
   * Start serving one more event. Called by the test once it has observed the
   * state before the change, rather than the mocks guessing at a poll count —
   * how soon the app polls is not the test's to assume.
   */
  grow: () => void;
}

async function setupEventMocks(page: Page): Promise<EventMocks> {
  const events = milestoneEvents();
  let grown = false;
  const currentEvents = () => (grown ? [...events, lateEvent()] : events);

  await stubClipboard(page);
  await setupApiMocks(page, {
    flows: [createFlow({ id: FLOW_ID, name: 'Events Frame Flow' })],
  });

  await page.route('**/api/auth/bff/ticket', (route) =>
    route.fulfill({ status: 200, json: { ticket: 'e2e-test-ticket', expires_in: 30 } }),
  );

  await page.route(/\/api\/bff\/runs\/.*\/events\/stream/, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      headers: { 'Cache-Control': 'no-cache', Connection: 'keep-alive' },
      body: `event: connected\ndata: ${JSON.stringify({ run_id: RUN_ID })}\n\n`,
    }),
  );

  await page.route(`**/api/runs/${RUN_ID}`, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({ status: 200, json: runDetail(currentEvents()) });
  });

  // The page asks for the milestone half only; output would be the Logs tab's.
  await page.route(`**/api/runs/${RUN_ID}/events*`, (route) => {
    const params = new URL(route.request().url()).searchParams;
    const afterSeq = params.get('after_seq');
    let matching = params.get('output') === 'only' ? [] : currentEvents();
    if (afterSeq != null) matching = matching.filter((e) => (e.seq as number) > Number(afterSeq));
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

  return {
    grow: () => {
      grown = true;
    },
  };
}

test.describe('Events tab frame @smoke', () => {
  test('scrolls inside its frame and copies every event', async ({ page }) => {
    await setupEventMocks(page);

    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('events-frame-test')).toBeVisible({ timeout: 15000 });
    await page.getByRole('tab', { name: /events/i }).click();
    await expect(page.getByRole('tab', { name: /events/i })).toContainText(`(${TOTAL_EVENTS})`);

    const eventsFrame = page.getByRole('group', { name: 'Run events' });
    await expect(eventsFrame).toBeVisible();
    await expect(page.getByText(eventText(TOTAL_EVENTS))).toBeVisible({ timeout: 15000 });

    // The history is longer than the frame, and the frame is what absorbs it:
    // it stays within the viewport and scrolls its own content.
    await expect
      .poll(
        () =>
          eventsFrame.evaluate((el) => ({
            overflows: el.scrollHeight > el.clientHeight,
            withinViewport: el.clientHeight <= window.innerHeight,
            scrolledToTail: el.scrollTop > 0,
          })),
        { timeout: 15000 },
      )
      .toEqual({ overflows: true, withinViewport: true, scrolledToTail: true });

    // Copy yields the whole history, including the rows scrolled out of view —
    // the same contract the terminal's Copy button carries.
    await page.getByRole('button', { name: 'Copy', exact: true }).click();
    const copied = await page.evaluate(
      () => (window as typeof window & { __copiedText?: string }).__copiedText ?? '',
    );
    const copiedLines = copied.split('\n');
    expect(copiedLines).toHaveLength(TOTAL_EVENTS);
    // "<time> [<step>] <message>", so the step name travels with each row.
    expect(copiedLines[0]).toContain(`[${STEP_NAME}] ${eventText(1)}`);
    expect(copiedLines.at(-1)).toContain(`[${STEP_NAME}] ${eventText(TOTAL_EVENTS)}`);
  });

  test('tab label counts the whole history, and follows it up', async ({ page }) => {
    const mocks = await setupEventMocks(page);

    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('events-frame-test')).toBeVisible({ timeout: 15000 });

    // Never opened: the tab's content is unmounted until it is, so a count
    // sourced down there would sit blank here. It also counts the full paged
    // history, not the handful of events the run payload carries.
    const eventsTab = page.getByRole('tab', { name: /events/i });
    await expect(eventsTab).toContainText(`(${TOTAL_EVENTS})`, { timeout: 15000 });

    // And it keeps up as the run produces more, still without being opened.
    mocks.grow();
    await expect(eventsTab).toContainText(`(${TOTAL_EVENTS + 1})`, { timeout: 15000 });
    await expect(page.getByRole('tab', { name: /graph/i })).toHaveAttribute('data-state', 'active');
  });
});
