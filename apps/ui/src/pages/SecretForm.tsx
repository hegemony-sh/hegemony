// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SecretForm Page - Create/Edit backend-stored secrets
 */
import { useEffect, useMemo, useState } from 'react';
import { useParams, useNavigate, useLocation } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  getSecret,
  createSecret,
  updateSecret,
  listSecretBackends,
  browseSecretBackend,
} from '../api/client';
import type { SecretCreate, SecretUpdate } from '../api/contract';
import { PageHeader } from '../layout/PageHeader';
import { useAuth } from '@/auth';
import { Button } from '@/components/ui/button';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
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
import { validateIdentifier, IDENTIFIER_FORMAT_HINT, LIMITS } from '../lib/validation';

type Mode = 'create' | 'edit';

// Backend types that follow the platform's orgs/{org}/secrets/{name} folder convention.
// Other backends (e.g. 1Password) address secrets as <container>/<item>, so the create
// form offers their top-level containers (from backend browsing) instead of the org
// convention. Should eventually come from backend-type metadata rather than a UI list.
//
// Every KV v2 type belongs here, openbao included: leaving one out does not degrade
// gracefully. The form falls through to the container branch, offers the mount's only
// top-level folder ("orgs"), and computes "orgs/<name>" -- which the API rejects with
// 422 "Secret folder belongs to another organization", because that path is inside the
// orgs/ namespace but names no org. The single offered choice is the one that cannot work.
const VAULT_CONVENTION_TYPES = new Set(['vault', 'vault_kv2', 'openbao']);

function parseSecretFolder(folder: string): { org: string; subfolder: string } {
  const folderParts = folder.split('/');
  const org = folderParts[0] === 'orgs' && folderParts[1] ? folderParts[1] : 'default';
  const secretsIdx = folderParts.indexOf('secrets');
  const subfolder =
    secretsIdx >= 0 && folderParts.length > secretsIdx + 2
      ? folderParts.slice(secretsIdx + 1, -1).join('/')
      : '';

  return { org, subfolder };
}

