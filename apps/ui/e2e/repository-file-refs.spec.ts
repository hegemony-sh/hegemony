// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * File references (`{repository, path}`): the shared helpers, tested directly,
 * and the download steps' File setting in the step editor, which stores a ref
 * picked in the file repository browser or a template typed by hand.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import type { FlowCreate, StoredFileSummary } from '../src/api/contract';
import {
  conditionFileNames,
  fileFieldLimits,
  fileRefFromStoredFile,
  fileRefRestrictionProblem,
  fileRefValue,
  formatFileRef,
  isFileRef,
  parseExtensions,
  readFileRefs,
} from '../src/lib/fileRefs';
import { conditionFieldIds, evaluateContractCondition } from '../src/lib/validation';
import type { CompiledInterfaceContract } from '../src/api/contract';
import {
  collectContractIssues,
  validateFieldValue,
} from '../src/pages/FlowInterfaceBuilder/validation';
import { formatInputValue } from '../src/lib/maintenanceWindow';
import stepHandlerTypesFixture from './fixtures/step-handler-types.json' with { type: 'json' };
import { getGraphEditorRegion, openStepHandlerTab } from './helpers/graph-editor';
import { setupApiMocks } from './mocks/api';
import { createStoredFile, mockData } from './mocks/factories';

const REPO = 'Internal object storage';

function stored(filename: string, folder?: string): StoredFileSummary {
  return createStoredFile({
    filename,
    folder_path: folder ?? '',
  });
}

test.describe('file ref helpers', () => {
  test('a stored file becomes repository + folder/filename', () => {
    expect(fileRefFromStoredFile(stored('cat9k.bin', 'firmware/iosxe'), REPO)).toEqual({
      repository: REPO,
      path: 'firmware/iosxe/cat9k.bin',
    });
    expect(fileRefFromStoredFile(stored('root.txt'), REPO).path).toBe('root.txt');
    expect(fileRefFromStoredFile(stored('a.bin', '/fw//x/'), REPO).path).toBe('fw/x/a.bin');
  });

  test('refs read from a single ref, a list, or nothing', () => {
    const ref = { repository: REPO, path: 'a.bin' };
    expect(isFileRef(ref)).toBe(true);
    expect(isFileRef({ repository: REPO, path: '' })).toBe(false);
    expect(isFileRef('{{ inputs.fw }}')).toBe(false);
    // Extra keys of a resolved value are dropped.
    expect(readFileRefs({ ...ref, folder: '', filename: 'a.bin' })).toEqual([ref]);
    expect(readFileRefs([ref, 'x', null])).toEqual([ref]);
    expect(readFileRefs(undefined)).toEqual([]);
  });

  test('refs written as JSON text are read, templates are not', () => {
    const ref = { repository: REPO, path: 'a.bin' };
    expect(readFileRefs(JSON.stringify(ref))).toEqual([ref]);
    expect(readFileRefs(` ${JSON.stringify([ref, ref])} `)).toEqual([ref, ref]);
    expect(readFileRefs('{{ inputs.fw }}')).toEqual([]);
    expect(readFileRefs('{"repository": "{{ x }}", "path": "a.bin"}')).toEqual([]);
    expect(readFileRefs('{not json')).toEqual([]);
    expect(readFileRefs('a.bin')).toEqual([]);
  });

  test('a stored value is a list only when the field takes several files', () => {
    const a = { repository: REPO, path: 'a.bin' };
    const b = { repository: REPO, path: 'b.bin' };
    expect(fileRefValue([a, b], true)).toEqual([a, b]);
    expect(fileRefValue([a, b], false)).toEqual(a);
    expect(fileRefValue([], true)).toBeUndefined();
  });

  test('refs read as repository: path', () => {
    const ref = { repository: REPO, path: 'fw/a.bin' };
    expect(formatFileRef(ref)).toBe('Internal object storage: fw/a.bin');
    expect(formatInputValue(ref)).toBe('Internal object storage: fw/a.bin');
    expect(formatInputValue([ref, { repository: 'Other', path: 'b' }])).toBe(
      'Internal object storage: fw/a.bin, Other: b',
    );
    expect(formatInputValue({ a: 1 })).toBe('{"a":1}');
  });

  test('a restriction allows its repository and its folder or below', () => {
    const ref = { repository: REPO, path: 'firmware/iosxe/a.bin' };
    expect(fileRefRestrictionProblem(ref, REPO, 'firmware')).toBeNull();
    expect(fileRefRestrictionProblem(ref, null, '/firmware/iosxe/')).toBeNull();
    // Surrounding whitespace is ignored, as the server ignores it.
    expect(fileRefRestrictionProblem(ref, ` ${REPO} `, ' firmware/iosxe ')).toBeNull();
    expect(fileRefRestrictionProblem(ref, 'Other', null)).toBe(
      'Internal object storage: firmware/iosxe/a.bin is not in the Other repository.',
    );
    // A folder whose name merely starts the same is not below it.
    expect(fileRefRestrictionProblem(ref, null, 'firm')).toMatch(/not in the firm folder/);
    expect(
      fileRefRestrictionProblem({ repository: REPO, path: 'a.bin' }, null, 'firmware'),
    ).not.toBeNull();
  });
});

