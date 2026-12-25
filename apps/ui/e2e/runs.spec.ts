// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import type { RunListItem } from '../src/api/contract';
import { setupApiMocks } from './mocks/api';
import {
  createDevice,
  createDeviceFieldInterface,
  createFlow,
  createFlowDefinitionJson,
  createRunListItem,
  createSite,
  createStoredFile,
  createInventoryProvider,
} from './mocks/factories';

async function openRunsPage(page: Page) {
  await page.goto('/runs');
  await page.waitForURL('**/runs');
  await expect(page.getByRole('button', { name: 'New Run' })).toBeVisible({
    timeout: 15000,
  });
}

async function openRunDetailPage(page: Page, runId: string) {
  await page.goto(`/runs/${runId}`);
  await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
}

/** The name the new-run page mints: run-YYYYMMDD-HHMMSS-XXXXXXXX. */
const GENERATED_RUN_NAME = /^run-\d{8}-\d{6}-[A-Z0-9]{8}$/;

async function openNewRunPage(page: Page, search = '') {
  await page.goto(`/runs/new${search}`);
  await expect(page.getByRole('heading', { name: /New\s+Run/i, level: 1 })).toBeVisible({
    timeout: 15000,
  });
}

/** The run name shown in the page header. */
async function headerRunName(page: Page): Promise<string> {
  const text = await page.getByText(GENERATED_RUN_NAME).textContent();
  expect(text).toMatch(GENERATED_RUN_NAME);
  return text as string;
}

/** Pick a flow in the searchable picker, then one of its committed versions. */
async function pickFlowAndVersion(page: Page, flowName: string | RegExp, version = 1) {
  await page.getByRole('combobox', { name: 'Name' }).click();
  await page.getByRole('option', { name: flowName }).click();
  const versionSelect = page.getByRole('combobox', { name: 'Version' });
  await expect(versionSelect).toContainText('Select version');
  await versionSelect.click();
  await page.getByRole('option', { name: new RegExp(`^v${version}\\b`) }).click();
}

/** A compiled contract with one free-text input, for run forms the tests fill in. */
function textFieldContract(fieldId: string, label: string) {
  return {
    sections: [
      { id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: [fieldId] }] },
    ],
    fields: {
      [fieldId]: {
        type: 'core.text',
        label,
        description: null,
        required: false,
        multiple: false,
        default_value: null,
        config: {},
        routes_to: 'inputs',
      },
    },
  };
}

/**
 * The runtime form's input for the field with this label. The form's labels
 * carry no htmlFor, so the input is the sibling that follows the label's row.
 */
function formTextbox(page: Page, label: string) {
  return page.locator('label', { hasText: label }).locator('xpath=../following-sibling::input');
}

/**
 * Answer the POST that starts a run and keep its body for the assertions.
 * Other methods fall through to the shared mocks. Returns a getter, since the
 * body only exists once Start Run has been clicked.
 */
async function captureRunCreate(page: Page, runId: string) {
  let body: Record<string, unknown> | null = null;
  await page.route(/\/api\/runs(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }
    body = route.request().postDataJSON() as Record<string, unknown>;
    await route.fulfill({ status: 201, json: { run_id: runId, workflow_id: `workflow-${runId}` } });
  });
  return () => body;
}

