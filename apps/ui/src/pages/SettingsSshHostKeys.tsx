// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsSshHostKeys - the SSH host keys the organization trusts, and how
 * steps check them.
 *
 * Before a step logs in to a device or its jump host, the worker checks the
 * host's key against these. Admins choose the mode, pin keys they checked on
 * the host, and forget keys after a host changed its key on purpose. A host
 * refused for a changed key is listed with the key it presented, which a
 * member accepts when the change was planned; an admin can instead exempt a
 * host whose key changes often, such as a lab's.
 */
import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { ShieldOff, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import type {
  SshHostKey,
  SshHostKeyExemption,
  SshHostKeyMode,
  SshHostKeyRefusal,
} from '@/api/contract';
import {
  useExemptSshHost,
  useForgetSshHostKey,
  useRefusedSshHostKeys,
  useSshHostKeyExemptions,
  useSshHostKeyPolicy,
  useSshHostKeys,
  useUnexemptSshHost,
  useUpdateSshHostKeyPolicy,
} from '@/api/hooks/sshHostKeys';
import { usePermissions } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { PermissionButton } from '@/components/PermissionButton';
import { HostKeyChangeActions } from '@/components/ssh-host-keys/HostKeyChangeActions';
import { PinHostKeyDialog } from '@/components/ssh-host-keys/PinHostKeyDialog';
import {
  SSH_HOST_KEY_MODES,
  afterForgetting,
  hostTarget,
  sshHostKeyModeLabel,
} from '@/components/ssh-host-keys/modes';
import { SourceBadge } from '@/components/ssh-host-keys/SourceBadge';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';

function ModeCard() {
  const { can } = usePermissions();
  const policy = useSshHostKeyPolicy();
  const update = useUpdateSshHostKeyPolicy();
  const current = policy.data?.mode;
  const [selected, setSelected] = useState<SshHostKeyMode | undefined>(current);
  const [confirmOff, setConfirmOff] = useState(false);
  const canChange = can('PUT', '/ssh-host-keys/policy');

  useEffect(() => setSelected(current), [current]);

  const save = async (mode: SshHostKeyMode) => {
    try {
      await update.mutateAsync(mode);
      toast.success(`Host key checking: ${sshHostKeyModeLabel(mode)}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to change the mode');
    } finally {
      setConfirmOff(false);
    }
  };

  const chosen = SSH_HOST_KEY_MODES.find((entry) => entry.value === selected);

  return (
    <Card className="mb-6">
      <CardHeader>
        <CardTitle>How Steps Check Host Keys</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {policy.error ? (
          <p role="alert" className="text-sm text-destructive">
            {policy.error instanceof Error ? policy.error.message : 'Failed to load the mode'}
          </p>
        ) : (
          <>
            <div className="flex flex-wrap items-end gap-3">
              <div className="min-w-[18rem] space-y-1.5">
                <Label htmlFor="ssh-host-key-mode">Mode</Label>
                <Select
                  value={selected ?? ''}
                  onValueChange={(value) => setSelected(value as SshHostKeyMode)}
                  disabled={!canChange || policy.isLoading || update.isPending}
                >
                  <SelectTrigger id="ssh-host-key-mode" aria-label="Host key checking mode">
                    <SelectValue placeholder={policy.isLoading ? 'Loading…' : undefined} />
                  </SelectTrigger>
                  <SelectContent>
                    {SSH_HOST_KEY_MODES.map((entry) => (
                      <SelectItem key={entry.value} value={entry.value}>
                        {entry.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              {canChange && (
                <Button
                  onClick={() => (selected === 'off' ? setConfirmOff(true) : save(selected!))}
                  disabled={!selected || selected === current || update.isPending}
                >
                  {update.isPending ? 'Saving…' : 'Save Mode'}
                </Button>
              )}
            </div>
            {chosen && <p className="text-sm text-muted-foreground">{chosen.description}</p>}
            {current === 'off' && (
              <p
                role="status"
                className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive"
              >
                Host key checks are off: steps accept any key from devices and jump hosts.
              </p>
            )}
            <p className="text-xs text-muted-foreground">
              Every change of mode is recorded in the audit log.
            </p>
          </>
        )}
      </CardContent>
      <ConfirmDialog
        open={confirmOff}
        onOpenChange={setConfirmOff}
        title="Switch Host Key Checks Off"
        description="Steps will accept any SSH host key and store nothing, so a machine posing as a device can collect its credentials. Switch checks back on as soon as you can."
        confirmLabel="Switch Off"
        variant="destructive"
        loading={update.isPending}
        onConfirm={() => save('off')}
      />
    </Card>
  );
}

/** The last key each host was refused for: accept it, or exempt the host. */
function RefusedKeysCard({ keys }: { keys: SshHostKey[] }) {
  const refused = useRefusedSshHostKeys();
  const rows = refused.data ?? [];

  if (refused.error) {
    return (
      <p role="alert" className="mb-6 text-sm text-destructive">
        {refused.error instanceof Error ? refused.error.message : 'Failed to load the refused keys'}
      </p>
    );
  }
  if (rows.length === 0) return null;

  const trustedFor = (row: SshHostKeyRefusal) =>
    keys
      .filter((key) => key.host === row.host && key.port === row.port)
      .map((key) => key.fingerprint);

  const columns: Column<SshHostKeyRefusal>[] = [
    {
      header: 'Host',
      accessor: (r) => (
        <span className="font-mono font-medium text-foreground">{hostTarget(r.host, r.port)}</span>
      ),
      sortValue: (r) => hostTarget(r.host, r.port),
      filterValue: (r) => hostTarget(r.host, r.port),
    },
    {
      header: 'Presented Key',
      accessor: (r) => (
        <span className="block">
          <span className="block text-xs text-muted-foreground">{r.key_type}</span>
          <span className="break-all font-mono text-xs">{r.fingerprint}</span>
        </span>
      ),
      sortValue: (r) => r.fingerprint,
      filterValue: (r) => `${r.key_type} ${r.fingerprint}`,
    },
    {
      header: 'Refused',
      accessor: (r) => (
        <span className="block text-sm">
          {formatDateWithOffset(r.refused_at)}
          {r.run_id && (
            <Link
              className="block text-xs text-primary underline"
              to={`/runs/${r.run_id}`}
              onClick={(e) => e.stopPropagation()}
            >
              run{r.step_id ? `, step ${r.step_id}` : ''}
            </Link>
          )}
        </span>
      ),
      sortValue: (r) => r.refused_at,
      filterValue: (r) => `${r.refused_at} ${r.step_id ?? ''}`,
    },
    {
      header: 'Actions',
      accessor: (r) => (
        <HostKeyChangeActions
          refused={{
            host: r.host,
            port: r.port,
            fingerprint: r.fingerprint,
            trusted: trustedFor(r),
          }}
        />
      ),
      className: 'w-[260px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <Card className="mb-6">
      <CardHeader>
        <CardTitle>Refused Keys</CardTitle>
        <p className="text-sm text-muted-foreground">
          Hosts a step refused because they presented a key that is not trusted, with the last key
          each presented. If you know a host’s key changed on purpose, accept the new key; check it
          on the host first if you can.
        </p>
      </CardHeader>
      <CardContent>
        <DataTable columns={columns} data={rows} keyAccessor="id" />
      </CardContent>
    </Card>
  );
}

/** The hosts whose key may change, and removing an exemption. */
function ExemptHostsCard() {
  const exemptions = useSshHostKeyExemptions();
  const unexempt = useUnexemptSshHost();
  const [removing, setRemoving] = useState<SshHostKeyExemption | null>(null);
  const rows = exemptions.data ?? [];

  const handleRemove = async () => {
    if (!removing) return;
    try {
      await unexempt.mutateAsync(removing.id);
      toast.success(`${hostTarget(removing.host, removing.port)} is checked again`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to remove the exemption');
    } finally {
      setRemoving(null);
    }
  };

  const columns: Column<SshHostKeyExemption>[] = [
    {
      header: 'Host',
      accessor: (e) => (
        <span className="font-mono font-medium text-foreground">{hostTarget(e.host, e.port)}</span>
      ),
      sortValue: (e) => hostTarget(e.host, e.port),
      filterValue: (e) => hostTarget(e.host, e.port),
    },
    {
      header: 'Comment',
      accessor: (e) => <span className="text-sm text-muted-foreground">{e.comment || '—'}</span>,
      sortValue: (e) => e.comment || '',
      filterValue: (e) => e.comment || '',
    },
    {
      header: 'Added',
      accessor: (e) => (
        <span className="block text-sm">
          {formatDateWithOffset(e.created_at)}
          {e.created_by && (
            <span className="block text-xs text-muted-foreground">by {e.created_by}</span>
          )}
        </span>
      ),
      sortValue: (e) => e.created_at,
      filterValue: (e) => `${e.created_at} ${e.created_by ?? ''}`,
    },
    {
      header: 'Actions',
      accessor: (e) => (
        <PermissionButton
          requires={{ method: 'DELETE', path: '/ssh-host-keys/exemptions/{exemption_id}' }}
          size="sm"
          variant="ghost"
          aria-label={`Remove the exemption of ${hostTarget(e.host, e.port)}`}
          onClick={(event) => {
            event.stopPropagation();
            setRemoving(e);
          }}
        >
          Remove
        </PermissionButton>
      ),
      className: 'w-[130px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <Card className="mt-6">
      <CardHeader>
        <CardTitle>Exempt Hosts</CardTitle>
        <p className="text-sm text-muted-foreground">
          Steps accept whatever key these hosts present, store it in place of the earlier key, and
          say so on the run’s Events tab. For hosts that are rebuilt often, such as a lab’s. Exempt
          a host from its row in Trusted Keys or Refused Keys.
        </p>
      </CardHeader>
      <CardContent>
        {exemptions.error ? (
          <p role="alert" className="text-sm text-destructive">
            {exemptions.error instanceof Error
              ? exemptions.error.message
              : 'Failed to load the exempt hosts'}
          </p>
        ) : rows.length > 0 ? (
          <DataTable columns={columns} data={rows} keyAccessor="id" />
        ) : (
          <p className="text-sm text-muted-foreground">No host is exempt.</p>
        )}
      </CardContent>
      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => !open && setRemoving(null)}
        title="Remove Exemption"
        description={
          removing
            ? `Check ${hostTarget(removing.host, removing.port)} again: steps accept only the key a step stored last, and refuse any other.`
            : ''
        }
        confirmLabel="Remove"
        loading={unexempt.isPending}
        onConfirm={handleRemove}
      />
    </Card>
  );
}

export default function SettingsSshHostKeys() {
  const keys = useSshHostKeys();
  const policy = useSshHostKeyPolicy();
  const exemptions = useSshHostKeyExemptions();
  const forget = useForgetSshHostKey();
  const exempt = useExemptSshHost();
  const [pinOpen, setPinOpen] = useState(false);
  const [forgetting, setForgetting] = useState<SshHostKey | null>(null);
  const [exempting, setExempting] = useState<SshHostKey | null>(null);
  const exempted = useMemo(
    () => new Set((exemptions.data ?? []).map((e) => hostTarget(e.host, e.port))),
    [exemptions.data],
  );

  const handleExempt = async () => {
    if (!exempting) return;
    const target = hostTarget(exempting.host, exempting.port);
    try {
      await exempt.mutateAsync({ host: exempting.host, port: exempting.port });
      toast.success(`${target} is exempt from the host key check`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to exempt the host');
    } finally {
      setExempting(null);
    }
  };

  const handleForget = async () => {
    if (!forgetting) return;
    try {
      await forget.mutateAsync(forgetting.id);
      toast.success(`Forgot ${forgetting.fingerprint} for ${forgetting.host}:${forgetting.port}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to forget the key');
    } finally {
      setForgetting(null);
    }
  };

  const columns: Column<SshHostKey>[] = [
    {
      header: 'Host',
      accessor: (k) => (
        <span className="inline-flex flex-wrap items-center gap-2">
          <span className="font-mono font-medium text-foreground">{k.host}</span>
          {exempted.has(hostTarget(k.host, k.port)) && (
            <Badge variant="outline" className="border-amber-500/50 text-amber-600">
              Exempt
            </Badge>
          )}
        </span>
      ),
      sortValue: (k) => k.host,
      filterValue: (k) => k.host,
    },
    {
      header: 'Port',
      accessor: (k) => <span className="text-sm">{k.port}</span>,
      sortValue: (k) => k.port,
      filterValue: (k) => String(k.port),
    },
    {
      header: 'Key',
      accessor: (k) => (
        <span className="block">
          <span className="block text-xs text-muted-foreground">{k.key_type}</span>
          <span className="break-all font-mono text-xs">{k.fingerprint}</span>
        </span>
      ),
      sortValue: (k) => k.fingerprint,
      filterValue: (k) => `${k.key_type} ${k.fingerprint}`,
    },
    {
      header: 'Source',
      accessor: (k) => (
        <span className="inline-flex items-center gap-2">
          <SourceBadge source={k.source} />
          {k.learned_run_id && (
            <Link
              className="text-xs text-primary underline"
              to={`/runs/${k.learned_run_id}`}
              onClick={(e) => e.stopPropagation()}
            >
              run
            </Link>
          )}
        </span>
      ),
      sortValue: (k) => k.source,
      filterValue: (k) => k.source,
      filterType: 'select',
    },
    {
      header: 'Comment',
      accessor: (k) => <span className="text-sm text-muted-foreground">{k.comment || '—'}</span>,
      sortValue: (k) => k.comment || '',
      filterValue: (k) => k.comment || '',
    },
    {
      header: 'Added',
      accessor: (k) => (
        <span className="block text-sm">
          {formatDateWithOffset(k.created_at)}
          {k.created_by && (
            <span className="block text-xs text-muted-foreground">by {k.created_by}</span>
          )}
        </span>
      ),
      sortValue: (k) => k.created_at,
      filterValue: (k) => `${k.created_at} ${k.created_by ?? ''}`,
    },
    {
      header: 'Actions',
      accessor: (k) => (
        <span className="inline-flex flex-wrap gap-1">
          {!exempted.has(hostTarget(k.host, k.port)) && (
            <PermissionButton
              requires={{ method: 'POST', path: '/ssh-host-keys/exemptions' }}
              size="sm"
              variant="ghost"
              aria-label={`Exempt ${k.host}:${k.port} from the host key check`}
              onClick={(e) => {
                e.stopPropagation();
                setExempting(k);
              }}
            >
              <ShieldOff className="mr-2 h-4 w-4" />
              Exempt
            </PermissionButton>
          )}
          <PermissionButton
            requires={{ method: 'DELETE', path: '/ssh-host-keys/{key_id}' }}
            size="sm"
            variant="ghost"
            className="text-destructive hover:text-destructive"
            aria-label={`Forget ${k.fingerprint} for ${k.host}:${k.port}`}
            onClick={(e) => {
              e.stopPropagation();
              setForgetting(k);
            }}
          >
            <Trash2 className="mr-2 h-4 w-4" />
            Forget
          </PermissionButton>
        </span>
      ),
      className: 'w-[230px]',
      sortable: false,
      filterable: false,
    },
  ];

  const rows = keys.data ?? [];

  return (
    <div>
      <PageHeader title="SSH Host Keys" backTo={{ label: 'Settings', to: '/settings' }}>
        <PermissionButton
          requires={{ method: 'POST', path: '/ssh-host-keys' }}
          onClick={() => setPinOpen(true)}
        >
          + Pin Key
        </PermissionButton>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Before a step logs in to a device or its jump host, it checks the host’s SSH key against the
        keys this organization trusts for that host and port. A host that presents another key is
        refused before any password or private key is sent, and the refusal is recorded in the audit
        log.
      </p>

      <ModeCard />

      <RefusedKeysCard keys={rows} />

      {keys.error && (
        <div
          role="alert"
          className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive"
        >
          {keys.error instanceof Error ? keys.error.message : 'Failed to load the host keys'}
        </div>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Trusted Keys</CardTitle>
        </CardHeader>
        <CardContent>
          {keys.isLoading ? (
            <div className="flex h-32 items-center justify-center">
              <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
            </div>
          ) : rows.length > 0 ? (
            <DataTable columns={columns} data={rows} keyAccessor="id" />
          ) : !keys.error ? (
            <EmptyState
              title="No trusted host keys"
              description={
                policy.data?.mode === 'strict'
                  ? 'Steps are refused for every host until you pin its key.'
                  : 'Steps store a host’s key the first time they connect to it, or you can pin keys you checked on the hosts.'
              }
            />
          ) : null}
        </CardContent>
      </Card>

      <ExemptHostsCard />

      <PinHostKeyDialog open={pinOpen} onOpenChange={setPinOpen} />

      <ConfirmDialog
        open={exempting !== null}
        onOpenChange={(open) => !open && setExempting(null)}
        title="Exempt Host from the Key Check"
        description={
          exempting
            ? `Steps will accept whatever key ${hostTarget(exempting.host, exempting.port)} presents, store it in place of this key, and say so on the run. Use this for hosts that are rebuilt often, such as a lab’s, not for production devices.`
            : ''
        }
        confirmLabel="Exempt Host"
        variant="destructive"
        loading={exempt.isPending}
        onConfirm={handleExempt}
      />

      <ConfirmDialog
        open={forgetting !== null}
        onOpenChange={(open) => !open && setForgetting(null)}
        title="Forget Host Key"
        description={
          forgetting
            ? `Stop trusting ${forgetting.fingerprint} for ${forgetting.host}:${forgetting.port}. If it was the host’s last key: ${afterForgetting(policy.data?.mode)}`
            : ''
        }
        confirmLabel="Forget"
        variant="destructive"
        loading={forget.isPending}
        onConfirm={handleForget}
      />
    </div>
  );
}
