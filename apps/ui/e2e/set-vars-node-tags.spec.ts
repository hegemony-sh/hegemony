// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Set Variables node on the graph canvas.
 *
 * The node shows only the names it sets, as tags. Hovering a tag shows the
 * full `name = expression`; in the run view, once the node has run, the
 * tooltip also shows the value it assigned (result_json.output.changed).
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const RUN_ID = '77777777-7777-4777-8777-777777777777';
const FLOW_ID = 'flow-set-vars-tags';
const NODE = '.react-flow__node[data-id="facts"]';
const ASSIGNMENTS = [
  { name: 'target_version', expr: "inputs.image.filename | regex_replace('^.*?\\\\.', '')" },
  { name: 'install_mode', expr: "'INSTALL' if run.vars.target_version else 'BUNDLE'" },
  { name: 'need_bytes', expr: '(inputs.image.size * 2.5) | int' },
];

function setVarsFlow() {
  return createFlow({
    id: FLOW_ID,
    name: 'Set Vars Flow',
    definition_json: {
      graph: {
        nodes: [
          { id: 'start', type: 'start', name: 'Start', position_x: 0, position_y: 100 },
          {
            id: 'facts',
            type: 'set_vars',
            name: 'Read facts',
            assignments: ASSIGNMENTS,
            position_x: 200,
            position_y: 80,
          },
          {
            id: 'end',
            type: 'terminal',
            name: 'End',
            terminal_status: 'success',
            position_x: 600,
            position_y: 100,
          },
        ],
        edges: [
          { source: 'start', source_outcome: 'start', target: 'facts', type: 'execution' },
          { source: 'facts', source_outcome: 'success', target: 'end', type: 'execution' },
        ],
      },
    },
  });
}

function runDetail() {
  return {
    run: {
      id: RUN_ID,
      name: 'set-vars-run',
      status: 'SUCCESS',
      flow_id: FLOW_ID,
      flow_name: 'Set Vars Flow',
      flow_definition_version: 1,
      flow_definition_id: FLOW_ID,
      display_targets_json: { primary: ['sw-01'] },
      params_json: null,
      related_targets_json: null,
      started_at: '2026-01-20T10:00:00Z',
      finished_at: '2026-01-20T10:00:02Z',
      duration: 2,
      created_at: '2026-01-20T10:00:00Z',
      updated_at: '2026-01-20T10:00:02Z',
    },
    step_runs: [
      {
        id: 'sr-facts',
        run_id: RUN_ID,
        step_id: 'facts',
        name: 'Read facts',
        sequence: 1,
        status: 'SUCCESS',
        started_at: '2026-01-20T10:00:00Z',
        finished_at: '2026-01-20T10:00:02Z',
        attempt: 1,
        max_attempts: 1,
        error: null,
        result_json: {
          summary: 'Set 3 variable(s)',
          output: {
            changed: { target_version: '17.9.5a', install_mode: 'INSTALL', need_bytes: 1201485312 },
            before: {},
          },
        },
      },
    ],
    events: [],
    artifacts: [],
    approvals: [],
  };
}

async function expectTags(page: Page) {
  const node = page.locator(NODE);
  await expect(node).toBeVisible({ timeout: 15000 });
  const tags = node.locator('[data-testid="set-vars-tags"] [data-var]');
  await expect(tags).toHaveText(ASSIGNMENTS.map((a) => a.name));
  // The expressions stay off the canvas.
  await expect(node).not.toContainText('regex_replace');
}

test.describe('Set Variables node tags', () => {
  test('editor shows names only and the full expression on hover', async ({ page }) => {
    await setupApiMocks(page, { flows: [setVarsFlow()] });
    await page.goto(`/flows/${FLOW_ID}/edit`);
    await expectTags(page);

    await page.locator(NODE).locator('[data-var="need_bytes"]').hover();
    const tooltip = page.getByRole('tooltip');
    await expect(tooltip).toContainText('need_bytes = (inputs.image.size * 2.5) | int');
    await expect(tooltip).not.toContainText('Value:');
  });

  test('run view shows the assigned value on hover', async ({ page }) => {
    await setupApiMocks(page, { flows: [setVarsFlow()] });
    await page.route(`**/api/runs/${RUN_ID}`, (route) =>
      route.request().method() === 'GET'
        ? route.fulfill({ status: 200, json: runDetail() })
        : route.fallback(),
    );
    await page.route(`**/api/runs/${RUN_ID}/events*`, (route) =>
      route.fulfill({ status: 200, json: { events: [], next_seq: null, has_more: false } }),
    );
    await page.route(`**/api/runs/${RUN_ID}/monitors`, (route) =>
      route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
    );
    await page.route(`**/api/runs/${RUN_ID}/approvals`, (route) =>
      route.fulfill({ status: 200, json: [] }),
    );

    await page.goto(`/runs/${RUN_ID}`);
    await expectTags(page);

    await page.locator(NODE).locator('[data-var="install_mode"]').hover();
    const tooltip = page.getByRole('tooltip');
    await expect(tooltip).toContainText("install_mode = 'INSTALL' if run.vars.target_version");
    await expect(tooltip).toContainText('Value: INSTALL');

    // Each tag has its own tooltip; let the first one finish closing so the
    // next lookup matches a single tooltip. Move in steps: Radix closes a
    // tooltip on a pointer move after the pointer has left, not on one jump.
    await page.mouse.move(0, 0, { steps: 5 });
    await expect(tooltip).toBeHidden();
    await page.locator(NODE).locator('[data-var="need_bytes"]').hover();
    await expect(page.getByRole('tooltip')).toContainText('Value: 1201485312');
  });
});
