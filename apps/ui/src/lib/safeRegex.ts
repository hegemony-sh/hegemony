// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A ReDoS (regular expression denial of service) guard for author-written
 * patterns run in the browser: validation rules and form conditions. Kept
 * aligned with `is_safe_regex_pattern` in
 * `apps/api/services/flow_interface/validation.py`.
 */

const MAX_CLIENT_REGEX_LENGTH = 256;

function isRegexQuantifierAt(pattern: string, index: number): number {
  const ch = pattern[index];
  if (ch === '*' || ch === '+' || ch === '?') return 1;
  if (ch !== '{') return 0;

  const remainder = pattern.slice(index);
  const match = remainder.match(/^\{\d+(,\d*)?\}\??/);
  return match ? match[0].length : 0;
}

/**
 * Conservative heuristic for browser-side regex execution.
 *
 * The backend validator is authoritative; this gate only decides whether the
 * UI mirror is allowed to compile a user-authored pattern on the main thread.
 * It intentionally rejects suspicious constructs rather than trying to prove a
 * pattern is fully safe.
 */
export function isSafeClientRegexPattern(pattern: string): boolean {
  if (pattern.length === 0 || pattern.length > MAX_CLIENT_REGEX_LENGTH) return false;
  if (/\\[1-9]/.test(pattern)) return false; // backreferences
  if (pattern.includes('(?<=') || pattern.includes('(?<!')) return false; // lookbehind

  const groupHasInnerQuantifier: boolean[] = [];
  const groupHasAlternation: boolean[] = [];
  let escaped = false;
  let inCharClass = false;
  // Where the last unescaped `(` stood: a `?` right after it opens a group
  // (`(?:`), while a `?` after an escaped `\(` repeats it.
  let groupOpenedAt = -1;

  for (let index = 0; index < pattern.length; index += 1) {
    const ch = pattern[index];

    if (escaped) {
      escaped = false;
      continue;
    }
    if (ch === '\\') {
      escaped = true;
      continue;
    }
    if (inCharClass) {
      if (ch === ']') inCharClass = false;
      continue;
    }
    if (ch === '[') {
      inCharClass = true;
      continue;
    }
    if (ch === '(') {
      groupHasInnerQuantifier.push(false);
      groupHasAlternation.push(false);
      groupOpenedAt = index;
      continue;
    }
    if (ch === '|') {
      if (groupHasAlternation.length > 0) {
        groupHasAlternation[groupHasAlternation.length - 1] = true;
      }
      continue;
    }
    if (ch === ')') {
      const groupHasQuantifier = groupHasInnerQuantifier.pop();
      const groupContainsAlternation = groupHasAlternation.pop();
      if (groupHasQuantifier === undefined || groupContainsAlternation === undefined) {
        return false;
      }

      if (groupHasQuantifier && groupHasInnerQuantifier.length > 0) {
        groupHasInnerQuantifier[groupHasInnerQuantifier.length - 1] = true;
      }

      const quantifiedGroupLength = isRegexQuantifierAt(pattern, index + 1);
      if (quantifiedGroupLength > 0) {
        if (groupHasQuantifier) return false;
        if (groupContainsAlternation) return false;
        // A quantified group counts as a quantifier inside the group around
        // it, so ((a){1,})+ is caught like (a+)+.
        if (groupHasInnerQuantifier.length > 0) {
          groupHasInnerQuantifier[groupHasInnerQuantifier.length - 1] = true;
        }
        index += quantifiedGroupLength - 1;
      }
      if (groupContainsAlternation && groupHasAlternation.length > 0) {
        groupHasAlternation[groupHasAlternation.length - 1] = true;
      }
      continue;
    }

    const quantifierLength = isRegexQuantifierAt(pattern, index);
    if (quantifierLength > 0) {
      if (ch === '?' && groupOpenedAt === index - 1) {
        continue;
      }
      if (groupHasInnerQuantifier.length > 0) {
        groupHasInnerQuantifier[groupHasInnerQuantifier.length - 1] = true;
      }
      index += quantifierLength - 1;
    }
  }

  return (
    !escaped &&
    !inCharClass &&
    groupHasInnerQuantifier.length === 0 &&
    groupHasAlternation.length === 0
  );
}

/**
 * Most steps a browser-side match may take, by the estimate below. A few
 * million simple steps run in milliseconds; a pattern and value whose estimate
 * is larger are not matched in the browser at all.
 */
export const MAX_CLIENT_REGEX_STEPS = 1_000_000;

/**
 * Whether matching `pattern` against a value of `subjectLength` characters is
 * cheap enough to run in the browser.
 *
 * {@link isSafeClientRegexPattern} rejects the exponential shapes (nested
 * quantifiers, quantified alternations), but a pattern that passes can still
 * backtrack polynomially: `a*a*a*a*a*a*a*b` on 64 `a`s takes seconds, because
 * each quantifier tries every split of the value. Without nested quantifiers,
 * each quantifier multiplies the ways to try a value by at most the number of
 * lengths it can take (`*`, `+` and `{n,}`: the value's length plus one; `?`:
 * two; `{n,m}`: m - n + 1), and an unanchored search tries every start
 * position. When that product is over {@link MAX_CLIENT_REGEX_STEPS} the
 * browser skips its own check: the server matches the rule with RE2, whose
 * run time is linear, and stays the authority.
 */
export function fitsClientRegexBudget(pattern: string, subjectLength: number): boolean {
  const lengths = subjectLength + 1;
  // A pattern anchored at the start, with no alternation that could escape the
  // anchor, is tried at one position only.
  let steps = pattern.startsWith('^') && !pattern.includes('|') ? 1 : lengths;
  let escaped = false;
  let inCharClass = false;
  let afterQuantifier = false;
  let groupOpenedAt = -1;

  for (let index = 0; index < pattern.length; index += 1) {
    const ch = pattern[index];
    if (escaped) {
      escaped = false;
      afterQuantifier = false;
      continue;
    }
    if (ch === '\\') {
      escaped = true;
      continue;
    }
    if (inCharClass) {
      if (ch === ']') inCharClass = false;
      continue;
    }
    if (ch === '[') {
      inCharClass = true;
      afterQuantifier = false;
      continue;
    }
    if (ch === '(') {
      groupOpenedAt = index;
      afterQuantifier = false;
      continue;
    }
    // `(?:`, `(?=`, `(?!`: the `?` opens a group, it repeats nothing. After an
    // escaped `\(` it is an ordinary optional.
    if (ch === '?' && groupOpenedAt === index - 1) continue;
    // `*?`, `+?`, `??`: a lazy marker changes the order of the tries, not their number.
    if (ch === '?' && afterQuantifier) {
      afterQuantifier = false;
      continue;
    }

    const quantifierLength = isRegexQuantifierAt(pattern, index);
    if (quantifierLength === 0) {
      afterQuantifier = false;
      continue;
    }
    let factor = lengths;
    if (ch === '?') {
      factor = 2;
    } else if (ch === '{') {
      const bounds = /^\{(\d+)(,(\d*))?\}/.exec(pattern.slice(index));
      if (bounds && bounds[2] === undefined) factor = 1;
      else if (bounds && bounds[3] !== '' && bounds[3] !== undefined) {
        factor = Math.min(Number(bounds[3]) - Number(bounds[1]) + 1, lengths);
      }
    }
    steps *= Math.max(factor, 1);
    if (steps > MAX_CLIENT_REGEX_STEPS) return false;
    index += quantifierLength - 1;
    afterQuantifier = true;
  }
  return true;
}
