// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RegistryCredentialDetail - one registry login, its test, and delete.
 *
 * The test is a mutation rather than a query: it logs in to the registry, so
 * it runs when asked and its result is reported, never refetched in the
 * background.
 */

import { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Pencil, PlugZap, Trash2 } from 'lucide-react';

import {
  deleteRegistryCredential,
  getRegistryCredential,
  testRegistryCredential,
} from '@/api/client';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { PermissionButton } from '@/components/PermissionButton';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';

const LIST_PATH = '/settings/registry-credentials';

type ActionMessage = {
  tone: 'success' | 'error';
  text: string;
};

export default function RegistryCredentialDetail() {
  const { credentialId } = useParams<{ credentialId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<ActionMessage | null>(null);
  const [testing, setTesting] = useState(false);

  const {
    data: credential,
    isLoading,
    error,
    refetch,
  } = useQuery({
    queryKey: ['registry-credential', credentialId],
    queryFn: () => getRegistryCredential(credentialId!),
    enabled: !!credentialId,
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteRegistryCredential(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['registry-credentials'] });
      navigate(LIST_PATH);
    },
  });

  const handleDelete = async () => {
    if (!credentialId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(credentialId);
    } catch (deleteError) {
      const message =
        deleteError instanceof Error ? deleteError.message : 'Failed to delete registry credential';
      setActionError(message);
      throw deleteError instanceof Error ? deleteError : new Error(message);
    }
  };

  const handleTest = async () => {
    if (!credentialId) return;
    setTesting(true);
    try {
      setActionError(null);
      const result = await testRegistryCredential(credentialId);
      setActionMessage({
        tone: result.ok ? 'success' : 'error',
        text: result.ok
          ? result.message && result.message !== 'ok'
            ? result.message
            : `Login to ${result.host} succeeded.`
          : result.message || 'Login test failed.',
      });
      await refetch();
    } catch (testError) {
      setActionMessage(null);
      setActionError(testError instanceof Error ? testError.message : 'Failed to test the login');
    } finally {
      setTesting(false);
    }
  };

  if (isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !credential) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {error instanceof Error ? error.message : 'Registry credential not found'}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Registry Credential"
        itemName={credential.host}
        backTo={{ label: 'Registry Credentials', to: LIST_PATH }}
      >
        {!credential.shared && (
          <div className="flex items-center gap-2">
            <PermissionButton
              requires={{ method: 'PATCH', path: '/registry-credentials/{credential_id}' }}
              variant="outline"
              onClick={() => navigate(`${LIST_PATH}/${credential.id}/edit`)}
            >
              <Pencil className="mr-2 h-4 w-4" />
              Edit
            </PermissionButton>
            <PermissionButton
              requires={{ method: 'POST', path: '/registry-credentials/{credential_id}/test' }}
              variant="outline"
              onClick={handleTest}
              disabled={testing}
            >
              <PlugZap className="mr-2 h-4 w-4" />
              {testing ? 'Testing…' : 'Test login'}
            </PermissionButton>
            <PermissionButton
              requires={{ method: 'DELETE', path: '/registry-credentials/{credential_id}' }}
              variant="outline"
              className="text-destructive hover:text-destructive"
              onClick={() => setShowDeleteDialog(true)}
            >
              <Trash2 className="mr-2 h-4 w-4" />
              Delete
            </PermissionButton>
          </div>
        )}
      </PageHeader>

      {actionError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {actionError}
        </div>
      )}

      {actionMessage && (
        <div
          className={
            actionMessage.tone === 'success'
              ? 'rounded-md border border-primary/20 bg-primary/10 px-4 py-3 text-sm text-foreground'
              : 'rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive'
          }
        >
          {actionMessage.text}
        </div>
      )}

      <div className="grid gap-6 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Login Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Registry host</p>
              <p className="break-all font-mono text-sm">{credential.host}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Username</p>
              <p className="font-medium">{credential.username}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Password reference</p>
              {credential.password_ref ? (
                <p className="break-all font-mono text-sm">{credential.password_ref}</p>
              ) : (
                <p className="text-sm text-muted-foreground">
                  {credential.password_ref_set
                    ? 'Set (hidden for shared-organization credentials)'
                    : 'Not set'}
                </p>
              )}
            </div>
            {credential.description && (
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <p>{credential.description}</p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Last tested OK</p>
              <p className="font-medium">{formatDateWithOffset(credential.last_connected_at)}</p>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>How It Is Used</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4 text-sm text-muted-foreground">
            {credential.shared ? (
              <p>
                This login belongs to the shared organization and is shown here read-only. Steps in
                this organization do not use it: a container step pulls only with this
                organization&apos;s own credentials. Switch to the shared organization to edit or
                test it.
              </p>
            ) : (
              <>
                <p>
                  Container steps in this organization pull images from{' '}
                  <span className="font-mono text-foreground">{credential.host}</span> with this
                  login. Nothing is configured in the flow; the worker resolves the password
                  reference when the step starts and removes it when the step ends.
                </p>
                <p>
                  The test logs in to the registry from the API. It is refused for registries on
                  private networks, which steps can still use.
                </p>
              </>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium text-foreground">
                {formatDateWithOffset(credential.created_at)}
              </p>
            </div>
            {credential.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Updated</p>
                <p className="font-medium text-foreground">
                  {formatDateWithOffset(credential.updated_at)}
                </p>
              </div>
            )}
          </CardContent>
        </Card>

        <ResourceAuditHistory
          resourceType="registry_credential"
          resourceId={credential.id}
          className="md:col-span-2"
        />
      </div>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={setShowDeleteDialog}
        title="Delete Registry Credential"
        description={`Delete the login for "${credential.host}"? Steps pulling from this host will run without a login.`}
        confirmLabel="Delete"
        variant="destructive"
        loading={deleteMutation.isPending}
        onConfirm={handleDelete}
      />
    </div>
  );
}
