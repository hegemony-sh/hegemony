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
      validation_ops: [
        { op: 'regex', label: 'matches regex', arity: 'binary', operand_kind: 'string' },
      ],
    },
    default_config: {},
  },
];

function buildCompiledContract(fieldId: string, label: string) {
  return {
    sections: [
      {
        id: 'main',
        title: 'Inputs',
        description: null,
        rows: [{ field_ids: [fieldId] }],
      },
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

test.describe('Flow interface draft settings sync @smoke', () => {
  test('settings tab refreshes generated parameters from debounced draft validation', async ({
    page,
  }) => {
    await setupApiMocks(page);

    const validateRequestBodies: unknown[] = [];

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
                  { id: 'end_1', type: 'terminal', name: 'End', position_x: 100, position_y: 250 },
                ],
                edges: [{ id: 'e1', source: 'start_1', target: 'end_1', source_outcome: 'start' }],
              },
              form: {
                nodes: [
                  {
                    id: 'sec1',
                    kind: 'section',
                    position_x: 40,
                    position_y: 40,
                    data: { label: 'Inputs', runtime_layout: 'card', collapsible: false },
                  },
                  {
                    id: 'field1',
                    kind: 'field',
                    parent_id: 'sec1',
                    position_x: 20,
                    position_y: 80,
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
              },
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
    await page.route('**/api/flow-interface/option-sources', async (route) => {
      await route.fulfill({ status: 200, json: [] });
    });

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
          },
          compiled_contract: buildCompiledContract('hostname', 'Hostname'),
        },
      });
    });

    await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
      const body = route.request().postDataJSON() as {
        graph?: {
          nodes?: Array<{
            kind?: string;
            data?: { field_id?: string; label?: string };
          }>;
        };
      };
      validateRequestBodies.push(body);

      const fieldNode = (body.graph?.nodes ?? []).find((node) => node.kind === 'field');
      const fieldId = fieldNode?.data?.field_id ?? 'hostname';
      const label = fieldNode?.data?.label ?? 'Hostname';

      await route.fulfill({
        status: 200,
        json: {
          valid: true,
          problems: [],
          compiled_contract: buildCompiledContract(fieldId, label),
        },
      });
    });

    await page.goto(`/flows/${FLOW_ID}/edit`);
    await page.waitForURL('**/flows/*/edit');

    await page.getByRole('tab', { name: 'Form' }).click();
    const builder = page.getByTestId('flow-interface-builder');
    const fieldNode = builder.getByText('Hostname');
    await expect(fieldNode).toBeVisible({ timeout: 30000 });
    await fieldNode.dblclick();

    const variableNameInput = page.getByPlaceholder('snake_case_name');
    await expect(variableNameInput).toBeVisible({ timeout: 5000 });
    await variableNameInput.clear();
    await variableNameInput.pressSequentially('site_code', { delay: 20 });

    await expect.poll(() => validateRequestBodies.length).toBe(1);

    await page.getByRole('tab', { name: 'Settings' }).click();
    await expect(page.getByRole('button', { name: 'Parameters' })).toBeVisible({ timeout: 5000 });
    await expect(page.locator('code').filter({ hasText: 'site_code' }).first()).toBeVisible();
  });
});
