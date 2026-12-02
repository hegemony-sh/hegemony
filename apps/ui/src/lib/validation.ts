// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared validation constants and functions for the UI
 *
 * Centralized validation rules ensure consistency across all forms.
 */

import type { ConditionExpression } from '@/api/contract';
import { conditionFileNames, hasExtension, parseExtensions } from '@/lib/fileRefs';
import { fitsClientRegexBudget, isSafeClientRegexPattern } from '@/lib/safeRegex';

// ===== Length Limits =====
export const LIMITS = {
  /** Maximum length for identifiers (variable names, role names, step IDs) */
  NAME_MAX: 64,
  /** Maximum length for short descriptions */
  DESCRIPTION_MAX: 256,
  /** Maximum length for long descriptions (flow descriptions, etc.) */
  DESCRIPTION_LONG_MAX: 1024,
  /**
   * Maximum length of a human-facing object name: flows, sites, devices,
   * secrets, schedules, webhooks, graph nodes.
   *
   * Mirrors MAX_DISPLAY_NAME_LENGTH in apps/api/schemas.py, which is the
   * real gate — this copy only spares the user a round trip.
   */
  DISPLAY_NAME_MAX: 128,
  /**
   * Maximum length of a single word within a name. Mirrors
   * MAX_DISPLAY_NAME_WORD_LENGTH in apps/api/schemas.py. Names appear in
   * table cells, node boxes and page headers, none of which can break
   * inside an unbroken run of characters.
   */
  DISPLAY_NAME_WORD_MAX: 64,
} as const;

// ===== Patterns =====
/**
 * Pattern for identifiers - allows snake_case and kebab-case
 * - Must start with a letter
 * - Can contain letters, numbers, underscores, and hyphens
 * - No spaces or special characters
 */
export const IDENTIFIER_PATTERN = /^[a-zA-Z][a-zA-Z0-9_-]*$/;

/**
 * Human-readable description of valid identifier format
 */
export const IDENTIFIER_FORMAT_HINT =
  'Must start with a letter, and contain only letters, numbers, underscores, or hyphens';

// ===== Validation Functions =====

export interface ValidationResult {
  valid: boolean;
  error?: string;
}

/** Length in Unicode code points, the unit the API counts in. */
function countCodePoints(value: string): number {
  return Array.from(value).length;
}

/**
 * Validate an identifier (variable name, role name, etc.)
 */
export function validateIdentifier(value: string, fieldName: string = 'Name'): ValidationResult {
  if (!value || value.trim() === '') {
    return { valid: false, error: `${fieldName} is required` };
  }

  if (value.length > LIMITS.NAME_MAX) {
    return {
      valid: false,
      error: `${fieldName} must be ${LIMITS.NAME_MAX} characters or less`,
    };
  }

  if (!IDENTIFIER_PATTERN.test(value)) {
    return {
      valid: false,
      error: `${fieldName} ${IDENTIFIER_FORMAT_HINT.toLowerCase()}`,
    };
  }

  return { valid: true };
}

/**
 * Validate a description field
 */
export function validateDescription(
  value: string | undefined,
  fieldName: string = 'Description',
  maxLength: number = LIMITS.DESCRIPTION_MAX,
): ValidationResult {
  if (!value) {
    return { valid: true }; // Description is optional
  }

  if (value.length > maxLength) {
    return {
      valid: false,
      error: `${fieldName} must be ${maxLength} characters or less`,
    };
  }

  return { valid: true };
}

/**
 * Validate a human-facing object name (flow, site, device, secret, ...).
 *
 * Mirrors the DisplayName rules the API enforces, so a name that fails here
 * would also be rejected server-side. Names are compared after trimming:
 * "Flow" and "Flow " must not be able to become two different objects.
 */
export function validateDisplayName(value: string, fieldName: string = 'Name'): ValidationResult {
  const trimmed = value.trim();

  if (!trimmed) {
    return { valid: false, error: `${fieldName} is required` };
  }

  if (countCodePoints(trimmed) > LIMITS.DISPLAY_NAME_MAX) {
    return {
      valid: false,
      error: `${fieldName} must be ${LIMITS.DISPLAY_NAME_MAX} characters or less`,
    };
  }

  // \p{Cc} is the whole Unicode control category, matching the API's
  // unicodedata.category(ch) == 'Cc'. A hand-rolled [\u0000-\u001f\u007f]
  // range would miss C1 (U+0080-U+009F) and accept names the API rejects.
  if (/\p{Cc}/u.test(trimmed)) {
    return {
      valid: false,
      error: `${fieldName} must not contain line breaks or other control characters`,
    };
  }

  const longestWord = trimmed
    .split(/\s+/)
    .reduce((longest, word) => Math.max(longest, countCodePoints(word)), 0);
  if (longestWord > LIMITS.DISPLAY_NAME_WORD_MAX) {
    return {
      valid: false,
      error:
        `${fieldName} must not contain a word longer than ` +
        `${LIMITS.DISPLAY_NAME_WORD_MAX} characters — it cannot be wrapped when displayed`,
    };
  }

  return { valid: true };
}

