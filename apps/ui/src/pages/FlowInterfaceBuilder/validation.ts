// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * UI-side validation rule model + a client mirror of the backend evaluator.
 *
 * Rules are stored verbatim in a field node's `config.validations`. The backend
 * (`apps/api/services/flow_interface/validation.py`) is authoritative; this
 * mirror only powers instant inline feedback in the runtime form. Variable
 * (`vars.*`) operands are resolved server-side only and are skipped here.
 */

import type { CompiledInterfaceContract } from '../../api/contract';
import { isDeviceQueryValue } from '../../lib/deviceIdList';
import { fileItemName, hasExtension, parseExtensions } from '../../lib/fileRefs';
import { fitsClientRegexBudget, isSafeClientRegexPattern } from '../../lib/safeRegex';
import {
  contractConditionState,
  evaluateContractCondition,
  isContractValueEmpty,
  isValidCidr,
  isValidEmail,
  isValidHostname,
  isValidIp,
  isValidIpv4,
  isValidIpv6,
  isValidMac,
  isValidUrl,
} from '../../lib/validation';
import { serverNow } from '../../lib/serverClock';
import {
  formatLength,
  isTimeWindowEmpty,
  timeWindowProblem,
  windowFacts,
  type TimeWindowValue,
} from '../../components/TimeWindowInput';

/** A maintenance window counts as empty until its start is chosen. */
function isFieldValueEmpty(fieldType: string, value: unknown): boolean {
  if (fieldType === 'core.time_window') {
    return isTimeWindowEmpty(value);
  }
  return isContractValueEmpty(value);
}

export type ValidationOperandKind = 'value' | 'field' | 'variable';

export interface ValidationOperand {
  kind: ValidationOperandKind;
  value?: unknown; // kind=value
  field_id?: string; // kind=field
  ref?: string; // kind=variable, e.g. "{{ vars.limit }}"
}

export interface ValidationRule {
  id: string;
  op: string;
  operand?: ValidationOperand;
  operand2?: ValidationOperand; // ternary ops (mod_eq)
  message?: string;
}

export type ValidationCombinator = 'AND' | 'OR' | 'NOT';

export interface ValidationGroup {
  id: string;
  combinator: ValidationCombinator;
  children: ValidationNode[];
  message?: string; // optional group-level override
}

export type ValidationNode = ValidationRule | ValidationGroup;

/** Maximum nesting depth (root group + nested groups). */
export const MAX_GROUP_DEPTH = 3;

/** True when a node is a group (carries combinator/children) vs. a leaf rule. */
export function isGroup(node: ValidationNode | null | undefined): node is ValidationGroup {
  return typeof node === 'object' && node != null && ('children' in node || 'combinator' in node);
}

/** Generate a short unique id for a rule or group. */
export function newValidationId(prefix = 'v'): string {
  return `${prefix}_${crypto.randomUUID().slice(0, 8)}`;
}

/**
 * Normalise `config.validations` to a root group. A flat list (legacy) — or any
 * value without an explicit root group — becomes an implicit top-level AND
 * group, preserving the behaviour where every rule had to pass.
 */
export function asRootGroup(raw: unknown): ValidationGroup {
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    const obj = raw as Record<string, unknown>;
    if ('children' in obj || 'combinator' in obj) {
      return {
        id: typeof obj.id === 'string' ? obj.id : newValidationId('g'),
        combinator: (obj.combinator as ValidationCombinator) ?? 'AND',
        children: Array.isArray(obj.children) ? (obj.children as ValidationNode[]) : [],
        message: typeof obj.message === 'string' ? obj.message : undefined,
      };
    }
  }
  const children = Array.isArray(raw) ? (raw as ValidationNode[]) : [];
  return { id: newValidationId('g'), combinator: 'AND', children };
}

/** Read the root validation group from a field config. */
export function readRoot(config: Record<string, unknown> | undefined): ValidationGroup {
  return asRootGroup(config?.validations);
}

/** Count the leaf rules contained in a node (used for the tab badge). */
export function countLeafRules(node: ValidationNode): number {
  if (isGroup(node)) {
    return node.children.reduce((n, child) => n + countLeafRules(child), 0);
  }
  return 1;
}

/** Count the leaf rules configured on a field (0 = none). */
export function countRules(config: Record<string, unknown> | undefined): number {
  return countLeafRules(readRoot(config));
}

// Mirrors contains_jinja() in packages/core/templates/parser.py: `s` lets a
// block span line breaks, as Jinja does.
const JINJA = /\{\{.*?\}\}|\{%.*?%\}/s;

