// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SecretDetail Page - Shows detailed view of a backend-stored secret
 */
import { useState } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import { ArrowLeft, Trash2, KeyRound, Clock, Pencil, Code, Copy, Check } from 'lucide-react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { getSecret, deleteSecret } from '../api/client';
import { PageHeader } from '../layout/PageHeader';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { formatDateWithOffset } from '@/lib/formatters';
import type { SecretRead } from '../api/contract';

/**
 * Generates a copyable secret reference for use in flow configurations.
 */
function CopyableRef({ reference }: { reference: string }) {
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);

  const handleCopy = async () => {
    if (!window.isSecureContext || !navigator.clipboard?.writeText) {
      setCopied(false);
      setCopyError('Copy unavailable in this context. Use HTTPS/localhost and copy manually.');
      return;
    }

    try {
      await navigator.clipboard.writeText(reference);
      setCopyError(null);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (error) {
      setCopied(false);
      const message = error instanceof Error ? error.message : 'Unknown clipboard error';
      setCopyError(`Copy failed: ${message}. Please copy manually.`);
    }
  };

  return (
    <div className="space-y-1">
      <div className="flex items-center gap-2">
        <code className="flex-1 font-mono text-sm bg-muted px-3 py-2 rounded border break-all">
          {reference}
        </code>
        <Button variant="ghost" size="icon" onClick={handleCopy} title="Copy to clipboard">
          {copied ? <Check className="h-4 w-4 text-primary" /> : <Copy className="h-4 w-4" />}
        </Button>
      </div>
      {copyError && <p className="text-xs text-destructive">{copyError}</p>}
    </div>
  );
}

/**
 * Usage guide card showing how to reference this secret in flows.
 */
function UsageGuideCard({ secret }: { secret: SecretRead }) {
  // Show references for all keys stored in this secret
  const keys = secret.keys || [];
  const scheme = secret.backend_scheme;

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Code className="h-5 w-5" />
          Usage in Flows
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <div>
          <p className="text-sm text-muted-foreground mb-2">
            Reference these keys in your flow step parameters or handler config:
          </p>
          {scheme && keys.length > 0 ? (
            <div className="space-y-2">
              {keys.map((key) => (
                <div key={key}>
                  <p className="text-xs text-muted-foreground mb-1">{key}:</p>
                  <CopyableRef reference={`{{ secret('${scheme}://${secret.folder}/${key}') }}`} />
                </div>
              ))}
            </div>
          ) : !scheme ? (
            <p className="text-sm text-muted-foreground italic">
              Backend scheme is unavailable for this secret, so no reference preview can be
              generated.
            </p>
          ) : (
            <p className="text-sm text-muted-foreground italic">
              No keys found. The secret may be empty or unavailable.
            </p>
          )}
        </div>
        <div className="text-xs text-muted-foreground space-y-1">
          <p>
            <strong>Format:</strong>{' '}
            <code className="bg-muted px-1 rounded">{`{{ secret('scheme://path/key') }}`}</code>
          </p>
          <p>
            Secrets are resolved just-in-time by the worker. Values are never logged or stored in
            the database.
          </p>
        </div>
      </CardContent>
    </Card>
  );
}

export default function SecretDetail() {
  const { secretId } = useParams<{ secretId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const {
    data: secret,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['secret', secretId],
    queryFn: () => getSecret(secretId!),
    enabled: !!secretId,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteSecret,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['secrets'] });
      navigate('/secrets');
    },
  });

  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const handleDelete = async () => {
    if (!secretId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(secretId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete secret');
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !secret) {
    return (
      <div className="space-y-4">
        <Link to="/secrets" className="inline-flex items-center gap-1 text-sm text-accent">
          <ArrowLeft className="h-3 w-3" />
          Back to Secrets
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Secret not found'}
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Secret"
        itemName={secret.name}
        backTo={{ label: 'Secrets', to: '/secrets' }}
      >
        <div className="flex items-center gap-2">
          {!secret.shared && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/secrets/{secret_id}' }}
              variant="outline"
              onClick={() => navigate(`/secrets/${secretId}/edit`)}
              className="gap-2"
            >
              <Pencil className="h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          {!secret.shared && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/secrets/{secret_id}' }}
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

      <div className="grid gap-6 md:grid-cols-2">
        {/* Basic Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <KeyRound className="h-5 w-5" />
              Secret Info
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Name</p>
              <p className="font-medium">{secret.name}</p>
            </div>
            {secret.description && (
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <p className="text-sm">{secret.description}</p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Reference Prefix</p>
              <p className="font-mono text-sm bg-muted px-2 py-1 rounded inline-block">
                {secret.backend_scheme || '—'}
              </p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Path</p>
              <p className="font-mono text-sm bg-muted px-2 py-1 rounded inline-block">
                {secret.folder}
              </p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Keys</p>
              {secret.keys && secret.keys.length > 0 ? (
                <div className="flex flex-wrap gap-1 mt-1">
                  {secret.keys.map((key) => (
                    <span
                      key={key}
                      className="font-mono text-sm bg-muted px-2 py-0.5 rounded border"
                    >
                      {key}
                    </span>
                  ))}
                </div>
              ) : (
                <p className="text-sm text-muted-foreground italic">No keys found</p>
              )}
            </div>
          </CardContent>
        </Card>

        {/* Audit Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Clock className="h-5 w-5" />
              Audit Information
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(secret.created_at)}</p>
            </div>
            {secret.created_by && (
              <div>
                <p className="text-xs text-muted-foreground">Created By</p>
                <p>{secret.created_by}</p>
              </div>
            )}
            {secret.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Updated</p>
                <p className="font-medium">{formatDateWithOffset(secret.updated_at)}</p>
              </div>
            )}
            {secret.updated_by && (
              <div>
                <p className="text-xs text-muted-foreground">Updated By</p>
                <p>{secret.updated_by}</p>
              </div>
            )}
            {secret.last_rotated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Rotated</p>
                <p className="font-medium">{formatDateWithOffset(secret.last_rotated_at)}</p>
              </div>
            )}
          </CardContent>
        </Card>

        <ResourceAuditHistory
          resourceType="secret"
          resourceId={secret.id}
          className="md:col-span-2"
        />
      </div>

      {/* Usage Guide */}
      <UsageGuideCard secret={secret} />

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title={secret.claimed ? 'Remove Claimed Secret' : 'Permanently Delete Secret'}
        description={
          secret.claimed
            ? `Remove "${secret.name}" from Hegemony? The data in the backend stays untouched and reappears under discovered secrets; only Hegemony's registration is removed.`
            : `Are you sure you want to delete "${secret.name}"? This will permanently delete the secret data from its backend and cannot be undone. Flows referencing this secret will fail until a replacement is created.`
        }
        confirmLabel={secret.claimed ? 'Remove' : 'Delete Permanently'}
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
