// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { StoredFileUpdate } from '@/api/contract';

/** Keys whose value changed or is new, and keys that are gone. */
const hasOwn = (map: object, key: string) => Object.prototype.hasOwnProperty.call(map, key);

function diffMap<T>(
  before: Record<string, T>,
  after: Record<string, T>,
  same: (a: T, b: T) => boolean,
): { set: Record<string, T>; remove: string[] } {
  const set: Record<string, T> = {};
  // Own keys only: `in` would also find inherited names such as `constructor`,
  // which are valid attribute names here.
  for (const [key, value] of Object.entries(after)) {
    if (!hasOwn(before, key) || !same(before[key], value)) set[key] = value;
  }
  const remove = Object.keys(before).filter((key) => !hasOwn(after, key));
  return { set, remove };
}

/**
 * The field-by-field edit that turns a file's tags and attributes from
 * `before` into `after`, or null when nothing changed. Only changed keys are
 * sent, so an edit made at the same time to other keys is kept.
 */
export function fileFieldsUpdate(
  before: { tags: Record<string, string>; attributes: Record<string, unknown> },
  after: { tags: Record<string, string>; attributes: Record<string, unknown> },
): StoredFileUpdate | null {
  const tags = diffMap(before.tags, after.tags, (a, b) => a === b);
  const attributes = diffMap(
    before.attributes,
    after.attributes,
    (a, b) => JSON.stringify(a) === JSON.stringify(b),
  );
  const update: StoredFileUpdate = {};
  if (Object.keys(tags.set).length) update.tags = tags.set;
  if (tags.remove.length) update.remove_tags = tags.remove;
  if (Object.keys(attributes.set).length) update.attributes = attributes.set;
  if (attributes.remove.length) update.remove_attributes = attributes.remove;
  return Object.keys(update).length ? update : null;
}
