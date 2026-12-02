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
 * Most steps a browser-side match may take, by the estimate below. The estimate
 * is a loose upper bound: patterns near it still match in milliseconds. A
 * pattern and value whose estimate is larger are not matched in the browser.
 */
export const MAX_CLIENT_REGEX_STEPS = 100_000_000;

interface GroupFrame {
  /** Characters the current alternative can walk over. */
  width: number;
  /** The widest alternative closed so far. */
  widest: number;
  /** How many alternatives the group has. */
  alternatives: number;
}

/**
 * An upper bound on the steps a backtracking engine takes to search a value of
 * `subjectLength` characters for `pattern`.
 *
 * {@link isSafeClientRegexPattern} rejects the exponential shapes (nested
 * quantifiers, quantified alternations), but a pattern that passes can still
 * backtrack polynomially (`a*a*a*a*a*a*a*b` on 64 `a`s takes seconds, because
 * each quantifier tries every split of the value), multiply its tries through
 * plain alternations (`(a|aa)` thirty times is 2^30 ways), or walk far at every
 * start (`a{1000}` thirty-two times). Without nested quantifiers, the estimate
 * is the product of:
 *
 * - the start positions: one when the pattern is anchored with `^` and has no
 *   alternation, otherwise the value's length plus one;
 * - the choices: each quantifier's possible lengths (`*`, `+` and `{n,}`: the
 *   value's length plus one; `?`: two; `{n,m}`: m - n + 1) and each group's
 *   number of alternatives;
 * - the width: how many characters one try can walk over.
 */
export function estimateClientRegexSteps(pattern: string, subjectLength: number): number {
  const lengths = subjectLength + 1;
  const starts = pattern.startsWith('^') && !pattern.includes('|') ? 1 : lengths;
  const frames: GroupFrame[] = [{ width: 0, widest: 0, alternatives: 1 }];
  let choices = 1;
  let lastAtomWidth = 0;
  let escaped = false;
  let inCharClass = false;
  let afterQuantifier = false;
  let groupOpenedAt = -1;
  const top = () => frames[frames.length - 1];
  const addAtom = (width: number) => {
    top().width = Math.min(top().width + width, Number.MAX_SAFE_INTEGER);
    lastAtomWidth = width;
    afterQuantifier = false;
  };

  for (let index = 0; index < pattern.length; index += 1) {
    const ch = pattern[index];
    if (escaped) {
      escaped = false;
      addAtom(1);
      continue;
    }
    if (ch === '\\') {
      escaped = true;
      continue;
    }
    if (inCharClass) {
      if (ch === ']') {
        inCharClass = false;
        addAtom(1);
      }
      continue;
    }
    if (ch === '[') {
      inCharClass = true;
      continue;
    }
    if (ch === '(') {
      frames.push({ width: 0, widest: 0, alternatives: 1 });
      groupOpenedAt = index;
      afterQuantifier = false;
      continue;
    }
    if (ch === '|') {
      const frame = top();
      frame.widest = Math.max(frame.widest, frame.width);
      frame.width = 0;
      frame.alternatives += 1;
      afterQuantifier = false;
      continue;
    }
    if (ch === ')' && frames.length > 1) {
      const frame = frames.pop() as GroupFrame;
      choices *= frame.alternatives;
      addAtom(Math.max(frame.widest, frame.width));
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
      // `^` and `$` match no character; anything else is one.
      addAtom(ch === '^' || ch === '$' ? 0 : 1);
      continue;
    }
    let factor = lengths;
    let most = lengths;
    if (ch === '?') {
      factor = 2;
      most = 1;
    } else if (ch === '{') {
      const bounds = /^\{(\d+)(,(\d*))?\}/.exec(pattern.slice(index));
      if (bounds && bounds[2] === undefined) {
        factor = 1;
        most = Number(bounds[1]);
      } else if (bounds && bounds[3] !== '' && bounds[3] !== undefined) {
        factor = Math.min(Number(bounds[3]) - Number(bounds[1]) + 1, lengths);
        most = Math.min(Number(bounds[3]), lengths);
      }
    }
    choices *= Math.max(factor, 1);
    // The atom already counted once; the quantifier repeats it up to `most` times.
    top().width = Math.min(
      top().width + lastAtomWidth * Math.max(most - 1, 0),
      Number.MAX_SAFE_INTEGER,
    );
    if (choices > MAX_CLIENT_REGEX_STEPS) return Number.POSITIVE_INFINITY;
    index += quantifierLength - 1;
    afterQuantifier = true;
  }

  const root = frames[0];
  const width = Math.max(root.widest, root.width, 1);
  return starts * choices * root.alternatives * width;
}

/**
 * Whether matching `pattern` against a value of `subjectLength` characters is
 * cheap enough to run in the browser, by {@link estimateClientRegexSteps}. When
 * it is not, the browser skips its own check: the server matches the rule with
 * RE2, whose run time is linear, and stays the authority.
 */
export function fitsClientRegexBudget(pattern: string, subjectLength: number): boolean {
  return estimateClientRegexSteps(pattern, subjectLength) <= MAX_CLIENT_REGEX_STEPS;
}
