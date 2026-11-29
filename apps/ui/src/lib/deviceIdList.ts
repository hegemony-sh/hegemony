// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** A device field's query value: `{query: {<filter>: <value>, ...}}`. The API
 * turns it into the devices that match when the run starts (`allow_query`). */
export type DeviceQueryValue = { query: Record<string, unknown> };

export function isDeviceQueryValue(value: unknown): value is DeviceQueryValue {
  return (
    value != null &&
    typeof value === 'object' &&
    !Array.isArray(value) &&
    'query' in value &&
    (value as { query: unknown }).query != null &&
    typeof (value as { query: unknown }).query === 'object'
  );
}

/** A short text for a device query, such as `tag.role = edge, platform = ios-xe`. */
export function describeDeviceQuery(value: DeviceQueryValue): string {
  return Object.entries(value.query)
    .map(
      ([key, filter]) => `${key} = ${Array.isArray(filter) ? filter.join(' or ') : String(filter)}`,
    )
    .join(', ');
}

/** The device ids in a device field's value; a query (or any other object) has none. */
export function normalizeDeviceIdList(value: unknown): string[] {
  const values = Array.isArray(value) ? value : value != null && value !== '' ? [value] : [];
  return Array.from(
    new Set(
      values
        .filter((item) => typeof item === 'string' || typeof item === 'number')
        .map((item) => String(item).trim())
        .filter((item) => item.length > 0),
    ),
  );
}
