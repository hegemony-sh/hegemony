// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Canvas notes on the flow graph (graph.annotations): the mapping round-trip
 * that keeps notes out of graph.nodes, and the editor flow of adding,
 * writing and saving a note.
 */
import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createFlow, createFlowDefinitionJson } from './mocks/factories';
import {
  ANNOTATION_DEFAULT_HEIGHT,
  ANNOTATION_DEFAULT_WIDTH,
  apiToReactFlow,
  createAnnotationNode,
  isAnnotationNode,
  reactFlowToApi,
} from '../src/pages/FlowGraphEditor/mapping';
import type { FlowGraphDefinition } from '../src/pages/FlowGraphEditor/types';

function graphWith(annotations?: FlowGraphDefinition['annotations']): FlowGraphDefinition {
  return {
    nodes: [
      { id: 'start', type: 'start', name: 'Start', position_x: 0, position_y: 0 },
      { id: 'grp', type: 'group', name: 'Group', position_x: 300, position_y: 0 },
      {
        id: 'end',
        type: 'terminal',
        name: 'End',
        terminal_status: 'success',
        position_x: 0,
        position_y: 200,
      },
    ],
    edges: [{ source: 'start', source_outcome: 'start', target: 'end', type: 'execution' }],
    ...(annotations && { annotations }),
  };
}

test.describe('@smoke Canvas note mapping', () => {
  test('notes become annotation nodes after the graph nodes', () => {
    const { nodes } = apiToReactFlow(
      graphWith([
        {
          id: 'note',
          kind: 'text',
          text: 'Read **me**',
          color: 'blue',
          position_x: 40,
          position_y: 50,
          scope_id: 'grp',
        },
      ]),
    );
    const note = nodes[nodes.length - 1];
    expect(note.id).toBe('note');
    expect(note.type).toBe('annotationNode');
    expect(isAnnotationNode(note)).toBe(true);
    expect(note.data).toMatchObject({ type: 'annotation', text: 'Read **me**', color: 'blue' });
    expect(note.parentId).toBe('grp');
    expect(note.width).toBe(ANNOTATION_DEFAULT_WIDTH);
    expect(note.height).toBe(ANNOTATION_DEFAULT_HEIGHT);
  });

  test('a note whose container is gone stays top-level', () => {
    const { nodes } = apiToReactFlow(
      graphWith([
        {
          id: 'note',
          kind: 'text',
          text: '',
          color: 'yellow',
          position_x: 0,
          position_y: 0,
          scope_id: 'missing',
        },
      ]),
    );
    expect(nodes.find((n) => n.id === 'note')?.parentId).toBeUndefined();
  });

  test('saving splits notes out of graph.nodes and rounds their size', () => {
    const { nodes, edges } = apiToReactFlow(graphWith());
    const note = createAnnotationNode({ x: 10, y: 20 }, ['note', ...nodes.map((n) => n.id)]);
    note.data = { ...note.data, text: 'Ops: call the NOC first' };
    note.width = 251.6;
    note.parentId = 'grp';

    const api = reactFlowToApi([...nodes, note], edges);

    expect(api.nodes.map((n) => n.id).sort()).toEqual(['end', 'grp', 'start']);
    expect(api.annotations).toEqual([
      {
        id: 'note-1',
        kind: 'text',
        text: 'Ops: call the NOC first',
        color: 'yellow',
        position_x: 10,
        position_y: 20,
        width: 252,
        height: ANNOTATION_DEFAULT_HEIGHT,
        scope_id: 'grp',
      },
    ]);
  });

  test('malformed stored notes are skipped instead of breaking the canvas', () => {
    // Deliberately malformed: `annotations` must be a list, and this test checks
    // the canvas survives stored data that breaks that. The cast is the point.
    const malformed = {
      ...graphWith(),
      annotations: 'not a list',
    } as unknown as FlowGraphDefinition;
    expect(() => apiToReactFlow(malformed)).not.toThrow();
    expect(apiToReactFlow(malformed).nodes.map((n) => n.id)).toEqual(['start', 'grp', 'end']);

    const clashing = graphWith([
      { id: 'start', kind: 'text', text: '', color: 'yellow', position_x: 0, position_y: 0 },
      { id: 'n', kind: 'text', text: 'a', color: 'yellow', position_x: 0, position_y: 0 },
      { id: 'n', kind: 'text', text: 'b', color: 'yellow', position_x: 0, position_y: 0 },
    ]);
    const ids = apiToReactFlow(clashing).nodes.map((n) => n.id);
    expect(ids).toEqual(['start', 'grp', 'end', 'n']);
  });

  test('a graph without notes saves without an annotations key', () => {
    const { nodes, edges } = apiToReactFlow(graphWith());
    expect(reactFlowToApi(nodes, edges)).not.toHaveProperty('annotations');
  });
});

