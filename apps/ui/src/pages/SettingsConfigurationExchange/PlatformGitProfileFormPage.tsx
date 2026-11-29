// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PlatformGitProfileFormPage - create and edit form for a platform sync
 * profile.
 *
 * Sets the repository, branch and base path the platform exports to, which
 * resource families are in scope, and the schedule. A dirty form guards
 * navigation away.
 */

import { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';

import { listGitRepositories } from '@/api/client';
import {
  apiDefaults,
  type PlatformSyncProfileCreate,
  type PlatformSyncProfileRead,
  type PlatformSyncProfileUpdate,
  type PlatformSyncResourceFamily,
} from '@/api/contract';
import { useAuth } from '@/auth';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { MultiSelect } from '@/components/ui/multi-select';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { PageHeader } from '@/layout/PageHeader';
import {
  useCreatePlatformSyncProfile,
  usePlatformSyncProfile,
  useUpdatePlatformSyncProfile,
} from '@/lib/queries';

import { useResourceFamilies } from './useResourceFamilies';

type Mode = 'create' | 'edit';

type ProfileFormState = {
  name: string;
  description: string;
  git_repo_id: string;
  branch: string;
  base_path: string;
  enabled: boolean;
  schedule_enabled: boolean;
  schedule_interval_seconds: string;
  included_families: string[];
  excluded_families: string[];
};

function toProfileForm(profile?: PlatformSyncProfileRead | null): ProfileFormState {
  return {
    name: profile?.name ?? '',
    description: profile?.description ?? '',
    git_repo_id: profile?.git_repo_id ?? '',
    branch: profile?.branch ?? apiDefaults.GitRepositoryCreate.branch,
    base_path: profile?.base_path ?? 'platform/default',
    enabled: profile?.enabled ?? apiDefaults.PlatformSyncProfileCreate.enabled,
    schedule_enabled:
      profile?.schedule_enabled ?? apiDefaults.PlatformSyncProfileCreate.schedule_enabled,
    schedule_interval_seconds: profile?.schedule_interval_seconds
      ? String(profile.schedule_interval_seconds)
      : '',
    included_families: profile?.included_families ?? [],
    excluded_families: profile?.excluded_families ?? [],
  };
}

export default function PlatformGitProfileFormPage() {
  const { profileId } = useParams<{ profileId: string }>();
  const { hasRole } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const { values: resourceFamilyValues, options: familyOptions } = useResourceFamilies();

  const mode: Mode = location.pathname.includes('/edit') ? 'edit' : 'create';
  const isEditing = mode === 'edit';
  const backToPath = '/settings/configuration-exchange?tab=git-profiles';
  const detailPath = profileId
    ? `/settings/configuration-exchange/platform-git/${profileId}`
    : backToPath;
  const cancelPath = isEditing ? detailPath : backToPath;

  const createProfileMutation = useCreatePlatformSyncProfile();
  const updateProfileMutation = useUpdatePlatformSyncProfile();

  const profileQuery = usePlatformSyncProfile(profileId ?? null, hasRole('admin') && isEditing);
  const gitRepositoriesQuery = useQuery({
    queryKey: ['git-repositories', 'platform-sync-form-page'],
    queryFn: listGitRepositories,
    enabled: hasRole('admin'),
    staleTime: 60000,
  });

  const [state, setState] = useState<ProfileFormState>(toProfileForm());
  const [formInitialized, setFormInitialized] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const formSnapshot = useMemo(() => JSON.stringify(state), [state]);
  const isDirty = useFormDirtyState(formSnapshot, {
    isReady: formInitialized,
    resetKey: `${mode}:${profileId ?? 'new'}:${location.key}`,
  });
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${profileId ?? 'new'}:${location.key}`,
  });

  useEffect(() => {
    setState(toProfileForm());
    setFormInitialized(false);
    setSubmitting(false);
    setError(null);
  }, [location.key, profileId]);

  useEffect(() => {
    if (formInitialized) {
      return;
    }

    if (mode === 'create') {
      setState(toProfileForm());
      setFormInitialized(true);
      return;
    }

    if (!profileQuery.data) {
      return;
    }

    setState(toProfileForm(profileQuery.data));
    setFormInitialized(true);
  }, [formInitialized, mode, profileQuery.data]);

  if (!hasRole('admin')) {
    return (
      <PermissionDenied message="You do not have permission to manage Platform Git profiles." />
    );
  }

  if (gitRepositoriesQuery.isLoading || (isEditing && profileQuery.isLoading)) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (isEditing && (profileQuery.error || !profileQuery.data)) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {profileQuery.error instanceof Error ? profileQuery.error.message : 'Profile not found'}
      </div>
    );
  }

  const canSubmit =
    !!state.name.trim() &&
    !!state.git_repo_id &&
    !!state.branch.trim() &&
    !!state.base_path.trim() &&
    (!state.schedule_enabled ||
      (Number.isFinite(Number(state.schedule_interval_seconds)) &&
        Number(state.schedule_interval_seconds) >= 60));

  const validate = (): string | null => {
    if (!state.name.trim()) return 'Name is required.';
    if (!state.git_repo_id) return 'Git repository is required.';
    if (!state.branch.trim()) return 'Branch is required.';
    if (!state.base_path.trim()) return 'Base path is required.';
    if (state.schedule_enabled) {
      const value = Number(state.schedule_interval_seconds);
      if (!Number.isFinite(value) || value < 60) {
        return 'Schedule interval must be at least 60 seconds when schedule is enabled.';
      }
    }
    return null;
  };

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const validationError = validate();
    if (validationError) {
      setError(validationError);
      return;
    }

    setSubmitting(true);
    setError(null);

    try {
      const payload: PlatformSyncProfileCreate = {
        name: state.name.trim(),
        description: state.description.trim() || null,
        git_repo_id: state.git_repo_id,
        branch: state.branch.trim(),
        base_path: state.base_path.trim(),
        enabled: state.enabled,
        schedule_enabled: state.schedule_enabled,
        schedule_interval_seconds: state.schedule_enabled
          ? Number(state.schedule_interval_seconds)
          : null,
        included_families: state.included_families as PlatformSyncResourceFamily[],
        excluded_families: state.excluded_families as PlatformSyncResourceFamily[],
      };

      let nextPath = detailPath;

      if (isEditing && profileId) {
        await updateProfileMutation.mutateAsync({
          profileId,
          payload: payload as PlatformSyncProfileUpdate,
        });
      } else {
        const created = await createProfileMutation.mutateAsync(payload);
        nextPath = `/settings/configuration-exchange/platform-git/${created.id}`;
      }

      allowNextNavigation(() => navigate(nextPath));
    } catch (submitError) {
      setError(submitError instanceof Error ? submitError.message : 'Failed to save profile');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={isEditing ? 'Edit' : 'New'}
        titleEntity="Platform Git Profile"
        itemName={isEditing ? profileQuery.data?.name : undefined}
        backTo={{ label: 'Configuration Exchange', to: backToPath }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form className="space-y-6" onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Profile Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-6">
            <p className="text-sm text-muted-foreground">
              The profile exports the platform&apos;s configuration to the branch and path below, on
              demand or on a schedule. Git never changes the platform.
            </p>

            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="ps-name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="ps-name"
                  value={state.name}
                  onChange={(event) => setState((prev) => ({ ...prev, name: event.target.value }))}
                  required
                />
              </div>
            </div>

            <div className="space-y-2">
              <Label htmlFor="ps-description">Description</Label>
              <Textarea
                id="ps-description"
                value={state.description}
                onChange={(event) =>
                  setState((prev) => ({ ...prev, description: event.target.value }))
                }
                rows={2}
                placeholder="Optional operator context"
              />
            </div>

            <div className="grid gap-4 sm:grid-cols-3">
              <div className="space-y-2 sm:col-span-1">
                <Label htmlFor="ps-repo">
                  Git repository <span className="text-destructive">*</span>
                </Label>
                <Select
                  value={state.git_repo_id}
                  onValueChange={(value) => {
                    if (!value) return;
                    setState((prev) => ({ ...prev, git_repo_id: value }));
                  }}
                  disabled={gitRepositoriesQuery.isLoading}
                >
                  <SelectTrigger id="ps-repo">
                    <SelectValue placeholder="Select repository" />
                  </SelectTrigger>
                  <SelectContent>
                    {(gitRepositoriesQuery.data ?? []).map((repository) => (
                      <SelectItem key={repository.id} value={repository.id}>
                        {repository.name} ({repository.branch})
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <Label htmlFor="ps-branch">
                  Branch <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="ps-branch"
                  value={state.branch}
                  onChange={(event) =>
                    setState((prev) => ({ ...prev, branch: event.target.value }))
                  }
                  required
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="ps-base-path">
                  Base path <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="ps-base-path"
                  value={state.base_path}
                  onChange={(event) =>
                    setState((prev) => ({ ...prev, base_path: event.target.value }))
                  }
                  required
                />
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label>Included families</Label>
                <label className="flex items-center gap-2 text-sm text-muted-foreground">
                  <Checkbox
                    checked={state.included_families.length === 0}
                    onCheckedChange={(checked) =>
                      setState((prev) => ({
                        ...prev,
                        included_families: checked === true ? [] : [...resourceFamilyValues],
                      }))
                    }
                  />
                  All resource types (auto-include future)
                </label>
                {state.included_families.length === 0 ? null : (
                  <MultiSelect
                    options={familyOptions}
                    selected={state.included_families}
                    onChange={(selected) =>
                      setState((prev) => ({ ...prev, included_families: selected }))
                    }
                    placeholder="Select included families"
                    searchPlaceholder="Search families"
                    ariaLabel="Included families"
                  />
                )}
              </div>
              <div className="space-y-2">
                <Label>Excluded families</Label>
                <MultiSelect
                  options={familyOptions}
                  selected={state.excluded_families}
                  onChange={(selected) =>
                    setState((prev) => ({ ...prev, excluded_families: selected }))
                  }
                  placeholder="Optional exclusions"
                  searchPlaceholder="Search families"
                  ariaLabel="Excluded families"
                />
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="ps-schedule-interval">
                  Schedule interval (seconds)
                  {state.schedule_enabled ? (
                    <>
                      {' '}
                      <span className="text-destructive">*</span>
                    </>
                  ) : null}
                </Label>
                <Input
                  id="ps-schedule-interval"
                  value={state.schedule_interval_seconds}
                  onChange={(event) =>
                    setState((prev) => ({
                      ...prev,
                      schedule_interval_seconds: event.target.value,
                    }))
                  }
                  placeholder="e.g. 300"
                  type="number"
                  min={60}
                  disabled={!state.schedule_enabled}
                  required={state.schedule_enabled}
                  aria-describedby="ps-schedule-interval-hint"
                />
                <p id="ps-schedule-interval-hint" className="text-xs text-muted-foreground">
                  {state.schedule_enabled
                    ? 'Required while the schedule is enabled. Minimum 60 seconds.'
                    : 'Turn on "Schedule enabled" to set an interval.'}
                </p>
              </div>
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              <label className="flex items-start gap-3 rounded-md border border-border p-3">
                <Checkbox
                  checked={state.enabled}
                  onCheckedChange={(checked) =>
                    setState((prev) => ({ ...prev, enabled: Boolean(checked) }))
                  }
                />
                <span>
                  <span className="block text-sm font-medium">Profile enabled</span>
                  <span className="text-xs text-muted-foreground">
                    Allow manual and scheduled exports.
                  </span>
                </span>
              </label>
              <label className="flex items-start gap-3 rounded-md border border-border p-3">
                <Checkbox
                  checked={state.schedule_enabled}
                  onCheckedChange={(checked) =>
                    setState((prev) => ({ ...prev, schedule_enabled: Boolean(checked) }))
                  }
                />
                <span>
                  <span className="block text-sm font-medium">Schedule enabled</span>
                  <span className="text-xs text-muted-foreground">
                    Export again each time the schedule interval passes.
                  </span>
                </span>
              </label>
            </div>

            <div className="flex gap-2 border-t border-border pt-4">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button type="submit" disabled={submitting || !canSubmit || (isEditing && !isDirty)}>
                {submitting ? 'Saving…' : isEditing ? 'Save Changes' : 'Create Profile'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
