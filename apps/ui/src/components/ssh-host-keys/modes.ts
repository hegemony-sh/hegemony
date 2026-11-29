// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** The checking modes and what each one means, in the words the pages use. */
import type { SshHostKeyMode } from '@/api/contract';

export const SSH_HOST_KEY_MODES: { value: SshHostKeyMode; label: string; description: string }[] = [
  {
    value: 'accept_new',
    label: 'Learn on first contact (default)',
    description:
      'The first step that connects to a host stores the key the host presents. Later connections accept only stored keys.',
  },
  {
    value: 'strict',
    label: 'Stored keys only',
    description:
      'Steps connect only to hosts with a pinned or stored key. Pin a host’s key before its first run.',
  },
  {
    value: 'off',
    label: 'Off (no check)',
    description:
      'Steps accept any host key and store nothing. Use this only for a short time, for example while a lab rebuilds its hosts.',
  },
];

export function sshHostKeyModeLabel(mode: SshHostKeyMode | undefined): string {
  return SSH_HOST_KEY_MODES.find((entry) => entry.value === mode)?.label ?? 'Unknown';
}

/** What happens on the next connection to a host once its last key is forgotten. */
export function afterForgetting(mode: SshHostKeyMode | undefined): string {
  if (mode === 'strict') {
    return 'Steps are refused for this host until a key is pinned.';
  }
  if (mode === 'off') {
    return 'Checks are off, so steps accept any key until they are switched on again.';
  }
  return 'The next step that connects trusts whatever key the host then presents. Check the new key on the host first if you can.';
}

/** What a host with no stored key means under `mode`. */
export function withoutAKey(mode: SshHostKeyMode | undefined): string {
  if (mode === 'strict') {
    return 'No key is stored. Steps are refused until a key is pinned.';
  }
  if (mode === 'off') {
    return 'No key is stored. Checks are off, so steps accept any key.';
  }
  return 'No key is stored yet. The next step that connects stores the key the host presents.';
}

/** `host:port`, as the API's messages name a host. */
export function hostTarget(host: string, port: number): string {
  return `${host}:${port}`;
}
