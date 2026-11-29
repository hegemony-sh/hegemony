// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Locator, Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

/**
 * Variable Picker E2E smoke tests.
 *
 * Verifies the VariablePicker popover opens, displays scoped groups,
 * and search works. The flow-context picker now lives in the Flow Interface
 * Builder ("Form" tab): each form field's Default value input carries the
 * picker. Uses mocked `/api/variable-contexts` from shared mocks.
 *
 * @smoke
 */

const FLOW_ID = mockData.flows.preChangeChecks.id;

// A core.text field type so the inspector renders a Default value input + picker.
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
      supports_multiline: false,
      is_target_role: false,
      routes_to: 'inputs',
    },
    default_config: {},
  },
];

// Interface graph with one section + one NON-required text field. A non-required
// field enables the Default value picker immediately (required fields disable it).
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
          field_id: 'ssh_username',
          field_type: 'core.text',
          label: 'SSH Username',
          required: false,
          config: {},
        },
      },
    ],
    edges: [],
  },
  compiled_contract: null,
};

/**
 * Load the flow editor, open the Form tab, open the field inspector, and open
 * the Default value VariablePicker. Returns the picker popover dialog locator.
 */
async function openFieldVariablePicker(page: Page): Promise<Locator> {
  await setupApiMocks(page);

  // Flow detail with a small graph so the editor loads.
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

  // Flow Interface Builder data.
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

  // Open the Form tab and the field inspector.
  await page.getByRole('tab', { name: 'Form' }).click();
  const builder = page.getByTestId('flow-interface-builder');
  const fieldNode = builder.getByText('SSH Username');
  await expect(fieldNode).toBeVisible({ timeout: 30000 });
  await fieldNode.dblclick();

  // The inspector's Default value picker (field is non-required → enabled).
  const pickerBtn = page.getByLabel('Insert variable').first();
  await expect(pickerBtn).toBeVisible({ timeout: 5000 });
  await pickerBtn.click();

  const popover = page.getByRole('dialog');
  await expect(popover).toBeVisible({ timeout: 5000 });
  return popover;
}

test.describe('Variable Picker @smoke', () => {
  test('opens picker popover via form field inspector', async ({ page }) => {
    const popover = await openFieldVariablePicker(page);

    // Popover should show scoped groups from the mock
    await expect(popover.getByText('Global Variables')).toBeVisible();
    await expect(popover.getByText('Run Metadata')).toBeVisible();
    await expect(popover.getByText('Step Outputs')).toBeVisible();

    // Expand scopes to verify entries (scopes start collapsed). Raw Jinja
    // syntax is hidden by default and exposed via the option aria-label.
    await popover.getByText('Global Variables').click();
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).toBeVisible();
    await popover.getByText('Run Metadata').click();
    await expect(popover.getByRole('option', { name: /run_id/ })).toBeVisible();
  });

  test('search filters variables in picker', async ({ page }) => {
    const popover = await openFieldVariablePicker(page);
    await expect(popover.getByText('Global Variables')).toBeVisible();

    // Type in the search box
    const searchInput = popover.getByPlaceholder('Search variables…');
    await searchInput.fill('site_id');

    // site_id should still be visible (search matches against insert_text too)
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).toBeVisible();
  });

  test('scope sections are collapsible', async ({ page }) => {
    const popover = await openFieldVariablePicker(page);
    await expect(popover.getByText('Global Variables')).toBeVisible();

    // Scopes start collapsed — entries should not be visible
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).not.toBeVisible();

    // Click to expand Global Variables
    await popover.getByText('Global Variables').click();
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).toBeVisible();

    // Click again to collapse
    await popover.getByText('Global Variables').click();
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).not.toBeVisible();
  });

  test('step outputs show per-node sub-groups', async ({ page }) => {
    const popover = await openFieldVariablePicker(page);
    await expect(popover.getByText('Step Outputs')).toBeVisible();

    // Expand Step Outputs scope
    await popover.getByText('Step Outputs').click();

    // Node sub-group headers should be visible
    await expect(popover.getByText('Check SSH')).toBeVisible();
    await expect(popover.getByText('Apply Config')).toBeVisible();

    // Entries hidden until sub-group expanded
    await expect(
      popover.getByRole('option', { name: /steps\.check_ssh\.summary/ }),
    ).not.toBeVisible();

    // Expand Check SSH sub-group
    await popover.getByText('Check SSH').click();
    await expect(popover.getByRole('option', { name: /steps\.check_ssh\.summary/ })).toBeVisible();
    await expect(popover.getByRole('option', { name: /steps\.check_ssh\.status/ })).toBeVisible();
  });

  test('search auto-expands all sections', async ({ page }) => {
    const popover = await openFieldVariablePicker(page);
    await expect(popover.getByText('Global Variables')).toBeVisible();

    // Initially collapsed — entry not visible
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).not.toBeVisible();

    // Typing in search should auto-expand all scopes
    const searchInput = popover.getByPlaceholder('Search variables…');
    await searchInput.fill('site_id');
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).toBeVisible();

    // Clear search — sections should collapse back
    await searchInput.clear();
    await expect(popover.getByRole('option', { name: /vars\.site_id/ })).not.toBeVisible();
  });

  test('secrets show real backend keys per secret', async ({ page }) => {
    const popover = await openFieldVariablePicker(page);

    // Expand Secrets scope, then the per-secret group.
    await expect(popover.getByText('Secrets')).toBeVisible();
    await popover.getByText('Secrets').click();
    await expect(popover.getByText('device_ssh')).toBeVisible();
    await popover.getByText('device_ssh').click();

    // Real keys are listed with fully-qualified insert text.
    await expect(
      popover.getByRole('option', { name: /secret\('vault:\/\/ssh\/admin\/username'\)/ }),
    ).toBeVisible();
    await expect(
      popover.getByRole('option', { name: /secret\('vault:\/\/ssh\/admin\/password'\)/ }),
    ).toBeVisible();

    // Selecting a real key inserts the resolved reference into the default
    // value input.
    await popover
      .getByRole('option', { name: /secret\('vault:\/\/ssh\/admin\/username'\)/ })
      .click();
    const defaultValueInput = page.getByPlaceholder('Optional default');
    await expect(defaultValueInput).toHaveValue("{{ secret('vault://ssh/admin/username') }}");
  });
});