test.describe('Runs Page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('displays runs list with status indicators', async ({ page }) => {
    await openRunsPage(page);

    // Verify different runs are displayed
    await expect(page.getByText('upgrade-router-2026-01-17-001')).toBeVisible();
    await expect(page.getByText('check-switch-2026-01-17-002')).toBeVisible();
    await expect(page.getByText('failed-run-2026-01-16-001')).toBeVisible();
  });

  test('defaults to unfinished-first ordering and can sort by duration', async ({ page }) => {
    const sortRequests: string[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      if (url.pathname.endsWith('/api/runs') && url.searchParams.has('sort_by')) {
        sortRequests.push(`${url.searchParams.get('sort_by')}:${url.searchParams.get('sort_dir')}`);
      }
    });

    await openRunsPage(page);
    // Grouped (the default) leaves the Finished column out to make room for
    // Runs inside, but still orders by it: runs that have not finished are
    // the freshest thing on the page, so the list asks the server for
    // finished_at descending out of the box.
    await expect(page.getByRole('columnheader', { name: 'Runs inside' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Finished' })).toHaveCount(0);
    await expect.poll(() => sortRequests).toContain('finished_at:desc');

    // Duration is server-sortable now rather than a static column.
    await page.getByRole('button', { name: 'Duration' }).click();
    await expect.poll(() => sortRequests).toContain('duration:asc');

    await page.getByRole('button', { name: 'Duration' }).click();
    await expect.poll(() => sortRequests).toContain('duration:desc');

    // The flat list shows it, as it always did.
    await page
      .getByRole('group', { name: 'Child runs' })
      .getByRole('button', { name: 'Flat' })
      .click();
    await expect(page.getByRole('columnheader', { name: 'Finished' })).toBeVisible();
  });

  test('changing the page size reloads the list with that size', async ({ page }) => {
    const listPageSizes: string[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      // The status count badges also hit /api/runs; only the list sends a sort.
      if (url.pathname.endsWith('/api/runs') && url.searchParams.has('sort_by')) {
        listPageSizes.push(url.searchParams.get('per_page') ?? '');
      }
    });

    await openRunsPage(page);
    await expect.poll(() => listPageSizes).toContain('10');

    const pageSize = page.getByText('Show:').locator('..').getByRole('combobox');
    await pageSize.click();
    await page.getByRole('option', { name: '50' }).click();

    // Size change and page reset are one URL update, so neither undoes the other.
    await expect(page).toHaveURL(/[?&]per_page=50(&|$)/);
    await expect(pageSize).toHaveText('50');
    await expect.poll(() => listPageSizes).toContain('50');
  });

  test('displays run name and targets columns', async ({ page }) => {
    await openRunsPage(page);

    // Verify targets are displayed
    await expect(page.getByText('router-01').first()).toBeVisible();
    await expect(page.getByText('switch-01').first()).toBeVisible();
  });

  test('can navigate to run creation page', async ({ page }) => {
    await openRunsPage(page);

    // Click create run button (Play icon + "New Run" text)
    await page.getByRole('button', { name: 'New Run' }).click();

    // Should navigate to the new run form page
    await expect(page).toHaveURL(/.*runs\/new/);
  });

  test('run creation form shows a generated name in the header that can be renamed', async ({
    page,
  }) => {
    await page.goto('/runs/new');
    await expect(page.getByRole('heading', { name: /New\s+Run/i, level: 1 })).toBeVisible({
      timeout: 15000,
    });

    // The name is minted client-side in the server's format and shown up front.
    await expect(page.getByText(GENERATED_RUN_NAME)).toBeVisible();

    // Flow Information holds only the flow and version; the name box is gone.
    await expect(page.getByPlaceholder('Auto-generated if empty')).toHaveCount(0);
    await expect(page.getByRole('textbox')).toHaveCount(0);
    await expect(page.getByRole('combobox', { name: 'Name' })).toBeVisible();

    // The pencil opens an inline editor; Enter keeps the new name.
    await page.getByRole('button', { name: 'Edit run name' }).click();
    const nameInput = page.getByRole('textbox', { name: 'Run name' });
    await expect(nameInput).toHaveValue(GENERATED_RUN_NAME);
    await nameInput.fill('nightly-upgrade');
    await nameInput.press('Enter');
    await expect(page.getByText('nightly-upgrade')).toBeVisible();
    await expect(page.getByRole('textbox', { name: 'Run name' })).toHaveCount(0);

    // Escape drops an edit in progress.
    await page.getByRole('button', { name: 'Edit run name' }).click();
    await page.getByRole('textbox', { name: 'Run name' }).fill('discarded');
    await page.getByRole('textbox', { name: 'Run name' }).press('Escape');
    await expect(page.getByText('nightly-upgrade')).toBeVisible();
  });

  test('role-less flows can start without selecting devices', async ({ page }) => {
    const rolelessFlow = createFlow({
      id: 'flow-roleless',
      name: 'Roleless Automation',
      description: 'Flow without device targets',
      definition_json: createFlowDefinitionJson(),
    });

    let createRunRequest: Record<string, unknown> | null = null;

    await page.route(/\/api\/flows(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([rolelessFlow]),
      });
    });

    await page.route(/\/api\/runs(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      createRunRequest = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({ run_id: 'run-roleless', workflow_id: 'workflow-run-roleless' }),
      });
    });

    // setupApiMocks (called in beforeEach) returns 404 for versions of unknown flow IDs.
    // Override it here so handleFlowSelect can set selectedVersion and unblock the form.
    await page.route(/\/api\/flows\/flow-roleless\/versions(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: [
          {
            version: 1,
            message: 'Initial version',
            created_at: rolelessFlow.created_at,
            created_by: 'e2e-user',
          },
        ],
      });
    });

    await openNewRunPage(page);
    const runName = await headerRunName(page);

    // Picking a flow never picks a version: Start Run waits for that choice.
    await page.getByRole('combobox', { name: 'Name' }).click();
    await page.getByRole('option', { name: /Roleless Automation/ }).click();
    await expect(page.getByRole('combobox', { name: 'Version' })).toContainText('Select version');
    await expect(page.getByRole('button', { name: 'Start Run' })).toBeDisabled();

    await page.getByRole('combobox', { name: 'Version' }).click();
    await page.getByRole('option', { name: /^v1\b/ }).click();

    await expect(page.getByRole('heading', { name: 'Target Device' })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: 'Target Devices' })).toHaveCount(0);
    // No form on this version, so the card stays open.
    await expect(page.getByRole('combobox', { name: 'Version' })).toBeVisible();

    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(page).toHaveURL(/\/runs\/run-roleless$/);
    expect(createRunRequest).toMatchObject({ flow_id: 'flow-roleless', version: 1, name: runName });
    expect(createRunRequest).not.toHaveProperty('related_targets');
  });

  test('a slow version list for an earlier flow never replaces the current one', async ({
    page,
  }) => {
    const slowFlow = createFlow({
      id: 'flow-slow',
      name: 'Slow Versions',
      definition_json: createFlowDefinitionJson(),
    });
    const quickFlow = createFlow({
      id: 'flow-quick',
      name: 'Quick Versions',
      definition_json: createFlowDefinitionJson(),
    });
    const versionOf = (flow: typeof slowFlow, version: number) => ({
      version,
      message: `Version ${version}`,
      created_at: flow.created_at,
      created_by: 'e2e-user',
    });

    await page.route(/\/api\/flows(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: [slowFlow, quickFlow] });
    });

    // The first flow's versions answer only when the test lets them.
    let releaseSlowVersions: () => void = () => {};
    const slowVersionsReleased = new Promise<void>((resolve) => {
      releaseSlowVersions = resolve;
    });
    await page.route(/\/api\/flows\/flow-slow\/versions(\?.*)?$/, async (route) => {
      await slowVersionsReleased;
      await route.fulfill({ status: 200, json: [versionOf(slowFlow, 7)] });
    });
    await page.route(/\/api\/flows\/flow-quick\/versions(\?.*)?$/, async (route) => {
      await route.fulfill({ status: 200, json: [versionOf(quickFlow, 1)] });
    });

    await openNewRunPage(page);
    await page.getByRole('combobox', { name: 'Name' }).click();
    await page.getByRole('option', { name: /Slow Versions/ }).click();
    await page.getByRole('combobox', { name: 'Name' }).click();
    await page.getByRole('option', { name: /Quick Versions/ }).click();

    const versionSelect = page.getByRole('combobox', { name: 'Version' });
    await expect(versionSelect).toContainText('Select version');

    // Now the earlier answer arrives, late - and must be ignored.
    const slowAnswered = page.waitForResponse(/\/api\/flows\/flow-slow\/versions/);
    releaseSlowVersions();
    await slowAnswered;

    await versionSelect.click();
    await expect(page.getByRole('option', { name: /^v1\b/ })).toBeVisible();
    await expect(page.getByRole('option', { name: /^v7\b/ })).toHaveCount(0);
  });

  test('target picker filters by site and tag before selecting all matching devices', async ({
    page,
  }) => {
    const targetSite = createSite({ id: 'site-target-dc', name: 'Target DC' });
    const otherSite = createSite({ id: 'site-other', name: 'Other Site' });
    const { form, compiled_contract } = createDeviceFieldInterface({
      fieldId: 'targets',
      role: 'targets',
      label: 'Devices to upgrade',
      multiple: true,
    });
    const targetFlow = createFlow({
      id: 'flow-target-picker',
      name: 'Target Picker Flow',
      definition_json: createFlowDefinitionJson({ form }),
    });
    const targetDevices = [
      createDevice({
        id: 'device-core-1',
        name: 'core-1',
        mgmt_host: '192.0.2.11',
        provider_id: 'netbox-prod',
        external_id: 'nb-core-1',
        site_id: targetSite.id,
        tags: { role: 'core' },
      }),
      createDevice({
        id: 'device-core-2',
        name: 'core-2',
        mgmt_host: '192.0.2.12',
        provider_id: 'netbox-prod',
        external_id: 'nb-core-2',
        site_id: targetSite.id,
        tags: { role: 'core' },
      }),
      createDevice({
        id: 'device-local-core',
        name: 'local-core',
        mgmt_host: '192.0.2.13',
        site_id: targetSite.id,
        tags: { role: 'core' },
      }),
      createDevice({
        id: 'device-access-1',
        name: 'access-1',
        mgmt_host: '192.0.2.21',
        site_id: targetSite.id,
        tags: { role: 'access' },
      }),
      createDevice({
        id: 'device-other-core',
        name: 'other-core',
        mgmt_host: '192.0.2.31',
        site_id: otherSite.id,
        tags: { role: 'core' },
      }),
    ];
    let createRunRequest: Record<string, unknown> | null = null;

    await setupApiMocks(page, {
      sites: [targetSite, otherSite],
      devices: targetDevices,
      flows: [targetFlow],
      inventoryProviders: [
        createInventoryProvider({ id: 'netbox-prod', name: 'NetBox Production' }),
      ],
    });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ graph: form, compiled_contract }),
      });
    });
    await page.route(/\/api\/runs(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      createRunRequest = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({
          run_id: 'run-target-picker',
          workflow_id: 'workflow-target-picker',
        }),
      });
    });

    await openNewRunPage(page);
    const runName = await headerRunName(page);

    await pickFlowAndVersion(page, /Target Picker Flow/);

    // The version has a form, so the basics fold away behind their summary
    // and the form gets the page.
    await expect(page.getByTestId('run-flow-info-summary')).toHaveText(
      'Target Picker Flow · v1 (latest)',
    );
    await expect(page.getByRole('combobox', { name: 'Version' })).toHaveCount(0);

    await page.getByRole('button', { name: 'No devices selected' }).click();
    const dialog = page.getByRole('dialog', { name: /Select devices for targets/ });
    await expect(dialog).toBeVisible();

    await dialog.getByRole('combobox', { name: 'Site' }).click();
    await page.getByRole('option', { name: 'Target DC' }).click();
    await dialog.getByRole('combobox', { name: /Inventory source/ }).click();
    await page.getByRole('option', { name: /NetBox Production/ }).click();
    await dialog.getByLabel('Tag key').fill('role');
    await dialog.getByLabel('Tag value').fill('core');

    await expect(dialog.getByText('2 matching devices')).toBeVisible();
    await expect(dialog.getByText('Source: NetBox Production (netbox)').first()).toBeVisible();
    await dialog.getByRole('button', { name: 'Select all matching' }).click();
    await expect(dialog.getByText('Selected all 2 matching devices.')).toBeVisible();
    await dialog.getByRole('button', { name: 'Done' }).click();

    await expect(page.getByRole('button', { name: '2 selected' })).toBeVisible();
    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(page).toHaveURL(/\/runs\/run-target-picker$/);
    // Device-target fields submit through params (keyed by field id); the
    // backend splits them into related_targets at run creation.
    expect(createRunRequest).toMatchObject({
      flow_id: 'flow-target-picker',
      name: runName,
      params: { targets: ['device-core-1', 'device-core-2'] },
    });
  });

  test('reopening the collapsed basics stays open until the selection changes', async ({
    page,
  }) => {
    const { form, compiled_contract } = createDeviceFieldInterface({
      fieldId: 'device',
      role: 'default',
      label: 'Target device',
      multiple: false,
    });
    const formFlow = createFlow({
      id: 'flow-with-form',
      name: 'Form Flow',
      definition_json: createFlowDefinitionJson({ form }),
      version: 2,
      committed_version: 2,
    });

    await setupApiMocks(page, { flows: [formFlow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ graph: form, compiled_contract }),
      });
    });

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /Form Flow/, 2);
    await expect(page.getByTestId('run-flow-info-summary')).toHaveText('Form Flow · v2 (latest)');

    // A manual reopen wins: the card does not fold again for the same choice.
    await page.getByRole('button', { name: /Flow Information/ }).click();
    await expect(page.getByRole('combobox', { name: 'Version' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'No devices selected' })).toBeVisible();
    await expect(page.getByTestId('run-flow-info-summary')).toHaveCount(0);

    // A different version is a new choice, and folds once more. v1 is not the
    // newest committed version, so the summary does not call it the latest.
    await page.getByRole('combobox', { name: 'Version' }).click();
    await page.getByRole('option', { name: /^v1\b/ }).click();
    await expect(page.getByTestId('run-flow-info-summary')).toHaveText('Form Flow · v1');
  });

  test('a flow version without a form keeps the basics open', async ({ page }) => {
    const plainFlow = createFlow({
      id: 'flow-plain',
      name: 'Plain Flow',
      description: 'No runtime form',
      definition_json: createFlowDefinitionJson(),
    });

    // setupApiMocks answers the interface route with compiled_contract: null.
    await setupApiMocks(page, { flows: [plainFlow] });

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /Plain Flow/);

    await expect(page.getByText('No form defined yet')).toBeVisible();
    await expect(page.getByRole('combobox', { name: 'Version' })).toBeVisible();
    await expect(page.getByTestId('run-flow-info-summary')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Start Run' })).toBeEnabled();
  });

  test("a flow's Run button prefills its newest version, folded away", async ({ page }) => {
    const linkedFlow = createFlow({
      id: 'flow-linked',
      name: 'Linked Flow',
      definition_json: createFlowDefinitionJson(),
      version: 3,
      committed_version: 3,
    });

    await setupApiMocks(page, { flows: [linkedFlow] });

    // What a flow's "Run" button links to: the flow, and no version.
    await openNewRunPage(page, '?flowId=flow-linked');

    // "Run this flow" means its newest committed version, so the page fills
    // that in and folds the card rather than asking a question already
    // answered - this version has no run form, and it folds all the same.
    await expect(page.getByTestId('run-flow-info-summary')).toHaveText('Linked Flow · v3 (latest)');
    await expect(page.getByRole('combobox', { name: 'Version' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Start Run' })).toBeEnabled();

    // Reopening shows the same choice, and only the newest row is marked.
    await page.getByRole('button', { name: /Flow Information/ }).click();
    await expect(page.getByRole('combobox', { name: 'Name' })).toContainText('Linked Flow');
    const versionSelect = page.getByRole('combobox', { name: 'Version' });
    await expect(versionSelect).toContainText('v3 (latest)');
    await versionSelect.click();
    await expect(page.getByRole('option', { name: /^v3 \(latest\)/ })).toBeVisible();
    await expect(page.getByRole('option', { name: /^v2 -/ })).toBeVisible();
    await expect(page.getByRole('option', { name: /\(latest\)/ })).toHaveCount(1);
  });

  test('a version link prefills that version and never calls an older one latest', async ({
    page,
  }) => {
    const olderFlow = createFlow({
      id: 'flow-older',
      name: 'Older Version Flow',
      definition_json: createFlowDefinitionJson(),
      version: 4,
      committed_version: 4,
    });

    await setupApiMocks(page, { flows: [olderFlow] });

    // What "Run this version" links to when the version is not the newest.
    await openNewRunPage(page, '?flowId=flow-older&version=2');

    await expect(page.getByTestId('run-flow-info-summary')).toHaveText('Older Version Flow · v2');
    await expect(page.getByRole('combobox', { name: 'Version' })).toHaveCount(0);

    await page.getByRole('button', { name: /Flow Information/ }).click();
    await expect(page.getByRole('combobox', { name: 'Version' })).toContainText('v2 - Version 2');
  });

  test('rerun form resolves preselected target device names instead of showing UUID prefixes', async ({
    page,
  }) => {
    const device = createDevice({
      id: '11111111-1234-4567-8901-123456789abc',
      name: 'primary-router',
      hostname: 'primary-router.example.com',
      mgmt_host: '192.0.2.42',
    });
    const { form, compiled_contract } = createDeviceFieldInterface({
      fieldId: 'device',
      role: 'default',
      label: 'Primary target device',
      multiple: false,
    });
    const flow = createFlow({
      id: 'flow-rerun-targets',
      name: 'Rerun Target Flow',
      definition_json: createFlowDefinitionJson({ form }),
    });
    const searchParams = new URLSearchParams({
      rerun: 'true',
      flowId: flow.id,
      version: '1',
      relatedTargets: JSON.stringify({ default: [device.id] }),
    });

    await setupApiMocks(page, { devices: [device], flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ graph: form, compiled_contract }),
      });
    });

    await openNewRunPage(page, `?${searchParams.toString()}`);

    await expect(page.getByRole('button', { name: 'primary-router', exact: true })).toBeVisible();
    await expect(page.getByText('11111111')).toHaveCount(0);
    // Flow and version came from the link and the form has loaded, so the
    // basics are folded behind their summary.
    await expect(page.getByTestId('run-flow-info-summary')).toHaveText(
      'Rerun Target Flow · v1 (latest)',
    );
    await expect(page.getByRole('combobox', { name: 'Version' })).toHaveCount(0);
  });

  test('a rule shows a hint while typing and an error only after Start Run', async ({ page }) => {
    const base = textFieldContract('hostname', 'Hostname');
    const compiled_contract = {
      sections: [
        {
          id: 'main',
          title: 'Inputs',
          description: null,
          rows: [{ field_ids: ['hostname'] }, { field_ids: ['ticket'] }],
        },
      ],
      fields: {
        hostname: {
          ...base.fields.hostname,
          config: {
            validations: [
              { id: 'r1', op: 'starts_with', operand: { kind: 'value', value: 'sw-' } },
            ],
          },
        },
        ticket: { ...base.fields.hostname, label: 'Ticket', required: true },
      },
    };
    const flow = createFlow({
      id: 'flow-hints',
      name: 'Hint Flow',
      definition_json: createFlowDefinitionJson(),
    });
    const otherFlow = createFlow({
      id: 'flow-hints-other',
      name: 'Other Hint Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow, otherFlow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-hints');

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /^Hint Flow/);
    const hostnameField = page.locator('[data-field-id="hostname"]');
    const ticketField = page.locator('[data-field-id="ticket"]');
    const hostname = formTextbox(page, 'Hostname');

    // Untouched fields say nothing, not even the required one.
    await expect(hostnameField).toHaveAttribute('data-field-state', 'none');
    await expect(ticketField).toHaveAttribute('data-field-state', 'none');

    // While typing: a hint, not an error.
    await hostname.fill('rtr-1');
    await expect(hostnameField).toHaveAttribute('data-field-state', 'hint');
    await expect(hostnameField.getByRole('status')).toHaveText(
      "Not valid yet: Must start with 'sw-'",
    );
    await expect(hostnameField.getByRole('alert')).toHaveCount(0);

    // Start Run: both problems become errors, the first is focused, no run starts.
    await page.getByRole('button', { name: 'Start Run' }).click();
    await expect(hostnameField).toHaveAttribute('data-field-state', 'error');
    await expect(hostnameField.getByRole('alert')).toHaveText("Error: Must start with 'sw-'");
    await expect(ticketField.getByRole('alert')).toHaveText('Error: Ticket is required.');
    await expect(hostname).toBeFocused();
    // The error is tied to its input for assistive tech.
    await expect(hostname).toHaveAttribute('aria-invalid', 'true');
    await expect(hostname).toHaveAttribute('aria-describedby', 'field-hostname-feedback');
    expect(createRunRequest()).toBeNull();

    // Editing a field turns its error back into a hint, then clears it.
    await hostname.fill('sw');
    await expect(hostnameField).toHaveAttribute('data-field-state', 'hint');
    await expect(hostname).not.toHaveAttribute('aria-invalid', 'true');
    await expect(ticketField).toHaveAttribute('data-field-state', 'error');
    await hostname.fill('sw-1');
    await expect(hostnameField).toHaveAttribute('data-field-state', 'none');

    // A second refused Start Run focuses the first error again, also when
    // that field was a hint in between.
    await hostname.fill('rtr-2');
    await expect(hostnameField).toHaveAttribute('data-field-state', 'hint');
    await formTextbox(page, 'Ticket').focus();
    await page.getByRole('button', { name: 'Start Run' }).click();
    await expect(hostnameField).toHaveAttribute('data-field-state', 'error');
    await expect(hostname).toBeFocused();

    // Another flow starts clean: no errors before its own attempt.
    await page.getByText('Flow Information').click();
    await pickFlowAndVersion(page, /Other Hint Flow/);
    await expect(ticketField).toHaveAttribute('data-field-state', 'none');
    await expect(page.locator('[data-field-state="error"]')).toHaveCount(0);

    await formTextbox(page, 'Hostname').fill('sw-1');
    await formTextbox(page, 'Ticket').fill('CHG-1');
    await page.getByRole('button', { name: 'Start Run' }).click();
    await expect.poll(createRunRequest).not.toBeNull();
  });

  test('a refused Start Run focuses the field when its input is disabled', async ({ page }) => {
    // A required select without options: its control is disabled.
    const compiled_contract = {
      sections: [
        { id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['region'] }] },
      ],
      fields: {
        region: {
          type: 'core.enum',
          label: 'Region',
          description: null,
          required: true,
          multiple: false,
          default_value: null,
          config: {},
          option_source: { kind: 'core.static', static_options: [], filters: null, config: null },
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-disabled-error',
      name: 'Disabled Error Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /Disabled Error Flow/);
    const regionField = page.locator('[data-field-id="region"]');
    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(regionField).toHaveAttribute('data-field-state', 'error');
    await expect(regionField).toBeFocused();
  });

  test('the window field refuses a time the clocks skip and sends real hours', async ({ page }) => {
    const compiled_contract = {
      sections: [{ id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['mw'] }] }],
      fields: {
        mw: {
          type: 'core.time_window',
          label: 'Maintenance window',
          description: null,
          required: true,
          multiple: false,
          default_value: null,
          config: {},
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-window-dst',
      name: 'Window DST Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-window-dst');

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /Window DST Flow/);
    await page.getByRole('combobox', { name: 'Time zone' }).click();
    await page.getByPlaceholder('Search time zones...').fill('Prague');
    await page.getByRole('option', { name: 'Europe/Prague' }).click();

    // 02:30 on the night the clocks go forward in Prague does not exist.
    const start = page.locator('#field-mw-start');
    await start.fill('2099-03-29T02:30');
    await expect(page.getByText(/does not exist in Europe\/Prague/)).toBeVisible();
    // Start Run refuses it: the problem is listed and no run is created.
    await page.getByRole('button', { name: 'Start Run' }).click();
    await expect(page.getByText(/does not exist in Europe\/Prague/)).toHaveCount(2);
    expect(createRunRequest()).toBeNull();
    // The window is the form's first error: it is marked and focused.
    await expect(page.locator('[data-field-id="mw"]')).toHaveAttribute('data-field-state', 'error');
    await expect(start).toBeFocused();

    // The night the clocks go back: 01:30 plus "2 h" is two real hours, which
    // the wall clock shows as 02:30 (the hour repeats).
    await start.fill('2099-10-25T01:30');
    await page
      .getByRole('group', { name: 'Window length' })
      .getByRole('button', { name: '2 h' })
      .click();
    await expect(page.getByText('(2 h), Europe/Prague')).toBeVisible();
    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect.poll(createRunRequest).not.toBeNull();
    const params = (createRunRequest() as { params: Record<string, unknown> }).params;
    expect(params.mw).toEqual({
      start: '2099-10-24T23:30:00Z',
      end: '2099-10-25T01:30:00Z',
      timezone: 'Europe/Prague',
    });
  });

  test('a repository file field sends the picked files as repository + path refs', async ({
    page,
  }) => {
    const compiled_contract = {
      sections: [
        { id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['fw', 'extras'] }] },
      ],
      fields: {
        fw: {
          type: 'files.repository_file',
          label: 'Firmware',
          description: null,
          required: true,
          multiple: false,
          default_value: null,
          config: { multiple: false, folder: 'firmware' },
          routes_to: 'inputs',
        },
        extras: {
          type: 'files.repository_file',
          label: 'Extras',
          description: null,
          required: false,
          multiple: true,
          default_value: [{ repository: 'Internal object storage', path: 'readme.txt' }],
          config: { multiple: true },
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-file-ref',
      name: 'File Ref Flow',
      definition_json: createFlowDefinitionJson(),
    });
    const storedFiles = [
      createStoredFile({
        id: 'file-fw',
        filename: 'cat9k.bin',
        folder_path: 'firmware/iosxe',
      }),
      createStoredFile({ id: 'file-notes', filename: 'notes.txt' }),
    ];
    await setupApiMocks(page, { flows: [flow], storedFiles });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-file-ref');

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /File Ref Flow/);

    // The optional field shows its default until a file is picked.
    await expect(page.getByText('Default: Internal object storage: readme.txt')).toBeVisible();

    // Each Browse button is named after its field.
    const browseFirmware = page.getByRole('button', {
      name: 'Browse File Repositories for Firmware',
    });
    const browseExtras = page.getByRole('button', {
      name: 'Browse File Repositories for Extras',
    });
    await expect(browseFirmware).toHaveText('Browse File Repositories...');
    await expect(browseExtras).toBeVisible();

    // A file outside the field's folder is refused, not stored.
    await browseFirmware.click();
    const dialog = page.getByRole('dialog', {
      name: 'Browse File Repositories',
    });
    // The browser opens in the field's folder; notes.txt is at the root.
    await dialog.getByRole('button', { name: 'Root' }).click();
    await dialog.getByRole('checkbox', { name: 'Select notes.txt' }).click();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();
    await expect(
      page.getByText('Internal object storage: notes.txt is not in the firmware folder.'),
    ).toBeVisible();

    await browseFirmware.click();
    await dialog.getByRole('cell', { name: 'iosxe' }).click();
    await dialog.getByRole('checkbox', { name: 'Select cat9k.bin' }).click();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();
    await expect(page.getByText('Internal object storage: firmware/iosxe/cat9k.bin')).toBeVisible();

    await browseExtras.click();
    await dialog.getByRole('checkbox', { name: 'Select notes.txt' }).click();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();
    await expect(
      page.getByRole('button', { name: 'Remove Internal object storage: notes.txt' }),
    ).toBeVisible();

    await page.getByRole('button', { name: 'Start Run' }).click();
    await expect.poll(createRunRequest).not.toBeNull();
    const params = (createRunRequest() as { params: Record<string, unknown> }).params;
    expect(params.fw).toEqual({
      repository: 'Internal object storage',
      path: 'firmware/iosxe/cat9k.bin',
    });
    expect(params.extras).toEqual([{ repository: 'Internal object storage', path: 'notes.txt' }]);
  });

  test('a repository file field takes at most 100 files across browser sessions', async ({
    page,
  }) => {
    const compiled_contract = {
      sections: [
        {
          id: 'main',
          title: 'Inputs',
          description: null,
          rows: [{ field_ids: ['images'] }],
        },
      ],
      fields: {
        images: {
          type: 'files.repository_file',
          label: 'Images',
          description: null,
          required: false,
          multiple: true,
          default_value: null,
          config: { multiple: true },
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-file-limit',
      name: 'File Limit Flow',
      definition_json: createFlowDefinitionJson(),
    });
    const storedFiles = [
      createStoredFile({ id: 'file-a', filename: 'a.bin' }),
      createStoredFile({ id: 'file-b', filename: 'b.bin' }),
    ];
    await setupApiMocks(page, { flows: [flow], storedFiles });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-file-limit');
    // A rerun brings 99 files picked before.
    const earlier = Array.from({ length: 99 }, (_, index) => ({
      repository: 'Internal object storage',
      path: `old/${index}.bin`,
    }));
    const searchParams = new URLSearchParams({
      rerun: 'true',
      flowId: flow.id,
      version: '1',
      params: JSON.stringify({ images: earlier }),
    });
    await openNewRunPage(page, `?${searchParams.toString()}`);

    const browse = page.getByRole('button', {
      name: 'Browse File Repositories for Images',
    });
    const dialog = page.getByRole('dialog', {
      name: 'Browse File Repositories',
    });
    const removeButtons = page.getByRole('button', {
      name: /^Remove Internal object storage: /,
    });
    await expect(removeButtons).toHaveCount(99);

    // The 100th file is added.
    await browse.click();
    await dialog.getByRole('checkbox', { name: 'Select a.bin' }).click();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();
    await expect(removeButtons).toHaveCount(100);

    // A 101st is not, and the form says why; the list stays as it was.
    await browse.click();
    await dialog.getByRole('checkbox', { name: 'Select b.bin' }).click();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();
    await expect(
      page.getByText('At most 100 files may be picked; not added: Internal object storage: b.bin.'),
    ).toBeVisible();
    await expect(removeButtons).toHaveCount(100);

    await page.getByRole('button', { name: 'Start Run' }).click();
    await expect.poll(createRunRequest).not.toBeNull();
    const params = (createRunRequest() as { params: Record<string, unknown> }).params;
    expect(params.images).toEqual([
      ...earlier,
      { repository: 'Internal object storage', path: 'a.bin' },
    ]);
  });

  test('a repository file default stored as JSON text shows as the default', async ({ page }) => {
    const compiled_contract = {
      sections: [
        {
          id: 'main',
          title: 'Inputs',
          description: null,
          rows: [{ field_ids: ['fw', 'extras'] }],
        },
      ],
      fields: {
        fw: {
          type: 'files.repository_file',
          label: 'Firmware',
          description: null,
          required: false,
          multiple: false,
          default_value: '{"repository":"Firmware","path":"a.bin"}',
          config: { multiple: false },
          routes_to: 'inputs',
        },
        extras: {
          type: 'files.repository_file',
          label: 'Extras',
          description: null,
          required: false,
          multiple: true,
          default_value:
            '[{"repository":"Firmware","path":"b.bin"},{"repository":"Firmware","path":"c.bin"}]',
          config: { multiple: true },
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-file-json-default',
      name: 'File Json Default Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /File Json Default Flow/);
    await expect(page.getByText('Default: Firmware: a.bin', { exact: true })).toBeVisible();
    await expect(
      page.getByText('Default: Firmware: b.bin, Firmware: c.bin', {
        exact: true,
      }),
    ).toBeVisible();
  });

  test('a rerun shows its stored maintenance window in its zone and leaves an empty optional one out', async ({
    page,
  }) => {
    const windowField = (label: string, required: boolean) => ({
      type: 'core.time_window',
      label,
      description: null,
      required,
      multiple: false,
      default_value: null,
      config: {},
      routes_to: 'inputs',
    });
    const compiled_contract = {
      sections: [
        { id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['mw', 'spare'] }] },
      ],
      fields: {
        mw: windowField('Maintenance window', true),
        spare: windowField('Spare window', false),
      },
    };
    const flow = createFlow({
      id: 'flow-rerun-window',
      name: 'Window Rerun Flow',
      definition_json: createFlowDefinitionJson(),
    });
    // What the API stored for the run being re-run: UTC instants and the zone.
    const searchParams = new URLSearchParams({
      rerun: 'true',
      flowId: flow.id,
      version: '1',
      params: JSON.stringify({
        mw: {
          start: '2099-11-15T01:00:00Z',
          end: '2099-11-15T03:00:00Z',
          timezone: 'Europe/Prague',
        },
      }),
    });

    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-rerun-window');

    await openNewRunPage(page, `?${searchParams.toString()}`);

    // Shown in the window's own zone (Prague is UTC+1 in November), 2 h long.
    await expect(page.locator('#field-mw-start')).toHaveValue('2099-11-15T02:00');
    await expect(page.getByText('(2 h), Europe/Prague')).toBeVisible();

    await page
      .getByRole('group', { name: 'Window length' })
      .first()
      .getByRole('button', { name: '4 h' })
      .click();
    // Only a zone picked in the optional window: still no window to send.
    await page.getByRole('combobox', { name: 'Time zone' }).nth(1).click();
    await page.getByPlaceholder('Search time zones...').fill('Tokyo');
    await page.getByRole('option', { name: 'Asia/Tokyo' }).click();
    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect.poll(createRunRequest).not.toBeNull();
    const params = (createRunRequest() as { params: Record<string, unknown> }).params;
    // Instants, so the server stores exactly what the form showed: the start
    // as it was stored, the end four real hours later.
    expect(params.mw).toEqual({
      start: '2099-11-15T01:00:00Z',
      end: '2099-11-15T05:00:00Z',
      timezone: 'Europe/Prague',
    });
    // The optional window has no start, so it is not sent.
    expect(params).not.toHaveProperty('spare');
  });

  test('a rerun link without a version keeps its prefilled values through the first version pick', async ({
    page,
  }) => {
    const device = createDevice({
      id: 'device-rerun-noversion',
      name: 'edge-router',
      hostname: 'edge-router.example.com',
      mgmt_host: '192.0.2.50',
    });
    const { compiled_contract: deviceContract } = createDeviceFieldInterface({
      fieldId: 'device',
      role: 'default',
      label: 'Target device',
      multiple: false,
    });
    const textContract = textFieldContract('hostname', 'Hostname');
    const compiled_contract = {
      sections: [...textContract.sections, ...(deviceContract.sections as unknown[])],
      fields: { ...textContract.fields, ...(deviceContract.fields as Record<string, unknown>) },
    };
    const flow = createFlow({
      id: 'flow-rerun-noversion',
      name: 'Versionless Rerun Flow',
      definition_json: createFlowDefinitionJson(),
    });
    // A run recorded without a flow_definition_version reruns through a link
    // that carries no version either; the page then waits for the user's pick.
    const searchParams = new URLSearchParams({
      rerun: 'true',
      flowId: flow.id,
      params: JSON.stringify({ hostname: 'core-1.example.net' }),
      relatedTargets: JSON.stringify({ default: [device.id] }),
    });

    await setupApiMocks(page, { devices: [device], flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-rerun-noversion');

    await openNewRunPage(page, `?${searchParams.toString()}`);
    const runName = await headerRunName(page);

    const versionSelect = page.getByRole('combobox', { name: 'Version' });
    await expect(versionSelect).toContainText('Select version');
    await expect(page.getByText('Select a version', { exact: true })).toBeVisible();

    await versionSelect.click();
    await page.getByRole('option', { name: /^v1\b/ }).click();

    // The first pick is not a switch away from an earlier version, so the
    // form comes up with what the link brought: the param and the device.
    await expect(formTextbox(page, 'Hostname')).toHaveValue('core-1.example.net');
    await expect(page.getByRole('button', { name: 'edge-router', exact: true })).toBeVisible();
    await expect(page.getByTestId('run-flow-info-summary')).toHaveText(
      'Versionless Rerun Flow · v1 (latest)',
    );

    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(page).toHaveURL(/\/runs\/run-rerun-noversion$/);
    expect(createRunRequest()).toMatchObject({
      flow_id: flow.id,
      version: 1,
      name: runName,
      params: { hostname: 'core-1.example.net', device: device.id },
    });
  });

  test('a rerun sends only the inputs the flow still declares', async ({ page }) => {
    const compiled_contract = textFieldContract('hostname', 'Hostname');
    const flow = createFlow({
      id: 'flow-rerun-retired',
      name: 'Retired Input Flow',
      definition_json: createFlowDefinitionJson(),
    });
    // The earlier run had an input that this version no longer declares; the
    // API refuses one, so the form must not send it.
    const searchParams = new URLSearchParams({
      rerun: 'true',
      flowId: flow.id,
      version: '1',
      params: JSON.stringify({ hostname: 'core-1.example.net', retired: 'old value' }),
    });

    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-rerun-retired');

    await openNewRunPage(page, `?${searchParams.toString()}`);
    await expect(formTextbox(page, 'Hostname')).toHaveValue('core-1.example.net');

    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(page).toHaveURL(/\/runs\/run-rerun-retired$/);
    expect(createRunRequest()?.params).toEqual({ hostname: 'core-1.example.net' });
  });

  test('a template default nobody changed is left for the API to apply', async ({ page }) => {
    const text = textFieldContract('hostname', 'Hostname');
    const compiled_contract = {
      sections: [
        { id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['hostname'] }] },
        { id: 'where', title: 'Where', description: null, rows: [{ field_ids: ['region'] }] },
      ],
      fields: {
        ...text.fields,
        region: {
          type: 'core.enum',
          label: 'Region',
          description: null,
          required: false,
          multiple: false,
          default_value: '{{ vars.REGION }}',
          config: {},
          option_source: {
            kind: 'core.static',
            static_options: [
              { value: 'emea', label: 'EMEA' },
              { value: 'amer', label: 'AMER' },
            ],
            filters: null,
            config: null,
          },
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-template-default',
      name: 'Template Default Flow',
      definition_json: createFlowDefinitionJson(),
    });

    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-template-default');

    await openNewRunPage(page, `?flowId=${flow.id}&version=1`);
    await formTextbox(page, 'Hostname').fill('core-1.example.net');
    await page.getByRole('button', { name: 'Start Run' }).click();

    // Sent as the caller's own value, the default would need the right to
    // edit the flow; left out, the API fills it in from the flow itself.
    await expect(page).toHaveURL(/\/runs\/run-template-default$/);
    expect(createRunRequest()?.params).toEqual({ hostname: 'core-1.example.net' });
  });

  test('a device query shows as the field summary until devices are picked', async ({ page }) => {
    const { form, compiled_contract } = createDeviceFieldInterface({
      fieldId: 'fleet',
      role: 'fleet',
      label: 'Fleet',
      multiple: true,
    });
    const field = (compiled_contract.fields as Record<string, Record<string, unknown>>).fleet;
    field.required = false;
    field.config = { role: 'fleet', allow_query: true };
    // Long enough that one line cannot hold it.
    const sites = Array.from({ length: 12 }, (_, i) => `campus-building-${i + 1}`);
    field.default_value = { query: { 'tag.role': 'edge', 'tag.site': sites } };
    const device = createDevice({ id: 'device-edge-1', name: 'edge-1' });
    const flow = createFlow({
      id: 'flow-query-default',
      name: 'Query Default Flow',
      definition_json: createFlowDefinitionJson({ form }),
    });

    await setupApiMocks(page, { flows: [flow], devices: [device] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, (route) =>
      route.fulfill({ status: 200, json: { graph: form, compiled_contract } }),
    );
    const createRunRequest = await captureRunCreate(page, 'run-query-default');

    await openNewRunPage(page, `?flowId=${flow.id}&version=1`);
    const summary = page.getByRole('button', {
      name: `Default: devices matching tag.role = edge, tag.site = ${sites.join(' or ')}`,
      exact: true,
    });
    await expect(summary).toBeVisible();
    await expect(page.getByTestId('device-query-fleet')).toHaveText(
      'Matched when the run starts. Pick devices to target those instead.',
    );
    // Wrapped, not cut off: the full query stays readable inside the button.
    const overflow = await summary.evaluate((button) => {
      const text = button.querySelector('span')!;
      return [
        text.scrollWidth - text.clientWidth,
        button.scrollWidth - button.clientWidth,
        button.scrollHeight - button.clientHeight,
      ];
    });
    expect(Math.max(...overflow)).toBeLessThanOrEqual(0);

    await summary.click();
    const dialog = page.getByRole('dialog', { name: /Select devices for fleet/ });
    await dialog.getByRole('button', { name: 'Select all matching' }).click();
    await dialog.getByRole('button', { name: 'Done' }).click();
    await expect(page.getByRole('button', { name: '1 selected' })).toBeVisible();
    await expect(page.getByTestId('device-query-fleet')).toHaveCount(0);

    // Cleared is not unset: [] is sent, and the API applies no default to it.
    await page.getByRole('button', { name: 'Remove edge-1' }).click();
    await expect(page.getByRole('button', { name: 'No devices selected' })).toBeVisible();
    await expect(page.getByTestId('device-query-fleet')).toHaveCount(0);
    await page.getByRole('button', { name: 'Start Run' }).click();
    await expect(page).toHaveURL(/\/runs\/run-query-default$/);
    expect(createRunRequest()?.params).toEqual({ fleet: [] });

    // A query that is the field's own value, as on a rerun, is no default.
    const search = new URLSearchParams({
      rerun: 'true',
      flowId: flow.id,
      version: '1',
      params: JSON.stringify({ fleet: { query: { platform: 'ios-xe' } } }),
    });
    await openNewRunPage(page, `?${search.toString()}`);
    await expect(
      page.getByRole('button', { name: 'Devices matching platform = ios-xe', exact: true }),
    ).toBeVisible();
  });

  test('a rerun link whose JSON is not a map does not take the page down', async ({ page }) => {
    const { form, compiled_contract } = createDeviceFieldInterface({
      fieldId: 'device',
      role: 'default',
      label: 'Target device',
      multiple: false,
    });
    const flow = createFlow({
      id: 'flow-bad-rerun',
      name: 'Bad Rerun Flow',
      definition_json: createFlowDefinitionJson({ form }),
    });

    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, (route) =>
      route.fulfill({ status: 200, json: { graph: form, compiled_contract } }),
    );

    // A query string is whatever the URL says, not what the app last wrote
    // there. `null` where a map belongs used to be stored as-is, and the
    // device field's hydration then indexed it by role and threw.
    const search = new URLSearchParams({
      rerun: 'true',
      flowId: flow.id,
      version: '1',
      params: 'null',
      relatedTargets: 'null',
    });

    await openNewRunPage(page, `?${search.toString()}`);

    await expect(page.getByTestId('run-flow-info-summary')).toHaveText(
      'Bad Rerun Flow · v1 (latest)',
    );
    await expect(page.getByRole('button', { name: 'No devices selected' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Start Run' })).toBeVisible();
  });

  test('a name typed in the header but never confirmed is still the name the run gets', async ({
    page,
  }) => {
    const plainFlow = createFlow({
      id: 'flow-unconfirmed-name',
      name: 'Unconfirmed Name Flow',
      definition_json: createFlowDefinitionJson(),
    });

    await setupApiMocks(page, { flows: [plainFlow] });
    const createRunRequest = await captureRunCreate(page, 'run-unconfirmed-name');

    await openNewRunPage(page);
    await pickFlowAndVersion(page, /Unconfirmed Name Flow/);
    await expect(page.getByRole('button', { name: 'Start Run' })).toBeEnabled();

    // Open the editor and type, then neither press Enter nor click the check.
    // The header shows "nightly-upgrade", so that is the name the run gets.
    await page.getByRole('button', { name: 'Edit run name' }).click();
    const nameInput = page.getByRole('textbox', { name: 'Run name' });
    await nameInput.fill('nightly-upgrade');
    await expect(nameInput).toHaveValue('nightly-upgrade');

    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(page).toHaveURL(/\/runs\/run-unconfirmed-name$/);
    expect(createRunRequest()).toMatchObject({
      flow_id: plainFlow.id,
      version: 1,
      name: 'nightly-upgrade',
    });
  });

  test('re-picking the selected flow keeps the version and the entered values', async ({
    page,
  }) => {
    const compiled_contract = textFieldContract('hostname', 'Hostname');
    const formFlow = createFlow({
      id: 'flow-repick',
      name: 'Repick Flow',
      definition_json: createFlowDefinitionJson(),
    });

    await setupApiMocks(page, { flows: [formFlow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    const createRunRequest = await captureRunCreate(page, 'run-repick');

    await openNewRunPage(page);
    const runName = await headerRunName(page);
    await pickFlowAndVersion(page, /Repick Flow/);
    await expect(page.getByTestId('run-flow-info-summary')).toHaveText('Repick Flow · v1 (latest)');
    await formTextbox(page, 'Hostname').fill('core-1.example.net');

    // Reopen the basics and click the flow that is already selected, as one
    // does to confirm the choice or just to dismiss the list.
    await page.getByRole('button', { name: /Flow Information/ }).click();
    await page.getByRole('combobox', { name: 'Name' }).click();
    await page.getByRole('option', { name: /Repick Flow/ }).click();

    // Nothing changed, so nothing was reset: the version is still picked and
    // the form still holds what was typed.
    await expect(page.getByRole('combobox', { name: 'Version' })).toContainText('v1');
    await expect(page.getByText('Select a version', { exact: true })).toHaveCount(0);
    await expect(formTextbox(page, 'Hostname')).toHaveValue('core-1.example.net');

    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(page).toHaveURL(/\/runs\/run-repick$/);
    expect(createRunRequest()).toMatchObject({
      flow_id: formFlow.id,
      version: 1,
      name: runName,
      params: { hostname: 'core-1.example.net' },
    });
  });

  test('lists pinned flows first, each with its version and description', async ({ page }) => {
    const alpha = createFlow({
      id: 'flow-alpha',
      name: 'Alpha Flow',
      description: 'First by name',
      version: 3,
      committed_version: 3,
    });
    const draft = createFlow({
      id: 'flow-draft',
      name: 'Draft Flow',
      description: '',
      committed_version: null,
    });
    const pinned = createFlow({
      id: 'flow-zulu',
      name: 'Zulu Flow',
      description: 'The nightly entry point',
      pinned: true,
    });

    await setupApiMocks(page, { flows: [alpha, draft, pinned] });

    await openNewRunPage(page);
    await page.getByRole('combobox', { name: 'Name' }).click();

    // Pinned first, then by name. Every row names its committed version (or
    // "draft") after the name and reads its description as a second line,
    // with the pin spelled out there rather than shown as a glyph.
    await expect(page.getByRole('option')).toHaveText([
      /^Zulu Flow · v1\s*Pinned · The nightly entry point$/,
      /^Alpha Flow · v3\s*First by name$/,
      /^Draft Flow · draft\s*No description$/,
    ]);
  });

  test('shows run status badges', async ({ page }) => {
    await openRunsPage(page);

    // Should show status badges - use first() for multiple matches
    await expect(page.getByText('SUCCESS').first()).toBeVisible();
    await expect(page.getByText('RUNNING').first()).toBeVisible();
    await expect(page.getByText('FAILED').first()).toBeVisible();
  });

  test('can click on run row', async ({ page }) => {
    await openRunsPage(page);

    // Runs table should have clickable rows
    const runRow = page.locator('tr').filter({ hasText: 'upgrade-router-2026-01-17-001' });
    await expect(runRow).toBeVisible();
    await runRow.click();

    // Should navigate to detail page
    await expect(page).toHaveURL(/.*runs\/run-1/);
  });

  test('shows schedule name and triggering user for manual schedule runs', async ({ page }) => {
    const manualScheduleRun = createRunListItem({
      id: 'run-manual-schedule',
      name: 'manual-schedule-run',
      flow_name: 'Nightly Flow',
      schedule_id: 'schedule-nightly',
      schedule_name: 'Nightly backup',
      created_by: 'alice',
      display_targets_json: {},
    });

    await setupApiMocks(page, { runs: [manualScheduleRun] });
    await openRunsPage(page);

    const runRow = page.locator('tr').filter({ hasText: 'manual-schedule-run' });
    await expect(runRow.getByRole('link', { name: 'Nightly backup' })).toBeVisible();
    await expect(runRow.getByText('by alice')).toBeVisible();
  });
});

/**
 * Top-level runs with runs started below them by a parent flow's `flow.run`
 * step, as the mocks derive the grouped list and the tree from parent links:
 *
 *   renew-run (FAILED)
 *   ├── issue-run (SUCCESS)        step "Issue certificate"
 *   │   └── record-run (SUCCESS)   step "Record issuance"
 *   └── deploy-run (FAILED)        step "Deploy", finished last
 *       └── verify-run (FAILED)    step "Verify served fingerprint", finished first
 *   approve-run (WAITING_APPROVAL)
 *   └── gate-run (SUCCESS)         step "Mark operation running"
 *   lonely-run (SUCCESS)
 */
function nestedRuns() {
  const at = (seconds: number) =>
    new Date(Date.UTC(2026, 9, 18, 9, 0, 0) + seconds * 1000).toISOString();
  const run = (id: string, start: number, overrides: Partial<RunListItem> = {}) =>
    createRunListItem({
      id,
      name: `${id}-run`,
      flow_name: `flows/${id}`,
      flow_definition_version: 2,
      display_targets_json: {},
      created_at: at(start),
      started_at: at(start),
      finished_at: at(start + 30),
      duration: 30,
      ...overrides,
    });
  return {
    runs: [
      run('renew', 0, { status: 'FAILED', finished_at: at(200), duration: 200 }),
      run('approve', 300, { status: 'WAITING_APPROVAL', finished_at: null, duration: null }),
      run('lonely', 400),
      run('issue', 60, { parent_run_id: 'renew' }),
      run('record', 70, { parent_run_id: 'issue' }),
      run('deploy', 100, { parent_run_id: 'renew', status: 'FAILED', finished_at: at(190) }),
      run('verify', 110, { parent_run_id: 'deploy', status: 'FAILED', finished_at: at(150) }),
      run('gate', 310, { parent_run_id: 'approve' }),
    ],
    runSteps: {
      issue: { parentStep: 'Issue certificate' },
      record: { parentStep: 'Record issuance' },
      deploy: { parentStep: 'Deploy', failedStep: 'Run the deploy flow' },
      verify: { parentStep: 'Verify served fingerprint', failedStep: 'Compare fingerprints' },
      gate: { parentStep: 'Mark operation running' },
    },
  };
}

/**
 * Names of the table's body rows, top to bottom (child rows included). The
 * list mock keeps the fixture's order; it does not sort.
 */
async function rowNames(page: Page): Promise<string[]> {
  const texts = await page.locator('tbody tr').allInnerTexts();
  return texts
    .map((text) => text.match(/\b([a-z]+-run)\b/)?.[1])
    .filter((name): name is string => name !== undefined);
}

test.describe('Runs grouped by top-level run', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page, nestedRuns());
  });

  test('lists top-level runs only, each saying what ran inside it', async ({ page }) => {
    const listRequests: URL[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      if (url.pathname.endsWith('/api/runs') && url.searchParams.has('sort_by')) {
        listRequests.push(url);
      }
    });
    await openRunsPage(page);

    await expect(
      page.getByRole('group', { name: 'Child runs' }).getByRole('button', { name: 'Grouped' }),
    ).toHaveAttribute('aria-pressed', 'true');
    await expect.poll(() => rowNames(page)).toEqual(['renew-run', 'approve-run', 'lonely-run']);
    // Pages and the tab count are top-level runs too.
    await expect(page.getByRole('tab', { name: /Active/ })).toContainText('3');
    await expect(page.getByText('Showing 1 to 3 of 3 results')).toBeVisible();
    const request = listRequests.find((url) => url.searchParams.get('deleted_only') !== 'true');
    expect(request?.searchParams.get('top_level')).toBe('true');
    expect(request?.searchParams.get('include_descendants')).toBe('true');

    const renew = page.locator('tr').filter({ hasText: 'renew-run' });
    await expect(renew.getByText('4 child runs · 2 failed')).toBeVisible();
    // Where it failed, without opening the group: the run that failed first,
    // two levels down, and the step it failed in.
    await expect(renew.getByText('Failed in flows/verify › Compare fingerprints')).toBeVisible();

    const approve = page.locator('tr').filter({ hasText: 'approve-run' });
    await expect(approve.getByText('1 child run · all succeeded')).toBeVisible();
    await expect(approve.getByText('Waiting for approval')).toBeVisible();

    const lonely = page.locator('tr').filter({ hasText: 'lonely-run' });
    await expect(lonely.getByText('No child runs')).toBeVisible();
    await expect(lonely.getByRole('button', { name: /runs inside/ })).toHaveCount(0);
  });

  test('a run opens into its tree, fetched only then', async ({ page }) => {
    const treeRequests: string[] = [];
    page.on('request', (request) => {
      const { pathname } = new URL(request.url());
      if (pathname.endsWith('/tree')) treeRequests.push(pathname);
    });
    await openRunsPage(page);
    await expect(page.getByText('renew-run')).toBeVisible();
    expect(treeRequests).toEqual([]);

    const toggle = page.getByRole('button', { name: 'Expand the runs inside renew-run' });
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await toggle.click();
    await expect(
      page.getByRole('button', { name: 'Collapse the runs inside renew-run' }),
    ).toHaveAttribute('aria-expanded', 'true');
    // The toggle flips at once; the fetch follows when the group mounts.
    await expect.poll(() => treeRequests).toEqual(['/api/runs/renew/tree']);

    // Each child follows its parent, siblings oldest first.
    await expect
      .poll(() => rowNames(page))
      .toEqual([
        'renew-run',
        'issue-run',
        'record-run',
        'deploy-run',
        'verify-run',
        'approve-run',
        'lonely-run',
      ]);
    const verify = page.locator('tr').filter({ hasText: 'verify-run' });
    await expect(verify.getByText('Verify served fingerprint')).toBeVisible();
    await expect(verify.getByText('FAILED')).toBeVisible();
    // Started 1:50 after the top-level run did.
    await expect(verify.getByText('+1:50')).toBeVisible();
    const deploy = page.locator('tr').filter({ hasText: 'deploy-run' });
    await expect(deploy.getByText('1 child run', { exact: true })).toBeVisible();

    // A nested run folds on its own; its siblings stay.
    await page.getByRole('button', { name: 'Collapse the runs inside deploy-run' }).click();
    await expect.poll(() => rowNames(page)).not.toContain('verify-run');
    expect(await rowNames(page)).toContain('record-run');
    await page.getByRole('button', { name: 'Expand the runs inside deploy-run' }).click();
    await expect.poll(() => rowNames(page)).toContain('verify-run');

    // A child row opens that run, like any row.
    await page.locator('tr').filter({ hasText: 'record-run' }).click();
    await expect(page).toHaveURL(/\/runs\/record$/);
  });

  test('a run waiting for its window shows the window on hover', async ({ page }) => {
    const data = nestedRuns();
    const start = new Date(Date.now() + 26 * 3600_000).toISOString();
    const end = new Date(Date.now() + 28 * 3600_000).toISOString();
    data.runs.push(
      createRunListItem({
        id: 'window',
        name: 'window-run',
        flow_name: 'flows/window',
        status: 'WAITING_WINDOW',
        display_targets_json: {},
        created_at: new Date(Date.UTC(2026, 9, 18, 9, 10, 0)).toISOString(),
        finished_at: null,
        duration: null,
        maintenance_window: {
          start,
          end,
          timezone: 'UTC',
          message: 'Change CHG-1234',
          start_now: false,
        },
      }),
    );
    await setupApiMocks(page, data);
    await openRunsPage(page);

    const row = page.locator('tr').filter({ hasText: 'window-run' });
    const note = row.getByText('Waiting for maintenance window');
    await expect(note).toBeVisible();
    await note.hover();

    const details = page.getByRole('tooltip');
    await expect(details).toContainText('Start:');
    await expect(details).toContainText('End:');
    await expect(details).toContainText(/Opens in 1 d/);
    await expect(details).toContainText('Change CHG-1234');
  });

  test("the flat list shows the window when hovering over a waiting run's status", async ({
    page,
  }) => {
    const data = nestedRuns();
    const start = new Date(Date.now() + 26 * 3600_000).toISOString();
    const end = new Date(Date.now() + 28 * 3600_000).toISOString();
    data.runs.push(
      createRunListItem({
        id: 'window',
        name: 'window-run',
        flow_name: 'flows/window',
        status: 'WAITING_WINDOW',
        display_targets_json: {},
        created_at: new Date(Date.UTC(2026, 9, 18, 9, 10, 0)).toISOString(),
        finished_at: null,
        duration: null,
        maintenance_window: {
          start,
          end,
          timezone: 'UTC',
          message: 'Change CHG-1234',
          start_now: false,
        },
      }),
    );
    await setupApiMocks(page, data);
    await openRunsPage(page);
    await page
      .getByRole('group', { name: 'Child runs' })
      .getByRole('button', { name: 'Flat' })
      .click();

    const row = page.locator('tr').filter({ hasText: 'window-run' });
    // The flat list has no "Runs inside" cell: the status badge carries it.
    await expect(row.getByText('Waiting for maintenance window')).toHaveCount(0);
    await row.getByLabel('WAITING_WINDOW: show the maintenance window').hover();

    const details = page.getByRole('tooltip');
    await expect(details).toContainText('Start:');
    await expect(details).toContainText('End:');
    await expect(details).toContainText(/Opens in 1 d/);
    await expect(details).toContainText('Change CHG-1234');
  });

  test('expand all and collapse all', async ({ page }) => {
    await openRunsPage(page);
    await page.getByRole('button', { name: 'Expand all' }).click();

    await expect(
      page.getByRole('button', { name: 'Collapse the runs inside renew-run' }),
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Collapse the runs inside approve-run' }),
    ).toBeVisible();
    await expect.poll(() => rowNames(page)).toContain('gate-run');
    await expect.poll(() => rowNames(page)).toContain('verify-run');

    await page.getByRole('button', { name: 'Collapse all' }).click();
    await expect.poll(() => rowNames(page)).toEqual(['renew-run', 'approve-run', 'lonely-run']);
  });

  test('flat lists every run on its own row, and the choice sticks', async ({ page }) => {
    await openRunsPage(page);
    const childRuns = page.getByRole('group', { name: 'Child runs' });
    await childRuns.getByRole('button', { name: 'Flat' }).click();

    await expect(page).toHaveURL(/\/runs\?children=flat$/);
    await expect(childRuns.getByRole('button', { name: 'Flat' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await expect.poll(async () => (await rowNames(page)).length).toBe(8);
    await expect(page.getByRole('columnheader', { name: 'Runs inside' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Expand all' })).toHaveCount(0);
    await expect(page.getByRole('tab', { name: /Active/ })).toContainText('8');

    // This browser remembers it: a bare /runs opens flat, and stays bare.
    await page.goto('/runs');
    await expect.poll(async () => (await rowNames(page)).length).toBe(8);
    await expect(page).toHaveURL(/\/runs$/);

    await page
      .getByRole('group', { name: 'Child runs' })
      .getByRole('button', { name: 'Grouped' })
      .click();
    await expect(page).toHaveURL(/\/runs$/);
    await expect.poll(() => rowNames(page)).toEqual(['renew-run', 'approve-run', 'lonely-run']);
  });

  test('the subflow filter belongs to the flat list', async ({ page }) => {
    // A link asking for subflow runs opens flat rather than empty.
    await page.goto('/runs?trigger=subflow');
    const childRuns = page.getByRole('group', { name: 'Child runs' });
    await expect(childRuns.getByRole('button', { name: 'Flat' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await expect
      .poll(async () => (await rowNames(page)).sort())
      .toEqual(['deploy-run', 'gate-run', 'issue-run', 'record-run', 'verify-run']);

    // Grouping drops the filter, and grouped mode never offers it.
    await childRuns.getByRole('button', { name: 'Grouped' }).click();
    await expect(page).toHaveURL(/\/runs$/);
    await expect.poll(() => rowNames(page)).toEqual(['renew-run', 'approve-run', 'lonely-run']);
    await page.getByRole('combobox', { name: 'Filter Triggered By' }).click();
    await expect(page.getByRole('option', { name: 'Manual' })).toBeVisible();
    await expect(page.getByRole('option', { name: 'Subflow' })).toHaveCount(0);
  });

  test('the deleted tab stays a flat list', async ({ page }) => {
    const { runs, runSteps } = nestedRuns();
    await setupApiMocks(page, {
      runs: [
        ...runs,
        createRunListItem({
          id: 'gone',
          name: 'gone-run',
          parent_run_id: 'renew',
          deleted_at: '2026-10-18T10:00:00Z',
        }),
      ],
      runSteps,
    });
    await openRunsPage(page);
    await page.getByRole('tab', { name: /Deleted/ }).click();

    await expect(page.getByText('gone-run')).toBeVisible();
    await expect(page.getByRole('group', { name: 'Child runs' })).toHaveCount(0);
  });
});

test.describe('Run Detail Page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('displays run name and status', async ({ page }) => {
    await openRunDetailPage(page, 'run-1');

    await expect(page.getByText('upgrade-router-2026-01-17-001')).toBeVisible();
    await expect(page.getByText('SUCCESS').first()).toBeVisible();
  });

  test('shows back link to runs list', async ({ page }) => {
    await openRunDetailPage(page, 'run-1');

    const backLink = page.getByRole('link', { name: 'Back to Runs' });
    await expect(backLink).toBeVisible();

    await backLink.click();
    await expect(page).toHaveURL(/.*runs$/);
  });

  test('a run that cannot be loaded links back to the runs list', async ({ page }) => {
    await page.goto('/runs/no-such-run');

    const backLink = page.getByRole('link', { name: 'Back to Runs' });
    await expect(backLink).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('link', { name: 'Back to Flows' })).toHaveCount(0);

    await backLink.click();
    await expect(page).toHaveURL(/.*runs$/);
  });

  test('never links out to the Temporal console', async ({ page }) => {
    // The console authenticates nobody and is scoped to no organization, so the
    // app does not navigate to it - see docs/operations/temporal-admin-access.md.
    // The payload here deliberately carries the LEGACY debug_links field, so a
    // pass means the button is gone from the component rather than merely absent
    // from the shared mock.
    const legacyRun = createRunListItem({
      id: 'legacy-debug-links-run',
      name: 'legacy-debug-links-run',
      status: 'SUCCESS',
    });

    await setupApiMocks(page, { runs: [legacyRun] });
    await page.route(`**/api/runs/${legacyRun.id}`, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        json: {
          run: legacyRun,
          step_runs: [],
          events: [],
          artifacts: [],
          approvals: [],
          debug_links: {
            temporal: {
              workflow_url: 'http://localhost:8080/namespaces/default/workflows/test-workflow',
              workflow_id: 'test-workflow',
              run_id: 'temporal-run-1',
              namespace: 'default',
            },
          },
          events_truncated: false,
          latest_event_seq: null,
        },
      });
    });

    await openRunDetailPage(page, legacyRun.id);

    // exact: true - the platform-admin identifiers toggle also carries "Temporal"
    // in its name, and a substring match would pass on that instead.
    await expect(page.getByRole('button', { name: 'Temporal', exact: true })).toHaveCount(0);
    // The property that actually matters: no console address reaches the page.
    await expect(page.locator('body')).not.toContainText('/namespaces/');
    await expect(page.locator('a[href*="/namespaces/"]')).toHaveCount(0);
  });

  test('shows the Temporal identifiers to a platform admin', async ({ page }) => {
    // The e2e stack runs with auth disabled, where MockAuthProvider reports
    // isPlatformAdmin: true. That makes the present case testable and the
    // absent case not - the backend is the coverage for the authorization
    // decision itself.
    await openRunDetailPage(page, 'run-1');

    await page.getByRole('button', { name: 'Show Temporal identifiers' }).click();
    await expect(page.getByText('Workflow ID:')).toBeVisible();
  });

  test('shows schedule name and triggering user for manual schedule runs', async ({ page }) => {
    const manualScheduleRun = createRunListItem({
      id: 'run-manual-schedule',
      name: 'manual-schedule-run',
      flow_name: 'Nightly Flow',
      schedule_id: 'schedule-nightly',
      schedule_name: 'Nightly backup',
      created_by: 'alice',
      display_targets_json: {},
    });

    await setupApiMocks(page, { runs: [manualScheduleRun] });
    await openRunDetailPage(page, manualScheduleRun.id);

    await expect(page.getByRole('link', { name: 'Nightly backup' })).toBeVisible();
    await expect(page.getByText('by alice')).toBeVisible();
  });

  test('shows multiline pause details and reports a failed resume request', async ({ page }) => {
    const pausedRun = {
      ...createRunListItem({
        id: 'paused-run',
        name: 'paused-run',
        status: 'PAUSED',
        started_at: '2026-01-17T10:00:00Z',
        finished_at: null,
      }),
      is_paused: true,
      paused_at: new Date(Date.now() - 90_000).toISOString(),
    };
    const pauseMessage = 'Verify the router LEDs.\nResume after the status is green.';

    await setupApiMocks(page, { runs: [pausedRun] });
    await page.route('**/api/auth/bff/ticket', async (route) => {
      await route.fulfill({
        status: 200,
        json: { ticket: 'e2e-test-ticket', expires_at: '2026-12-31T00:00:00Z', ttl_seconds: 30 },
      });
    });
    await page.route('**/api/bff/runs/paused-run/events/stream*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        headers: { 'Cache-Control': 'no-cache', Connection: 'keep-alive' },
        body: 'event: connected\ndata: {"run_id":"paused-run"}\n\n',
      });
    });
    await page.route('**/api/runs/paused-run', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        json: {
          run: pausedRun,
          step_runs: [
            {
              id: 'pause-step-run',
              run_id: pausedRun.id,
              step_id: 'pause-1',
              name: 'Hold for verification',
              tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
              handler: 'control.pause',
              sequence: 1,
              status: 'RUNNING',
              started_at: pausedRun.paused_at,
              finished_at: null,
              attempt: 1,
              max_attempts: 1,
              error: null,
              result_json: null,
            },
          ],
          events: [
            {
              id: 'pause-event',
              run_id: pausedRun.id,
              step_run_id: 'pause-step-run',
              step_id: 'pause-1',
              ts: pausedRun.paused_at,
              seq: 1,
              phase: 'IMPLEMENTATION',
              kind: 'log',
              message: 'Run paused',
              attrs: {
                milestone: 'pause_wait',
                message: pauseMessage,
                timeout_seconds: 3600,
              },
              target_role: null,
              device_id: null,
            },
          ],
          artifacts: [],
          approvals: [],
        },
      });
    });
    await page.route('**/api/runs/paused-run/resume', async (route) => {
      await route.fulfill({ status: 500, body: 'resume failed' });
    });

    await openRunDetailPage(page, pausedRun.id);

    await expect(page.getByText('Verify the router LEDs.')).toBeVisible();
    await expect(page.getByText('Resume after the status is green.')).toBeVisible();

    await page.getByRole('button', { name: 'Resume paused run' }).click();

    await expect(page.getByText(/Failed to resume run|API Error: 500/)).toBeVisible();
  });

  test('shows the maintenance window of a waiting run and starts it now', async ({ page }) => {
    const start = new Date(Date.now() + 26 * 3600_000).toISOString();
    const end = new Date(Date.now() + 28 * 3600_000).toISOString();
    const waitingRun = {
      ...createRunListItem({
        id: 'window-run',
        name: 'window-run',
        status: 'WAITING_WINDOW',
        started_at: '2026-01-17T10:00:00Z',
        finished_at: null,
      }),
      resolved_inputs_json: { mw: { start, end, timezone: 'UTC' } },
    };

    await setupApiMocks(page, { runs: [waitingRun] });
    await page.route('**/api/auth/bff/ticket', async (route) => {
      await route.fulfill({
        status: 200,
        json: { ticket: 'e2e-test-ticket', expires_at: '2026-12-31T00:00:00Z', ttl_seconds: 30 },
      });
    });
    await page.route('**/api/bff/runs/window-run/events/stream*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        headers: { 'Cache-Control': 'no-cache', Connection: 'keep-alive' },
        body: 'event: connected\ndata: {"run_id":"window-run"}\n\n',
      });
    });
    await page.route('**/api/runs/window-run', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          run: waitingRun,
          step_runs: [
            {
              id: 'wait-step-run',
              run_id: waitingRun.id,
              step_id: 'wait-1',
              name: 'Wait for window',
              tags: {},
              handler: 'control.wait_window',
              sequence: 1,
              status: 'RUNNING',
              started_at: '2026-01-17T10:00:00Z',
              finished_at: null,
              attempt: 1,
              max_attempts: 1,
              error: null,
              result_json: null,
            },
          ],
          events: [
            {
              id: 'window-event',
              run_id: waitingRun.id,
              step_run_id: 'wait-step-run',
              step_id: 'wait-1',
              ts: '2026-01-17T10:00:00Z',
              seq: 1,
              phase: null,
              kind: 'log',
              message: 'Waiting for maintenance window',
              attrs: {
                milestone: 'window_wait',
                window: { start, end, timezone: 'UTC' },
                message: 'Change CHG-1234',
                moved: false,
              },
              target_role: null,
              device_id: null,
            },
          ],
          artifacts: [],
          approvals: [],
          // The API reports the wait itself; the banner does not need the events.
          maintenance_windows: [
            {
              start,
              end,
              timezone: 'UTC',
              message: 'Change CHG-1234',
              input: 'mw',
              step_id: 'wait-1',
              start_now: false,
            },
          ],
        },
      });
    });
    let startNowBody: unknown = null;
    let startNowCalls = 0;
    await page.route('**/api/runs/window-run/window/start-now', async (route) => {
      startNowCalls += 1;
      startNowBody = route.request().postDataJSON();
      await route.fulfill({ status: 200, json: { status: 'starting', run_id: 'window-run' } });
    });

    await openRunDetailPage(page, waitingRun.id);

    await expect(page.getByText('Waiting for maintenance window')).toBeVisible();
    await expect(page.getByText('Change CHG-1234')).toBeVisible();
    await expect(page.getByText(/Opens in 1 d/)).toBeVisible();
    // A run waiting for its window cannot be paused, only cancelled.
    await expect(page.getByRole('button', { name: 'Pause' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Cancel' })).toBeVisible();

    // The window among the run's inputs reads as its times, not "[object Object]".
    await page.getByRole('button', { name: /Inputs/ }).click();
    await expect(page.getByText('[object Object]')).toHaveCount(0);
    await expect(page.getByText(/to .* \(UTC\)/).first()).toBeVisible();

    await page.getByRole('button', { name: 'Start now' }).click();
    await page.getByRole('dialog').getByRole('button', { name: 'Start now' }).click();

    await expect.poll(() => startNowCalls).toBe(1);
    // Names the input the banner is about.
    expect(startNowBody).toEqual({ input: 'mw' });
  });

  test('shows copy and download actions for JSON-backed artifacts', async ({ page }) => {
    await setupApiMocks(page);

    await page.route('**/api/runs/json-artifact-run', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          run: {
            id: 'json-artifact-run',
            name: 'json-artifact-run',
            flow_id: 'flow-1',
            flow_version: 1,
            flow_name: 'Pre-Change Checks',
            flow_definition_version: 1,
            workflow_id: 'workflow-json-artifact-run',
            temporal_run_id: null,
            status: 'SUCCESS',
            related_targets_json: {},
            display_targets_json: {},
            params_json: {},
            schedule_id: null,
            schedule_name: null,
            webhook_endpoint_id: null,
            webhook_endpoint_name: null,
            resolved_inputs_json: null,
            step_targets_resolved_json: null,
            created_at: '2026-01-17T10:00:00Z',
            started_at: '2026-01-17T10:01:00Z',
            finished_at: '2026-01-17T10:02:00Z',
            error_message: null,
            failed_at_step_id: null,
            is_paused: false,
            paused_at: null,
            created_by: 'e2e-user',
            updated_by: null,
            deleted_at: null,
            deleted_by: null,
          },
          step_runs: [],
          events: [],
          artifacts: [
            {
              id: 'artifact-json',
              run_id: 'json-artifact-run',
              step_run_id: null,
              step_id: null,
              phase: 'SUCCESS',
              kind: 'comparison_result',
              name: 'Comparison Result',
              content_text: null,
              content_json: {
                passed: false,
                diff: {
                  'config.txt': {
                    diff: {
                      differences: [
                        {
                          before_text: 'old config',
                          after_text: 'new config',
                        },
                      ],
                    },
                  },
                },
              },
              content_object_key: null,
              content_type: 'application/json',
              size_bytes: null,
              sha256: null,
              content_deleted_at: null,
              created_at: '2026-01-17T10:01:30Z',
              target_role: null,
              device_id: null,
            },
          ],
          approvals: [],
          events_truncated: false,
          latest_event_seq: null,
        }),
      });
    });

    await page.goto('/runs/json-artifact-run');
    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: 'Artifacts' }).click();

    await expect(page.getByText('Comparison Result')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Copy to clipboard' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Download' }).first()).toBeVisible();
  });

  test('labels comparison verdicts by whether the check passed', async ({ page }) => {
    await setupApiMocks(page);

    // `passed` is the step's pass flag: in `changed` mode a difference passes.
    const comparison = (id: string, name: string, contentJson: Record<string, unknown>) => ({
      id,
      run_id: 'comparison-verdict-run',
      step_run_id: null,
      step_id: null,
      phase: 'SUCCESS',
      kind: 'comparison_result',
      name,
      content_text: null,
      content_json: contentJson,
      content_object_key: null,
      content_type: 'application/json',
      size_bytes: null,
      sha256: null,
      content_deleted_at: null,
      created_at: '2026-01-17T10:01:30Z',
      target_role: null,
      device_id: null,
    });
    const changedDiff = {
      'r1: show running-config': {
        passed: true,
        diff: {
          differences: [{ before_text: 'old config', after_text: 'new config' }],
        },
      },
    };

    await page.route('**/api/runs/comparison-verdict-run', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          run: {
            id: 'comparison-verdict-run',
            name: 'comparison-verdict-run',
            flow_id: 'flow-1',
            flow_version: 1,
            flow_name: 'Announce service prefix',
            flow_definition_version: 1,
            workflow_id: 'workflow-comparison-verdict-run',
            temporal_run_id: null,
            status: 'SUCCESS',
            related_targets_json: {},
            display_targets_json: {},
            params_json: {},
            schedule_id: null,
            schedule_name: null,
            webhook_endpoint_id: null,
            webhook_endpoint_name: null,
            resolved_inputs_json: null,
            step_targets_resolved_json: null,
            created_at: '2026-01-17T10:00:00Z',
            started_at: '2026-01-17T10:01:00Z',
            finished_at: '2026-01-17T10:02:00Z',
            error_message: null,
            failed_at_step_id: null,
            is_paused: false,
            paused_at: null,
            created_by: 'e2e-user',
            updated_by: null,
            deleted_at: null,
            deleted_by: null,
          },
          step_runs: [],
          events: [],
          artifacts: [
            comparison('cmp-changed-pass', 'changed-passed', {
              comparison_type: 'changed',
              passed: true,
              artifacts_compared: ['r1: show running-config'],
              missing_in_postcheck: [],
              diff: changedDiff,
            }),
            comparison('cmp-changed-fail', 'changed-failed', {
              comparison_type: 'changed',
              passed: false,
              artifacts_compared: ['r1: show running-config'],
              missing_in_postcheck: [],
              diff: { 'r1: show running-config': { passed: false, diff: {} } },
            }),
            comparison('cmp-legacy', 'legacy-comparison', { passed: true }),
            // Two outputs: one changed, one did not. The unchanged one fails
            // the step and has no diff, so the item list is where it shows.
            comparison('cmp-changed-partly', 'changed-partly', {
              comparison_type: 'changed',
              passed: false,
              artifacts_compared: ['r1: show flash', 'r1: show version'],
              missing_in_postcheck: [],
              diff: {
                'r1: show flash': {
                  passed: true,
                  diff: { differences: [{ before_text: 'old flash', after_text: 'new flash' }] },
                },
                'r1: show version': { passed: false, diff: { differences: [] } },
              },
            }),
          ],
          approvals: [],
          events_truncated: false,
          latest_event_seq: null,
        }),
      });
    });

    await page.goto('/runs/comparison-verdict-run');
    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
    await page.getByRole('tab', { name: 'Artifacts' }).click();

    await page.getByText('changed-passed').click();
    await expect(page.getByText('✓ Passed — changed as expected')).toBeVisible();
    await page.getByText('changed-failed').click();
    await expect(page.getByText('✗ Failed — expected a change')).toBeVisible();
    await page.getByText('legacy-comparison').click();
    await expect(page.getByText('✓ Passed', { exact: true })).toBeVisible();
    await page.getByText('changed-partly').click();
    await expect(
      page.getByText('✗ Failed — expected a change: r1: show version', { exact: true }),
    ).toBeVisible();
    const items = page.getByRole('list', { name: 'Compared outputs' });
    await expect(items.getByRole('listitem')).toHaveText([
      '✓ r1: show flash — changed as expected',
      '✗ r1: show version — expected a change',
    ]);

    // The old labels read "Match" next to a diff full of changes.
    await expect(page.getByText(/✓ Match|✗ Mismatch/)).toHaveCount(0);
  });
});