/** True when the value carries an unresolved template (rendered on the worker). */
export function valueHasTemplate(value: unknown): boolean {
  return typeof value === 'string' && JINJA.test(value);
}

function resolveOperand(
  operand: ValidationOperand | undefined,
  values: Record<string, unknown>,
): unknown | undefined {
  if (!operand) return undefined;
  if (operand.kind === 'value') return operand.value;
  if (operand.kind === 'field') return values[operand.field_id ?? ''];
  // variable refs are resolved on the backend only
  return undefined;
}

function asNumber(v: unknown): number | null {
  const trimmed = typeof v === 'string' ? v.trim() : v;
  if (trimmed === null || trimmed === undefined || trimmed === '') return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : null;
}

export { isSafeClientRegexPattern };

function buildClientRegex(pattern: string): { regex: RegExp | null; error: string | null } {
  // Unsafe patterns are not compiled on the main thread: return neither a regex
  // nor an error so the caller skips the check and defers to the authoritative
  // backend validator (avoids ReDoS in the browser). Syntactically invalid
  // patterns still fail closed with an error.
  if (!isSafeClientRegexPattern(pattern)) {
    return { regex: null, error: null };
  }
  try {
    // Semgrep FP: pattern is gated by isSafeClientRegexPattern() + try/catch.
    return { regex: new RegExp(pattern), error: null }; // nosemgrep
  } catch {
    return { regex: null, error: `Invalid regex pattern /${pattern}/` };
  }
}

/**
 * Client mirror of the backend validator. Returns error messages (empty = ok).
 * Rules whose operand can't be resolved client-side (variable refs) are skipped;
 * the backend resolver is authoritative for those.
 */
export function validateFieldValue(
  fieldType: string,
  config: Record<string, unknown> | undefined,
  value: unknown,
  values: Record<string, unknown>,
): string[] {
  const root = readRoot(config);
  if (root.children.length === 0) return [];

  // Values containing an unresolved template are validated on the backend after
  // the worker renders them — don't flag them inline here.
  if (valueHasTemplate(value)) return [];

  const result = evalNode(fieldType, root, value, values);
  return result.status === 'fail' ? result.messages : [];
}

type NodeStatus = 'pass' | 'fail' | 'skip';
interface NodeResult {
  status: NodeStatus;
  messages: string[];
}

function evalNode(
  fieldType: string,
  node: ValidationNode,
  value: unknown,
  values: Record<string, unknown>,
): NodeResult {
  if (!isGroup(node)) return evalRuleNode(fieldType, node, value, values);

  const combinator = node.combinator ?? 'AND';
  const children = node.children ?? [];
  if (children.length === 0) return { status: 'pass', messages: [] };

  const results = children.map((child) => evalNode(fieldType, child, value, values));
  const override = node.message?.trim();

  if (combinator === 'OR') {
    if (results.some((r) => r.status === 'pass')) return { status: 'pass', messages: [] };
    if (results.some((r) => r.status === 'skip')) return { status: 'skip', messages: [] };
    const msg = override || composeGroupMessage(fieldType, node, values);
    return { status: 'fail', messages: [msg] };
  }

  if (combinator === 'NOT') {
    // NOT negates the AND of its children: it fails when every child passes.
    if (results.some((r) => r.status === 'skip')) return { status: 'skip', messages: [] };
    const innerFails = results.some((r) => r.status === 'fail');
    if (innerFails) return { status: 'pass', messages: [] };
    const msg = override || composeGroupMessage(fieldType, node, values);
    return { status: 'fail', messages: [msg] };
  }

  // AND (default): all children must pass; collect each failure's message.
  const collected: string[] = [];
  for (const r of results) {
    if (r.status === 'fail') collected.push(...r.messages);
  }
  if (collected.length === 0) {
    // Nothing failed; a skipped child leaves the group unknown, so a NOT around
    // it does not turn it into a failure (as on the server).
    return { status: results.some((r) => r.status === 'skip') ? 'skip' : 'pass', messages: [] };
  }
  return { status: 'fail', messages: override ? [override] : collected };
}

function evalRuleNode(
  fieldType: string,
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
): NodeResult {
  const isVarOperand = rule.operand?.kind === 'variable' || rule.operand2?.kind === 'variable';
  if (isVarOperand) return { status: 'skip', messages: [] }; // backend-authoritative

  const result =
    fieldType === 'core.number'
      ? evalNumber(rule, value, values)
      : fieldType === 'core.text'
        ? evalText(rule, value, values)
        : fieldType === 'core.enum'
          ? evalEnum(rule, value, values)
          : fieldType === 'core.multi_enum'
            ? evalMultiEnum(rule, value, values)
            : fieldType === 'files.repository_file'
              ? evalFile(rule, value, values)
              : fieldType === 'core.time_window'
                ? evalWindow(rule, value, values)
                : fieldType === 'inventory.device'
                  ? evalDevice(rule, value, values)
                  : null;

  if (result === null) return { status: 'skip', messages: [] };
  if (result.ok) return { status: 'pass', messages: [] };
  return { status: 'fail', messages: [rule.message?.trim() || result.message] };
}

