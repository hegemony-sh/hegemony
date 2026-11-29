// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * WebhookDetail - one webhook endpoint's configuration and delivery history.
 *
 * The delivery log is the reason this page exists: an endpoint that "does not
 * work" is nearly always a rejected delivery, and the reason is here rather
 * than in the server log.
 */

import { useMemo, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  CheckCircle,
  Copy,
  Loader2,
  Pencil,
  RefreshCw,
  RotateCw,
  Shield,
  Trash2,
  XCircle,
} from 'lucide-react';
import { useMutation, useQuery } from '@tanstack/react-query';
import {
  deleteWebhook,
  getFlow,
  getWebhook,
  listSecrets,
  listWebhookDeliveries,
  rotateWebhookSecret,
  validateWebhook,
} from '../api/client';
import { PageHeader } from '../layout/PageHeader';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { BadgeCell, CodeCell, MutedCell } from '@/lib/table-cells';
import { EmptyState } from '@/components/EmptyState';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import type { FlowDetail, InterfaceNode, WebhookDeliveryRead } from '@/api/contract';
import { formatDateWithOffset } from '@/lib/formatters';

const NONE_VALUE = '__none__';
const SAMPLE_UUID_A = '11111111-1111-1111-1111-111111111111';
const SAMPLE_UUID_B = '22222222-2222-2222-2222-222222222222';

interface DeviceTargetFieldHint {
  fieldId: string;
  role: string;
  label: string;
  required: boolean;
  multiple: boolean;
}

interface FormFieldHint {
  fieldId: string;
  label: string;
  type: string;
  required: boolean;
  defaultValue: unknown;
}

function mask(value?: string | null): string {
  if (!value) return '—';
  if (value.length < 10) return '••••';
  return `${value.slice(0, 6)}…${value.slice(-4)}`;
}

function sampleValueForField(field: FormFieldHint): unknown {
  if (field.defaultValue !== undefined) {
    return field.defaultValue;
  }

  const typeName = field.type.toLowerCase();
  if (typeName.includes('int') || typeName.includes('float') || typeName.includes('number')) {
    return 1;
  }
  if (typeName.includes('bool')) {
    return true;
  }
  if (typeName.includes('array') || typeName.includes('list')) {
    return [`sample_${field.fieldId}`];
  }
  if (typeName.includes('object') || typeName.includes('dict') || typeName.includes('map')) {
    return { key: `sample_${field.fieldId}` };
  }
  return `sample_${field.fieldId}`;
}

function buildFlowParamsExample(flow: FlowDetail): Record<string, unknown> {
  return Object.fromEntries(
    formFieldsFromGraph(flow).map((field) => [field.fieldId, sampleValueForField(field)]),
  );
}

/** Device selections travel in a top-level `related_targets` object keyed by
 *  target role, not in `params` — that is what the trigger endpoint reads to
 *  resolve a run's execution targets. */
function buildRelatedTargetsExample(flow: FlowDetail): Record<string, string[]> {
  return Object.fromEntries(
    deviceTargetFieldsFromGraph(flow).map((field) => [
      field.role,
      field.multiple ? [SAMPLE_UUID_A, SAMPLE_UUID_B] : [SAMPLE_UUID_A],
    ]),
  );
}

function fieldNodesFromGraph(flow: FlowDetail): InterfaceNode[] {
  const nodes = flow.definition_json?.form?.nodes ?? [];
  return nodes.filter((node): node is InterfaceNode => node.kind === 'field' && !!node.data);
}

function formFieldsFromGraph(flow: FlowDetail): FormFieldHint[] {
  return fieldNodesFromGraph(flow)
    .map((node) => {
      const data = node.data!;
      if (data.field_type === 'inventory.device') return null;
      const fieldId =
        typeof data.field_id === 'string' && data.field_id.trim() ? data.field_id.trim() : '';
      if (!fieldId) return null;
      return {
        fieldId,
        label: data.label || fieldId,
        type: data.field_type || 'core.text',
        required: Boolean(data.required),
        defaultValue: data.default_value,
      };
    })
    .filter((field): field is FormFieldHint => field !== null)
    .sort((a, b) => Number(b.required) - Number(a.required) || a.fieldId.localeCompare(b.fieldId));
}