test.describe('Runs deep links @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('a status deep link filters the list and stays shareable', async ({ page }) => {
    await page.goto('/runs?status=FAILED');

    await expect(page.getByRole('heading', { level: 1, name: 'Runs' })).toBeVisible();
    await expect(page.getByText('failed-run-2026-01-16-001')).toBeVisible();
    await expect(page.getByText('upgrade-router-2026-01-17-001')).toHaveCount(0);
    // The URL is the state, so it survives untouched for copying and sharing.
    await expect(page).toHaveURL(/\/runs\?status=FAILED$/);
  });

  test('a window deep link shows a clearable chip', async ({ page }) => {
    await page.goto('/runs?status=FAILED&since=24h');

    const chip = page.getByText('last 24 hours');
    await expect(chip).toBeVisible();

    await page.getByRole('button', { name: 'Clear the time window filter' }).click();
    await expect(chip).toHaveCount(0);
    // Clearing drops only the window; the status filter and its rows remain.
    await expect(page).toHaveURL(/\/runs\?status=FAILED$/);
    await expect(page.getByText('failed-run-2026-01-16-001')).toBeVisible();
  });

  test('a creator deep link filters to one actor and shows a clearable chip', async ({ page }) => {
    // The Home "my failures" tile links here; the list it opens must match
    // the number the tile showed, which is scoped to the caller and window.
    // Two failures by different actors, so the rows prove the filter reached
    // the API: asserting only the chip would still pass if the client
    // silently stopped sending created_by. Both finish an hour ago rather
    // than on the factory's fixed January date, so `since=7d` — a cutoff
    // measured from the real clock — keeps them instead of filtering the
    // list down to nothing and making the row assertions vacuous.
    const finishedAnHourAgo = new Date(Date.now() - 60 * 60 * 1000).toISOString();
    await setupApiMocks(page, {
      runs: [
        createRunListItem({
          id: 'run-alice',
          name: 'alice-failure-recent-001',
          status: 'FAILED',
          created_by: 'alice',
          finished_at: finishedAnHourAgo,
        }),
        createRunListItem({
          id: 'run-bob',
          name: 'bob-failure-recent-002',
          status: 'FAILED',
          created_by: 'bob',
          finished_at: finishedAnHourAgo,
        }),
      ],
    });
    await page.goto('/runs?status=FAILED&by=alice&since=7d');

    await expect(page.getByText('Showing runs started by')).toBeVisible();
    await expect(page.getByText('last 7 days')).toBeVisible();
    await expect(page.getByText('alice-failure-recent-001')).toBeVisible();
    await expect(page.getByText('bob-failure-recent-002')).toHaveCount(0);

    await page.getByRole('button', { name: 'Clear the creator filter' }).click();
    await expect(page.getByText('Showing runs started by')).toHaveCount(0);
    // Clearing the creator keeps the status and window filters, and the other
    // actor's failure comes back — the rows follow the filter both ways.
    await expect(page).toHaveURL(/status=FAILED/);
    await expect(page).toHaveURL(/since=7d/);
    await expect(page.getByText('bob-failure-recent-002')).toBeVisible();
  });

  test('a bogus since token does not take the page down', async ({ page }) => {
    // `in` walks the prototype chain, so ?since=toString once passed
    // validation and then threw out of toISOString.
    await page.goto('/runs?since=toString');

    await expect(page.getByRole('heading', { level: 1, name: 'Runs' })).toBeVisible();
    await expect(page.getByText('upgrade-router-2026-01-17-001')).toBeVisible();
    await expect(page.getByText('Showing runs that finished in the')).toHaveCount(0);
  });

  test('an unfiltered runs page leaves the URL bare', async ({ page }) => {
    await page.goto('/runs');
    await expect(page.getByRole('heading', { level: 1, name: 'Runs' })).toBeVisible();
    // Writing defaults into the query string would break bookmarks and the
    // browser Back button, and every '**/runs' navigation assertion with it.
    await expect(page).toHaveURL(/\/runs$/);
  });
});

