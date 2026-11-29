// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Ready-made text formats and maintenance window rules, as the operator meets
 * them in the run form and the author in the form builder's Validation tab.
 */
import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createFlow, createFlowDefinitionJson, mockData } from './mocks/factories';

const value = (v: unknown) => ({ kind: 'value', value: v });

test.describe('Form rules for text formats and maintenance windows', () => {
  test('the run form hints at a broken format or window rule', async ({ page }) => {
    const base = { description: null, required: false, multiple: false, default_value: null };
    const compiled_contract = {
      sections: [
        {
          id: 'main',
          title: 'Inputs',
          description: null,
          rows: [{ field_ids: ['mgmt_ip'] }, { field_ids: ['window'] }],
        },
      ],
      fields: {
        mgmt_ip: {
          ...base,
          type: 'core.text',
          label: 'Management IP',
          routes_to: 'inputs',
          config: { validations: [{ id: 'r1', op: 'is_ipv4' }] },
        },
        window: {
          ...base,
          type: 'core.time_window',
          label: 'Change window',
          routes_to: 'inputs',
          config: {
            validations: [
              { id: 'r2', op: 'duration_gte', operand: value(180) },
              { id: 'r3', op: 'within_hours', operand: value('22:00'), operand2: value('06:00') },
            ],
          },
        },
      },
    };
    const flow = createFlow({
      id: 'flow-rules',
      name: 'Rules Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });

    await page.goto('/runs/new');
    await page.getByRole('combobox', { name: 'Name' }).click();
    await page.getByRole('option', { name: /Rules Flow/ }).click();
    await page.getByRole('combobox', { name: 'Version' }).click();
    await page.getByRole('option', { name: /^v1\b/ }).click();

    const ip = page.locator('[data-field-id="mgmt_ip"]');
    await expect(ip).toHaveAttribute('data-field-state', 'none');
    await ip.locator('input').fill('10.0.0');
    await expect(ip).toHaveAttribute('data-field-state', 'hint');
    await expect(ip.getByText('Must be an IPv4 address, e.g. 192.0.2.10')).toBeVisible();
    await ip.locator('input').fill('10.0.0.1');
    await expect(ip).toHaveAttribute('data-field-state', 'none');

    // A window of the default 2 hours at noon: too short, and in the daytime.
    const window = page.locator('[data-field-id="window"]');
    await expect(window).toHaveAttribute('data-field-state', 'none');
    await window.getByLabel('Starts').fill('2031-03-04T12:00');
    await expect(window).toHaveAttribute('data-field-state', 'hint');
    await expect(window.getByText('Must be at least 3 h long')).toBeVisible();
    await expect(window.getByText('Must lie between 22:00 and 06:00')).toBeVisible();

    await window.getByRole('button', { name: '4 h' }).click();
    await expect(window.getByText('Must be at least 3 h long')).toHaveCount(0);
    await expect(window.getByText('Must lie between 22:00 and 06:00')).toBeVisible();

    await window.getByLabel('Starts').fill('2031-03-04T23:00');
    await expect(window).toHaveAttribute('data-field-state', 'none');
  });

  test('Start Run checks a time rule again, also with no edit made', async ({ page }) => {
    await page.clock.install({ time: new Date('2031-03-04T10:00:00Z') });
    const compiled_contract = {
      sections: [
        { id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['window'] }] },
      ],
      fields: {
        window: {
          type: 'core.time_window',
          label: 'Change window',
          description: null,
          required: false,
          multiple: false,
          default_value: null,
          routes_to: 'inputs',
          config: { validations: [{ id: 'r1', op: 'lead_gte', operand: value(60) }] },
        },
      },
    };
    const flow = createFlow({
      id: 'flow-lead',
      name: 'Lead Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });

    await page.goto('/runs/new');
    await page.getByRole('combobox', { name: 'Name' }).click();
    await page.getByRole('option', { name: /Lead Flow/ }).click();
    await page.getByRole('combobox', { name: 'Version' }).click();
    await page.getByRole('option', { name: /^v1\b/ }).click();

    const window = page.locator('[data-field-id="window"]');
    await page.getByRole('combobox', { name: 'Time zone' }).click();
    await page.getByRole('option', { name: 'UTC', exact: true }).click();
    // 61 minutes ahead: fine now.
    await window.getByLabel('Starts').fill('2031-03-04T11:01');
    await expect(window).toHaveAttribute('data-field-state', 'none');

    // Two minutes later it starts too soon, though nothing was edited.
    await page.clock.fastForward('02:00');
    await page.getByRole('button', { name: /Start Run/ }).click();
    await expect(window).toHaveAttribute('data-field-state', 'error');
    await expect(window.getByText('Must start at least 1 h from now')).toBeVisible();
  });

  test('the builder offers rules for a maintenance window', async ({ page }) => {
    const windowType = {
      type: 'core.time_window',
      label: 'Maintenance window',
      category: 'Scheduling',
      icon: 'calendar-clock',
      capabilities: {
        supports_options: false,
        supports_multiple: false,
        supports_default: false,
        supports_validation: true,
        supports_conditions: true,
        supports_subtype: false,
        supports_multiline: false,
        is_target_role: false,
        routes_to: 'inputs',
        validation_ops: [
          {
            op: 'duration_gte',
            label: 'is at least this long',
            arity: 'binary',
            operand_kind: 'number',
            operand_label: 'Minutes',
            operand2_kind: 'number',
            operand2_label: null,
          },
          {
            op: 'within_hours',
            label: 'lies between the hours',
            arity: 'ternary',
            operand_kind: 'text',
            operand_label: 'From, e.g. 22:00',
            operand2_kind: 'text',
            operand2_label: 'To, e.g. 06:00',
          },
        ],
      },
      default_config: {},
    };
    const graph = {
      nodes: [
        {
          id: 'sec1',
          kind: 'section',
          position_x: 40,
          position_y: 40,
          parent_id: null,
          width: 480,
          height: 220,
          data: { label: 'Inputs', runtime_layout: 'card', collapsible: false },
        },
        {
          id: 'window',
          kind: 'field',
          position_x: 20,
          position_y: 60,
          parent_id: 'sec1',
          width: 200,
          height: null,
          data: {
            field_id: 'window',
            field_type: 'core.time_window',
            label: 'Change window',
            required: false,
            config: {},
          },
        },
      ],
      edges: [],
    };
    type SentGraph = { nodes: Array<{ id: string; data: { config?: Record<string, unknown> } }> };
    const validated: SentGraph[] = [];
    await setupApiMocks(page);
    await page.route('**/api/flow-interface/field-types', async (route) => {
      await route.fulfill({ status: 200, json: [windowType] });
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
        json: { graph, compiled_contract: { sections: [], fields: {} } },
      });
    });
    await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
      const body = route.request().postDataJSON() as { graph?: SentGraph } | null;
      if (body?.graph) validated.push(body.graph);
      await route.fulfill({
        status: 200,
        json: { valid: true, problems: [], compiled_contract: { sections: [], fields: {} } },
      });
    });

    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
    await page.getByRole('tab', { name: 'Form' }).click();
    const node = page.getByTestId('flow-interface-builder').getByText('Change window').first();
    await expect(node).toBeVisible({ timeout: 30000 });
    await node.dblclick();
    // The side panel shows the field type's icon, as the canvas node does.
    await expect(page.getByTestId('inspector-field-icon')).toHaveClass(/lucide-calendar-clock/);
    await page.getByRole('tab', { name: /Validation/ }).click();
    const panel = page.getByRole('tabpanel', { name: /Validation/ });
    await panel
      .getByRole('button', { name: /Add (rule|condition)/i })
      .first()
      .click();

    await expect(panel.getByRole('option', { name: 'lies between the hours' })).toBeAttached();
    await expect(panel.getByText('Minutes')).toBeVisible();
    // A number is taken when the input is left (or on Enter).
    await panel.getByRole('spinbutton').fill('120');
    await panel.getByRole('spinbutton').press('Enter');

    const rules = () => {
      const config = validated.at(-1)?.nodes.find((n) => n.id === 'window')?.data.config;
      return JSON.stringify(config?.validations ?? null);
    };
    await expect.poll(rules).toContain('"op":"duration_gte"');
    await expect.poll(rules).toContain('"value":120');
  });
});
