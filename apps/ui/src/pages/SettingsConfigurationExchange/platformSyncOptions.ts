// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { PlatformSyncResourceFamily } from '@/api/contract';
import type { MultiSelectOption } from '@/components/ui/multi-select';

export const resourceFamilyValues: PlatformSyncResourceFamily[] = [
  'flow',
  'site',
  'device',
  'secret',
  'secret_backend',
  'variable',
  'schedule',
  'notification_destination',
  'flow_notification_subscription',
  'webhook_endpoint',
  'file_repository',
  'git_repository',
  'permission_override',
  'permission_action_override',
  'permission_step_up_override',
  'platform_setting',
  'inventory_provider_config',
];

export function familyLabel(value: string): string {
  return value
    .split('_')
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

export function buildFamilyOptions(values: readonly string[]): MultiSelectOption[] {
  return values.map((value) => ({ value, label: familyLabel(value) }));
}

export const familyOptions: MultiSelectOption[] = buildFamilyOptions(resourceFamilyValues);
