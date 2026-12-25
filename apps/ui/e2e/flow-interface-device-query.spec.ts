// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Page } from '@playwright/test';
import { expect, test } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

const FLOW_ID = mockData.flows.preChangeChecks.id;
const DEVICE_ID = '00000000-0000-4000-8000-0000000000d1';
const SITE_A = '00000000-0000-4000-8000-0000000000a1';
const SITE_B = '00000000-0000-4000-8000-0000000000a2';

const FIELD_TYPES = [
  {
    type: 'inventory.device',
    label: 'Device target',
    category: 'Targets',
    icon: 'server',
    capabilities: {
      supports_options: true,
      supports_multiple: true,
      supports_default: true,
      supports_validation: true,
      supports_conditions: true,
      supports_subtype: false,
      supports_multiline: false,
      is_target_role: true,
      routes_to: 'related_targets',
      validation_ops: [],
    },
    default_config: { option_source: { kind: 'inventory.devices' } },
  },
];

interface FieldData {
  label: string;
  default_value?: unknown;
  config: Record<string, unknown>;
}

const site = (id: string, name: string) => ({
  ...mockData.sites[Object.keys(mockData.sites)[0] as keyof typeof mockData.sites],
  id,
  name,
  display_name: null,
  parent_id: null,
});

const DEVICE = {
  ...mockData.devices[Object.keys(mockData.devices)[0] as keyof typeof mockData.devices],
  id: DEVICE_ID,
  name: 'edge-1',
  display_name: null,
  platform: 'ios-xe',
  tags: { role: 'edge' },
  tags_local: {},
};

/** Open the form editor on one device field; `field()` reads the field as the
 * editor last sent it for validation, the shape a save stores. */
async function openDeviceField(
  page: Page,
  { defaultValue, config = {} }: { defaultValue?: unknown; config?: Record<string, unknown> } = {},
) {
  await setupApiMocks(page);
  let latest: FieldData | undefined;

  await page.route('**/api/flow-interface/field-types', (route) =>
    route.fulfill({ status: 200, json: FIELD_TYPES }),
  );
  await page.route(/\/api\/sites(\?.*)?$/, (route) =>
    route.fulfill({ status: 200, json: [site(SITE_A, 'Prague'), site(SITE_B, 'Brno')] }),
  );
  await page.route(/\/api\/devices\/search(\?.*)?$/, (route) =>
    route.fulfill({
      status: 200,
      json: { items: [DEVICE], total: 1, page: 1, per_page: 200, total_pages: 1 },
    }),
  );
  await page.route(`**/api/devices/${DEVICE_ID}`, (route) =>
    route.fulfill({ status: 200, json: DEVICE }),
  );
  await page.route(/\/api\/flows\/[^/]+\/interface$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: {
        graph: {
          nodes: [
            {
              id: 'sec1',
              kind: 'section',
              position_x: 40,
              position_y: 40,
              parent_id: null,
              width: 480,
              height: 240,
              data: { label: 'Targets', runtime_layout: 'card', collapsible: false },
            },
            {
              id: 'field_fleet',
              kind: 'field',
              parent_id: 'sec1',
              position_x: 20,
              position_y: 80,
              width: 200,
              height: null,
              data: {
                field_id: 'fleet',
                field_type: 'inventory.device',
                label: 'Fleet',
                required: false,
                default_value: defaultValue ?? null,
                config: {
                  role: 'fleet',
                  multiple: true,
                  option_source: { kind: 'inventory.devices' },
                  ...config,
                },
              },
            },
          ],
          edges: [],
        },
        compiled_contract: null,
      },
    });
  });
  await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
    const body = route.request().postDataJSON() as {
      graph?: { nodes?: { id: string; data: FieldData }[] };
    };
    latest = body.graph?.nodes?.find((node) => node.id === 'field_fleet')?.data ?? latest;
    await route.fulfill({
      status: 200,
      json: { valid: true, problems: [], compiled_contract: null },
    });
  });

  await page.goto(`/flows/${FLOW_ID}/edit`);
  await page.waitForURL('**/flows/*/edit');
  await page.getByRole('tab', { name: 'Form' }).click();
  const node = page.getByTestId('flow-interface-builder').getByText('Fleet', { exact: true });
  await expect(node).toBeVisible({ timeout: 15000 });
  await node.dblclick();
  await expect(page.getByRole('radiogroup', { name: 'Default' })).toBeVisible();

  return { field: () => latest };
}

