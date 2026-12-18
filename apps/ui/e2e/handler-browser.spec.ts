// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Page } from '@playwright/test';

import { test, expect } from './fixtures/base';
import { getGraphEditorRegion, openStepSection } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

const SHOTS_DIR = process.env.HANDLER_BROWSER_SHOTS;

async function shot(page: Page, name: string) {
  if (SHOTS_DIR) await page.screenshot({ path: `${SHOTS_DIR}/${name}.png` });
}

/** Open the editor on a flow whose two steps run Collect Evidence and Execute Shell. */
async function openFlowEditor(
  page: Page,
  beforeOpen?: () => Promise<unknown>,
  docMarkdown = '# TLS Certificate Check\n\nReads the certificate each target serves.',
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
                  params: { commands: ['show version'], max_parallel_devices: 1 },
                  target_selectors: [{ type: 'role', role: 'core' }],
                  position_x: 100,
                  position_y: 240,
                },
                {
                  id: 'restart-agent',
                  type: 'step',
                  name: 'Restart Agent',
                  handler: 'shell.execute',
                  params: {},
                  position_x: 100,
                  position_y: 400,
                },
                { id: 'end', type: 'terminal', name: 'End', position_x: 100, position_y: 560 },
              ],
              edges: [
                { id: 'e1', source: 'start_1', target: 'check-router', source_outcome: 'start' },
                {
                  id: 'e2',
                  source: 'check-router',
                  target: 'restart-agent',
                  source_outcome: 'success',
                },
                { id: 'e3', source: 'restart-agent', target: 'end', source_outcome: 'success' },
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
  await page.route('**/api/flows/step-handler-types/*/docs', (route) =>
    route.fulfill({
      status: 200,
      json: {
        handler_id: 'probe.tls',
        markdown: docMarkdown,
        source_package: 'hegemony_step_probes',
        distribution: 'hegemony-step-probes',
        version: '1.4.0',
      },
    }),
  );
  await beforeOpen?.();
  await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
  await expect(page.getByRole('application')).toBeVisible({ timeout: 30000 });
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

function browser(page: Page) {
  return page.getByRole('dialog', { name: 'Choose a handler' });
}

test.describe('Step handler browser', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
  });

  test('searches descriptions and picks a handler @smoke', async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');

    // The field says what the current handler does.
    await expect(
      page.getByText('Capture CLI command outputs from devices as evidence.'),
    ).toBeVisible();
    await shot(page, '1-field');

    await page.locator('#step-handler').click();
    const dialog = browser(page);
    await expect(dialog).toBeVisible();
    // The highlight starts on the step's current handler.
    await expect(dialog.getByRole('option', { name: /Collect Evidence.*Current/ })).toHaveAttribute(
      'aria-selected',
      'true',
    );

    // Centred on the editor pane, not on the window.
    const pane = await getGraphEditorRegion(page).boundingBox();
    const box = await dialog.boundingBox();
    expect(pane && box).toBeTruthy();
    const paneCentre = pane!.x + pane!.width / 2;
    expect(Math.abs(box!.x + box!.width / 2 - paneCentre)).toBeLessThan(40);
    await shot(page, '2-browser');

    // "expiry" is only in the TLS check's description, not its name.
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('expiry');
    await expect(dialog.getByRole('option')).toHaveCount(1);
    await expect(dialog.getByRole('option', { name: /TLS Certificate Check/ })).toBeVisible();
    await expect(dialog.getByRole('region', { name: 'Handler details' })).toContainText(
      'Devices or IP addresses',
    );
    // Switching would drop a setting the TLS check does not take.
    await expect(dialog.getByRole('note')).toContainText('Commands');
    await shot(page, '3-search');

    await page.keyboard.press('Enter');
    await expect(dialog).toBeHidden();
    await expect(page.locator('#step-handler')).toContainText('TLS Certificate Check');
  });

  test('groups by category and by what the flow already uses', async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    const dialog = browser(page);
    const groups = dialog.getByRole('navigation', { name: 'Handler groups' });

    await groups.getByRole('button', { name: /Used in this flow/ }).click();
    await expect(dialog.getByRole('option')).toHaveCount(1);
    await expect(dialog.getByRole('option', { name: /Execute Shell/ })).toBeVisible();

    await groups.getByRole('button', { name: /^NetBox/ }).click();
    await expect(dialog.getByRole('option')).toHaveCount(4);
    await shot(page, '4-category');
  });

  test('shows the plugin documentation in place', async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    const dialog = browser(page);
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('tls');
    await dialog.getByRole('tab', { name: 'Documentation' }).click();
    await expect(dialog.getByText('Reads the certificate each target serves.')).toBeVisible();
    await expect(dialog.getByText('hegemony-step-probes 1.4.0')).toBeVisible();
    await shot(page, '5-docs');
  });

  test("Enter on the browser's own buttons does not pick a handler", async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    const dialog = browser(page);
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('sleep');
    await expect(dialog.getByRole('option', { name: /Sleep/ })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    // A group button keeps its Enter: it switches the group, nothing is picked.
    await dialog.getByRole('button', { name: /^Checks/ }).focus();
    await page.keyboard.press('Enter');
    await expect(dialog).toBeVisible();
    // Close closes, without picking the highlighted handler.
    await dialog.getByRole('button', { name: 'Close' }).focus();
    await page.keyboard.press('Enter');
    await expect(dialog).toBeHidden();
    await expect(page.locator('#step-handler')).toContainText('Collect Evidence');
  });

  test('warns when a switch would drop the step targets', async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    const dialog = browser(page);
    // Sleep takes no targets: the step's role target would go.
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('sleep');
    await expect(dialog.getByRole('note')).toContainText('Targets');
    // The DNS check takes roles: the target stays, so it is not listed.
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('dns check');
    await expect(dialog.getByRole('note')).not.toContainText('Targets');
  });

  test('says so when the plugin documentation page is empty', async ({ page }) => {
    await openFlowEditor(page, undefined, '');
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    const dialog = browser(page);
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('tls');
    await dialog.getByRole('tab', { name: 'Documentation' }).click();
    await expect(dialog.getByText(/ships an empty documentation page/)).toBeVisible();
  });

  test('keeps the details under the list on a narrow pane', async ({ page }) => {
    await page.setViewportSize({ width: 700, height: 900 });
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    const dialog = browser(page);
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('sleep');
    const details = dialog.getByRole('region', { name: 'Handler details' });
    await expect(details).toBeVisible();
    await expect(details.getByRole('note')).toContainText('Targets');
  });

  test('Delete and Backspace in the browser do not touch the graph', async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    const dialog = browser(page);
    // The handler list takes focus on a click; its keys must stay in the browser.
    await dialog.getByRole('listbox').focus();
    await page.keyboard.press('Delete');
    await page.keyboard.press('Backspace');
    await expect(page.getByRole('dialog', { name: 'Delete Node' })).toHaveCount(0);
    await expect(dialog).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('application').getByText('Check Router').first()).toBeVisible();
  });

  test('naming a new step does not reopen the browser', async ({ page }) => {
    await openFlowEditor(page);
    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Step' }).click();
    await expect(browser(page)).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(browser(page)).toBeHidden();
    // The name drives the automatic node ID, which changes as it is typed.
    await page.locator('#node-name').fill('Check SSH');
    await expect(page.getByText(/Node ID:\s*check-ssh/)).toBeVisible();
    await expect(browser(page)).toBeHidden();
  });

  test('Esc closes without changing the step', async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await page.locator('#step-handler').click();
    await browser(page).getByRole('combobox', { name: 'Search handlers' }).fill('sleep');
    await page.keyboard.press('Escape');
    await expect(browser(page)).toBeHidden();
    await expect(page.locator('#step-handler')).toContainText('Collect Evidence');
  });

  test('a new step opens straight into the browser', async ({ page }) => {
    await openFlowEditor(page);
    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Step' }).click();
    const dialog = browser(page);
    await expect(dialog).toBeVisible();
    await dialog.getByRole('combobox', { name: 'Search handlers' }).fill('sleep');
    await dialog.getByRole('button', { name: 'Use this handler' }).click();
    await expect(page.locator('#step-handler')).toContainText('Sleep');
  });

  test('a new step opens the browser even when another card was open', async ({ page }) => {
    await openFlowEditor(page);
    await openStep(page, 'Check Router');
    await openStepSection(page, 'Execution');
    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Step' }).click();
    await expect(browser(page)).toBeVisible();
    await page.keyboard.press('Escape');
    // The new step's empty handler and name are both in view.
    await expect(page.locator('#step-handler')).toBeVisible();
    await expect(page.locator('#node-name')).toBeVisible();
  });

  test('a second new step opens the browser again', async ({ page }) => {
    await openFlowEditor(page);
    for (const _ of [1, 2]) {
      await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
      await page.getByRole('menuitem', { name: 'Step' }).click();
      await expect(browser(page)).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(browser(page)).toBeHidden();
    }
  });

  test('loads the catalog with the editor and shows no zero counts while it loads', async ({
    page,
  }) => {
    let requested = false;
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    await openFlowEditor(page, () =>
      page.route('**/api/flows/step-handler-types', async (route) => {
        requested = true;
        await held;
        await route.fallback();
      }),
    );
    // Asked for as the editor opens, before any step is selected.
    await expect.poll(() => requested).toBe(true);

    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Step' }).click();
    const dialog = browser(page);
    const allGroup = dialog
      .getByRole('navigation', { name: 'Handler groups' })
      .getByRole('button', { name: /All handlers/ });
    await expect(dialog.getByText('Loading handlers…')).toBeVisible();
    await expect(allGroup).toContainText('Loading…');
    await expect(allGroup).not.toContainText('0');

    release();
    await expect(allGroup).toContainText(/\d+/);
    await expect(allGroup).not.toContainText('Loading…');
    await expect(dialog.getByText('Loading handlers…')).toBeHidden();
  });

  test('says so when the handler catalog fails to load', async ({ page }) => {
    await openFlowEditor(page, () =>
      page.route('**/api/flows/step-handler-types', (route) =>
        route.fulfill({ status: 500, json: { detail: 'boom' } }),
      ),
    );
    await getGraphEditorRegion(page).getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Step' }).click();
    await expect(
      browser(page).getByText('Failed to load the handler catalog. Check the API and reload.'),
    ).toBeVisible({ timeout: 15000 });
  });
});
