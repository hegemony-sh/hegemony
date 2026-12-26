// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Page } from '@playwright/test';

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';
import { openStepSection, expandHandlerAdvanced } from './helpers/graph-editor';

let saved: SavedNode[] | null = null;

type SavedNode = {
  id: string;
  params?: Record<string, unknown>;
  config?: Record<string, unknown>;
};

/**
 * Open the editor on a flow where an Assert Evidence step reads a Collect Evidence step.
 * `assertConfig` puts settings under the step's deprecated `config` key, as an
 * imported or hand-written flow may.
 */
async function openFlowEditor(
  page: Page,
  assertParams: Record<string, unknown>,
  assertConfig?: Record<string, unknown>,
) {
  await setupApiMocks(page);
  await page.route(
    /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
    async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          ...mockData.flows.preChangeChecks,
          definition_json: {
            graph: {
              nodes: [
                { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
                {
                  id: 'check-router',
                  type: 'step',
                  name: 'Check Router',
                  handler: 'netcli.collect_evidence',
                  params: { commands: ['show version', 'show ip route'] },
                  target_selectors: [{ type: 'role', role: 'core' }],
                  position_x: 100,
                  position_y: 240,
                },
                {
                  id: 'assert-version',
                  type: 'step',
                  name: 'Assert Version',
                  handler: 'evidence.assert',
                  params: assertParams,
                  ...(assertConfig && { config: assertConfig }),
                  position_x: 100,
                  position_y: 400,
                },
                {
                  id: 'run-lab',
                  type: 'step',
                  name: 'Run Lab',
                  handler: 'container.run',
                  params: { image: 'alpine:3.20' },
                  position_x: 400,
                  position_y: 400,
                },
                { id: 'end', type: 'terminal', name: 'End', position_x: 100, position_y: 560 },
              ],
              edges: [
                { id: 'e1', source: 'start_1', target: 'check-router', source_outcome: 'start' },
                {
                  id: 'e2',
                  source: 'check-router',
                  target: 'assert-version',
                  source_outcome: 'success',
                },
                { id: 'e3', source: 'assert-version', target: 'end', source_outcome: 'success' },
              ],
            },
          },
        },
      });
    },
  );
  await page.route('**/api/flows/*/versioning-info', (route) =>
    route.fulfill({
      status: 200,
      json: {
        committed_version: 1,
        draft_hash: 'h',
        committed_hash: 'h',
        draft_updated_at: new Date().toISOString(),
        is_dirty: false,
      },
    }),
  );
  await page.route(/\/api\/flows\/[^/?]+(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'PUT') {
      await route.fallback();
      return;
    }
    const body = route.request().postDataJSON() as { graph?: { nodes: SavedNode[] } };
    saved = body.graph?.nodes ?? null;
    await route.fulfill({
      status: 200,
      json: { ...mockData.flows.preChangeChecks, definition_json: { graph: body.graph } },
    });
  });
  await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
  await expect(page.getByRole('application')).toBeVisible({ timeout: 30000 });
}

/** Click Save Draft and return the nodes the editor sent. */
async function saveDraft(page: Page): Promise<SavedNode[]> {
  saved = null;
  const saveButton = page.getByRole('button', { name: 'Save Draft' });
  await expect(saveButton).toBeEnabled();
  await saveButton.click();
  await expect.poll(() => saved !== null, { timeout: 5000 }).toBe(true);
  return saved!;
}

