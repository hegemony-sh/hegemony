// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * What a member can do about a host a step refused because its SSH key
 * changed: accept the key it presented, when the change was planned, or, as
 * an admin, exempt the host, so steps accept its later changes on their own.
 *
 * Accepting trusts only the key the host presented to the refused step: the
 * API keeps it, and nothing is accepted if the host presented another key
 * since. A host refused before it presented a key (strict mode, no trusted
 * key) can only be exempted. In strict mode only a member who may pin keys
 * accepts one, so the button is locked for the others.
 */
import { useState } from 'react';
import { toast } from 'sonner';

import {
  useAcceptSshHostKey,
  useExemptSshHost,
  useSshHostKeyPolicy,
} from '@/api/hooks/sshHostKeys';
import { usePermissions } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { PermissionButton } from '@/components/PermissionButton';

export interface RefusedHostKey {
  host: string;
  port: number;
  /** The fingerprint of the key the host presented, when it presented one. */
  fingerprint?: string | null;
  /** The fingerprints trusted when the host was refused, when known. */
  trusted?: string[];
}

const ACCEPT = { method: 'POST', path: '/ssh-host-keys/accept' };
const EXEMPT = { method: 'POST', path: '/ssh-host-keys/exemptions' };
const PIN = { method: 'POST', path: '/ssh-host-keys' };

/** The refused host an event's attributes name, with the key it presented when it did. */
export function refusedHostKeyFromAttrs(
  attrs: Record<string, unknown> | undefined,
): RefusedHostKey | null {
  if (!attrs) return null;
  const { host, port, presented_fingerprint: fingerprint, trusted_fingerprints: trusted } = attrs;
  if (typeof host !== 'string' || typeof port !== 'number') {
    return null;
  }
  return {
    host,
    port,
    fingerprint: typeof fingerprint === 'string' ? fingerprint : null,
    trusted: Array.isArray(trusted)
      ? trusted.filter((value): value is string => typeof value === 'string')
      : undefined,
  };
}

export function HostKeyChangeActions({
  refused,
  hideDenied = false,
}: {
  refused: RefusedHostKey;
  /** Leave out the actions the caller may not take, rather than show them locked. */
  hideDenied?: boolean;
}) {
  const { can } = usePermissions();
  const policy = useSshHostKeyPolicy();
  const accept = useAcceptSshHostKey();
  const exempt = useExemptSshHost();
  const [confirming, setConfirming] = useState<'accept' | 'exempt' | null>(null);
  const target = `${refused.host}:${refused.port}`;
  const { fingerprint } = refused;
  const mode = policy.data?.mode;
  // Until the mode is known, and in strict mode for a member who may not
  // pin keys, the API would refuse the acceptance: lock the button instead.
  const acceptBlocked = !mode
    ? policy.error
      ? 'The host key checking mode could not be loaded.'
      : 'Loading the host key checking mode…'
    : mode === 'strict' && !can(PIN.method, PIN.path)
      ? 'In strict mode, only a member who may pin keys accepts a new key.'
      : null;
  const showAccept =
    Boolean(fingerprint) && (!hideDenied || (can(ACCEPT.method, ACCEPT.path) && !acceptBlocked));
  const showExempt = !hideDenied || can(EXEMPT.method, EXEMPT.path);

  if (!showAccept && !showExempt) return null;

  const handleAccept = async () => {
    if (!fingerprint) return;
    try {
      await accept.mutateAsync({ host: refused.host, port: refused.port, fingerprint });
      toast.success(`Trusting ${fingerprint} for ${target}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to accept the key');
    } finally {
      setConfirming(null);
    }
  };

  const handleExempt = async () => {
    try {
      await exempt.mutateAsync({ host: refused.host, port: refused.port });
      toast.success(`${target} is exempt from the host key check`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to exempt the host');
    } finally {
      setConfirming(null);
    }
  };

  const replaced = refused.trusted?.length ? refused.trusted.join(', ') : 'the keys it had';

  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      {showAccept && (
        <PermissionButton
          requires={acceptBlocked ? undefined : ACCEPT}
          allowed={false}
          deniedReason={acceptBlocked ?? undefined}
          size="sm"
          variant="outline"
          aria-label={`Accept the new host key of ${target}`}
          onClick={() => setConfirming('accept')}
        >
          Accept New Key
        </PermissionButton>
      )}
      {showExempt && (
        <PermissionButton
          requires={EXEMPT}
          size="sm"
          variant="ghost"
          aria-label={`Exempt ${target} from the host key check`}
          onClick={() => setConfirming('exempt')}
        >
          Exempt Host
        </PermissionButton>
      )}
      <ConfirmDialog
        open={confirming === 'accept'}
        onOpenChange={(open) => !open && setConfirming(null)}
        title="Accept New Host Key"
        description={`Trust ${fingerprint} for ${target} in place of ${replaced}. Accept it only if you know the host’s key changed on purpose, for example because it was reinstalled or its keys were rotated. Otherwise a machine posing as the host may be presenting it.`}
        confirmLabel="Accept Key"
        loading={accept.isPending}
        onConfirm={handleAccept}
      />
      <ConfirmDialog
        open={confirming === 'exempt'}
        onOpenChange={(open) => !open && setConfirming(null)}
        title="Exempt Host from the Key Check"
        description={`Steps will accept whatever key ${target} presents, store it, and say so on the run. Use this for hosts that are rebuilt often, such as a lab’s, not for production devices.`}
        confirmLabel="Exempt Host"
        variant="destructive"
        loading={exempt.isPending}
        onConfirm={handleExempt}
      />
    </span>
  );
}
