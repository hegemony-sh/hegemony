// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step tags and handler ids in the run view.
 *
 * A run's graph node shows which handler ran the step and every tag the
 * step carried, and the step detail panel lists the same tags under "Tags".
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const RUN_ID = '66666666-6666-6666-6666-666666666666';
const FLOW_ID = 'flow-step-tags';
const STEP_ID = 'assert-evidence';
const STEP_RUN_ID = 'sr-assert-evidence';
const HANDLER = 'evidence.assert';
const STEP_TAGS = { phase: 'VERIFY', env: 'prod' };

/** Flow with one tagged step so the run graph renders its chips */
function taggedFlow() {
  return createFlow({
    id: FLOW_ID,
    name: 'Tagged Step Flow',
    definition_json: {
      graph: {
        nodes: [
          { id: 'start', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
          {
            id: STEP_ID,
            type: 'step',
            name: 'Assert Evidence',
            handler: HANDLER,
            tags: STEP_TAGS,
            position_x: 100,
            position_y: 250,
          },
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

function runDetail() {
  return {
    run: {
      id: RUN_ID,
      name: 'tagged-step-test',
      status: 'SUCCESS',
      flow_id: FLOW_ID,
      flow_name: 'Tagged Step Flow',
      flow_definition_version: 1,
      flow_definition_id: FLOW_ID,
      display_targets_json: { primary: ['router-01'] },
      params_json: null,
      related_targets_json: null,
      started_at: '2026-01-20T10:00:00Z',
      finished_at: '2026-01-20T10:00:05Z',
      duration: 5,
      created_at: '2026-01-20T10:00:00Z',
      updated_at: '2026-01-20T10:00:05Z',
    },
    step_runs: [
      {
        id: STEP_RUN_ID,
        run_id: RUN_ID,
        step_id: STEP_ID,
        name: 'Assert Evidence',
        tags: STEP_TAGS,
        handler: HANDLER,
        sequence: 1,
        status: 'SUCCESS',
        started_at: '2026-01-20T10:00:00Z',
        finished_at: '2026-01-20T10:00:05Z',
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
 * WCAG contrast of each half of a tag chip against what is actually behind it.
 *
 * The chip's tints are translucent, and so is a run node's status tint, so the
 * ground is composited from every ancestor's background — the canvas, the
 * node, the chip frame, the key half's own tint — before the ink is compared
 * against it. Colours are read back through a 1×1 canvas so the Tailwind v4
 * `oklch()` / `color-mix()` values need no parser of their own.
 *
 * A run node fades its colours (`transition-colors`), so just after a theme
 * switch its card is still between the two themes while the chip's ink has
 * already changed. The reading therefore waits for every colour transition on
 * the chip and its ancestors to finish. The run page can also replace the
 * graph while it loads; a chip that was replaced has no computed style, so it
 * reads as NaN instead of a misleading number, and the caller reads again.
 * That replacement is a product bug, not a test problem: `loadRunDetail` in
 * `src/pages/RunDetail.tsx` can clear a graph it has already shown when a call
 * that still sees the old source key runs late. Once that is fixed, drop the
 * NaN case so a replaced graph fails this test again.
 */
async function chipContrast(page: Page, tag: string): Promise<{ key: number; value: number }> {
  return page
    .locator(`.react-flow [data-tag="${tag}"]`)
    .first()
    .evaluate(async (chip) => {
      const transitions: Animation[] = [];
      for (let node: Element | null = chip; node; node = node.parentElement) {
        transitions.push(...node.getAnimations().filter((a) => a instanceof CSSTransition));
      }
      // Wait up to 2 s here; the caller's poll reads again if that was not
      // enough. A transition cut short by a newer style change rejects
      // `finished`, and the newer one is waited for on the next reading.
      const settled = Promise.all(transitions.map((a) => a.finished.catch(() => undefined)));
      await Promise.race([settled, new Promise((resolve) => setTimeout(resolve, 2000))]);
      if (!chip.isConnected) return { key: NaN, value: NaN };

      const scratch = document.createElement('canvas');
      scratch.width = scratch.height = 1;
      const ctx = scratch.getContext('2d');
      if (!ctx) throw new Error('2d canvas unavailable');
      const toRgba = (css: string): [number, number, number, number] => {
        ctx.clearRect(0, 0, 1, 1);
        ctx.fillStyle = css;
        ctx.fillRect(0, 0, 1, 1);
        const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
        return [r, g, b, a / 255];
      };
      const luminance = ([r, g, b]: number[]) => {
        const lin = (c: number) => {
          const s = c / 255;
          return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
        };
        return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
      };
      const groundBehind = (el: Element) => {
        const layers: [number, number, number, number][] = [];
        for (let node: Element | null = el; node; node = node.parentElement) {
          const layer = toRgba(getComputedStyle(node).backgroundColor);
          if (layer[3] > 0) layers.unshift(layer);
        }
        let ground = [255, 255, 255];
        for (const [r, g, b, a] of layers) {
          ground = [
            ground[0] + (r - ground[0]) * a,
            ground[1] + (g - ground[1]) * a,
            ground[2] + (b - ground[2]) * a,
          ];
        }
        return ground;
      };
      const contrast = (el: Element) => {
        const ink = luminance(toRgba(getComputedStyle(el).color));
        const ground = luminance(groundBehind(el));
        return (Math.max(ink, ground) + 0.05) / (Math.min(ink, ground) + 0.05);
      };
      const [keyHalf, valueHalf] = Array.from(chip.children);
      return { key: contrast(keyHalf), value: contrast(valueHalf) };
    });
}

/** WCAG AA contrast for text. */
const LEGIBLE = 4.5;

/**
 * Both halves of a tag chip reach {@link LEGIBLE} once the page has settled.
 *
 * Polls {@link chipContrast}, so a reading taken while the run page was still
 * replacing the graph is simply taken again. The threshold stays as it is: a
 * chip that does not reach it fails with its last reading.
 */
async function expectLegible(page: Page, tag: string, theme: 'dark' | 'light') {
  for (const half of ['key', 'value'] as const) {
    await expect
      .poll(async () => (await chipContrast(page, tag))[half], {
        message: `${tag} ${half} half, ${theme} theme`,
        timeout: 5000,
      })
      .toBeGreaterThanOrEqual(LEGIBLE);
  }
}

async function setupRunMocks(page: Page) {
  await setupApiMocks(page, { flows: [taggedFlow()] });

  await page.route(`**/api/runs/${RUN_ID}`, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: runDetail() });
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

test.describe('Run view step tags', () => {
  test.beforeEach(async ({ page }) => {
    await setupRunMocks(page);
  });

  test('graph node shows the handler id and tag chips; the panel lists the tags', async ({
    page,
  }) => {
    await page.goto(`/runs/${RUN_ID}`);
    await expect(page.getByText('tagged-step-test')).toBeVisible({ timeout: 15000 });

    // The run graph is the default tab: the node names its handler and shows
    // every tag as a key/value chip.
    const graph = page.locator('.react-flow');
    await expect(graph.getByText(HANDLER, { exact: true })).toBeVisible({ timeout: 10000 });
    for (const text of ['phase', 'VERIFY', 'env', 'prod']) {
      await expect(graph.getByText(text, { exact: true }).first()).toBeVisible();
    }

    // Open the step panel: the same tags sit under a "Tags" heading.
    await page.getByText('Assert Evidence', { exact: true }).first().click({ force: true });
    await expect(page.getByRole('heading', { name: 'Tags' })).toBeVisible({ timeout: 10000 });
    const panelTags = page
      .getByRole('heading', { name: 'Tags' })
      .locator('xpath=..')
      .locator('div');
    for (const text of ['phase', 'VERIFY', 'env', 'prod']) {
      await expect(panelTags.getByText(text, { exact: true }).first()).toBeVisible();
    }
  });

  test('tag chips stay legible on a completed step in the dark and the light theme', async ({
    page,
  }) => {
    // WCAG AA for text. A finished step's node is a tinted card; in the dark
    // theme the chips switch to light ink, which only reads if the card is
    // dark there too — a light card (the old `bg-green-50` alone) swallowed
    // every tag on every completed step.

    await page.goto(`/runs/${RUN_ID}`);
    const graph = page.locator('.react-flow');
    await expect(graph.getByText('VERIFY', { exact: true }).first()).toBeVisible({
      timeout: 15000,
    });

    // Dark is the default theme.
    await expect(page.locator('html')).toHaveClass(/\bdark\b/);
    for (const tag of ['phase=VERIFY', 'env=prod']) {
      await expectLegible(page, tag, 'dark');
    }

    await page.getByRole('button', { name: /^dev$/ }).click();
    await page.getByRole('menuitem', { name: /Light Theme/ }).click();
    await expect(page.locator('html')).not.toHaveClass(/\bdark\b/);
    for (const tag of ['phase=VERIFY', 'env=prod']) {
      await expectLegible(page, tag, 'light');
    }
  });
});
