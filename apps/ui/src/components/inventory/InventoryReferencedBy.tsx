// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * "Referenced by": the objects whose relationships point at this one.
 *
 * An object stores only its own outgoing edges (a device's tenant, a prefix's site).
 * This card shows the other direction -- a tenant's devices, a site's prefixes --
 * grouped by type and relationship with a count, so a group of thousands costs one
 * count until someone opens it, and then one page at a time.
 */
import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { ChevronRight } from 'lucide-react';

import {
  useInventoryObjectReferencedBy,
  useInventoryObjectReferencedByPage,
  useInventoryObjectTypes,
} from '@/api/hooks/inventoryObjects';
import type { InventoryReferenceGroup, InventoryReferencingObject } from '@/api/contract';
import { usePermissions } from '@/auth/usePermissions';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';

const PAGE_SIZE = 25;

function humanize(value: string): string {
  return value.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

function itemLink(objectType: string, item: InventoryReferencingObject): string {
  if (item.device_id) return `/devices/${item.device_id}`;
  if (item.site_id) return `/sites/${item.site_id}`;
  return `/inventory/${objectType}/${item.id}`;
}

function GroupRows({
  objectType,
  objectId,
  group,
}: {
  objectType: string;
  objectId: string;
  group: InventoryReferenceGroup;
}) {
  const [page, setPage] = useState(1);
  const { data, isLoading, isError } = useInventoryObjectReferencedByPage(
    objectType,
    objectId,
    group.object_type,
    { rel: group.rel, page, per_page: PAGE_SIZE },
  );
  // A page emptied since it was opened (objects removed) moves to the last page there is.
  useEffect(() => {
    if (data && data.items.length === 0 && data.page > 1) {
      setPage(Math.max(1, data.total_pages));
    }
  }, [data]);
  if (isError) {
    return (
      <div className="flex items-center gap-2">
        <p className="text-sm text-destructive">Failed to load these objects.</p>
        {page > 1 && (
          <Button variant="outline" size="sm" onClick={() => setPage(1)}>
            Back to first page
          </Button>
        )}
      </div>
    );
  }
  if (!data) {
    return <p className="text-sm text-muted-foreground">{isLoading ? 'Loading…' : ''}</p>;
  }
  if (data.items.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">
        {data.page > 1 ? 'Loading…' : 'None any more.'}
      </p>
    );
  }
  const first = (data.page - 1) * data.per_page + 1;
  const last = first + data.items.length - 1;
  return (
    <div className="space-y-2">
      <ul className="divide-y divide-border">
        {data.items.map((item) => (
          <li key={item.id} className="py-1.5 text-sm">
            <Link
              className="text-primary underline underline-offset-2"
              to={itemLink(group.object_type, item)}
            >
              {item.display_name || item.name}
            </Link>
          </li>
        ))}
      </ul>
      {(data.total > data.per_page || data.page > 1) && (
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <span>
            {first}–{last} of {data.total}
          </span>
          <Button
            variant="outline"
            size="sm"
            disabled={data.page <= 1}
            onClick={() => setPage((current) => current - 1)}
          >
            Previous
          </Button>
          <Button
            variant="outline"
            size="sm"
            disabled={data.page >= data.total_pages}
            onClick={() => setPage((current) => current + 1)}
          >
            Next
          </Button>
        </div>
      )}
    </div>
  );
}

function Group({
  objectType,
  objectId,
  group,
  typeLabel,
}: {
  objectType: string;
  objectId: string;
  group: InventoryReferenceGroup;
  typeLabel: string;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Collapsible open={open} onOpenChange={setOpen}>
      <CollapsibleTrigger className="group flex w-full items-center gap-2 py-2 text-left text-sm transition-colors hover:bg-accent">
        <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
        <span className="min-w-0 flex-1 truncate">
          <span className="font-medium">{typeLabel}</span>
          <span className="text-muted-foreground"> via {humanize(group.rel)}</span>
        </span>
        <Badge variant="secondary">{group.count}</Badge>
      </CollapsibleTrigger>
      <CollapsibleContent>
        <div className="pb-3 pl-6">
          {open && <GroupRows objectType={objectType} objectId={objectId} group={group} />}
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}

const REFERENCED_BY_ROUTE = '/inventory/objects/{object_type}/{object_id}/referenced-by';

/**
 * A card listing what points at one stored inventory object. Renders nothing without an
 * object: a local device or site has no source object, so nothing can point at it. Nor for
 * a user who may open the device or site but not browse inventory objects.
 */
export function InventoryReferencedBy({
  objectType,
  objectId,
}: {
  objectType: string | null | undefined;
  objectId: string | null | undefined;
}) {
  const permissions = usePermissions();
  // Fail closed: `can` says yes to every route while the capabilities are unknown,
  // and then this would send the request the API refuses.
  const allowed =
    !permissions.isLoading && !permissions.isError && permissions.can('GET', REFERENCED_BY_ROUTE);
  if (!allowed || !objectType || !objectId) return null;
  return <ReferencedByCard objectType={objectType} objectId={objectId} />;
}

function ReferencedByCard({ objectType, objectId }: { objectType: string; objectId: string }) {
  const { data, isLoading, isError } = useInventoryObjectReferencedBy(objectType, objectId);
  const { data: manifests } = useInventoryObjectTypes();
  const labels = new Map(
    (manifests ?? []).map((manifest) => [manifest.id, manifest.plural || manifest.display_name]),
  );
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">
          Referenced by
          {data && data.total > 0 ? (
            <span className="ml-2 text-sm font-normal text-muted-foreground">
              {data.total} {data.total === 1 ? 'object' : 'objects'}
            </span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent>
        {isError ? (
          <p className="text-sm text-destructive">Failed to load what points at this object.</p>
        ) : !data ? (
          <p className="text-sm text-muted-foreground">{isLoading ? 'Loading…' : ''}</p>
        ) : data.groups.length === 0 ? (
          <p className="text-sm text-muted-foreground">Nothing points at this object.</p>
        ) : (
          <div className="divide-y divide-border">
            {data.groups.map((group) => (
              <Group
                // The object is part of the key so an open group and its page do not
                // carry over when the page moves to another object.
                key={`${objectId}:${group.object_type}:${group.rel}`}
                objectType={objectType}
                objectId={objectId}
                group={group}
                typeLabel={labels.get(group.object_type) ?? humanize(group.object_type)}
              />
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