export default function SecretForm() {
  const { secretId } = useParams<{ secretId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  // Determine mode from URL
  const mode: Mode = location.pathname.includes('/edit') ? 'edit' : 'create';
  const isEditing = mode === 'edit';

  // Claim mode: /secrets/new opened from the discovered-secrets list registers an
  // existing backend path as a managed secret. Nothing is written to the backend, so
  // the path and backend are fixed and no key-value pairs are collected.
  interface ClaimTarget {
    backendId: string;
    folder: string;
  }
  const claim: ClaimTarget | null =
    mode === 'create' ? ((location.state as { claim?: ClaimTarget } | null)?.claim ?? null) : null;
  const isClaiming = claim !== null;
  const claimBackendId = claim?.backendId ?? '';
  // Default the Hegemony name to the path's last segment, reduced to identifier charset.
  const claimDefaultName = (claim?.folder.split('/').pop() ?? '')
    .toLowerCase()
    .replace(/\s+/g, '-')
    .replace(/[^a-z0-9_-]/g, '');

  // Fetch available backends (for create mode)
  const { data: backends = [], isLoading: backendsLoading } = useQuery({
    queryKey: ['secret-backends'],
    queryFn: listSecretBackends,
    staleTime: 5 * 60 * 1000, // 5 minutes
  });

  // Backends marked read-only by an admin reject secret writes; exclude them from creation.
  const writableBackends = useMemo(() => backends.filter((b) => !b.read_only), [backends]);

  // Fetch existing secret for edit
  const { data: secret, isLoading: secretLoading } = useQuery({
    queryKey: ['secret', secretId],
    queryFn: () => getSecret(secretId!),
    enabled: mode === 'edit' && !!secretId,
  });

  // Key-value pair type
  interface KeyValuePair {
    key: string;
    value: string;
  }

  // Form state
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [backendId, setBackendId] = useState<string>('');
  const [subfolder, setSubfolder] = useState('');
  const [container, setContainer] = useState('');
  const [keyValuePairs, setKeyValuePairs] = useState<KeyValuePair[]>([{ key: '', value: '' }]);
  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nameError, setNameError] = useState<string | null>(null);
  const [keyErrors, setKeyErrors] = useState<Record<number, string | null>>({});

  // Find default backend (among writable ones — read-only backends cannot store new secrets)
  const defaultBackend = writableBackends.find((b) => b.is_default) || writableBackends[0];
  const selectedBackend = backends.find((b) => b.id === backendId);
  const referenceScheme = selectedBackend?.scheme || secret?.backend_scheme || '';

  // Non-vault backends address secrets as <container>/<item>; offer the backend's
  // top-level containers (e.g. 1Password vaults) instead of the org convention.
  const usesOrgConvention = !selectedBackend || VAULT_CONVENTION_TYPES.has(selectedBackend.type);
  const containersQuery = useQuery({
    queryKey: ['secret-backend-items', backendId, ''],
    queryFn: () => browseSecretBackend(backendId, ''),
    enabled: mode === 'create' && !isClaiming && !!backendId && !usesOrgConvention,
    retry: false,
  });
  const containers = useMemo(
    () =>
      (containersQuery.data?.entries ?? [])
        .filter((entry) => entry.endsWith('/'))
        .map((entry) => entry.replace(/\/$/, '')),
    [containersQuery.data],
  );
  // 501 (backend can't list) or any listing failure: fall back to a free-text folder.
  const containerBrowseUnavailable = Boolean(containersQuery.error);

  // The org segment of the folder path is not user-selectable: new secrets
  // always live in the active organization's namespace (including the shared
  // org when authoring there — the backend rejects any other prefix), and
  // editing keeps the secret's existing namespace verbatim.
  const { activeOrg } = useAuth();
  const org =
    mode === 'edit' && secret
      ? parseSecretFolder(secret.folder).org
      : (activeOrg?.slug ?? 'default');

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({ name, description, backendId, org, subfolder, container, keyValuePairs }),
    [backendId, container, description, keyValuePairs, name, org, subfolder],
  );
  const initialFormSnapshot = useMemo(() => {
    if (mode === 'create') {
      return JSON.stringify({
        name: claimDefaultName,
        description: '',
        backendId: claimBackendId || (defaultBackend?.id ?? ''),
        org: activeOrg?.slug ?? 'default',
        subfolder: '',
        container: '',
        keyValuePairs: [{ key: '', value: '' }],
      });
    }

    if (!secret) {
      return null;
    }

    const folderState = parseSecretFolder(secret.folder);
    return JSON.stringify({
      name: secret.name,
      description: secret.description || '',
      backendId: secret.backend_id || '',
      org: folderState.org,
      subfolder: folderState.subfolder,
      container: '',
      keyValuePairs:
        secret.keys && secret.keys.length > 0
          ? secret.keys.map((key: string) => ({ key, value: '' }))
          : [{ key: '', value: '' }],
    });
  }, [activeOrg?.slug, claimBackendId, claimDefaultName, defaultBackend?.id, mode, secret]);
  const isDirty = useFormDirtyState(formSnapshot, {
    isReady:
      mode === 'create'
        ? !backendsLoading &&
          initialFormSnapshot !== null &&
          (isClaiming || backends.length === 0 || !!defaultBackend)
        : initialFormSnapshot !== null && formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${secretId ?? 'new'}:${location.key}`,
  });
  const detailPath = secretId ? `/secrets/${secretId}` : '/secrets';
  const cancelPath = mode === 'create' ? '/secrets' : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${secretId ?? 'new'}:${location.key}`,
  });

  // Compute the final folder path: org convention for vault-family backends,
  // <container>/<name> for backends that address secrets by top-level container.
  // Claims point at a path that already exists, verbatim.
  const computedFolder = (() => {
    if (claim) {
      return claim.folder;
    }
    const safeName = name
      .trim()
      .toLowerCase()
      .replace(/\s+/g, '-')
      .replace(/[^a-z0-9_-]/g, '');
    if (!usesOrgConvention) {
      return [container.trim().replace(/\/+$/, ''), safeName].filter(Boolean).join('/');
    }
    const parts = ['orgs', org, 'secrets'];
    if (subfolder.trim()) {
      parts.push(subfolder.trim());
    }
    if (safeName) {
      parts.push(safeName);
    }
    return parts.join('/');
  })();

  // Reset local form state for each navigation attempt so each create/edit session
  // starts fresh (claims start prefilled from the discovered item).
  useEffect(() => {
    setName(claimDefaultName);
    setDescription('');
    setBackendId(claimBackendId);
    setSubfolder('');
    setContainer('');
    setKeyValuePairs([{ key: '', value: '' }]);
    setFormInitialized(false);
    setNameError(null);
    setKeyErrors({});
    setError(null);
  }, [claimBackendId, claimDefaultName, location.key, secretId]);

  // Initialize backend selection when backends load (create mode only; claims already
  // carry their backend, which may be read-only and absent from the writable list).
  useEffect(() => {
    if (mode === 'create' && !isClaiming && !backendId && defaultBackend) {
      setBackendId(defaultBackend.id);
    }
  }, [mode, isClaiming, backendId, defaultBackend]);

  // Containers are backend-specific; a stale pick must not survive a backend switch.
  useEffect(() => {
    setContainer('');
  }, [backendId]);

  // Initialize form from secret data (for edit)
  useEffect(() => {
    if (mode === 'create' || !secret || formInitialized) return;

    setName(secret.name);
    setDescription(secret.description || '');
    setBackendId(secret.backend_id || '');
    setSubfolder(parseSecretFolder(secret.folder).subfolder);
    // For edit mode, initialize with existing keys (values are empty - user must re-enter to update)
    if (secret.keys && secret.keys.length > 0) {
      setKeyValuePairs(secret.keys.map((k: string) => ({ key: k, value: '' })));
    } else {
      setKeyValuePairs([{ key: '', value: '' }]);
    }
    setFormInitialized(true);
  }, [mode, secret, formInitialized]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);

    try {
      // Convert key-value pairs to values object
      const values: Record<string, string> = {};
      const newKeyErrors: Record<number, string | null> = {};
      let hasValidPair = false;

      for (let i = 0; i < keyValuePairs.length; i++) {
        const { key, value } = keyValuePairs[i];
        if (key.trim() && value.trim()) {
          // Validate key format
          const keyValidation = validateIdentifier(key.trim(), 'Key');
          if (!keyValidation.valid) {
            newKeyErrors[i] = keyValidation.error || null;
            continue;
          }
          values[key.trim()] = value.trim();
          hasValidPair = true;
        } else if (key.trim() && !value.trim()) {
          // Key without value in create mode is an error
          if (!isEditing) {
            newKeyErrors[i] = 'Value is required';
          }
        }
      }

      setKeyErrors(newKeyErrors);
      if (Object.keys(newKeyErrors).length > 0) {
        setSaving(false);
        return;
      }

      if (isEditing && secretId) {
        // Update - only include changed fields
        const updateData: SecretUpdate = {};

        // Include name only if changed
        if (name !== secret?.name) {
          updateData.name = name;
        }

        // Include description only if changed
        const currentDescription = secret?.description ?? '';
        if (description !== currentDescription) {
          updateData.description = description === '' ? null : description;
        }

        // Include values if any pairs have values (for rotation)
        if (Object.keys(values).length > 0) {
          updateData.values = values;
        }

        // Removed rows delete their keys from the backend data. Keys the secret
        // originally had but that no longer appear in the editor are the deletions.
        const remainingKeys = new Set(keyValuePairs.map((pair) => pair.key.trim()).filter(Boolean));
        const deleteKeys = (secret?.keys ?? []).filter((key) => !remainingKeys.has(key));
        if (deleteKeys.length > 0) {
          if (remainingKeys.size === 0) {
            setError('A secret must keep at least one key; delete the secret instead.');
            setSaving(false);
            return;
          }
          updateData.delete_keys = deleteKeys;
        }

        await updateSecret(secretId, updateData);
        queryClient.invalidateQueries({ queryKey: ['secret', secretId] });
        queryClient.invalidateQueries({ queryKey: ['secrets'] });
        allowNextNavigation(() => navigate(detailPath));
        return;
      } else {
        // Create - validate name and require at least one key-value pair
        const nameValidation = validateIdentifier(name.trim(), 'Name');
        if (!nameValidation.valid) {
          setNameError(nameValidation.error || null);
          setSaving(false);
          return;
        }
        if (isClaiming && claim) {
          // Claims register the existing path as-is; nothing is written to the backend.
          const created = await createSecret({
            name: name.trim(),
            description: description || null,
            backend_id: claim.backendId,
            folder: claim.folder,
            claim_existing: true,
          });
          queryClient.invalidateQueries({ queryKey: ['secrets'] });
          allowNextNavigation(() => navigate(`/secrets/${created.id}`));
          return;
        }
        if (!hasValidPair) {
          setError('At least one key-value pair is required');
          setSaving(false);
          return;
        }
        if (!usesOrgConvention && !container.trim()) {
          setError('Select the folder the secret will be stored in');
          setSaving(false);
          return;
        }
        // Look up backend ID from tag
        const submitBackend = backends.find((b) => b.id === backendId);
        const createData: SecretCreate = {
          name: name.trim(),
          description: description || null,
          backend_id: submitBackend?.id || undefined,
          folder: computedFolder || undefined,
          values,
          claim_existing: false,
        };
        const created = await createSecret(createData);
        queryClient.invalidateQueries({ queryKey: ['secrets'] });
        allowNextNavigation(() => navigate(`/secrets/${created.id}`));
        return;
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save secret');
    } finally {
      setSaving(false);
    }
  };

  if (mode === 'edit' && secretLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const actionWord = mode === 'edit' ? 'Edit' : isClaiming ? 'Claim' : 'New';

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={actionWord}
        titleEntity="Secret"
        itemName={mode === 'edit' && secret ? secret.name : undefined}
        backTo={{ label: 'Secrets', to: '/secrets' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit} autoComplete="off">
        <Card>
          <CardHeader>
            <CardTitle>Secret Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-6">
            {isClaiming ? (
              <div className="rounded-md border border-accent/20 bg-accent/5 p-4">
                <p className="text-sm text-muted-foreground">
                  <strong>Claiming an existing secret:</strong> the values already stored at{' '}
                  <code className="font-mono">{claim?.folder}</code> are left untouched — this only
                  registers the secret in Hegemony so it gains a name, description, and audit trail.
                  Values can be rotated afterwards by editing the secret.
                </p>
              </div>
            ) : (
              <div className="rounded-md border border-accent/20 bg-accent/5 p-4">
                <p className="text-sm text-muted-foreground">
                  <strong>Security Note:</strong> Secret values are stored in the configured secret
                  backend and are never returned by the API. When editing, leave the value field
                  empty to keep the existing value, or enter a new value to rotate the secret.
                </p>
              </div>
            )}

            {/* Usage Preview */}
            <div className="rounded-md border border-muted bg-muted/30 p-4">
              <p className="text-xs text-muted-foreground mb-2">
                <strong>Usage in Flows:</strong> Reference this secret's keys in step parameters:
              </p>
              <div className="space-y-1">
                {keyValuePairs
                  .filter((pair) => pair.key.trim())
                  .slice(0, 3)
                  .map((pair, idx) => (
                    <code
                      key={idx}
                      className="font-mono text-sm bg-muted px-2 py-1 rounded block break-all"
                    >
                      {`{{ secret('${referenceScheme || '<backend>'}://${computedFolder || '<path>'}/${pair.key.trim()}') }}`}
                    </code>
                  ))}
                {keyValuePairs.filter((p) => p.key.trim()).length === 0 && (
                  <code className="font-mono text-sm bg-muted px-2 py-1 rounded block break-all">
                    {`{{ secret('${referenceScheme || '<backend>'}://${computedFolder || '<path>'}/<key>') }}`}
                  </code>
                )}
                {keyValuePairs.filter((p) => p.key.trim()).length > 3 && (
                  <p className="text-xs text-muted-foreground">
                    ...and {keyValuePairs.filter((p) => p.key.trim()).length - 3} more keys
                  </p>
                )}
              </div>
              <p className="text-xs text-muted-foreground mt-2">
                Secrets are resolved just-in-time by the worker and never logged.
              </p>
            </div>

            <div className="grid gap-4">
              <div className="space-y-2">
                <Label htmlFor="name">
                  Name <span className="text-destructive">*</span>
                </Label>
                {isEditing ? (
                  <Input id="name" value={name} disabled className="bg-muted" />
                ) : (
                  <Input
                    id="name"
                    value={name}
                    onChange={(e) => {
                      setName(e.target.value);
                      setNameError(null);
                    }}
                    onBlur={() => {
                      if (name.trim()) {
                        const result = validateIdentifier(name.trim(), 'Name');
                        if (!result.valid) setNameError(result.error || null);
                      }
                    }}
                    placeholder="e.g., device-ssh-password"
                    className={nameError ? 'border-destructive' : ''}
                    maxLength={LIMITS.NAME_MAX}
                    autoComplete="off"
                    required
                  />
                )}
                {nameError ? (
                  <p className="text-xs text-destructive">{nameError}</p>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    {isEditing
                      ? 'Name cannot be changed (it is part of the secret path).'
                      : `${IDENTIFIER_FORMAT_HINT}. Used as the secret identifier in the backend path.`}
                  </p>
                )}
              </div>

              {/* Backend selection - only on create, read-only on edit */}
              {backends.length > 0 && (
                <div className="space-y-2">
                  <Label htmlFor="backend">
                    Backend{' '}
                    {!isEditing && !isClaiming && <span className="text-destructive">*</span>}
                  </Label>
                  {isEditing || isClaiming ? (
                    <Input
                      id="backend"
                      value={backends.find((b) => b.id === backendId)?.name || 'Unassigned backend'}
                      disabled
                      className="bg-muted"
                    />
                  ) : (
                    <Select value={backendId} onValueChange={setBackendId}>
                      <SelectTrigger>
                        <SelectValue placeholder="Select a backend" />
                      </SelectTrigger>
                      <SelectContent>
                        {writableBackends.map((backend) => (
                          <SelectItem key={backend.id} value={backend.id}>
                            {backend.name}
                            {backend.is_default && (
                              <span className="ml-2 text-xs text-muted-foreground">(default)</span>
                            )}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  )}
                  {!isEditing && !isClaiming && writableBackends.length < backends.length && (
                    <p className="text-xs text-muted-foreground">
                      Backends marked read-only are not listed — their secrets can only be read and
                      referenced from templates.
                    </p>
                  )}
                  <p className="text-xs text-muted-foreground">
                    {isClaiming
                      ? 'The backend the existing secret was discovered in.'
                      : isEditing
                        ? 'Backend cannot be changed after creation.'
                        : 'Where the secret value will be stored.'}
                  </p>
                </div>
              )}

              {/* Storage path configuration */}
              <div className="space-y-4 p-4 border rounded-md bg-muted/10">
                <div className="space-y-1">
                  <Label className="text-sm font-medium">Storage Path</Label>
                  <p className="text-xs text-muted-foreground">
                    {isClaiming
                      ? 'The existing path in the backend; claiming does not move or rewrite it.'
                      : isEditing
                        ? 'Path cannot be changed after creation.'
                        : 'Configure where the secret will be stored in the backend.'}
                  </p>
                </div>

                {isEditing || isClaiming ? (
                  // Read-only display for edit and claim modes
                  <div className="space-y-2">
                    <Label className="text-xs text-muted-foreground">Full Path</Label>
                    <div className="font-mono text-sm bg-muted px-3 py-2 rounded border break-all">
                      {isClaiming ? claim?.folder : secret?.folder}
                    </div>
                  </div>
                ) : !usesOrgConvention ? (
                  // Container-addressed backends (e.g. 1Password): pick a top-level folder.
                  <>
                    <div className="space-y-2">
                      <Label htmlFor="container">
                        Folder <span className="text-destructive">*</span>
                      </Label>
                      {/* Fall back to free text when the backend can't list (501/error)
                          or lists no folders — an empty required select is a dead end. */}
                      {containerBrowseUnavailable ||
                      (!containersQuery.isLoading && containers.length === 0) ? (
                        <Input
                          id="container"
                          value={container}
                          onChange={(e) => setContainer(e.target.value)}
                          placeholder="e.g., Engineering"
                          autoComplete="off"
                        />
                      ) : (
                        <Select
                          value={container}
                          onValueChange={setContainer}
                          disabled={containersQuery.isLoading}
                        >
                          <SelectTrigger id="container">
                            <SelectValue
                              placeholder={
                                containersQuery.isLoading ? 'Loading folders…' : 'Select folder'
                              }
                            />
                          </SelectTrigger>
                          <SelectContent>
                            {containers.map((entry) => (
                              <SelectItem key={entry} value={entry}>
                                {entry}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      )}
                      <p className="text-xs text-muted-foreground">
                        Top-level folder in the backend (e.g. a 1Password vault). The secret name
                        becomes the item name.
                      </p>
                    </div>

                    <div className="space-y-2">
                      <Label className="text-xs text-muted-foreground">Computed Path</Label>
                      <div className="font-mono text-sm bg-muted px-3 py-2 rounded border break-all">
                        {computedFolder || '{folder}/{name}'}
                      </div>
                    </div>
                  </>
                ) : (
                  // KV v2 convention backends: orgs/{org}/secrets/{subfolder}/{name}
                  <>
                    <div className="space-y-2">
                      <Label htmlFor="subfolder">Subfolder (optional)</Label>
                      <Input
                        id="subfolder"
                        value={subfolder}
                        onChange={(e) => setSubfolder(e.target.value)}
                        placeholder="e.g., database or app/prod"
                        autoComplete="off"
                      />
                    </div>

                    <div className="space-y-2">
                      <Label className="text-xs text-muted-foreground">Computed Path</Label>
                      <div className="font-mono text-sm bg-muted px-3 py-2 rounded border break-all">
                        {computedFolder || 'orgs/{org}/secrets/{name}'}
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Path is auto-generated in the current organization&apos;s namespace: orgs /{' '}
                        {org} / secrets / {subfolder ? `${subfolder} / ` : ''}
                        {name || '{secret-name}'}
                      </p>
                    </div>
                  </>
                )}
              </div>

              <div className="space-y-2">
                <Label htmlFor="description">Description</Label>
                <Textarea
                  id="description"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Optional description of this secret's purpose"
                  rows={2}
                  autoComplete="off"
                />
              </div>

              {/* Key-Value Pairs — claims read keys from the backend instead */}
              {isClaiming ? (
                <p className="text-xs text-muted-foreground">
                  Keys and values are read from the backend when the secret is claimed. To rotate a
                  value afterwards, edit the claimed secret.
                </p>
              ) : (
                <div className="space-y-4">
                  <div className="flex items-center justify-between">
                    <Label>
                      Key-Value Pairs {!isEditing && <span className="text-destructive">*</span>}
                    </Label>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => setKeyValuePairs([...keyValuePairs, { key: '', value: '' }])}
                    >
                      + Add Key
                    </Button>
                  </div>

                  {isEditing && (
                    <p className="text-xs text-muted-foreground">
                      Existing keys are shown below. Enter a new value to update, or leave empty to
                      keep the current value. Add new keys using the button above; removing a row
                      deletes that key from the backend when you save.
                    </p>
                  )}

                  <div className="space-y-3">
                    {keyValuePairs.map((pair, index) => (
                      <div key={index} className="flex gap-2 items-start">
                        <div className="flex-1 space-y-1">
                          <Input
                            placeholder="Key name (e.g., password)"
                            value={pair.key}
                            onChange={(e) => {
                              const newPairs = [...keyValuePairs];
                              newPairs[index] = { ...newPairs[index], key: e.target.value };
                              setKeyValuePairs(newPairs);
                              // Clear error for this key
                              if (keyErrors[index]) {
                                const newErrors = { ...keyErrors };
                                delete newErrors[index];
                                setKeyErrors(newErrors);
                              }
                            }}
                            className={keyErrors[index] ? 'border-destructive' : ''}
                            autoComplete="off"
                          />
                          {keyErrors[index] && (
                            <p className="text-xs text-destructive">{keyErrors[index]}</p>
                          )}
                        </div>
                        <div className="flex-1">
                          <Input
                            type="password"
                            placeholder={isEditing && pair.key ? '••••••••' : 'Secret value'}
                            value={pair.value}
                            onChange={(e) => {
                              const newPairs = [...keyValuePairs];
                              newPairs[index] = { ...newPairs[index], value: e.target.value };
                              setKeyValuePairs(newPairs);
                            }}
                            autoComplete="new-password"
                            data-1p-ignore="true"
                            data-lpignore="true"
                          />
                        </div>
                        {keyValuePairs.length > 1 && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            className="text-destructive hover:text-destructive"
                            onClick={() => {
                              const newPairs = keyValuePairs.filter((_, i) => i !== index);
                              setKeyValuePairs(newPairs);
                              // Clear any errors for removed index
                              if (keyErrors[index]) {
                                const newErrors = { ...keyErrors };
                                delete newErrors[index];
                                setKeyErrors(newErrors);
                              }
                            }}
                          >
                            ✕
                          </Button>
                        )}
                      </div>
                    ))}
                  </div>

                  <p className="text-xs text-muted-foreground">
                    {IDENTIFIER_FORMAT_HINT.replace('Must', 'Keys must')}. Common keys: password,
                    username, token, api_key.
                  </p>
                </div>
              )}
            </div>
          </CardContent>
        </Card>

        <div className="flex justify-end gap-3 pt-4">
          <Button type="button" variant="outline" onClick={() => navigate(cancelPath)}>
            Cancel
          </Button>
          <Button
            type="submit"
            disabled={
              saving ||
              !name.trim() ||
              !!nameError ||
              (!isEditing &&
                !isClaiming &&
                !keyValuePairs.some((p) => p.key.trim() && p.value.trim())) ||
              (!isEditing && !isClaiming && !usesOrgConvention && !container.trim()) ||
              (isEditing && !isDirty)
            }
          >
            {saving
              ? 'Saving...'
              : isEditing
                ? 'Update Secret'
                : isClaiming
                  ? 'Claim Secret'
                  : 'Create Secret'}
          </Button>
        </div>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
