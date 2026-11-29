// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsTrustedCas - the CA certificates the organization trusts for TLS.
 *
 * Steps of this organization's runs that verify TLS (TLS and HTTP checks,
 * HTTP requests, the NetBox steps, and container steps that ask for it)
 * trust the worker's system store plus these certificates, so servers behind
 * a private CA pass. One certificate per entry; the subject, fingerprint and
 * validity come from the certificate. Certificates are public, so nothing
 * here is secret. Only this organization's entries are listed and applied.
 */

import { useCallback, useEffect, useState } from 'react';
import { Pencil, Plus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import { createTrustedCa, deleteTrustedCa, listTrustedCas, updateTrustedCa } from '@/api/client';
import type { TrustedCa } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { PermissionButton } from '@/components/PermissionButton';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';

/** The fingerprint as OpenSSL prints it: upper-case hex pairs joined by colons. */
export function formatFingerprint(hex: string): string {
  return (hex.toUpperCase().match(/.{1,2}/g) ?? []).join(':');
}

interface AddDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onAdded: (ca: TrustedCa) => void;
}

function AddTrustedCaDialog({ open, onOpenChange, onAdded }: AddDialogProps) {
  const [name, setName] = useState('');
  const [pem, setPem] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setName('');
    setPem('');
    setError(null);
  }, [open]);

  const canSubmit = name.trim() !== '' && pem.trim() !== '' && !saving;

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    setSaving(true);
    setError(null);
    try {
      const added = await createTrustedCa({ name: name.trim(), pem });
      onAdded(added);
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to add the CA');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !saving && onOpenChange(next)}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Add Trusted CA</DialogTitle>
          <DialogDescription>
            Paste one CA certificate in PEM form. Steps of this organization then trust servers
            whose certificates chain to it, alongside the public certificate authorities.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div
            role="alert"
            className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive"
          >
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="mt-2 space-y-4">
          <div>
            <Label htmlFor="trusted-ca-name">
              Name <span className="text-destructive">*</span>
            </Label>
            <Input
              id="trusted-ca-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Lab PKI root"
              maxLength={255}
              required
            />
          </div>
          <div>
            <Label htmlFor="trusted-ca-pem">
              Certificate (PEM) <span className="text-destructive">*</span>
            </Label>
            <Textarea
              id="trusted-ca-pem"
              value={pem}
              onChange={(e) => setPem(e.target.value)}
              placeholder={'-----BEGIN CERTIFICATE-----\n…\n-----END CERTIFICATE-----'}
              className="font-mono text-xs"
              rows={8}
              required
            />
            <p className="mt-1 text-xs text-muted-foreground">
              One certificate per entry, and certificates only: a private key is refused. Check the
              fingerprint against the CA before you rely on it.
            </p>
          </div>
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={!canSubmit}>
              {saving ? 'Adding…' : 'Add CA'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

interface RenameDialogProps {
  ca: TrustedCa | null;
  onOpenChange: (open: boolean) => void;
  onRenamed: (ca: TrustedCa) => void;
}

function RenameTrustedCaDialog({ ca, onOpenChange, onRenamed }: RenameDialogProps) {
  const [name, setName] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setName(ca?.name ?? '');
    setError(null);
  }, [ca]);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!ca || !name.trim()) return;
    setSaving(true);
    setError(null);
    try {
      onRenamed(await updateTrustedCa(ca.id, { name: name.trim() }));
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to rename the CA');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={ca !== null} onOpenChange={(next) => !saving && onOpenChange(next)}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Rename Trusted CA</DialogTitle>
          <DialogDescription>
            The certificate stays the same; add a new entry for a different one.
          </DialogDescription>
        </DialogHeader>
        {error && (
          <div
            role="alert"
            className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive"
          >
            {error}
          </div>
        )}
        <form onSubmit={handleSubmit} className="mt-2 space-y-4">
          <div>
            <Label htmlFor="trusted-ca-rename">Name</Label>
            <Input
              id="trusted-ca-rename"
              value={name}
              onChange={(e) => setName(e.target.value)}
              maxLength={255}
              required
            />
          </div>
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={!name.trim() || saving}>
              {saving ? 'Saving…' : 'Save'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export default function SettingsTrustedCas() {
  const [cas, setCas] = useState<TrustedCa[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [renaming, setRenaming] = useState<TrustedCa | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<TrustedCa | null>(null);
  const [deleting, setDeleting] = useState(false);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      setCas(await listTrustedCas());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load trusted CAs');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await deleteTrustedCa(deleteTarget.id);
      toast.success(`${deleteTarget.name} is no longer trusted`);
      setDeleteTarget(null);
      await loadData();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete');
    } finally {
      setDeleting(false);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const now = Date.now();
  const columns: Column<TrustedCa>[] = [
    {
      header: 'Name',
      accessor: (ca) => <span className="font-medium text-foreground">{ca.name}</span>,
      sortValue: (ca) => ca.name,
      filterValue: (ca) => ca.name,
    },
    {
      header: 'Subject',
      accessor: (ca) => <span className="text-sm break-all">{ca.subject}</span>,
      sortValue: (ca) => ca.subject,
      filterValue: (ca) => ca.subject,
    },
    {
      header: 'SHA-256 fingerprint',
      accessor: (ca) => (
        <span className="font-mono text-xs break-all" title={ca.fingerprint_sha256}>
          {formatFingerprint(ca.fingerprint_sha256)}
        </span>
      ),
      sortValue: (ca) => ca.fingerprint_sha256,
      filterValue: (ca) => ca.fingerprint_sha256,
    },
    {
      header: 'Valid until',
      accessor: (ca) => {
        const expired = new Date(ca.not_after).getTime() < now;
        const notYet = new Date(ca.not_before).getTime() > now;
        return (
          <span className="inline-flex items-center gap-2 text-sm">
            {formatDateWithOffset(ca.not_after)}
            {expired && <Badge variant="destructive">Expired</Badge>}
            {notYet && <Badge variant="secondary">Not yet valid</Badge>}
          </span>
        );
      },
      sortValue: (ca) => ca.not_after,
      filterValue: (ca) => ca.not_after,
    },
    {
      header: 'Actions',
      accessor: (ca) => (
        <div className="flex items-center gap-2">
          <PermissionButton
            requires={{ method: 'PATCH', path: '/trusted-cas/{ca_id}' }}
            size="sm"
            variant="ghost"
            aria-label={`Rename ${ca.name}`}
            onClick={() => setRenaming(ca)}
          >
            <Pencil className="mr-2 h-4 w-4" />
            Rename
          </PermissionButton>
          <PermissionButton
            requires={{ method: 'DELETE', path: '/trusted-cas/{ca_id}' }}
            size="sm"
            variant="ghost"
            className="text-destructive hover:text-destructive"
            aria-label={`Delete ${ca.name}`}
            onClick={() => setDeleteTarget(ca)}
          >
            <Trash2 className="mr-2 h-4 w-4" />
            Delete
          </PermissionButton>
        </div>
      ),
      className: 'w-[220px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div>
      <PageHeader title="Trusted CAs" backTo={{ label: 'Settings', to: '/settings' }}>
        <PermissionButton
          requires={{ method: 'POST', path: '/trusted-cas' }}
          onClick={() => setAdding(true)}
        >
          <Plus className="mr-2 h-4 w-4" />
          Add CA
        </PermissionButton>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        CA certificates this organization trusts for TLS, such as a private or lab PKI. Steps of
        this organization&apos;s runs that verify TLS trust the public certificate authorities plus
        these, also when they run a flow shared with this organization. A step with its own CA
        bundle trusts only that bundle. Certificates are public; changes are audited.
      </p>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {cas.length === 0 && !error ? (
            <EmptyState
              title="No trusted CAs"
              description="Steps trust the public certificate authorities only. Add a private CA's certificate so its servers pass TLS checks."
            />
          ) : cas.length > 0 ? (
            <DataTable columns={columns} data={cas} keyAccessor="id" />
          ) : null}
        </CardContent>
      </Card>

      <AddTrustedCaDialog
        open={adding}
        onOpenChange={setAdding}
        onAdded={(ca) => {
          toast.success(`${ca.name} is trusted`);
          loadData();
        }}
      />
      <RenameTrustedCaDialog
        ca={renaming}
        onOpenChange={(open) => !open && setRenaming(null)}
        onRenamed={() => loadData()}
      />
      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
        title="Delete Trusted CA"
        description="Steps that start after this no longer trust servers whose certificates chain to this CA."
        confirmLabel="Delete"
        onConfirm={handleDelete}
        loading={deleting}
        variant="destructive"
      />
    </div>
  );
}
