// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** The last connection test of a secret backend or a file repository. */
export interface ConnectionTest {
  /** Only secret backends can be disabled. */
  enabled?: boolean;
  last_tested_at?: string | null;
  last_test_ok?: boolean | null;
  last_test_error?: string | null;
}

export interface ConnectionHealth {
  badge: 'success' | 'error' | 'inactive' | 'default';
  label: 'Healthy' | 'Failing' | 'Disabled' | 'Not checked';
}

/** One word for the state of a connection, from its last test. */
export function describeConnectionHealth(test: ConnectionTest): ConnectionHealth {
  if (test.enabled === false) return { badge: 'inactive', label: 'Disabled' };
  if (test.last_test_ok === true) return { badge: 'success', label: 'Healthy' };
  if (test.last_test_ok === false) return { badge: 'error', label: 'Failing' };
  return { badge: 'default', label: 'Not checked' };
}
