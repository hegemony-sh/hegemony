// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import {
  expandHandlerAdvanced,
  getGraphEditorRegion,
  openStepHandlerTab,
  openStepSection,
} from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';
import stepHandlerTypesFixture from './fixtures/step-handler-types.json' with { type: 'json' };

interface FlowAttachmentFixture {
  id: string;
  flow_id: string;
  filename: string;
  size_bytes: number;
  content_hash: string;
  created_at: string;
  created_by: string;
}

/**
 * Helper: open the flow editor for a flow that has a container step node.
 * Mocks the flow detail API to return a graph with an actions.run_container step.
 */
async function openContainerFlowEditor(
  page: Page,
  containerParams: Record<string, unknown> = {},
  attachments: FlowAttachmentFixture[] = [],
  flowExecutionAffinity: 'distributed' | 'shared' | 'explicit' = 'distributed',
  prepStepOverrides: Record<string, unknown> = {},
  containerStepOverrides: Record<string, unknown> = {},
) {
  await setupApiMocks(page);
  const prepStepParams = {
    commands: ['echo prep'],
    ...(prepStepOverrides.params as Record<string, unknown> | undefined),
  };

  // Mock flow detail with a container step (explicit endpoint only)
  await page.route(
    /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
    async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          ...mockData.flows.preChangeChecks,
          definition_json: {
            execution_affinity: flowExecutionAffinity,
            graph: {
              nodes: [
                {
                  id: 'start_1',
                  type: 'start',
                  name: 'Start',
                  position_x: 100,
                  position_y: 100,
                },
                {
                  id: 'prep-step',
                  type: 'step',
                  name: 'Prepare Inputs',
                  tags: { phase: 'PREPARE', kind: 'ACTION' },
                  handler: 'netcli.collect_evidence',
                  position_x: 100,
                  position_y: 220,
                  ...prepStepOverrides,
                  params: prepStepParams,
                },
                {
                  id: 'container-step',
                  type: 'step',
                  name: 'Run Container',
                  tags: { phase: 'IMPLEMENTATION', kind: 'ACTION' },
                  handler: 'container.run',
                  params: {
                    image: 'python:3.12-slim',
                    command: ['echo hello'],
                    timeout_seconds: 300,
                    env: { MY_VAR: 'value' },
                    ...containerParams,
                  },
                  position_x: 100,
                  position_y: 360,
                  ...containerStepOverrides,
                },
                {
                  id: 'terminal_success',
                  type: 'terminal',
                  name: 'End',
                  position_x: 100,
                  position_y: 520,
                },
              ],
              edges: [
                {
                  id: 'e1',
                  source: 'start_1',
                  target: 'prep-step',
                  source_outcome: 'start',
                },
                {
                  id: 'e2',
                  source: 'prep-step',
                  target: 'container-step',
                  source_outcome: 'success',
                },
                {
                  id: 'e3',
                  source: 'container-step',
                  target: 'terminal_success',
                  source_outcome: 'success',
                },
              ],
            },
          },
        }),
      });
    },
  );

  // Mock flow versioning endpoint explicitly
  await page.route('**/api/flows/*/versioning-info', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        committed_version: 1,
        draft_hash: 'mock-flow-hash',
        committed_hash: 'mock-flow-hash',
        draft_updated_at: new Date().toISOString(),
        is_dirty: false,
      }),
    });
  });

  // Mock flow attachments endpoint
  await page.route('**/api/flows/*/attachments', async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: attachments });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      await route.fulfill({
        status: 201,
        json: {
          id: 'att-new-1',
          flow_id: 'flow-1',
          filename: body.filename,
          size_bytes: body.content.length,
          content_hash: 'abc123',
          created_at: new Date().toISOString(),
          created_by: 'dev',
        },
      });
    } else {
      await route.fallback();
    }
  });

  // Navigate directly to the flow editor.
  await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
  await page.waitForURL('**/flows/*/edit');

  // Wait for editor to load
  await expect(page.getByRole('tab', { name: 'Graph' })).toBeVisible({ timeout: 30000 });
  await expect(page.getByRole('application')).toBeVisible({ timeout: 30000 });
  await expect(page.getByText('Run Container').first()).toBeVisible({ timeout: 30000 });
}

async function openContainerStepEditor(page: Page) {
  // Select the step node so node actions become available, then open editor panel.
  const containerNode = page.getByRole('application').getByText('Run Container').first();
  await expect(containerNode).toBeVisible({ timeout: 15000 });
  await containerNode.click({ force: true });
  await page.getByRole('button', { name: 'Edit node' }).click();
  await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible({ timeout: 5000 });
}

async function openFlowSettingsPanel(page: Page) {
  await page.getByRole('tab', { name: 'Settings' }).click();
  // The settings tab always renders the "General" section toggle.
  await expect(page.getByRole('button', { name: 'General' })).toBeVisible({ timeout: 5000 });
}

test.describe('Legacy SSH opt-in', () => {
  test('the setting is off and links to exactly what it allows', async ({ page }) => {
    await openContainerFlowEditor(page);
    const prepNode = page.getByRole('application').getByText('Prepare Inputs').first();
    await prepNode.click({ force: true });
    await page.getByRole('button', { name: 'Edit node' }).click();
    await openStepHandlerTab(page);

    const handler = page.getByRole('region', { name: 'Handler', exact: true });
    const setting = handler.getByRole('radiogroup', { name: 'Allow legacy SSH algorithms' });
    await expect(setting.getByRole('radio', { name: 'No' })).toBeChecked();

    await handler.getByRole('button', { name: 'What does this allow?' }).click();
    const help = page.getByRole('dialog');
    await expect(help.getByRole('heading', { name: 'Legacy SSH Algorithms' })).toBeVisible({
      timeout: 15000,
    });
    await expect(help.getByText('Host keys are still checked.')).toBeVisible();
    await expect(help.getByRole('heading', { name: 'Netmiko transport' })).toBeVisible();
  });
});