test.describe('Device query defaults in the form editor @smoke', () => {
  test('builds a query from filters and reports what is unfinished', async ({ page }) => {
    const { field } = await openDeviceField(page);
    const editor = page.getByTestId('device-query-editor');
    const allow = page.getByRole('switch', { name: 'Allow device queries' });
    await expect(allow).not.toBeChecked();

    await page.getByRole('radio', { name: 'Device query' }).click();
    await expect(editor.getByText('Add at least one filter.')).toBeVisible();
    // A query default needs queries allowed, so the switch is on and stays on.
    await expect(allow).toBeChecked();
    await expect(allow).toBeDisabled();

    await editor.getByRole('button', { name: 'Add filter' }).click();
    await expect(editor.getByText('Choose what to filter by.')).toBeVisible();
    await editor.getByLabel('Filter by').selectOption({ label: 'Tag' });
    await expect(editor.getByText('Enter the name of the tag.')).toBeVisible();
    await editor.getByLabel('Tag name').fill('role');
    await expect(editor.getByText('Add at least one value.')).toBeVisible();
    const roles = editor.getByRole('combobox', { name: 'Tag role values' });
    await roles.fill('ed');
    await editor.getByRole('option', { name: 'edge' }).click();
    await roles.fill('core');
    await roles.press('Enter');
    await expect(editor.getByRole('alert')).toHaveCount(0);

    await editor.getByRole('button', { name: 'Add filter' }).click();
    const second = editor.getByRole('group').nth(1);
    await second.getByLabel('Filter by').selectOption({ label: 'Site' });
    await second.getByRole('combobox', { name: 'Site values' }).click();
    await page.getByRole('option', { name: 'Prague' }).click();
    await page.keyboard.press('Escape');

    const max = page.getByLabel('Most devices a query may match');
    await max.fill('0');
    await expect(page.getByText('Enter a whole number of at least 1')).toBeVisible();
    await max.fill('25');
    await expect(page.getByText('Enter a whole number of at least 1')).toHaveCount(0);

    await expect
      .poll(() => field())
      .toMatchObject({
        default_value: { query: { 'tag.role': ['edge', 'core'], site_id: SITE_A } },
        config: { allow_query: true, query_max_devices: 25 },
      });

    await editor.getByRole('button', { name: 'Remove filter Site' }).click();
    await editor.getByRole('button', { name: 'Remove core' }).click();
    await expect.poll(() => field()?.default_value).toEqual({ query: { 'tag.role': 'edge' } });
  });

  test('a tag name another filter uses is refused, not merged', async ({ page }) => {
    const { field } = await openDeviceField(page, {
      defaultValue: { query: { 'tag.role': 'edge', 'tag.env': 'prod' } },
      config: { allow_query: true },
    });
    const editor = page.getByTestId('device-query-editor');
    const env = editor.getByRole('group').nth(1);
    await env.getByLabel('Tag name').fill('role');
    await expect(editor.getByText('Another filter already uses the tag "role".')).toBeVisible();
    await expect
      .poll(() => field()?.default_value)
      .toEqual({ query: { 'tag.role': 'edge', 'tag.': 'prod' } });
    // Typing on makes the name free again.
    await env.getByLabel('Tag name').fill('role 2');
    await expect
      .poll(() => field()?.default_value)
      .toEqual({ query: { 'tag.role': 'edge', 'tag.role 2': 'prod' } });
  });

  test('a refused tag name stays with its own filter', async ({ page }) => {
    const query = { 'tag.role': 'edge', 'tag.env': 'prod', 'tag.zone': 'a' };
    const { field } = await openDeviceField(page, {
      defaultValue: { query },
      config: { allow_query: true },
    });
    const editor = page.getByTestId('device-query-editor');
    const names = editor.getByLabel('Tag name');
    const refused = editor.getByText('Another filter already uses the tag "role".');

    // Removing the refused filter must not pass its name to the next one.
    await names.nth(1).fill('role');
    await expect(refused).toBeVisible();
    await editor
      .getByRole('group')
      .nth(1)
      .getByRole('button', { name: /^Remove filter/ })
      .click();
    await expect(names).toHaveCount(2);
    await expect(names.nth(1)).toHaveValue('zone');
    await expect(refused).toHaveCount(0);

    // Removing the filter that held the name gives it to the one that asked for it.
    await names.nth(1).fill('role');
    await expect(refused).toBeVisible();
    await editor
      .getByRole('group')
      .nth(0)
      .getByRole('button', { name: /^Remove filter/ })
      .click();
    await expect(refused).toHaveCount(0);
    await expect.poll(() => field()?.default_value).toEqual({ query: { 'tag.role': 'a' } });
  });

  test('a stored filter name with spaces around it is the filter the server reads', async ({
    page,
  }) => {
    const { field } = await openDeviceField(page, {
      defaultValue: { query: { ' platform': 'ios-xe', 'tag.role': 'edge' } },
      config: { allow_query: true },
    });
    const kinds = page.getByTestId('device-query-editor').getByLabel('Filter by');
    await expect(kinds.nth(0)).toHaveValue('platform');
    // A second Platform filter would replace the first on the server.
    await expect(kinds.nth(1).getByRole('option', { name: 'Platform' })).toBeDisabled();
    await page.getByRole('button', { name: 'Remove filter Tag role' }).click();
    await expect.poll(() => field()?.default_value).toEqual({ query: { platform: 'ios-xe' } });
  });

  test('of two stored tag filters with one name, the later is shown', async ({ page }) => {
    const { field } = await openDeviceField(page, {
      defaultValue: { query: { 'tag.role ': 'edge', 'tag.role': 'core' } },
      config: { allow_query: true },
    });
    const editor = page.getByTestId('device-query-editor');
    await expect(editor.getByRole('group')).toHaveCount(1);
    await expect(editor.getByRole('button', { name: 'Remove core' })).toBeVisible();

    // A name with a space in it can still be typed key by key.
    await editor.getByLabel('Tag name').press('End');
    await editor.getByLabel('Tag name').pressSequentially(' two');
    await expect.poll(() => field()?.default_value).toEqual({ query: { 'tag.role two': 'core' } });
  });

  test('keeps an existing query through other edits and shows its matches', async ({ page }) => {
    const query = { provider_id: 'netbox:main', 'tag.role': ['edge'], platform: 'ios-xe' };
    const { field } = await openDeviceField(page, {
      defaultValue: { query },
      config: { allow_query: true, query_max_devices: 5 },
    });
    let submitted: unknown;
    await page.route(/\/api\/flows\/[^/]+\/interface\/preview-resolve$/, async (route) => {
      submitted = route.request().postDataJSON();
      await route.fulfill({
        status: 200,
        json: {
          resolved: {},
          errors: ["Field 'other': a required field is empty"],
          warnings: [],
          related_targets: { fleet: [DEVICE_ID] },
        },
      });
    });

    await expect(page.getByRole('radio', { name: 'Device query' })).toBeChecked();
    await expect(page.getByLabel('Most devices a query may match')).toHaveValue('5');
    const editor = page.getByTestId('device-query-editor');
    await expect(editor.getByRole('group')).toHaveCount(3);
    await expect(editor.getByRole('button', { name: 'Remove ios-xe' })).toBeVisible();
    await expect(editor.getByRole('alert')).toHaveCount(0);

    await page.getByRole('button', { name: 'Show matching devices' }).click();
    await expect(page.getByText('1 device matches now.')).toBeVisible();
    await expect(page.getByText('edge-1')).toBeVisible();
    // Another field's problem is not this field's answer.
    await expect(page.getByText('a required field is empty')).toHaveCount(0);
    expect(submitted).toEqual({ submitted_values: { fleet: { query } } });

    // Every other setting leaves the query as it was stored.
    await page.getByPlaceholder('Field label').fill('Edge fleet');
    const multiple = page
      .getByRole('switch')
      .and(page.locator('div:has(> div > p:text-is("Multiple devices")) > button'));
    await multiple.click();
    await expect(page.getByText('This target takes one device')).toBeVisible();
    await expect
      .poll(() => field())
      .toMatchObject({ label: 'Edge fleet', config: { multiple: false } });
    expect(field()?.default_value).toEqual({ query });
    // The dry run reads saved settings, so it waits for a save.
    await expect(page.getByRole('button', { name: 'Show matching devices' })).toBeDisabled();
  });

  test('switching the kind of default asks before it drops one', async ({ page }) => {
    const { field } = await openDeviceField(page, { defaultValue: [DEVICE_ID] });
    const dialog = page.getByRole('dialog');

    await page.getByRole('radio', { name: 'Device query' }).click();
    await expect(dialog.getByText('Replace the default devices?')).toBeVisible();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(page.getByRole('radio', { name: 'Preselected devices' })).toBeChecked();
    await expect(page.getByRole('button', { name: 'Remove edge-1' })).toBeVisible();

    await page.getByRole('radio', { name: 'Device query' }).click();
    await dialog.getByRole('button', { name: 'Replace' }).click();
    await expect
      .poll(() => field())
      .toMatchObject({ default_value: { query: {} }, config: { allow_query: true } });

    // An empty query holds nothing to lose; queries stay allowed without a default.
    await page.getByRole('radio', { name: 'Preselected devices' }).click();
    await expect(dialog).toHaveCount(0);
    await expect.poll(() => field()?.default_value ?? null).toBeNull();
    expect(field()?.config.allow_query).toBe(true);
    await page.getByRole('switch', { name: 'Allow device queries' }).click();
    await expect.poll(() => field()?.config.allow_query).toBe(false);
  });
});
