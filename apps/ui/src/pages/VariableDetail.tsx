// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * VariableDetail - one global variable's value and delete action.
 *
 * The value is shown and copyable: global variables are configuration, not
 * secrets. Anything that must not be readable belongs in a secret backend.
 */

import { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Check, Clock, Copy, Pencil, Trash2, Variable as VariableIcon } from 'lucide-react';

import { deleteVariable, getVariable } from '@/api/client';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { formatDateWithOffset } from '@/lib/formatters';
import { PageHeader } from '@/layout/PageHeader';

function formatValue(value: unknown): string {
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function CopyableRef({ variableName }: { variableName: string }) {
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const reference = `{{ vars.${variableName} }}`;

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
        <code className="flex-1 break-all rounded border bg-muted px-3 py-2 font-mono text-sm">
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

export default function VariableDetail() {
  const { variableId } = useParams<{ variableId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const {
    data: variable,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['variable', variableId],
    queryFn: () => getVariable(variableId!),
    enabled: !!variableId,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteVariable,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['variables'] });
      navigate('/variables');
    },
  });

  const handleDelete = async () => {
    if (!variableId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(variableId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete variable');
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  if (isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !variable) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {error instanceof Error ? error.message : 'Variable not found'}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Variable"
        itemName={variable.name}
        backTo={{ label: 'Variables', to: '/variables' }}
      >
        <div className="flex items-center gap-2">
          {/* A shared-org variable is read-only here: change it in the shared
              organization, or duplicate it into this one (the copy wins). */}
          {!variable.shared && (
            <PermissionButton
              requires={{ method: 'PATCH', path: '/variables/{variable_id}' }}
              variant="outline"
              onClick={() => navigate(`/variables/${variable.id}/edit`)}
              className="gap-2"
            >
              <Pencil className="h-4 w-4" />
              Edit
            </PermissionButton>
          )}
          <PermissionButton
            requires={{ method: 'POST', path: '/variables' }}
            variant="outline"
            onClick={() => navigate(`/variables/${variable.id}/duplicate`)}
            className="gap-2"
          >
            <Copy className="h-4 w-4" />
            Duplicate
          </PermissionButton>
          {!variable.shared && (
            <PermissionButton
              requires={{ method: 'DELETE', path: '/variables/{variable_id}' }}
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
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <VariableIcon className="h-5 w-5" />
              Variable Info
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Name</p>
              <p className="font-medium">{variable.name}</p>
            </div>
            {variable.description && (
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <p className="text-sm">{variable.description}</p>
              </div>
            )}
            <div>
              <p className="mb-1 text-xs text-muted-foreground">Reference</p>
              <CopyableRef variableName={variable.name} />
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Value</p>
              <pre className="overflow-auto rounded border bg-muted px-3 py-2 font-mono text-sm whitespace-pre-wrap">
                {formatValue(variable.value)}
              </pre>
            </div>
          </CardContent>
        </Card>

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
              <p className="font-medium">{formatDateWithOffset(variable.created_at)}</p>
            </div>
            {variable.created_by && (
              <div>
                <p className="text-xs text-muted-foreground">Created By</p>
                <p>{variable.created_by}</p>
              </div>
            )}
            {variable.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Updated</p>
                <p className="font-medium">{formatDateWithOffset(variable.updated_at)}</p>
              </div>
            )}
            {variable.updated_by && (
              <div>
                <p className="text-xs text-muted-foreground">Updated By</p>
                <p>{variable.updated_by}</p>
              </div>
            )}
          </CardContent>
        </Card>

        <ResourceAuditHistory
          resourceType="variable"
          resourceId={variable.id}
          className="md:col-span-2"
        />
      </div>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title="Delete Variable"
        description={`Are you sure you want to delete "${variable.name}"? It will move to Deleted and can be restored later.`}
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
