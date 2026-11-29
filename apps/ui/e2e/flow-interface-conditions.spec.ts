// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Several condition connections of one kind into a form field: the builder
 * asks whether all or any must hold, and the run form applies the joined
 * condition.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow, createFlowDefinitionJson, mockData } from './mocks/factories';

const TEXT_FIELD_TYPE = {
  type: 'core.text',
  label: 'Text',
  category: 'Basic',
  icon: 'type',
  capabilities: {
    supports_options: false,
    supports_multiple: false,
    supports_default: true,
    supports_validation: false,
    supports_conditions: true,
    supports_subtype: false,
    supports_multiline: false,
    is_target_role: false,
    routes_to: 'inputs',
    validation_ops: [],
  },
  default_config: {},
};

function fieldNode(id: string, fieldId: string, label: string, y: number) {
  return {
    id,
    kind: 'field',
    position_x: 20,
    position_y: y,
    parent_id: 'sec1',
    width: 200,
    height: null,
    data: { field_id: fieldId, field_type: 'core.text', label, required: false, config: {} },
  };
}

function visibleWhen(id: string, source: string, value: string) {
  return {
    id,
    source,
    target: 'image',
    relations: [{ semantic_type: 'visible_when', operator: 'eq', value }],
  };
}

async function openBuilder(page: Page, edges: unknown[]) {
  const formGraph = {
    nodes: [
      {
        id: 'sec1',
        kind: 'section',
        position_x: 40,
        position_y: 40,
        parent_id: null,
        width: 480,
        height: 420,
        data: { label: 'Inputs', runtime_layout: 'card', collapsible: false },
      },
      fieldNode('platform', 'platform', 'Platform', 60),
      fieldNode('mode', 'mode', 'Mode', 160),
      fieldNode('image', 'image', 'Image name', 260),
    ],
    edges,
  };
  const validated: Array<{ nodes: Array<{ id: string; data: Record<string, unknown> }> }> = [];
  await setupApiMocks(page);
  await page.route('**/api/flow-interface/field-types', async (route) => {
    await route.fulfill({ status: 200, json: [TEXT_FIELD_TYPE] });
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
      json: { graph: formGraph, compiled_contract: { sections: [], fields: {} } },
    });
  });
  await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
    const body = route.request().postDataJSON() as { graph?: (typeof validated)[number] } | null;
    if (body?.graph) validated.push(body.graph);
    await route.fulfill({
      status: 200,
      json: { valid: true, problems: [], compiled_contract: { sections: [], fields: {} } },
    });
  });

  await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
  await page.getByRole('tab', { name: 'Form' }).click();
  const node = page.getByTestId('flow-interface-builder').getByText('Image name').first();
  await expect(node).toBeVisible({ timeout: 30000 });
  await node.dblclick();
  await expect(page.getByText('Variable Name *')).toBeVisible();
  return {
    imageConfig: () =>
      validated.at(-1)?.nodes.find((n) => n.id === 'image')?.data.config as
        | Record<string, unknown>
        | undefined,
  };
}

test.describe('Form conditions from several fields', () => {
  test('two connections of one kind ask for all or any', async ({ page }) => {
    const form = await openBuilder(page, [
      visibleWhen('e1', 'platform', 'cat9k'),
      visibleWhen('e2', 'mode', 'upgrade'),
    ]);

    const logic = page.getByLabel('Visible when (2 connections)');
    await expect(logic).toHaveValue('AND');

    await logic.selectOption('OR');
    await expect.poll(() => form.imageConfig()?.condition_logic).toEqual({ visible_when: 'OR' });

    // Back to the default (the form is as saved again, so nothing is sent).
    await logic.selectOption('AND');
    await expect(logic).toHaveValue('AND');
  });

  test('one connection of a kind offers no choice', async ({ page }) => {
    await openBuilder(page, [visibleWhen('e1', 'platform', 'cat9k')]);

    await expect(page.getByLabel(/Visible when \(/)).toHaveCount(0);
  });

  test('the run form shows a field only when both conditions hold', async ({ page }) => {
    const text = (label: string) => ({
      type: 'core.text',
      label,
      description: null,
      required: false,
      multiple: false,
      default_value: null,
      config: {},
      routes_to: 'inputs',
    });
    const compiled_contract = {
      sections: [
        {
          id: 'main',
          title: 'Inputs',
          description: null,
          rows: [{ field_ids: ['platform'] }, { field_ids: ['mode'] }, { field_ids: ['image'] }],
        },
      ],
      fields: {
        platform: text('Platform'),
        mode: text('Mode'),
        image: {
          ...text('Image name'),
          visible_when: {
            field_id: '',
            operator: 'truthy',
            combinator: 'AND',
            conditions: [
              { field_id: 'platform', operator: 'eq', value: 'cat9k' },
              { field_id: 'mode', operator: 'eq', value: 'upgrade' },
            ],
          },
        },
      },
    };
    const flow = createFlow({
      id: 'flow-conditions',
      name: 'Conditions Flow',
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
    await page.getByRole('option', { name: /Conditions Flow/ }).click();
    await page.getByRole('combobox', { name: 'Version' }).click();
    await page.getByRole('option', { name: /^v1\b/ }).click();

    const image = page.locator('[data-field-id="image"]');
    const input = (fieldId: string) => page.locator(`[data-field-id="${fieldId}"] input`);
    await expect(input('platform')).toBeVisible();
    await expect(image).toHaveCount(0);

    await input('platform').fill('cat9k');
    await expect(image).toHaveCount(0);
    await input('mode').fill('upgrade');
    await expect(image).toBeVisible();
    // Each condition is checked on its own, while the other still holds.
    await input('platform').fill('nexus');
    await expect(image).toHaveCount(0);
    await input('platform').fill('cat9k');
    await expect(image).toBeVisible();
    await input('mode').fill('audit');
    await expect(image).toHaveCount(0);
  });
});
