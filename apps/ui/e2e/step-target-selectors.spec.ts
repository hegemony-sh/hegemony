// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Unit tests for the step-target helpers in
 * src/pages/FlowGraphEditor/targetSelectors.ts, run as a browserless
 * Playwright spec (the repo has no separate unit-test runner).
 *
 * The API refuses to save IP targets on a handler that takes none and a
 * second target role on a handler that takes one. These cover the editor's
 * side: switching handler drops such targets, and a step that already
 * carries them gets a field to remove them from. Roles on a handler that
 * takes none are saved, and a step carrying them gets a field that lists
 * them for removal.
 */

import { test, expect } from '@playwright/test';

import type { StepHandlerTypeInfo } from '../src/api/contract';
import {
  buildHandlerTypeCatalog,
  type FieldSchema,
  type HandlerSchema,
} from '../src/pages/FlowGraphEditor/handlerTypes';
import {
  roleDeviceValueLists,
  roleDeviceValues,
  roleSelectorsFor,
  selectedRoleNames,
  selectorsForTargeting,
  toggleRole,
  withRoleDevice,
  withStrandedTargetFields,
} from '../src/pages/FlowGraphEditor/targetSelectors';

const IP = { type: 'ip', addresses: ['192.0.2.10'] };
const role = (name: string) => ({ type: 'role', role: name });

const ROLES_FIELD: FieldSchema = {
  key: '_target_roles',
  label: 'Targets',
  type: 'role-select',
  helperText: 'Select the target for this step',
  special: 'target-selectors-roles',
};
const COMMAND_FIELD: FieldSchema = { key: 'command', label: 'Command', type: 'text' };
const UNUSED_ROLES_NOTE =
  'This step type does not use targets, but they still fill {{ device }} and {{ devices }} in its settings.';

function schema(targeting: HandlerSchema['targeting'], fields: FieldSchema[]): HandlerSchema {
  return { handler: 'acme.step', targeting, fields };
}

test.describe('selectorsForTargeting @smoke', () => {
  test('drops IP targets for a handler that takes none', () => {
    expect(
      selectorsForTargeting([role('core'), IP], { roles: true, ips: false, multiRole: true }),
    ).toEqual([role('core')]);
  });

  test('keeps only the first role for a single-target handler', () => {
    expect(
      selectorsForTargeting([role('core'), IP, role('edge'), role('core')], {
        roles: true,
        ips: true,
        multiRole: false,
      }),
    ).toEqual([role('core'), IP]);
  });

  test('drops everything for a handler that takes no targets', () => {
    expect(
      selectorsForTargeting([role('core'), IP], { roles: false, ips: false, multiRole: true }),
    ).toBeUndefined();
  });

  test('keeps every target a handler takes', () => {
    const selectors = [role('core'), role('edge'), IP];
    expect(selectorsForTargeting(selectors, { roles: true, ips: true, multiRole: true })).toEqual(
      selectors,
    );
    expect(selectorsForTargeting(undefined, { roles: true, ips: true })).toBeUndefined();
  });
});

test.describe('withStrandedTargetFields @smoke', () => {
  test('adds an IP list with a warning when the handler takes no IPs', () => {
    const handler = schema({ roles: true, ips: false, multiRole: true }, [
      ROLES_FIELD,
      COMMAND_FIELD,
    ]);

    const result = withStrandedTargetFields(handler, [role('core'), IP]);

    expect(result.fields.map((field) => field.special ?? field.key)).toEqual([
      'target-selectors-roles',
      'target-selectors-ip',
      'command',
    ]);
    expect(result.fields[1].helperText).toBe(
      'This step type does not use IP targets. Remove them before saving.',
    );
  });

  test('adds the IP list first for a handler without a target picker', () => {
    const handler = schema({ roles: false, ips: false }, [COMMAND_FIELD]);

    const result = withStrandedTargetFields(handler, [IP]);

    expect(result.fields.map((field) => field.special ?? field.key)).toEqual([
      'target-selectors-ip',
      'command',
    ]);
  });

  test('lists the roles of a step whose handler takes none, for removal only', () => {
    const handler = schema({ roles: false, ips: false }, [COMMAND_FIELD]);

    const result = withStrandedTargetFields(handler, [role('core'), IP]);

    expect(result.fields.map((field) => field.special ?? field.key)).toEqual([
      'target-selectors-roles',
      'target-selectors-ip',
      'command',
    ]);
    expect(result.fields[0]).toMatchObject({
      label: 'Targets',
      removeOnly: true,
      helperText: UNUSED_ROLES_NOTE,
    });
  });

  test('warns on the target picker when a single-target step names two roles', () => {
    const handler = schema({ roles: true, ips: true, multiRole: false }, [ROLES_FIELD]);

    const result = withStrandedTargetFields(handler, [role('core'), role('edge')]);

    expect(result.fields).toHaveLength(1);
    expect(result.fields[0].helperText).toBe(
      'This step type takes one target. Keep one and remove the others before saving.',
    );
  });

  test('leaves the schema alone when every target fits', () => {
    const handler = schema({ roles: true, ips: false, multiRole: false }, [ROLES_FIELD]);

    expect(withStrandedTargetFields(handler, [role('core'), role('core')])).toBe(handler);
    expect(withStrandedTargetFields(handler, undefined)).toBe(handler);
    const takesNone = schema({ roles: false, ips: false }, [COMMAND_FIELD]);
    expect(withStrandedTargetFields(takesNone, [])).toBe(takesNone);
  });
});