test.describe('Answers to the questions a CLI command asks', () => {
  /** netcli.execute's schema with the `prompts` field the step plugins add. */
  async function withPromptsField(page: Page) {
    const catalog = structuredClone(stepHandlerTypesFixture) as {
      items: Array<{ handler_id: string; config_schema: { properties: Record<string, unknown> } }>;
    };
    const execute = catalog.items.find((item) => item.handler_id === 'netcli.execute');
    if (!execute) throw new Error('netcli.execute is missing from the handler fixture');
    execute.config_schema.properties.prompts = {
      type: 'array',
      title: 'Answers to questions',
      description: 'Questions a command may ask, and what to answer.',
      items: { type: 'object' },
      x_widget: 'cli-prompts',
    };
    await page.route('**/api/flows/step-handler-types', (route) =>
      route.fulfill({ status: 200, json: catalog }),
    );
  }

  test('the editor shows each answer as a row and edits the list', async ({ page }) => {
    await openContainerFlowEditor(page, {}, [], 'distributed', {
      handler: 'netcli.execute',
      params: {
        commands: ['delete flash:old.bin'],
        prompts: [
          { command: '^delete ', expect: 'Delete filename \\[.*\\]\\?', answer: '' },
          { command: '^delete ', expect: '\\[confirm\\]', answer: 'y', repeat: true },
        ],
      },
    });
    await withPromptsField(page);
    await page.reload();
    const prepNode = page.getByRole('application').getByText('Prepare Inputs').first();
    await prepNode.click({ force: true });
    await page.getByRole('button', { name: 'Edit node' }).click();
    await openStepHandlerTab(page);
    const handler = page.getByRole('region', { name: 'Handler', exact: true });

    // The saved entries, one row each, never as "[object Object]" text.
    await expect(handler.getByText('[object Object]')).toHaveCount(0);
    const second = handler.getByRole('group', { name: 'Answer 2' });
    // Each box is captioned, so a filled row still says what each box holds.
    for (const caption of ['Command pattern', 'Question', 'Answer']) {
      await expect(second.getByText(caption, { exact: true })).toBeVisible();
    }
    await expect(second.getByLabel('Question of answer 2')).toHaveValue('\\[confirm\\]');
    await expect(second.getByLabel('Answer 2 text')).toHaveValue('y');
    await expect(second.getByRole('checkbox', { name: 'Answer 2 every time' })).toBeChecked();
    await expect(
      handler.getByRole('group', { name: 'Answer 1' }).getByLabel('Command pattern of answer 1'),
    ).toHaveValue('^delete ');

    // Add a row, fill it, then remove the first.
    await handler.getByRole('button', { name: 'Add Answer' }).click();
    const third = handler.getByRole('group', { name: 'Answer 3' });
    await third.getByLabel('Question of answer 3').fill('Proceed\\?');
    await expect(third.getByLabel('Question of answer 3')).toHaveValue('Proceed\\?');
    await handler.getByRole('button', { name: 'Remove answer 1' }).click();
    await expect(handler.getByRole('group', { name: /^Answer \d$/ })).toHaveCount(2);
    await expect(
      handler.getByRole('group', { name: 'Answer 1' }).getByLabel('Question of answer 1'),
    ).toHaveValue('\\[confirm\\]');
  });
});