/** Short human-readable phrase describing a node (used to compose group messages). */
function phrase(fieldType: string, node: ValidationNode, values: Record<string, unknown>): string {
  if (isGroup(node)) {
    const parts = node.children.map((c) => phrase(fieldType, c, values)).filter(Boolean);
    if (parts.length === 0) return '';
    if (node.combinator === 'NOT') return `not (${parts.join(' and ')})`;
    const sep = node.combinator === 'OR' ? ' or ' : ' and ';
    const joined = parts.join(sep);
    return parts.length > 1 ? `(${joined})` : joined;
  }
  // Use a sample value so the auto-message renders (it is value-independent).
  const sample: unknown =
    fieldType === 'core.number'
      ? 0
      : fieldType === 'core.multi_enum' ||
          fieldType === 'files.repository_file' ||
          fieldType === 'inventory.device'
        ? []
        : '';
  const r =
    fieldType === 'core.number'
      ? evalNumber(node, sample, values)
      : fieldType === 'core.text'
        ? evalText(node, sample, values)
        : fieldType === 'core.enum'
          ? evalEnum(node, sample, values)
          : fieldType === 'core.multi_enum'
            ? evalMultiEnum(node, sample, values)
            : fieldType === 'files.repository_file'
              ? evalFile(node, sample, values)
              : fieldType === 'core.time_window'
                ? evalWindow(node, sample, values)
                : fieldType === 'inventory.device'
                  ? evalDevice(node, sample, values)
                  : null;
  const msg = r?.message ?? '';
  return msg.startsWith('Must ') ? msg.slice(5) : msg;
}

/** Auto-compose a failure message for an OR/NOT group from its children. */
function composeGroupMessage(
  fieldType: string,
  group: ValidationGroup,
  values: Record<string, unknown>,
): string {
  const parts = group.children.map((c) => phrase(fieldType, c, values)).filter(Boolean);
  if (group.combinator === 'OR') return `Must satisfy at least one of: ${parts.join('; ')}`;
  if (group.combinator === 'NOT') {
    return parts.length === 1
      ? `Must not satisfy: ${parts[0]}`
      : `Must not satisfy all of: ${parts.join('; ')}`;
  }
  return `Must satisfy: ${parts.join('; ')}`;
}

function evalNumber(
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
): { ok: boolean; message: string } | null {
  const v = asNumber(value);
  if (v === null) return null;

  if (rule.op === 'mod_eq') {
    const divisor = asNumber(resolveOperand(rule.operand, values));
    const remainder = asNumber(resolveOperand(rule.operand2, values));
    if (divisor === null || divisor === 0 || remainder === null) return null;
    const canonicalDivisor = divisor < 0 ? Math.abs(divisor) : divisor;
    if (remainder < 0 || remainder >= canonicalDivisor) {
      return {
        ok: false,
        message: `Must satisfy value % ${canonicalDivisor} == ${remainder}`,
      };
    }
    // Compare via the quotient so float rounding doesn't spuriously fail
    // (mirrors the backend).
    const quotient = (v - remainder) / canonicalDivisor;
    return {
      ok: Math.abs(quotient - Math.round(quotient)) < 1e-9,
      message: `Must satisfy value % ${canonicalDivisor} == ${remainder}`,
    };
  }

  const o = asNumber(resolveOperand(rule.operand, values));
  if (o === null) return null;
  switch (rule.op) {
    case 'eq':
      return { ok: v === o, message: `Must equal ${o}` };
    case 'ne':
      return { ok: v !== o, message: `Must not equal ${o}` };
    case 'gt':
      return { ok: v > o, message: `Must be greater than ${o}` };
    case 'lt':
      return { ok: v < o, message: `Must be less than ${o}` };
    case 'gte':
      return { ok: v >= o, message: `Must be ≥ ${o}` };
    case 'lte':
      return { ok: v <= o, message: `Must be ≤ ${o}` };
    default:
      return null;
  }
}

