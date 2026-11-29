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
    type: 'core.text',
    label: 'Text',
    category: 'Core',
    icon: 'type',
    capabilities: {
      supports_options: false,
      supports_multiple: false,
      supports_default: true,
      supports_validation: true,
      supports_conditions: true,
      supports_subtype: false,
      supports_multiline: true,
      is_target_role: false,
      routes_to: 'inputs',
      validation_ops: [],
    },
    default_config: {},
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
      data: { label: 'Inputs', runtime_layout: 'card', collapsible: false },
    },
    {
      id: 'field1',
      kind: 'field',
      position_x: 20,
      position_y: 80,
      parent_id: 'sec1',
      width: 200,
      height: null,
      data: {
        field_id: 'hostname',
        field_type: 'core.text',
        label: 'Hostname',
        required: false,
        config: {},
      },
    },
  ],
  edges: [],
};

const COMPILED_CONTRACT = {
  sections: [
    {
      id: 'sec1',
      title: 'Inputs',
      description: null,
      rows: [{ field_ids: ['hostname'] }],
    },
  ],
  fields: {
    hostname: {
      type: 'core.text',
      label: 'Hostname',
      description: null,
      required: false,
      multiple: false,
      default_value: null,
      config: {},
      routes_to: 'inputs',
    },
  },
};

// A git-synced readonly flow: the Form tab must be viewable but never editable.
test.describe('Flow interface read-only (git-synced) @smoke', () => {
  test.beforeEach(async ({ page }) => {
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
            git: { sync_mode: 'readonly' },
            definition_json: {
              graph: {
                nodes: [
                  { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 100 },
                  { id: 'end_1', type: 'terminal', name: 'End', position_x: 100, position_y: 250 },
                ],
                edges: [{ id: 'e1', source: 'start_1', target: 'end_1', source_outcome: 'start' }],
              },
              form: INTERFACE_GRAPH,
            },
          },
        });
      },
    );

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

    await page.route('**/api/flows/*/attachments', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ status: 200, json: [] });
      } else {
        await route.fallback();
      }
    });

    await page.route('**/api/flow-interface/field-types', async (route) => {
      await route.fulfill({ status: 200, json: FIELD_TYPES });
    });

    await page.route(/\/api\/flows\/[^/]+\/interface$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: { graph: INTERFACE_GRAPH, compiled_contract: COMPILED_CONTRACT },
      });
    });
  });

  test('Form tab is view-only: no edit affordances, double-click cannot open the inspector', async ({
    page,
  }) => {
    await page.goto(`/flows/${FLOW_ID}/edit`);
    await page.waitForURL('**/flows/*/edit');

    await page.getByRole('tab', { name: 'Form' }).click();
    const builder = page.getByTestId('flow-interface-builder');

    // The form remains viewable…
    const fieldNode = builder.getByText('Hostname');
    await expect(fieldNode).toBeVisible({ timeout: 30000 });

    // …but the read-only badge replaces the Add palette and there is no Add button.
    await expect(builder.getByText('Read-only (git-synced)')).toBeVisible();
    await expect(builder.getByRole('button', { name: 'Add', exact: true })).toHaveCount(0);

    // Double-clicking a field must NOT open the editing inspector.
    await fieldNode.dblclick();
    await expect(builder.getByText('Read-only (git-synced)')).toBeVisible(); // settle a render
    await expect(page.getByPlaceholder('snake_case_name')).toHaveCount(0);

    // Preview still works — read-only users can inspect the rendered form.
    await builder.getByRole('button', { name: 'Preview' }).click();
    await expect(page.getByText('Form Preview')).toBeVisible({ timeout: 5000 });
  });
});
