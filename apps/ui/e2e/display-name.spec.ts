// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Unit tests for the display-name helpers in src/lib/validation.ts, run as a
 * browserless Playwright spec (the repo has no separate unit-test runner).
 *
 * Both helpers exist to keep the browser from producing a name the API would
 * refuse, so every case here is written against what the API accepts: a name
 * of at most MAX_DISPLAY_NAME_LENGTH code points, measured after trimming.
 */

import { test, expect } from '@playwright/test';

import {
  DUPLICATE_NAME_SUFFIX,
  LIMITS,
  clampDisplayName,
  validateDisplayName,
  withDuplicateSuffix,
} from '../src/lib/validation';

/** A name of `length` code points that stays clear of the per-word cap. */
function longName(length: number): string {
  return 'word '
    .repeat(Math.ceil(length / 5))
    .slice(0, length)
    .trimEnd()
    .padEnd(length, 'x');
}

const codePoints = (value: string) => Array.from(value).length;

test.describe('clampDisplayName', () => {
  test('leaves a name at the cap alone', () => {
    const name = longName(LIMITS.DISPLAY_NAME_MAX);
    expect(codePoints(name)).toBe(LIMITS.DISPLAY_NAME_MAX);
    expect(clampDisplayName(name)).toBe(name);
  });

  test('does not charge surrounding whitespace against the cap', () => {
    // The API strips before it counts, so a leading space plus a full-length
    // name is accepted whole. Counting the space would cost the user a real
    // character in exchange for one the server was going to throw away.
    const name = longName(LIMITS.DISPLAY_NAME_MAX);

    expect(clampDisplayName(` ${name}`)).toBe(` ${name}`);
    expect(clampDisplayName(`${name}  `)).toBe(`${name}  `);
    expect(clampDisplayName(`  ${name}  `)).toBe(`  ${name}  `);
  });

  test('cuts an over-long name to the cap', () => {
    const name = longName(LIMITS.DISPLAY_NAME_MAX + 20);
    const clamped = clampDisplayName(name);

    expect(codePoints(clamped)).toBe(LIMITS.DISPLAY_NAME_MAX);
    expect(name.startsWith(clamped)).toBe(true);
  });

  test('keeps leading whitespace when it has to cut', () => {
    // Whatever the user typed before the name is still their text; dropping it
    // here would move the caret out from under them mid-word.
    const clamped = clampDisplayName(` ${longName(LIMITS.DISPLAY_NAME_MAX + 20)}`);

    expect(clamped.startsWith(' ')).toBe(true);
    expect(codePoints(clamped.trim())).toBe(LIMITS.DISPLAY_NAME_MAX);
  });

  test('counts code points, not UTF-16 units', () => {
    // 64 two-unit code points in words of one: inside the cap the API applies,
    // but well over it in the units the native maxLength attribute counts.
    const astral = Array(64).fill('😀').join(' ');
    expect(codePoints(astral)).toBeLessThanOrEqual(LIMITS.DISPLAY_NAME_MAX);
    expect(astral.length).toBeGreaterThan(LIMITS.DISPLAY_NAME_MAX);

    expect(clampDisplayName(astral)).toBe(astral);
  });
});

test.describe('withDuplicateSuffix', () => {
  test('marks a short name as a copy', () => {
    expect(withDuplicateSuffix('Nightly Backup')).toBe('Nightly Backup (copy)');
  });

  test('trims the name it copies', () => {
    expect(withDuplicateSuffix('  Nightly Backup  ')).toBe('Nightly Backup (copy)');
  });

  test('keeps a full-length name inside the cap', () => {
    // Appending blindly is what breaks here: a name the user saved fine comes
    // back from Duplicate already too long to save.
    const name = longName(LIMITS.DISPLAY_NAME_MAX);
    const duplicate = withDuplicateSuffix(name);

    expect(codePoints(duplicate)).toBeLessThanOrEqual(LIMITS.DISPLAY_NAME_MAX);
    expect(duplicate.endsWith(DUPLICATE_NAME_SUFFIX)).toBe(true);
    expect(validateDisplayName(duplicate).valid).toBe(true);
  });

  test('keeps names just inside the cap valid too', () => {
    // The whole band that only overflows once the suffix is added - the
    // reported case sat here, not at the cap itself.
    const budget = LIMITS.DISPLAY_NAME_MAX - codePoints(DUPLICATE_NAME_SUFFIX);
    for (let length = budget - 2; length <= LIMITS.DISPLAY_NAME_MAX; length += 1) {
      const duplicate = withDuplicateSuffix(longName(length));
      expect(codePoints(duplicate), `length ${length}`).toBeLessThanOrEqual(
        LIMITS.DISPLAY_NAME_MAX,
      );
      expect(validateDisplayName(duplicate).valid, `length ${length}`).toBe(true);
    }
  });

  test('does not leave a dangling space where it cut', () => {
    // Truncating mid-gap would give "... (copy)" a double space.
    const budget = LIMITS.DISPLAY_NAME_MAX - codePoints(DUPLICATE_NAME_SUFFIX);
    const name = `${'a'.repeat(60)} ${'b'.repeat(budget - 62)} tail`;
    expect(name[budget - 1]).toBe(' ');

    expect(withDuplicateSuffix(name)).toBe(`${'a'.repeat(60)} ${'b'.repeat(budget - 62)} (copy)`);
  });

  test('measures the suffix in code points as well', () => {
    const astral = Array(64).fill('😀').join(' ');
    const duplicate = withDuplicateSuffix(astral);

    expect(codePoints(duplicate)).toBeLessThanOrEqual(LIMITS.DISPLAY_NAME_MAX);
    expect(duplicate.endsWith(DUPLICATE_NAME_SUFFIX)).toBe(true);
  });
});