function deviceTargetFieldsFromGraph(flow: FlowDetail): DeviceTargetFieldHint[] {
  return fieldNodesFromGraph(flow)
    .map((node) => {
      const data = node.data!;
      const config = data.config ?? {};
      if (data.field_type !== 'inventory.device') return null;
      const role = typeof config.role === 'string' && config.role.trim() ? config.role.trim() : '';
      const fieldId =
        typeof data.field_id === 'string' && data.field_id.trim() ? data.field_id.trim() : role;
      if (!fieldId) return null;
      return {
        fieldId,
        role: role || fieldId,
        label: data.label || fieldId,
        required: Boolean(data.required),
        multiple: Boolean(config.multiple),
      };
    })
    .filter((field): field is DeviceTargetFieldHint => field !== null)
    .sort((a, b) => Number(b.required) - Number(a.required) || a.fieldId.localeCompare(b.fieldId));
}

function buildPayloadExample(flow: FlowDetail | undefined): Record<string, unknown> {
  if (!flow) {
    return { event: 'deploy' };
  }

  const params = buildFlowParamsExample(flow);
  const relatedTargets = buildRelatedTargetsExample(flow);
  return Object.keys(relatedTargets).length > 0
    ? { params, related_targets: relatedTargets }
    : { params };
}

function formatDefaultValue(field: FormFieldHint): string {
  if (field.defaultValue === undefined) {
    return 'none';
  }
  try {
    return JSON.stringify(field.defaultValue);
  } catch {
    return String(field.defaultValue);
  }
}

/** Flatten flow-authored text for a `#` comment line in the generated script.
 *
 *  The script is meant to be copied into a shell. A line break in a field id,
 *  role, or type would end the comment and turn the rest into a command, so
 *  every control character collapses to a space before interpolation.
 */
function commentSafe(value: string): string {
  // eslint-disable-next-line no-control-regex
  return value.replace(/[\u0000-\u001f\u007f]+/g, ' ').trim();
}

function buildPayloadCommentLines(flow: FlowDetail | undefined): string[] {
  if (!flow) {
    return [
      '# Payload notes:',
      '# - No linked flow schema loaded; using fallback payload example.',
      '#',
    ];
  }

  const lines: string[] = ['# Payload notes:'];

  lines.push(
    `# - Linked flow ${commentSafe(flow.name ?? flow.id)}: use top-level params` +
      ` (and related_targets for device fields).`,
  );
  const fields = formFieldsFromGraph(flow);
  if (fields.length > 0) {
    for (const field of fields) {
      lines.push(
        `#   params.${commentSafe(field.fieldId)}: ${field.required ? 'required' : 'optional'}, type=${commentSafe(field.type)}, default=${commentSafe(formatDefaultValue(field))}`,
      );
    }
  }

  const targetFields = deviceTargetFieldsFromGraph(flow);
  if (targetFields.length > 0) {
    for (const field of targetFields) {
      lines.push(
        `#   related_targets.${commentSafe(field.role)}: from field ${commentSafe(field.fieldId)}, ${field.required ? 'required' : 'optional'}, ${field.multiple ? 'multi-target' : 'single-target'} UUID list`,
      );
    }
  }

  lines.push('#');
  return lines;
}

