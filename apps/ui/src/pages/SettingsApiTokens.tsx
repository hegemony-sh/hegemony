// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Settings — Personal Access Tokens (PATs).
 *
 * Admin-only list page for issued API tokens. Create and detail flows are routed.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { KeyRound, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { listPersonalAccessTokens, revokePersonalAccessToken } from '@/api/client';
import type { PersonalAccessTokenItem } from '@/api/contract';
import { useAuth } from '@/auth';
import { Column, ConfirmDialog, DataTable, EmptyState, StatusBadge } from '@/components';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateTime } from '@/lib/formatters';

function scopeBadge(scope: string) {
  return (
    <Badge variant="outline" className="font-mono text-xs">
      {scope}
    </Badge>
  );
}

export default function SettingsApiTokens() {
  const { hasRole, orgs } = useAuth();
  const navigate = useNavigate();
  const orgNameById = useMemo(() => new Map(orgs.map((org) => [org.id, org.name])), [orgs]);
  const requestIdRef = useRef(0);
  const [items, setItems] = useState<PersonalAccessTokenItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<PersonalAccessTokenItem | null>(null);
  const [revokeSubmitting, setRevokeSubmitting] = useState(false);

  const load = useCallback(async () => {
    const id = ++requestIdRef.current;
    setLoading(true);
    setError(null);
    try {
      const response = await listPersonalAccessTokens({ includeRevoked: true });
      if (id !== requestIdRef.current) return;
      setItems(response.items);
    } catch (loadError) {
      if (id !== requestIdRef.current) return;
      setError(loadError instanceof Error ? loadError.message : 'Failed to load tokens');
    } finally {
      if (id === requestIdRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const columns = useMemo<Column<PersonalAccessTokenItem>[]>(
    () => [
      {
        id: 'name',
        header: 'Name',
        accessor: (token) => <span className="font-medium">{token.name}</span>,
        sortValue: (token) => token.name,
        filterValue: (token) => token.name,
      },
      {
        id: 'user',
        header: 'Owner',
        accessor: (token) => <span className="font-mono text-xs">{token.user_username}</span>,
        sortValue: (token) => token.user_username,
        filterValue: (token) => token.user_username,
        className: 'w-[200px]',
      },
      {
        id: 'org',
        header: 'Organization',
        accessor: (token) => {
          if (!token.org_id) {
            return (
              <Badge variant="secondary" className="text-xs">
                Platform
              </Badge>
            );
          }
          const name = orgNameById.get(token.org_id);
          return <span className="text-xs">{name ?? `${token.org_id.slice(0, 8)}…`}</span>;
        },
        sortValue: (token) => (token.org_id ? (orgNameById.get(token.org_id) ?? token.org_id) : ''),
        filterValue: (token) =>
          token.org_id ? (orgNameById.get(token.org_id) ?? token.org_id) : 'Platform',
        className: 'w-[180px]',
      },
      {
        id: 'prefix',
        header: 'Prefix',
        accessor: (token) => (
          <code className="rounded bg-muted px-1.5 py-0.5 text-xs">{token.display_prefix}…</code>
        ),
        sortValue: (token) => token.display_prefix,
        className: 'w-[160px]',
      },
      {
        id: 'scopes',
        header: 'Scopes',
        accessor: (token) => (
          <div className="flex flex-wrap gap-1">
            {token.scopes.map((scope) => (
              <span key={scope}>{scopeBadge(scope)}</span>
            ))}
          </div>
        ),
        sortValue: (token) => token.scopes.join(','),
        filterValue: (token) => token.scopes.join(','),
        className: 'min-w-[200px]',
      },
      {
        id: 'expires',
        header: 'Expires',
        accessor: (token) => (token.expires_at ? formatDateTime(token.expires_at) : 'Never'),
        sortValue: (token) => token.expires_at ?? '',
        className: 'w-[200px]',
      },
      {
        id: 'last_used',
        header: 'Last used',
        accessor: (token) => (token.last_used_at ? formatDateTime(token.last_used_at) : '—'),
        sortValue: (token) => token.last_used_at ?? '',
        className: 'w-[200px]',
      },
      {
        id: 'status',
        header: 'Status',
        accessor: (token) => (
          <StatusBadge status={token.revoked_at ? 'paused' : 'active'} showDot>
            {token.revoked_at ? 'revoked' : 'active'}
          </StatusBadge>
        ),
        sortValue: (token) => (token.revoked_at ? 'revoked' : 'active'),
        filterValue: (token) => (token.revoked_at ? 'revoked' : 'active'),
        filterType: 'select',
        className: 'w-[120px]',
      },
      {
        id: 'actions',
        header: 'Actions',
        accessor: (token) =>
          token.revoked_at ? null : (
            <Button
              size="sm"
              variant="ghost"
              onClick={(event) => {
                event.stopPropagation();
                setRevokeTarget(token);
              }}
              aria-label={`Revoke token ${token.name}`}
            >
              <Trash2 className="h-4 w-4" />
            </Button>
          ),
        className: 'w-[100px]',
        sortable: false,
        filterable: false,
      },
    ],
    [orgNameById],
  );

  const handleRevoke = async () => {
    if (!revokeTarget) return;
    setRevokeSubmitting(true);
    try {
      await revokePersonalAccessToken(revokeTarget.id);
      toast.success('Token revoked');
      setRevokeTarget(null);
      await load();
    } catch (revokeError) {
      const message = revokeError instanceof Error ? revokeError.message : 'Failed to revoke token';
      toast.error(message);
      throw revokeError instanceof Error ? revokeError : new Error(message);
    } finally {
      setRevokeSubmitting(false);
    }
  };

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  return (
    <div>
      <PageHeader title="API Tokens" backTo={{ label: 'Settings', to: '/settings' }}>
        <Button onClick={() => navigate('/settings/api-tokens/new')}>
          <KeyRound className="mr-2 h-4 w-4" /> New token
        </Button>
      </PageHeader>
      <p className="mb-4 text-sm text-muted-foreground">
        Personal Access Tokens for human and script API access. Use the token as a Bearer credential
        in <code className="rounded bg-muted px-1">Authorization</code> headers, or in the Swagger
        UI Authorize dialog.
      </p>

      {error ? (
        <Card>
          <CardContent className="p-4 text-sm text-destructive">{error}</CardContent>
        </Card>
      ) : loading ? (
        <Card>
          <CardContent className="p-4 text-sm text-muted-foreground">Loading…</CardContent>
        </Card>
      ) : items.length === 0 ? (
        <EmptyState
          title="No API tokens"
          description="Issue a Personal Access Token to authenticate scripts or Postman requests against the API."
          action={
            <Button onClick={() => navigate('/settings/api-tokens/new')}>Create token</Button>
          }
        />
      ) : (
        <DataTable
          data={items}
          columns={columns}
          keyAccessor={(token) => token.id}
          emptyMessage="No tokens"
          onRowClick={(token) => navigate(`/settings/api-tokens/${token.id}`)}
        />
      )}

      <ConfirmDialog
        open={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open) setRevokeTarget(null);
        }}
        title="Revoke token?"
        description={
          revokeTarget
            ? `Revoking "${revokeTarget.name}" (${revokeTarget.display_prefix}…) for ${revokeTarget.user_username} will immediately block all further use of this token.`
            : ''
        }
        confirmLabel="Revoke"
        variant="destructive"
        loading={revokeSubmitting}
        onConfirm={handleRevoke}
      />
    </div>
  );
}
