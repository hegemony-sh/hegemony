// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ApiTokenDetail - one Personal Access Token's metadata, and its revoke
 * action.
 *
 * The token value is never shown here: it exists in plaintext only in the
 * moment ApiTokenCreate displays it. Revoking asks for confirmation and is
 * final.
 */

import { useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { AlertCircle, CheckCircle2, Copy, ShieldAlert, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { listPersonalAccessTokens, revokePersonalAccessToken } from '@/api/client';
import { useAuth } from '@/auth';
import type { PersonalAccessTokenItem } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { StatusBadge } from '@/components/StatusBadge';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateTime } from '@/lib/formatters';

type TokenDetailLocationState = {
  revealedToken?: string;
  createdTokenItem?: PersonalAccessTokenItem;
} | null;

function scopeBadge(scope: string) {
  return (
    <Badge variant="outline" className="font-mono text-xs">
      {scope}
    </Badge>
  );
}

export default function ApiTokenDetail() {
  const { tokenId } = useParams<{ tokenId: string }>();
  const { hasRole } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const initialStateRef = useRef<TokenDetailLocationState>(
    location.state as TokenDetailLocationState,
  );
  const createdTokenItemRef = useRef<PersonalAccessTokenItem | null>(
    initialStateRef.current?.createdTokenItem ?? null,
  );
  const [revealedToken, setRevealedToken] = useState<string | null>(
    initialStateRef.current?.revealedToken ?? null,
  );
  const [revealedCopied, setRevealedCopied] = useState(false);
  const [revealedFeedback, setRevealedFeedback] = useState<{
    kind: 'success' | 'error';
    message: string;
  } | null>(null);
  const [revokeOpen, setRevokeOpen] = useState(false);
  const [revokeSubmitting, setRevokeSubmitting] = useState(false);

  useEffect(() => {
    if (!initialStateRef.current) {
      return;
    }

    navigate(location.pathname, { replace: true, state: null });
    initialStateRef.current = null;
  }, [location.pathname, navigate]);

  const tokensQuery = useQuery({
    queryKey: ['api-tokens', 'detail'],
    queryFn: () => listPersonalAccessTokens({ includeRevoked: true }),
    enabled: hasRole('admin'),
  });

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  const token =
    tokensQuery.data?.items.find((item) => item.id === tokenId) ??
    (createdTokenItemRef.current?.id === tokenId ? createdTokenItemRef.current : null);

  const copyToken = async () => {
    if (!revealedToken) return;
    try {
      await navigator.clipboard.writeText(revealedToken);
      setRevealedCopied(true);
      setRevealedFeedback({
        kind: 'success',
        message: 'Token copied to clipboard. You can close this dialog now.',
      });
    } catch {
      setRevealedFeedback({
        kind: 'error',
        message: 'Clipboard copy failed. Please try the copy button again before closing.',
      });
    }
  };

  const closeRevealDialog = () => {
    setRevealedToken(null);
    setRevealedCopied(false);
    setRevealedFeedback(null);
  };

  const handleRevealOpenChange = (nextOpen: boolean) => {
    if (!nextOpen && !revealedCopied) {
      setRevealedFeedback({
        kind: 'error',
        message: 'Copy the token before closing this dialog. It will not be shown again.',
      });
      return;
    }

    if (!nextOpen) {
      closeRevealDialog();
    }
  };

  const handleRevoke = async () => {
    if (!tokenId) return;
    setRevokeSubmitting(true);
    try {
      await revokePersonalAccessToken(tokenId);
      toast.success('Token revoked');
      setRevokeOpen(false);
      await tokensQuery.refetch();
    } catch (revokeError) {
      const message = revokeError instanceof Error ? revokeError.message : 'Failed to revoke token';
      toast.error(message);
      throw revokeError instanceof Error ? revokeError : new Error(message);
    } finally {
      setRevokeSubmitting(false);
    }
  };

  if (tokensQuery.isLoading && !token) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (tokensQuery.error && !token) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {tokensQuery.error instanceof Error ? tokensQuery.error.message : 'Token not found'}
      </div>
    );
  }

  if (!token) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        Token not found.
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="API Token"
        itemName={token.name}
        backTo={{ label: 'API Tokens', to: '/settings/api-tokens' }}
      >
        {!token.revoked_at && (
          <Button
            variant="outline"
            className="text-destructive hover:text-destructive"
            onClick={() => setRevokeOpen(true)}
          >
            <Trash2 className="mr-2 h-4 w-4" />
            Revoke
          </Button>
        )}
      </PageHeader>

      <Card>
        <CardHeader>
          <CardTitle>Token Details</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-6 md:grid-cols-2">
            <div className="space-y-4">
              <div>
                <p className="text-xs text-muted-foreground">Owner</p>
                <p className="font-medium">{token.user_username}</p>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Prefix</p>
                <code className="rounded bg-muted px-2 py-1 text-xs">{token.display_prefix}…</code>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Status</p>
                <StatusBadge status={token.revoked_at ? 'paused' : 'active'} showDot>
                  {token.revoked_at ? 'revoked' : 'active'}
                </StatusBadge>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Scopes</p>
                <div className="mt-2 flex flex-wrap gap-1">
                  {token.scopes.map((scope) => (
                    <span key={scope}>{scopeBadge(scope)}</span>
                  ))}
                </div>
              </div>
            </div>

            <div className="space-y-4">
              <div>
                <p className="text-xs text-muted-foreground">Created</p>
                <p className="font-medium">{formatDateTime(token.created_at)}</p>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Expires</p>
                <p className="font-medium">
                  {token.expires_at ? formatDateTime(token.expires_at) : 'Never'}
                </p>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Last used</p>
                <p className="font-medium">
                  {token.last_used_at ? formatDateTime(token.last_used_at) : '—'}
                </p>
              </div>
              {token.revoked_at && (
                <div>
                  <p className="text-xs text-muted-foreground">Revoked</p>
                  <p className="font-medium">{formatDateTime(token.revoked_at)}</p>
                </div>
              )}
            </div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <ShieldAlert className="h-5 w-5" />
            API token lifecycle
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-2 text-sm text-muted-foreground">
          <p>API tokens can be created and revoked, but not edited in place.</p>
          <p>
            If you need different scopes, expiry, or naming, revoke this token and issue a new one.
          </p>
        </CardContent>
      </Card>

      <Dialog open={revealedToken !== null} onOpenChange={handleRevealOpenChange}>
        <DialogContent className="sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>Token created — copy it now</DialogTitle>
            <DialogDescription>
              This is the only time the plaintext will be shown. Hegemony stores only a salted hash.
            </DialogDescription>
          </DialogHeader>

          {revealedToken ? (
            <div className="space-y-3">
              <div className="rounded border bg-muted/40 p-3">
                <code className="block break-all font-mono text-sm">{revealedToken}</code>
              </div>
              {revealedFeedback ? (
                <div
                  className={
                    revealedFeedback.kind === 'success'
                      ? 'flex items-start gap-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-sm text-foreground'
                      : 'flex items-start gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive'
                  }
                  role={revealedFeedback.kind === 'success' ? 'status' : 'alert'}
                >
                  {revealedFeedback.kind === 'success' ? (
                    <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
                  ) : (
                    <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
                  )}
                  <span>{revealedFeedback.message}</span>
                </div>
              ) : null}
              <div className="flex justify-end">
                <Button onClick={copyToken} variant="outline" size="sm">
                  {revealedCopied ? (
                    <CheckCircle2 className="mr-2 h-4 w-4 text-primary" />
                  ) : (
                    <Copy className="mr-2 h-4 w-4" />
                  )}
                  {revealedCopied ? 'Copied' : 'Copy to clipboard'}
                </Button>
              </div>
              <p className="text-xs text-muted-foreground">
                Use the full token shown above after{' '}
                <code className="rounded bg-muted px-1">Bearer</code> in the Authorization header.
              </p>
            </div>
          ) : null}

          <DialogFooter>
            <Button onClick={closeRevealDialog} disabled={!revealedCopied}>
              Done
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={revokeOpen}
        onOpenChange={setRevokeOpen}
        title="Revoke token?"
        description={`Revoking "${token.name}" (${token.display_prefix}…) for ${token.user_username} will immediately block all further use of this token.`}
        confirmLabel="Revoke"
        variant="destructive"
        loading={revokeSubmitting}
        onConfirm={handleRevoke}
      />
    </div>
  );
}