const FLOW_ID = 'flow-noted';

const notedFlow = createFlow({
  id: FLOW_ID,
  name: 'Noted Flow',
  definition_json: createFlowDefinitionJson({
    graph: {
      ...createFlowDefinitionJson().graph,
      annotations: [
        {
          id: 'note',
          kind: 'text',
          text: 'Runs **only** in the maintenance window.',
          color: 'yellow',
          position_x: 400,
          position_y: 100,
          width: 240,
          height: 120,
        },
      ],
    },
  }),
});

type SavedRequest = {
  graph?: { nodes?: Array<{ id: string }>; annotations?: Array<Record<string, unknown>> };
};

async function openEditor(page: Page) {
  await page.goto(`/flows/${FLOW_ID}/edit`);
  await expect(page.getByRole('heading', { name: 'Edit Flow' })).toBeVisible({ timeout: 15000 });
  await expect(page.locator('.react-flow__node[data-id="note"]')).toBeAttached({
    timeout: 15000,
  });
  await page.getByRole('button', { name: 'Fit View' }).click();
}

test.describe('Canvas notes in the flow editor', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page, { flows: [notedFlow] });
  });

  test('renders a saved note as Markdown', async ({ page }) => {
    await openEditor(page);
    const note = page.locator('.react-flow__node[data-id="note"]').getByRole('note');
    await expect(note).toContainText('Runs only in the maintenance window.');
    await expect(note.locator('strong')).toHaveText('only');
  });

  test('adds a note, writes it, and saves it in graph.annotations', async ({ page }) => {
    await openEditor(page);

    // Serve the flow from one place so the reload after saving sees what was
    // saved, as the real API would.
    let saved: SavedRequest | null = null;
    let current = notedFlow;
    await page.route(new RegExp(`/api/flows/${FLOW_ID}(\\?.*)?$`), async (route) => {
      const method = route.request().method();
      if (method === 'PUT') {
        saved = route.request().postDataJSON() as SavedRequest;
        current = {
          ...current,
          definition_json: { ...current.definition_json, graph: saved.graph as never },
        };
      } else if (method !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: current });
    });

    await page.getByRole('button', { name: 'Add Node' }).click();
    await page.getByRole('menuitem', { name: 'Note' }).click();

    const newNote = page.locator('.react-flow__node[data-id="note-1"]');
    await expect(newNote).toBeAttached({ timeout: 15000 });
    await expect(newNote).toContainText('Double-click to write a note');
    await newNote.dblclick();

    await expect(page.getByRole('heading', { name: 'Edit note' })).toBeVisible();
    await page.getByLabel('Text', { exact: true }).fill('Ask the **NOC** before running.');
    await page.getByRole('radio', { name: 'green' }).click();
    await expect(newNote.locator('strong')).toHaveText('NOC');

    // The same editor as form notes: a formatting toolbar and a preview that
    // renders like the note itself.
    const editor = page.locator('.note-md-editor');
    await expect(editor.getByRole('button', { name: /bold/i })).toBeVisible();
    await editor.getByRole('button', { name: 'Preview', exact: true }).click();
    await expect(editor.locator('.w-md-editor-preview strong')).toHaveText('NOC');
    await editor.getByRole('button', { name: 'Write', exact: true }).click();

    const saveDraft = page.getByRole('button', { name: 'Save Draft' });
    await expect(saveDraft).toBeEnabled();
    await saveDraft.click();
    await expect(saveDraft).toBeDisabled();

    if (!saved) throw new Error('Expected the flow update request to be captured');
    const request = saved as SavedRequest;
    expect((request.graph?.nodes ?? []).map((n) => n.id).sort()).toEqual(['end', 'start']);
    const notes = request.graph?.annotations ?? [];
    expect(notes.map((n) => n.id).sort()).toEqual(['note', 'note-1']);
    expect(notes.find((n) => n.id === 'note-1')).toMatchObject({
      kind: 'text',
      text: 'Ask the **NOC** before running.',
      color: 'green',
    });
  });
});