test.describe('role_member selectors @smoke', () => {
  const member = (name: string, device: string) => ({ type: 'role_member', role: name, device });

  test('a role narrowed to some devices still counts as a selected role', () => {
    expect(selectedRoleNames([member('switches', '{{ loop.item }}'), role('core')])).toEqual([
      'switches',
      'core',
    ]);
    expect(roleDeviceValues([member('switches', '{{ loop.item }}'), role('core')])).toEqual({
      switches: '{{ loop.item }}',
    });
  });

  test('a device value turns a role into role_member, and a blank one back', () => {
    const narrowed = withRoleDevice([role('switches'), IP], 'switches', '{{ loop.item }}');
    expect(narrowed).toEqual([member('switches', '{{ loop.item }}'), IP]);
    expect(withRoleDevice(narrowed, 'switches', '  ')).toEqual([role('switches'), IP]);
  });

  test('toggling roles keeps every selector of a role that stays', () => {
    const both = [member('switches', 'nx-01'), member('switches', 'nx-02')];
    expect(roleSelectorsFor(both, ['switches', 'peers'])).toEqual([...both, role('peers')]);
    expect(roleSelectorsFor(both, ['peers'])).toEqual([role('peers')]);
  });

  test('editing a role with several role_member selectors changes only the first', () => {
    const both = [member('switches', 'nx-01'), member('switches', 'nx-02')];
    expect(roleDeviceValues(both)).toEqual({ switches: 'nx-01' });
    expect(withRoleDevice(both, 'switches', 'nx-09')).toEqual([
      member('switches', 'nx-09'),
      member('switches', 'nx-02'),
    ]);
    expect(withRoleDevice(both, 'switches', '')).toEqual([role('switches')]);
  });

  test('every device value of a role is listed, so none is hidden from the editor', () => {
    const both = [member('switches', 'nx-01'), role('core'), member('switches', 'nx-02')];
    expect(roleDeviceValueLists(both)).toEqual({ switches: ['nx-01', 'nx-02'] });
    expect(roleDeviceValueLists([member('constructor', 'nx-01')]).constructor).toEqual(['nx-01']);
  });

  test('a single-target handler keeps every selector of its one role', () => {
    const both = [member('switches', 'nx-01'), member('switches', 'nx-02')];
    expect(
      selectorsForTargeting([...both, role('core')], { roles: true, ips: true, multiRole: false }),
    ).toEqual(both);
  });

  test('a role named like an object property has no inherited device value', () => {
    expect(roleDeviceValues([role('constructor'), role('toString')])).toEqual({});
    expect(roleDeviceValues([member('constructor', 'nx-01')]).constructor).toBe('nx-01');
  });

  test('a single-target handler keeps one role_member like one role', () => {
    expect(
      selectorsForTargeting([member('switches', 'nx-01'), role('core')], {
        roles: true,
        ips: true,
        multiRole: false,
      }),
    ).toEqual([member('switches', 'nx-01')]);
  });
});

test.describe('toggleRole @smoke', () => {
  test('adds a role when the step takes several', () => {
    expect(toggleRole(['core'], 'edge', true)).toEqual(['core', 'edge']);
  });

  test('replaces the role when the step takes one', () => {
    expect(toggleRole(['core'], 'edge', false)).toEqual(['edge']);
  });

  test('removes a selected role either way, so extra roles can be cleared', () => {
    expect(toggleRole(['core', 'edge'], 'edge', false)).toEqual(['core']);
    expect(toggleRole(['core', 'edge'], 'core', true)).toEqual(['edge']);
  });
});

test.describe('handler catalog targeting fields @smoke', () => {
  function handlerInfo(
    handlerId: string,
    targeting: StepHandlerTypeInfo['targeting'],
  ): StepHandlerTypeInfo {
    return {
      handler_id: handlerId,
      display_name: handlerId,
      supported_kinds: [],
      targeting,
      config_schema: {},
      hidden: false,
      has_docs: false,
      container_backed: false,
      run_timeout_margin_seconds: 60,
    };
  }

  test('a stored IP target on a roles-only handler gets a field to remove it from', () => {
    const catalog = buildHandlerTypeCatalog([
      handlerInfo('acme.cli', { roles: true, ips: false, multi_role: true }),
    ]);
    const handler = catalog.getHandlerSchema('acme.cli');
    if (!handler) throw new Error('acme.cli is in the catalog');

    expect(handler.fields.some((field) => field.special === 'target-selectors-ip')).toBe(false);
    const fields = withStrandedTargetFields(handler, [role('core'), IP]).fields;
    expect(fields.map((field) => field.special)).toEqual([
      'target-selectors-roles',
      'target-selectors-ip',
    ]);
  });

  test('a stored role on a handler that takes no targets gets a field to remove it from', () => {
    const catalog = buildHandlerTypeCatalog([
      handlerInfo('acme.container', { roles: false, ips: false, multi_role: true }),
    ]);
    const handler = catalog.getHandlerSchema('acme.container');
    if (!handler) throw new Error('acme.container is in the catalog');

    expect(handler.fields).toEqual([]);
    const fields = withStrandedTargetFields(handler, [role('core')]).fields;
    expect(fields).toHaveLength(1);
    expect(fields[0]).toMatchObject({
      special: 'target-selectors-roles',
      removeOnly: true,
      helperText: UNUSED_ROLES_NOTE,
    });
  });

  test('the target picker of a single-target handler swaps instead of adding', () => {
    const catalog = buildHandlerTypeCatalog([
      handlerInfo('acme.single', { roles: true, ips: true, multi_role: false }),
      handlerInfo('acme.multi', { roles: true, ips: true, multi_role: true }),
    ]);
    const picker = (handlerId: string) =>
      catalog
        .getHandlerSchema(handlerId)
        ?.fields.find((field) => field.special === 'target-selectors-roles');

    expect(picker('acme.single')?.multiple).toBe(false);
    expect(picker('acme.multi')?.multiple).toBe(true);
  });
});