function evalText(
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
): { ok: boolean; message: string } | null {
  const s = value == null ? '' : String(value);
  const operand = resolveOperand(rule.operand, values);
  const os = operand == null ? '' : String(operand);

  switch (rule.op) {
    case 'eq':
      return { ok: s === os, message: `Must equal '${os}'` };
    case 'ne':
      return { ok: s !== os, message: `Must not equal '${os}'` };
    case 'regex': {
      const { regex, error } = buildClientRegex(os);
      if (!regex) return error ? { ok: false, message: error } : null;
      // Too costly to match in the browser: the server checks it.
      if (!fitsClientRegexBudget(os, s.length)) return null;
      return { ok: regex.test(s), message: `Must match /${os}/` };
    }
    case 'not_regex': {
      const { regex, error } = buildClientRegex(os);
      if (!regex) return error ? { ok: false, message: error } : null;
      // Too costly to match in the browser: the server checks it.
      if (!fitsClientRegexBudget(os, s.length)) return null;
      return { ok: !regex.test(s), message: `Must not match /${os}/` };
    }
    case 'starts_with':
      return { ok: s.startsWith(os), message: `Must start with '${os}'` };
    case 'ends_with':
      return { ok: s.endsWith(os), message: `Must end with '${os}'` };
    case 'contains':
      return { ok: s.includes(os), message: `Must contain '${os}'` };
    case 'not_contains':
      return { ok: !s.includes(os), message: `Must not contain '${os}'` };
    case 'allowed_chars': {
      const set = new Set(os.split(''));
      return { ok: [...s].every((c) => set.has(c)), message: `May only contain: ${os}` };
    }
    case 'forbidden_chars': {
      const set = new Set(os.split(''));
      return { ok: ![...s].some((c) => set.has(c)), message: `May not contain: ${os}` };
    }
    case 'is_lower':
      return { ok: s === s.toLowerCase(), message: 'Must be lowercase' };
    case 'is_upper':
      return { ok: s === s.toUpperCase(), message: 'Must be uppercase' };
    case 'single_line':
      return { ok: !/[\r\n]/.test(s), message: 'Must be a single line' };
    case 'multi_line':
      return { ok: /[\r\n]/.test(s), message: 'Must span multiple lines' };
    case 'len_eq':
    case 'len_gt':
    case 'len_lt':
    case 'len_gte':
    case 'len_lte': {
      const target = asNumber(operand);
      if (target === null) return null;
      const len = s.length;
      const checks: Record<string, { ok: boolean; message: string }> = {
        len_eq: { ok: len === target, message: `Length must equal ${target}` },
        len_gt: { ok: len > target, message: `Length must be greater than ${target}` },
        len_lt: { ok: len < target, message: `Length must be less than ${target}` },
        len_gte: { ok: len >= target, message: `Length must be ≥ ${target}` },
        len_lte: { ok: len <= target, message: `Length must be ≤ ${target}` },
      };
      return checks[rule.op] ?? null;
    }
    default: {
      const format = TEXT_FORMATS[rule.op];
      return format ? { ok: format.check(s), message: `Must be ${format.label}` } : null;
    }
  }
}

/** Format rule → its check and how the message names it (as on the server). */
const TEXT_FORMATS: Record<string, { check: (value: string) => boolean; label: string }> = {
  is_ipv4: { check: isValidIpv4, label: 'an IPv4 address, e.g. 192.0.2.10' },
  is_ipv6: { check: isValidIpv6, label: 'an IPv6 address, e.g. 2001:db8::1' },
  is_ip: { check: isValidIp, label: 'an IP address, e.g. 192.0.2.10 or 2001:db8::1' },
  is_cidr: { check: isValidCidr, label: 'a network with a prefix length, e.g. 10.0.0.0/24' },
  is_hostname: { check: isValidHostname, label: 'a host name, e.g. core-sw1.example.net' },
  is_mac: { check: isValidMac, label: 'a MAC address, e.g. 00:1a:2b:3c:4d:5e' },
  is_email: { check: isValidEmail, label: 'an e-mail address' },
  is_url: { check: isValidUrl, label: 'a web address starting with http:// or https://' },
};

// ── Maintenance window rules (mirror of _eval_window in the backend) ──────────

const WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
const WEEKDAYS_FULL = [
  'monday',
  'tuesday',
  'wednesday',
  'thursday',
  'friday',
  'saturday',
  'sunday',
];
const WEEKDAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const CLOCK_TIME = /^([01]?[0-9]|2[0-3]):([0-5][0-9])$/;
const MINUTES_PER_DAY = 1440;
const DAY_MS = 86_400_000;

