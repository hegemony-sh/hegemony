// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect, test } from './fixtures/base';
import { fitsClientRegexBudget } from '../src/lib/safeRegex';
import {
  isSafeClientRegexPattern,
  validateFieldValue,
} from '../src/pages/FlowInterfaceBuilder/validation';

function regexRule(value: string) {
  return { validations: [{ id: 'rule', op: 'regex', operand: { kind: 'value', value } }] };
}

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

  test('a pattern too costly to match in the browser is left to the server', () => {
    // Passes the shape guard, but each `a*` tries every split of the value:
    // V8 takes seconds on 64 `a`s.
    const polynomial = 'a*a*a*a*a*a*a*b';
    expect(isSafeClientRegexPattern(polynomial)).toBe(true);
    expect(fitsClientRegexBudget(polynomial, 64)).toBe(false);

    const started = performance.now();
    const errors = validateFieldValue('core.text', regexRule(polynomial), 'a'.repeat(64), {});
    expect(performance.now() - started).toBeLessThan(500);
    expect(errors).toEqual([]);

    // Optional atoms multiply too: twenty-two `a?` are 2^22 ways to try.
    expect(fitsClientRegexBudget(`${'a?'.repeat(22)}${'a'.repeat(22)}`, 22)).toBe(false);
  });

  test('a ? after an escaped parenthesis is a quantifier, not a group prefix', () => {
    // (?: opens a group; \(? makes a literal parenthesis optional.
    expect(isSafeClientRegexPattern('(?:ab)+c')).toBe(true);
    expect(isSafeClientRegexPattern('\\\\(?:ab)+c')).toBe(true);
    // Read as group prefixes, these let a quantified group hold quantifiers:
    // V8 took 90 s on the first with 27 characters.
    expect(isSafeClientRegexPattern('^(\\(?\\(?)+$')).toBe(false);
    expect(isSafeClientRegexPattern('(x\\(?)*y')).toBe(false);
    // Twenty-eight optional parentheses are 2^28 ways to try.
    expect(fitsClientRegexBudget(`${'\\(?'.repeat(28)}${'\\('.repeat(28)}`, 28)).toBe(false);
  });

  test('alternations and long fixed repetitions count against the budget', () => {
    // Thirty unquantified (a|aa) groups are 2^30 ways to split 60 a's.
    expect(fitsClientRegexBudget(`^${'(a|aa)'.repeat(30)}b$`, 60)).toBe(false);
    // Nothing to choose, but every start walks up to 32,000 characters.
    expect(fitsClientRegexBudget(`${'a{1000}'.repeat(32)}b`, 65_536)).toBe(false);
    // A short choice of words stays cheap.
    expect(fitsClientRegexBudget('^(prod|stage|dev)-[a-z0-9-]+$', 65)).toBe(true);
  });

  test('ordinary patterns stay within the browser budget', () => {
    expect(fitsClientRegexBudget('^[A-Za-z0-9_-]+$', 256)).toBe(true);
    expect(fitsClientRegexBudget('\\.txt$', 255)).toBe(true);
    expect(fitsClientRegexBudget('^[a-z]{3}$', 64)).toBe(true);
    // A fixed count repeats nothing to choose between.
    expect(fitsClientRegexBudget('^x{200}$', 1000)).toBe(true);
    // Several unbounded parts fit for short values, and longer ones go to the server.
    expect(fitsClientRegexBudget('^\\w+\\.\\w+@\\w+\\.\\w+$', 20)).toBe(true);
    expect(fitsClientRegexBudget('^\\w+\\.\\w+@\\w+\\.\\w+$', 64)).toBe(false);

    expect(validateFieldValue('core.text', regexRule('^[a-z]+$'), 'Abc', {})).toEqual([
      'Must match /^[a-z]+$/',
    ]);
  });
});
