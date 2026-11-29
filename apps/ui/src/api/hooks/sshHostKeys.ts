// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * React Query hooks for the organization's trusted SSH host keys.
 *
 * Backed by `/ssh-host-keys` (list, pin, forget), `/ssh-host-keys/refused` and
 * `/ssh-host-keys/accept` (the key a host was last refused for, and accepting
 * it), `/ssh-host-keys/exemptions` (hosts whose key may change) and
 * `/ssh-host-keys/policy` (the checking mode). Every write refreshes every
 * host-key query, so the settings page, a device's card and a run's events
 * stay in step.
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import {
  acceptSshHostKey,
  exemptSshHost,
  forgetSshHostKey,
  getSshHostKeyPolicy,
  listRefusedSshHostKeys,
  listSshHostKeyExemptions,
  listSshHostKeys,
  pinSshHostKey,
  unexemptSshHost,
  updateSshHostKeyPolicy,
} from '../client';

const SSH_HOST_KEYS = 'ssh-host-keys';

/** The trusted keys; with `host`, only that host's keys (any port). */
export function useSshHostKeys(host?: string, enabled = true) {
  return useQuery({
    queryKey: [SSH_HOST_KEYS, 'list', host ?? null],
    queryFn: () => listSshHostKeys(host),
    enabled,
  });
}

/** The last key each host was refused for; with `host`, only that host's. */
export function useRefusedSshHostKeys(host?: string, enabled = true) {
  return useQuery({
    queryKey: [SSH_HOST_KEYS, 'refused', host ?? null],
    queryFn: () => listRefusedSshHostKeys(host),
    enabled,
  });
}

/** The hosts whose key may change; with `host`, only that host's. */
export function useSshHostKeyExemptions(host?: string, enabled = true) {
  return useQuery({
    queryKey: [SSH_HOST_KEYS, 'exemptions', host ?? null],
    queryFn: () => listSshHostKeyExemptions(host),
    enabled,
  });
}

/** How the organization's steps check host keys. */
export function useSshHostKeyPolicy(enabled = true) {
  return useQuery({
    queryKey: [SSH_HOST_KEYS, 'policy'],
    queryFn: getSshHostKeyPolicy,
    enabled,
  });
}

function useInvalidatingMutation<TArgs, TResult>(mutationFn: (args: TArgs) => Promise<TResult>) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [SSH_HOST_KEYS] }),
  });
}

export function usePinSshHostKey() {
  return useInvalidatingMutation(pinSshHostKey);
}

export function useForgetSshHostKey() {
  return useInvalidatingMutation(forgetSshHostKey);
}

export function useUpdateSshHostKeyPolicy() {
  return useInvalidatingMutation(updateSshHostKeyPolicy);
}

export function useAcceptSshHostKey() {
  return useInvalidatingMutation(acceptSshHostKey);
}

export function useExemptSshHost() {
  return useInvalidatingMutation(exemptSshHost);
}

export function useUnexemptSshHost() {
  return useInvalidatingMutation(unexemptSshHost);
}
