// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SiteDetail Page - Shows detailed view of a site
 */
import { useEffect, useState } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import { ArrowLeft, Copy, Trash2, MapPin, Building, Pencil, Server, Network } from 'lucide-react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { getSite, deleteSite, listSites } from '../api/client';
import type { Site } from '../api/contract';
import { TagList } from '../components/TagBadge';
import { PageHeader } from '../layout/PageHeader';
import { PermissionButton } from '@/components/PermissionButton';
import { InventoryReferencedBy } from '@/components/inventory/InventoryReferencedBy';
import { Button } from '@/components/ui/button';
import { useDeviceSearch } from '@/lib/queries';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { formatDateWithOffset } from '@/lib/formatters';
import { isExternalSource, providerUrl } from '@/lib/inventory-source';
import { siteNodeType, siteNodeTypeLabel } from '@/lib/siteNodes';
import { useProviderNames } from '@/lib/useProviderNames';

const DEVICE_PAGE_SIZE = 25;

/** The devices at a site, a page at a time; optionally those of its child sites too. */
function SiteDevices({ siteId }: { siteId: string }) {
  const [page, setPage] = useState(1);
  const [withChildren, setWithChildren] = useState(true);
  const { data, isLoading, isError } = useDeviceSearch({
    site_id: siteId,
    include_site_descendants: withChildren,
    page,
    per_page: DEVICE_PAGE_SIZE,
    sort_by: 'name',
    sort_dir: 'asc',
  });
  // A page emptied since it was opened (devices moved or deleted) moves to the last one.
  useEffect(() => {
    if (data && data.items.length === 0 && data.page > 1) {
      setPage(Math.max(1, data.total_pages));
    }
  }, [data]);
  const first = data ? (data.page - 1) * data.per_page + 1 : 0;
  const last = data ? first + data.items.length - 1 : 0;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Server className="h-5 w-5" />
          Devices
          {data ? (
            <span className="text-sm font-normal text-muted-foreground">{data.total}</span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={withChildren}
            onChange={(event) => {
              setWithChildren(event.target.checked);
              setPage(1);
            }}
          />
          Include devices at child sites
        </label>
        {isError ? (
          <div className="flex items-center gap-2">
            <p className="text-sm text-destructive">Failed to load the devices at this site.</p>
            {page > 1 && (
              <Button variant="outline" size="sm" onClick={() => setPage(1)}>
                Back to first page
              </Button>
            )}
          </div>
        ) : !data || (data.items.length === 0 && data.page > 1) ? (
          <p className="text-sm text-muted-foreground">{isLoading || data ? 'Loading…' : ''}</p>
        ) : data.items.length === 0 ? (
          <p className="text-sm text-muted-foreground">No devices at this site.</p>
        ) : (
          <>
            <ul className="divide-y divide-border">
              {data.items.map((device) => (
                <li key={device.id} className="flex items-center gap-3 py-1.5 text-sm">
                  <Link
                    className="text-primary underline underline-offset-2"
                    to={`/devices/${device.id}`}
                  >
                    {device.display_name || device.name}
                  </Link>
                  <span className="text-muted-foreground">{device.mgmt_host}</span>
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
          </>
        )}
      </CardContent>
    </Card>
  );
}

/** The sites directly below this one. */
function ChildSites({
  sites,
  isLoading,
  isError,
}: {
  sites: Site[];
  isLoading: boolean;
  isError: boolean;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Network className="h-5 w-5" />
          Child sites
          {!isLoading && !isError && (
            <span className="text-sm font-normal text-muted-foreground">{sites.length}</span>
          )}
        </CardTitle>
      </CardHeader>
      <CardContent>
        {isError ? (
          <p className="text-sm text-destructive">Failed to load the child sites.</p>
        ) : isLoading ? (
          <p className="text-sm text-muted-foreground">Loading…</p>
        ) : sites.length === 0 ? (
          <p className="text-sm text-muted-foreground">No child sites.</p>
        ) : (
          <ul className="divide-y divide-border">
            {[...sites]
              .sort((a, b) => a.name.localeCompare(b.name))
              .map((child) => (
                <li key={child.id} className="py-1.5 text-sm">
                  <Link
                    className="text-primary underline underline-offset-2"
                    to={`/sites/${child.id}`}
                  >
                    {child.display_name || child.name}
                  </Link>
                </li>
              ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

export default function SiteDetail() {
  const { siteId } = useParams<{ siteId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const providerName = useProviderNames();

  const {
    data: site,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['site', siteId],
    queryFn: () => getSite(siteId!),
    enabled: !!siteId,
  });

  const {
    data: allSites = [],
    isLoading: sitesLoading,
    isError: sitesError,
  } = useQuery({
    queryKey: ['sites'],
    queryFn: () => listSites(undefined, true),
  });

  const deleteMutation = useMutation({
    mutationFn: deleteSite,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['sites'] });
      navigate('/sites');
    },
  });

  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const handleDelete = async () => {
    if (!siteId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(siteId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete site');
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  // Build full path for site
  const getSitePath = (id: string): string => {
    const siteMap = new Map(allSites.map((s) => [s.id, s]));
    const path: string[] = [];
    let current = siteMap.get(id);
    while (current) {
      path.unshift(current.name);
      current = current.parent_id ? siteMap.get(current.parent_id) : undefined;
    }
    return path.join(' / ');
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !site) {
    return (
      <div className="space-y-4">
        <Link to="/sites" className="inline-flex items-center gap-1 text-sm text-accent">
          <ArrowLeft className="h-3 w-3" />
          Back to Sites
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Site not found'}
        </div>
      </div>
    );
  }

  const parentSite = site.parent_id ? allSites.find((s) => s.id === site.parent_id) : null;
  const isExternalSite = isExternalSource(site);
  const nodeType = siteNodeType(site);
  const providerLink = providerUrl(site?.descriptive);
  const sourceId = site.provider_id || 'local';

  return (
    <div className="space-y-6">
      <PageHeader titleEntity="Site" itemName={site.name} backTo={{ label: 'Sites', to: '/sites' }}>
        <div className="flex items-center gap-2">
          {!site.shared && !isExternalSite && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/sites/{site_id}' }}
              variant="outline"
              onClick={() => navigate(`/sites/${siteId}/edit`)}
              className="gap-2"
            >
              <Pencil className="h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          {!nodeType && (
            <PermissionButton
              requires={{ method: 'POST', path: '/sites' }}
              variant="outline"
              onClick={() => navigate(`/sites/${siteId}/duplicate`)}
              className="gap-2"
            >
              <Copy className="h-4 w-4" />
              Duplicate
            </PermissionButton>
          )}
          {!site.shared && !isExternalSite && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/sites/{site_id}' }}
              variant="outline"
              onClick={() => handleDeleteDialogChange(true)}
              className="gap-2 text-destructive hover:text-destructive"
            >
              <Trash2 className="h-4 w-4" />
              Delete
            </PermissionButton>
          )}
        </div>
      </PageHeader>

      {actionError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {actionError}
        </div>
      )}

      {isExternalSite && (
        <div className="rounded-md border border-border bg-muted/30 px-4 py-3 text-sm">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="secondary">External Source</Badge>
            <span className="font-medium" title={sourceId}>
              {providerName(sourceId)}
            </span>
            {site.external_id && (
              <span className="text-muted-foreground">external_id: {site.external_id}</span>
            )}
            {nodeType && (
              <Badge variant="outline" title="Groups the sites beneath it; holds no devices">
                {siteNodeTypeLabel(nodeType)}
              </Badge>
            )}
            {site.sync_status === 'stale' && <Badge variant="destructive">Stale</Badge>}
            {site.last_seen_at && (
              <span className="text-muted-foreground">
                last seen: {new Date(site.last_seen_at).toLocaleString()}
              </span>
            )}
            {providerLink && (
              <a
                href={providerLink}
                target="_blank"
                rel="noopener noreferrer"
                className="text-primary underline underline-offset-2"
              >
                Open in provider
              </a>
            )}
          </div>
          <p className="mt-2 text-muted-foreground">
            Provider-sourced sites are read-only in Hegemony. Update the provider source of truth,
            or duplicate this site to create a local editable copy.
          </p>
        </div>
      )}

      <div className="grid gap-6 md:grid-cols-2">
        {/* Basic Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Building className="h-5 w-5" />
              Site Info
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Name</p>
              <p className="font-medium">{site.name}</p>
            </div>
            {site.description && (
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <p>{site.description}</p>
              </div>
            )}
            {parentSite && (
              <div>
                <p className="text-xs text-muted-foreground">Parent Site</p>
                <Link to={`/sites/${parentSite.id}`} className="text-primary hover:underline">
                  {getSitePath(parentSite.id)}
                </Link>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Full Path</p>
              <p className="font-mono text-sm">{getSitePath(site.id)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(site.created_at)}</p>
            </div>
            {site.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Updated</p>
                <p className="font-medium">{formatDateWithOffset(site.updated_at)}</p>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Location & Tags */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <MapPin className="h-5 w-5" />
              Location & Tags
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            {site.location ? (
              <div>
                <p className="text-xs text-muted-foreground">Location</p>
                <p>{site.location}</p>
              </div>
            ) : (
              <div>
                <p className="text-xs text-muted-foreground">Location</p>
                <p className="text-muted-foreground text-sm">Not specified</p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground mb-2">Tags</p>
              {Object.keys(site.tags || {}).length > 0 ? (
                <TagList tags={site.tags} showAll />
              ) : (
                <p className="text-muted-foreground text-sm">No tags</p>
              )}
            </div>
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-6 md:grid-cols-2">
        {/* Keyed by site so the page and filter reset when a link opens another site. */}
        <SiteDevices key={site.id} siteId={site.id} />
        <ChildSites
          sites={allSites.filter((other) => other.parent_id === site.id)}
          isLoading={sitesLoading}
          isError={sitesError}
        />
      </div>

      <InventoryReferencedBy
        objectType={site.source_object_type}
        objectId={site.source_object_id}
      />

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title="Delete Site"
        description={`Are you sure you want to delete "${site.name}"? This action can be undone from the deleted items view.`}
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
