// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A step's target selectors against what its handler takes.
 *
 * A handler declares the targets its steps take (roles, IP addresses, more
 * than one role), and the API refuses to save IP targets on a handler that
 * takes none and a second role on one that takes one. The editor offers only
 * the fields a handler takes, so these helpers keep a step from ending up
 * with targets it can neither save nor remove: switching handler drops what
 * the new one does not take, and a step that already carries such targets
 * (a flow stored before the rule) still gets a field to remove them from.
 * Roles on a handler that takes none are saved (they still fill
 * `{{ device }}` and `{{ devices }}`), and a step carrying them gets a field
 * that shows them and removes them but adds none.
 *
 * Kept free of React and the API client so the E2E unit specs can import it.
 */
import type { FieldSchema, HandlerSchema, HandlerTargetingConfig } from './handlerTypes';

type TargetSelector = Record<string, unknown>;

/** Field key of the editor's IP target list (see createTargetingFields). */
export const IP_TARGETS_FIELD_KEY = '_target_ips';
/** Field key of the editor's target picker (see createTargetingFields). */
export const ROLE_TARGETS_FIELD_KEY = '_target_roles';

const STRANDED_IP_HELPER_TEXT =
  'This step type does not use IP targets. Remove them before saving.';
const EXTRA_ROLES_HELPER_TEXT =
  'This step type takes one target. Keep one and remove the others before saving.';
const UNUSED_ROLES_HELPER_TEXT =
  'This step type does not use targets, but they still fill {{ device }} and {{ devices }} in its settings.';

/** Selector type that narrows a role to the devices a run-time value names. */
export const ROLE_MEMBER_SELECTOR = 'role_member';

/** Device value the editor suggests for a step inside a for-each loop. */
export const LOOP_ITEM_DEVICE = '{{ loop.item }}';

/** Whether a selector targets a role: all of it (`role`) or some devices (`role_member`). */
export function isRoleSelector(selector: TargetSelector): boolean {
  return selector.type === 'role' || selector.type === ROLE_MEMBER_SELECTOR;
}

function selectorRole(selector: TargetSelector): string | undefined {
  if (!isRoleSelector(selector) || typeof selector.role !== 'string') return undefined;
  const role = selector.role.trim();
  return role || undefined;
}

/**
 * Every device value of each role `role_member` selectors narrow, by role,
 * in selector order. A role targeted whole has no entry. Several values for
 * one role (only YAML or the API can store that) target their union.
 */
export function roleDeviceValueLists(
  selectors: TargetSelector[] | undefined,
): Record<string, string[]> {
  // No prototype: a role named `constructor` or `toString` must not read an
  // inherited property as its device values.
  const values: Record<string, string[]> = Object.create(null);
  for (const selector of selectors ?? []) {
    const role = selectorRole(selector);
    if (role && selector.type === ROLE_MEMBER_SELECTOR && typeof selector.device === 'string') {
      (values[role] ??= []).push(selector.device);
    }
  }
  return values;
}

/**
 * The device value of each role a `role_member` selector narrows, by role.
 * A role targeted whole has no entry. When a step carries several
 * `role_member` selectors for one role, this is the first one's value: the
 * one the editor edits (the others are listed beside it, see
 * {@link roleDeviceValueLists}).
 */
export function roleDeviceValues(selectors: TargetSelector[] | undefined): Record<string, string> {
  const values: Record<string, string> = Object.create(null);
  const lists = roleDeviceValueLists(selectors);
  for (const role in lists) values[role] = lists[role][0];
  return values;
}

/**
 * The role selectors after the target picker selects `roles`, in that order.
 * A role that stays keeps every selector it had, so a step with two
 * `role_member` selectors for one role keeps both when another role is
 * toggled; a newly selected role targets the whole role.
 */
export function roleSelectorsFor(
  selectors: TargetSelector[] | undefined,
  roles: string[],
): TargetSelector[] {
  return roles.flatMap((role) => {
    const kept = (selectors ?? []).filter((selector) => selectorRole(selector) === role);
    return kept.length > 0 ? kept : [{ type: 'role', role }];
  });
}

/**
 * `selectors` with `role` set to target the devices `device` names, keeping
 * every other selector in place. The first selector of `role` takes the
 * value and any further `role_member` ones stay; a blank value targets the
 * whole role again and drops them all for one `role` selector.
 */