test.describe('Git sources picker', () => {
  /** container.run's schema with the `sources` field the step plugins add. */
  async function withSourcesField(page: Page) {
    const catalog = structuredClone(stepHandlerTypesFixture) as {
      items: Array<{ handler_id: string; config_schema: { properties: Record<string, unknown> } }>;
    };
    const run = catalog.items.find((item) => item.handler_id === 'container.run');
    if (!run) throw new Error('container.run is missing from the handler fixture');
    run.config_schema.properties.sources = {
      type: 'array',
      title: 'Git sources',
      description: 'Folders of registered Git repositories, copied read-only into the container.',
      items: { type: 'object' },
      x_widget: 'git-sources',
      x_advanced: true,
      x_col_span: 2,
    };
    await page.route('**/api/flows/step-handler-types', (route) =>
      route.fulfill({ status: 200, json: catalog }),
    );
  }

  test('each source is a row, and a repository that is gone stays named', async ({ page }) => {
    await openContainerFlowEditor(page, {
      sources: [
        { kind: 'git', repository: 'Infra Configs', ref: 'main', path: 'ansible' },
        { kind: 'git', repository: 'retired-repo' },
      ],
    });
    await withSourcesField(page);
    await page.reload();
    await openContainerStepEditor(page);
    await expandHandlerAdvanced(page);
    const handler = page.getByRole('region', { name: 'Handler', exact: true });

    await expect(handler.getByText('[object Object]')).toHaveCount(0);
    await expect(handler.getByLabel('Repository for source 1')).toHaveText('Infra Configs');
    await expect(handler.getByLabel('Ref for source 1')).toHaveValue('main');
    await expect(handler.getByLabel('Folder for source 1')).toHaveValue('ansible');
    // A blank mount shows where the step will find the folder.
    await expect(handler.getByLabel('Mount for source 1')).toHaveAttribute(
      'placeholder',
      '/sources/Infra Configs',
    );
    await expect(handler.getByLabel('Repository for source 2')).toHaveText(
      'retired-repo (not found)',
    );

    // Add a row, pick a repository, then remove the first.
    await handler.getByRole('button', { name: 'Add source' }).click();
    await handler.getByLabel('Repository for source 3').click();
    await page.getByRole('option', { name: 'Lab Backups' }).click();
    await handler.getByLabel('Mount for source 3').fill('/work/backups');
    await expect(handler.getByLabel('Mount for source 3')).toHaveValue('/work/backups');
    await handler.getByRole('button', { name: 'Remove source Infra Configs' }).click();
    await expect(handler.getByLabel('Repository for source 1')).toHaveText(
      'retired-repo (not found)',
    );
    await expect(handler.getByLabel('Repository for source 2')).toHaveText('Lab Backups');
    await expect(handler.getByLabel('Repository for source 3')).toHaveCount(0);
  });

  test('a File Repository source keeps its kind and says how the step takes it', async ({
    page,
  }) => {
    await openContainerFlowEditor(page, {
      sources: [
        { kind: 'file', repository: 'Golden Artifacts', path: 'ios', delivery: 'link' },
        { kind: 'git', repository: 'Infra Configs' },
      ],
    });
    await withSourcesField(page);
    await page.reload();
    await openContainerStepEditor(page);
    await expandHandlerAdvanced(page);
    const handler = page.getByRole('region', { name: 'Handler', exact: true });

    await expect(handler.getByLabel('Type of source 1')).toHaveText('File Repository');
    await expect(handler.getByLabel('Repository for source 1')).toHaveText('Golden Artifacts');
    await expect(handler.getByLabel('Delivery for source 1')).toHaveText('Download links');
    // A File Repository has no ref; a Git source still does.
    await expect(handler.getByLabel('Ref for source 1')).toHaveCount(0);
    await expect(handler.getByLabel('Ref for source 2')).toBeVisible();

    // Editing a file source keeps it one.
    await handler.getByLabel('Folder for source 1').fill('ios/17.9');
    await expect(handler.getByLabel('Type of source 1')).toHaveText('File Repository');
    await expect(handler.getByLabel('Delivery for source 1')).toHaveText('Download links');
    await handler.getByLabel('Delivery for source 1').click();
    await page.getByRole('option', { name: 'Copy' }).click();
    await expect(handler.getByLabel('Delivery for source 1')).toHaveText('Copy');

    // Switching a Git source to a File Repository picks one of those, and keeps its folder.
    await handler.getByLabel('Folder for source 2').fill('configs');
    await handler.getByLabel('Type of source 2').click();
    await page.getByRole('option', { name: 'File Repository' }).click();
    await expect(handler.getByLabel('Repository for source 2')).toHaveText('Golden Artifacts');
    await expect(handler.getByLabel('Folder for source 2')).toHaveValue('configs');
    await expect(handler.getByLabel('Delivery for source 2')).toHaveText('Copy');
  });

  test('a failed repository list says so and retries', async ({ page }) => {
    await openContainerFlowEditor(page);
    await withSourcesField(page);
    let fail = true;
    // Both lists fail, so there is nothing to pick until a retry.
    await page.route(/\/api\/(git|file)-repositories(\?.*)?$/, async (route) => {
      if (fail) {
        await route.fulfill({ status: 500, json: { detail: 'boom' } });
        return;
      }
      await route.fallback();
    });
    await page.reload();
    await openContainerStepEditor(page);
    await expandHandlerAdvanced(page);
    const handler = page.getByRole('region', { name: 'Handler', exact: true });

    await expect(handler.getByText('Could not load Git repositories.')).toBeVisible({
      timeout: 15000,
    });
    // No row can be added while there is nothing to pick.
    await expect(handler.getByRole('button', { name: 'Add source' })).toBeDisabled();
    await expect(handler.getByText('Could not load File Repositories.')).toBeVisible();
    fail = false;
    await handler.getByRole('button', { name: 'Retry loading Git repositories' }).click();
    await handler.getByRole('button', { name: 'Retry loading File Repositories' }).click();
    await expect(handler.getByText('Could not load Git repositories.')).toBeHidden();
    await expect(handler.getByText('Could not load File Repositories.')).toBeHidden();
    await expect(handler.getByText(/No sources\. Click "Add source"/)).toBeVisible();
    await expect(handler.getByRole('button', { name: 'Add source' })).toBeEnabled();
  });
});

