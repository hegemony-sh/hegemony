// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Unit tests for the grouped Runs list's pure rules (no browser): building the
 * tree below a top-level run, which of its rows show as runs fold and unfold,
 * the "Runs inside" summary line, start offsets, and the child-runs mode in
 * the run list's URL state. The page itself is covered in runs.spec.ts.
 *
 * @smoke
 */

import { expect, test } from './fixtures/base';
import type { RunDescendantSummary, RunTreeNode } from '../src/api/contract';
import {
  buildRunTree,
  childRunsLabel,
  describeDescendants,
  formatStartOffset,
  treeParentIds,
  visibleTreeRows,
} from '../src/lib/runTree';
import {
  DEFAULT_CHILD_RUNS_MODE,
  parseRunsUrlState,
  readStoredChildRunsMode,
  storeChildRunsMode,
  writeRunsUrlState,
} from '../src/lib/runListUrlState';

const ROOT = 'root';

function node(id: string, parent: string, depth: number, extra: Partial<RunTreeNode> = {}) {
  return {
    id,
    name: `run-${id}`,
    parent_run_id: parent,
    depth,
    status: 'SUCCESS',
    flow_name: `flows/${id}`,
    created_at: '2026-10-18T09:00:00Z',
    child_count: 0,
    ...extra,
  } as RunTreeNode;
}

/**
 * The API's depth-first order:
 *
 *   issue
 *   └── record
 *   deploy
 *   ├── verify
 *   │   └── inspect
 *   └── note
 */
const NODES: RunTreeNode[] = [
  node('issue', ROOT, 1),
  node('record', 'issue', 2),
  node('deploy', ROOT, 1),
  node('verify', 'deploy', 2),
  node('inspect', 'verify', 3),
  node('note', 'deploy', 2),
];

function summary(overrides: Partial<RunDescendantSummary>): RunDescendantSummary {
  return { total: 0, status_counts: {}, ...overrides };
}

test.describe('Run tree @smoke', () => {
  test('nests the flat list under the root, keeping its order', () => {
    const items = buildRunTree(ROOT, NODES);

    expect(items.map((item) => item.node.id)).toEqual(['issue', 'deploy']);
    expect(items[0].children.map((item) => item.node.id)).toEqual(['record']);
    expect(items[1].children.map((item) => item.node.id)).toEqual(['verify', 'note']);
    expect(items[1].children[0].children.map((item) => item.node.id)).toEqual(['inspect']);
  });

  test('counts every run below each run, however deep', () => {
    const [issue, deploy] = buildRunTree(ROOT, NODES);

    expect(issue.descendantCount).toBe(1);
    expect(deploy.descendantCount).toBe(3);
    expect(deploy.children[0].descendantCount).toBe(1);
    expect(deploy.children[1].descendantCount).toBe(0);
  });

  test('keeps a run whose parent is missing, at the top', () => {
    const items = buildRunTree(ROOT, [node('issue', ROOT, 1), node('stray', 'gone', 2)]);
    expect(items.map((item) => item.node.id)).toEqual(['issue', 'stray']);
  });

  test('opens fully expanded, with connectors for each level', () => {
    const rows = visibleTreeRows(buildRunTree(ROOT, NODES), new Set());

    expect(rows.map((row) => [row.item.node.id, row.depth])).toEqual([
      ['issue', 1],
      ['record', 2],
      ['deploy', 1],
      ['verify', 2],
      ['inspect', 3],
      ['note', 2],
    ]);
    const byId = Object.fromEntries(rows.map((row) => [row.item.node.id, row]));
    // issue has a sibling below it, so the top level's line carries on past
    // record; deploy is the last, so nothing does below it.
    expect(byId.record.guides).toEqual([true]);
    expect(byId.verify.guides).toEqual([false]);
    // verify has a sibling (note) still to come, so its line runs past inspect.
    expect(byId.inspect.guides).toEqual([false, true]);
    expect(byId.issue.isLast).toBe(false);
    expect(byId.deploy.isLast).toBe(true);
    expect(byId.note.isLast).toBe(true);
    expect(byId.deploy.expanded).toBe(true);
    expect(byId.note.expanded).toBe(false);
  });

  test('folds one run without touching the others', () => {
    const items = buildRunTree(ROOT, NODES);

    const verifyFolded = visibleTreeRows(items, new Set(['verify']));
    expect(verifyFolded.map((row) => row.item.node.id)).toEqual([
      'issue',
      'record',
      'deploy',
      'verify',
      'note',
    ]);
    expect(verifyFolded.find((row) => row.item.node.id === 'verify')?.expanded).toBe(false);

    // Folding deploy hides everything below it; verify's own state is kept
    // for when deploy opens again.
    const deployFolded = visibleTreeRows(items, new Set(['deploy', 'verify']));
    expect(deployFolded.map((row) => row.item.node.id)).toEqual(['issue', 'record', 'deploy']);
    const reopened = visibleTreeRows(items, new Set(['verify']));
    expect(reopened.map((row) => row.item.node.id)).toContain('verify');
    expect(reopened.map((row) => row.item.node.id)).not.toContain('inspect');
  });

  test('lists the runs that have children', () => {
    expect(treeParentIds(buildRunTree(ROOT, NODES))).toEqual(['issue', 'deploy', 'verify']);
  });
});

