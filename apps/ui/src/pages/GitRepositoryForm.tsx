// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitRepositoryForm - create and edit form for a Git repository.
 *
 * Credentials are entered as secret references, never as values, so the form
 * never holds a password. Serves both create and edit; the route parameter
 * decides which, and a dirty form guards navigation away.
 */

import { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';

import { createGitRepository, getGitRepository, updateGitRepository } from '@/api/client';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import type { GitRepositoryRead } from '@/api/contract';
import { apiDefaults } from '@/api/contract';
import {
  buildGitRepositoryCreatePayload,
  buildGitRepositoryUpdatePayload,
} from '@/lib/gitRepositoryPayload';
import { SecretInput } from '@/components/SecretInput';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { PageHeader } from '@/layout/PageHeader';
import { clampDisplayName } from '@/lib/validation';

type Mode = 'create' | 'edit';
type AuthType = 'none' | 'https' | 'ssh';

function toFormState(repo?: GitRepositoryRead | null) {
  if (!repo) {
    return {
      name: '',
      url: '',
      branch: apiDefaults.GitRepositoryCreate.branch as string,
      authType: 'none' as AuthType,
      authSecretRef: '',
      sshKeyRef: '',
      syncStaleSeconds: apiDefaults.GitRepositoryCreate.sync_stale_seconds as number,
      allowInsecureUrl: false,
    };
  }

  return {
    name: repo.name || '',
    url: repo.url || '',
    branch: repo.branch || apiDefaults.GitRepositoryCreate.branch,
    authType: repo.ssh_key_secret_ref_set
      ? ('ssh' as AuthType)
      : repo.auth_secret_ref_set
        ? ('https' as AuthType)
        : ('none' as AuthType),
    authSecretRef: repo.ssh_key_secret_ref_set ? '' : (repo.auth_secret_ref ?? ''),
    sshKeyRef: repo.ssh_key_secret_ref_set ? (repo.ssh_key_secret_ref ?? '') : '',
    syncStaleSeconds: repo.sync_stale_seconds ?? apiDefaults.GitRepositoryCreate.sync_stale_seconds,
    allowInsecureUrl: repo.allow_insecure_url ?? false,
  };
}

export default function GitRepositoryForm() {
  const { repoId } = useParams<{ repoId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const mode: Mode = location.pathname.includes('/edit') ? 'edit' : 'create';
  const isEditing = mode === 'edit';

  const {
    data: repo,
    isLoading,
    error: loadError,
  } = useQuery({
    queryKey: ['git-repository', repoId],
    queryFn: () => getGitRepository(repoId!),
    enabled: isEditing && !!repoId,
  });

  const [name, setName] = useState('');
  const [url, setUrl] = useState('');
  const [branch, setBranch] = useState<string>(apiDefaults.GitRepositoryCreate.branch);
  const [authType, setAuthType] = useState<AuthType>('none');
  const [authSecretRef, setAuthSecretRef] = useState('');
  const [sshKeyRef, setSshKeyRef] = useState('');
  const [syncStaleSeconds, setSyncStaleSeconds] = useState<number>(
    apiDefaults.GitRepositoryCreate.sync_stale_seconds,
  );
  const [allowInsecureUrl, setAllowInsecureUrl] = useState(false);
  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const initialFormSnapshot = useMemo(() => {
    if (mode === 'create') {
      return JSON.stringify(toFormState());
    }

    if (!repo) {
      return null;
    }

    return JSON.stringify(toFormState(repo));
  }, [mode, repo]);

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        name,
        url,
        branch,
        authType,
        authSecretRef,
        sshKeyRef,
        syncStaleSeconds,
        allowInsecureUrl,
      }),
    [allowInsecureUrl, authSecretRef, authType, branch, name, sshKeyRef, syncStaleSeconds, url],
  );

  const isDirty = useFormDirtyState(formSnapshot, {
    isReady:
      mode === 'create'
        ? initialFormSnapshot !== null
        : initialFormSnapshot !== null && formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${repoId ?? 'new'}:${location.key}`,
  });

  const detailPath = repoId ? `/git-repositories/${repoId}` : '/git-repositories';
  const cancelPath = isEditing ? detailPath : '/git-repositories';
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${repoId ?? 'new'}:${location.key}`,
  });

  useEffect(() => {
    const initialState = toFormState();
    setName(initialState.name);
    setUrl(initialState.url);
    setBranch(initialState.branch);
    setAuthType(initialState.authType);
    setAuthSecretRef(initialState.authSecretRef);
    setSshKeyRef(initialState.sshKeyRef);
    setSyncStaleSeconds(initialState.syncStaleSeconds);
    setAllowInsecureUrl(initialState.allowInsecureUrl);
    setFormInitialized(mode === 'create');
    setError(null);
  }, [location.key, mode, repoId]);

  useEffect(() => {
    if (!isEditing || !repo || formInitialized) {
      return;
    }

    const initialState = toFormState(repo);
    setName(initialState.name);
    setUrl(initialState.url);
    setBranch(initialState.branch);
    setAuthType(initialState.authType);
    setAuthSecretRef(initialState.authSecretRef);
    setSshKeyRef(initialState.sshKeyRef);
    setSyncStaleSeconds(initialState.syncStaleSeconds);
    setAllowInsecureUrl(initialState.allowInsecureUrl);
    setFormInitialized(true);
  }, [formInitialized, isEditing, repo]);

  const canSubmit = !!name.trim() && !!url.trim();

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const normalizedName = name.trim();
    const normalizedUrl = url.trim();
    const normalizedAuthSecretRef = authSecretRef.trim();
    const normalizedSshKeyRef = sshKeyRef.trim();

    if (!normalizedName || !normalizedUrl) {
      setError('Name and URL are required.');
      return;
    }

    if (
      authType === 'https' &&
      !normalizedAuthSecretRef &&
      !(isEditing && repo?.auth_secret_ref_set)
    ) {
      setError('HTTPS token authentication requires an auth secret reference.');
      return;
    }

    if (
      authType === 'ssh' &&
      !normalizedSshKeyRef &&
      !(isEditing && repo?.ssh_key_secret_ref_set)
    ) {
      setError('SSH authentication requires an SSH key secret reference.');
      return;
    }

    setSaving(true);
    setError(null);

    try {
      let nextPath = detailPath;

      const fields = {
        name,
        url,
        branch,
        authType,
        authSecretRef,
        sshKeyRef,
        syncStaleSeconds,
        allowInsecureUrl,
      };
      if (isEditing && repoId) {
        await updateGitRepository(repoId, buildGitRepositoryUpdatePayload(fields));
        queryClient.invalidateQueries({ queryKey: ['git-repository', repoId] });
      } else {
        const created = await createGitRepository(buildGitRepositoryCreatePayload(fields));
        nextPath = `/git-repositories/${created.id}`;
      }

      queryClient.invalidateQueries({ queryKey: ['git-repositories'] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (submitError) {
      setError(submitError instanceof Error ? submitError.message : 'Failed to save repository');
    } finally {
      setSaving(false);
    }
  };

  if (isEditing && isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (isEditing && (loadError || !repo)) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {loadError instanceof Error ? loadError.message : 'Repository not found'}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={isEditing ? 'Edit' : 'New'}
        titleEntity="Git Repository"
        itemName={isEditing ? repo?.name : undefined}
        backTo={{ label: 'Git Repositories', to: '/git-repositories' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Repository Details</CardTitle>
            <CardDescription>
              Configure repository location, branch, authentication, and sync freshness settings.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-6">
            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="repo-name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="repo-name"
                  value={name}
                  onChange={(event) => setName(clampDisplayName(event.target.value))}
                  placeholder="e.g. Infra Configs"
                  required
                />
              </div>

              <div className="space-y-2">
                <Label htmlFor="repo-branch">Branch</Label>
                <Input
                  id="repo-branch"
                  value={branch}
                  onChange={(event) => setBranch(event.target.value)}
                  placeholder="main"
                />
              </div>
            </div>

            <div className="space-y-2">
              <Label htmlFor="repo-url">
                Repository URL <span className="text-destructive">*</span>
              </Label>
              <Input
                id="repo-url"
                value={url}
                onChange={(event) => setUrl(event.target.value)}
                placeholder="https://github.com/org/repo.git or git@github.com:org/repo.git"
                required
              />
            </div>

            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="repo-auth-type">Authentication</Label>
                <Select value={authType} onValueChange={(value) => setAuthType(value as AuthType)}>
                  <SelectTrigger id="repo-auth-type">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="none">None</SelectItem>
                    <SelectItem value="https">HTTPS token</SelectItem>
                    <SelectItem value="ssh">SSH key</SelectItem>
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-2">
                <Label htmlFor="repo-sync-stale">Sync stale seconds</Label>
                <Input
                  id="repo-sync-stale"
                  type="number"
                  min={0}
                  value={syncStaleSeconds}
                  onChange={(event) => {
                    const parsed = Number.parseInt(event.target.value, 10);
                    setSyncStaleSeconds(Number.isNaN(parsed) || parsed < 0 ? 0 : parsed);
                  }}
                />
              </div>
            </div>

            <div className="space-y-2">
              <Label id="repo-allow-insecure-label">
                Allow insecure remotes (http:// or private addresses)
              </Label>
              <BooleanSegmentedControl
                value={allowInsecureUrl}
                onValueChange={setAllowInsecureUrl}
                trueLabel="Allow"
                falseLabel="Block"
                ariaLabelledBy="repo-allow-insecure-label"
              />
              {allowInsecureUrl ? (
                <p className="text-xs text-destructive">
                  Warning: SSRF protection is disabled for this repository — http:// remotes and
                  hosts resolving to private/loopback addresses are accepted. Enable only for
                  trusted, self-contained networks (e.g. an internal Gitea).
                </p>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Only https:// or git@ remotes on public addresses are accepted (recommended).
                </p>
              )}
            </div>

            {authType === 'https' && (
              <div className="space-y-2">
                <SecretInput
                  label="Auth Secret Reference"
                  value={authSecretRef}
                  onChange={setAuthSecretRef}
                  placeholder="{{ secret('vault://tokens/github/pat') }}"
                  pickerContext="config"
                  helpText={
                    isEditing && repo?.auth_secret_ref_set && !authSecretRef
                      ? 'A saved HTTPS token reference already exists. Enter a new one only if you want to replace it.'
                      : 'Reference the HTTPS token used to access this repository.'
                  }
                />
              </div>
            )}

            {authType === 'ssh' && (
              <div className="space-y-2">
                <SecretInput
                  label="SSH Key Secret Reference"
                  value={sshKeyRef}
                  onChange={setSshKeyRef}
                  placeholder="{{ secret('vault://ssh/github/private_key') }}"
                  pickerContext="config"
                  helpText={
                    isEditing && repo?.ssh_key_secret_ref_set && !sshKeyRef
                      ? 'A saved SSH key reference already exists. Enter a new one only if you want to replace it.'
                      : 'Reference the SSH private key used to access this repository.'
                  }
                />
              </div>
            )}

            <div className="flex gap-2 border-t border-border pt-4">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button type="submit" disabled={saving || !canSubmit || (isEditing && !isDirty)}>
                {saving ? 'Saving…' : isEditing ? 'Save Changes' : 'Create Repository'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