test.describe('file field limits, rules and conditions', () => {
  const ref = (path: string) => ({ repository: REPO, path });

  test('without subfolders and without a folder only the root is allowed', () => {
    expect(fileRefRestrictionProblem(ref('a.bin'), null, null, false)).toBeNull();
    expect(fileRefRestrictionProblem(ref('x/a.bin'), null, null, false)).toBe(
      `${REPO}: x/a.bin is not in the repository root.`,
    );
    expect(fileRefRestrictionProblem(ref('x/a.bin'), null, null, true)).toBeNull();
  });

  test('without subfolders only the folder itself is allowed', () => {
    expect(fileRefRestrictionProblem(ref('fw/a.bin'), null, 'fw', false)).toBeNull();
    expect(fileRefRestrictionProblem(ref('fw/x/a.bin'), null, 'fw', false)).toBe(
      `${REPO}: fw/x/a.bin is not directly in the fw folder.`,
    );
  });

  test('the folder and repository can come from other fields', () => {
    const config = {
      repository: REPO,
      folder: 'images',
      folder_from: 'platform',
      repository_from: 'repo',
      include_subfolders: false,
    };
    expect(
      fileFieldLimits(config, {
        platform: '/cat9k/',
        repo: 'Golden Artifacts',
      }),
    ).toEqual({
      repository: 'Golden Artifacts',
      folder: 'images/cat9k',
      includeSubfolders: false,
      problem: null,
    });
    // Nothing chosen yet, or a template: the field's own settings apply.
    expect(fileFieldLimits(config, {}).folder).toBe('images');
    expect(fileFieldLimits(config, { platform: '{{ vars.P }}' }).folder).toBe('images');
    expect(fileFieldLimits(config, { platform: ['a', 'b'] }).problem).toBe(
      "The folder comes from field 'platform', which must hold one value, not several.",
    );
    // A multi-select holding one value (or none) still names one folder.
    expect(fileFieldLimits(config, { platform: ['cat9k'] }).folder).toBe('images/cat9k');
    expect(fileFieldLimits(config, { platform: [] }).folder).toBe('images');
    expect(fileFieldLimits(config, { platform: '../etc' }).problem).toMatch(/not a folder path/);
  });

  test('a group of conditions holds when all hold, or any for OR', () => {
    const a = { field_id: 'platform', operator: 'eq', value: 'cat9k' };
    const b = { field_id: 'mode', operator: 'eq', value: 'upgrade' };
    const group = (combinator: 'AND' | 'OR') => ({
      field_id: '',
      operator: 'truthy',
      combinator,
      conditions: [a, b],
    });
    const both = { platform: 'cat9k', mode: 'upgrade' };
    const one = { platform: 'cat9k', mode: 'audit' };
    expect(evaluateContractCondition(group('AND'), both)).toBe(true);
    expect(evaluateContractCondition(group('AND'), one)).toBe(false);
    expect(evaluateContractCondition(group('OR'), one)).toBe(true);
    expect(evaluateContractCondition(group('OR'), { platform: 'x', mode: 'y' })).toBe(false);
    expect(conditionFieldIds(group('AND'))).toEqual(['platform', 'mode']);
    expect(conditionFieldIds(a)).toEqual(['platform']);
  });

  test('a field left empty reads as null in a condition, as on the server', () => {
    const emptyBeta = { field_id: 'beta', operator: 'eq', value: null };
    const group = {
      field_id: '',
      operator: 'truthy',
      combinator: 'AND' as const,
      conditions: [{ field_id: 'alpha', operator: 'truthy' }, emptyBeta],
    };
    // Left out, or sent as null: both are "no value".
    expect(evaluateContractCondition(group, { alpha: 'x' })).toBe(true);
    expect(evaluateContractCondition(group, { alpha: 'x', beta: null })).toBe(true);
    expect(evaluateContractCondition(group, { alpha: 'x', beta: 'set' })).toBe(false);
    expect(evaluateContractCondition(group, { beta: null })).toBe(false);
    expect(evaluateContractCondition({ ...emptyBeta, operator: 'ne' }, {})).toBe(false);
    expect(evaluateContractCondition({ ...emptyBeta, operator: 'ne' }, { beta: 'set' })).toBe(true);
    // A comparison with no value given is against null too, for "in" as well.
    expect(evaluateContractCondition({ field_id: 'beta', operator: 'in' }, {})).toBe(true);
    expect(evaluateContractCondition({ field_id: 'beta', operator: 'not_in' }, {})).toBe(false);
    expect(evaluateContractCondition({ field_id: 'beta', operator: 'in' }, { beta: 'set' })).toBe(
      false,
    );
  });

  test('extensions are read like the server reads them', () => {
    expect(parseExtensions('bin, .PKG  tar.gz;bin')).toEqual(['bin', 'pkg', 'tar.gz']);
    expect(parseExtensions(' , ')).toEqual([]);
  });

  test('a condition reads the picked files names', () => {
    // A submitted `filename` key is ignored: the name comes from the path.
    expect(conditionFileNames([{ ...ref('fw/a.bin'), filename: 'a.txt' }])).toEqual(['a.bin']);
    expect(conditionFileNames([ref('fw/a.bin'), ref('{{ vars.X }}'), 'x/b.pkg'])).toEqual([
      'a.bin',
      'b.pkg',
    ]);
    const holds = (operator: string, value: unknown, source: unknown) =>
      evaluateContractCondition({ field_id: 'fw', operator, value }, { fw: source });
    expect(holds('ext_in', ['bin'], ref('fw/a.BIN'))).toBe(true);
    expect(holds('ext_in', ['bin'], ref('fw/a.txt'))).toBe(false);
    expect(holds('ext_in', ['bin'], undefined)).toBe(false);
    expect(holds('name_matches', '^cat9k_', ref('x/cat9k_17.bin'))).toBe(true);
    expect(holds('name_matches', '^cat9k_', ref('cat9k_dir/isr.bin'))).toBe(false);
    // A pattern that is not safe to run never matches.
    expect(holds('name_matches', '(a+)+$', ref('aaaa'))).toBe(false);
  });

  test('a field shown only because its condition is undecided does not block the run', () => {
    // Required, and visible only when the picked file's name matches a pattern
    // too costly for the browser. The browser shows it but cannot tell whether
    // the server will find it active, so leaving it empty must not disable
    // Start Run.
    const contractFor = (pattern: string) =>
      ({
        sections: [],
        fields: {
          fw: { type: 'repository.file', label: 'Firmware', required: false },
          notes: {
            type: 'core.text',
            label: 'Notes',
            required: true,
            visible_when: {
              field_id: 'fw',
              operator: 'name_matches',
              value: pattern,
            },
          },
        },
      }) as unknown as CompiledInterfaceContract;
    const values = { fw: ref(`x/${'b'.repeat(64)}`) };
    expect(collectContractIssues(contractFor('^a+a+a+a+a+$'), values)).toEqual([]);
    // A condition the browser can decide still applies both ways.
    expect(collectContractIssues(contractFor('^a'), values)).toEqual([]);
    expect(collectContractIssues(contractFor('^b'), values)).toEqual([
      {
        fieldId: 'notes',
        label: 'Notes',
        messages: ['Notes is required.'],
        kind: 'required',
      },
    ]);
  });

  test('a file-name condition too costly to match in the browser does not hide a field', () => {
    // Safe in shape, but each a+ tries every split of the name: the browser
    // cannot decide it, while the server (RE2) can. A hidden field the server
    // requires would block the run, so an undecided condition shows and
    // enables the field, and does not make it required.
    const costly = {
      field_id: 'fw',
      operator: 'name_matches',
      value: '^a+a+a+a+a+$',
    };
    const values = { fw: ref(`x/${'a'.repeat(64)}`) };
    expect(evaluateContractCondition(costly, values)).toBe(true);
    expect(evaluateContractCondition(costly, values, false)).toBe(false);
    // In a group, a decided member still decides: AND with a false member is
    // false, OR with a true member is true.
    const no = { field_id: 'fw', operator: 'ext_in', value: ['pkg'] };
    const yes = { field_id: 'fw', operator: 'truthy' };
    expect(
      evaluateContractCondition(
        {
          field_id: 'fw',
          operator: 'truthy',
          combinator: 'AND',
          conditions: [costly, no],
        },
        values,
      ),
    ).toBe(false);
    expect(
      evaluateContractCondition(
        {
          field_id: 'fw',
          operator: 'truthy',
          combinator: 'OR',
          conditions: [costly, yes],
        },
        values,
        false,
      ),
    ).toBe(true);
  });

  test('the run form checks count, name and extension rules and leaves the rest to the server', () => {
    const config = {
      validations: [
        { id: 'r1', op: 'ext_in', operand: { kind: 'value', value: 'bin' } },
        { id: 'r2', op: 'count_lte', operand: { kind: 'value', value: 1 } },
        { id: 'r3', op: 'size_lte', operand: { kind: 'value', value: 1 } },
        { id: 'r4', op: 'has_md5' },
      ],
    };
    const check = (value: unknown) =>
      validateFieldValue('files.repository_file', config, value, {});
    // A file a template names cannot be checked, so NOT around a name rule
    // does not fail on it (as on the server).
    const notBin = {
      validations: {
        id: 'g',
        combinator: 'NOT',
        children: [{ id: 'r', op: 'ext_in', operand: { kind: 'value', value: 'bin' } }],
      },
    };
    expect(
      validateFieldValue('files.repository_file', notBin, ref('{{ vars.IMAGE }}'), {}),
    ).toEqual([]);
    expect(validateFieldValue('files.repository_file', notBin, ref('fw/a.bin'), {})).toHaveLength(
      1,
    );
    expect(check(ref('fw/a.bin'))).toEqual([]);
    expect(check([ref('fw/a.bin'), ref('fw/b.txt')])).toEqual([
      'Must have the extension .bin (not met by b.txt)',
      'Must pick at most 1 file',
    ]);
  });
});

