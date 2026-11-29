// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SiteForm Page - Create/Edit/Duplicate sites
 */
import { useEffect, useMemo, useState } from 'react';
import { useParams, useNavigate, useSearchParams, useLocation } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { getSite, createSite, updateSite, listSites } from '../api/client';
import type { Site, SiteCreate } from '../api/contract';
import { PageHeader } from '../layout/PageHeader';
import { Button } from '@/components/ui/button';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { TagChipInput, tagsToChips, chipsToTags } from '@/components/TagChipInput';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { isExternalSource } from '@/lib/inventory-source';
import { clampDisplayName } from '@/lib/validation';

// Sentinel value for "no selection" in Select components
const NONE_VALUE = '__none__';

// Build full path for a site
function getSitePath(siteId: string, sites: Site[]): string {
  const siteMap = new Map(sites.map((s) => [s.id, s]));
  const path: string[] = [];
  let current = siteMap.get(siteId);
  while (current) {
    path.unshift(current.name);
    current = current.parent_id ? siteMap.get(current.parent_id) : undefined;
  }
  return path.join(' / ');
}

// Get sites sorted by path for display in dropdowns, excluding a specific site
function getSiteOptions(sites: Site[], excludeId?: string): { id: string; path: string }[] {
  return sites
    .filter((s) => s.id !== excludeId && !isExternalSource(s))
    .map((s) => ({ id: s.id, path: getSitePath(s.id, sites) }))
    .sort((a, b) => a.path.localeCompare(b.path));
}

type Mode = 'create' | 'edit' | 'duplicate';

