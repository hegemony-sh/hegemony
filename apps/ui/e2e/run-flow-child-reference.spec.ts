// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The `flow.run` step's child-flow reference. A node may name its child either
 * by `flow_id` (a UUID) or by `flow_name` — the portable form imported bundles
 * use, since UUIDs are assigned per instance. The editor's picker is id-based,
 * so a name reference is resolved against the flow list for display, and edits
 * are written back in whichever style the node already uses (the backend
 * rejects a node carrying both keys).
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { getGraphEditorRegion, openStepSection } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { createFlow, createStoredFile, mockData } from './mocks/factories';
import type { StoredFileSummary } from '../src/api/contract';

type SavedGraphNode = { id: string; params?: Record<string, unknown> } & Record<string, unknown>;
type ChildFields = Record<string, Record<string, unknown>>;
type SavedFlowRequest = { graph?: { nodes?: SavedGraphNode[] } } & Record<string, unknown>;

const CHILD_FLOW_NAME = 'Post-Change Verification';
const CHILD_INPUT_FIELDS: ChildFields = {
  change_ticket: { label: 'Change Ticket', required: true, routes_to: 'inputs' },
};
// A required device-target field whose default devices did not survive import:
// the case the demo's OSPF convergence flow hit when its lab devices were missing.
const CHILD_TARGET_FIELDS: ChildFields = {
  targets: {
    label: 'Routers',
    required: true,
    multiple: true,
    routes_to: 'related_targets',
    role: 'converge_targets',
    default_value: [],
  },
};
const OTHER_CHILD = createFlow({
  id: 'flow-3',
  name: 'Rollback Playbook',
  description: 'Undo a change',
  committed_version: 5,
  version: 5,
});

function parentFlow(settings: Record<string, unknown>) {
  return {
    ...mockData.flows.preChangeChecks,
    definition_json: {
      graph: {
        nodes: [
          { id: 'start_1', type: 'start', name: 'Start', position_x: 100, position_y: 200 },
          {
            id: 'nested-child',
            type: 'step',
            name: 'Nested Child',
            tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
            handler: 'flow.run',
            params: {
              wait_for_completion: true,
              field_mappings: {},
              target_mappings: {},
              ...settings,
            },
            position_x: 100,
            position_y: 320,
          },
          {
            id: 'terminal_success',
            type: 'terminal',
            name: 'End',
            position_x: 100,
            position_y: 460,
          },
        ],
        edges: [
          { id: 'e1', source: 'start_1', target: 'nested-child', source_outcome: 'start' },
          {
            id: 'e2',
            source: 'nested-child',
            target: 'terminal_success',
            source_outcome: 'success',
          },
        ],
      },
    },
  };
}