/**
 * Trim a name to the maximum length, counting code points.
 *
 * Use this in an input's onChange rather than the native `maxLength`
 * attribute, which counts UTF-16 code units: a name of 128 code points that
 * uses characters outside the Basic Multilingual Plane (emoji, rarer CJK)
 * is longer than 128 units, so `maxLength` would silently cut a name the
 * API would have accepted.
 *
 * Measures the trimmed value, because that is what the API measures — it
 * strips before it counts. Counting a leading space against the budget would
 * cost the user a real character for one the server was going to discard.
 * The value itself is returned untrimmed so a space typed between words does
 * not vanish from under the cursor.
 */
export function clampDisplayName(value: string): string {
  const trimmed = value.trim();
  const codePoints = Array.from(trimmed);
  if (codePoints.length <= LIMITS.DISPLAY_NAME_MAX) {
    return value;
  }
  const leadingWhitespace = value.slice(0, value.length - value.trimStart().length);
  return leadingWhitespace + codePoints.slice(0, LIMITS.DISPLAY_NAME_MAX).join('');
}

/** Suffix marking a copy of an existing object. */
export const DUPLICATE_NAME_SUFFIX = ' (copy)';

/**
 * Name for a duplicate of `name`, kept inside the display-name limit.
 *
 * The suffix is the part that has to survive: a copy called "... (copy)" is
 * recognisable, one silently truncated back to the original name is not. So
 * the base is shortened to make room, rather than the result being allowed to
 * overflow — appending blindly turns a valid 124-character name into a
 * 131-character one the API refuses.
 */
export function withDuplicateSuffix(name: string): string {
  const budget = LIMITS.DISPLAY_NAME_MAX - countCodePoints(DUPLICATE_NAME_SUFFIX);
  const base = Array.from(name.trim());
  const kept = base.length <= budget ? name.trim() : base.slice(0, budget).join('').trimEnd();
  return `${kept}${DUPLICATE_NAME_SUFFIX}`;
}

export function isContractValueEmpty(value: unknown): boolean {
  return (
    value === undefined ||
    value === '' ||
    value === null ||
    (Array.isArray(value) && value.length === 0)
  );
}

function valuesOverlap(left: unknown, right: unknown): boolean {
  const leftValues = Array.isArray(left) ? left : [left];
  const rightValues = Array.isArray(right) ? right : [right];

  return leftValues.some((leftValue) => rightValues.includes(leftValue));
}

function asFiniteNumber(value: unknown): number | null {
  if (
    value === undefined ||
    value === null ||
    (typeof value === 'string' && value.trim() === '') ||
    Array.isArray(value)
  ) {
    return null;
  }

  const numberValue = Number(value);
  return Number.isFinite(numberValue) ? numberValue : null;
}

/**
 * `name_matches` / `ext_in`: whether any file the source holds matches. A
 * pattern that is not safe to run, or no file at all, does not match. Mirrors
 * `_file_names_match` in the backend resolver. `null` when the pattern is safe
 * but too costly to match in the browser: the server, which matches with RE2,
 * decides, and the browser cannot tell what it will say.
 */
function fileNamesMatch(op: string, raw: unknown, compare: unknown): boolean | null {
  const names = conditionFileNames(raw);
  if (names.length === 0) return false;
  if (op === 'ext_in') {
    const extensions = parseExtensions(
      Array.isArray(compare) ? compare.map(String).join(' ') : compare,
    );
    return extensions.length > 0 && names.some((name) => hasExtension(name, extensions));
  }
  const pattern = compare == null ? '' : String(compare);
  if (!isSafeClientRegexPattern(pattern)) return false;
  let regex: RegExp;
  try {
    // Gated by isSafeClientRegexPattern() above.
    regex = new RegExp(pattern); // nosemgrep
  } catch {
    return false;
  }
  if (names.some((name) => !fitsClientRegexBudget(pattern, name.length))) return null;
  return names.some((name) => regex.test(name));
}

