// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ObjectTypeCoverage - the object types a provider can sync, grouped by their
 * manifest group, with how many records each holds.
 *
 * A plugin declares far more types than one estate fills, so types with no
 * records are hidden until asked for: the list leads with what is there.
 */

import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { Search } from 'lucide-react';

import type { InventoryObjectTypeManifest } from '@/api/contract';
import { EmptyState } from '@/components/EmptyState';
import { Badge } from '@/components/ui/badge';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { groupObjectTypes } from '@/lib/inventorySync';

interface ObjectTypeCoverageProps {
  types: InventoryObjectTypeManifest[];
  counts: Record<string, number>;
  /** Links open each list filtered to this provider. */
  providerId: string;
  /** Types the provider is configured to sync; null means all of them. */
  syncedTypes?: string[] | null;
}

export function ObjectTypeCoverage({
  types,
  counts,
  providerId,
  syncedTypes,
}: ObjectTypeCoverageProps) {
  const [query, setQuery] = useState('');
  const [hideEmpty, setHideEmpty] = useState(true);

  const emptyCount = types.filter((type) => !counts[type.id]).length;
  // With no counts at all (nothing synced yet, or counts not loaded) hiding the
  // empty types would hide every type, so the filter only applies once some hold rows.
  const anyRecords = emptyCount < types.length;
  const hidingEmpty = hideEmpty && anyRecords;
  const groups = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const visible = types.filter(
      (type) =>
        (!hidingEmpty || (counts[type.id] ?? 0) > 0) &&
        (!needle ||
          type.display_name.toLowerCase().includes(needle) ||
          type.id.toLowerCase().includes(needle)),
    );
    return groupObjectTypes(visible).map((group) => ({
      ...group,
      records: group.types.reduce((sum, type) => sum + (counts[type.id] ?? 0), 0),
    }));
  }, [counts, hidingEmpty, query, types]);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="relative w-full max-w-xs">
          <Search className="absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            aria-label="Filter object types"
            placeholder={`Filter ${types.length} object types`}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            className="pl-9"
          />
        </div>
        <div className="flex items-center gap-2">
          <Checkbox
            id="hide-empty-types"
            disabled={!anyRecords}
            checked={hidingEmpty}
            onCheckedChange={(checked) => setHideEmpty(checked === true)}
          />
          <Label htmlFor="hide-empty-types" className="font-normal">
            Hide types with no records ({emptyCount})
          </Label>
        </div>
      </div>

      {groups.length === 0 ? (
        <EmptyState
          title="No matching object types"
          description={
            hidingEmpty
              ? 'No type with records matches. Show empty types to search all of them.'
              : 'No object type matches the filter.'
          }
        />
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Object type</TableHead>
              <TableHead>Type id</TableHead>
              <TableHead className="text-right">Records</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {groups.map((group) => (
              <GroupRows
                key={group.group}
                label={group.label}
                records={group.records}
                types={group.types}
                counts={counts}
                providerId={providerId}
                syncedTypes={syncedTypes}
              />
            ))}
          </TableBody>
        </Table>
      )}
    </div>
  );
}

function GroupRows({
  label,
  records,
  types,
  counts,
  providerId,
  syncedTypes,
}: {
  label: string;
  records: number;
  types: InventoryObjectTypeManifest[];
  counts: Record<string, number>;
  providerId: string;
  syncedTypes?: string[] | null;
}) {
  return (
    <>
      <TableRow className="bg-muted/40 hover:bg-muted/40">
        <TableCell colSpan={2} className="font-semibold">
          {label}{' '}
          <span className="ml-2 text-xs font-normal text-muted-foreground">
            {types.length} type{types.length === 1 ? '' : 's'}
          </span>
        </TableCell>
        <TableCell className="text-right text-xs text-muted-foreground">
          {records.toLocaleString()} records
        </TableCell>
      </TableRow>
      {types.map((type) => {
        const count = counts[type.id] ?? 0;
        const synced = syncedTypes == null || syncedTypes.includes(type.id);
        return (
          <TableRow key={type.id}>
            <TableCell className="pl-8">
              <Link
                to={`/inventory/${encodeURIComponent(type.id)}?provider=${encodeURIComponent(providerId)}`}
                className="font-medium hover:underline"
              >
                {type.plural ?? type.display_name}
              </Link>
              {!synced && (
                <Badge variant="outline" className="ml-2">
                  not synced
                </Badge>
              )}
            </TableCell>
            <TableCell className="font-mono text-xs text-muted-foreground">{type.id}</TableCell>
            <TableCell
              className={`text-right tabular-nums ${count ? '' : 'text-muted-foreground'}`}
            >
              {count.toLocaleString()}
            </TableCell>
          </TableRow>
        );
      })}
    </>
  );
}