test.describe('Container Handler @smoke', () => {
  test('container step node renders in flow editor', async ({ page }) => {
    await openContainerFlowEditor(page);

    // The container step node should be visible on the canvas
    await expect(page.getByRole('application').getByText('Run Container').first()).toBeVisible({
      timeout: 15000,
    });
  });

  test('selecting container step shows handler fields', async ({ page }) => {
    await openContainerFlowEditor(page);

    // Open node editor panel for the container step
    await openContainerStepEditor(page);
    await expect(
      getGraphEditorRegion(page)
        .getByRole('region', { name: 'Handler', exact: true })
        .getByRole('button', { name: /^Handler \*/ }),
    ).toBeVisible({ timeout: 5000 });
    await openStepHandlerTab(page);

    // The node editor panel should show handler-specific fields
    await expect(page.getByLabel(/Docker Image/i)).toBeVisible({ timeout: 5000 });
    await expect(page.getByLabel(/Entrypoint override/i)).toBeVisible({ timeout: 5000 });
    // A field's help waits behind its Help link.
    await page.getByTestId('step-field-entrypoint').getByRole('button', { name: 'Help' }).click();
    await expect(
      page.getByText(/Optional Docker --entrypoint\. Leave empty to use the image entrypoint/i),
    ).toBeVisible();
  });

  test('the handler card asks for a handler when none is selected', async ({ page }) => {
    await openContainerFlowEditor(
      page,
      {},
      [],
      'distributed',
      {},
      { handler: undefined, params: undefined },
    );

    // A step without a handler opens straight into the handler browser, which
    // hides the editor behind it until it closes.
    await page.getByRole('application').getByText('Run Container').first().click({ force: true });
    await page.getByRole('button', { name: 'Edit node' }).click();
    const handlerBrowser = page.getByRole('dialog', { name: 'Choose a handler' });
    await expect(handlerBrowser).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(handlerBrowser).toBeHidden();
    await expect(page.getByRole('heading', { name: /Edit step/i })).toBeVisible();

    await expect(
      getGraphEditorRegion(page)
        .getByRole('region', { name: 'Handler', exact: true })
        .getByRole('button', { name: /^Handler \*/ }),
    ).toBeVisible({ timeout: 5000 });

    await expect(page.locator('#step-handler')).toContainText('Choose a handler…');
    await expect(
      page.getByRole('status').filter({ hasText: '1 required field is empty' }),
    ).toBeVisible();
    await expect(page.getByRole('button', { name: 'Go to Handler' })).toBeVisible();
  });

  test('container step defaults network access to enabled when unset', async ({ page }) => {
    await openContainerFlowEditor(page);
    await openContainerStepEditor(page);
    await expandHandlerAdvanced(page);

    const networkControl = page.getByRole('radiogroup', { name: 'Disable network access' });
    await expect(networkControl.getByRole('radio', { name: 'No' })).toBeChecked();
  });

  test('container step files tab shows runtime filesystem preview', async ({ page }) => {
    await openContainerFlowEditor(
      page,
      {
        working_dir: '/workspace/app',
      },
      [
        {
          id: 'att-1',
          flow_id: mockData.flows.preChangeChecks.id,
          filename: 'scripts/render.sh',
          size_bytes: 18,
          content_hash: 'hash-render',
          created_at: new Date().toISOString(),
          created_by: 'dev',
        },
        {
          id: 'att-2',
          flow_id: mockData.flows.preChangeChecks.id,
          filename: 'templates/main.j2',
          size_bytes: 24,
          content_hash: 'hash-template',
          created_at: new Date().toISOString(),
          created_by: 'dev',
        },
      ],
      'shared',
    );

    // Open node editor panel for the container step
    await openContainerStepEditor(page);
    const graphEditor = getGraphEditorRegion(page);
    await openStepSection(page, 'Files');

    await expect(graphEditor.getByText('Container filesystem view')).toBeVisible({
      timeout: 5000,
    });
    await expect(graphEditor.getByText('/attachments').first()).toBeVisible();
    await expect(graphEditor.getByText('/artifacts').first()).toBeVisible();
    await expect(
      graphEditor.getByRole('button', { name: 'new', exact: true }).first(),
    ).toBeVisible();
    await expect(graphEditor.getByText('/step_outputs').first()).toBeVisible();
    await expect(graphEditor.getByText('/workspace').first()).toBeVisible();
    await expect(graphEditor.getByText('app').first()).toBeVisible();
    await expect(graphEditor.getByText('/shared').first()).toBeVisible();
    await expect(graphEditor.getByText('scripts')).toBeVisible();
    await expect(graphEditor.getByText('render.sh')).toBeVisible();
    await expect(
      graphEditor.getByRole('button', { name: 'prep-step', exact: true }).first(),
    ).toBeVisible();
    await expect(graphEditor.getByText('device_name_echo_prep')).toBeVisible();
    await expect(
      graphEditor.getByRole('button', { name: 'details.json', exact: true }).first(),
    ).toBeVisible();
    await expect(
      graphEditor.getByRole('button', { name: 'status.txt', exact: true }).first(),
    ).toBeVisible();
    await expect(
      graphEditor.getByText(/Files shown with .*device_name.* are per-target previews/i),
    ).toBeVisible();
    await expect(graphEditor.getByText('Files & Mounts')).toBeVisible();
    await expect(graphEditor.getByText(/Step Outputs/i).first()).toBeVisible();
    const fileMountsHelpToggle = graphEditor.getByRole('button', {
      name: /How file mounts work/i,
    });
    await expect(fileMountsHelpToggle).toBeVisible();
    await expect(
      graphEditor.getByText(/full upstream step output object, including status/i),
    ).toHaveCount(0);

    await fileMountsHelpToggle.click();
    await expect(
      graphEditor.getByText(/full upstream step output object, including status/i),
    ).toBeVisible();
    await expect(
      graphEditor.getByText(/Those edits stay local to this container step/i),
    ).toBeVisible();
    await expect(
      graphEditor.getByText(/Write newly generated UTF-8 text files into .*\/artifacts\/new/i),
    ).toBeVisible();
    await expect(
      graphEditor.getByText(/Any new UTF-8 text file written under .*\/artifacts\/new/i),
    ).toBeVisible();
    await expect(graphEditor.getByText(/includes stdout and stderr keys/i)).toBeVisible();

    const stepOutputsField = graphEditor
      .getByText(/Upstream step output snapshots are copied into the container under/i)
      .locator('..');
    await expect(stepOutputsField.getByRole('button', { name: 'All' })).toBeVisible();
    await expect(stepOutputsField.getByRole('button', { name: 'None' })).toBeVisible();

    await stepOutputsField.getByRole('button', { name: 'None' }).click();
    await expect(
      graphEditor.getByRole('button', { name: 'details.json', exact: true }),
    ).toHaveCount(0);

    await stepOutputsField.getByRole('checkbox').first().click();
    await expect(
      graphEditor.getByRole('button', { name: 'details.json', exact: true }),
    ).toBeVisible();

    // Legacy inline file editing should not be shown here.
    await expect(page.getByText('Inline Files', { exact: true })).toHaveCount(0);
  });

  test('container step files tab honors shared workspace mount path override', async ({ page }) => {
    await openContainerFlowEditor(
      page,
      {
        shared_path: '/mnt/shared-run',
      },
      [],
      'shared',
    );

    await openContainerStepEditor(page);
    const graphEditor = getGraphEditorRegion(page);
    await openStepSection(page, 'Files');

    await expect(graphEditor.getByText('/mnt').first()).toBeVisible();
    await expect(
      graphEditor.getByRole('button', { name: 'shared-run', exact: true }).first(),
    ).toBeVisible();
    await expect(graphEditor.getByText('/mnt/shared-run mounted')).toBeVisible();
    await graphEditor.getByRole('button', { name: /How file mounts work/i }).click();
    await expect(
      graphEditor.getByText(/Shared run data is mounted at .*\/mnt\/shared-run/i),
    ).toBeVisible();
  });

  test('container step files tab honors new artifacts upload path override', async ({ page }) => {
    await openContainerFlowEditor(page, {
      artifacts_path: '/not_artifacts',
      new_artifacts_path: '/not_artifacts/not_new',
    });

    await openContainerStepEditor(page);
    const graphEditor = getGraphEditorRegion(page);
    await openStepSection(page, 'Files');

    await expect(graphEditor.getByText('/not_artifacts').first()).toBeVisible();
    await expect(
      graphEditor.getByRole('button', { name: 'not_new', exact: true }).first(),
    ).toBeVisible();

    await graphEditor.getByRole('button', { name: /How file mounts work/i }).click();
    await expect(
      graphEditor.getByText(/harvested only from .*\/not_artifacts\/not_new/i),
    ).toBeVisible();
    await expect(graphEditor.getByText(/written under .*\/not_artifacts\/not_new/i)).toBeVisible();
  });

  test('container step files tab previews deterministic upstream artifact filenames', async ({
    page,
  }) => {
    await openContainerFlowEditor(page, {}, [], 'distributed', {
      name: 'Prepare Container Output',
      handler: 'container.run',
      params: {
        image: 'alpine:3.20',
        command: ['echo prep'],
      },
    });

    await openContainerStepEditor(page);
    const graphEditor = getGraphEditorRegion(page);
    await openStepSection(page, 'Files');

    await expect(graphEditor.getByText('/artifacts').first()).toBeVisible();
    await expect(graphEditor.getByText('container_output_prep-step')).toBeVisible();
  });

  test('container step files tab lets users copy full paths from tree items', async ({ page }) => {
    await page.addInitScript(() => {
      let copiedText = '';

      Object.defineProperty(window, 'isSecureContext', {
        configurable: true,
        value: true,
      });

      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async (text: string) => {
            copiedText = text;
            (window as typeof window & { __copiedPath?: string }).__copiedPath = text;
          },
          readText: async () => copiedText,
        },
      });

      document.execCommand = ((command: string) => {
        if (command !== 'copy') {
          return false;
        }

        const activeElement = document.activeElement;
        const selectedValue =
          activeElement instanceof HTMLTextAreaElement ? activeElement.value : copiedText;
        copiedText = selectedValue;
        (window as typeof window & { __copiedPath?: string }).__copiedPath = selectedValue;
        return true;
      }) as typeof document.execCommand;
    });

    await openContainerFlowEditor(page, {}, [
      {
        id: 'att-1',
        flow_id: mockData.flows.preChangeChecks.id,
        filename: 'scripts/render.sh',
        size_bytes: 18,
        content_hash: 'hash-render',
        created_at: new Date().toISOString(),
        created_by: 'dev',
      },
    ]);

    await openContainerStepEditor(page);
    const graphEditor = getGraphEditorRegion(page);
    await openStepSection(page, 'Files');

    const renderFileRow = graphEditor.getByRole('button', { name: 'render.sh', exact: true });
    await renderFileRow.hover();

    const copyButton = graphEditor.getByRole('button', {
      name: 'Copy path /attachments/scripts/render.sh',
    });

    await expect(copyButton).toBeVisible();
    await copyButton.click();
    await expect
      .poll(() =>
        page.evaluate(
          () => (window as typeof window & { __copiedPath?: string }).__copiedPath ?? null,
        ),
      )
      .toBe('/attachments/scripts/render.sh');
  });

  test('toggle disable network access does not jump editor scroll', async ({ page }) => {
    await openContainerFlowEditor(page, { network_disabled: true });
    await openContainerStepEditor(page);
    await expandHandlerAdvanced(page);

    const panelScroller = page.locator('div.flex-1.overflow-y-auto').first();
    const networkControl = page.getByRole('radiogroup', { name: 'Disable network access' });

    // Bring the control into view first so click-induced auto-scrolling to target does not
    // affect the regression signal.
    await networkControl.scrollIntoViewIfNeeded();
    const before = await panelScroller.evaluate((el) => el.scrollTop);

    await networkControl.getByRole('radio', { name: 'No' }).click();
    const after = await panelScroller.evaluate((el) => el.scrollTop);

    expect(after).toBeLessThanOrEqual(before + 5);
  });
});

