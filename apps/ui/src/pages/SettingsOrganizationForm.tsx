// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Organization create / edit form page (platform admin only).
 *
 * Mirrors the resource form pattern (e.g. SecretBackendForm): a full page with
 * a card of fields rather than a dialog. Create sets the immutable slug; edit
 * changes the display name, description, and active state.
 */
import { useState, useEffect, useCallback } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { LoaderCircle } from 'lucide-react';
import { getOrganization, createOrganization, updateOrganization } from '../api/client';
import type { OrganizationCreateRequest, OrganizationUpdateRequest } from '../api/contract';
import { PageHeader } from '../layout/PageHeader';
import { useAuth } from '@/auth';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { toast } from 'sonner';

const SLUG_PATTERN = /^[a-z0-9][a-z0-9-]*[a-z0-9]$/;

export default function SettingsOrganizationForm() {
  const { orgRef } = useParams();
  const isEdit = !!orgRef;
  const { isPlatformAdmin, refreshUser } = useAuth();
  const navigate = useNavigate();

  const [slug, setSlug] = useState('');
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [isActive, setIsActive] = useState(true);
  const [isShared, setIsShared] = useState(false);
  const [loading, setLoading] = useState(isEdit);
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadOrg = useCallback(async () => {
    if (!orgRef) return;
    setLoading(true);
    setLoadFailed(false);
    try {
      const org = await getOrganization(orgRef);
      setSlug(org.slug);
      setName(org.name);
      setDescription(org.description ?? '');
      setIsActive(org.is_active);
      setIsShared(org.is_shared);
      setError(null);
    } catch (err) {
      // Blank defaults must never be submittable as an "update" — keep the
      // form hidden until the existing record actually loads.
      setLoadFailed(true);
      setError(err instanceof Error ? err.message : 'Failed to load organization');
    } finally {
      setLoading(false);
    }
  }, [orgRef]);

  useEffect(() => {
    if (isEdit) loadOrg();
  }, [isEdit, loadOrg]);

  const handleSubmit = async (e?: React.FormEvent) => {
    e?.preventDefault();
    const trimmedName = name.trim();
    if (!trimmedName) {
      setError('Name is required');
      return;
    }
    if (!isEdit && !SLUG_PATTERN.test(slug.trim())) {
      setError('Slug must be lowercase letters, digits, and hyphens (e.g. "acme-corp").');
      return;
    }
    setSaving(true);
    setError(null);
    try {
      if (isEdit && orgRef) {
        const payload: OrganizationUpdateRequest = {
          name: trimmedName,
          description: description.trim() || null,
          is_active: isActive,
          is_shared: isShared,
        };
        const updated = await updateOrganization(orgRef, payload);
        toast.success('Organization updated');
        // Keep the app-shell org switcher in sync without a manual reload.
        void refreshUser();
        navigate(`/settings/organizations/${updated.id}`);
      } else {
        const payload: OrganizationCreateRequest = {
          slug: slug.trim(),
          name: trimmedName,
          description: description.trim() || null,
          is_shared: isShared,
        };
        const created = await createOrganization(payload);
        toast.success('Organization created');
        // Keep the app-shell org switcher in sync without a manual reload.
        void refreshUser();
        navigate(`/settings/organizations/${created.id}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save organization');
    } finally {
      setSaving(false);
    }
  };

  if (!isPlatformAdmin) {
    return (
      <PermissionDenied message="Only platform administrators can create or edit organizations." />
    );
  }

  const backTo = isEdit
    ? { label: 'Organization', to: `/settings/organizations/${orgRef}` }
    : { label: 'Organizations', to: '/settings/organizations' };

  return (
    <div>
      <PageHeader title={isEdit ? 'Edit Organization' : 'Create Organization'} backTo={backTo} />

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {loading ? (
            <div className="flex items-center justify-center py-8 text-muted-foreground">
              <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
              Loading organization...
            </div>
          ) : loadFailed ? (
            <div className="flex flex-col items-center gap-3 py-8 text-sm text-muted-foreground">
              <p>The organization could not be loaded, so editing is unavailable.</p>
              <Button type="button" variant="outline" onClick={loadOrg}>
                Retry
              </Button>
            </div>
          ) : (
            <form onSubmit={handleSubmit} className="max-w-xl space-y-4">
              <div>
                <Label htmlFor="org-slug">
                  Slug {!isEdit && <span className="text-destructive">*</span>}
                </Label>
                <Input
                  id="org-slug"
                  value={slug}
                  onChange={(e) => setSlug(e.target.value)}
                  placeholder="acme-corp"
                  disabled={isEdit}
                  required={!isEdit}
                />
                <p className="mt-1 text-xs text-muted-foreground">
                  {isEdit
                    ? 'The slug is immutable once the organization exists.'
                    : 'URL- and path-safe identifier, embedded in secret paths. Cannot be changed later.'}
                </p>
              </div>

              <div>
                <Label htmlFor="org-name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="org-name"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Acme Corporation"
                  required
                />
              </div>

              <div>
                <Label htmlFor="org-description">Description</Label>
                <Input
                  id="org-description"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Optional"
                />
              </div>

              <div className="space-y-2">
                <Label id="org-shared-label">Shared organization</Label>
                <BooleanSegmentedControl
                  value={isShared}
                  onValueChange={setIsShared}
                  trueLabel="Shared"
                  falseLabel="Not shared"
                  ariaLabelledBy="org-shared-label"
                />
                <p className="text-xs text-muted-foreground">
                  While active, a shared organization's resources are readable (read-only) from
                  every other organization. At most one organization can be shared; runs of shared
                  flows always execute as the consuming organization.
                </p>
              </div>

              {isEdit && (
                <div className="space-y-2">
                  <Label id="org-active-label">Active</Label>
                  <BooleanSegmentedControl
                    value={isActive}
                    onValueChange={setIsActive}
                    trueLabel="Active"
                    falseLabel="Inactive"
                    ariaLabelledBy="org-active-label"
                  />
                  <p className="text-xs text-muted-foreground">
                    Deactivated organizations reject new logins and auto-join, and become eligible
                    for deletion once they own no resources.
                  </p>
                </div>
              )}

              <div className="flex gap-2 pt-2">
                <Button type="submit" disabled={saving || !name.trim()}>
                  {saving ? 'Saving...' : isEdit ? 'Save Changes' : 'Create Organization'}
                </Button>
                <Button type="button" variant="ghost" onClick={() => navigate(backTo.to)}>
                  Cancel
                </Button>
              </div>
            </form>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
