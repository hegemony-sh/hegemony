// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useMemo, type ReactNode } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { ArrowLeft } from 'lucide-react';

import {
  useInventoryObject,
  useInventoryObjectTypes,
  useResolvedInventoryObject,
} from '../api/hooks/inventoryObjects';
import { PageHeader } from '../layout/PageHeader';
import { EmptyState } from '../components/EmptyState';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { InventoryReferencedBy } from '@/components/inventory/InventoryReferencedBy';
import { providerUrl } from '@/lib/inventory-source';
import { useProviderNames } from '@/lib/useProviderNames';

function humanize(field: string): string {
  return field.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

function Row({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="flex gap-4 py-1.5 text-sm">
      <span className="w-40 shrink-0 text-muted-foreground">{label}</span>
      <div className="break-all">{value}</div>
    </div>
  );
}

function RelationshipLink({
  providerId,
  objectType,
  externalId,
  fallbackLabel,
}: {
  providerId: string;
  objectType: string;
  externalId: string;
  fallbackLabel?: unknown;
}) {
  // Exact identity, not the list's substring filter: NetBox ids are sequential
  // integers, so a filter for 7 also matches 17, 70 and 107.
  const query = useResolvedInventoryObject(objectType, providerId, externalId);
  const target = query.data ?? undefined;
  const label =
    target?.display_name ||
    target?.name ||
    (typeof fallbackLabel === 'string' ? fallbackLabel : externalId);
  return (
    <Link
      className="text-primary underline underline-offset-2"
      to={
        target
          ? `/inventory/${objectType}/${target.id}`
          : `/inventory/${objectType}?provider=${encodeURIComponent(providerId)}&filter_external_id=${encodeURIComponent(externalId)}`
      }
    >
      {label}
    </Link>
  );
}

function renderValue(value: unknown): ReactNode {
  if (value == null) return '—';
  if (typeof value === 'boolean') {
    return <Badge variant={value ? 'secondary' : 'outline'}>{value ? 'Yes' : 'No'}</Badge>;
  }
  if (Array.isArray(value)) {
    return value.length === 0 ? '—' : value.map((item) => String(item)).join(', ');
  }
  if (typeof value === 'object') {
    return (
      <pre className="max-w-full overflow-x-auto whitespace-pre-wrap text-xs">
        {JSON.stringify(value, null, 2)}
      </pre>
    );
  }
  return String(value);
}
/** Schema-driven detail view for one generic inventory object. */
export default function InventoryObjectDetail() {
  const { objectType, objectId } = useParams<{ objectType: string; objectId: string }>();
  const providerName = useProviderNames();
  const navigate = useNavigate();
  const { data: types } = useInventoryObjectTypes();
  const { data: object, isLoading, isError } = useInventoryObject(objectType, objectId);

  const manifest = useMemo(() => types?.find((t) => t.id === objectType), [types, objectType]);
  const backLabel = manifest?.plural ?? manifest?.display_name ?? objectType ?? 'inventory';

  if (isError) return <EmptyState title="Failed to load object" />;
  if (!object) return <EmptyState title={isLoading ? 'Loading…' : 'Object not found'} />;

  const attributes = object.attributes ?? {};
  const providerLink = providerUrl(object.descriptive);
  const detailOrder = manifest?.ui?.detail_layout ?? [];
  const orderedAttributeKeys = [
    ...detailOrder.filter((key) => key in attributes),
    ...Object.keys(attributes)
      .filter((key) => !detailOrder.includes(key))
      .sort(),
  ];
  const descriptiveEntries = Object.entries(object.descriptive ?? {}).filter(
    ([key]) => !['provider_url', 'content_hash', 'orphaned', 'source_version'].includes(key),
  );
  const relationshipSpecs =
    (
      manifest as unknown as {
        relationships?: Array<{ rel: string; label?: string | null; target_object_type: string }>;
      }
    )?.relationships ?? [];
  const relationshipLabels = new Map(
    relationshipSpecs.map((relationship) => [relationship.rel, relationship.label]),
  );
  const relationships = (object.relationships ?? []) as Array<{
    rel: string;
    target_object_type: string;
    target_external_id: string;
  }>;

  return (
    <div className="space-y-4">
      <PageHeader title={object.display_name ?? object.name}>
        <Button variant="outline" size="sm" onClick={() => navigate(`/inventory/${objectType}`)}>
          <ArrowLeft className="mr-2 h-4 w-4" /> Back to {backLabel}
        </Button>
      </PageHeader>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Identity</CardTitle>
        </CardHeader>
        <CardContent>
          <Row label="Type" value={manifest?.display_name ?? objectType} />
          <Row label="Name" value={object.name} />
          <Row label="External ID" value={object.external_id ?? '—'} />
          <Row label="Provider" value={providerName(object.provider_id)} />
          <Row
            label="Status"
            value={
              <Badge variant={object.sync_status === 'active' ? 'secondary' : 'outline'}>
                {object.sync_status}
              </Badge>
            }
          />
          {providerLink && (
            <Row
              label="Source"
              value={
                <a
                  href={providerLink}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-primary underline underline-offset-2"
                >
                  Open in provider
                </a>
              }
            />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Attributes</CardTitle>
        </CardHeader>
        <CardContent>
          {orderedAttributeKeys.length === 0 ? (
            <p className="text-sm text-muted-foreground">No attributes.</p>
          ) : (
            orderedAttributeKeys.map((key) => (
              <Row key={key} label={humanize(key)} value={renderValue(attributes[key])} />
            ))
          )}
        </CardContent>
      </Card>

      {descriptiveEntries.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">Additional information</CardTitle>
          </CardHeader>
          <CardContent>
            {descriptiveEntries.map(([key, value]) => (
              <Row key={key} label={humanize(key)} value={renderValue(value)} />
            ))}
          </CardContent>
        </Card>
      )}

      {relationships.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">Relationships</CardTitle>
          </CardHeader>
          <CardContent>
            {relationships.map((relationship, index) => (
              <Row
                key={`${relationship.rel}:${relationship.target_external_id}:${index}`}
                label={relationshipLabels.get(relationship.rel) ?? humanize(relationship.rel)}
                value={
                  <RelationshipLink
                    providerId={object.provider_id}
                    objectType={relationship.target_object_type}
                    externalId={relationship.target_external_id}
                    fallbackLabel={
                      attributes[relationship.rel] ??
                      (['interface', 'vm_interface'].includes(relationship.rel)
                        ? attributes.assigned_object
                        : undefined)
                    }
                  />
                }
              />
            ))}
          </CardContent>
        </Card>
      )}

      <InventoryReferencedBy objectType={object.object_type} objectId={object.id} />
    </div>
  );
}