/** The body of the draft save (`PUT /api/flows/{id}`). */
type SavedFlowRequest = FlowCreate;

/** The handler catalog with shell.file_download's `file` setting as the platform declares it. */
function handlerTypesWithFileSetting(widget = 'repository-file-ref') {
  const catalog = structuredClone(stepHandlerTypesFixture) as {
    items: Array<{
      handler_id: string;
      config_schema: Record<string, unknown>;
    }>;
  };
  const handler = catalog.items.find((item) => item.handler_id === 'shell.file_download');
  if (!handler) throw new Error('shell.file_download missing from the handler fixture');
  const properties = handler.config_schema.properties as Record<string, Record<string, unknown>>;
  properties.file = {
    title: 'File',
    description: 'Pick a file from a file repository, or reference a run-form field.',
    anyOf: [{ type: 'object' }, { type: 'array' }, { type: 'string' }, { type: 'null' }],
    default: null,
    x_widget: widget,
    x_col_span: 2,
    ...(widget === 'repository-file-select' ? { x_multiple: true } : {}),
  };
  return catalog;
}

async function openDownloadStep(
  page: Page,
  params: Record<string, unknown>,
  onSave: (request: SavedFlowRequest) => void,
  { widget, extraFiles = [] }: { widget?: string; extraFiles?: StoredFileSummary[] } = {},
) {
  const flow = {
    ...mockData.flows.preChangeChecks,
    definition_json: {
      graph: {
        nodes: [
          {
            id: 'start_1',
            type: 'start',
            name: 'Start',
            position_x: 100,
            position_y: 200,
          },
          {
            id: 'fetch',
            type: 'step',
            name: 'Fetch Firmware',
            handler: 'shell.file_download',
            params,
            position_x: 100,
            position_y: 320,
          },
          {
            id: 'end',
            type: 'terminal',
            name: 'End',
            position_x: 100,
            position_y: 460,
          },
        ],
        edges: [
          {
            id: 'e1',
            source: 'start_1',
            target: 'fetch',
            source_outcome: 'start',
          },
          {
            id: 'e2',
            source: 'fetch',
            target: 'end',
            source_outcome: 'success',
          },
        ],
      },
    },
  };
  await setupApiMocks(page, {
    storedFiles: [
      createStoredFile({
        id: 'file-fw',
        filename: 'cat9k.bin',
        folder_path: 'firmware',
      }),
      ...extraFiles,
    ],
  });
  await page.route('**/api/flows/step-handler-types', async (route) => {
    await route.fulfill({
      status: 200,
      json: handlerTypesWithFileSetting(widget),
    });
  });
  await page.route('**/api/flows/*/versioning-info', async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        committed_version: 1,
        draft_hash: null,
        committed_hash: 'abc123',
        draft_updated_at: null,
        is_dirty: false,
      },
    });
  });
  await page.route(
    /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
    async (route) => {
      const method = route.request().method();
      if (method === 'PUT') {
        onSave(route.request().postDataJSON() as SavedFlowRequest);
        await route.fulfill({ status: 200, json: flow });
        return;
      }
      if (method !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: flow });
    },
  );

  await page.goto('/flows/flow-1/edit');
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({
    timeout: 15000,
  });
  const node = page.getByRole('application').getByText('Fetch Firmware').first();
  await expect(node).toBeVisible({ timeout: 15000 });
  const editButton = page.getByRole('button', { name: 'Edit node' });
  await expect(async () => {
    await node.click({ force: true });
    await expect(editButton).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await editButton.click();
  await openStepHandlerTab(page);
  return getGraphEditorRegion(page).getByRole('tabpanel', { name: 'Handler' });
}

async function savedParams(page: Page, saved: () => SavedFlowRequest | null) {
  await page.getByRole('button', { name: 'Save Draft' }).click();
  await expect.poll(() => saved() !== null, { timeout: 10000 }).toBe(true);
  return saved()?.graph.nodes.find((candidate) => candidate.id === 'fetch')?.params;
}

test.describe('Download step File setting', () => {
  test('a file picked in the browser is stored as a repository + path ref', async ({ page }) => {
    let saved: SavedFlowRequest | null = null;
    const panel = await openDownloadStep(page, {}, (request) => {
      saved = request;
    });
    const fileField = panel.getByRole('group', { name: 'File', exact: true });
    const source = fileField.getByRole('group', { name: 'File source' });
    await expect(source.getByRole('button', { name: 'Pick file' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await fileField.getByRole('button', { name: 'Browse File Repositories...' }).click();
    const dialog = page.getByRole('dialog', {
      name: 'Browse File Repositories',
    });
    // The file sits in a folder: the root lists the folder, not the file.
    await dialog.getByRole('cell', { name: 'firmware' }).click();
    await dialog.getByRole('checkbox', { name: 'Select cat9k.bin' }).click();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();
    await expect(fileField.getByText('Internal object storage: firmware/cat9k.bin')).toBeVisible();

    const params = await savedParams(page, () => saved);
    expect(params?.file).toEqual({
      repository: 'Internal object storage',
      path: 'firmware/cat9k.bin',
    });
  });

  test('a file picked earlier in another folder is kept when more are picked', async ({ page }) => {
    let saved: SavedFlowRequest | null = null;
    const panel = await openDownloadStep(
      page,
      { file: ['file-fw'] },
      (request) => {
        saved = request;
      },
      {
        widget: 'repository-file-select',
        extraFiles: [createStoredFile({ id: 'file-root', filename: 'notes.txt' })],
      },
    );
    await panel.getByRole('button', { name: 'Browse File Repositories...' }).click();
    const dialog = page.getByRole('dialog', {
      name: 'Browse File Repositories',
    });
    // The root lists notes.txt; cat9k.bin, picked before, sits in firmware/.
    await dialog.getByRole('checkbox', { name: 'Select notes.txt' }).click();
    await expect(dialog.getByText('2 files selected')).toBeVisible();
    await dialog.getByRole('button', { name: 'Confirm Selection' }).click();

    expect((await savedParams(page, () => saved))?.file).toEqual(['file-fw', 'file-root']);
  });

  test('a file picked earlier that cannot be loaded blocks Confirm until removed', async ({
    page,
  }) => {
    let saved: SavedFlowRequest | null = null;
    const panel = await openDownloadStep(
      page,
      { file: ['file-fw', 'file-gone'] },
      (request) => {
        saved = request;
      },
      {
        widget: 'repository-file-select',
        extraFiles: [createStoredFile({ id: 'file-root', filename: 'notes.txt' })],
      },
    );
    await panel.getByRole('button', { name: 'Browse File Repositories...' }).click();
    const dialog = page.getByRole('dialog', {
      name: 'Browse File Repositories',
    });
    await dialog.getByRole('checkbox', { name: 'Select notes.txt' }).click();
    const alert = dialog.getByRole('alert');
    await expect(alert).toContainText('1 file picked earlier could not be loaded.');
    const confirm = dialog.getByRole('button', { name: 'Confirm Selection' });
    await expect(confirm).toBeDisabled();

    await alert.getByRole('button', { name: 'Remove from selection' }).click();
    await expect(dialog.getByText('2 files selected')).toBeVisible();
    await confirm.click();

    expect((await savedParams(page, () => saved))?.file).toEqual(['file-fw', 'file-root']);
  });

  test('a stored template opens in template mode and is saved as typed', async ({ page }) => {
    let saved: SavedFlowRequest | null = null;
    const panel = await openDownloadStep(page, { file: '{{ inputs.firmware }}' }, (request) => {
      saved = request;
    });
    const fileField = panel.getByRole('group', { name: 'File', exact: true });
    const source = fileField.getByRole('group', { name: 'File source' });
    await expect(source.getByRole('button', { name: 'Template' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    const template = fileField.getByRole('textbox', {
      name: 'File',
      exact: true,
    });
    await expect(template).toHaveValue('{{ inputs.firmware }}');

    await template.fill('{{ steps.prior.output.file }}');
    await template.blur();
    expect((await savedParams(page, () => saved))?.file).toBe('{{ steps.prior.output.file }}');
  });
});

const FILE_FIELD_TYPE = {
  type: 'files.repository_file',
  label: 'Repository file',
  category: 'Files',
  icon: 'file',
  capabilities: {
    supports_options: false,
    supports_multiple: true,
    supports_default: true,
    supports_validation: true,
    supports_conditions: true,
    supports_subtype: false,
    supports_multiline: false,
    is_target_role: false,
    routes_to: 'inputs',
    validation_ops: [
      {
        op: 'ext_in',
        label: 'extension is one of',
        arity: 'binary',
        operand_kind: 'text',
      },
      {
        op: 'metadata_eq',
        label: 'attribute value equals',
        arity: 'ternary',
        operand_kind: 'text',
        operand_label: 'Attribute',
        operand2_kind: 'text',
        operand2_label: 'Value',
      },
    ],
  },
  default_config: {},
};

/**
 * Opens the form builder on a flow whose form holds one Repository file field
 * with *fieldData*, and opens that field in the inspector. Returns the graphs
 * the builder sends to the validate endpoint, newest last.
 */
async function openFileField(
  page: Page,
  fieldData: Record<string, unknown>,
  options: { folders?: Record<string, string[]> } = {},
) {
  const formGraph = {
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
        data: fieldData,
      },
    ],
    edges: [],
  };
  const validated: Array<{
    nodes: Array<{ id: string; data: Record<string, unknown> }>;
  }> = [];
  await setupApiMocks(page);
  await page.route('**/api/flow-interface/field-types', async (route) => {
    await route.fulfill({ status: 200, json: [FILE_FIELD_TYPE] });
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
        graph: formGraph,
        compiled_contract: { sections: [], fields: {} },
      },
    });
  });
  await page.route(/\/api\/flows\/[^/]+\/interface\/validate$/, async (route) => {
    const body = route.request().postDataJSON() as {
      graph?: (typeof validated)[number];
    } | null;
    if (body?.graph) validated.push(body.graph);
    await route.fulfill({
      status: 200,
      json: {
        valid: true,
        problems: [],
        compiled_contract: { sections: [], fields: {} },
      },
    });
  });
  if (options.folders) {
    const folders = options.folders;
    await page.route('**/api/file-repositories/*/folders', async (route) => {
      const repoId = new URL(route.request().url()).pathname.split('/')[3] ?? '';
      await route.fulfill({
        status: 200,
        json: (folders[repoId] ?? []).map((path, idx) => ({
          id: `folder-${idx}`,
          file_repository_id: repoId,
          path,
          created_at: '2026-01-10T10:00:00Z',
        })),
      });
    });
  }

  await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
  await page.getByRole('tab', { name: 'Form' }).click();
  const fieldNode = page.getByTestId('flow-interface-builder').getByText('Firmware').first();
  await expect(fieldNode).toBeVisible({ timeout: 30000 });
  await fieldNode.dblclick();
  await expect(page.getByText('Where files come from')).toBeVisible();
  return {
    /** The file field's data in the newest graph sent for validation. */
    lastFieldData: () => validated.at(-1)?.nodes.find((n) => n.id === 'field1')?.data,
  };
}

const FIELD_DATA = {
  field_id: 'firmware',
  field_type: 'files.repository_file',
  label: 'Firmware',
  required: false,
  config: { multiple: false },
};

test.describe('Form builder Repository file field', () => {
  test('a restriction is trimmed and flags a default it no longer allows', async ({ page }) => {
    await openFileField(page, {
      ...FIELD_DATA,
      default_value: { repository: REPO, path: 'firmware/a.bin' },
    });

    const defaultFile = page.getByText(`${REPO}: firmware/a.bin`, {
      exact: true,
    });
    await expect(defaultFile).toBeVisible();
    await expect(page.getByText(/is not in the/)).toHaveCount(0);

    // Typed with spaces: read as the trimmed folder, and stored trimmed.
    const folder = page.getByLabel('Folder', { exact: true });
    await folder.fill(' firmware/iosxe ');
    await expect(
      page.getByText(`${REPO}: firmware/a.bin is not in the firmware/iosxe folder.`, {
        exact: false,
      }),
    ).toBeVisible();
    await folder.blur();
    await expect(folder).toHaveValue('firmware/iosxe');

    await folder.fill('/firmware/');
    await folder.blur();
    await expect(folder).toHaveValue('firmware');
    await expect(page.getByText(/is not in the/)).toHaveCount(0);

    // The repository is picked from the existing ones.
    const repository = page.getByLabel('Repository', { exact: true });
    await repository.selectOption('Golden Artifacts');
    await expect(repository).toHaveValue('Golden Artifacts');
    await expect(
      page.getByText(`${REPO}: firmware/a.bin is not in the Golden Artifacts repository.`, {
        exact: false,
      }),
    ).toBeVisible();
    // The flagged default stays until removed.
    await expect(defaultFile).toBeVisible();
  });

  test('a repository name that does not exist is flagged', async ({ page }) => {
    await openFileField(page, {
      ...FIELD_DATA,
      config: { repository: 'Old images' },
    });

    const repository = page.getByLabel('Repository', { exact: true });
    await expect(repository).toHaveValue('Old images');
    await expect(page.getByRole('option', { name: 'Old images (not found)' })).toBeAttached();
    await expect(page.getByRole('alert')).toContainText(
      'No file repository is named "Old images", so the operator can pick no file.',
    );

    await repository.selectOption(REPO);
    await expect(page.getByRole('alert')).toHaveCount(0);
    await expect(page.getByRole('option', { name: 'Old images (not found)' })).toHaveCount(0);
  });

  test("the chosen repository's folders are offered for the folder", async ({ page }) => {
    await openFileField(
      page,
      { ...FIELD_DATA, config: { repository: REPO } },
      { folders: { 'repo-default': ['firmware/iosxe', 'firmware/nxos'] } },
    );

    const folder = page.getByLabel('Folder', { exact: true });
    await expect(folder).toHaveAttribute('list', 'file-field-folders');
    await expect(page.locator('#file-field-folders option')).toHaveCount(2);
    await expect(page.locator('#file-field-folders option').first()).toHaveAttribute(
      'value',
      'firmware/iosxe',
    );
  });

  test('folders below the folder can be left out', async ({ page }) => {
    const form = await openFileField(page, {
      ...FIELD_DATA,
      config: { folder: 'firmware' },
      default_value: { repository: REPO, path: 'firmware/iosxe/a.bin' },
    });

    const subfolders = page.getByRole('switch', { name: 'Include subfolders' });
    await expect(subfolders).toHaveAttribute('aria-checked', 'true');
    await expect(page.getByText(/is not directly in the/)).toHaveCount(0);

    await subfolders.click();
    await expect(subfolders).toHaveAttribute('aria-checked', 'false');
    await expect(
      page.getByText(`${REPO}: firmware/iosxe/a.bin is not directly in the firmware folder.`, {
        exact: false,
      }),
    ).toBeVisible();
    await expect
      .poll(
        () =>
          (form.lastFieldData()?.config as Record<string, unknown> | undefined)?.include_subfolders,
      )
      .toBe(false);
  });

  test('turning Multiple files off says which default files it drops', async ({ page }) => {
    await openFileField(page, {
      ...FIELD_DATA,
      config: { multiple: true },
      default_value: [
        { repository: REPO, path: 'a.bin' },
        { repository: REPO, path: 'b.bin' },
      ],
    });

    await page.getByRole('switch', { name: 'Multiple files' }).click();

    await expect(page.getByRole('status')).toHaveText(
      `A single-file field keeps one default file: ${REPO}: a.bin. Removed: ${REPO}: b.bin.`,
    );
    await expect(page.getByText(`${REPO}: b.bin`, { exact: true })).toHaveCount(0);
  });

  test('the default can name its file with variables', async ({ page }) => {
    const form = await openFileField(page, FIELD_DATA);

    await page.getByRole('button', { name: 'Name the file with variables instead' }).click();
    await page.getByPlaceholder('e.g. {{ vars.FW_REPO }}').fill('{{ vars.FW_REPO }}');
    await page.getByPlaceholder('e.g. iosxe/{{ vars.IOSXE_IMAGE }}').fill('iosxe/{{ vars.IMAGE }}');

    await expect
      .poll(() => form.lastFieldData()?.default_value)
      .toEqual({
        repository: '{{ vars.FW_REPO }}',
        path: 'iosxe/{{ vars.IMAGE }}',
      });

    // Back to picking: the typed default is cleared (the form is as saved again).
    await page.getByRole('button', { name: 'Pick a file instead' }).click();
    await expect(page.getByRole('button', { name: 'Browse File Repositories...' })).toBeVisible();
    await expect(page.getByPlaceholder('e.g. {{ vars.FW_REPO }}')).toHaveCount(0);
  });

  test('the Validation tab offers the file rules', async ({ page }) => {
    await openFileField(page, FIELD_DATA);

    await page.getByRole('tab', { name: 'Validation' }).click();
    await expect(page.getByText('This field type has no configurable validation.')).toHaveCount(0);
  });
});
