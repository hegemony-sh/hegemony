// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Device } from '@/api/contract';

type DeviceLabelFields = Pick<Device, 'display_name' | 'name'>;

export function getDeviceDisplayLabel(device: DeviceLabelFields): string {
  return device.display_name || device.name;
}

export function getShortDeviceIdLabel(
  deviceId: string,
  options: { withEllipsis?: boolean } = {},
): string {
  const shortLabel = deviceId.slice(0, 8);
  if (options.withEllipsis && deviceId.length > shortLabel.length) {
    return `${shortLabel}...`;
  }
  return shortLabel;
}

type MaintenanceFields = Pick<Device, 'maintenance_state' | 'maintenance_state_override'> & {
  descriptive?: Record<string, unknown> | null;
};

function stateWord(state: string | null | undefined): string {
  return state === 'disabled' ? 'Disabled' : 'Maintenance';
}

/** Badge text for a device whose effective lifecycle state is not active. */
export function maintenanceStateLabel(device: MaintenanceFields): string {
  const label = stateWord(device.maintenance_state);
  return device.maintenance_state_override ? `${label} (local override)` : label;
}

/** Tooltip explaining who set the state: a local override, or the source of truth. */
export function maintenanceStateTitle(device: MaintenanceFields): string {
  if (device.maintenance_state_override) {
    const opinion = device.descriptive?.provider_maintenance_state;
    const reported =
      typeof opinion === 'string' && opinion
        ? `; the source of truth reports it as ${opinion}`
        : '';
    return `Set locally, overriding the source of truth${reported}`;
  }
  return device.maintenance_state === 'disabled'
    ? 'The source of truth reports this device as offline or decommissioning'
    : 'The source of truth reports this device as not yet in service';
}
