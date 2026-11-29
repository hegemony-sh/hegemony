// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { StatusBadgeProps } from '@/components/StatusBadge';

export type NestedRunBadgeStatus = NonNullable<StatusBadgeProps['status']>;

export function nestedRunStatusToBadgeStatus(
  status: string | null | undefined,
): NestedRunBadgeStatus {
  switch ((status || '').toUpperCase()) {
    case 'PENDING':
      return 'pending';
    case 'WAITING_APPROVAL':
    case 'WAITING_WINDOW':
      return 'pending';
    case 'RUNNING':
      return 'running';
    case 'SUCCESS':
      return 'success';
    case 'FAILED':
      return 'failed';
    case 'CANCELLED':
      return 'cancelled';
    case 'PAUSED':
      return 'paused';
    default:
      return 'default';
  }
}