// container.run takes no targets, but roles a step carries are saved and fill
// {{ device }} and {{ devices }} in its settings. The panel shows them so they
// can be removed, and offers no way to add one.
test.describe('Container step role targets', () => {
  const role = (name: string) => ({ type: 'role', role: name });
  const ROLE_TARGETS = { target_selectors: [role('core'), role('edge')] };
  const NOTE =
    'This step type does not use targets, but they still fill {{ device }} and {{ devices }} in its settings.';

  test('the editor lists the roles the step carries and removes them', async ({ page }) => {
    await openContainerFlowEditor(page, {}, [], 'distributed', {}, ROLE_TARGETS);
    await openContainerStepEditor(page);
    await openStepHandlerTab(page);
    const handlerPanel = getGraphEditorRegion(page).getByRole('region', {
      name: 'Handler',
      exact: true,
    });
    const removeButtons = handlerPanel.getByRole('button', { name: /^Remove target / });

    await expect(handlerPanel.getByText(NOTE)).toBeVisible();
    await expect(removeButtons).toHaveCount(2);
    // Not the target picker, which would offer the form's roles to add.
    await expect(handlerPanel.getByText(/No targets defined/)).toHaveCount(0);

    await handlerPanel.getByRole('button', { name: 'Remove target core' }).click();
    await expect(removeButtons).toHaveCount(1);
    await expect(handlerPanel.getByRole('button', { name: 'Remove target edge' })).toBeVisible();

    // The last one gone, the step has no targets and the field goes too.
    await handlerPanel.getByRole('button', { name: 'Remove target edge' }).click();
    await expect(handlerPanel.getByText(NOTE)).toHaveCount(0);
  });

  test('the read-only panel shows the roles the step carries', async ({ page }) => {
    // The editor's API mocks serve the flow detail page as well.
    await openContainerFlowEditor(page, {}, [], 'distributed', {}, ROLE_TARGETS);
    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}`);

    const containerNode = page.getByRole('application').getByText('Run Container').first();
    await expect(containerNode).toBeVisible({ timeout: 15000 });
    await containerNode.click({ force: true });
    await expect(page.getByRole('heading', { name: /Step details/i })).toBeVisible({
      timeout: 5000,
    });
    await openStepHandlerTab(page);
    const handlerPanel = getGraphEditorRegion(page).getByRole('region', {
      name: 'Handler',
      exact: true,
    });

    await expect(handlerPanel.getByText(NOTE)).toBeVisible();
    await expect(handlerPanel.getByText('core', { exact: true })).toBeVisible();
    await expect(handlerPanel.getByText('edge', { exact: true })).toBeVisible();
    await expect(handlerPanel.getByRole('button', { name: /^Remove target / })).toHaveCount(0);
  });
});

test.describe('Flow Settings @smoke', () => {
  test('settings panel does not show attachments section', async ({ page }) => {
    await openContainerFlowEditor(page);

    // Open settings panel
    await openFlowSettingsPanel(page);

    // Attachments moved to Files tab, should not be present in Settings
    await expect(page.getByRole('button', { name: /Attachments/ })).toHaveCount(0);
    await expect(page.getByText(/No files attached\.?/i)).toHaveCount(0);
  });
});

test.describe('Bulk Upload @smoke', () => {
  test('files tab shows upload buttons', async ({ page }) => {
    await openContainerFlowEditor(page);

    // Switch to Files tab
    await page.getByRole('tab', { name: 'Files' }).click();

    // Upload buttons should be visible
    await expect(page.getByRole('button', { name: /Upload(?! Folder)/ })).toBeVisible({
      timeout: 5000,
    });
    await expect(page.getByRole('button', { name: 'Upload Folder' })).toBeVisible({
      timeout: 5000,
    });
  });

  test('bulk upload calls API with overwrite mode', async ({ page }) => {
    // Track bulk API calls
    const bulkCalls: unknown[] = [];

    await openContainerFlowEditor(page);

    // Mock bulk upload endpoint
    await page.route('**/api/flows/*/attachments/bulk', async (route) => {
      const body = route.request().postDataJSON();
      bulkCalls.push(body);
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          results: body.items.map((item: { filename: string }) => ({
            filename: item.filename,
            status: 'created',
            attachment_id: 'att-' + item.filename.replace(/[^a-z0-9]/gi, '-'),
          })),
          created: body.items.length,
          overwritten: 0,
          skipped: 0,
          errors: 0,
        }),
      });
    });

    // Mock the attachments list to return uploaded files after upload
    await page.route('**/api/flows/*/attachments', async (route) => {
      const method = route.request().method();
      if (method === 'GET') {
        await route.fulfill({ status: 200, json: [] });
      } else if (method === 'POST') {
        const body = route.request().postDataJSON();
        await route.fulfill({
          status: 201,
          json: {
            id: 'att-new',
            flow_id: 'flow-1',
            filename: body.filename,
            size_bytes: body.content.length,
            content_hash: 'abc',
            created_at: new Date().toISOString(),
            created_by: 'dev',
          },
        });
      } else {
        await route.fallback();
      }
    });

    // Switch to Files tab
    await page.getByRole('tab', { name: 'Files' }).click();

    // Use file chooser to upload a file
    const fileChooserPromise = page.waitForEvent('filechooser');
    await page.getByRole('button', { name: /Upload(?! Folder)/ }).click();
    const fileChooser = await fileChooserPromise;
    await fileChooser.setFiles({
      name: 'test-file.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('hello world\n'),
    });

    // Wait for upload to complete and verify bulk endpoint was called
    await expect(async () => {
      expect(bulkCalls.length).toBeGreaterThan(0);
    }).toPass({ timeout: 5000 });

    // Verify the bulk request had correct structure
    const lastCall = bulkCalls[0] as { items: { filename: string }[]; on_conflict: string };
    expect(lastCall.items).toHaveLength(1);
    expect(lastCall.items[0].filename).toBe('test-file.txt');
    expect(lastCall.on_conflict).toBe('overwrite');
  });
});

test.describe('Tool Step Files card', () => {
  // tf.plan, tf.apply and ansible.playbook run in a container too: their
  // attachment picker belongs in Files, not among the handler's settings.
  test('a tf.plan step shows its attachments and layout in Files', async ({ page }) => {
    await openContainerFlowEditor(
      page,
      {},
      [],
      'shared',
      {},
      {
        handler: 'tf.plan',
        params: { state_name: 'network-core' },
      },
    );

    await openContainerStepEditor(page);
    const graphEditor = getGraphEditorRegion(page);
    await openStepSection(page, 'Files');

    const layout = graphEditor.getByTestId('tool-step-file-layout');
    await expect(layout).toBeVisible({ timeout: 5000 });
    await expect(layout.getByText('/attachments')).toBeVisible();
    await expect(layout.getByText('/shared/tf/container-step')).toBeVisible();
    await expect(graphEditor.getByText('Files & Mounts')).toBeVisible();
    await expect(
      graphEditor.getByText('This handler does not expose a container filesystem view.'),
    ).toHaveCount(0);

    // Its egress policy has a card of its own, with the rule in its help.
    const network = await openStepSection(page, 'Network');
    await network.getByRole('button', { name: 'Help' }).click();
    await expect(page.getByText(/Narrows the flow's egress policy/)).toBeVisible();
    // tf.plan has no host-access options to conflict with.
    await expect(page.getByText(/Cannot be combined with host-access/)).toHaveCount(0);
  });
});

// The step panel is one column of cards: a bar names the first empty
// required field, a field edited since the last save says what it was, and
// a handler's x_group keyword sets the group titles its settings sit under.
test.describe('Step panel cards', () => {
  test('the problem bar takes you to the first empty required field', async ({ page }) => {
    await openContainerFlowEditor(page, { image: '' });
    await openContainerStepEditor(page);

    const bar = page.getByRole('status').filter({ hasText: '1 required field is empty' });
    await expect(bar).toBeVisible();
    const image = page.getByTestId('step-field-image');
    await expect(image).toHaveAttribute('data-missing', 'true');
    await expect(image.getByText('Required — enter a value')).toBeVisible();

    // Folding the card hides the field; Go to opens it again and focuses the box.
    await page
      .getByRole('region', { name: 'Handler', exact: true })
      .getByRole('button', { name: /^Handler/ })
      .first()
      .click();
    await expect(image).toHaveCount(0);
    await bar.getByRole('button', { name: 'Go to Docker Image' }).click();
    await expect(page.getByLabel(/Docker Image/i)).toBeFocused();

    await page.getByLabel(/Docker Image/i).fill('alpine:3.20');
    await page.getByLabel(/Docker Image/i).blur();
    await expect(bar).toHaveCount(0);
    await expect(image).not.toHaveAttribute('data-missing', 'true');
  });

  test('an edited field says what it was, and Undo puts it back', async ({ page }) => {
    await openContainerFlowEditor(page, { timeout_seconds: 300 });
    await openContainerStepEditor(page);

    const timeout = page.getByTestId('step-field-timeout_seconds');
    await expect(timeout).not.toHaveAttribute('data-edited', 'true');
    await page.getByRole('spinbutton', { name: 'Timeout (seconds)' }).fill('600');
    await page.getByRole('spinbutton', { name: 'Timeout (seconds)' }).blur();

    await expect(timeout).toHaveAttribute('data-edited', 'true');
    await expect(timeout.getByText('was 300')).toBeVisible();
    const handler = page.getByRole('region', { name: 'Handler', exact: true });
    await expect(handler.getByText('1 edited').first()).toBeVisible();

    await timeout.getByRole('button', { name: 'Undo' }).click();
    await expect(page.getByRole('spinbutton', { name: 'Timeout (seconds)' })).toHaveValue('300');
    await expect(timeout).not.toHaveAttribute('data-edited', 'true');
  });

  test('a step timeout edit is marked in the Execution card', async ({ page }) => {
    await openContainerFlowEditor(page);
    await openContainerStepEditor(page);
    const execution = await openStepSection(page, 'Execution');

    // An empty box says what applies instead.
    const box = page.locator('#step-timeout-override');
    await expect(box).toHaveAttribute(
      'placeholder',
      /Handler default|From the flow|At least|Platform/,
    );
    await box.fill('45');
    const frame = page.getByTestId('step-field-timeout');
    await expect(frame).toHaveAttribute('data-edited', 'true');
    await expect(frame.getByText('was empty')).toBeVisible();
    await expect(execution.getByText('1 edited').first()).toBeVisible();
  });

  test('help waits behind its link, and the insert-variable button shows on hover', async ({
    page,
  }) => {
    await openContainerFlowEditor(page);
    await openContainerStepEditor(page);

    const entrypoint = page.getByTestId('step-field-entrypoint');
    const help = /Optional Docker --entrypoint/i;
    await expect(page.getByText(help)).toHaveCount(0);
    await entrypoint.getByRole('button', { name: 'Help' }).click();
    await expect(page.getByText(help)).toBeVisible();
    await page.keyboard.press('Escape');

    const command = page.getByTestId('step-field-command');
    const insert = command.getByRole('button', { name: /^Insert/ }).first();
    await page.getByRole('heading', { name: /Edit step/i }).hover();
    await expect(insert).toHaveCSS('opacity', '0');
    await command.hover();
    await expect(insert).toHaveCSS('opacity', '1');
  });

  test('Undo puts saved mounts back as saved: "none" and the legacy artifact list', async ({
    page,
  }) => {
    await openContainerFlowEditor(page, {
      mounted_step_outputs: [],
      mount_step_artifacts: [{ step: 'prep-step' }],
    });
    await openContainerStepEditor(page);
    await openStepSection(page, 'Files');

    // An empty list means no step outputs; Undo must not turn it into the default.
    const outputs = page.getByTestId('step-field-mounted_step_outputs');
    await expect(outputs.getByText('No step outputs')).toBeVisible();
    await outputs.getByRole('button', { name: 'All', exact: true }).click();
    await expect(outputs).toHaveAttribute('data-edited', 'true');
    await expect(outputs.getByText('was none')).toBeVisible();
    await outputs.getByRole('button', { name: 'Undo' }).click();
    await expect(outputs.getByText('No step outputs')).toBeVisible();
    await expect(outputs).not.toHaveAttribute('data-edited', 'true');

    // Mounts saved only in the legacy list come back from that list.
    const artifacts = page.getByTestId('step-field-mounted_artifacts');
    await expect(artifacts.getByText('1 selected')).toBeVisible();
    await artifacts.getByRole('button', { name: 'None', exact: true }).click();
    await expect(artifacts.getByText('was prep-step')).toBeVisible();
    await artifacts.getByRole('button', { name: 'Undo' }).click();
    await expect(artifacts.getByText('1 selected')).toBeVisible();
    await expect(artifacts).not.toHaveAttribute('data-edited', 'true');
  });

  test('the closed Files card counts an attachment selection of none', async ({ page }) => {
    await openContainerFlowEditor(page, {}, [], 'distributed', {}, { mounted_files: [] });
    await openContainerStepEditor(page);

    // The selection lives on the node, not in params.
    const files = page.getByRole('region', { name: 'Files & mounts', exact: true });
    await expect(files.getByRole('button', { name: /^Files & mounts/ })).toContainText('1 set');
    await expect(files.getByText('Default mounts')).toHaveCount(0);
  });

  test("the Execution summary shows the handler's floor over a shorter timeout", async ({
    page,
  }) => {
    // container.run's own limit (timeout_seconds 300) keeps the step at 360s or more.
    await openContainerFlowEditor(page, {}, [], 'distributed', {}, { policy: { timeout_sec: 30 } });
    await openContainerStepEditor(page);

    const execution = page.getByRole('region', { name: 'Execution', exact: true });
    await expect(execution.getByRole('button', { name: /^Execution/ })).toContainText(
      "Timeout 30s, raised to 360s by the handler's own limit",
    );
  });

  test("a handler's x_group keyword sets the group titles of its settings", async ({ page }) => {
    await openContainerFlowEditor(page);
    const catalog = structuredClone(stepHandlerTypesFixture) as unknown as {
      items: Array<{
        handler_id: string;
        config_schema: { properties: Record<string, Record<string, unknown>> };
      }>;
    };
    const run = catalog.items.find((item) => item.handler_id === 'container.run');
    if (!run) throw new Error('container.run is missing from the handler fixture');
    run.config_schema.properties.image.x_group = 'Image';
    run.config_schema.properties.command.x_group = ' Command ';
    // A blank or non-string group is ignored, so those fields stay under Settings.
    run.config_schema.properties.entrypoint.x_group = '   ';
    run.config_schema.properties.timeout_seconds.x_group = 42;
    run.config_schema.properties.memory.x_empty_text = 'No limit';
    await page.route('**/api/flows/step-handler-types', (route) =>
      route.fulfill({ status: 200, json: catalog }),
    );
    await page.reload();
    await expect(page.getByText('Run Container').first()).toBeVisible({ timeout: 30000 });
    await openContainerStepEditor(page);

    const handler = page.getByRole('region', { name: 'Handler', exact: true });
    for (const title of ['Image', 'Command', 'Settings']) {
      await expect(handler.getByRole('heading', { name: title, level: 4 })).toBeVisible();
    }
    await expect(
      handler.getByRole('region', { name: 'Image' }).getByLabel(/Docker Image/i),
    ).toBeVisible();
    await expect(handler.getByRole('heading', { level: 4 })).toHaveCount(3);
    const settings = handler.getByRole('region', { name: 'Settings' });
    await expect(settings.getByLabel(/Entrypoint override/i)).toBeVisible();
    await expect(settings.getByLabel(/Timeout \(seconds\)/i)).toBeVisible();

    // x_empty_text says what an empty box means; the example moves into the help.
    await expandHandlerAdvanced(page);
    const memory = page.getByTestId('step-field-memory');
    await expect(memory.getByRole('textbox')).toHaveAttribute('placeholder', 'No limit');
    await memory.getByRole('button', { name: 'Help' }).click();
    await expect(page.getByText('Example: 512m')).toBeVisible();
  });
});
