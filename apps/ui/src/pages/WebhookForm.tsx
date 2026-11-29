// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * WebhookForm - create and edit form for a webhook endpoint.
 *
 * Covers the whole trust configuration - auth mode, replay window, rate limit,
 * allowed source IPs, and payload mapping - because an endpoint is a
 * publicly-reachable entry point into running flows. A dirty form guards
 * navigation away.
 */

import { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { createWebhook, getWebhook, listFlows, listSecrets, updateWebhook } from '../api/client';
import type {
  Flow,
  SecretRead,
  WebhookAuthMode,
  WebhookEndpointCreate,
  WebhookEndpointUpdate,
} from '../api/contract';
import { apiDefaults } from '../api/contract';
import { PageHeader } from '../layout/PageHeader';
import { Button } from '@/components/ui/button';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { ChipInput } from '@/components/ui/chip-input';
import { ipOrCidrChipValidator, clampDisplayName, withDuplicateSuffix } from '@/lib/validation';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

type Mode = 'create' | 'edit' | 'duplicate';
type VersionMode = '__latest__' | '__pinned__';

const NONE_VALUE = '__none__';
const LATEST_VERSION_VALUE = '__latest__';
const PINNED_VERSION_VALUE = '__pinned__';
const SECRET_REQUIRED_AUTH_MODES = new Set<WebhookAuthMode>([
  'hmac_sha256',
  'hmac_sha512',
  'bearer',
]);

function secretRequiredForAuthMode(mode: WebhookAuthMode): boolean {
  return SECRET_REQUIRED_AUTH_MODES.has(mode);
}

function parseBoundedInteger(
  nextValue: number,
  minimum: number,
  maximum: number,
  current: number,
): number {
  if (!Number.isFinite(nextValue)) {
    return current;
  }
  return Math.min(maximum, Math.max(minimum, Math.trunc(nextValue)));
}

export default function WebhookForm() {
  const { webhookId } = useParams<{ webhookId: string }>();
  const location = useLocation();
  const navigate = useNavigate();

  const mode: Mode = location.pathname.includes('/edit')
    ? 'edit'
    : location.pathname.includes('/duplicate')
      ? 'duplicate'
      : 'create';

  const isEditing = mode === 'edit';

  const [flows, setFlows] = useState<Flow[]>([]);
  const [secrets, setSecrets] = useState<SecretRead[]>([]);
  const [loading, setLoading] = useState(true);
  const [auxLoading, setAuxLoading] = useState(true);
  const [webhookLoading, setWebhookLoading] = useState(mode !== 'create');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  // Create mode accepts a ?flowId= prefill (e.g. from a flow's trigger panel).
  // Seeded in the initializer so the dirty-state baseline includes it.
  const [flowId, setFlowId] = useState(() =>
    mode === 'create' ? (new URLSearchParams(location.search).get('flowId') ?? '') : '',
  );
  const [authMode, setAuthMode] = useState<WebhookAuthMode>(
    apiDefaults.WebhookEndpointCreate.auth_mode,
  );
  const [secretId, setSecretId] = useState<string | null>(null);
  const [enabled, setEnabled] = useState<boolean>(apiDefaults.WebhookEndpointCreate.enabled);
  const [replayWindowSeconds, setReplayWindowSeconds] = useState<number>(
    apiDefaults.WebhookEndpointCreate.replay_window_seconds,
  );
  const [rateLimitPerMinute, setRateLimitPerMinute] = useState<number>(
    apiDefaults.WebhookEndpointCreate.rate_limit_per_minute,
  );
  const [versionMode, setVersionMode] = useState<VersionMode>(LATEST_VERSION_VALUE);
  const [flowVersion, setFlowVersion] = useState<number | null>(null);
  const [allowedSourceIps, setAllowedSourceIps] = useState<string[]>([]);

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        name,
        description,
        flowId,
        authMode,
        secretId,
        enabled,
        replayWindowSeconds,
        rateLimitPerMinute,
        versionMode,
        flowVersion,
        allowedSourceIps,
      }),
    [
      allowedSourceIps,
      authMode,
      description,
      enabled,
      flowId,
      flowVersion,
      name,
      rateLimitPerMinute,
      replayWindowSeconds,
      secretId,
      versionMode,
    ],
  );
  const isDirty = useFormDirtyState(formSnapshot, {
    isReady: mode === 'create' || !webhookLoading,
    resetKey: `${mode}:${webhookId ?? 'new'}:${location.key}`,
  });
  const detailPath = webhookId ? `/webhooks/${webhookId}` : '/webhooks';
  const cancelPath = mode === 'create' ? '/webhooks' : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${webhookId ?? 'new'}:${location.key}`,
  });

  useEffect(() => {
    setError(null);
  }, [location.key, webhookId]);

  useEffect(() => {
    async function loadAuxiliaryData() {
      try {
        const [flowData, secretData] = await Promise.all([listFlows(), listSecrets()]);
        setFlows(flowData.filter((flow) => !flow.deleted_at));
        setSecrets(secretData);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to load form data');
      } finally {
        setAuxLoading(false);
      }
    }

    loadAuxiliaryData();
  }, []);

  useEffect(() => {
    async function loadWebhook() {
      if (mode === 'create' || !webhookId) {
        setWebhookLoading(false);
        return;
      }

      try {
        const webhook = await getWebhook(webhookId);
        setName(mode === 'duplicate' ? withDuplicateSuffix(webhook.name) : webhook.name);
        setDescription(webhook.description ?? '');
        setFlowId(webhook.flow_id ?? '');
        setAuthMode(webhook.auth_mode);
        setSecretId(webhook.secret_id ?? null);
        setEnabled(webhook.enabled);
        setReplayWindowSeconds(webhook.replay_window_seconds);
        setRateLimitPerMinute(webhook.rate_limit_per_minute);
        setVersionMode(
          webhook.flow_version === null || webhook.flow_version === undefined
            ? LATEST_VERSION_VALUE
            : PINNED_VERSION_VALUE,
        );
        setFlowVersion(webhook.flow_version ?? null);
        setAllowedSourceIps(webhook.allowed_source_ips_json ?? []);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to load webhook');
      } finally {
        setWebhookLoading(false);
      }
    }

    loadWebhook();
  }, [mode, webhookId]);

  useEffect(() => {
    setLoading(auxLoading || webhookLoading);
  }, [auxLoading, webhookLoading]);

  const authModeRequiresSecret = secretRequiredForAuthMode(authMode);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();

    if (!name.trim()) {
      setError('Name is required');
      return;
    }
    if (!flowId) {
      setError('Select a flow to trigger');
      return;
    }
    if (authModeRequiresSecret && !secretId) {
      setError('Selected auth mode requires a secret');
      return;
    }
    if (
      versionMode === PINNED_VERSION_VALUE &&
      (flowVersion === null || flowVersion === undefined)
    ) {
      setError('Please enter a flow version number when using pinned mode');
      return;
    }

    setSaving(true);
    setError(null);

    const parsedAllowlist = allowedSourceIps.length > 0 ? allowedSourceIps : null;

    try {
      if (isEditing && webhookId) {
        const payload: WebhookEndpointUpdate = {
          name: name.trim(),
          description: description.trim() || null,
          flow_id: flowId,
          secret_id: secretId,
          flow_version: versionMode === LATEST_VERSION_VALUE ? null : flowVersion,
          replay_window_seconds: replayWindowSeconds,
          rate_limit_per_minute: rateLimitPerMinute,
          allowed_source_ips: parsedAllowlist,
          enabled,
        };
        await updateWebhook(webhookId, payload);
        allowNextNavigation(() => navigate(detailPath));
        return;
      }

      const payload: WebhookEndpointCreate = {
        name: name.trim(),
        description: description.trim() || null,
        flow_id: flowId,
        secret_id: secretId,
        auth_mode: authMode,
        flow_version: versionMode === LATEST_VERSION_VALUE ? null : flowVersion,
        replay_window_seconds: replayWindowSeconds,
        rate_limit_per_minute: rateLimitPerMinute,
        allowed_source_ips: parsedAllowlist,
        enabled,
      };

      const created = await createWebhook(payload);
      allowNextNavigation(() => navigate(`/webhooks/${created.id}`));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save webhook');
    } finally {
      setSaving(false);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const actionWord = mode === 'edit' ? 'Edit' : mode === 'duplicate' ? 'Duplicate' : 'New';
  const isReplayWindowEditable = authMode === 'hmac_sha256';
  const canSubmit = !!name.trim();

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={actionWord}
        titleEntity="Webhook"
        itemName={mode === 'edit' ? name : undefined}
        backTo={{ label: 'Webhooks', to: '/webhooks' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Webhook Configuration</CardTitle>
          </CardHeader>
          <CardContent className="space-y-6">
            <div className="space-x-2">
              <Label>Status:</Label>
              <BooleanSegmentedControl
                value={enabled}
                onValueChange={setEnabled}
                trueLabel="Enabled"
                falseLabel="Disabled"
                ariaLabel="Webhook status"
              />
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="space-y-2">
                <Label htmlFor="name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="name"
                  value={name}
                  onChange={(e) => setName(clampDisplayName(e.target.value))}
                  placeholder="e.g., GitOps Deploy Trigger"
                  required
                />
              </div>

              <div className="space-y-2">
                <Label htmlFor="flow-id">
                  Flow <span className="text-destructive">*</span>
                </Label>
                <Select value={flowId} onValueChange={setFlowId}>
                  <SelectTrigger id="flow-id">
                    <SelectValue placeholder="Select a flow..." />
                  </SelectTrigger>
                  <SelectContent>
                    {flows.map((flow) => {
                      const versionLabel =
                        flow.committed_version != null
                          ? `v${flow.committed_version}`
                          : 'No committed version';
                      return (
                        <SelectItem key={flow.id} value={flow.id}>
                          {flow.name} ({versionLabel})
                        </SelectItem>
                      );
                    })}
                  </SelectContent>
                </Select>
                <p className="text-xs text-muted-foreground">
                  The flow this endpoint triggers directly.
                </p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="auth-mode">Authentication Mode</Label>
                <Select
                  value={authMode}
                  onValueChange={(val) => {
                    const nextAuthMode = val as WebhookAuthMode;
                    setAuthMode(nextAuthMode);
                  }}
                  disabled={isEditing}
                >
                  <SelectTrigger id="auth-mode">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="hmac_sha256">HMAC-SHA256</SelectItem>
                    <SelectItem value="hmac_sha512">HMAC-SHA512 (NetBox)</SelectItem>
                    <SelectItem value="bearer">Bearer Token</SelectItem>
                  </SelectContent>
                </Select>
                {isEditing && (
                  <p className="text-xs text-muted-foreground">
                    Authentication mode is immutable after creation.
                  </p>
                )}
              </div>

              <div className="space-y-2">
                <Label htmlFor="flow-version-mode">Flow Version</Label>
                <Select
                  value={versionMode}
                  onValueChange={(value) => {
                    if (value === LATEST_VERSION_VALUE) {
                      setVersionMode(LATEST_VERSION_VALUE);
                      setFlowVersion(null);
                    } else {
                      setVersionMode(PINNED_VERSION_VALUE);
                    }
                  }}
                >
                  <SelectTrigger id="flow-version-mode">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={LATEST_VERSION_VALUE}>Latest committed</SelectItem>
                    <SelectItem value={PINNED_VERSION_VALUE}>Pinned committed version</SelectItem>
                  </SelectContent>
                </Select>
                <p className="text-xs text-muted-foreground">
                  Use latest committed by default, or pin one committed version number of the linked
                  flow.
                </p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="flow-version">Pinned Version Number</Label>
                <Input
                  id="flow-version"
                  type="number"
                  min={1}
                  step={1}
                  value={flowVersion ?? ''}
                  onChange={(e) => {
                    const nextValue = e.currentTarget.valueAsNumber;
                    if (!Number.isFinite(nextValue)) {
                      setFlowVersion(null);
                      return;
                    }
                    if (!Number.isInteger(nextValue)) {
                      setError('Pinned flow version must be a whole number');
                      return;
                    }
                    setError((current) =>
                      current === 'Pinned flow version must be a whole number' ? null : current,
                    );
                    setFlowVersion(Math.max(1, nextValue));
                  }}
                  disabled={versionMode === LATEST_VERSION_VALUE}
                  placeholder="e.g., 2"
                />
                <p className="text-xs text-muted-foreground">
                  Only used when pinned mode is selected. Saving fails if the linked flow does not
                  have that committed version.
                </p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="secret-id">Secret</Label>
                <Select
                  // '' (not undefined) shows the placeholder and keeps the Select controlled.
                  value={secretId ?? (authModeRequiresSecret ? '' : NONE_VALUE)}
                  onValueChange={(val) => setSecretId(val === NONE_VALUE ? null : val)}
                >
                  <SelectTrigger id="secret-id">
                    <SelectValue placeholder="Select secret" />
                  </SelectTrigger>
                  <SelectContent>
                    {!authModeRequiresSecret && <SelectItem value={NONE_VALUE}>None</SelectItem>}
                    {secrets.map((secret) => (
                      <SelectItem key={secret.id} value={secret.id}>
                        {secret.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {authMode === 'hmac_sha256' ? (
                  <p className="text-xs text-muted-foreground">Required for HMAC verification.</p>
                ) : authMode === 'hmac_sha512' ? (
                  <p className="text-xs text-muted-foreground">
                    Required: the same secret as the NetBox webhook&apos;s Secret, which NetBox uses
                    to sign each request (X-Hook-Signature).
                  </p>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    Required for bearer token verification.
                  </p>
                )}
              </div>

              <div className="space-y-2">
                <Label htmlFor="replay-window">Replay Window (seconds)</Label>
                <Input
                  id="replay-window"
                  type="number"
                  min={0}
                  max={3600}
                  value={replayWindowSeconds}
                  onChange={(e) => {
                    const nextValue = e.currentTarget.valueAsNumber;
                    setReplayWindowSeconds((current) =>
                      parseBoundedInteger(nextValue, 0, 3600, current),
                    );
                  }}
                  disabled={!isReplayWindowEditable}
                />
                <p className="text-xs text-muted-foreground">
                  {isReplayWindowEditable
                    ? 'Used for HMAC timestamp freshness validation. Set to 0 to disable replay protection.'
                    : authMode === 'hmac_sha512'
                      ? 'Not applicable: NetBox signs no timestamp. Send an X-Idempotency-Key and restrict source IPs instead.'
                      : 'Not applicable for bearer auth.'}
                </p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="rate-limit">Rate Limit (requests / minute)</Label>
                <Input
                  id="rate-limit"
                  type="number"
                  min={1}
                  max={1000}
                  value={rateLimitPerMinute}
                  onChange={(e) => {
                    const nextValue = e.currentTarget.valueAsNumber;
                    setRateLimitPerMinute((current) =>
                      parseBoundedInteger(nextValue, 1, 1000, current),
                    );
                  }}
                />
              </div>

              <div className="space-y-2 md:col-span-2">
                <Label htmlFor="description">Description</Label>
                <Textarea
                  id="description"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  rows={2}
                  placeholder="Optional description"
                />
              </div>

              <div className="space-y-2 md:col-span-2">
                <Label htmlFor="allowed-ips">Allowed Source IPs (optional)</Label>
                <ChipInput
                  id="allowed-ips"
                  values={allowedSourceIps}
                  onChange={setAllowedSourceIps}
                  validate={ipOrCidrChipValidator}
                  placeholder="e.g., 192.168.1.0/24, 10.0.0.5"
                />
                <p className="text-xs text-muted-foreground">
                  IPs or CIDR ranges — type one and press space, comma, or Enter. Leave empty to
                  allow all sources.
                </p>
              </div>
            </div>

            <div className="flex gap-2 pt-4 border-t border-border">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button type="submit" disabled={saving || !canSubmit || (isEditing && !isDirty)}>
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
