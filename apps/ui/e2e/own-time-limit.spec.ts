// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Unit tests for ownTimeLimitStepTimeout in
 * src/pages/FlowGraphEditor/handlerTypes.ts, run as a browserless Playwright
 * spec (the repo has no separate unit-test runner). The step editor's note
 * must give the timeout the worker applies, so each case mirrors
 * handler_run_timeout_seconds in packages/core/step_handlers/registry.py.
 */

import { test, expect } from '@playwright/test';

import {
  MAX_RUN_TIMEOUT_SECONDS,
  ownTimeLimitStepTimeout,
  type HandlerSchema,
} from '../src/pages/FlowGraphEditor/handlerTypes';

function schema(containerBacked: boolean): HandlerSchema {
  return {
    handler: 'acme.ownlimit',
    fields: [],
    containerBacked,
    runTimeout: { field: 'timeout_seconds', marginSeconds: 60 },
  };
}

test.describe('ownTimeLimitStepTimeout @smoke', () => {
  test('a handler that is not container-backed reads config under its params', () => {
    expect(ownTimeLimitStepTimeout(schema(false), {}, { timeout_seconds: 1800 })).toBe(1860);
    expect(
      ownTimeLimitStepTimeout(schema(false), { timeout_seconds: 900 }, { timeout_seconds: 1800 }),
    ).toBe(960);
  });

  test('a container-backed handler reads its params only', () => {
    expect(ownTimeLimitStepTimeout(schema(true), {}, { timeout_seconds: 1800 })).toBeNull();
    expect(ownTimeLimitStepTimeout(schema(true), { timeout_seconds: 1800 }, {})).toBe(1860);
  });

  test('a limit above the maximum counts as the maximum', () => {
    expect(
      ownTimeLimitStepTimeout(schema(false), { timeout_seconds: '100000000000000000000' }),
    ).toBe(MAX_RUN_TIMEOUT_SECONDS + 60);
  });

  test('a step without the field is read under its earlier names, then its default', () => {
    const withDefault: HandlerSchema = {
      handler: 'acme.defaultlimit',
      fields: [],
      runTimeout: {
        field: 'max_wait_seconds',
        marginSeconds: 60,
        legacyKeys: ['max_wait'],
        defaultValue: 300,
      },
    };
    expect(ownTimeLimitStepTimeout(withDefault, {})).toBe(360);
    expect(ownTimeLimitStepTimeout(withDefault, { max_wait: 900 })).toBe(960);
    expect(ownTimeLimitStepTimeout(withDefault, { max_wait_seconds: 600, max_wait: 900 })).toBe(
      660,
    );
    // A template under the current name is not replaced by the default.
    expect(
      ownTimeLimitStepTimeout(withDefault, { max_wait_seconds: '{{ params.wait }}' }),
    ).toBeNull();
  });

  test('templates and invalid values give no note', () => {
    for (const value of ['{{ params.timeout }}', '', '-5', 'thirty', 0, Number.NaN]) {
      expect(ownTimeLimitStepTimeout(schema(false), { timeout_seconds: value })).toBeNull();
    }
  });
});
