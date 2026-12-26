// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ApiTokenCreate - form for issuing a Personal Access Token.
 *
 * The plaintext token is shown exactly once, on this page, immediately after
 * creation; the page then links on to the token's detail view. Navigation away
 * from a dirty form is guarded (useFormDirtyState + useUnsavedChangesBypass).
 */

import { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';

import { createPersonalAccessToken } from '@/api/client';
import type {
  PATScope,
  PersonalAccessTokenCreateResponse,
  PersonalAccessTokenItem,
} from '@/api/contract';
import { useAuth } from '@/auth';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { MultiSelect } from '@/components/ui/multi-select';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { PageHeader } from '@/layout/PageHeader';

const SCOPE_OPTIONS: { value: PATScope; label: string; description: string }[] = [
  {
    value: 'admin',
    label: 'admin',
    description: 'Full administrative access',
  },
  {
    value: 'editor',
    label: 'editor',
    description: 'Build flows: edit, git sync, schedules, webhooks, Terraform state',
  },
  {
    value: 'operator',
    label: 'operator',
    description: 'Run flows and control runs',
  },
  {
    value: 'approver',
    label: 'approver',
    description: 'Approve gated steps',
  },
  { value: 'auditor', label: 'auditor', description: 'Read audit logs' },
  { value: 'viewer', label: 'viewer', description: 'Read-only access' },
];

function toCreatedTokenItem(created: PersonalAccessTokenCreateResponse): PersonalAccessTokenItem {
  return {
    id: created.id,
    org_id: created.org_id,
    name: created.name,
    user_username: created.user_username,
    issued_by_username: created.issued_by_username,
    display_prefix: created.display_prefix,
    scopes: created.scopes,
    expires_at: created.expires_at,
    last_used_at: created.last_used_at,
    created_at: created.created_at,
    revoked_at: created.revoked_at,
  };
}

// Sentinel value for a platform token (org_id = null). Radix Select forbids an
// empty-string item value, so "not bound to an org" needs a real placeholder.
const PLATFORM_ORG = '__platform__';

export default function ApiTokenCreate() {
  const { hasRole, user, orgs, activeOrg, isPlatformAdmin } = useAuth();
  const navigate = useNavigate();

  // Default the binding to the org the switcher is currently on, so the token
  // lands where the admin expects rather than silently becoming a platform
  // token. Platform admins may also pick "Platform" (org_id = null) explicitly.
  const defaultOrgValue = activeOrg?.id ?? PLATFORM_ORG;

  const [name, setName] = useState('');
  const [orgValue, setOrgValue] = useState(defaultOrgValue);
  const [scopes, setScopes] = useState<PATScope[]>([]);
  const [expiresInDays, setExpiresInDays] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const initialSnapshot = useMemo(
    () =>
      JSON.stringify({
        name: '',
        orgValue: defaultOrgValue,
        scopes: [],
        expiresInDays: '',
      }),
    [defaultOrgValue],
  );
  const formSnapshot = useMemo(
    () => JSON.stringify({ name, orgValue, scopes, expiresInDays }),
    [expiresInDays, name, orgValue, scopes],
  );
  const isDirty = useFormDirtyState(formSnapshot, {
    isReady: true,
    initialSnapshot,
    resetKey: 'api-token-create',
  });
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: 'api-token-create',
  });

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Settings." />;
  }

  const canSubmit = !!name.trim() && scopes.length > 0;

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);

    if (!name.trim() || scopes.length === 0) {
      setError('Name and at least one scope are required.');
      return;
    }

    const rawExpiresInDays = expiresInDays.trim();
    const parsedExpiresInDays = rawExpiresInDays ? Number(rawExpiresInDays) : null;
    if (
      parsedExpiresInDays !== null &&
      (!Number.isFinite(parsedExpiresInDays) ||
        !Number.isInteger(parsedExpiresInDays) ||
        parsedExpiresInDays <= 0)
    ) {
      setError('Expiration must be a positive whole number of days.');
      return;
    }

    setSaving(true);

    try {
      const created = await createPersonalAccessToken({
        name: name.trim(),
        org_id: orgValue === PLATFORM_ORG ? null : orgValue,
        scopes,
        expires_in_days: parsedExpiresInDays,
      });

      allowNextNavigation(() =>
        navigate(`/settings/api-tokens/${created.id}`, {
          state: {
            revealedToken: created.token,
            createdTokenItem: toCreatedTokenItem(created),
          },
        }),
      );
    } catch (submitError) {
      setError(submitError instanceof Error ? submitError.message : 'Failed to create token');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction="New"
        titleEntity="API Token"
        backTo={{ label: 'API Tokens', to: '/settings/api-tokens' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Create Personal Access Token</CardTitle>
            <CardDescription>
              The plaintext token is shown exactly once after creation. Save it immediately to your
              password manager or secret store.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-6">
            <div className="space-y-2">
              <Label htmlFor="pat-name">
                Name <span className="text-destructive">*</span>
              </Label>
              <Input
                id="pat-name"
                placeholder="e.g. Postman dev"
                value={name}
                onChange={(event) => setName(event.target.value)}
                disabled={saving}
              />
              <p className="text-xs text-muted-foreground">
                The token will be owned by{' '}
                <code className="rounded bg-muted px-1">{user?.username ?? 'you'}</code>.
              </p>
            </div>

            <div className="space-y-2">
              <Label htmlFor="pat-org">Organization</Label>
              <Select value={orgValue} onValueChange={setOrgValue} disabled={saving}>
                <SelectTrigger id="pat-org">
                  <SelectValue placeholder="Select an organization" />
                </SelectTrigger>
                <SelectContent>
                  {isPlatformAdmin && (
                    <SelectItem value={PLATFORM_ORG}>Platform (all organizations)</SelectItem>
                  )}
                  {orgs.map((org) => (
                    <SelectItem key={org.id} value={org.id}>
                      {org.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <p className="text-xs text-muted-foreground">
                {orgValue === PLATFORM_ORG && scopes.length === 1 && scopes[0] === 'auditor'
                  ? 'This token is not bound to an organization and reads every one; send it without the X-Org-Id header.'
                  : orgValue === PLATFORM_ORG
                    ? 'Platform tokens are not bound to an organization; the X-Org-Id header selects the org per request.'
                    : 'The token is locked to this organization and cannot act outside it.'}
              </p>
            </div>

            <div className="space-y-2">
              <Label>
                Scopes <span className="text-destructive">*</span>
              </Label>
              <MultiSelect
                options={SCOPE_OPTIONS}
                selected={scopes}
                onChange={(value) => setScopes(value as PATScope[])}
                placeholder="Select scopes…"
                disabled={saving}
                ariaLabel="Scopes"
              />
              {orgValue === PLATFORM_ORG && scopes.length === 1 && scopes[0] === 'auditor' && (
                <p className="text-xs text-muted-foreground">
                  Platform auditor token: it reads and exports the audit log of every organization
                  and can do nothing else in an organization.
                </p>
              )}
            </div>

            <div className="space-y-2">
              <Label htmlFor="pat-exp">Expires in days (optional)</Label>
              <Input
                id="pat-exp"
                type="number"
                min={1}
                placeholder="Leave empty for server default"
                value={expiresInDays}
                onChange={(event) => setExpiresInDays(event.target.value)}
                disabled={saving}
              />
            </div>

            <div className="flex gap-2 border-t border-border pt-4">
              <Button
                type="button"
                variant="secondary"
                onClick={() => navigate('/settings/api-tokens')}
              >
                Cancel
              </Button>
              <Button type="submit" disabled={saving || !canSubmit || !isDirty}>
                {saving ? 'Creating…' : 'Create token'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
