// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect, test } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

const FLOW_ID = mockData.flows.preChangeChecks.id;

const FIELD_TYPES = [
  {
    type: 'core.enum',
    label: 'Select',
    category: 'Basic',
    icon: 'chevron-down',
    capabilities: {
      supports_options: true,
      supports_multiple: false,
      supports_default: true,
      supports_validation: true,
      supports_conditions: true,
      supports_subtype: false,
      supports_multiline: false,
      is_target_role: false,
      routes_to: 'inputs',
      validation_ops: [],
    },
    default_config: {},
  },
];

const OPTION_SOURCES = [
  {
    kind: 'core.static',
    label: 'Static list',
    category: 'Core',
    supports_cascading: false,
    supports_search: true,
  },
  {
    kind: 'attachment.csv',
    label: 'File attachment (CSV)',
    category: 'File',
    supports_cascading: true,
    supports_search: true,
  },
  {
    kind: 'inventory.sites',
    label: 'Inventory sites',
    category: 'Inventory',
    supports_cascading: true,
    supports_search: true,
  },
];

const INTERFACE_GRAPH = {
  nodes: [
    {
      id: 'sec1',
      kind: 'section',
      position_x: 40,
      position_y: 40,
      parent_id: null,
      width: 480,
      height: 240,
      data: { label: 'Location', runtime_layout: 'card', collapsible: false },
    },
    {
      id: 'field_region',
      kind: 'field',
      parent_id: 'sec1',
      position_x: 20,
      position_y: 80,
      width: 200,
      height: null,
      data: {
        field_id: 'region',
        field_type: 'core.enum',
        label: 'Region',
        required: false,
        config: {},
      },
    },
  ],
  edges: [],
};