async function openStep(page: Page, name: string) {
  const node = page.getByRole('application').getByText(name).first();
  const editButton = page.getByRole('button', { name: 'Edit node' });
  await expect(async () => {
    await node.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible();
}

test.describe('Step editor params', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
  });

  test('keeps the picked evidence output', async ({ page }) => {
    await openFlowEditor(page, { artifact_step_id: 'check-router' });
    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');

    const picker = page.getByRole('combobox', { name: 'Evidence Output' });
    await expect(picker).toBeEnabled();
    await picker.click();
    await page.getByRole('option', { name: 'core / show ip route' }).click();

    // Picking an option sets target_role and command together; neither may
    // be lost, or the picker falls back to its placeholder.
    await expect(picker).toHaveText('core / show ip route');

    await picker.click();
    await page.getByRole('option', { name: 'core / show version' }).click();
    await expect(picker).toHaveText('core / show version');
  });

  test('a picked evidence output fills its required field', async ({ page }) => {
    await openFlowEditor(page, { artifact_step_id: 'check-router' });
    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');

    // The control writes target_role and command, not a key of its own.
    const frame = page.getByTestId('step-field-_evidence_output');
    await expect(frame).toHaveAttribute('data-missing', 'true');
    const picker = page.getByRole('combobox', { name: 'Evidence Output' });
    await picker.click();
    await page.getByRole('option', { name: 'core / show version' }).click();
    await expect(frame).not.toHaveAttribute('data-missing', 'true');
    await expect(page.getByRole('button', { name: 'Go to Evidence Output' })).toHaveCount(0);
  });

  test('opens a step whose settings sit under config with their values', async ({ page }) => {
    await openFlowEditor(
      page,
      {},
      { artifact_step_id: 'check-router', target_role: 'core', command: 'show version' },
    );
    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');

    // The worker runs the step with config merged under params; the editor
    // shows the same values instead of empty required fields.
    await expect(page.getByRole('combobox', { name: 'Evidence Output' })).toHaveText(
      'core / show version',
    );
    await expect(page.getByTestId('step-field-_evidence_output')).not.toHaveAttribute(
      'data-missing',
      'true',
    );

    // An edit saves every setting under params, the one canonical key.
    const picker = page.getByRole('combobox', { name: 'Evidence Output' });
    await picker.click();
    await page.getByRole('option', { name: 'core / show ip route' }).click();
    const nodes = await saveDraft(page);
    const assertNode = nodes.find((node) => node.id === 'assert-version');
    expect(assertNode?.params).toMatchObject({
      artifact_step_id: 'check-router',
      target_role: 'core',
      command: 'show ip route',
    });
    expect(assertNode?.config ?? {}).toEqual({});
  });

  test('container options stay under config, as the API leaves them', async ({ page }) => {
    await openFlowEditor(
      page,
      {},
      { artifact_step_id: 'check-router', target_role: 'core', egress_mode: 'deny-all' },
    );
    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');

    const picker = page.getByRole('combobox', { name: 'Evidence Output' });
    await picker.click();
    await page.getByRole('option', { name: 'core / show version' }).click();
    const nodes = await saveDraft(page);
    const assertNode = nodes.find((node) => node.id === 'assert-version');
    expect(assertNode?.params).not.toHaveProperty('egress_mode');
    expect(assertNode?.params).toMatchObject({ artifact_step_id: 'check-router' });
    expect(assertNode?.config).toEqual({ egress_mode: 'deny-all' });
  });

  test('a config key named __proto__ is kept as a setting', async ({ page }) => {
    // JSON.parse makes "__proto__" an own key, as the API response does; an
    // object literal would set the prototype instead.
    const config = JSON.parse(
      '{"artifact_step_id": "check-router", "target_role": "core", ' +
        '"command": "show version", "__proto__": {"keep": "me"}}',
    ) as Record<string, unknown>;
    await openFlowEditor(page, {}, config);
    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');
    const picker = page.getByRole('combobox', { name: 'Evidence Output' });
    await picker.click();
    await page.getByRole('option', { name: 'core / show ip route' }).click();

    const nodes = await saveDraft(page);
    const params = nodes.find((node) => node.id === 'assert-version')?.params ?? {};
    expect(Object.getOwnPropertyDescriptor(params, '__proto__')?.value).toEqual({ keep: 'me' });
  });

  test('a params value wins over the same key under config', async ({ page }) => {
    await openFlowEditor(
      page,
      { artifact_step_id: 'check-router', target_role: 'core', command: 'show ip route' },
      { command: 'show version' },
    );
    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');

    await expect(page.getByRole('combobox', { name: 'Evidence Output' })).toHaveText(
      'core / show ip route',
    );
  });

  test('drops every link to a deleted evidence step', async ({ page }) => {
    await openFlowEditor(page, {
      artifact_step_id: 'check-router',
      target_role: 'core',
      command: 'show version',
    });

    await openStep(page, 'Check Router');
    await page.getByRole('button', { name: 'Delete Node', exact: true }).click();
    const confirm = page.getByRole('dialog', { name: 'Delete Node' });
    if (await confirm.isVisible().catch(() => false)) {
      await confirm.getByRole('button', { name: /delete/i }).click();
    }
    await expect(page.getByRole('application').getByText('Check Router')).toHaveCount(0);

    // Opening the step mounts two fields that each clear their own stale
    // keys in the same render. Neither clear may undo the other.
    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');
    await expect(page.getByRole('combobox', { name: 'Evidence Output' })).toBeDisabled();

    const nodes = await saveDraft(page);
    // The step must still be saved; a missing step would pass the checks below.
    const assertNode = nodes.find((node) => node.id === 'assert-version');
    expect(assertNode).toBeDefined();
    const params = assertNode?.params ?? {};
    expect(params).not.toHaveProperty('artifact_step_id');
    expect(params).not.toHaveProperty('target_role');
    expect(params).not.toHaveProperty('command');
  });

  test('drops a link to a step that does not collect evidence', async ({ page }) => {
    // A flow written by hand or imported can point at any step.
    await openFlowEditor(page, {
      artifact_step_id: 'end',
      target_role: 'core',
      command: 'show version',
    });

    await openStep(page, 'Assert Version');
    await openStepSection(page, 'Handler');
    await expect(page.getByRole('combobox', { name: 'Evidence Output' })).toBeDisabled();

    const nodes = await saveDraft(page);
    // The step must still be saved; a missing step would pass the checks below.
    const assertNode = nodes.find((node) => node.id === 'assert-version');
    expect(assertNode).toBeDefined();
    const params = assertNode?.params ?? {};
    expect(params).not.toHaveProperty('artifact_step_id');
    expect(params).not.toHaveProperty('target_role');
    expect(params).not.toHaveProperty('command');
  });

  test('keeps both writes when one change writes two params', async ({ page }) => {
    await openFlowEditor(page, { artifact_step_id: 'check-router' });
    await openStep(page, 'Run Lab');
    await expandHandlerAdvanced(page);

    // Setting a network mode also writes network_disabled: false. Both writes
    // run in one blur handler, before any re-render, so the second must build
    // on the first instead of on the params the editor last rendered.
    const networkMode = page.locator('#network_mode');
    await networkMode.fill('clab-mylab');
    await networkMode.blur();

    const nodes = await saveDraft(page);
    const params = nodes.find((node) => node.id === 'run-lab')?.params ?? {};
    expect(params).toMatchObject({
      image: 'alpine:3.20',
      network_mode: 'clab-mylab',
      network_disabled: false,
    });
  });
});
