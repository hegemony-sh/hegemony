// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The run form checks a value the way the server does. The cases are in a
 * file the server's tests read too (tests/api/test_flow_interface_validation.py),
 * so a rule changed on one side only fails here or there.
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { test, expect } from '@playwright/test';
import type { CompiledInterfaceContract } from '../src/api/contract';
import {
  collectContractIssues,
  evalDevice,
  evalWindow,
  validateFieldValue,
  type ValidationRule,
} from '../src/pages/FlowInterfaceBuilder/validation';
import { deviceQueryIssues, deviceQuerySettingsIssues } from '../src/lib/deviceQuery';

interface RuleCases {
  device_count_rules: {
    rule: ValidationRule;
    value: string[];
    ok: boolean | null;
    message?: string;
  }[];
  device_queries: { value: { query: unknown }; ok: boolean }[];
  device_query_settings: { config: Record<string, unknown>; default: unknown; ok: boolean }[];
  text_formats: Record<string, { valid: string[]; invalid: string[] }>;
  window_rules: {
    now: string;
    cases: {
      name: string;
      rule: ValidationRule;
      value: unknown;
      ok: boolean | null;
      message?: string;
    }[];
  };
}

const cases = JSON.parse(
  readFileSync(fileURLToPath(new URL('./fixtures/form-rule-cases.json', import.meta.url)), 'utf8'),
) as RuleCases;

test.describe('Form rules agree with the server', () => {
  for (const [op, texts] of Object.entries(cases.text_formats)) {
    test(`text format ${op}`, () => {
      const config = { validations: [{ id: 'r', op }] };
      for (const text of texts.valid) {
        expect(validateFieldValue('core.text', config, text, {}), `valid: ${text}`).toEqual([]);
      }
      for (const text of texts.invalid) {
        const errors = validateFieldValue('core.text', config, text, {});
        expect(errors, `invalid: ${JSON.stringify(text)}`).toHaveLength(1);
        expect(errors[0]).toMatch(/^Must be /);
      }
    });
  }

  test('maintenance window rules', () => {
    const now = new Date(cases.window_rules.now).getTime();
    for (const item of cases.window_rules.cases) {
      const result = evalWindow(item.rule, item.value, {}, now);
      // ok null: the rule sets no limit and is not checked, on either side.
      expect(result === null ? null : result.ok, item.name).toBe(item.ok);
      if (item.message) expect(result?.message, item.name).toBe(item.message);
    }
  });

  test('device count rules', () => {
    for (const item of cases.device_count_rules) {
      const result = evalDevice(item.rule, item.value, {});
      expect(result === null ? null : result.ok, JSON.stringify(item)).toBe(item.ok);
      if (item.message) expect(result?.message).toBe(item.message);
    }
  });

  test('device queries and their settings in the form editor', () => {
    for (const item of cases.device_queries) {
      const issues = deviceQueryIssues(item.value);
      expect(issues.length === 0, `${JSON.stringify(item)}: ${JSON.stringify(issues)}`).toBe(
        item.ok,
      );
    }
    for (const item of cases.device_query_settings) {
      const issues = deviceQuerySettingsIssues(item.config, item.default);
      expect(!issues.allowQuery && !issues.maxDevices, JSON.stringify(item)).toBe(item.ok);
    }
  });

  test('a device query and the per-device rules are left to the server', () => {
    const platform = {
      id: 'r',
      op: 'platform_in',
      operand: { kind: 'value' as const, value: 'nxos' },
    };
    const count = { id: 'r', op: 'count_gte', operand: { kind: 'value' as const, value: 9 } };
    expect(evalDevice(platform, ['d1'], {})).toBeNull();
    expect(evalDevice(count, { query: { 'tag.role': 'edge' } }, {})).toBeNull();
    // A NOT group around a rule the form cannot check does not fail either.
    const config = { validations: { combinator: 'NOT', children: [platform] } };
    expect(validateFieldValue('inventory.device', config, ['d1'], {})).toEqual([]);
  });

  test('the run form flags a device field with too few devices', () => {
    const contract = {
      sections: [],
      fields: {
        fleet: {
          type: 'inventory.device',
          label: 'Fleet',
          required: false,
          multiple: true,
          routes_to: 'related_targets',
          config: {
            validations: [
              { id: 'r1', op: 'count_gte', operand: { kind: 'value', value: 2 } },
              { id: 'r2', op: 'platform_in', operand: { kind: 'value', value: 'iosxe' } },
            ],
          },
        },
      },
    } as unknown as CompiledInterfaceContract;
    expect(collectContractIssues(contract, { fleet: ['d1'] })).toEqual([
      {
        fieldId: 'fleet',
        label: 'Fleet',
        messages: ['Must pick at least 2 devices'],
        kind: 'invalid',
      },
    ]);
    expect(collectContractIssues(contract, { fleet: ['d1', 'd2'] })).toEqual([]);
    expect(collectContractIssues(contract, { fleet: { query: { 'tag.role': 'edge' } } })).toEqual(
      [],
    );
  });

  test('a window that is not complete yet breaks no rule', () => {
    const rule = { id: 'r', op: 'duration_gte', operand: { kind: 'value' as const, value: 60 } };
    expect(evalWindow(rule, { start: '', end: '', timezone: 'UTC' }, {})?.ok).toBe(true);
    expect(validateFieldValue('core.time_window', { validations: [rule] }, null, {})).toEqual([]);
  });
});