export function withRoleDevice(
  selectors: TargetSelector[] | undefined,
  role: string,
  device: string,
): TargetSelector[] {
  const whole = !device.trim();
  let first = true;
  const result: TargetSelector[] = [];
  for (const selector of selectors ?? []) {
    if (selectorRole(selector) !== role) {
      result.push(selector);
    } else if (first) {
      first = false;
      result.push(whole ? { type: 'role', role } : { type: ROLE_MEMBER_SELECTOR, role, device });
    } else if (!whole) {
      result.push(selector);
    }
  }
  return result;
}

/** The distinct role names a step's selectors name, in order. */
export function selectedRoleNames(selectors: TargetSelector[] | undefined): string[] {
  return Array.from(
    new Set((selectors ?? []).map(selectorRole).filter((role): role is string => !!role)),
  );
}

function hasIpSelectors(selectors: TargetSelector[] | undefined): boolean {
  return (selectors ?? []).some((selector) => selector.type === 'ip');
}

/**
 * The selectors a handler with `targeting` takes, out of a step's current
 * ones; undefined when none remain. IP selectors go when it takes no IPs,
 * role selectors when it takes no roles, and all roles but the first when it
 * takes one.
 */
export function selectorsForTargeting(
  selectors: TargetSelector[] | undefined,
  targeting: HandlerTargetingConfig | undefined,
): TargetSelector[] | undefined {
  const takesRoles = targeting?.roles !== false;
  const takesIps = targeting?.ips !== false;
  const multiRole = targeting?.multiRole !== false;
  let firstRole: string | undefined;
  const kept = (selectors ?? []).filter((selector) => {
    if (selector.type === 'ip') return takesIps;
    if (!isRoleSelector(selector)) return true;
    if (!takesRoles) return false;
    if (multiRole) return true;
    // One role. Its first selector stays, and so does every further
    // role_member selector of it (each names other devices); a repeated
    // whole-role selector adds nothing and goes.
    const role = selectorRole(selector);
    if (role === undefined) return false;
    if (firstRole === undefined) {
      firstRole = role;
      return true;
    }
    return role === firstRole && selector.type === ROLE_MEMBER_SELECTOR;
  });
  return kept.length > 0 ? kept : undefined;
}

/**
 * The handler's schema with what a step needs to remove targets its handler
 * does not take: an IP target list (with a warning) when the step carries IP
 * targets its handler takes none of, a list of the step's roles (with a note,
 * and no way to add one) when its handler takes no roles, and a warning on
 * the target picker when a single-target step names more than one role.
 * Returns `schema` itself when the step's targets all fit.
 */
export function withStrandedTargetFields(
  schema: HandlerSchema,
  selectors: TargetSelector[] | undefined,
): HandlerSchema {
  const strandedIps = schema.targeting?.ips === false && hasIpSelectors(selectors);
  const unusedRoles = schema.targeting?.roles === false && selectedRoleNames(selectors).length > 0;
  const extraRoles =
    schema.targeting?.multiRole === false && selectedRoleNames(selectors).length > 1;
  if (!strandedIps && !unusedRoles && !extraRoles) return schema;

  let fields = schema.fields;
  if (unusedRoles && !fields.some((field) => field.special === 'target-selectors-roles')) {
    const rolesField: FieldSchema = {
      key: ROLE_TARGETS_FIELD_KEY,
      label: 'Targets',
      type: 'role-select',
      helperText: UNUSED_ROLES_HELPER_TEXT,
      special: 'target-selectors-roles',
      removeOnly: true,
      colSpan: 2,
    };
    fields = [rolesField, ...fields];
  }
  fields = fields.map((field) =>
    extraRoles && field.special === 'target-selectors-roles'
      ? { ...field, helperText: EXTRA_ROLES_HELPER_TEXT }
      : field,
  );
  if (strandedIps && !fields.some((field) => field.special === 'target-selectors-ip')) {
    const ipField: FieldSchema = {
      key: IP_TARGETS_FIELD_KEY,
      label: 'Additional IP Targets',
      type: 'ip-list',
      helperText: STRANDED_IP_HELPER_TEXT,
      special: 'target-selectors-ip',
      colSpan: 2,
    };
    // Where the targeting fields go: after the target picker, else first.
    const rolesIndex = fields.findIndex((field) => field.special === 'target-selectors-roles');
    fields = [...fields.slice(0, rolesIndex + 1), ipField, ...fields.slice(rolesIndex + 1)];
  }
  return { ...schema, fields };
}

/**
 * The roles selected after a click on `role` in the target picker. A
 * selected role is removed; another is added, or replaces the selection when
 * the step takes one target (`multiple` false).
 */
export function toggleRole(selected: string[], role: string, multiple: boolean): string[] {
  if (selected.includes(role)) return selected.filter((existing) => existing !== role);
  return multiple ? [...selected, role] : [role];
}
