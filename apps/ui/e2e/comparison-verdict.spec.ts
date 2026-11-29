// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect, test } from './fixtures/base';
import { comparisonItems, comparisonVerdict } from '../src/lib/comparisonVerdict';

// `passed` is the evidence.compare step's PASS flag, not "the sides are
// equal": in `changed` mode a difference is the success signal.
test.describe('Comparison verdict label @smoke', () => {
  test('changed mode: a difference passes, no difference fails', () => {
    expect(comparisonVerdict({ comparison_type: 'changed', passed: true })).toEqual({
      passed: true,
      label: '✓ Passed — changed as expected',
    });
    expect(
      comparisonVerdict({
        comparison_type: 'changed',
        passed: false,
        artifacts_compared: ['r1: show run'],
        missing_in_postcheck: [],
      }),
    ).toEqual({ passed: false, label: '✗ Failed — expected a change' });
  });

  test('equality modes say whether differences were found', () => {
    for (const type of ['exact', 'json_diff']) {
      expect(comparisonVerdict({ comparison_type: type, passed: true }).label).toBe(
        '✓ Passed — no differences',
      );
      expect(comparisonVerdict({ comparison_type: type, passed: false }).label).toBe(
        '✗ Failed — differences found',
      );
    }
  });

  test('subset and superset modes name their expectation', () => {
    expect(comparisonVerdict({ comparison_type: 'subset', passed: true }).label).toBe(
      '✓ Passed — precheck content kept',
    );
    expect(comparisonVerdict({ comparison_type: 'subset', passed: false }).label).toBe(
      '✗ Failed — precheck content missing or changed',
    );
    expect(comparisonVerdict({ comparison_type: 'superset', passed: true }).label).toBe(
      '✓ Passed — content kept and added',
    );
    expect(comparisonVerdict({ comparison_type: 'superset', passed: false }).label).toBe(
      '✗ Failed — expected content kept and added',
    );
  });

  test('a failure with nothing compared or a missing postcheck says so', () => {
    expect(
      comparisonVerdict({ comparison_type: 'changed', passed: false, artifacts_compared: [] })
        .label,
    ).toBe('✗ Failed — nothing compared');
    expect(
      comparisonVerdict({
        comparison_type: 'exact',
        passed: false,
        artifacts_compared: ['r1: show run'],
        missing_in_postcheck: ['r2: show run'],
      }).label,
    ).toBe('✗ Failed — missing in postcheck');
  });

  test('a failed capture says so instead of a content reason', () => {
    // One named artifact: the error sits in `diff` itself.
    expect(
      comparisonVerdict({
        comparison_type: 'changed',
        passed: false,
        artifacts_compared: ['r1: show run'],
        diff: { comparison_type: 'changed', precheck_error: 'timeout' },
      }).label,
    ).toBe('✗ Failed — capture failed');
    // Several artifacts: the error sits in each label's nested `diff`.
    expect(
      comparisonVerdict({
        comparison_type: 'exact',
        passed: false,
        artifacts_compared: ['r1: show run', 'r2: show run'],
        missing_in_postcheck: [],
        diff: {
          'r1: show run': { passed: true, diff: {} },
          'r2: show run': { passed: false, diff: { postcheck_error: 'auth failed' } },
        },
      }).label,
    ).toBe('✗ Failed — capture failed');
    // A content failure with no capture error keeps the type's reason.
    expect(
      comparisonVerdict({
        comparison_type: 'exact',
        passed: false,
        artifacts_compared: ['r1: show run'],
        diff: { 'r1: show run': { passed: false, diff: { differences: [] } } },
      }).label,
    ).toBe('✗ Failed — differences found');
  });

  test('with several outputs compared, a failure names the ones that failed', () => {
    // One output changed, one did not: in changed mode the unchanged one fails
    // the step, and it has no diff to show.
    const content = {
      comparison_type: 'changed',
      passed: false,
      artifacts_compared: ['r1: show flash', 'r1: show version'],
      missing_in_postcheck: [],
      diff: {
        'r1: show flash': { passed: true, diff: { differences: [{ type: 'text_diff' }] } },
        'r1: show version': { passed: false, diff: { differences: [] } },
      },
    };
    expect(comparisonVerdict(content)).toEqual({
      passed: false,
      label: '✗ Failed — expected a change: r1: show version',
    });
    expect(comparisonItems(content)).toEqual([
      { label: 'r1: show flash', passed: true, outcome: 'changed as expected' },
      { label: 'r1: show version', passed: false, outcome: 'expected a change' },
    ]);
    // Many failures: the first two, then how many more.
    const many = Object.fromEntries(
      ['a', 'b', 'c', 'd'].map((label) => [label, { passed: false, diff: {} }]),
    );
    expect(
      comparisonVerdict({
        comparison_type: 'exact',
        passed: false,
        artifacts_compared: ['a', 'b', 'c', 'd'],
        diff: many,
      }).label,
    ).toBe('✗ Failed — differences found: a, b and 2 more');
  });

  test("one named artifact is one item with the comparison's result", () => {
    expect(
      comparisonItems({
        comparison_type: 'changed',
        passed: true,
        artifacts_compared: ['show flash'],
        diff: { comparison_type: 'changed', changed: true, differences: [] },
      }),
    ).toEqual([{ label: 'show flash', passed: true, outcome: 'changed as expected' }]);
    expect(comparisonItems({ passed: true })).toEqual([]);
    expect(comparisonItems(null)).toEqual([]);
  });

  test('an output whose capture failed is listed as such, not as a difference', () => {
    expect(
      comparisonItems({
        comparison_type: 'exact',
        passed: false,
        artifacts_compared: ['r1: show run', 'r2: show run'],
        diff: {
          'r1: show run': { passed: true, diff: {} },
          'r2: show run': { passed: false, diff: { postcheck_error: 'auth failed' } },
        },
      }),
    ).toEqual([
      { label: 'r1: show run', passed: true, outcome: 'no differences' },
      { label: 'r2: show run', passed: false, outcome: 'capture failed' },
    ]);
    // One named artifact: the error sits in `diff` itself.
    expect(
      comparisonItems({
        comparison_type: 'changed',
        passed: false,
        artifacts_compared: ['r1: show run'],
        diff: { comparison_type: 'changed', precheck_error: 'timeout' },
      }),
    ).toEqual([{ label: 'r1: show run', passed: false, outcome: 'capture failed' }]);
  });

  test('only passed is read; the dropped match field is ignored', () => {
    // The step no longer writes `match`; an artifact with only `match` set
    // has no pass flag, so it does not count as passed.
    expect(comparisonVerdict({ comparison_type: 'changed', match: true })).toEqual({
      passed: false,
      label: '✗ Failed — expected a change',
    });
    expect(comparisonVerdict({ match: true })).toEqual({ passed: false, label: '✗ Failed' });
  });

  test('an unknown or missing comparison type falls back to Passed/Failed', () => {
    expect(comparisonVerdict({ passed: true })).toEqual({ passed: true, label: '✓ Passed' });
    expect(comparisonVerdict({ passed: false })).toEqual({ passed: false, label: '✗ Failed' });
    expect(comparisonVerdict({ comparison_type: 'future_mode', passed: true }).label).toBe(
      '✓ Passed',
    );
    expect(comparisonVerdict(null)).toEqual({ passed: false, label: '✗ Failed' });
    // Names inherited from Object.prototype are unknown types, not outcomes.
    for (const type of ['constructor', 'toString', '__proto__']) {
      expect(comparisonVerdict({ comparison_type: type, passed: true }).label).toBe('✓ Passed');
    }
  });
});
