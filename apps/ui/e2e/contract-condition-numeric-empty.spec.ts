// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect, test } from './fixtures/base';
import { evaluateContractCondition } from '../src/lib/validation';

test.describe('Contract numeric condition evaluation @smoke', () => {
  test('missing numeric values are treated as unset instead of zero', () => {
    expect(
      evaluateContractCondition(
        { field_id: 'threshold', operator: 'lt', value: 1 },
        { threshold: undefined },
      ),
    ).toBe(false);

    expect(
      evaluateContractCondition(
        { field_id: 'threshold', operator: 'lte', value: 0 },
        { threshold: null },
      ),
    ).toBe(false);

    expect(
      evaluateContractCondition(
        { field_id: 'threshold', operator: 'lte', value: 0 },
        { threshold: '' },
      ),
    ).toBe(false);

    expect(
      evaluateContractCondition(
        { field_id: 'threshold', operator: 'lte', value: 0 },
        { threshold: '0' },
      ),
    ).toBe(true);
  });
});
