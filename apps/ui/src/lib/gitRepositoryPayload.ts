// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { GitRepositoryCreate, GitRepositoryUpdate } from '@/api/contract';
import { apiDefaults } from '@/api/contract';

export type GitRepositoryAuthType = 'none' | 'https' | 'ssh';

/** Normalized form fields shared by the git-repository form page and dialog. */
export interface GitRepositoryFormFields {
  name: string;
  url: string;
  branch: string;
  authType: GitRepositoryAuthType;
  authSecretRef: string;
  sshKeyRef: string;
  syncStaleSeconds: number;
  allowInsecureUrl: boolean;
}

/**
 * Build the create/update request bodies from form fields.
 *
 * Both the git-repository form page and the dialog render the same fields and
 * must produce byte-identical payloads (auth-type clearing, the insecure opt-in,
 * …). Keeping the construction here means a new field is wired once, not twice.
 * The two components keep their own state and lifecycle (page navigation vs
 * modal open) — only this drift-prone mapping is shared.
 */
export function buildGitRepositoryCreatePayload(
  fields: GitRepositoryFormFields,
): GitRepositoryCreate {
  const authSecretRef = fields.authSecretRef.trim();
  const sshKeyRef = fields.sshKeyRef.trim();
  const payload: GitRepositoryCreate = {
    name: fields.name.trim(),
    url: fields.url.trim(),
    branch: fields.branch.trim() || apiDefaults.GitRepositoryCreate.branch,
    sync_stale_seconds: fields.syncStaleSeconds,
    allow_insecure_url: fields.allowInsecureUrl,
  };
  if (fields.authType === 'https' && authSecretRef) payload.auth_secret_ref = authSecretRef;
  if (fields.authType === 'ssh' && sshKeyRef) payload.ssh_key_secret_ref = sshKeyRef;
  return payload;
}

export function buildGitRepositoryUpdatePayload(
  fields: GitRepositoryFormFields,
): GitRepositoryUpdate {
  const authSecretRef = fields.authSecretRef.trim();
  const sshKeyRef = fields.sshKeyRef.trim();
  const payload: GitRepositoryUpdate = {
    name: fields.name.trim(),
    url: fields.url.trim(),
    branch: fields.branch.trim() || undefined,
    sync_stale_seconds: fields.syncStaleSeconds,
    allow_insecure_url: fields.allowInsecureUrl,
  };
  if (fields.authType === 'https') {
    if (authSecretRef) payload.auth_secret_ref = authSecretRef;
    payload.ssh_key_secret_ref = null;
  } else if (fields.authType === 'ssh') {
    payload.auth_secret_ref = null;
    if (sshKeyRef) payload.ssh_key_secret_ref = sshKeyRef;
  } else {
    payload.auth_secret_ref = null;
    payload.ssh_key_secret_ref = null;
  }
  return payload;
}
