// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect, test } from '@playwright/test';
import { getSelectionBehavior } from '../src/pages/FlowInterfaceBuilder/InspectorPanel';

test.describe('Flow interface selection behavior @smoke', () => {
  test('treats legacy required fields with defaults as pre-filled optional fields', () => {
    expect(getSelectionBehavior('edge-a', true)).toBe('optional_default');
    expect(getSelectionBehavior(['edge-a', 'edge-b'], true)).toBe('optional_default');
    expect(getSelectionBehavior(undefined, true)).toBe('required');
  });
});
