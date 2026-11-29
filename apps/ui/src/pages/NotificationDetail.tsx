// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * NotificationDetail Page - Shows detailed view of a notification destination
 */
import { useState } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import {
  ArrowLeft,
  Trash2,
  Copy,
  Bell,
  Send,
  CheckCircle,
  XCircle,
  Loader2,
  Pencil,
} from 'lucide-react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  getNotificationDestination,
  deleteNotificationDestination,
  testNotificationDestination,
} from '../api/client';
import { StatusBadge } from '../components/StatusBadge';
import { SecretField } from '../components/SecretInput';
import { PageHeader } from '../layout/PageHeader';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { formatDateWithOffset } from '@/lib/formatters';

export default function NotificationDetail() {
  const { notificationId } = useParams<{ notificationId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const {
    data: destination,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['notification', notificationId],
    queryFn: () => getNotificationDestination(notificationId!),
    enabled: !!notificationId,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteNotificationDestination,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['notifications'] });
      navigate('/notifications');
    },
  });

  const testMutation = useMutation({
    mutationFn: testNotificationDestination,
  });

  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<{ ok: boolean; error?: string } | null>(null);

  const handleDelete = async () => {
    if (!notificationId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(notificationId);
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : 'Failed to delete notification destination',
      );
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  const handleTest = async () => {
    if (!notificationId) return;
    setTestResult(null);
    try {
      const result = await testMutation.mutateAsync(notificationId);
      setTestResult({ ok: result.ok, error: result.error ?? undefined });
    } catch (err) {
      setTestResult({
        ok: false,
        error: err instanceof Error ? err.message : 'Test notification failed',
      });
    }
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !destination) {
    return (
      <div className="space-y-4">
        <Link to="/notifications" className="inline-flex items-center gap-1 text-sm text-accent">
          <ArrowLeft className="h-3 w-3" />
          Back to Notifications
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Notification destination not found'}
        </div>
      </div>
    );
  }

  const config = destination.config_json || {};
  const signing =
    config.signing && typeof config.signing === 'object' && !Array.isArray(config.signing)
      ? (config.signing as Record<string, unknown>)
      : null;

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Notification Destination"
        itemName={destination.name}
        backTo={{ label: 'Notifications', to: '/notifications' }}
      >
        <div className="flex items-center gap-2">
          {!destination.shared && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/notifications/destinations/{destination_id}' }}
              variant="outline"
              onClick={() => navigate(`/notifications/${notificationId}/edit`)}
              className="gap-2"
            >
              <Pencil className="h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          {!destination.shared && (
            <PermissionButton
              requires={{
                method: 'POST',
                path: '/notifications/destinations/{destination_id}/test',
              }}
              variant="outline"
              onClick={handleTest}
              disabled={testMutation.isPending}
              className="gap-2"
            >
              {testMutation.isPending ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : testResult?.ok ? (
                <CheckCircle className="h-4 w-4 text-green-500" />
              ) : testResult && !testResult.ok ? (
                <XCircle className="h-4 w-4 text-red-500" />
              ) : (
                <Send className="h-4 w-4" />
              )}
              Test
            </PermissionButton>
          )}
          <PermissionButton
            requires={{ method: 'POST', path: '/notifications/destinations' }}
            variant="outline"
            onClick={() => navigate(`/notifications/${notificationId}/duplicate`)}
            className="gap-2"
          >
            <Copy className="h-4 w-4" />
            Duplicate
          </PermissionButton>
          {!destination.shared && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/notifications/destinations/{destination_id}' }}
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

      {testResult && (
        <div
          className={`rounded-md border px-4 py-3 text-sm ${
            testResult.ok
              ? 'border-green-500/30 bg-green-500/10 text-green-600 dark:text-green-400'
              : 'border-destructive/30 bg-destructive/10 text-destructive'
          }`}
        >
          <span className="inline-flex items-center gap-1">
            {testResult.ok ? (
              <>
                <CheckCircle className="h-4 w-4" />
                Test notification sent successfully
              </>
            ) : (
              <>
                <XCircle className="h-4 w-4" />
                {testResult.error ?? 'Test notification failed'}
              </>
            )}
          </span>
        </div>
      )}

      <div className="grid gap-6 md:grid-cols-2">
        {/* Basic Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Bell className="h-5 w-5" />
              Destination Info
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Name</p>
              <p className="font-medium">{destination.name}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Type</p>
              <p className="font-medium capitalize">{destination.type}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Status</p>
              <StatusBadge status={destination.enabled ? 'active' : 'inactive'}>
                {destination.enabled ? 'Enabled' : 'Disabled'}
              </StatusBadge>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(destination.created_at)}</p>
            </div>
            {destination.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Updated</p>
                <p className="font-medium">{formatDateWithOffset(destination.updated_at)}</p>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Configuration */}
        <Card>
          <CardHeader>
            <CardTitle>Configuration</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            {destination.type === 'email' && (
              <>
                {config.to && (
                  <div>
                    <p className="text-xs text-muted-foreground">To</p>
                    <p className="font-mono text-sm">{String(config.to)}</p>
                  </div>
                )}
                {config.cc && (
                  <div>
                    <p className="text-xs text-muted-foreground">CC</p>
                    <p className="font-mono text-sm">{String(config.cc)}</p>
                  </div>
                )}
                <div>
                  <p className="text-xs text-muted-foreground">From Address</p>
                  <p className="font-mono text-sm">
                    {config.from ? (
                      String(config.from)
                    ) : (
                      <span className="text-destructive">Not set (required to send)</span>
                    )}
                  </p>
                </div>
                <SecretField label="SMTP Host" value={config.smtp_host_ref as string | undefined} />
                <SecretField
                  label="SMTP Port"
                  value={config.smtp_port_ref as string | undefined}
                  defaultValue="587"
                />
                <SecretField
                  label="SMTP Username"
                  value={config.smtp_username_ref as string | undefined}
                />
                <SecretField
                  label="SMTP Password"
                  value={config.smtp_password_ref as string | undefined}
                />
                <SecretField
                  label="Use TLS"
                  value={config.smtp_use_tls_ref as string | undefined}
                  defaultValue="false"
                />
                <SecretField
                  label="Use STARTTLS"
                  value={config.smtp_use_starttls_ref as string | undefined}
                  defaultValue="true"
                />
              </>
            )}
            {destination.type === 'shoutrrr' && (
              <>
                {config.url_secret && (
                  <div>
                    <p className="text-xs text-muted-foreground">Shoutrrr URL</p>
                    <p className="font-mono text-sm">{String(config.url_secret)}</p>
                  </div>
                )}
                {config.title && (
                  <div>
                    <p className="text-xs text-muted-foreground">Title</p>
                    <p className="font-mono text-sm">{String(config.title)}</p>
                  </div>
                )}
              </>
            )}
            {destination.type === 'outgoing_webhook' && (
              <>
                <div>
                  <p className="text-xs text-muted-foreground">Endpoint URL</p>
                  <p className="font-mono text-sm">{String(config.url || '')}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Method</p>
                  <p className="font-mono text-sm">{String(config.method || 'POST')}</p>
                </div>
                {config.headers && (
                  <div>
                    <p className="text-xs text-muted-foreground">Headers</p>
                    <p className="font-mono text-sm whitespace-pre-wrap">
                      {JSON.stringify(config.headers, null, 2)}
                    </p>
                  </div>
                )}
                {config.payload_template && (
                  <div>
                    <p className="text-xs text-muted-foreground">Payload Template</p>
                    <p className="font-mono text-sm whitespace-pre-wrap">
                      {String(config.payload_template)}
                    </p>
                  </div>
                )}
                <div className="grid grid-cols-3 gap-4">
                  <div>
                    <p className="text-xs text-muted-foreground">Timeout</p>
                    <p className="font-mono text-sm">{String(config.timeout_seconds ?? 30)}s</p>
                  </div>
                  <div>
                    <p className="text-xs text-muted-foreground">Retries</p>
                    <p className="font-mono text-sm">{String(config.retry_count ?? 3)}</p>
                  </div>
                  <div>
                    <p className="text-xs text-muted-foreground">Backoff</p>
                    <p className="font-mono text-sm">
                      {String(config.retry_backoff_seconds ?? 2)}s
                    </p>
                  </div>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Auth Type</p>
                  <p className="font-mono text-sm">{String(config.auth_type || 'none')}</p>
                </div>
                {config.auth_type === 'basic' && (
                  <div>
                    <p className="text-xs text-muted-foreground">Auth Username</p>
                    <p className="font-mono text-sm">{String(config.auth_username || '—')}</p>
                  </div>
                )}
                {config.auth_type === 'custom_header' && (
                  <div>
                    <p className="text-xs text-muted-foreground">Auth Header Name</p>
                    <p className="font-mono text-sm">{String(config.auth_header_name || '—')}</p>
                  </div>
                )}
                <SecretField
                  label="Auth Token Reference"
                  value={config.auth_token_ref as string | undefined}
                />
                <SecretField
                  label="Auth Password Reference"
                  value={config.auth_password_ref as string | undefined}
                />
                <SecretField
                  label="Auth Header Value Reference"
                  value={config.auth_header_value_ref as string | undefined}
                />
                {signing && (
                  <>
                    <div className="border-t border-border pt-3">
                      <p className="text-xs font-medium text-foreground mb-2">Signing Policy</p>
                    </div>
                    <div className="grid grid-cols-2 gap-4">
                      <div>
                        <p className="text-xs text-muted-foreground">Algorithm</p>
                        <p className="font-mono text-sm">{String(signing.algorithm || '—')}</p>
                      </div>
                      <div>
                        <p className="text-xs text-muted-foreground">Signature Header</p>
                        <p className="font-mono text-sm">
                          {String(signing.signature_header || '—')}
                        </p>
                      </div>
                      {Boolean(signing.timestamp_header) && (
                        <div>
                          <p className="text-xs text-muted-foreground">Timestamp Header</p>
                          <p className="font-mono text-sm">{String(signing.timestamp_header)}</p>
                        </div>
                      )}
                      <div>
                        <p className="text-xs text-muted-foreground">Signed Content</p>
                        <p className="font-mono text-sm">
                          {String(signing.signed_content || 'body')}
                        </p>
                      </div>
                      {Boolean(signing.prefix) && (
                        <div>
                          <p className="text-xs text-muted-foreground">Prefix</p>
                          <p className="font-mono text-sm">{String(signing.prefix)}</p>
                        </div>
                      )}
                    </div>
                    <SecretField
                      label="Signing Secret Reference"
                      value={signing.secret_ref as string | undefined}
                    />
                  </>
                )}
                <div>
                  <p className="text-xs text-muted-foreground">TLS Verification</p>
                  <p className="font-mono text-sm">
                    {config.verify_tls === false ? 'Disabled' : 'Enabled'}
                  </p>
                </div>
                {config.custom_ca_bundle && (
                  <div>
                    <p className="text-xs text-muted-foreground">Custom CA Bundle</p>
                    <p className="font-mono text-sm text-muted-foreground">Configured</p>
                  </div>
                )}
              </>
            )}
            {Object.keys(config).length === 0 && (
              <p className="text-muted-foreground text-sm">No configuration</p>
            )}
          </CardContent>
        </Card>
      </div>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title="Delete Notification Destination"
        description={`Are you sure you want to delete "${destination.name}"? This action can be undone from the deleted items view.`}
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
