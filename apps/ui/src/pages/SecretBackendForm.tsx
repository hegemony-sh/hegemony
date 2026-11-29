// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SecretBackendForm Page - Create/Edit secret backends
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { useParams, useNavigate, useLocation } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  getSecretBackend,
  createSecretBackend,
  updateSecretBackend,
  fetchSecretBackendTypes,
} from '../api/client';
import type {
  SecretBackendCreate,
  SecretBackendTypeInfo,
  SecretBackendUpdate,
} from '../api/contract';
import { PageHeader } from '../layout/PageHeader';
import { usePermissions } from '@/auth';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { AlertCircle, Info } from 'lucide-react';
import {
  buildInitialConfig,
  hydrateConfig,
  SchemaForm,
  type JsonSchema,
} from '@/components/SchemaForm';
import { clampDisplayName } from '@/lib/validation';

type Mode = 'create' | 'edit';

function isJsonObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function jsonObjectOrEmpty(value: unknown): Record<string, unknown> {
  return isJsonObject(value) ? value : {};
}

function backendTypeSchema(
  types: SecretBackendTypeInfo[],
  backendType: string,
): SecretBackendTypeInfo | undefined {
  return types.find((entry) => entry.backend_type === backendType);
}

export default function SecretBackendForm() {
  const { backendId } = useParams<{ backendId: string }>();
  const { can } = usePermissions();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const backToPath = '/settings/backends';

  // Determine mode from URL
  const mode: Mode = location.pathname.includes('/edit') ? 'edit' : 'create';
  const isEditing = mode === 'edit';

  const typesQuery = useQuery({
    queryKey: ['secret-backend-types'],
    queryFn: fetchSecretBackendTypes,
  });

  // Fetch existing backend for edit
  const { data: backend, isLoading: backendLoading } = useQuery({
    queryKey: ['secret-backend', backendId],
    queryFn: () => getSecretBackend(backendId!),
    enabled: isEditing && !!backendId,
  });

  // Form state
  const [tag, setTag] = useState('');
  const [scheme, setScheme] = useState('');
  const [name, setName] = useState('');
  const [type, setType] = useState('');
  const [schemaType, setSchemaType] = useState<string>('');
  const [isDefault, setIsDefault] = useState(false);
  const [enabled, setEnabled] = useState(true);
  const [readOnly, setReadOnly] = useState(false);
  const [config, setConfig] = useState<Record<string, unknown>>({});
  const [configErrors, setConfigErrors] = useState<Record<string, string>>({});
  const [description, setDescription] = useState('');

  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const selectedBackendType = useMemo(
    () => backendTypeSchema(typesQuery.data ?? [], type),
    [type, typesQuery.data],
  );
  // Hidden types (legacy aliases) stay in typesQuery.data so edit mode can resolve their
  // schema and display name, but only visible types are offered when creating.
  const visibleTypes = useMemo(
    () => (typesQuery.data ?? []).filter((bt) => !bt.hidden),
    [typesQuery.data],
  );
  const configSchema = jsonObjectOrEmpty(selectedBackendType?.config_schema) as JsonSchema;
  const builtForTypeRef = useRef<string | null>(null);
  // Raw config keys as loaded from the server (pre-hydration), so the submit handler can
  // tell "the user cleared this field" apart from "this field was never set".
  const loadedConfigKeysRef = useRef<Set<string>>(new Set());

  const dirtySnapshot = useMemo(
    () =>
      JSON.stringify({
        tag,
        scheme,
        name,
        type,
        schemaType,
        isDefault,
        enabled,
        readOnly,
        config,
        description,
      }),
    [config, description, enabled, isDefault, name, readOnly, scheme, schemaType, tag, type],
  );
  const isDirty = useFormDirtyState(dirtySnapshot, {
    isReady: formInitialized,
    resetKey: `${mode}:${backendId ?? 'new'}:${location.key}`,
  });
  const detailPath = backendId ? `/settings/backends/${backendId}` : backToPath;
  const cancelPath = mode === 'create' ? backToPath : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${backendId ?? 'new'}:${location.key}`,
  });

  // Reset edit-session initialization for each navigation attempt to this form
  useEffect(() => {
    setFormInitialized(false);
    setError(null);
  }, [backendId, location.key]);

  // Initialize form (create mode: first available type + its defaults; edit mode: existing backend).
  useEffect(() => {
    if (formInitialized || typesQuery.isLoading) {
      return;
    }

    if (mode === 'create') {
      const firstType = visibleTypes[0];
      const backendType = firstType?.backend_type ?? '';
      setTag('');
      setScheme('');
      setName('');
      setType(backendType);
      setSchemaType('');
      setIsDefault(false);
      setEnabled(true);
      setReadOnly(false);
      setDescription('');
      if (firstType) {
        const initial = buildInitialConfig(
          jsonObjectOrEmpty(firstType.config_schema) as JsonSchema,
          jsonObjectOrEmpty(firstType.default_config),
        );
        setConfig(initial);
        builtForTypeRef.current = backendType;
      }
      setFormInitialized(true);
      return;
    }

    if (!backend) {
      return;
    }

    const existing = isJsonObject(backend.config) ? backend.config : {};
    const backendTypeInfo = backendTypeSchema(typesQuery.data ?? [], backend.type);
    const initial = backendTypeInfo
      ? hydrateConfig(
          jsonObjectOrEmpty(backendTypeInfo.config_schema) as JsonSchema,
          jsonObjectOrEmpty(backendTypeInfo.default_config),
          existing,
        )
      : existing;
    loadedConfigKeysRef.current = new Set(Object.keys(existing));

    setTag(backend.tag);
    setScheme(backend.scheme);
    setName(backend.name);
    setType(backend.type);
    setSchemaType(backend.schema_type || '');
    setIsDefault(backend.is_default);
    setEnabled(backend.enabled !== false);
    setReadOnly(Boolean(backend.read_only));
    setConfig(initial);
    setDescription(backend.description || '');
    builtForTypeRef.current = backend.type;

    setFormInitialized(true);
  }, [formInitialized, mode, backend, typesQuery.data, typesQuery.isLoading, visibleTypes]);

  // Create mode: rebuild the config defaults when the user switches backend type.
  useEffect(() => {
    if (!formInitialized || mode !== 'create' || !type || !selectedBackendType) {
      return;
    }
    if (builtForTypeRef.current === type) {
      return;
    }
    const initial = buildInitialConfig(
      configSchema,
      jsonObjectOrEmpty(selectedBackendType.default_config),
    );
    setConfig(initial);
    builtForTypeRef.current = type;
  }, [configSchema, formInitialized, mode, type, selectedBackendType]);

  // Default scheme to tag in create mode when user hasn't set it
  useEffect(() => {
    if (mode === 'create' && tag && !scheme) {
      setScheme(tag);
    }
  }, [mode, tag, scheme]);

  // Validate tag format (lowercase, alphanumeric, underscores)
  const tagPattern = /^[a-z][a-z0-9_]*$/;
  const isValidTag = !tag || tagPattern.test(tag);
  const isValidScheme = !scheme || tagPattern.test(scheme);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);

    try {
      let nextPath = detailPath;

      if (isEditing && backendId) {
        // SchemaForm drops a key from `config` when the user clears its field. The
        // update endpoint otherwise merges old + new config, so an absent key would
        // silently keep its previously stored value. Send explicit nulls for keys
        // that were loaded from the backend but are no longer present so the server
        // deletes them instead.
        const clearedKeys = [...loadedConfigKeysRef.current].filter((key) => !(key in config));
        const configPayload: Record<string, unknown> = { ...config };
        for (const key of clearedKeys) {
          configPayload[key] = null;
        }
        const updateData: SecretBackendUpdate = {
          scheme: scheme || '',
          name: name || null,
          schema_type: schemaType || null,
          is_default: isDefault,
          enabled,
          read_only: readOnly,
          config: configPayload,
          description: description || null,
        };
        await updateSecretBackend(backendId, updateData);
        queryClient.invalidateQueries({
          queryKey: ['secret-backend', backendId],
        });
      } else {
        const createData: SecretBackendCreate = {
          tag,
          scheme: scheme || '',
          name,
          type,
          schema_type: schemaType || null,
          is_default: isDefault,
          read_only: readOnly,
          config,
          description: description || null,
        };
        const created = await createSecretBackend(createData);
        nextPath = `/settings/backends/${created.id}`;
      }

      queryClient.invalidateQueries({ queryKey: ['secret-backends'] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save backend');
    } finally {
      setSaving(false);
    }
  };

  if ((isEditing && backendLoading) || typesQuery.isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const canSave = isEditing
    ? can('PATCH', '/settings/secrets-backends/{backend_id}')
    : can('POST', '/settings/secrets-backends');
  if (!canSave) {
    return <PermissionDenied message="You do not have permission to manage secret backends." />;
  }

  // Without backend-type metadata there's nothing to create against, so block the whole
  // page in create mode. In edit mode, keep basic-info fields editable and only degrade
  // the Configuration section below (an existing backend's metadata/name/description
  // shouldn't become uneditable just because the type registry failed to load).
  const typeMetadataUnavailable = Boolean(typesQuery.error) || (typesQuery.data?.length ?? 0) === 0;
  // Create mode additionally needs at least one non-hidden type to offer.
  const creatableTypesUnavailable = Boolean(typesQuery.error) || visibleTypes.length === 0;

  if (mode === 'create' && creatableTypesUnavailable) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {typesQuery.error instanceof Error
          ? typesQuery.error.message
          : typesQuery.error
            ? 'Failed to load secret backend types'
            : 'No secret backend types are available.'}
      </div>
    );
  }

  const actionWord = mode === 'edit' ? 'Edit' : 'New';
  const configValid = Object.keys(configErrors).length === 0;
  const canSubmit =
    !!tag.trim() &&
    !!scheme.trim() &&
    !!name.trim() &&
    !!type &&
    isValidTag &&
    isValidScheme &&
    configValid;

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={actionWord}
        titleEntity="Secret Backend"
        itemName={mode === 'edit' && backend ? backend.name : undefined}
        backTo={{ label: 'Secret Backends', to: backToPath }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive flex items-center gap-2">
          <AlertCircle className="h-4 w-4" />
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <div className="grid gap-6 md:grid-cols-2">
          {/* Basic Info Card */}
          <Card>
            <CardHeader>
              <CardTitle>Backend Details</CardTitle>
              <CardDescription>Basic information about this secrets backend.</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="space-y-2">
                <Label htmlFor="tag">
                  Tag <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="tag"
                  value={tag}
                  onChange={(e) => setTag(e.target.value.toLowerCase())}
                  placeholder="e.g., vault_prod"
                  disabled={isEditing}
                  required
                />
                {!isValidTag && tag && (
                  <p className="text-xs text-destructive">
                    Tag must start with a letter and contain only lowercase letters, numbers, and
                    underscores.
                  </p>
                )}
                <p className="text-xs text-muted-foreground">
                  Stable backend identifier. Secret references use the prefix below.
                </p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="scheme">
                  Reference Prefix <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="scheme"
                  value={scheme}
                  onChange={(e) => setScheme(e.target.value.toLowerCase())}
                  placeholder="e.g., vault"
                  required
                />
                {!isValidScheme && scheme && (
                  <p className="text-xs text-destructive">
                    Prefix must start with a letter and contain only lowercase letters, numbers, and
                    underscores.
                  </p>
                )}
                <p className="text-xs text-muted-foreground">
                  Prefix used in secret references (e.g., vault://path/key). Defaults to the tag.
                </p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="name"
                  value={name}
                  onChange={(e) => setName(clampDisplayName(e.target.value))}
                  placeholder="e.g., Production OpenBao"
                  required
                />
                <p className="text-xs text-muted-foreground">Human-readable display name</p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="type">
                  Type <span className="text-destructive">*</span>
                </Label>
                <Select value={type} onValueChange={setType} disabled={isEditing}>
                  <SelectTrigger id="type">
                    <SelectValue placeholder="Select backend type" />
                  </SelectTrigger>
                  <SelectContent>
                    {/* Edit mode renders the full list so a hidden legacy type still shows
                        its display name in the (disabled) select. */}
                    {(isEditing ? (typesQuery.data ?? []) : visibleTypes).map((bt) => (
                      <SelectItem key={bt.backend_type} value={bt.backend_type}>
                        {bt.display_name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {selectedBackendType?.description && (
                  <p className="text-xs text-muted-foreground">{selectedBackendType.description}</p>
                )}
              </div>

              <div className="flex items-center space-x-3 rounded-lg border p-4">
                <Checkbox
                  id="isDefault"
                  checked={isDefault}
                  onCheckedChange={(checked) => setIsDefault(checked === true)}
                />
                <div className="space-y-0.5">
                  <Label htmlFor="isDefault" className="text-base font-medium cursor-pointer">
                    Default Backend
                  </Label>
                  <p className="text-sm text-muted-foreground">
                    Use this backend when creating new secrets
                  </p>
                </div>
              </div>

              {isEditing && (
                <div className="flex items-center space-x-3 rounded-lg border p-4">
                  <Checkbox
                    id="enabled"
                    checked={enabled}
                    onCheckedChange={(checked) => setEnabled(checked === true)}
                  />
                  <div className="space-y-0.5">
                    <Label htmlFor="enabled" className="text-base font-medium cursor-pointer">
                      Enabled
                    </Label>
                    <p className="text-sm text-muted-foreground">
                      Disabled backends are skipped for secret resolution and reject secret
                      operations
                    </p>
                  </div>
                </div>
              )}

              <div className="flex items-center space-x-3 rounded-lg border p-4">
                <Checkbox
                  id="readOnly"
                  checked={readOnly}
                  onCheckedChange={(checked) => setReadOnly(checked === true)}
                />
                <div className="space-y-0.5">
                  <Label htmlFor="readOnly" className="text-base font-medium cursor-pointer">
                    Read-only
                  </Label>
                  <p className="text-sm text-muted-foreground">
                    Reject creating, updating, and deleting secrets in this backend; reading and
                    browsing stay allowed
                  </p>
                </div>
              </div>

              <div className="space-y-2">
                <Label htmlFor="description">Description</Label>
                <Input
                  id="description"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Optional description..."
                />
              </div>
            </CardContent>
          </Card>

          {/* Configuration Card */}
          <Card>
            <CardHeader>
              <CardTitle>Configuration</CardTitle>
              <CardDescription>
                Backend-specific configuration. Use secret references for sensitive values.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="rounded-md border border-accent/20 bg-accent/5 p-4">
                <div className="flex gap-2">
                  <Info className="h-4 w-4 text-accent-foreground mt-0.5 shrink-0" />
                  <div className="text-sm text-muted-foreground">
                    <p className="font-medium text-foreground">Secret References</p>
                    <p className="mt-1">
                      For sensitive config values (tokens, passwords), use secret references:
                    </p>
                    <ul className="mt-2 list-disc pl-4 space-y-1">
                      <li>
                        <code className="text-xs bg-muted px-1 py-0.5 rounded">
                          {"{{ env('VAULT_TOKEN') }}"}
                        </code>{' '}
                        - from environment variable
                      </li>
                      <li>
                        <code className="text-xs bg-muted px-1 py-0.5 rounded">
                          {"{{ file('vault_token') }}"}
                        </code>{' '}
                        - from Docker secrets file
                      </li>
                    </ul>
                  </div>
                </div>
              </div>

              {typeMetadataUnavailable ? (
                <p className="text-sm text-destructive">
                  Backend type metadata is unavailable, so configuration cannot be edited right now.
                  Other fields can still be saved.
                </p>
              ) : selectedBackendType ? (
                <SchemaForm
                  key={type}
                  schema={configSchema}
                  value={config}
                  onChange={setConfig}
                  allowEnvAndFile
                  providerDefaults={jsonObjectOrEmpty(selectedBackendType.default_config)}
                  onValidityChange={setConfigErrors}
                />
              ) : isEditing && type ? (
                // The registry loaded but no longer contains this backend's type (e.g.
                // its plugin was uninstalled) — the Type select is disabled in edit
                // mode, so "select a type" would be a dead end.
                <p className="text-sm text-destructive">
                  Backend type &apos;{type}&apos; is not currently registered, so its configuration
                  cannot be edited. Other fields can still be saved.
                </p>
              ) : (
                <p className="text-sm text-muted-foreground">
                  Select a backend type to configure it.
                </p>
              )}

              {isEditing && (
                <p className="text-xs text-muted-foreground">
                  Sensitive values are stored as references (e.g.{' '}
                  <code className="text-xs bg-muted px-1 py-0.5 rounded">{"{{ env('...') }}"}</code>
                  ), never as raw secret values.
                </p>
              )}
            </CardContent>
          </Card>
        </div>

        {/* Form Actions */}
        <div className="flex justify-end gap-3 mt-6">
          <Button type="button" variant="outline" onClick={() => navigate(cancelPath)}>
            Cancel
          </Button>
          <Button type="submit" disabled={saving || !canSubmit || (isEditing && !isDirty)}>
            {saving ? 'Saving...' : isEditing ? 'Save Changes' : 'Create Backend'}
          </Button>
        </div>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
