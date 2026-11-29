// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The YAML tab's line diff, tested directly (no page). Whatever the input, the
 * changes it reports must turn the old text into exactly the new one.
 */
import { test, expect } from '@playwright/test';
import type { Change } from '@codemirror/merge';

import { diffByLine } from '../src/lib/lineDiff';

/** Apply *changes* (positions in *a* and *b*) to *a*. */
function apply(a: string, b: string, changes: readonly Change[]): string {
  let result = '';
  let position = 0;
  for (const change of changes) {
    result += a.slice(position, change.fromA) + b.slice(change.fromB, change.toB);
    position = change.toA;
  }
  return result + a.slice(position);
}

const CASES: Array<[string, string, string]> = [
  ['adds a final newline', 'x', 'x\n'],
  ['removes a final newline', 'x\n', 'x'],
  ['adds a line after an unterminated last line', 'x', 'x\ny'],
  ['removes the last line and its newline', 'x\ny', 'x'],
  ['changes a value in the middle', 'a: 1\nb: 2\nc: 3\n', 'a: 1\nb: 20\nc: 3\n'],
  ['adds and removes lines', 'a\nb\nc\nd\n', 'a\nc\nd\ne\n'],
  ['starts from empty', '', 'a: 1\n'],
  ['ends empty', 'a: 1\n', ''],
  ['repeats identical lines', 'x\nx\nx\n', 'x\nx\ny\nx\n'],
];

test.describe('diffByLine', () => {
  for (const [name, a, b] of CASES) {
    test(`${name}: the changes rebuild the new text`, () => {
      const changes = diffByLine(a, b);
      expect(changes.length).toBeGreaterThan(0);
      expect(apply(a, b, changes)).toBe(b);
    });
  }

  test('reports nothing for equal texts', () => {
    expect(diffByLine('a: 1\nb: 2\n', 'a: 1\nb: 2\n')).toEqual([]);
  });

  test('keeps a final-newline change inside the reported range', () => {
    expect(diffByLine('x', 'x\n').map((c) => [c.fromA, c.toA, c.fromB, c.toB])).toEqual([
      [1, 1, 1, 2],
    ]);
  });
});
