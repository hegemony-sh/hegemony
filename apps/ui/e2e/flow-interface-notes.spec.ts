// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Instruction notes in run forms: the run form renders a compiled note as
 * safe Markdown in its own row and never submits it, and the form builder
 * can add one.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow, createFlowDefinitionJson, mockData } from './mocks/factories';

const NOTE_TEXT = [
  'Run this **only** in the change window.',
  '',
  '[Runbook](https://example.com/runbook) and [bad link](javascript:alert(1))',
  '',
  '<img src="x" onerror="alert(1)">',
  '',
  '![diagram](https://example.com/diagram.png)',
].join('\n');

const CONTRACT = {
  sections: [
    {
      id: 'main',
      title: 'Inputs',
      description: null,
      rows: [{ note_ids: ['intro'] }, { field_ids: ['hostname'] }],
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
  notes: { intro: { title: 'Before you start', text: NOTE_TEXT } },
};

// A note outside every section, placed above the one section on the canvas.
const LOOSE_NOTE_CONTRACT = {
  ...CONTRACT,
  sections: [
    { id: '_default', title: '', row_index: 0, rows: [{ note_ids: ['intro'] }] },
    { ...CONTRACT.sections[0], row_index: 1, rows: [{ field_ids: ['hostname'] }] },
  ],
};

async function openRunFormWithNote(page: Page, contract: object = CONTRACT) {
  const flow = createFlow({
    id: 'flow-form-note',
    name: 'Form Note Flow',
    definition_json: createFlowDefinitionJson(),
  });
  await setupApiMocks(page, { flows: [flow] });
  await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
    await route.fulfill({
      status: 200,
      json: { graph: { nodes: [], edges: [] }, compiled_contract: contract },
    });
  });
  await page.goto('/runs/new');
  await expect(page.getByRole('heading', { name: /New\s+Run/i, level: 1 })).toBeVisible({
    timeout: 15000,
  });
  await page.getByRole('combobox', { name: 'Name' }).click();
  await page.getByRole('option', { name: 'Form Note Flow' }).click();
  const versionSelect = page.getByRole('combobox', { name: 'Version' });
  await versionSelect.click();
  await page.getByRole('option', { name: /^v1\b/ }).click();
}

test.describe('Form notes in the run form', () => {
  test('renders the note as safe Markdown above the field', async ({ page }) => {
    await openRunFormWithNote(page);

    const note = page.getByRole('note', { name: 'Before you start' });
    await expect(note).toBeVisible({ timeout: 15000 });
    await expect(note.locator('strong')).toHaveText('only');

    // https links open in a new tab; anything else is inert text.
    const runbook = note.getByRole('link', { name: 'Runbook' });
    await expect(runbook).toHaveAttribute('href', 'https://example.com/runbook');
    await expect(runbook).toHaveAttribute('target', '_blank');
    await expect(note.getByRole('link', { name: 'bad link' })).toHaveCount(0);
    await expect(note.getByText('bad link')).toBeVisible();

    // No raw HTML and no image requests: the image shows as its alt text.
    await expect(note.locator('img')).toHaveCount(0);
    await expect(note.getByText('diagram')).toBeVisible();

    // The note sits above the field it introduces.
    const noteBox = await note.boundingBox();
    const fieldBox = await page.getByText('Hostname', { exact: true }).boundingBox();
    expect(noteBox && fieldBox && noteBox.y < fieldBox.y).toBeTruthy();
  });

  test('a note outside every section shows at its place, without a numbered card', async ({
    page,
  }) => {
    await openRunFormWithNote(page, LOOSE_NOTE_CONTRACT);

    const note = page.getByRole('note', { name: 'Before you start' });
    await expect(note).toBeVisible({ timeout: 15000 });
    const sectionTitle = page.getByRole('heading', { name: 'Inputs', level: 3 });
    const noteBox = await note.boundingBox();
    const sectionBox = await sectionTitle.boundingBox();
    expect(noteBox && sectionBox && noteBox.y < sectionBox.y).toBeTruthy();

    // The untitled holder of the loose note takes no number: the first
    // real section is still section 1, and no "2" appears.
    const sectionCard = sectionTitle.locator('xpath=ancestor::div[contains(@class, "rounded-xl")]');
    await expect(sectionCard.getByText('1', { exact: true })).toBeVisible();
    await expect(page.getByText('2', { exact: true })).toHaveCount(0);
  });
});

