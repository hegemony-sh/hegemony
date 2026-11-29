// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useEffect, useMemo, useState } from 'react';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Button } from '@/components/ui/button';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { SecretInput } from '@/components/SecretInput';
import type { GitRepositoryRead } from '@/api/contract';
import { apiDefaults } from '@/api/contract';
import {
  buildGitRepositoryCreatePayload,
  buildGitRepositoryUpdatePayload,
} from '@/lib/gitRepositoryPayload';
import { createGitRepository, updateGitRepository } from '@/api/client';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';

interface GitRepositoryDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved: () => void;
  existingRepo?: GitRepositoryRead | null;
}

export function GitRepositoryDialog({
  open,
  onOpenChange,
  onSaved,
  existingRepo,
}: GitRepositoryDialogProps) {
  const isEdit = !!existingRepo;
  const [name, setName] = useState('');
  const [url, setUrl] = useState('');
  const [branch, setBranch] = useState<string>(apiDefaults.GitRepositoryCreate.branch);
  const [authType, setAuthType] = useState<'none' | 'https' | 'ssh'>('none');
  const [authSecretRef, setAuthSecretRef] = useState<string | null>(null);
  const [sshKeyRef, setSshKeyRef] = useState<string | null>(null);
  const [syncStaleSeconds, setSyncStaleSeconds] = useState<number>(
    apiDefaults.GitRepositoryCreate.sync_stale_seconds,
  );
  const [allowInsecureUrl, setAllowInsecureUrl] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showCloseConfirm, setShowCloseConfirm] = useState(false);
  const [formInitialized, setFormInitialized] = useState(false);

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        name,
        url,
        branch,
        authType,
        authSecretRef,
        sshKeyRef,
        syncStaleSeconds,
        allowInsecureUrl,
      }),
    [allowInsecureUrl, authSecretRef, authType, branch, name, sshKeyRef, syncStaleSeconds, url],
  );
  const isDirty = useFormDirtyState(formSnapshot, {
    enabled: open,
    isReady: open && formInitialized,
    resetKey: `${open}:${existingRepo?.id ?? 'new'}`,
  });

  useEffect(() => {
    setError(null);
    setShowCloseConfirm(false);

    if (!open) {
      setFormInitialized(false);
      return;
    }

    const nextState = existingRepo
      ? {
          name: existingRepo.name || '',
          url: existingRepo.url || '',
          branch: existingRepo.branch || apiDefaults.GitRepositoryCreate.branch,
          authType: existingRepo.ssh_key_secret_ref_set
            ? ('ssh' as const)
            : existingRepo.auth_secret_ref_set
              ? ('https' as const)
              : ('none' as const),
          authSecretRef: existingRepo.ssh_key_secret_ref_set
            ? null
            : existingRepo.auth_secret_ref_set
              ? (existingRepo.auth_secret_ref ?? null)
              : null,
          sshKeyRef: existingRepo.ssh_key_secret_ref_set
            ? (existingRepo.ssh_key_secret_ref ?? null)
            : null,
          syncStaleSeconds:
            existingRepo.sync_stale_seconds ?? apiDefaults.GitRepositoryCreate.sync_stale_seconds,
          allowInsecureUrl: existingRepo.allow_insecure_url ?? false,
        }
      : {
          name: '',
          url: '',
          branch: apiDefaults.GitRepositoryCreate.branch as string,
          authType: 'none' as const,
          authSecretRef: null,
          sshKeyRef: null,
          syncStaleSeconds: apiDefaults.GitRepositoryCreate.sync_stale_seconds as number,
          allowInsecureUrl: false,
        };

    setName(nextState.name);
    setUrl(nextState.url);
    setBranch(nextState.branch);
    setAuthType(nextState.authType);
    setAuthSecretRef(nextState.authSecretRef);
    setSshKeyRef(nextState.sshKeyRef);
    setSyncStaleSeconds(nextState.syncStaleSeconds);
    setAllowInsecureUrl(nextState.allowInsecureUrl);
    setFormInitialized(true);
  }, [existingRepo, open]);

  const handleSubmit = async (e?: React.FormEvent) => {
    e?.preventDefault();
    const normalizedName = name.trim();
    const normalizedUrl = url.trim();
    const normalizedAuthSecretRef = authSecretRef?.trim() || null;
    const normalizedSshKeyRef = sshKeyRef?.trim() || null;
    if (!normalizedName || !normalizedUrl) {
      setError('Name and URL are required');
      return;
    }
    if (
      authType === 'https' &&
      !normalizedAuthSecretRef &&
      !(isEdit && existingRepo?.auth_secret_ref_set)
    ) {
      setError('Auth secret ref is required for HTTPS token authentication');
      return;
    }
    if (
      authType === 'ssh' &&
      !normalizedSshKeyRef &&
      !(isEdit && existingRepo?.ssh_key_secret_ref_set)
    ) {
      setError('SSH key secret ref is required for SSH key authentication');
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const fields = {
        name,
        url,
        branch,
        authType,
        authSecretRef: authSecretRef ?? '',
        sshKeyRef: sshKeyRef ?? '',
        syncStaleSeconds,
        allowInsecureUrl,
      };
      if (isEdit && existingRepo) {
        await updateGitRepository(existingRepo.id, buildGitRepositoryUpdatePayload(fields));
      } else {
        await createGitRepository(buildGitRepositoryCreatePayload(fields));
      }
      onSaved();
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save repository');
    } finally {
      setSaving(false);
    }
  };

  const handleOpenChange = (nextOpen: boolean) => {
    if (!nextOpen && isDirty) {
      setShowCloseConfirm(true);
      return;
    }

    onOpenChange(nextOpen);
  };

  const handleDiscardAndClose = () => {
    setShowCloseConfirm(false);
    onOpenChange(false);
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{isEdit ? 'Edit Git Repository' : 'Add Git Repository'}</DialogTitle>
          <DialogDescription>
            Configure access to a Git repository for flows and files.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4 mt-2">
          <div>
            <Label htmlFor="repo-name">
              Name <span className="text-destructive">*</span>
            </Label>
            <Input id="repo-name" value={name} onChange={(e) => setName(e.target.value)} required />
          </div>

          <div>
            <Label htmlFor="repo-url">
              URL <span className="text-destructive">*</span>
            </Label>
            <Input
              id="repo-url"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://github.com/org/repo.git"
              required
            />
          </div>

          <div>
            <Label htmlFor="repo-branch">Branch</Label>
            <Input id="repo-branch" value={branch} onChange={(e) => setBranch(e.target.value)} />
          </div>

          <div>
            <Label htmlFor="repo-auth-type">Auth Type</Label>
            <Select
              value={authType}
              onValueChange={(v) => {
                if (v === 'none' || v === 'https' || v === 'ssh') setAuthType(v);
              }}
            >
              <SelectTrigger id="repo-auth-type">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="none">None</SelectItem>
                <SelectItem value="https">HTTPS Token</SelectItem>
                <SelectItem value="ssh">SSH Key</SelectItem>
              </SelectContent>
            </Select>
          </div>

          {authType === 'https' && (
            <SecretInput
              label="Auth Secret Ref"
              value={authSecretRef ?? ''}
              onChange={(v) => setAuthSecretRef(v || null)}
              placeholder="{{ secret('vault://path/key') }}"
              pickerContext="config"
              helpText="HTTPS token reference for git authentication"
            />
          )}

          {authType === 'ssh' && (
            <SecretInput
              label="SSH Key Secret Ref"
              value={sshKeyRef ?? ''}
              onChange={(v) => setSshKeyRef(v || null)}
              placeholder="{{ secret('vault://ssh/github/private_key') }}"
              pickerContext="config"
              helpText="SSH private key reference for git authentication"
            />
          )}

          <div>
            <Label htmlFor="sync-stale">Sync stale seconds</Label>
            <Input
              id="sync-stale"
              type="number"
              min="0"
              value={syncStaleSeconds}
              onChange={(e) => {
                const parsed = parseInt(e.target.value, 10);
                setSyncStaleSeconds(isNaN(parsed) || parsed < 0 ? 0 : parsed);
              }}
            />
          </div>

          <div className="space-y-2">
            <Label id="dialog-allow-insecure-label">
              Allow insecure remotes (http:// or private addresses)
            </Label>
            <BooleanSegmentedControl
              value={allowInsecureUrl}
              onValueChange={setAllowInsecureUrl}
              trueLabel="Allow"
              falseLabel="Block"
              ariaLabelledBy="dialog-allow-insecure-label"
            />
            {allowInsecureUrl ? (
              <p className="text-xs text-destructive">
                Warning: SSRF protection is disabled for this repository — http:// remotes and
                private/loopback addresses are accepted. Enable only for trusted, self-contained
                networks.
              </p>
            ) : (
              <p className="text-xs text-muted-foreground">
                Only https:// or git@ remotes on public addresses are accepted (recommended).
              </p>
            )}
          </div>

          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => handleOpenChange(false)}>
              Cancel
            </Button>
            <Button
              type="submit"
              disabled={saving || !name.trim() || !url.trim() || (isEdit && !isDirty)}
            >
              {saving ? 'Saving...' : isEdit ? 'Save' : 'Create'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>

      <UnsavedChangesDialog
        open={showCloseConfirm}
        onCancel={() => setShowCloseConfirm(false)}
        onConfirm={handleDiscardAndClose}
      />
    </Dialog>
  );
}