/** A wall clock `YYYY-MM-DDTHH:MM` as ms on a clock with no zone (read as UTC). */
function wallMs(wall: string): number {
  const date = new Date(0);
  date.setUTCFullYear(
    Number(wall.slice(0, 4)),
    Number(wall.slice(5, 7)) - 1,
    Number(wall.slice(8, 10)),
  );
  date.setUTCHours(Number(wall.slice(11, 13)), Number(wall.slice(14, 16)), 0, 0);
  return date.getTime();
}

/** The seconds (as ms) past the whole minute of an instant. */
function secondsOf(ms: number): number {
  return ((ms % 60_000) + 60_000) % 60_000;
}

/** The weekdays a rule lists (0 = Monday), in week order: "Sat, sunday". */
export function parseWeekdays(raw: unknown): number[] {
  if (raw == null) return [];
  const text = Array.isArray(raw) ? raw.map(String).join(' ') : String(raw);
  const days = new Set<number>();
  for (const part of text.split(/[,;\s]+/)) {
    const name = part.trim().toLowerCase();
    const index =
      WEEKDAYS.indexOf(name) !== -1 ? WEEKDAYS.indexOf(name) : WEEKDAYS_FULL.indexOf(name);
    if (index !== -1) days.add(index);
  }
  return [...days].sort((a, b) => a - b);
}

/**
 * A number of minutes: a number, or text of plain digits such as "90" or
 * "1.5" (as the server reads it: "1_0", "0x10" or " 10" are no number).
 */
export function parseMinutes(raw: unknown): number | null {
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : null;
  if (typeof raw === 'string' && /^[0-9]+(\.[0-9]+)?$/.test(raw)) return Number(raw);
  return null;
}

/** Minutes after midnight of a time of day such as "22:00"; null when not one. */
export function parseClockTime(raw: unknown): number | null {
  if (typeof raw !== 'string') return null;
  const match = CLOCK_TIME.exec(raw.trim());
  return match ? Number(match[1]) * 60 + Number(match[2]) : null;
}

