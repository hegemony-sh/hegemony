// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Locator, Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

/**
 * Form validation logic E2E smoke tests.
 *
 * Verifies the per-field Validation editor in the Flow Interface Builder
 * ("Form" tab): adding conditions and AND/OR/NOT groups, switching a group's
 * combinator, duplicating/removing rows, and the live condition-count badge on
 * the Validation tab. Drag-and-drop reordering is intentionally not exercised
 * here (it is non-deterministic in headless runs); these tests cover structure
 * and state. All `/api/*` traffic is mocked, so the suite is backend-independent.
 *
 * @smoke
 */

const FLOW_ID = mockData.flows.preChangeChecks.id;

// A core.number field type exposing a few validation operators so the editor's
// "Add condition" button has operators to choose from.
const FIELD_TYPES = [
  {
    type: 'core.number',
    label: 'Number',
    category: 'Core',
    icon: 'hash',
    capabilities: {
      supports_options: false,
      supports_multiple: false,
      supports_default: true,
      supports_validation: true,
      supports_conditions: true,
      supports_subtype: false,
      supports_multiline: false,
      is_target_role: false,
      routes_to: 'inputs',
      validation_ops: [
        { op: 'gt', label: 'greater than', arity: 'binary', operand_kind: 'number' },
        { op: 'lt', label: 'less than', arity: 'binary', operand_kind: 'number' },
        { op: 'eq', label: 'equals', arity: 'binary', operand_kind: 'number' },
      ],
    },
    default_config: {},
  },
];

// One section + one non-required number field.
const INTERFACE_GRAPH = {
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
        id: 'fld1',
        kind: 'field',
        position_x: 24,
        position_y: 64,
        parent_id: 'sec1',
        width: 200,
        height: null,
        data: {
          field_id: 'vlan_id',
          field_type: 'core.number',
          label: 'VLAN ID',
          required: false,
          config: {},
        },
      },
    ],
    edges: [],
  },
  compiled_contract: null,
};

/** Load the flow editor, open the Form tab + field inspector, and return the active Validation tabpanel. */
async function openValidationTab(page: Page): Promise<Locator> {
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
                { id: 'end_1', type: 'terminal', name: 'End', position_x: 100, position_y: 250 },
              ],
              edges: [{ id: 'e1', source: 'start_1', target: 'end_1', source_outcome: 'start' }],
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
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: INTERFACE_GRAPH });
    } else {
      await route.fallback();
    }
  });

  await page.goto(`/flows/${FLOW_ID}/edit`);
  await page.waitForURL('**/flows/*/edit');
  await expect(page.getByRole('tab', { name: 'Form' })).toBeVisible({ timeout: 30000 });

  await page.getByRole('tab', { name: 'Form' }).click();
  const builder = page.getByTestId('flow-interface-builder');
  const fieldNode = builder.getByText('VLAN ID');
  await expect(fieldNode).toBeVisible({ timeout: 30000 });
  const validationTab = page.getByRole('tab', { name: /Validation/ });
  const editButton = page.getByRole('button', { name: 'Edit node' });
  await expect(async () => {
    // The force-click bypasses Playwright's position-stability wait, and the canvas
    // positions its nodes asynchronously: on slow (CI) renders the node's DOM box can
    // still overlap the sidebar, so the click lands on a nav link and the SPA leaves
    // the editor (seen in CI as an unexplained jump to /schedules). Recover if a
    // previous attempt navigated away, and only click once the node's box actually
    // sits inside the builder.
    if (!/\/flows\/[^/]+\/edit/.test(page.url())) {
      await page.goto(`/flows/${FLOW_ID}/edit`);
      await page.waitForURL('**/flows/*/edit');
      await page.getByRole('tab', { name: 'Form' }).click();
      await expect(fieldNode).toBeVisible({ timeout: 5000 });
    }
    const builderBox = await builder.boundingBox();
    const nodeBox = await fieldNode.boundingBox();
    expect(builderBox && nodeBox && nodeBox.x >= builderBox.x).toBeTruthy();
    await fieldNode.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await expect(validationTab).toBeVisible({ timeout: 5000 });
  await validationTab.click();

  // Scope editor interactions to the Validation tabpanel only — the outer Form
  // tabpanel is also "active" and contains the flow-canvas node toolbar (which
  // has its own Duplicate/Remove buttons).
  return page.getByRole('tabpanel', { name: /Validation/ });
}

test.describe('Form validation logic @smoke', () => {
  test('adds a condition and shows the count badge', async ({ page }) => {
    const panel = await openValidationTab(page);

    // Starts as an empty implicit AND group, no badge.
    await expect(panel.getByText(/Empty group/)).toBeVisible();
    const validationTab = page.getByRole('tab', { name: /Validation/ });

    await panel.getByRole('button', { name: 'Add condition' }).click();

    // A rule row appears (its custom-message input) and the badge shows 1.
    await expect(panel.getByPlaceholder('Custom error message (optional)')).toBeVisible();
    await expect(validationTab).toContainText('1');
  });

  test('duplicating and removing conditions updates the badge', async ({ page }) => {
    const panel = await openValidationTab(page);
    const validationTab = page.getByRole('tab', { name: /Validation/ });

    await panel.getByRole('button', { name: 'Add condition' }).click();
    await expect(validationTab).toContainText('1');

    // Duplicate the rule → two conditions.
    await panel.getByRole('button', { name: 'Duplicate' }).first().click();
    await expect(validationTab).toContainText('2');
    await expect(panel.getByPlaceholder('Custom error message (optional)')).toHaveCount(2);

    // Remove one → back to one.
    await panel.getByRole('button', { name: 'Remove' }).first().click();
    await expect(validationTab).toContainText('1');
  });

  test('adds a nested group and switches its combinator to OR', async ({ page }) => {
    const panel = await openValidationTab(page);

    // Root group always has a combinator switch; add a nested group → two.
    await expect(panel.getByRole('button', { name: 'AND', exact: true })).toHaveCount(1);
    await panel.getByRole('button', { name: 'Add group' }).first().click();
    await expect(panel.getByRole('button', { name: 'AND', exact: true })).toHaveCount(2);

    // Switch the nested group (the second one) to OR.
    const orButton = panel.getByRole('button', { name: 'OR', exact: true }).last();
    await orButton.click();
    await expect(orButton).toHaveAttribute('aria-pressed', 'true');
  });

  test('stale problems clear after the graph changes', async ({ page }) => {
    // openValidationTab calls setupApiMocks internally, which registers a default
    // validate mock ({ valid: true, problems: [] }). We register our override
    // AFTER openValidationTab so Playwright's last-registered-first route matching
    // picks ours.
    //
    // The response is `valid: true` with a *warning* problem: a warning still
    // surfaces the problems pill, but (unlike an error) it does not trigger
    // handleValidate's `setActiveTab('problems')`, which would unmount the field
    // inspector. Keeping the inspector open lets us edit the graph ("Add
    // condition") to verify the validation result is marked stale.
    const panel = await openValidationTab(page);

    await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          valid: true,
          problems: [
            {
              severity: 'warning',
              code: 'TEST_PROBLEM',
              message: 'Validation is stale',
              node_id: 'fld1',
            },
          ],
          compiled_contract: null,
        },
      });
    });
    const problemsPill = page.getByRole('button', { name: /1 warning/i });

    await page.getByRole('button', { name: 'Validate' }).click();
    await expect(problemsPill).toBeVisible();

    await panel.getByRole('button', { name: 'Add condition' }).click();
    await expect(problemsPill).toBeHidden();
  });
});