test.describe('Run step mode @smoke', () => {
  const STEP_MODE_ROUTE = { method: 'DELETE', path: '/runs/{run_id}/step-mode' };

  async function serveRunDebug(page: Page, allowed: boolean) {
    // Registered after setupApiMocks, so it wins over its empty capability set.
    await page.route('**/api/auth/capabilities', (route) =>
      route.request().method() === 'GET'
        ? route.fulfill({
            json: { items: [{ ...STEP_MODE_ROUTE, policy: 'operator', allowed, scope: 'org' }] },
          })
        : route.fallback(),
    );
  }

  const linkedFlow = createFlow({
    id: 'flow-linked',
    name: 'Linked Flow',
    definition_json: createFlowDefinitionJson(),
    version: 3,
    committed_version: 3,
  });

  test('the Advanced card is hidden without run:debug', async ({ page }) => {
    await setupApiMocks(page, { flows: [linkedFlow] });
    await serveRunDebug(page, false);

    await openNewRunPage(page, '?flowId=flow-linked');

    await expect(page.getByRole('button', { name: 'Start Run' })).toBeEnabled();
    await expect(page.getByRole('button', { name: /Advanced/ })).toHaveCount(0);
  });

  test('a run started with "Pause before each step" asks for step mode', async ({ page }) => {
    await setupApiMocks(page, { flows: [linkedFlow] });
    await serveRunDebug(page, true);
    let createUrl: string | null = null;
    await page.route(/\/api\/runs(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }
      createUrl = route.request().url();
      await route.fulfill({ status: 201, json: { run_id: 'run-step', workflow_id: 'wf-step' } });
    });

    await openNewRunPage(page, '?flowId=flow-linked');

    // Collapsed: the option is out of the way until someone opens the card.
    await expect(page.getByRole('checkbox', { name: 'Pause before each step' })).toHaveCount(0);
    await page.getByRole('button', { name: /Advanced/ }).click();
    await page.getByRole('checkbox', { name: 'Pause before each step' }).check();
    await page.getByRole('button', { name: 'Start Run' }).click();

    await expect(page).toHaveURL(/\/runs\/run-step$/);
    expect(createUrl).toMatch(/\/api\/runs\?step_mode=true$/);
  });

  const stepModePauseEvent = {
    id: 'step-mode-event',
    run_id: 'stepped-run',
    step_run_id: null,
    step_id: 'backup',
    ts: new Date(Date.now() - 30_000).toISOString(),
    seq: 1,
    phase: null,
    kind: 'log',
    message: "Step mode: paused before step 'Back up config'",
    attrs: {
      milestone: 'step_mode_pause',
      next_step_id: 'backup',
      next_step_name: 'Back up config',
    },
    target_role: null,
    device_id: null,
  };

  /**
   * Open a run paused by step mode. `detailEvents` are what the run detail
   * returns (its newest events only); `historyEvents` what the event history
   * endpoint pages in.
   */
  async function openSteppedRun(
    page: Page,
    { detailEvents, historyEvents }: { detailEvents: unknown[]; historyEvents: unknown[] },
  ) {
    const pausedAt = new Date(Date.now() - 30_000).toISOString();
    const steppedRun = {
      ...createRunListItem({
        id: 'stepped-run',
        name: 'stepped-run',
        status: 'PAUSED',
        started_at: pausedAt,
        finished_at: null,
      }),
      is_paused: true,
      paused_at: pausedAt,
      step_mode: true,
    };
    await setupApiMocks(page, { runs: [steppedRun] });
    await serveRunDebug(page, true);
    await page.route('**/api/auth/bff/ticket', (route) =>
      route.fulfill({
        status: 200,
        json: { ticket: 'e2e-test-ticket', expires_at: '2026-12-31T00:00:00Z', ttl_seconds: 30 },
      }),
    );
    await page.route('**/api/bff/runs/stepped-run/events/stream*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        headers: { 'Cache-Control': 'no-cache', Connection: 'keep-alive' },
        body: 'event: connected\ndata: {"run_id":"stepped-run"}\n\n',
      }),
    );
    await page.route(/\/api\/runs\/stepped-run\/events(\?.*)?$/, (route) =>
      route.fulfill({
        status: 200,
        json: { events: historyEvents, next_seq: null, has_more: false },
      }),
    );
    await page.route('**/api/runs/stepped-run', (route) =>
      route.request().method() !== 'GET'
        ? route.fallback()
        : route.fulfill({
            status: 200,
            json: {
              run: steppedRun,
              step_runs: [],
              events: detailEvents,
              artifacts: [],
              approvals: [],
            },
          }),
    );
    await openRunDetailPage(page, steppedRun.id);
  }

  test('a run paused by step mode names the next step and continues to the end', async ({
    page,
  }) => {
    const calls: string[] = [];
    await page.route('**/api/runs/stepped-run/step-mode', async (route) => {
      calls.push(`${route.request().method()} step-mode`);
      await route.fulfill({ status: 200, json: { status: 'step_mode_off' } });
    });
    await page.route('**/api/runs/stepped-run/resume', async (route) => {
      calls.push(`${route.request().method()} resume`);
      await route.fulfill({ status: 200, json: { status: 'running' } });
    });
    await openSteppedRun(page, { detailEvents: [stepModePauseEvent], historyEvents: [] });

    await expect(page.getByText('Run paused (step mode)')).toBeVisible();
    await expect(page.getByText('Next step: Back up config')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Next step' })).toBeVisible();

    await page.getByRole('button', { name: 'Continue to end' }).click();

    // Step mode goes off before the resume, or the run would pause again.
    await expect.poll(() => calls).toEqual(['DELETE step-mode', 'POST resume']);
  });

  test('the next step is named when the pause event is only in the history', async ({ page }) => {
    // Output from a step still running in another branch has pushed the
    // pause event out of the run detail's newest events.
    const laterEvent = {
      ...stepModePauseEvent,
      id: 'later-event',
      step_id: 'probe',
      seq: 40,
      message: 'Probe still running',
      attrs: {},
    };
    await openSteppedRun(page, {
      detailEvents: [laterEvent],
      historyEvents: [stepModePauseEvent],
    });

    await expect(page.getByText('Next step: Back up config')).toBeVisible();
  });

  test('an approval decided in another branch keeps the next step named', async ({ page }) => {
    // A decision carries an actor too, but it is not a pause or a resume:
    // the run is still in step mode's pause.
    const decision = {
      ...stepModePauseEvent,
      id: 'decision-event',
      step_id: 'approve',
      seq: 2,
      message: 'Approval approved by alice',
      attrs: { decision: 'approved', actor: 'alice', comment: null },
    };
    await openSteppedRun(page, {
      detailEvents: [stepModePauseEvent, decision],
      historyEvents: [],
    });

    await expect(page.getByText('Next step: Back up config')).toBeVisible();
  });

  test("a person's pause after step mode's hides the next step", async ({ page }) => {
    const personPause = {
      ...stepModePauseEvent,
      id: 'person-pause-event',
      step_id: null,
      seq: 2,
      message: 'Run paused by alice',
      attrs: { actor: 'alice', pause_monitors: false },
    };
    await openSteppedRun(page, {
      detailEvents: [stepModePauseEvent, personPause],
      historyEvents: [],
    });

    await expect(page.getByText('Run paused (step mode)')).toBeVisible();
    await expect(page.getByText(/^Next step:/)).toHaveCount(0);
  });
});