test.describe('Flow interface dynamic option sources @smoke', () => {
  test('authoring a CSV option source reveals the file + column config', async ({ page }) => {
    await setupApiMocks(page);

    const validateRequestBodies: unknown[] = [];

    await page.route('**/api/flow-interface/field-types', async (route) => {
      await route.fulfill({ status: 200, json: FIELD_TYPES });
    });
    await page.route('**/api/flow-interface/option-sources', async (route) => {
      await route.fulfill({ status: 200, json: OPTION_SOURCES });
    });
    await page.route('**/api/flows/*/attachments', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          status: 200,
          json: [
            {
              id: '00000000-0000-0000-0000-0000000000cc',
              filename: 'data/locations.csv',
              content_hash: 'abc',
              size_bytes: 42,
              created_at: new Date().toISOString(),
              created_by: 'tester',
            },
          ],
        });
      } else {
        // Delegate other methods to earlier handlers (setupApiMocks) instead
        // of hitting the network — keeps the smoke test backend-independent.
        await route.fallback();
      }
    });
    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          committed_version: 1,
          draft_hash: 'mock-hash',
          committed_hash: 'mock-hash',
          draft_updated_at: new Date().toISOString(),
          is_dirty: false,
        },
      });
    });
    await page.route(/\/api\/flows\/[^/]+\/interface$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          graph: INTERFACE_GRAPH,
          compiled_contract: {
            sections: [
              {
                id: 'sec1',
                title: 'Location',
                description: null,
                rows: [{ field_ids: ['region'] }],
              },
            ],
            fields: {
              region: {
                type: 'core.enum',
                label: 'Region',
                description: null,
                required: false,
                multiple: false,
                default_value: null,
                config: {},
                option_source: {
                  kind: 'core.static',
                  static_options: [],
                  filters: null,
                  config: null,
                },
                routes_to: 'inputs',
              },
            },
          },
        },
      });
    });
    await page.route('**/api/flows/*/attachments/*', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          id: '00000000-0000-0000-0000-0000000000cc',
          filename: 'data/locations.csv',
          content: 'region,datacenter,code\nemea,Frankfurt,fra1\n',
          content_hash: 'abc',
          size_bytes: 42,
          created_at: new Date().toISOString(),
          created_by: 'tester',
        },
      });
    });
    await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
      validateRequestBodies.push(route.request().postDataJSON());
      await route.fulfill({
        status: 200,
        json: { valid: true, problems: [], compiled_contract: null },
      });
    });

    await page.goto(`/flows/${FLOW_ID}/edit`);
    await page.waitForURL('**/flows/*/edit');
    await page.getByRole('tab', { name: 'Form' }).click();

    const builder = page.getByTestId('flow-interface-builder');
    const fieldNode = builder.getByText('Region');
    await expect(fieldNode).toBeVisible({ timeout: 30000 });
    await fieldNode.dblclick();

    // The option-source picker is present and offers the dynamic sources.
    const sourceSelect = page.getByRole('combobox').filter({
      has: page.getByRole('option', { name: 'File attachment (CSV)' }),
    });
    await expect(sourceSelect).toBeVisible({ timeout: 5000 });

    // Choosing the CSV source reveals the attachment + column configuration.
    await sourceSelect.selectOption({ label: 'File attachment (CSV)' });
    await expect(page.getByText('Attachment file', { exact: false })).toBeVisible();
    await expect(page.getByRole('option', { name: 'data/locations.csv' })).toHaveCount(1);
    await expect(page.getByText('Value column')).toBeVisible();
    await expect(page.getByText('Label column')).toBeVisible();

    // Selecting the file loads its header, turning the column inputs into
    // dropdowns offering the real column names.
    const fileSelect = page.getByRole('combobox').filter({
      has: page.getByRole('option', { name: 'data/locations.csv' }),
    });
    await fileSelect.selectOption('data/locations.csv');
    // The mocked file's header is region,datacenter,code and each of the three
    // column pickers (value/label/description) offers every column — assert
    // the exact counts so stale pre-selection options can't satisfy the check.
    await expect(page.getByRole('option', { name: 'datacenter' })).toHaveCount(3);
    await expect(page.getByRole('option', { name: 'code', exact: true })).toHaveCount(3);

    // The chosen source + config round-trip into the draft-validation payload
    // (the same graph shape that gets persisted).
    await expect
      .poll(() => {
        const body = validateRequestBodies.at(-1) as
          | {
              graph?: {
                nodes?: Array<{
                  data?: {
                    field_id?: string;
                    config?: {
                      option_source?: { kind?: string; config?: { filename?: string } };
                    };
                  };
                }>;
              };
            }
          | undefined;
        const field = body?.graph?.nodes?.find((n) => n.data?.field_id === 'region');
        const src = field?.data?.config?.option_source;
        return src?.kind === 'attachment.csv' && src?.config?.filename === 'data/locations.csv';
      })
      .toBe(true);
  });

  test('authoring an inventory objects source reveals the type + value field config', async ({
    page,
  }) => {
    await setupApiMocks(page);

    const validateRequestBodies: unknown[] = [];

    await page.route('**/api/flow-interface/field-types', async (route) => {
      await route.fulfill({ status: 200, json: FIELD_TYPES });
    });
    await page.route('**/api/flow-interface/option-sources', async (route) => {
      await route.fulfill({
        status: 200,
        json: [
          ...OPTION_SOURCES,
          {
            kind: 'inventory.objects',
            label: 'Inventory objects',
            category: 'Inventory',
            supports_cascading: true,
            supports_search: true,
          },
        ],
      });
    });
    // The types this instance knows, each with its own attributes.
    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              id: 'vlan',
              display_name: 'VLAN',
              plural: 'VLANs',
              description: null,
              field_schema: {
                type: 'object',
                properties: { vid: { type: 'integer' }, site: { type: 'string' } },
              },
              identity_keys: ['external_id'],
              ui: { columns: ['name', 'vid'] },
            },
            {
              id: 'ip_prefix',
              display_name: 'Prefix',
              plural: 'Prefixes',
              description: null,
              field_schema: {
                type: 'object',
                properties: { prefix_length: { type: 'integer' } },
              },
              identity_keys: ['external_id'],
              ui: { columns: ['name'] },
            },
          ],
        },
      });
    });
    await page.route('**/api/flows/*/attachments', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ status: 200, json: [] });
      } else {
        await route.fallback();
      }
    });
    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          committed_version: 1,
          draft_hash: 'mock-hash',
          committed_hash: 'mock-hash',
          draft_updated_at: new Date().toISOString(),
          is_dirty: false,
        },
      });
    });
    await page.route(/\/api\/flows\/[^/]+\/interface$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          graph: INTERFACE_GRAPH,
          compiled_contract: {
            sections: [
              {
                id: 'sec1',
                title: 'Location',
                description: null,
                rows: [{ field_ids: ['region'] }],
              },
            ],
            fields: {
              region: {
                type: 'core.enum',
                label: 'Region',
                description: null,
                required: false,
                multiple: false,
                default_value: null,
                config: {},
                option_source: {
                  kind: 'core.static',
                  static_options: [],
                  filters: null,
                  config: null,
                },
                routes_to: 'inputs',
              },
            },
          },
        },
      });
    });
    await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
      validateRequestBodies.push(route.request().postDataJSON());
      await route.fulfill({
        status: 200,
        json: { valid: true, problems: [], compiled_contract: null },
      });
    });

    await page.goto(`/flows/${FLOW_ID}/edit`);
    await page.waitForURL('**/flows/*/edit');
    await page.getByRole('tab', { name: 'Form' }).click();

    const builder = page.getByTestId('flow-interface-builder');
    const fieldNode = builder.getByText('Region');
    await expect(fieldNode).toBeVisible({ timeout: 30000 });
    await fieldNode.dblclick();

    const sourceSelect = page.getByRole('combobox').filter({
      has: page.getByRole('option', { name: 'Inventory objects' }),
    });
    await expect(sourceSelect).toBeVisible({ timeout: 5000 });
    await sourceSelect.selectOption({ label: 'Inventory objects' });

    // The type picker offers the registered types by their plural name.
    await expect(page.getByText('Object type *')).toBeVisible();
    const typeSelect = page.getByRole('combobox').filter({
      has: page.getByRole('option', { name: 'VLANs' }),
    });
    await typeSelect.selectOption('vlan');

    // Once a type is chosen, its attributes become value-field choices.
    const valueSelect = page.getByRole('combobox').filter({
      has: page.getByRole('option', { name: 'Attribute: vid' }),
    });
    await expect(valueSelect).toBeVisible();
    await expect(page.getByRole('option', { name: 'Attribute: site' })).toHaveCount(1);
    await valueSelect.selectOption('attr.vid');

    // Both settings round-trip into the draft-validation payload.
    await expect
      .poll(() => {
        const body = validateRequestBodies.at(-1) as
          | {
              graph?: {
                nodes?: Array<{
                  data?: {
                    field_id?: string;
                    config?: {
                      option_source?: {
                        kind?: string;
                        config?: { object_type?: string; value_field?: string };
                      };
                    };
                  };
                }>;
              };
            }
          | undefined;
        const field = body?.graph?.nodes?.find((n) => n.data?.field_id === 'region');
        const src = field?.data?.config?.option_source;
        return (
          src?.kind === 'inventory.objects' &&
          src?.config?.object_type === 'vlan' &&
          src?.config?.value_field === 'attr.vid'
        );
      })
      .toBe(true);

    // Two fixed filters: one names a VLAN attribute, one is type-independent.
    const addFilter = page.getByRole('button', { name: 'Add fixed filter' });
    await addFilter.click();
    await page.getByLabel('Filter key').fill('attr.site');
    await page.getByLabel('Filter value').fill('ams01');
    await addFilter.click();
    await page.getByLabel('Filter key').nth(1).fill('provider_id');
    await page.getByLabel('Filter value').nth(1).fill('netbox:prod');

    // Changing the type drops the attribute filter with it: prefixes have no
    // "site" attribute, so keeping it would leave the select with no options
    // and no explanation. The provider filter survives.
    await typeSelect.selectOption('ip_prefix');
    await expect(page.getByLabel('Filter key').first()).toHaveValue('provider_id');
    await expect(page.getByLabel('Filter key')).toHaveCount(1);
    await expect
      .poll(() => {
        const body = validateRequestBodies.at(-1) as
          | {
              graph?: {
                nodes?: Array<{
                  data?: {
                    field_id?: string;
                    config?: {
                      option_source?: {
                        config?: { object_type?: string; value_field?: string };
                        filters?: Record<string, unknown>;
                      };
                    };
                  };
                }>;
              };
            }
          | undefined;
        const field = body?.graph?.nodes?.find((n) => n.data?.field_id === 'region');
        const src = field?.data?.config?.option_source;
        return JSON.stringify({
          type: src?.config?.object_type,
          value: src?.config?.value_field ?? null,
          filters: Object.keys(src?.filters ?? {}),
        });
      })
      .toBe(JSON.stringify({ type: 'ip_prefix', value: null, filters: ['provider_id'] }));
  });
});