export default function SiteForm() {
  const { siteId } = useParams<{ siteId: string }>();
  const [searchParams] = useSearchParams();
  const routerLocation = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  // Determine mode from URL
  const mode: Mode = routerLocation.pathname.includes('/edit')
    ? 'edit'
    : routerLocation.pathname.includes('/duplicate')
      ? 'duplicate'
      : 'create';

  const isEditing = mode === 'edit';

  // Get parent ID from query params (for add child action)
  const parentIdFromQuery = searchParams.get('parent');

  // Fetch existing site for edit/duplicate
  const { data: site, isLoading: siteLoading } = useQuery({
    queryKey: ['site', siteId],
    queryFn: () => getSite(siteId!),
    enabled: mode !== 'create' && !!siteId,
  });

  // Fetch all sites for parent dropdown
  const { data: allSites = [] } = useQuery({
    queryKey: ['sites'],
    queryFn: () => listSites(undefined, true),
  });

  // Form state
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [location, setLocation] = useState('');
  const [tags, setTags] = useState<string[]>([]);
  const [parentId, setParentId] = useState<string | null>(null);

  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        name,
        description,
        location,
        tags,
        parentId,
      }),
    [description, location, name, parentId, tags],
  );

  const initialFormSnapshot = useMemo(() => {
    if (mode === 'create') {
      return JSON.stringify({
        name: '',
        description: '',
        location: '',
        tags: [],
        parentId: parentIdFromQuery,
      });
    }

    if (!site) {
      return null;
    }

    return JSON.stringify({
      name: mode === 'duplicate' ? `${site.name} (copy)` : site.name,
      description: site.description || '',
      location: site.location || '',
      tags: tagsToChips(site.tags),
      parentId: site.parent_id || null,
    });
  }, [mode, parentIdFromQuery, site]);

  const isDirty = useFormDirtyState(formSnapshot, {
    isReady:
      mode === 'create'
        ? initialFormSnapshot !== null && (!parentIdFromQuery || formInitialized)
        : initialFormSnapshot !== null && formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${siteId ?? 'new'}:${parentIdFromQuery ?? 'none'}:${routerLocation.key}`,
  });
  const detailPath = siteId ? `/sites/${siteId}` : '/sites';
  const cancelPath = mode === 'create' ? '/sites' : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${siteId ?? 'new'}:${parentIdFromQuery ?? 'none'}:${routerLocation.key}`,
  });

  // Reset edit-session initialization for each navigation attempt to this form
  useEffect(() => {
    setFormInitialized(false);
    setError(null);
  }, [routerLocation.key, siteId]);

  // Initialize form from site data (for edit/duplicate)
  useEffect(() => {
    if (mode === 'create') {
      // For create mode, set parent from query param
      if (parentIdFromQuery && !formInitialized) {
        setParentId(parentIdFromQuery);
        setFormInitialized(true);
      }
      return;
    }

    if (!site || formInitialized) return;

    setName(mode === 'duplicate' ? `${site.name} (copy)` : site.name);
    setDescription(site.description || '');
    setLocation(site.location || '');
    setTags(tagsToChips(site.tags));
    setParentId(site.parent_id || null);

    setFormInitialized(true);
  }, [mode, site, formInitialized, parentIdFromQuery]);

  useEffect(() => {
    if (!parentId) return;
    const parentSite = allSites.find((candidate) => candidate.id === parentId);
    if (isExternalSource(parentSite)) {
      setParentId(null);
    }
  }, [allSites, parentId]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) {
      setError('Name is required');
      return;
    }

    setSaving(true);
    setError(null);

    try {
      const siteData: SiteCreate = {
        name: name.trim(),
        description: description.trim() || null,
        location: location.trim() || null,
        tags: chipsToTags(tags),
        parent_id: parentId,
      };

      let nextPath = detailPath;

      if (isEditing && siteId) {
        await updateSite(siteId, siteData);
        queryClient.invalidateQueries({ queryKey: ['site', siteId] });
      } else {
        const created = await createSite(siteData);
        nextPath = `/sites/${created.id}`;
      }

      queryClient.invalidateQueries({ queryKey: ['sites'] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save site');
    } finally {
      setSaving(false);
    }
  };

  if (mode !== 'create' && siteLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (isEditing && isExternalSource(site)) {
    return (
      <div className="space-y-6">
        <PageHeader
          titleAction="Edit"
          titleEntity="Site"
          itemName={site?.name}
          backTo={{ label: 'Sites', to: '/sites' }}
        />

        <div className="rounded-md border border-border bg-muted/30 px-4 py-3 text-sm text-muted-foreground">
          External provider-sourced sites are read-only in Hegemony. Update the inventory provider
          source of truth, or duplicate this site to create a local editable copy.
        </div>

        <div className="flex gap-2">
          <Button type="button" variant="secondary" onClick={() => navigate(`/sites/${siteId}`)}>
            Back to Site
          </Button>
          <Button type="button" onClick={() => navigate(`/sites/${siteId}/duplicate`)}>
            Duplicate as Local
          </Button>
        </div>
      </div>
    );
  }

  const actionWord = mode === 'edit' ? 'Edit' : mode === 'duplicate' ? 'Duplicate' : 'New';

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={actionWord}
        titleEntity="Site"
        itemName={mode === 'edit' && site ? site.name : undefined}
        backTo={{ label: 'Sites', to: '/sites' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Site Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-6">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="space-y-2">
                <Label htmlFor="name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  type="text"
                  id="name"
                  value={name}
                  onChange={(e) => setName(clampDisplayName(e.target.value))}
                  placeholder="e.g., Europe, DC1, Prague"
                  required
                />
              </div>

              <div className="space-y-2">
                <Label htmlFor="parent">Parent Site</Label>
                <Select
                  value={parentId ?? NONE_VALUE}
                  onValueChange={(val) => setParentId(val === NONE_VALUE ? null : val)}
                >
                  <SelectTrigger>
                    <SelectValue placeholder="None (Root Site)" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={NONE_VALUE}>None (Root Site)</SelectItem>
                    {getSiteOptions(allSites, siteId).map((opt) => (
                      <SelectItem key={opt.id} value={opt.id}>
                        {opt.path}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-2">
                <Label htmlFor="location">Location</Label>
                <Input
                  type="text"
                  id="location"
                  value={location}
                  onChange={(e) => setLocation(e.target.value)}
                  placeholder="e.g., 123 Main St, Prague"
                />
              </div>

              <div className="space-y-2">
                <Label htmlFor="tags">Tags</Label>
                <TagChipInput
                  id="tags"
                  values={tags}
                  onChange={setTags}
                  placeholder="e.g., env=prod"
                />
              </div>

              <div className="space-y-2 md:col-span-2">
                <Label htmlFor="description">Description</Label>
                <Textarea
                  id="description"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Optional description"
                  rows={2}
                />
              </div>
            </div>

            <div className="flex gap-2 pt-4 border-t border-border">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button type="submit" disabled={saving || !name.trim() || (isEditing && !isDirty)}>
                {saving ? 'Saving...' : isEditing ? 'Update' : 'Create'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