test.describe('Form notes in the form builder', () => {
  test('adds a note from the Add menu', async ({ page }) => {
    await setupApiMocks(page);
    await page.route('**/api/flow-interface/field-types', async (route) => {
      await route.fulfill({ status: 200, json: [] });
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
        json: { graph: { nodes: [], edges: [] }, compiled_contract: null },
      });
    });

    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
    await expect(page.getByRole('tab', { name: 'Form' })).toBeVisible({ timeout: 30000 });
    await page.getByRole('tab', { name: 'Form' }).click();
    const builder = page.getByTestId('flow-interface-builder');
    await expect(builder).toBeVisible({ timeout: 30000 });

    await builder.getByRole('button', { name: 'Add', exact: true }).click();
    await page.getByRole('button', { name: 'Note', exact: true }).click();

    // A new note opens straight in the inspector.
    await expect(page.getByText('Shown to the person filling in the form')).toBeVisible();
    await page.getByPlaceholder('Optional, e.g. Before you start').fill('Read first');
    const text = page.getByPlaceholder('Instructions shown to the person filling in the form');
    await text.fill('Check the window.');

    // The toolbar formats the selected word, and Preview shows the result.
    await text.evaluate((el: HTMLTextAreaElement) => el.setSelectionRange(10, 16));
    const editor = page.locator('.note-md-editor');
    await editor.getByRole('button', { name: /bold/i }).click();
    await expect(text).toHaveValue('Check the **window**.');
    const note = builder.getByRole('note', { name: 'Read first' });
    await expect(note.locator('strong')).toHaveText('window');

    await editor.getByRole('button', { name: 'Preview', exact: true }).click();
    await expect(editor.locator('.w-md-editor-preview strong')).toHaveText('window');
    await expect(text).toBeHidden();
    await editor.getByRole('button', { name: 'Write', exact: true }).click();
    await expect(text).toBeVisible();

    // The cheat sheet lists the Markdown a note can show.
    await editor.getByRole('button', { name: 'Markdown help' }).click();
    const cheatSheet = editor.getByText('Only links that start with https:// work');
    await expect(cheatSheet).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(cheatSheet).toBeHidden();

    // The preview is the safe renderer, not the library's own, which keeps
    // any link scheme live and loads images: here neither happens.
    await text.fill(
      'Check the **window**.\n\n[bad link](javascript:alert(1)) ![pixel](https://example.com/p.png)',
    );
    await editor.getByRole('button', { name: 'Preview', exact: true }).click();
    const preview = editor.locator('.w-md-editor-preview');
    await expect(preview.locator('strong')).toHaveText('window');
    await expect(preview.getByText('bad link')).toBeVisible();
    await expect(preview.locator('a')).toHaveCount(0);
    await expect(preview.locator('img')).toHaveCount(0);
    await editor.getByRole('button', { name: 'Write', exact: true }).click();

    // The note drags by its body, not only by its header.
    const before = await note.boundingBox();
    if (!before) throw new Error('Expected the note on the canvas');
    const grabX = before.x + before.width / 2;
    const grabY = before.y + before.height * 0.75;
    await page.mouse.move(grabX, grabY);
    await page.mouse.down();
    await page.mouse.move(grabX + 120, grabY + 160, { steps: 8 });
    await page.mouse.up();
    await expect
      .poll(async () => ((await note.boundingBox())?.y ?? before.y) - before.y)
      .toBeGreaterThan(100);
  });
});
