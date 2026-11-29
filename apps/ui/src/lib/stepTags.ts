// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The step-tag contract, mirrored from `packages/core/step_tags.py`.
 *
 * A step carries a small `key=value` map called tags, in the same shape as
 * device, site and flow tags. Nothing here is a vocabulary: every key is the
 * author's and every value is free text within the size and character rules
 * below. `phase` and `kind` are merely conventional keys the editor suggests.
 *
 * The server stays the authority — it re-checks every rule on save. Restating
 * the limits here only means the author is told at the chip, while they can
 * still see what they typed, instead of by a rejected save.
 */

export const MAX_STEP_TAGS = 12;
export const MAX_TAG_KEY_LENGTH = 40;
export const MAX_TAG_VALUE_LENGTH = 80;

/**
 * Keys every step is invited to carry, with the values they conventionally
 * take. Suggestions for hint text only — any other value passes the contract
 * just the same.
 */
export const DEFAULT_TAG_KEYS: Record<string, readonly string[]> = {
  phase: ['PREPARE', 'IMPLEMENTATION', 'VERIFY', 'CLEANUP'],
  kind: ['CHECK', 'ACTION', 'WAIT', 'TRANSFER', 'EXECUTE'],
};

/** Keys are identifiers: a letter or digit, then letters, digits, `_`, `.`, `-`. */
const TAG_KEY_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]*$/;

/**
 * Length in code points, which is what the server's `len()` counts. A plain
 * `.length` counts UTF-16 code units, so an emoji would count twice here and
 * once there, and the chip could refuse a value the server accepts.
 */
function codePointLength(value: string): number {
  return Array.from(value).length;
}

/** Unicode category Cc, spelled out by code point so the source stays printable. */
function hasControlCharacter(value: string): boolean {
  for (const character of value) {
    const code = character.codePointAt(0) ?? 0;
    if (code < 0x20 || (code >= 0x7f && code <= 0x9f)) return true;
  }
  return false;
}

/** Check one `key=value` pair against the contract; null means it passes. */
export function validateStepTagPair(key: string, value: string): string | null {
  if (codePointLength(key) > MAX_TAG_KEY_LENGTH) {
    return `Tag key "${key.slice(0, MAX_TAG_KEY_LENGTH)}..." is longer than ${MAX_TAG_KEY_LENGTH} characters`;
  }
  if (!TAG_KEY_PATTERN.test(key)) {
    return `Tag key "${key}" must start with a letter or digit and contain only letters, digits, '_', '.' or '-'`;
  }
  if (codePointLength(value) > MAX_TAG_VALUE_LENGTH) {
    return `Tag "${key}" has a value longer than ${MAX_TAG_VALUE_LENGTH} characters`;
  }
  if (hasControlCharacter(value)) {
    return `Tag "${key}" must not contain control characters`;
  }
  return null;
}

/** Any object that may carry a `tags` map, e.g. a raw definition node. */
export type StepTagSource = Record<string, unknown>;

function isMap(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function renderReadValue(item: unknown): string {
  if (typeof item === 'string') return item;
  if (typeof item === 'boolean') return item ? 'true' : 'false';
  return String(item);
}

/**
 * Read a definition node's `tags` map. Only `tags` is read: `phase` and
 * `kind` are ordinary keys of that map and nothing else (definitions written
 * in the older shapes are upgraded once by migration 053 and on git import).
 * Values are rendered as text but NOT validated: this is the read path, and a
 * stored definition must never fail to load because a rule tightened after
 * it was written. `null`/`undefined` values are absent, not tags.
 */
export function nodeTags(node: StepTagSource | null | undefined): Record<string, string> {
  const tags: Record<string, string> = {};
  if (!node || !isMap(node.tags)) return tags;
  for (const [key, item] of Object.entries(node.tags)) {
    if (item == null) continue;
    tags[key] = renderReadValue(item);
  }
  return tags;
}