function clockLabel(minutes: number): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}`;
}

function joinOr(parts: string[]): string {
  if (parts.length <= 1) return parts.join('');
  return `${parts.slice(0, -1).join(', ')} or ${parts[parts.length - 1]}`;
}

/**
 * Maintenance window rules. The length counts real minutes; days and hours of
 * the day are read on the wall clock of the window's zone. A window that is
 * not complete yet passes: the field says what is missing itself. `now` (ms)
 * is what the lead-time rules count from; the server's clock by default.
 */
export function evalWindow(
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
  now: number = serverNow(),
): { ok: boolean; message: string } | null {
  const facts =
    value && typeof value === 'object' ? windowFacts(value as Partial<TimeWindowValue>) : null;
  const length = facts ? (facts.end - facts.start) / 60_000 : 0;
  const operand = resolveOperand(rule.operand, values);

  switch (rule.op) {
    case 'duration_gte':
    case 'duration_lte':
    case 'lead_gte':
    case 'lead_lte': {
      const limit = parseMinutes(operand);
      if (limit === null || limit < 0) return null;
      const shown = formatLength(Math.round(limit));
      if (rule.op === 'duration_gte')
        return { ok: !facts || length >= limit, message: `Must be at least ${shown} long` };
      if (rule.op === 'duration_lte')
        return { ok: !facts || length <= limit, message: `Must be at most ${shown} long` };
      const lead = facts ? (facts.start - now) / 60_000 : 0;
      if (rule.op === 'lead_gte')
        return { ok: !facts || lead >= limit, message: `Must start at least ${shown} from now` };
      return { ok: !facts || lead <= limit, message: `Must start at most ${shown} from now` };
    }
    case 'weekday_in': {
      const days = parseWeekdays(operand);
      if (days.length === 0) return null;
      const message = `Must start on ${joinOr(days.map((day) => WEEKDAY_LABELS[day]))}`;
      if (!facts) return { ok: true, message };
      const [year, month, day] = facts.localStart.slice(0, 10).split('-').map(Number);
      const date = new Date(0);
      date.setUTCFullYear(year, month - 1, day);
      // getUTCDay counts from Sunday; the rule counts from Monday.
      return { ok: days.includes((date.getUTCDay() + 6) % 7), message };
    }
    case 'within_hours': {
      const opens = parseClockTime(operand);
      const closes = parseClockTime(resolveOperand(rule.operand2, values));
      if (opens === null || closes === null) return null;
      const message = `Must lie between ${clockLabel(opens)} and ${clockLabel(closes)}`;
      if (!facts) return { ok: true, message };
      // The daily span may cross midnight; the same time twice is the whole
      // day, which any window lies in.
      const span = (closes - opens + MINUTES_PER_DAY) % MINUTES_PER_DAY;
      if (span === 0) return { ok: true, message };
      // Compared on the wall clock of the window's zone, seconds included:
      // on the night the clocks change, 22:00 to 06:00 is 7 or 9 real hours.
      // Every zone's offset is whole minutes, so the seconds are the instant's.
      const startWall = wallMs(facts.localStart) + secondsOf(facts.start);
      const endWall = wallMs(facts.localEnd) + secondsOf(facts.end);
      const offset = ((((startWall % DAY_MS) - opens * 60_000) % DAY_MS) + DAY_MS) % DAY_MS;
      const opening = startWall - offset;
      const closing = opening + span * 60_000;
      // Both ends are checked: in the hour the clocks repeat, a window can
      // end at an earlier wall-clock time than it starts.
      return {
        ok: offset < span * 60_000 && endWall >= opening && endWall <= closing,
        message,
      };
    }
    default:
      return null;
  }
}

// ── Device target rules (mirror of _eval_device in the backend) ────────────────

/** How each device rule names what it asks for, as the server words it. */
const DEVICE_RULE_PHRASES: Record<string, (operand: unknown, operand2: unknown) => string> = {
  platform_in: (operand) =>
    `Must have the platform ${String(operand ?? '')
      .split(/[,;\s]+/)
      .map((name) => name.trim().toLowerCase())
      .filter(Boolean)
      .join(' or ')}`,
  same_site: () => 'Must all be at one site',
  tag_eq: (operand, operand2) =>
    `Must have the tag ${String(operand ?? '').trim()} = '${operand2 == null ? '' : String(operand2)}'`,
  state_in: (operand) =>
    `Must be in the state ${String(operand ?? '')
      .split(/[,;\s]+/)
      .map((name) => name.trim().toLowerCase())
      .filter(Boolean)
      .join(' or ')}`,
  is_synced: () => 'Must still be reported by its inventory source',
};

/**
 * Device target rules. The form holds only the picked device ids, so it checks
 * how many there are; the rules on each device's platform, site, tags and
 * state need the device records and are checked when the run is created. A
 * device query is resolved then too, so none of its rules is checked here.
 */
export function evalDevice(
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
): { ok: boolean; message: string } | null {
  if (isDeviceQueryValue(value)) return null;
  // A device picked twice is one device, as on the server.
  const items = [
    ...new Set(
      (Array.isArray(value) ? value : value == null || value === '' ? [] : [value]).map(String),
    ),
  ];

  if (rule.op === 'count_eq' || rule.op === 'count_gte' || rule.op === 'count_lte') {
    const target = asNumber(resolveOperand(rule.operand, values));
    if (target === null) return null;
    const n = Math.trunc(target);
    const noun = n === 1 ? 'device' : 'devices';
    const count = items.length;
    if (rule.op === 'count_eq')
      return { ok: count === n, message: `Must pick exactly ${n} ${noun}` };
    if (rule.op === 'count_gte')
      return { ok: count >= n, message: `Must pick at least ${n} ${noun}` };
    return { ok: count <= n, message: `Must pick at most ${n} ${noun}` };
  }

  // Known to the server only; the message is still given for a group's
  // wording when nothing is picked.
  const phrase = DEVICE_RULE_PHRASES[rule.op];
  if (!phrase || items.length > 0) return null;
  return {
    ok: true,
    message: phrase(resolveOperand(rule.operand, values), resolveOperand(rule.operand2, values)),
  };
}

function evalEnum(
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
): { ok: boolean; message: string } | null {
  // Single-select exposes only eq/ne; reuse the text comparison for those and
  // skip anything else so the client matches the backend's catalog gate.
  if (rule.op !== 'eq' && rule.op !== 'ne') return null;
  return evalText(rule, value, values);
}

function evalMultiEnum(
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
): { ok: boolean; message: string } | null {
  const items = Array.isArray(value) ? value : value == null || value === '' ? [] : [value];
  const selected = items.map((item) => String(item));
  const count = selected.length;

  if (rule.op === 'count_eq' || rule.op === 'count_gte' || rule.op === 'count_lte') {
    const target = asNumber(resolveOperand(rule.operand, values));
    if (target === null) return null;
    const n = Math.trunc(target);
    if (rule.op === 'count_eq') return { ok: count === n, message: `Must select exactly ${n}` };
    if (rule.op === 'count_gte') return { ok: count >= n, message: `Must select at least ${n}` };
    return { ok: count <= n, message: `Must select at most ${n}` }; // count_lte
  }

  if (rule.op === 'includes' || rule.op === 'excludes') {
    const operand = resolveOperand(rule.operand, values);
    const operandStr = operand == null ? '' : String(operand);
    const has = selected.includes(operandStr);
    return rule.op === 'includes'
      ? { ok: has, message: `Must include '${operandStr}'` }
      : { ok: !has, message: `Must not include '${operandStr}'` };
  }

  return null;
}

// ── Repository file rules (mirror of _eval_file in the backend) ───────────────

function fileItems(value: unknown): unknown[] {
  if (value == null || value === '') return [];
  return Array.isArray(value) ? value : [value];
}

/**
 * Fail naming the failed files; with none failed, unchecked (null) when a
 * file could not be checked (a template names it), as on the server.
 */
function notMetBy(
  message: string,
  failed: string[],
  skipped = false,
): { ok: boolean; message: string } | null {
  if (failed.length === 0) return skipped ? null : { ok: true, message };
  const more = failed.length > 3 ? ` and ${failed.length - 3} more` : '';
  return { ok: false, message: `${message} (not met by ${failed.slice(0, 3).join(', ')}${more})` };
}

/**
 * Repository file rules. The run form holds only each file's reference, so
 * the rules on a file's size, content type, metadata and checksums are left
 * to the server (skipped here); count, name and extension are checked.
 */
function evalFile(
  rule: ValidationRule,
  value: unknown,
  values: Record<string, unknown>,
): { ok: boolean; message: string } | null {
  const items = fileItems(value);
  const operand = resolveOperand(rule.operand, values);

  if (rule.op === 'count_eq' || rule.op === 'count_gte' || rule.op === 'count_lte') {
    const target = asNumber(operand);
    if (target === null) return null;
    const n = Math.trunc(target);
    const noun = n === 1 ? 'file' : 'files';
    const count = items.length;
    if (rule.op === 'count_eq')
      return { ok: count === n, message: `Must pick exactly ${n} ${noun}` };
    if (rule.op === 'count_gte')
      return { ok: count >= n, message: `Must pick at least ${n} ${noun}` };
    return { ok: count <= n, message: `Must pick at most ${n} ${noun}` };
  }

  const names = items.map(fileItemName).filter((name): name is string => name !== null);
  // A file a template names can neither pass nor fail a name rule.
  const unnamed = names.length < items.length;

  if (rule.op === 'name_regex') {
    const pattern = operand == null ? '' : String(operand);
    const { regex, error } = buildClientRegex(pattern);
    if (error) return { ok: false, message: error };
    if (!regex) return null;
    // Too costly to match in the browser: the server checks it.
    if (names.some((name) => !fitsClientRegexBudget(pattern, name.length))) return null;
    return notMetBy(
      `Must have a file name matching /${pattern}/`,
      names.filter((name) => !regex.test(name)),
      unnamed,
    );
  }

  if (rule.op === 'ext_in') {
    const extensions = parseExtensions(operand);
    if (extensions.length === 0) return null;
    return notMetBy(
      `Must have the extension ${extensions.map((e) => `.${e}`).join(' or ')}`,
      names.filter((name) => !hasExtension(name, extensions)),
      unnamed,
    );
  }

  // Size, content type, metadata and checksums: known to the server only.
  if (items.length > 0) return null;
  switch (rule.op) {
    case 'size_lte':
    case 'size_gte': {
      const limit = asNumber(operand);
      if (limit === null || limit < 0) return null;
      const word = rule.op === 'size_lte' ? 'at most' : 'at least';
      return { ok: true, message: `Must be ${word} ${limit} MB` };
    }
    case 'content_type_eq':
      return { ok: true, message: `Must have the content type ${String(operand ?? '').trim()}` };
    case 'metadata_eq': {
      const wanted = resolveOperand(rule.operand2, values);
      return {
        ok: true,
        message: `Must have attribute ${String(operand ?? '').trim()} = '${wanted == null ? '' : String(wanted)}'`,
      };
    }
    case 'has_md5':
      return { ok: true, message: 'Must have an MD5 checksum stored' };
    case 'has_sha512':
      return { ok: true, message: 'Must have a SHA-512 checksum stored' };
    default:
      return null;
  }
}

// ── Whole-form readiness (shared by the run form and the run-summary gate) ─────

export interface ContractFieldIssue {
  fieldId: string;
  label: string;
  messages: string[];
  /** `required`: nothing entered yet; `invalid`: the entered value breaks a rule. */
  kind: 'required' | 'invalid';
  /** The field's own input already shows this message (a window's bad time). */
  shownByInput?: boolean;
}

/**
 * Collect blocking issues for a submitted contract: required-but-empty fields
 * and fields whose values fail their validation rules. Hidden (`visible_when`)
 * and disabled (`enabled_when`) fields are skipped, matching the authoritative
 * resolver. Shared by the Start Run gate and RunFlowForm's submit check so the
 * two can't diverge (a required field that is conditionally disabled must not
 * block submission, and rule failures must be surfaced in both).
 */
export function collectContractIssues(
  contract: CompiledInterfaceContract,
  values: Record<string, unknown>,
): ContractFieldIssue[] {
  const issues: ContractFieldIssue[] = [];
  for (const [fieldId, field] of Object.entries(contract.fields ?? {})) {
    const visible = field.visible_when ? contractConditionState(field.visible_when, values) : true;
    const enabled = field.enabled_when ? contractConditionState(field.enabled_when, values) : true;
    // Hidden or disabled: skipped, as the resolver skips it. Undecided (a
    // condition too costly for the browser to match): shown, but it blocks
    // nothing here, because the server may find the field inactive.
    if (visible !== true || enabled !== true) continue;

    const value = values[fieldId];
    const label = field.label || fieldId;
    const required = field.required_when
      ? evaluateContractCondition(field.required_when, values, false)
      : field.required;

    // A configured default satisfies a required field. The authoritative
    // resolver (resolve_contract_inputs) applies `default_value` for an absent
    // field *before* the required check, so an empty field with a default is
    // not actually missing — the default (a literal, or a template the worker
    // renders at run time) is submitted in its place. Device-target fields are
    // the exception: they route to related_targets and are validated by the
    // targeting path, not the resolver's default logic, so a default there does
    // not stand in for a selection — unless the default is a device query,
    // which run creation resolves itself when the field is absent (never set;
    // a cleared picker sends [] and gets no default). Mirror this so the run
    // gate agrees with the backend instead of blocking a field the backend
    // would fill.
    const resolverAppliesDefault =
      field.default_value != null &&
      (field.routes_to !== 'related_targets' ||
        (value === undefined && isDeviceQueryValue(field.default_value)));

    if (required && isFieldValueEmpty(field.type, value) && !resolverAppliesDefault) {
      issues.push({ fieldId, label, messages: [`${label} is required.`], kind: 'required' });
      continue;
    }
    if (field.type === 'core.time_window') {
      const problem = isFieldValueEmpty(field.type, value)
        ? null
        : timeWindowProblem(value as Partial<TimeWindowValue>);
      if (problem) {
        issues.push({
          fieldId,
          label,
          messages: [problem],
          kind: 'invalid',
          shownByInput: true,
        });
        continue;
      }
      // A complete window goes on to its rules, like any other value.
    }
    if (!isFieldValueEmpty(field.type, value)) {
      const errors = validateFieldValue(
        field.type,
        (field.config ?? {}) as Record<string, unknown>,
        value,
        values,
      );
      if (errors.length > 0) issues.push({ fieldId, label, messages: errors, kind: 'invalid' });
    }
  }
  return issues;
}

/** True when the submitted values satisfy every visible + enabled field. */
export function isContractReady(
  contract: CompiledInterfaceContract,
  values: Record<string, unknown>,
): boolean {
  return collectContractIssues(contract, values).length === 0;
}

function holdsTemplate(value: unknown): boolean {
  if (Array.isArray(value)) return value.some(holdsTemplate);
  if (value !== null && typeof value === 'object') return Object.values(value).some(holdsTemplate);
  return valueHasTemplate(value);
}

/**
 * The form values to send as a run's or schedule's inputs. Only the fields the
 * interface declares go: the API refuses others on a manual run. A templated
 * default the form filled in and nobody changed stays out too, so the API
 * applies the author's default itself; sent as the caller's own value, it
 * would need the right to edit the flow.
 */
export function contractValuesToSubmit(
  contract: CompiledInterfaceContract,
  values: Record<string, unknown>,
): Record<string, unknown> {
  const submitted: Record<string, unknown> = {};
  for (const [fieldId, value] of Object.entries(values)) {
    const field = contract.fields?.[fieldId];
    if (!field) continue;
    // An optional window left without a start is not a window: sending it
    // would fail on the server, which reads every sent window.
    if (field.type === 'core.time_window' && isTimeWindowEmpty(value)) continue;
    const untouchedTemplateDefault =
      holdsTemplate(field.default_value) &&
      JSON.stringify(value) === JSON.stringify(field.default_value);
    if (!untouchedTemplateDefault) submitted[fieldId] = value;
  }
  return submitted;
}