test.describe('Runs inside summary @smoke', () => {
  test('all succeeded', () => {
    const view = describeDescendants(
      summary({ total: 16, status_counts: { SUCCESS: 16 } }),
      'SUCCESS',
    );
    expect(view.text).toBe('16 child runs · all succeeded');
    expect(view.segments).toEqual([{ tone: 'success', count: 16 }]);
    expect(view.notes).toEqual([]);
  });

  test('names what did not succeed, failures first', () => {
    const view = describeDescendants(
      summary({ total: 9, status_counts: { SUCCESS: 6, RUNNING: 2, FAILED: 1 } }),
      'RUNNING',
    );
    expect(view.text).toBe('9 child runs · 1 failed, 2 running');
    expect(view.segments).toEqual([
      { tone: 'success', count: 6 },
      { tone: 'failed', count: 1 },
      { tone: 'running', count: 2 },
    ]);
  });

  test('one child run is singular', () => {
    expect(childRunsLabel(1)).toBe('1 child run');
    const view = describeDescendants(summary({ total: 1, status_counts: { FAILED: 1 } }), 'FAILED');
    expect(view.text).toBe('1 child run · 1 failed');
  });

  test('says where it failed, with the step when known', () => {
    const failure = {
      run_id: 'verify',
      run_name: 'run-verify',
      flow_name: 'tls/deploy/linux-ansible',
      status: 'FAILED' as const,
      depth: 2,
    };
    const withStep = describeDescendants(
      summary({
        total: 2,
        status_counts: { FAILED: 2 },
        first_failure: { ...failure, failed_step_name: 'Verify served fingerprint' },
      }),
      'FAILED',
    );
    expect(withStep.notes).toEqual([
      { tone: 'failed', text: 'Failed in tls/deploy/linux-ansible › Verify served fingerprint' },
    ]);

    const withoutStep = describeDescendants(
      summary({ total: 2, status_counts: { FAILED: 2 }, first_failure: failure }),
      'FAILED',
    );
    expect(withoutStep.notes).toEqual([
      { tone: 'failed', text: 'Failed in tls/deploy/linux-ansible' },
    ]);
  });

  test('says when it waits for an approval, its own or a child run’s', () => {
    const own = describeDescendants(summary({ total: 0 }), 'WAITING_APPROVAL');
    expect(own.text).toBe('No child runs');
    expect(own.notes).toEqual([{ tone: 'waiting', text: 'Waiting for approval' }]);

    const child = describeDescendants(
      summary({
        total: 1,
        status_counts: { WAITING_APPROVAL: 1 },
        first_waiting_approval: {
          run_id: 'gate',
          run_name: 'run-gate',
          flow_name: 'tls/approve',
          status: 'WAITING_APPROVAL',
          depth: 1,
        },
      }),
      'RUNNING',
    );
    expect(child.text).toBe('1 child run · 1 waiting for approval');
    expect(child.segments).toEqual([{ tone: 'waiting', count: 1 }]);
    expect(child.notes).toEqual([{ tone: 'waiting', text: 'Waiting for approval in tls/approve' }]);
  });

  test('no summary at all reads as no child runs', () => {
    const view = describeDescendants(null, 'SUCCESS');
    expect(view).toEqual({ total: 0, text: 'No child runs', segments: [], notes: [] });
  });

  test('a status it does not know still counts', () => {
    const view = describeDescendants(
      summary({ total: 3, status_counts: { SUCCESS: 2, ARCHIVED: 1 } }),
      'SUCCESS',
    );
    expect(view.text).toBe('3 child runs · 1 other');
    expect(view.segments).toEqual([
      { tone: 'success', count: 2 },
      { tone: 'other', count: 1 },
    ]);
  });
});

