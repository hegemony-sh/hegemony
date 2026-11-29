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
      if (ch === '?' && pattern[index - 1] === '(') {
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