export default function WebhookDetail() {
  const { webhookId } = useParams<{ webhookId: string }>();
  const navigate = useNavigate();
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [selectedSecretId, setSelectedSecretId] = useState<string>(NONE_VALUE);

  const webhookQuery = useQuery({
    queryKey: ['webhook', webhookId],
    queryFn: () => getWebhook(webhookId!),
    enabled: !!webhookId,
  });

  const deliveriesQuery = useQuery({
    queryKey: ['webhook-deliveries', webhookId],
    queryFn: () => listWebhookDeliveries(webhookId!, 50, 0),
    enabled: !!webhookId,
  });

  const secretsQuery = useQuery({
    queryKey: ['secrets-for-webhook'],
    queryFn: () => listSecrets(),
  });

  const validateMutation = useMutation({
    mutationFn: (id: string) => validateWebhook(id),
  });

  const rotateSecretMutation = useMutation({
    mutationFn: (newSecretId: string) =>
      rotateWebhookSecret(webhookId!, {
        new_secret_id: newSecretId,
      }),
    onSuccess: async () => {
      await webhookQuery.refetch();
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteWebhook(id),
    onSuccess: () => {
      navigate('/webhooks');
    },
  });

  const webhook = webhookQuery.data;
  const linkedFlowId = webhook?.flow_id ?? null;

  const flowExampleQuery = useQuery({
    queryKey: ['webhook-detail-flow-example', webhook?.id, linkedFlowId],
    enabled: !!linkedFlowId,
    queryFn: () => getFlow(linkedFlowId!),
  });

  const copyUrl = async () => {
    if (!webhookQuery.data) return;
    const url = `${window.location.origin}/api/hooks/${webhookQuery.data.path_token}`;
    await navigator.clipboard.writeText(url);
  };

  const publicTriggerUrl = webhook
    ? `${window.location.origin}/api/hooks/${webhook.path_token}`
    : undefined;

  const triggerExampleScript = useMemo(() => {
    if (!webhook) {
      return '';
    }

    const triggerUrl = `${window.location.origin}/api/hooks/${webhook.path_token}`;
    const commentLines = buildPayloadCommentLines(flowExampleQuery.data);
    const bodyJson = JSON.stringify(buildPayloadExample(flowExampleQuery.data), null, 2);
    if (webhook.auth_mode === 'bearer') {
      return [
        ...commentLines,
        `BODY=$(cat <<'EOF'`,
        bodyJson,
        'EOF',
        ')',
        `TRIGGER_URL="${triggerUrl}"`,
        "WEBHOOK_BEARER_TOKEN='REPLACE_WITH_BEARER_TOKEN'",
        "IDEMPOTENCY_KEY='webhook-test-001'",
        '',
        'curl -i -X POST "$TRIGGER_URL" \\',
        '  -H "Authorization: Bearer ${WEBHOOK_BEARER_TOKEN}" \\',
        "  -H 'Content-Type: application/json' \\",
        '  -H "X-Idempotency-Key: ${IDEMPOTENCY_KEY}" \\',
        '  -d "${BODY}"',
      ].join('\n');
    }

    if (webhook.auth_mode === 'hmac_sha512') {
      return [
        ...commentLines,
        `BODY=$(cat <<'EOF'`,
        bodyJson,
        'EOF',
        ')',
        `TRIGGER_URL="${triggerUrl}"`,
        "HMAC_SECRET='REPLACE_WITH_HMAC_SECRET'",
        "IDEMPOTENCY_KEY='webhook-test-001'",
        '# The signature NetBox sends: hex HMAC-SHA512 of the body alone.',
        'SIG=$(printf \'%s\' "$BODY" | openssl dgst -sha512 -hmac "$HMAC_SECRET" -binary | xxd -p -c 256)',
        '',
        'curl -i -X POST "$TRIGGER_URL" \\',
        '  -H "X-Hook-Signature: ${SIG}" \\',
        "  -H 'Content-Type: application/json' \\",
        '  -H "X-Idempotency-Key: ${IDEMPOTENCY_KEY}" \\',
        '  -d "${BODY}"',
      ].join('\n');
    }

    return [
      ...commentLines,
      `BODY=$(cat <<'EOF'`,
      bodyJson,
      'EOF',
      ')',
      `TRIGGER_URL="${triggerUrl}"`,
      'TS=$(date +%s)',
      "HMAC_SECRET='REPLACE_WITH_HMAC_SECRET'",
      "IDEMPOTENCY_KEY='webhook-test-001'",
      'SIG=$(printf \'%s.%s\' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$HMAC_SECRET" -binary | xxd -p -c 256)',
      '',
      'curl -i -X POST "$TRIGGER_URL" \\',
      '  -H "X-Hegemony-Timestamp: ${TS}" \\',
      '  -H "X-Hegemony-Signature: ${SIG}" \\',
      "  -H 'Content-Type: application/json' \\",
      '  -H "X-Idempotency-Key: ${IDEMPOTENCY_KEY}" \\',
      '  -d "${BODY}"',
    ].join('\n');
  }, [flowExampleQuery.data, webhook]);

  const copyTriggerExampleScript = async () => {
    if (!triggerExampleScript) return;
    await navigator.clipboard.writeText(triggerExampleScript);
  };

  const handleDelete = async () => {
    if (!webhookId) return;
    await deleteMutation.mutateAsync(webhookId);
  };

  const handleRotateSecret = async () => {
    if (selectedSecretId === NONE_VALUE) return;
    await rotateSecretMutation.mutateAsync(selectedSecretId);
    setSelectedSecretId(NONE_VALUE);
  };
  const configuredSecret = (secretsQuery.data ?? []).find(
    (secret) => secret.id === webhook?.secret_id,
  );

  const deliveryColumns: Column<WebhookDeliveryRead>[] = useMemo(
    () => [
      {
        header: 'Signature',
        accessor: (delivery) => (
          <BadgeCell variant={delivery.signature_valid ? 'success' : 'destructive'}>
            {delivery.signature_valid ? 'valid' : 'invalid'}
          </BadgeCell>
        ),
        sortValue: (delivery) => (delivery.signature_valid ? 'valid' : 'invalid'),
        filterValue: (delivery) => (delivery.signature_valid ? 'valid' : 'invalid'),
      },
      {
        header: 'HTTP',
        accessor: (delivery) => delivery.response_status,
        sortValue: (delivery) => delivery.response_status,
        filterValue: (delivery) => String(delivery.response_status),
      },
      {
        header: 'Source IP',
        accessor: (delivery) => <CodeCell>{mask(delivery.source_ip)}</CodeCell>,
        sortValue: (delivery) => delivery.source_ip ?? '',
        filterValue: (delivery) => delivery.source_ip ?? '',
      },
      {
        header: 'Run ID',
        accessor: (delivery) => {
          const runIds = delivery?.run_ids ?? [];
          return runIds.length > 0 ? (
            <div className="space-y-1">
              {runIds.map((runId) => (
                <Link
                  key={runId}
                  to={`/runs/${runId}`}
                  className="block text-xs text-primary hover:underline"
                  onClick={(e) => e.stopPropagation()}
                >
                  {runId}
                </Link>
              ))}
            </div>
          ) : (
            <CodeCell>—</CodeCell>
          );
        },
        sortValue: (delivery) => (delivery?.run_ids ?? []).join(','),
        filterValue: (delivery) => (delivery?.run_ids ?? []).join(','),
      },
      {
        header: 'Duration (ms)',
        accessor: (delivery) => delivery.processing_duration_ms ?? '—',
        sortValue: (delivery) => delivery.processing_duration_ms ?? 0,
        filterValue: (delivery) => String(delivery.processing_duration_ms ?? ''),
      },
      {
        header: 'Created',
        accessor: (delivery) => formatDateWithOffset(delivery.created_at),
        sortValue: (delivery) => delivery.created_at,
        filterValue: (delivery) => delivery.created_at,
      },
    ],
    [],
  );

  if (webhookQuery.isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (webhookQuery.error || !webhook) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {webhookQuery.error instanceof Error ? webhookQuery.error.message : 'Webhook not found'}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Webhook"
        itemName={webhook.name}
        backTo={{ label: 'Webhooks', to: '/webhooks' }}
      >
        <div className="flex items-center gap-2">
          {!webhook.shared && (
            <PermissionButton
              variant="outline"
              requires={{ method: 'PATCH', path: '/webhooks/{webhook_id}' }}
              onClick={() => navigate(`/webhooks/${webhookId}/edit`)}
              className="gap-2"
            >
              <Pencil className="h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          <PermissionButton
            variant="outline"
            requires={{ method: 'POST', path: '/webhooks' }}
            onClick={() => navigate(`/webhooks/${webhookId}/duplicate`)}
            className="gap-2"
          >
            <Copy className="h-4 w-4" />
            Duplicate
          </PermissionButton>
          {!webhook.shared && (
            <PermissionButton
              variant="outline"
              requires={{ method: 'POST', path: '/webhooks/{webhook_id}/test' }}
              onClick={() => validateMutation.mutate(webhook.id)}
              disabled={validateMutation.isPending}
              className="gap-2"
            >
              {validateMutation.isPending ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Shield className="h-4 w-4" />
              )}
              Validate
            </PermissionButton>
          )}
          {!webhook.shared && (
            <PermissionButton
              variant="outline"
              requires={{ method: 'DELETE', path: '/webhooks/{webhook_id}' }}
              onClick={() => setShowDeleteDialog(true)}
              className="gap-2 text-destructive hover:text-destructive"
            >
              <Trash2 className="h-4 w-4" />
              Delete
            </PermissionButton>
          )}
        </div>
      </PageHeader>

      <div className="grid gap-6 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Endpoint Info</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Status</p>
              <BadgeCell variant={webhook.enabled ? 'success' : 'muted'}>
                {webhook.enabled ? 'Enabled' : 'Disabled'}
              </BadgeCell>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Auth Mode</p>
              <p className="font-medium">{webhook.auth_mode}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Configured Secret</p>
              {webhook.secret_id ? (
                <Link
                  to={`/secrets/${webhook.secret_id}`}
                  className="text-sm text-primary hover:underline"
                >
                  {configuredSecret?.name ?? webhook.secret_id}
                </Link>
              ) : (
                <CodeCell>—</CodeCell>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Flow</p>
              {webhook.flow_id ? (
                <Link
                  to={`/flows/${webhook.flow_id}`}
                  className="text-sm text-primary hover:underline"
                >
                  {webhook.flow_name ?? webhook.flow_id}
                </Link>
              ) : (
                <CodeCell>—</CodeCell>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Replay Window</p>
              {webhook.auth_mode === 'hmac_sha256' ? (
                webhook.replay_window_seconds === 0 ? (
                  <p className="text-muted-foreground">Disabled (set to 0)</p>
                ) : (
                  <p>{webhook.replay_window_seconds} seconds</p>
                )
              ) : webhook.auth_mode === 'hmac_sha512' ? (
                <p className="text-muted-foreground">Not applicable: NetBox signs no timestamp</p>
              ) : (
                <p className="text-muted-foreground">Not applicable for bearer auth</p>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Rate Limit</p>
              <p>{webhook.rate_limit_per_minute} req/min</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Flow Version Policy</p>
              <p>
                {webhook.flow_version === null || webhook.flow_version === undefined
                  ? 'Latest committed version'
                  : `Pinned committed version ${webhook.flow_version}`}
              </p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p>{formatDateWithOffset(webhook.created_at)}</p>
            </div>
            {webhook.last_triggered_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Triggered</p>
                <p>{formatDateWithOffset(webhook.last_triggered_at)}</p>
              </div>
            )}
            {webhook.description && (
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <MutedCell>{webhook.description}</MutedCell>
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Trigger URL & Validation</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Public Trigger URL</p>
              <div className="flex items-center gap-2 mt-1">
                <CodeCell>{publicTriggerUrl}</CodeCell>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={copyUrl}
                  aria-label="Copy webhook trigger URL"
                >
                  <Copy className="h-4 w-4" />
                </Button>
              </div>
              <p className="mt-2 text-xs text-muted-foreground">
                Callers always use the plain trigger URL. Flow version selection is controlled by
                this webhook&apos;s configuration, not by inbound query parameters.
              </p>
            </div>

            <div className="space-y-2 border-t border-border pt-4">
              <div className="flex items-center justify-between gap-2">
                <p className="text-sm font-medium">Trigger Example (bash)</p>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={copyTriggerExampleScript}
                  aria-label="Copy webhook trigger script"
                >
                  <Copy className="h-4 w-4" />
                </Button>
              </div>
              <pre className="overflow-x-auto rounded-md border border-border bg-muted p-3 text-xs text-foreground">
                {triggerExampleScript}
              </pre>
              <p className="text-xs text-muted-foreground">
                Generated from linked flow inputs and device target fields. Replace token/secret
                values and sample payload values before running. Optional fields are included as
                examples and can be removed when not needed.
              </p>
              {flowExampleQuery.isFetching && (
                <p className="text-xs text-muted-foreground">Refreshing flow input hints…</p>
              )}
              {flowExampleQuery.error && (
                <p className="text-xs text-destructive">
                  Could not load the flow definition for payload hints; showing fallback example.
                </p>
              )}
            </div>

            {(webhook.auth_mode === 'hmac_sha256' || webhook.auth_mode === 'hmac_sha512') && (
              <div className="space-y-2 border-t border-border pt-4">
                <p className="text-sm font-medium">Rotate Secret</p>
                <Select value={selectedSecretId} onValueChange={setSelectedSecretId}>
                  <SelectTrigger>
                    <SelectValue placeholder="Select new secret" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={NONE_VALUE}>Select new secret</SelectItem>
                    {(secretsQuery.data ?? []).map((secret) => (
                      <SelectItem key={secret.id} value={secret.id}>
                        {secret.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {!webhook.shared && (
                  <PermissionButton
                    variant="outline"
                    requires={{ method: 'POST', path: '/webhooks/{webhook_id}/rotate-secret' }}
                    onClick={handleRotateSecret}
                    disabled={selectedSecretId === NONE_VALUE || rotateSecretMutation.isPending}
                    className="gap-2"
                  >
                    {rotateSecretMutation.isPending ? (
                      <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                      <RotateCw className="h-4 w-4" />
                    )}
                    Rotate Secret
                  </PermissionButton>
                )}
              </div>
            )}

            {validateMutation.data && (
              <div className="space-y-2 border-t border-border pt-4">
                <p className="text-sm font-medium">Validation Result</p>
                <div className="flex items-center gap-2">
                  {validateMutation.data.valid ? (
                    <>
                      <CheckCircle className="h-4 w-4 text-green-500" />
                      <span className="text-sm text-green-600">Configuration is valid</span>
                    </>
                  ) : (
                    <>
                      <XCircle className="h-4 w-4 text-destructive" />
                      <span className="text-sm text-destructive">Validation failed</span>
                    </>
                  )}
                </div>
                {validateMutation.data.errors.length > 0 && (
                  <ul className="list-disc list-inside text-sm text-destructive">
                    {validateMutation.data.errors.map((entry, index) => (
                      <li key={`${entry}-${index}`}>{entry}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center justify-between">
            <span>Recent Deliveries</span>
            <Button
              variant="outline"
              size="sm"
              onClick={() => deliveriesQuery.refetch()}
              className="gap-2"
            >
              <RefreshCw className="h-4 w-4" />
              Refresh
            </Button>
          </CardTitle>
        </CardHeader>
        <CardContent>
          {deliveriesQuery.isLoading ? (
            <div className="py-8 text-center text-muted-foreground">Loading deliveries...</div>
          ) : deliveriesQuery.error ? (
            <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
              {deliveriesQuery.error instanceof Error
                ? deliveriesQuery.error.message
                : 'Failed to load deliveries'}
            </div>
          ) : (deliveriesQuery.data ?? []).length === 0 ? (
            <EmptyState
              title="No deliveries yet."
              description="Deliveries will appear here once the webhook is triggered."
            />
          ) : (
            <DataTable
              columns={deliveryColumns}
              data={deliveriesQuery.data ?? []}
              keyAccessor="id"
            />
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={setShowDeleteDialog}
        title="Delete Webhook"
        description={`Are you sure you want to delete "${webhook.name}"? This action can be undone from the deleted items view.`}
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
