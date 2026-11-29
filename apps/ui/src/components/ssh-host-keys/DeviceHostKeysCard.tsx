// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The SSH host keys steps accept from one device and, when it has one, its
 * jump host: one section per hop, with the stored keys, a way to forget one
 * after a planned key change, and a way to pin a key checked on the host. A
 * hop a step refused for a changed key shows the key it presented, to accept
 * or to exempt the hop; an exempt hop says so.
 */
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { KeyRound, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import type { SshHostKey, SshHostKeyMode } from '@/api/contract';
import {
  useForgetSshHostKey,
  useRefusedSshHostKeys,
  useSshHostKeyExemptions,
  useSshHostKeyPolicy,
  useSshHostKeys,
} from '@/api/hooks/sshHostKeys';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { PermissionButton } from '@/components/PermissionButton';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { formatDateWithOffset } from '@/lib/formatters';

import { HostKeyChangeActions } from './HostKeyChangeActions';
import { PinHostKeyDialog } from './PinHostKeyDialog';
import { SourceBadge } from './SourceBadge';
import { afterForgetting, sshHostKeyModeLabel, withoutAKey } from './modes';

export interface HostKeyHop {
  /** "Device" or "Jump host". */
  label: string;
  host: string;
  port: number;
}

/** The hops a device's steps dial: its jump host (when set), then the device. */
export function deviceHops(device: {
  mgmt_host: string;
  mgmt_port?: number | null;
  access_config?: Record<string, unknown> | null;
}): HostKeyHop[] {
  const hops: HostKeyHop[] = [];
  const jump = (device.access_config?.jump_host ?? null) as Record<string, unknown> | null;
  if (jump && typeof jump.host === 'string' && jump.host.trim()) {
    const port = Number(jump.port ?? 22);
    hops.push({ label: 'Jump host', host: jump.host.trim(), port: port || 22 });
  }
  hops.push({ label: 'Device', host: device.mgmt_host, port: device.mgmt_port || 22 });
  return hops;
}

function HopKeys({
  hop,
  mode,
  onForget,
  onPin,
}: {
  hop: HostKeyHop;
  mode: SshHostKeyMode | undefined;
  onForget: (key: SshHostKey) => void;
  onPin: (hop: HostKeyHop) => void;
}) {
  const keys = useSshHostKeys(hop.host);
  const exemptions = useSshHostKeyExemptions(hop.host);
  const refusals = useRefusedSshHostKeys(hop.host);
  const matching = (keys.data ?? []).filter((key) => key.port === hop.port);
  const exempt = (exemptions.data ?? []).some((entry) => entry.port === hop.port);
  const refused = (refusals.data ?? []).find((entry) => entry.port === hop.port);
  // Whether the hop is exempt or was refused is part of its state: unknown is
  // said as such, never shown as "not exempt" or "not refused".
  const statusError = exemptions.error ?? refusals.error;

  return (
    <section aria-label={`${hop.label} host keys`} className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-medium">
          {hop.label}{' '}
          <span className="font-mono text-muted-foreground">
            {hop.host}:{hop.port}
          </span>
          {exempt && (
            <Badge
              variant="outline"
              className="ml-2 border-amber-500/50 text-amber-600"
              title="Steps accept whatever key this host presents, and store it"
            >
              Exempt
            </Badge>
          )}
        </h3>
        <PermissionButton
          requires={{ method: 'POST', path: '/ssh-host-keys' }}
          size="sm"
          variant="outline"
          onClick={() => onPin(hop)}
        >
          <KeyRound className="mr-2 h-4 w-4" />
          Pin Key
        </PermissionButton>
      </div>
      {statusError && (
        <p role="alert" className="text-xs text-destructive">
          Could not load whether this host is exempt or was refused:{' '}
          {statusError instanceof Error ? statusError.message : 'unknown error'}
        </p>
      )}
      {keys.isLoading || exemptions.isLoading || refusals.isLoading ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : keys.error ? (
        <p role="alert" className="text-sm text-destructive">
          {keys.error instanceof Error ? keys.error.message : 'Failed to load the host keys'}
        </p>
      ) : matching.length === 0 ? (
        <p className="text-sm text-muted-foreground">{withoutAKey(mode)}</p>
      ) : (
        <ul className="divide-y divide-border rounded-md border border-border">
          {matching.map((key) => (
            <li key={key.id} className="flex flex-wrap items-center gap-3 px-3 py-2">
              <div className="min-w-0 flex-1">
                <p className="break-all font-mono text-xs">{key.fingerprint}</p>
                <p className="text-xs text-muted-foreground">
                  {key.key_type} · added {formatDateWithOffset(key.created_at)}
                  {key.created_by ? ` by ${key.created_by}` : ''}
                  {key.comment ? ` · ${key.comment}` : ''}
                </p>
              </div>
              <SourceBadge source={key.source} />
              <PermissionButton
                requires={{ method: 'DELETE', path: '/ssh-host-keys/{key_id}' }}
                size="sm"
                variant="ghost"
                className="text-destructive hover:text-destructive"
                aria-label={`Forget ${key.fingerprint} for ${hop.host}:${hop.port}`}
                onClick={() => onForget(key)}
              >
                <Trash2 className="mr-2 h-4 w-4" />
                Forget
              </PermissionButton>
            </li>
          ))}
        </ul>
      )}
      {refused && (
        <div
          role="status"
          className="flex flex-wrap items-center gap-3 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2"
        >
          <div className="min-w-0 flex-1">
            <p className="text-xs text-destructive">
              Refused {formatDateWithOffset(refused.refused_at)} for presenting another key
            </p>
            <p className="break-all font-mono text-xs">{refused.fingerprint}</p>
          </div>
          <HostKeyChangeActions
            refused={{
              host: refused.host,
              port: refused.port,
              fingerprint: refused.fingerprint,
              trusted: matching.map((key) => key.fingerprint),
            }}
          />
        </div>
      )}
    </section>
  );
}

export function DeviceHostKeysCard({ hops }: { hops: HostKeyHop[] }) {
  const policy = useSshHostKeyPolicy();
  const forget = useForgetSshHostKey();
  const mode = policy.data?.mode;
  const [pinning, setPinning] = useState<HostKeyHop | null>(null);
  const [forgetting, setForgetting] = useState<SshHostKey | null>(null);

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

  return (
    <Card data-testid="device-host-keys-card">
      <CardHeader>
        <CardTitle>SSH Host Keys</CardTitle>
        <p className="text-sm text-muted-foreground">
          The keys steps accept before they log in. A host that presents another key is refused.
          {mode ? ` Mode: ${sshHostKeyModeLabel(mode)}.` : ''}{' '}
          <Link className="text-primary underline" to="/settings/ssh-host-keys">
            All host keys
          </Link>
        </p>
      </CardHeader>
      <CardContent className="space-y-5">
        {hops.map((hop) => (
          <HopKeys
            key={`${hop.label}-${hop.host}-${hop.port}`}
            hop={hop}
            mode={mode}
            onForget={setForgetting}
            onPin={setPinning}
          />
        ))}
      </CardContent>

      <PinHostKeyDialog
        open={pinning !== null}
        onOpenChange={(open) => !open && setPinning(null)}
        host={pinning?.host}
        port={pinning?.port}
        fixedTarget
      />
      <ConfirmDialog
        open={forgetting !== null}
        onOpenChange={(open) => !open && setForgetting(null)}
        title="Forget Host Key"
        description={
          forgetting
            ? `Stop trusting ${forgetting.fingerprint} for ${forgetting.host}:${forgetting.port}. If it was the host’s last key: ${afterForgetting(mode)}`
            : ''
        }
        confirmLabel="Forget"
        variant="destructive"
        loading={forget.isPending}
        onConfirm={handleForget}
      />
    </Card>
  );
}