test.describe('Start offsets @smoke', () => {
  const root = '2026-10-18T09:12:04Z';

  test('minutes and seconds from the top-level run’s start', () => {
    expect(formatStartOffset(root, '2026-10-18T09:12:46Z')).toBe('+0:42');
    expect(formatStartOffset(root, '2026-10-18T09:24:09Z')).toBe('+12:05');
    expect(formatStartOffset(root, '2026-10-18T10:14:13Z')).toBe('+1:02:09');
  });

  test('a timestamp without an offset is UTC', () => {
    expect(formatStartOffset('2026-10-18T09:12:04', '2026-10-18T09:13:04Z')).toBe('+1:00');
  });

  test('missing times and clock skew', () => {
    expect(formatStartOffset(null, '2026-10-18T09:12:46Z')).toBe('—');
    expect(formatStartOffset(root, undefined)).toBe('—');
    expect(formatStartOffset(root, '2026-10-18T09:12:03Z')).toBe('+0:00');
  });
});

test.describe('Child runs mode in the URL @smoke', () => {
  const parse = (query: string, preferred?: 'grouped' | 'flat') =>
    parseRunsUrlState(new URLSearchParams(query), preferred);

  test('grouped by default, or as this browser last chose', () => {
    expect(DEFAULT_CHILD_RUNS_MODE).toBe('grouped');
    expect(parse('').children).toBe('grouped');
    expect(parse('', 'flat').children).toBe('flat');
  });

  test('the URL wins over the browser’s choice', () => {
    expect(parse('children=flat').children).toBe('flat');
    expect(parse('children=grouped', 'flat').children).toBe('grouped');
    expect(parse('children=sideways', 'flat').children).toBe('flat');
  });

  test('a link asking for subflow runs opens flat', () => {
    expect(parse('trigger=subflow').children).toBe('flat');
    expect(parse('trigger=manual&trigger=subflow').children).toBe('flat');
    expect(parse('trigger=manual').children).toBe('grouped');
    // Said outright, grouped stays grouped.
    expect(parse('trigger=subflow&children=grouped').children).toBe('grouped');
  });

  test('only flat is written, so a grouped list keeps a bare URL', () => {
    const write = (children: 'grouped' | 'flat') =>
      writeRunsUrlState(new URLSearchParams(), { ...parse(''), children }).toString();
    expect(write('grouped')).toBe('');
    expect(write('flat')).toBe('children=flat');

    const roundTrip = parse(
      writeRunsUrlState(new URLSearchParams('status=FAILED'), {
        ...parse('status=FAILED'),
        children: 'flat',
      }).toString(),
    );
    expect(roundTrip.children).toBe('flat');
    expect(roundTrip.filters.status).toEqual(['FAILED']);
  });

  test('storage that cannot be used reads as the default and does not throw', () => {
    // No window here, which is what a blocked storage looks like to the code.
    expect(readStoredChildRunsMode()).toBe('grouped');
    expect(() => storeChildRunsMode('flat')).not.toThrow();
  });
});