/** Mock the flow-editor endpoints and open the nested-child step's Handler tab. */
async function openNestedChildHandler(
  page: Page,
  settings: Record<string, unknown>,
  onSave?: (request: SavedFlowRequest) => void,
  childFields: ChildFields = CHILD_INPUT_FIELDS,
  parentFields: ChildFields = {},
  storedFiles?: StoredFileSummary[],
) {
  const flow = parentFlow(settings);
  await setupApiMocks(page, {
    flows: [mockData.flows.preChangeChecks, mockData.flows.postChangeVerification, OTHER_CHILD],
    storedFiles,
  });

  await page.route('**/api/flows/*/versioning-info', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        committed_version: 1,
        draft_hash: null,
        committed_hash: 'abc123',
        draft_updated_at: null,
        is_dirty: false,
      }),
    });
  });

  // The parent's own form: its target fields are what a child target can map from.
  await page.route(/\/api\/flows\/flow-1\/interface(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: { graph: { nodes: [], edges: [] }, compiled_contract: { fields: parentFields } },
    });
  });

  await page.route('**/api/flows/*/launch-contract*', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        flow_id: mockData.flows.postChangeVerification.id,
        version: 1,
        compiled_contract: { fields: childFields },
      }),
    });
  });

  await page.route(
    /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
    async (route) => {
      const method = route.request().method();
      if (method === 'PUT') {
        onSave?.(route.request().postDataJSON() as SavedFlowRequest);
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(flow),
        });
        return;
      }
      if (method !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(flow),
      });
    },
  );

  await page.goto('/flows/flow-1/edit');
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });

  const node = page.getByRole('application').getByText('Nested Child').first();
  await expect(node).toBeVisible({ timeout: 15000 });
  const editButton = page.getByRole('button', { name: 'Edit node' });
  await expect(async () => {
    await node.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
  await openStepSection(page, 'Handler');

  return getGraphEditorRegion(page).getByRole('region', { name: 'Handler', exact: true });
}

test.describe('flow.run child flow reference', () => {
  test('a flow_name reference shows the child flow and its launch contract', async ({ page }) => {
    const handlerPanel = await openNestedChildHandler(page, { flow_name: CHILD_FLOW_NAME });

    const flowSelect = handlerPanel.getByRole('combobox').first();
    await expect(flowSelect).toContainText(CHILD_FLOW_NAME);
    await expect(handlerPanel.getByText(/Referenced by name/)).toBeVisible();
    // Resolving the name unlocks everything downstream of the picker.
    await expect(handlerPanel.getByText('Latest committed v1')).toBeVisible();
    await expect(handlerPanel.getByText('Change Ticket')).toBeVisible();
  });

  test('an unresolvable flow_name is called out instead of showing an empty picker', async ({
    page,
  }) => {
    const handlerPanel = await openNestedChildHandler(page, { flow_name: 'Flow From Another Box' });

    await expect(
      handlerPanel.getByText(/no committed flow named .*Flow From Another Box/i),
    ).toBeVisible();
  });

  test('changing the child flow keeps the name reference style', async ({ page }) => {
    let saved: SavedFlowRequest | null = null;
    const handlerPanel = await openNestedChildHandler(
      page,
      { flow_name: CHILD_FLOW_NAME },
      (request) => {
        saved = request;
      },
    );

    await handlerPanel.getByRole('combobox').first().click();
    await page.getByRole('option', { name: 'Rollback Playbook' }).click();
    await expect(handlerPanel.getByRole('combobox').first()).toContainText('Rollback Playbook');

    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect.poll(() => saved !== null, { timeout: 10000 }).toBe(true);

    const node = (saved as SavedFlowRequest | null)?.graph?.nodes?.find(
      (candidate) => candidate.id === 'nested-child',
    );
    expect(node?.params?.flow_name).toBe('Rollback Playbook');
    expect(node?.params).not.toHaveProperty('flow_id');
  });

  test('a flow_id reference still writes back a flow_id', async ({ page }) => {
    let saved: SavedFlowRequest | null = null;
    const handlerPanel = await openNestedChildHandler(
      page,
      { flow_id: mockData.flows.postChangeVerification.id },
      (request) => {
        saved = request;
      },
    );

    const flowSelect = handlerPanel.getByRole('combobox').first();
    await expect(flowSelect).toContainText(CHILD_FLOW_NAME);
    await expect(handlerPanel.getByText(/Referenced by name/)).toHaveCount(0);

    await flowSelect.click();
    await page.getByRole('option', { name: 'Rollback Playbook' }).click();
    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect.poll(() => saved !== null, { timeout: 10000 }).toBe(true);

    const node = (saved as SavedFlowRequest | null)?.graph?.nodes?.find(
      (candidate) => candidate.id === 'nested-child',
    );
    expect(node?.params?.flow_id).toBe(OTHER_CHILD.id);
    expect(node?.params).not.toHaveProperty('flow_name');
  });

  test('a repository file child field takes a picked file as its literal', async ({ page }) => {
    const repository = 'Internal object storage';
    let saved: SavedFlowRequest | null = null;
    const handlerPanel = await openNestedChildHandler(
      page,
      { flow_name: CHILD_FLOW_NAME },
      (request) => {
        saved = request;
      },
      {
        fw: {
          type: 'files.repository_file',
          label: 'Firmware',
          required: false,
          multiple: false,
          routes_to: 'inputs',
          config: { multiple: false, folder: 'firmware' },
          default_value: { repository, path: 'firmware/old.bin' },
        },
      },
      {},
      [
        createStoredFile({
          id: 'file-fw',
          filename: 'cat9k.bin',
          folder_path: 'firmware',
        }),
      ],
    );

    await expect(
      handlerPanel.getByText(`Child default: ${repository}: firmware/old.bin`),
    ).toBeVisible();
    await handlerPanel.getByRole('button', { name: 'Literal', exact: true }).click();
    // The literal starts from the child default, shown as a file, not as text.
    await expect(
      handlerPanel.getByRole('button', { name: `Remove ${repository}: firmware/old.bin` }),
    ).toBeVisible();

    await handlerPanel
      .getByRole('button', { name: 'Browse File Repositories for Firmware' })
      .click();
    const dialog = page.getByRole('dialog', { name: 'Browse File Repositories' });
    await dialog.getByRole('checkbox', { name: 'Select cat9k.bin' }).click();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();
    await expect(handlerPanel.getByText(`${repository}: firmware/cat9k.bin`)).toBeVisible();

    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect.poll(() => saved !== null, { timeout: 10000 }).toBe(true);
    const node = (saved as SavedFlowRequest | null)?.graph?.nodes?.find(
      (candidate) => candidate.id === 'nested-child',
    );
    expect(node?.params?.field_mappings).toHaveProperty('fw', {
      mode: 'literal',
      value: { repository, path: 'firmware/cat9k.bin' },
    });
  });

  test('a flow without targets cannot map a child target from a parent target', async ({
    page,
  }) => {
    const handlerPanel = await openNestedChildHandler(
      page,
      { flow_name: CHILD_FLOW_NAME },
      undefined,
      CHILD_TARGET_FIELDS,
    );

    await expect(handlerPanel.getByText('converge_targets', { exact: true })).toBeVisible();
    await expect(
      handlerPanel.getByRole('button', { name: 'Map from parent target' }),
    ).toBeDisabled();
    await expect(handlerPanel.getByText('This flow has no targets to map from.')).toBeVisible();
    // An empty child default is named in the row, not only by the preview error.
    await expect(
      handlerPanel.getByText('The child flow has no default targets for this field.'),
    ).toBeVisible();
  });

  test('a parent target mapping with no parent target keeps the child form editable', async ({
    page,
  }) => {
    let saved: SavedFlowRequest | null = null;
    const handlerPanel = await openNestedChildHandler(
      page,
      {
        flow_name: CHILD_FLOW_NAME,
        target_mappings: { converge_targets: { mode: 'parent_role' } },
      },
      (request) => {
        saved = request;
      },
      CHILD_TARGET_FIELDS,
    );

    // It used to be a shape error that hid the whole child form, including the
    // buttons that undo it.
    await expect(handlerPanel.getByText('Run Flow mapping must be reconfigured.')).toHaveCount(0);
    await expect(
      handlerPanel.getByText(
        'This flow has no targets to map from. Use the child default or None.',
      ),
    ).toBeVisible();

    await handlerPanel.getByRole('button', { name: 'Use child default' }).click();
    await expect(
      handlerPanel.getByText(
        'This flow has no targets to map from. Use the child default or None.',
      ),
    ).toHaveCount(0);

    await page.getByRole('button', { name: 'Save Draft' }).click();
    await expect.poll(() => saved !== null, { timeout: 10000 }).toBe(true);
    const node = (saved as SavedFlowRequest | null)?.graph?.nodes?.find(
      (candidate) => candidate.id === 'nested-child',
    );
    expect(node?.params?.target_mappings).toEqual({ converge_targets: { mode: 'child_default' } });
  });

  test('a parent target mapping naming a removed parent target is called out', async ({ page }) => {
    const handlerPanel = await openNestedChildHandler(
      page,
      {
        flow_name: CHILD_FLOW_NAME,
        target_mappings: {
          converge_targets: { mode: 'parent_role', parent_role_id: 'removed_role' },
        },
      },
      undefined,
      CHILD_TARGET_FIELDS,
      {
        routers: {
          label: 'Routers',
          required: true,
          multiple: true,
          routes_to: 'related_targets',
          role: 'site_routers',
        },
      },
    );

    await expect(
      handlerPanel.getByText('Parent target "removed_role" is not a target of this flow.', {
        exact: false,
      }),
    ).toBeVisible();

    // Picking one of the flow's current targets clears it. The stale value
    // matches no option, so the picker shows no text: it is the panel's last
    // combobox, after the child Flow picker.
    await handlerPanel.getByRole('combobox').last().click();
    await page.getByRole('option', { name: 'site_routers' }).click();
    await expect(handlerPanel.getByText(/is not a target of this flow/)).toHaveCount(0);
  });

  test.describe('a child field whose condition reads several fields', () => {
    const HIDDEN = 'Hidden by child logic';
    const text = (label: string) => ({ label, required: false, routes_to: 'inputs' });
    const group = (combinator: 'AND' | 'OR', second: Record<string, unknown>) => ({
      field_id: '',
      operator: 'truthy',
      combinator,
      conditions: [{ field_id: 'platform', operator: 'eq', value: 'cat9k' }, second],
    });
    const modeIsUpgrade = { field_id: 'mode', operator: 'eq', value: 'upgrade' };
    const literal = (value: string) => ({ mode: 'literal', value });

    async function hiddenCount(
      page: Page,
      combinator: 'AND' | 'OR',
      platform: string,
      modeMapping: Record<string, unknown>,
    ) {
      const panel = await openNestedChildHandler(
        page,
        {
          flow_name: CHILD_FLOW_NAME,
          field_mappings: { platform: literal(platform), mode: modeMapping },
        },
        undefined,
        {
          platform: text('Platform'),
          mode: text('Mode'),
          image: { ...text('Image name'), visible_when: group(combinator, modeIsUpgrade) },
        },
      );
      await expect(panel.getByText('Image name', { exact: true })).toBeVisible();
      return panel.getByText(HIDDEN);
    }

    test('a template in the second field leaves the answer to the run', async ({ page }) => {
      // The first field alone would hide it; the template is only known later.
      const hidden = await hiddenCount(page, 'AND', 'nexus', {
        mode: 'template',
        value: '{{ inputs.mode }}',
      });
      await expect(hidden).toHaveCount(0);
    });

    test('with fixed values all must hold for AND', async ({ page }) => {
      await expect(await hiddenCount(page, 'AND', 'cat9k', literal('audit'))).toHaveCount(1);
    });

    test('with fixed values AND shows the field when both hold', async ({ page }) => {
      await expect(await hiddenCount(page, 'AND', 'cat9k', literal('upgrade'))).toHaveCount(0);
    });

    test('with fixed values any is enough for OR', async ({ page }) => {
      await expect(await hiddenCount(page, 'OR', 'nexus', literal('upgrade'))).toHaveCount(0);
    });

    test('with fixed values OR hides the field when none hold', async ({ page }) => {
      await expect(await hiddenCount(page, 'OR', 'nexus', literal('audit'))).toHaveCount(1);
    });

    test('a target mapped from the parent in the second place also waits for the run', async ({
      page,
    }) => {
      const childFields = {
        platform: text('Platform'),
        ...CHILD_TARGET_FIELDS,
        image: {
          ...text('Image name'),
          visible_when: group('AND', { field_id: 'targets', operator: 'truthy' }),
        },
      };
      const parentFields = {
        routers: {
          label: 'Routers',
          required: true,
          multiple: true,
          routes_to: 'related_targets',
          role: 'site_routers',
        },
      };
      const panel = await openNestedChildHandler(
        page,
        {
          flow_name: CHILD_FLOW_NAME,
          field_mappings: { platform: literal('nexus') },
          target_mappings: {
            converge_targets: { mode: 'parent_role', parent_role_id: 'site_routers' },
          },
        },
        undefined,
        childFields,
        parentFields,
      );
      await expect(panel.getByText('Image name', { exact: true })).toBeVisible();
      await expect(panel.getByText(HIDDEN)).toHaveCount(0);

      // Back on the child default the group is worked out again: the platform
      // does not match and the child has no default targets.
      // Each row has this button; the target's row is the second of three.
      await panel.getByRole('button', { name: 'Use child default' }).nth(1).click();
      await expect(panel.getByText(HIDDEN)).toHaveCount(1);
    });
  });
});