/**
 * The ids of the fields a condition reads: one for a single comparison, each
 * member's for a group (several edges of one kind into a field).
 */
export function conditionFieldIds(condition: ConditionExpression | null | undefined): string[] {
  if (!condition) return [];
  if (condition.conditions) return condition.conditions.flatMap(conditionFieldIds);
  return condition.field_id ? [condition.field_id] : [];
}

/**
 * Whether `condition` holds for `values`. A condition the browser cannot decide
 * (a file-name pattern too costly to match here) takes `whenUnknown`, so the
 * form leans the way the server cannot hold against it: the server ignores a
 * field it finds hidden or disabled, but refuses a run that leaves out one it
 * requires. Visibility and enabledness therefore default to `true`; pass
 * `false` for `required_when`.
 */
export function evaluateContractCondition(
  condition: ConditionExpression,
  values: Record<string, unknown>,
  whenUnknown = true,
): boolean {
  return contractConditionState(condition, values) ?? whenUnknown;
}

/**
 * {@link evaluateContractCondition}, with `null` for a condition the browser
 * cannot decide. A field whose `visible_when` or `enabled_when` is `null` is
 * shown and enabled, but nothing about it may block a run: the server decides
 * whether it is active.
 */
export function contractConditionState(
  condition: ConditionExpression,
  values: Record<string, unknown>,
): boolean | null {
  if (condition.conditions) {
    // A group: all must hold (AND) or any (OR). An empty group holds, like a
    // field with no condition. Mirrors `_eval_condition` in the resolver. An
    // undecided member decides the group only when the others do not.
    const results = condition.conditions.map((child) => contractConditionState(child, values));
    if (condition.combinator === 'OR' && results.length > 0) {
      if (results.some((result) => result === true)) return true;
      return results.some((result) => result === null) ? null : false;
    }
    if (results.some((result) => result === false)) return false;
    return results.some((result) => result === null) ? null : true;
  }
  // An absent value is null, as the server reads it (`values.get(...)` gives
  // None), so "equals null" holds for a field that was left empty.
  const raw = values[condition.field_id ?? ''] ?? null;
  const expected = condition.value ?? null;
  const op = condition.operator ?? 'truthy';

  if (op === 'truthy') {
    return Array.isArray(raw) ? raw.length > 0 : Boolean(raw);
  }

  if (op === 'falsy') {
    return Array.isArray(raw) ? raw.length === 0 : !Boolean(raw);
  }

  if (op === 'eq') return raw === expected;
  if (op === 'ne') return raw !== expected;
  if (op === 'in') return valuesOverlap(raw, expected);
  if (op === 'not_in') return !valuesOverlap(raw, expected);

  if (op === 'name_matches' || op === 'ext_in') {
    return fileNamesMatch(op, raw, condition.value);
  }

  if (op === 'gt') {
    const left = asFiniteNumber(raw);
    const right = asFiniteNumber(condition.value);
    return left !== null && right !== null ? left > right : false;
  }

  if (op === 'lt') {
    const left = asFiniteNumber(raw);
    const right = asFiniteNumber(condition.value);
    return left !== null && right !== null ? left < right : false;
  }

  if (op === 'gte') {
    const left = asFiniteNumber(raw);
    const right = asFiniteNumber(condition.value);
    return left !== null && right !== null ? left >= right : false;
  }

  if (op === 'lte') {
    const left = asFiniteNumber(raw);
    const right = asFiniteNumber(condition.value);
    return left !== null && right !== null ? left <= right : false;
  }

  return Array.isArray(raw) ? raw.length > 0 : Boolean(raw);
}

// =============================================================================
// IP address validation (chip inputs)
// =============================================================================

/** Matches one IPv4 octet, 0-255, no leading zeros (same as Python's ipaddress). */
const IPV4_OCTET = /^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;
const IPV6_HEX_GROUP = /^[0-9a-fA-F]{1,4}$/;

export function isValidIpv4(value: string): boolean {
  const parts = value.split('.');
  return parts.length === 4 && parts.every((part) => IPV4_OCTET.test(part));
}

/** Count the 16-bit groups in one side of an IPv6 address; null when malformed. */
function countIpv6Groups(part: string, allowIpv4Tail: boolean): number | null {
  if (part === '') return 0;
  const groups = part.split(':');
  let count = 0;
  for (let i = 0; i < groups.length; i++) {
    const group = groups[i];
    if (group.includes('.')) {
      // Embedded IPv4 tail (e.g. ::ffff:192.0.2.1) counts as two groups.
      if (!allowIpv4Tail || i !== groups.length - 1 || !isValidIpv4(group)) return null;
      count += 2;
    } else if (IPV6_HEX_GROUP.test(group)) {
      count += 1;
    } else {
      return null;
    }
  }
  return count;
}

