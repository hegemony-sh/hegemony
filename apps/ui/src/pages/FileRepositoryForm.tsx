// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FileRepositoryForm - create or edit one file repository.
 *
 * The credentials toggle drives what the rest of the form means. On platform
 * credentials the endpoint must match the deployment's own object storage, so
 * the field is prefilled from an existing platform-credential repository; on
 * custom credentials any endpoint is allowed and both secret references are
 * required. Only references are submitted - the form never sees a resolved
 * secret, and shared rows arrive with those keys already redacted.
 */

import { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';

import {
  createFileRepository,
  getFileRepository,
  listFileRepositories,
  listFileRepositoryKinds,
  updateFileRepository,
} from '@/api/client';
import type { FileRepository, FileRepositoryCreate, FileRepositoryUpdate } from '@/api/contract';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { SecretInput } from '@/components/SecretInput';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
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
type CredentialsMode = 'platform' | 'custom';

function toFormState(repo?: FileRepository | null, endpointHint = '') {
  if (!repo) {
    return {
      name: '',
      kind: 's3',
      endpointUrl: endpointHint,
      bucket: '',
      prefix: 'files',
      credentialsMode: 'platform' as CredentialsMode,
      accessKeyIdRef: '',
      secretAccessKeyRef: '',
      region: '',
      externalUrl: '',
      allowInsecureUrl: false,
      directDownloadUrl: '',
      makeDefault: false,
    };
  }

  const config = (repo.config ?? {}) as Record<string, unknown>;
  const hasCustomCredentials = repo.access_key_id_ref_set || repo.secret_access_key_ref_set;
  return {
    name: repo.name || '',
    kind: repo.kind || 's3',
    endpointUrl: repo.endpoint_url || '',
    bucket: repo.bucket || '',
    prefix: repo.prefix ?? '',
    credentialsMode: (hasCustomCredentials ? 'custom' : 'platform') as CredentialsMode,
    accessKeyIdRef: typeof config.access_key_id_ref === 'string' ? config.access_key_id_ref : '',
    secretAccessKeyRef:
      typeof config.secret_access_key_ref === 'string' ? config.secret_access_key_ref : '',
    region: typeof config.region === 'string' ? config.region : '',
    externalUrl: typeof config.external_url === 'string' ? config.external_url : '',
    allowInsecureUrl: config.allow_insecure_url === true,
    directDownloadUrl:
      typeof config.direct_download_url === 'string' ? config.direct_download_url : '',
    makeDefault: false,
  };
}

export default function FileRepositoryForm() {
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
    queryKey: ['file-repository', repoId],
    queryFn: () => getFileRepository(repoId!),
    enabled: isEditing && !!repoId,
  });

  const { data: kindsResponse } = useQuery({
    queryKey: ['file-repository-kinds'],
    queryFn: () => listFileRepositoryKinds(),
  });

  // Prefill source for the platform endpoint on create. Prefer an own-org
  // platform-credential row — those all share the platform endpoint — since a
  // custom-credential row may point at a foreign endpoint the API would
  // reject while the form is in platform mode.
  const { data: repositories, isLoading: repositoriesLoading } = useQuery({
    queryKey: ['file-repositories'],
    queryFn: () => listFileRepositories(),
    enabled: !isEditing,
  });
  const endpointHint = useMemo(() => {
    const ownOrg = repositories?.filter((item) => !item.shared) ?? [];
    const platformRow = ownOrg.find(
      (item) => !item.access_key_id_ref_set && !item.secret_access_key_ref_set,
    );
    return (platformRow ?? ownOrg[0])?.endpoint_url ?? '';
  }, [repositories]);

  const [name, setName] = useState('');
  const [kind, setKind] = useState('s3');
  const [endpointUrl, setEndpointUrl] = useState('');
  const [bucket, setBucket] = useState('');
  const [prefix, setPrefix] = useState('files');
  const [credentialsMode, setCredentialsMode] = useState<CredentialsMode>('platform');
  const [accessKeyIdRef, setAccessKeyIdRef] = useState('');
  const [secretAccessKeyRef, setSecretAccessKeyRef] = useState('');
  const [region, setRegion] = useState('');
  const [externalUrl, setExternalUrl] = useState('');
  const [allowInsecureUrl, setAllowInsecureUrl] = useState(false);
  const [directDownloadUrl, setDirectDownloadUrl] = useState('');
  const [makeDefault, setMakeDefault] = useState(false);
  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const initialFormSnapshot = useMemo(() => {
    if (mode === 'create') {
      if (repositoriesLoading) {
        return null;
      }
      return JSON.stringify(toFormState(null, endpointHint));
    }

    if (!repo) {
      return null;
    }

    return JSON.stringify(toFormState(repo));
  }, [mode, repo, endpointHint, repositoriesLoading]);

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        name,
        kind,
        endpointUrl,
        bucket,
        prefix,
        credentialsMode,
        accessKeyIdRef,
        secretAccessKeyRef,
        region,
        externalUrl,
        allowInsecureUrl,
        directDownloadUrl,
        makeDefault,
      }),
    [
      accessKeyIdRef,
      allowInsecureUrl,
      bucket,
      credentialsMode,
      directDownloadUrl,
      endpointUrl,
      externalUrl,
      kind,
      makeDefault,
      name,
      prefix,
      region,
      secretAccessKeyRef,
    ],
  );

  const isDirty = useFormDirtyState(formSnapshot, {
    isReady: initialFormSnapshot !== null && formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${repoId ?? 'new'}:${location.key}`,
  });

  const detailPath = repoId
    ? `/settings/file-repositories/${repoId}`
    : '/settings/file-repositories';
  const cancelPath = isEditing ? detailPath : '/settings/file-repositories';
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${repoId ?? 'new'}:${location.key}`,
  });

  // Declared before the init effects: on mount (and on navigation) the reset
  // must run first so a cached repo query can still re-initialize the form.
  useEffect(() => {
    setFormInitialized(false);
    setError(null);
  }, [location.key, mode, repoId]);

  useEffect(() => {
    if (mode !== 'create' || repositoriesLoading || formInitialized) {
      return;
    }
    const initialState = toFormState(null, endpointHint);
    setName(initialState.name);
    setKind(initialState.kind);
    setEndpointUrl(initialState.endpointUrl);
    setBucket(initialState.bucket);
    setPrefix(initialState.prefix);
    setCredentialsMode(initialState.credentialsMode);
    setAccessKeyIdRef(initialState.accessKeyIdRef);
    setSecretAccessKeyRef(initialState.secretAccessKeyRef);
    setRegion(initialState.region);
    setExternalUrl(initialState.externalUrl);
    setAllowInsecureUrl(initialState.allowInsecureUrl);
    setDirectDownloadUrl(initialState.directDownloadUrl);
    setMakeDefault(initialState.makeDefault);
    setFormInitialized(true);
  }, [endpointHint, formInitialized, mode, repositoriesLoading]);

  useEffect(() => {
    if (!isEditing || !repo || formInitialized) {
      return;
    }

    const initialState = toFormState(repo);
    setName(initialState.name);
    setKind(initialState.kind);
    setEndpointUrl(initialState.endpointUrl);
    setBucket(initialState.bucket);
    setPrefix(initialState.prefix);
    setCredentialsMode(initialState.credentialsMode);
    setAccessKeyIdRef(initialState.accessKeyIdRef);
    setSecretAccessKeyRef(initialState.secretAccessKeyRef);
    setRegion(initialState.region);
    setExternalUrl(initialState.externalUrl);
    setAllowInsecureUrl(initialState.allowInsecureUrl);
    setDirectDownloadUrl(initialState.directDownloadUrl);
    setFormInitialized(true);
  }, [formInitialized, isEditing, repo]);

  const isCustomMode = credentialsMode === 'custom';
  const canSubmit =
    !!name.trim() &&
    !!bucket.trim() &&
    !!endpointUrl.trim() &&
    (!isCustomMode || (!!accessKeyIdRef.trim() && !!secretAccessKeyRef.trim()));

  const buildConfig = (): Record<string, unknown> => {
    const direct = directDownloadUrl.trim();
    if (!isCustomMode) {
      return direct ? { direct_download_url: direct } : {};
    }
    const config: Record<string, unknown> = {
      access_key_id_ref: accessKeyIdRef.trim(),
      secret_access_key_ref: secretAccessKeyRef.trim(),
    };
    if (direct) {
      config.direct_download_url = direct;
    }
    if (region.trim()) {
      config.region = region.trim();
    }
    if (externalUrl.trim()) {
      config.external_url = externalUrl.trim();
    }
    if (allowInsecureUrl) {
      config.allow_insecure_url = true;
    }
    return config;
  };

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!name.trim() || !bucket.trim() || !endpointUrl.trim()) {
      setError('Name, bucket, and endpoint URL are required.');
      return;
    }
    if (isCustomMode && (!accessKeyIdRef.trim() || !secretAccessKeyRef.trim())) {
      setError('Custom credentials require both the access key id and secret access key refs.');
      return;
    }

    setSaving(true);
    setError(null);

    try {
      let nextPath = detailPath;

      if (isEditing && repoId) {
        const payload: FileRepositoryUpdate = {
          name: name.trim(),
          endpoint_url: endpointUrl.trim(),
          bucket: bucket.trim(),
          prefix: prefix.trim(),
          config: buildConfig(),
        };
        await updateFileRepository(repoId, payload);
        queryClient.invalidateQueries({ queryKey: ['file-repository', repoId] });
      } else {
        const payload: FileRepositoryCreate = {
          name: name.trim(),
          kind,
          endpoint_url: endpointUrl.trim(),
          bucket: bucket.trim(),
          prefix: prefix.trim(),
          config: buildConfig(),
          is_default: makeDefault,
        };
        const created = await createFileRepository(payload);
        nextPath = `/settings/file-repositories/${created.id}`;
      }

      queryClient.invalidateQueries({ queryKey: ['file-repositories'] });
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

  if (isEditing && repo && (repo.managed || repo.shared)) {
    return (
      <div className="space-y-6">
        <PageHeader
          titleAction="Edit"
          titleEntity="File Repository"
          itemName={repo.name}
          backTo={{ label: 'File Repositories', to: '/settings/file-repositories' }}
        />
        <div className="rounded-md border border-border bg-muted/30 px-4 py-3 text-sm text-muted-foreground">
          {repo.managed
            ? 'This repository is managed by deployment configuration (HEGEMONY_S3_*); its settings cannot be edited here.'
            : 'This repository belongs to the shared organization and is read-only here.'}
        </div>
      </div>
    );
  }

  const kinds = kindsResponse?.kinds ?? [];

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={isEditing ? 'Edit' : 'New'}
        titleEntity="File Repository"
        itemName={isEditing ? repo?.name : undefined}
        backTo={{ label: 'File Repositories', to: '/settings/file-repositories' }}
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
              Configure the object-storage location and, optionally, per-repository credentials.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-6">
            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="file-repo-name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="file-repo-name"
                  value={name}
                  onChange={(event) => setName(clampDisplayName(event.target.value))}
                  placeholder="e.g. Golden Artifacts"
                  required
                />
              </div>

              <div className="space-y-2">
                <Label htmlFor="file-repo-kind">Kind</Label>
                <Select value={kind} onValueChange={setKind} disabled={isEditing}>
                  <SelectTrigger id="file-repo-kind">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {kinds.length === 0 ? (
                      <SelectItem value={kind}>{kind.toUpperCase()}</SelectItem>
                    ) : (
                      kinds.map((info) => (
                        <SelectItem key={info.kind} value={info.kind}>
                          {info.display_name}
                        </SelectItem>
                      ))
                    )}
                  </SelectContent>
                </Select>
                {isEditing && (
                  <p className="text-xs text-muted-foreground">
                    The kind is fixed once the repository is created.
                  </p>
                )}
              </div>
            </div>

            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="file-repo-bucket">
                  Bucket <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="file-repo-bucket"
                  value={bucket}
                  onChange={(event) => setBucket(event.target.value)}
                  placeholder="hegemony"
                  required
                />
              </div>

              <div className="space-y-2">
                <Label htmlFor="file-repo-prefix">Prefix</Label>
                <Input
                  id="file-repo-prefix"
                  value={prefix}
                  onChange={(event) => setPrefix(event.target.value)}
                  placeholder="files"
                />
                <p className="text-xs text-muted-foreground">
                  Object-key namespace within the bucket. Leave empty to store at the bucket root.
                </p>
              </div>
            </div>

            <div className="space-y-2">
              <Label htmlFor="file-repo-endpoint">
                Endpoint URL <span className="text-destructive">*</span>
              </Label>
              <Input
                id="file-repo-endpoint"
                value={endpointUrl}
                onChange={(event) => setEndpointUrl(event.target.value)}
                placeholder={
                  isCustomMode ? 'https://s3.example.net' : 'Configured platform S3 endpoint'
                }
                required
              />
              <p className="text-xs text-muted-foreground">
                {isCustomMode
                  ? 'Any S3-compatible endpoint. Hosts resolving to private or loopback addresses are rejected unless insecure endpoints are allowed below.'
                  : 'Platform credentials are used, so this must match the platform S3 endpoint (HEGEMONY_S3_ENDPOINT_URL). Switch to custom credentials to use a different endpoint.'}
              </p>
            </div>

            <div className="space-y-2">
              <Label htmlFor="file-repo-credentials-mode">Credentials</Label>
              <Select
                value={credentialsMode}
                onValueChange={(value) => setCredentialsMode(value as CredentialsMode)}
              >
                <SelectTrigger id="file-repo-credentials-mode">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="platform">Platform credentials (HEGEMONY_S3_*)</SelectItem>
                  <SelectItem value="custom">Custom credentials (secret refs)</SelectItem>
                </SelectContent>
              </Select>
            </div>

            {isCustomMode && (
              <>
                <div className="space-y-2">
                  <SecretInput
                    label="Access Key ID Reference"
                    value={accessKeyIdRef}
                    onChange={setAccessKeyIdRef}
                    placeholder="{{ secret('vault://orgs/acme/secrets/s3/access-key') }}"
                    pickerContext="config"
                    helpText="Secret template ref resolving to the S3 access key id. Plaintext values are rejected."
                  />
                </div>

                <div className="space-y-2">
                  <SecretInput
                    label="Secret Access Key Reference"
                    value={secretAccessKeyRef}
                    onChange={setSecretAccessKeyRef}
                    placeholder="{{ secret('vault://orgs/acme/secrets/s3/secret-key') }}"
                    pickerContext="config"
                    helpText="Secret template ref resolving to the S3 secret access key. Plaintext values are rejected."
                  />
                </div>

                <div className="grid gap-4 md:grid-cols-2">
                  <div className="space-y-2">
                    <Label htmlFor="file-repo-region">Region</Label>
                    <Input
                      id="file-repo-region"
                      value={region}
                      onChange={(event) => setRegion(event.target.value)}
                      placeholder="us-east-1"
                    />
                    <p className="text-xs text-muted-foreground">
                      Defaults to the platform region when empty.
                    </p>
                  </div>

                  <div className="space-y-2">
                    <Label htmlFor="file-repo-external-url">External URL</Label>
                    <Input
                      id="file-repo-external-url"
                      value={externalUrl}
                      onChange={(event) => setExternalUrl(event.target.value)}
                      placeholder="https://files.example.com"
                    />
                    <p className="text-xs text-muted-foreground">
                      Client-reachable base substituted into presigned download URLs. Leave empty
                      when the endpoint itself is reachable by browsers and devices.
                    </p>
                  </div>
                </div>

                <div className="space-y-2">
                  <Label id="file-repo-allow-insecure-label">
                    Allow insecure endpoints (http:// or private addresses)
                  </Label>
                  <BooleanSegmentedControl
                    value={allowInsecureUrl}
                    onValueChange={setAllowInsecureUrl}
                    trueLabel="Allow"
                    falseLabel="Block"
                    ariaLabelledBy="file-repo-allow-insecure-label"
                  />
                  {allowInsecureUrl ? (
                    <p className="text-xs text-destructive">
                      Warning: SSRF protection is disabled for this repository — http:// endpoints
                      and hosts resolving to private/loopback addresses are accepted. Enable only
                      for trusted, self-contained networks (e.g. the bundled in-cluster object
                      store).
                    </p>
                  ) : (
                    <p className="text-xs text-muted-foreground">
                      Only endpoints on public addresses are accepted (recommended).
                    </p>
                  )}
                </div>
              </>
            )}

            <div className="space-y-2">
              <Label htmlFor="file-repo-direct-download-url">Direct download URL (optional)</Label>
              <Input
                id="file-repo-direct-download-url"
                value={directDownloadUrl}
                onChange={(event) => setDirectDownloadUrl(event.target.value)}
                placeholder="http://s3-branch.example.net:8080/hegemony"
              />
              {directDownloadUrl.trim() ? (
                <p className="text-xs text-destructive">
                  Warning: download steps send targets to this address instead of the API, and the
                  file is fetched there without a login. Anyone who can reach the address and knows
                  a file&apos;s path can download it. Use it only on a network you trust.
                </p>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Lets devices and servers download this repository&apos;s files from a web server
                  near them, such as a public bucket or a read-only web server in front of the
                  bucket. The file&apos;s object key is added to this address. Leave empty to
                  download through the API with a short-lived link (recommended).
                </p>
              )}
            </div>

            {!isEditing && (
              <div className="flex items-center gap-2">
                <Checkbox
                  id="file-repo-default"
                  checked={makeDefault}
                  onCheckedChange={(checked) => setMakeDefault(checked === true)}
                />
                <Label htmlFor="file-repo-default" className="font-normal">
                  Set as the organization&apos;s default repository
                </Label>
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