test.describe('Run graph while the page loads @smoke', () => {
  const graphFlow = createFlow({ id: 'flow-graph', name: 'Graph Flow' });

  /** A run detail response; `overrides` go on the run itself. */
  function runResponse(id: string, overrides: Record<string, unknown> = {}) {
    return {
      run: {
        ...createRunListItem({ id, name: id, status: 'SUCCESS' }),
        flow_id: graphFlow.id,
        flow_definition_version: 1,
        ...overrides,
      },
      step_runs: [],
      events: [],
      artifacts: [],
      approvals: [],
    };
  }

  /**
   * Serve `graph-run`: its first load answers at once, every later one only
   * after `release()`. Those start before the graph is there and answer after
   * it, under another run name, so the page shows when one has been applied.
   */
  async function holdLaterLoads(page: Page) {
    let release: () => void = () => {};
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    let loads = 0;
    await page.route('**/api/runs/graph-run', async (route) => {
      loads += 1;
      if (loads === 1) {
        await route.fulfill({
          json: runResponse('graph-run', { parent_run_id: 'plain-run' }),
        });
        return;
      }
      await released;
      await route.fulfill({
        json: runResponse('graph-run', { name: 'graph-run-reloaded' }),
      });
    });
    return { release, loads: () => loads };
  }

  test('a later load of the same run keeps the graph that is shown', async ({ page }) => {
    await setupApiMocks(page, { flows: [graphFlow] });
    const held = await holdLaterLoads(page);

    await openRunDetailPage(page, 'graph-run');
    const graph = page.locator('.react-flow');
    await expect(graph).toBeVisible();
    const shownGraph = await graph.elementHandle();
    expect(held.loads(), 'a second load must be under way').toBeGreaterThan(1);

    held.release();
    await expect(page.getByText('graph-run-reloaded')).toBeVisible();

    // The same element, not one mounted again: a new one drops the selection.
    expect(await shownGraph?.evaluate((element) => element.isConnected)).toBe(true);
  });

  test('a graph request that fails late keeps the graph an overlapping one loaded', async ({
    page,
  }) => {
    await setupApiMocks(page, { flows: [graphFlow] });
    await page.route('**/api/runs/graph-run', (route) =>
      route.fulfill({ json: runResponse('graph-run') }),
    );
    let failLater: () => void = () => {};
    const graphShown = new Promise<void>((resolve) => {
      failLater = resolve;
    });
    let graphRequests = 0;
    await page.route('**/api/flows/flow-graph/versions/1', async (route) => {
      graphRequests += 1;
      if (graphRequests === 1) {
        // Answer only once a second request is out, so the two overlap.
        await expect.poll(() => graphRequests).toBeGreaterThan(1);
        await route.fallback();
        return;
      }
      await graphShown;
      await route.fulfill({ status: 500, json: { detail: 'Internal error' } });
    });

    await openRunDetailPage(page, 'graph-run');
    const graph = page.locator('.react-flow');
    await expect(graph).toBeVisible();
    const shownGraph = await graph.elementHandle();

    const lateFailure = page.waitForResponse(
      (response) => response.url().endsWith('/versions/1') && response.status() === 500,
    );
    failLater();
    await (await lateFailure).finished();
    // Two frames: enough for the page to render whatever the failure changed.
    await page.evaluate(
      () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
    );

    expect(await shownGraph?.evaluate((element) => element.isConnected)).toBe(true);
  });

  test('a late load of the previous run does not bring its graph back', async ({ page }) => {
    await setupApiMocks(page, { flows: [graphFlow] });
    const held = await holdLaterLoads(page);
    let plainLoads = 0;
    await page.route('**/api/runs/plain-run', async (route) => {
      plainLoads += 1;
      // Only the first load is answered: a reload would paper over the late one.
      if (plainLoads > 1) return;
      await route.fulfill({ json: runResponse('plain-run', { flow_id: null }) });
    });

    await openRunDetailPage(page, 'graph-run');
    await expect(page.locator('.react-flow')).toBeVisible();
    expect(held.loads(), 'a second load must be under way').toBeGreaterThan(1);

    await page.locator('a[href="/runs/plain-run"]').first().click();
    await expect(page.getByText('No Graph Available')).toBeVisible();

    const lateLoad = page.waitForResponse('**/api/runs/graph-run');
    held.release();
    await (await lateLoad).finished();
    // Two frames: enough for the page to render whatever the answer changed.
    await page.evaluate(
      () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
    );

    await expect(page.getByText('No Graph Available')).toBeVisible();
    await expect(page.getByText('graph-run-reloaded')).toHaveCount(0);
  });
});