export function isValidIpv6(value: string): boolean {
  const halves = value.split('::');
  if (halves.length > 2) return false;

  if (halves.length === 2) {
    const left = countIpv6Groups(halves[0], false);
    const right = countIpv6Groups(halves[1], true);
    return left !== null && right !== null && left + right <= 7;
  }

  return countIpv6Groups(value, true) === 8;
}

export function isValidIp(value: string): boolean {
  return isValidIpv4(value) || isValidIpv6(value);
}

/** Accepts a bare IP or CIDR notation (host bits allowed, like ip_network(strict=False)). */
export function isValidIpOrCidr(value: string): boolean {
  const slash = value.indexOf('/');
  if (slash === -1) return isValidIp(value);
  const address = value.slice(0, slash);
  const prefix = value.slice(slash + 1);
  if (!/^\d{1,3}$/.test(prefix)) return false;
  const bits = Number(prefix);
  if (isValidIpv4(address)) return bits <= 32;
  if (isValidIpv6(address)) return bits <= 128;
  return false;
}

// The text format rules of a form field (mirror of the `is_*` checks in
// apps/api/services/flow_interface/validation.py: keep the two alike). Nothing
// is trimmed: a value with a space around it is not in the format.

/** An address with a prefix length, such as 10.0.0.0/24 (host bits allowed). */
export function isValidCidr(value: string): boolean {
  return value.includes('/') && isValidIpOrCidr(value);
}

const HOST_LABEL = /^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/;

/** A host name: letters, digits and hyphens in dot-separated labels (RFC 1123). */
export function isValidHostname(value: string): boolean {
  if (value.length < 1 || value.length > 253) return false;
  return value.split('.').every((label) => HOST_LABEL.test(label));
}

const MAC_FORMS = [
  /^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$/,
  /^[0-9a-fA-F]{2}(-[0-9a-fA-F]{2}){5}$/,
  /^[0-9a-fA-F]{4}(\.[0-9a-fA-F]{4}){2}$/,
];

/** A MAC address as aa:bb:cc:dd:ee:ff, aa-bb-cc-dd-ee-ff or aabb.ccdd.eeff. */
export function isValidMac(value: string): boolean {
  return MAC_FORMS.some((form) => form.test(value));
}

const PRINTABLE_ASCII = /^[!-~]*$/;
const EMAIL_ATOM = /^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+$/;

/** An e-mail address: a name of dot-separated atoms, @ and a host name with a dot. */
export function isValidEmail(value: string): boolean {
  if (!PRINTABLE_ASCII.test(value)) return false;
  const at = value.lastIndexOf('@');
  if (at === -1) return false;
  const name = value.slice(0, at);
  const host = value.slice(at + 1);
  if (name.length < 1 || name.length > 64) return false;
  // Dot-separated atoms (RFC 5322); a quoted name ("a b"@x) is not accepted.
  if (!name.split('.').every((atom) => EMAIL_ATOM.test(atom))) return false;
  return host.includes('.') && isValidHostname(host);
}

const URL_PARTS = /^[hH][tT][tT][pP][sS]?:\/\/(\[[^\]]*\]|[^/?#:[\]@]+)(:[0-9]{1,5})?([/?#].*)?$/;

/** An http:// or https:// address with a host, and no spaces. */
export function isValidUrl(value: string): boolean {
  if (!PRINTABLE_ASCII.test(value)) return false;
  const match = URL_PARTS.exec(value);
  if (!match) return false;
  const host = match[1];
  const port = match[2];
  if (port !== undefined) {
    const number = Number(port.slice(1));
    if (number < 1 || number > 65535) return false;
  }
  if (host.startsWith('[')) return isValidIpv6(host.slice(1, -1));
  return isValidHostname(host);
}

/** ChipInput validator: bare IP addresses. */
export function ipChipValidator(value: string): string | null {
  return isValidIp(value) ? null : `"${value}" is not a valid IP address`;
}

/** ChipInput validator: IP addresses or CIDR ranges. */
export function ipOrCidrChipValidator(value: string): string | null {
  return isValidIpOrCidr(value) ? null : `"${value}" is not a valid IP address or CIDR`;
}
