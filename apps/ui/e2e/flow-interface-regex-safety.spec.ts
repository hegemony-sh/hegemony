// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect, test } from './fixtures/base';
import {
  isSafeClientRegexPattern,
  validateFieldValue,
} from '../src/pages/FlowInterfaceBuilder/validation';

test.describe('Flow interface regex safety guard @smoke', () => {
  test('safe regex patterns still validate inline', () => {
    expect(isSafeClientRegexPattern('^[a-z]{3}$')).toBe(true);

    const errors = validateFieldValue(
      'core.text',
      {
        validations: [
          {
            id: 'rule-1',
            op: 'regex',
            operand: { kind: 'value', value: '^[a-z]{3}$' },
          },
        ],
      },
      'AB12',
      {},
    );

    expect(errors).toEqual(['Must match /^[a-z]{3}$/']);
  });

  test('unsafe nested-quantifier regex patterns are skipped client-side', () => {
    expect(isSafeClientRegexPattern('^(a+)+$')).toBe(false);
    expect(isSafeClientRegexPattern('^(a|aa)+$')).toBe(false);
    expect(isSafeClientRegexPattern('((a+))+$')).toBe(false);
    // A quantified group inside a quantified group.
    expect(isSafeClientRegexPattern('^((a){1,})+$')).toBe(false);
    expect(isSafeClientRegexPattern('((a)*)+')).toBe(false);

    const errors = validateFieldValue(
      'core.text',
      {
        validations: [
          {
            id: 'rule-unsafe',
            op: 'regex',
            operand: { kind: 'value', value: '^(a+)+$' },
          },
        ],
      },
      'aaaaaaaaaaaaaaaaaaaa!',
      {},
    );

    expect(errors).toEqual([]);

    const alternationErrors = validateFieldValue(
      'core.text',
      {
        validations: [
          {
            id: 'rule-alt',
            op: 'regex',
            operand: { kind: 'value', value: '^(a|aa)+$' },
          },
        ],
      },
      'aaaaaaaaaaaaaaaaaaaa!',
      {},
    );

    expect(alternationErrors).toEqual([]);

    const nestedGroupErrors = validateFieldValue(
      'core.text',
      {
        validations: [
          {
            id: 'rule-nested-group',
            op: 'regex',
            operand: { kind: 'value', value: '((a+))+$' },
          },
        ],
      },
      'aaaaaaaaaaaaaaaaaaaa!',
      {},
    );

    expect(nestedGroupErrors).toEqual([]);
  });
});
