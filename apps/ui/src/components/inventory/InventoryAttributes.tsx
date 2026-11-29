// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { useResolvedInventoryObject } from '@/api/hooks/inventoryObjects';
import { Input } from '@/components/ui/input';

function label(key: string) {
  return key.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}
function empty(value: unknown): boolean {
  return (
    value == null ||
    value === '' ||
    (Array.isArray(value) && value.length === 0) ||
    (typeof value === 'object' && Object.keys(value).length === 0)
  );
}
function valueView(value: unknown): ReactNode {
  if (value == null) return <span className="text-muted-foreground">—</span>;
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (Array.isArray(value)) {
    return (
      <ul className="space-y-1">
        {value.map((item, index) => (
          <li key={index}>{valueView(item)}</li>
        ))}
      </ul>
    );
  }
  if (typeof value === 'object') {
    return (
      <dl className="space-y-2 border-l border-border pl-3">
        {Object.entries(value).map(([key, item]) => (
          <div key={key} className="grid gap-1 md:grid-cols-[10rem_1fr]">
            <dt className="text-muted-foreground">{label(key)}</dt>
            <dd className="min-w-0">{valueView(item)}</dd>
          </div>
        ))}
      </dl>
    );
  }
  return String(value);
}

export function InventoryAttributes({
  attributes,
  schema,
}: {
  attributes: Record<string, unknown>;
  schema?: Record<string, unknown>;
}) {
  const [search, setSearch] = useState('');
  const [showEmpty, setShowEmpty] = useState(false);
  const properties = (schema?.properties ?? {}) as Record<
    string,
    { title?: string; description?: string }
  >;
  const entries = Object.entries(attributes).filter(
    ([key, value]) =>
      (showEmpty || !empty(value)) &&
      `${key} ${properties[key]?.title ?? ''} ${JSON.stringify(value)}`
        .toLowerCase()
        .includes(search.toLowerCase()),
  );
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <Input
          className="max-w-sm"
          aria-label="Search attributes"
          placeholder="Search attributes…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={showEmpty}
            onChange={(e) => setShowEmpty(e.target.checked)}
          />
          Show empty fields
        </label>
      </div>
      {entries.length === 0 && (
        <p className="text-sm text-muted-foreground">No matching attributes.</p>
      )}
      <dl className="divide-y divide-border">
        {entries.map(([key, value]) => (
          <div key={key} className="grid gap-2 py-3 md:grid-cols-[14rem_1fr]">
            <dt className="text-sm text-muted-foreground" title={properties[key]?.description}>
              {properties[key]?.title || label(key)}
            </dt>
            <dd className="min-w-0 break-words text-sm">{valueView(value)}</dd>
          </div>
        ))}
      </dl>
      <details>
        <summary className="cursor-pointer text-sm text-muted-foreground">Raw attributes</summary>
        <pre className="mt-2 overflow-x-auto whitespace-pre-wrap text-xs">
          {JSON.stringify(attributes, null, 2)}
        </pre>
      </details>
    </div>
  );
}

function Relationship({
  providerId,
  type,
  id,
  name,
}: {
  providerId: string;
  type: string;
  id: string;
  name: string;
}) {
  // Exact identity, not the list's substring filter: NetBox ids are sequential
  // integers, so a filter for 7 also matches 17, 70 and 107.
  const { data } = useResolvedInventoryObject(type, providerId, id);
  const target = data ?? undefined;
  return (
    <div className="flex gap-4 py-2 text-sm">
      <span className="w-40 text-muted-foreground">{label(name)}</span>
      <Link
        className="text-primary underline underline-offset-2"
        to={
          target
            ? `/inventory/${type}/${target.id}`
            : `/inventory/${type}?provider=${encodeURIComponent(providerId)}&filter_external_id=${encodeURIComponent(id)}`
        }
      >
        {target?.display_name || target?.name || `${label(type)} ${id}`}
      </Link>
    </div>
  );
}
export function InventoryRelationships({
  providerId,
  relationships,
}: {
  providerId: string;
  relationships: Record<string, unknown>[];
}) {
  return (
    <>
      {relationships.map((edge, index) =>
        typeof edge.target_object_type === 'string' &&
        typeof edge.target_external_id === 'string' ? (
          <Relationship
            key={index}
            providerId={providerId}
            type={edge.target_object_type}
            id={edge.target_external_id}
            name={String(edge.rel ?? edge.target_object_type)}
          />
        ) : null,
      )}
    </>
  );
}
