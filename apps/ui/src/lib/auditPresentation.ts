// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Presentation helpers for audit log entries: how an action, outcome, actor,
 * or authentication method reads on screen, and where the object of an entry
 * lives in the app.
 *
 * The vocabulary is the API's (`AuditAction`, `AuditOutcome`,
 * `AuditResourceType`, `AuditAuthMethod` in packages/core/enums.py); an
 * unknown value renders with a neutral fallback rather than breaking the page.
 */

type BadgeVariant = 'default' | 'secondary' | 'destructive' | 'outline';

/** Badge variant per audit action; covers the whole `AuditAction` vocabulary. */
export const ACTION_BADGE_VARIANT: Record<string, BadgeVariant> = {
  create: 'default',
  bulk_create: 'default',
  duplicate: 'default',
  upload: 'default',
  import: 'default',
  provision: 'default',
  restore: 'outline',
  update: 'secondary',
  annotate: 'secondary',
  rename: 'secondary',
  bulk_rename: 'secondary',
  move: 'secondary',
  commit: 'secondary',
  set_default: 'secondary',
  link_git: 'secondary',
  clear_git: 'secondary',
  update_git: 'secondary',
  detach_git: 'secondary',
  export: 'secondary',
  plan: 'secondary',
  apply: 'secondary',
  sync: 'secondary',
  test: 'outline',
  start: 'default',
  trigger: 'default',
  resume: 'default',
  pause: 'outline',
  cancel: 'destructive',
  resolve: 'secondary',
  request: 'outline',
  approve: 'default',
  reject: 'destructive',
  expire: 'outline',
  revoke: 'destructive',
  rotate: 'secondary',
  delete: 'destructive',
  soft_delete: 'destructive',
  permanent_delete: 'destructive',
  purge: 'destructive',
  prune: 'destructive',
  access: 'destructive',
  authenticate: 'destructive',
};

export const OUTCOME_BADGE_VARIANT: Record<string, BadgeVariant> = {
  success: 'default',
  failure: 'destructive',
  denied: 'destructive',
  conflict: 'destructive',
  attempt: 'outline',
};

export function actionBadgeVariant(action: string | null | undefined): BadgeVariant {
  return (action && ACTION_BADGE_VARIANT[action]) || 'outline';
}

export function outcomeBadgeVariant(outcome: string | null | undefined): BadgeVariant {
  return (outcome && OUTCOME_BADGE_VARIANT[outcome]) || 'outline';
}

const RESOURCE_TYPE_LABELS: Record<string, string> = {
  api_route: 'API route',
  config_exchange: 'Configuration exchange',
  flow_notification_subscription: 'Flow subscription',
  inventory_provider_config: 'Inventory provider',
  inventory_provider_inventory: 'Provider inventory',
  org_idp_mapping: 'IdP mapping',
  org_membership: 'Organization membership',
  personal_access_token: 'Access token',
  // Only on entries written before platform sync became export-only.
  platform_sync_destructive_authorization: 'Destructive authorization',
  tf_state: 'Terraform state',
  webhook_endpoint: 'Webhook',
};

/** "flow_attachment" → "Flow attachment"; known types get a hand-written label. */
export function humanizeResourceType(resourceType: string | null | undefined): string {
  if (!resourceType) return 'Unknown';
  const known = RESOURCE_TYPE_LABELS[resourceType];
  if (known) return known;
  const words = resourceType.replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** "soft_delete" → "Soft delete". */
export function humanizeAction(action: string | null | undefined): string {
  if (!action) return 'Unknown';
  const words = action.replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

const AUTH_METHOD_LABELS: Record<string, string> = {
  jwt: 'Identity provider',
  pat: 'Access token',
  run_token: 'Run step token',
  internal: 'Service token',
  system: 'System',
  dev_bypass: 'Dev bypass',
  public: 'Unauthenticated',
};

export function humanizeAuthMethod(method: string | null | undefined): string | null {
  if (!method) return null;
  return AUTH_METHOD_LABELS[method] ?? method;
}

/**
 * How the actor reads in a table cell. System actors are recorded as
 * `system:<kind>` and never carry a username of their own.
 */
export function actorLabel(entry: {
  actor_username: string | null;
  actor_sub: string | null;
}): string {
  const sub = entry.actor_sub ?? '';
  if (sub.startsWith('system:')) {
    const kind = sub.slice('system:'.length).replace(/_/g, ' ');
    return `System (${kind})`;
  }
  return entry.actor_username || entry.actor_sub || 'Unknown';
}

/** Actions after which the object no longer exists at its old address. */
const DESTRUCTIVE_ACTIONS = new Set(['delete', 'permanent_delete', 'purge', 'prune', 'revoke']);

/** App routes per resource type, keyed by the id the entry stores. */
const RESOURCE_ROUTES: Record<string, (id: string) => string> = {
  site: (id) => `/sites/${id}`,
  device: (id) => `/devices/${id}`,
  flow: (id) => `/flows/${id}`,
  run: (id) => `/runs/${id}`,
  schedule: (id) => `/schedules/${id}`,
  variable: (id) => `/variables/${id}`,
  secret: (id) => `/secrets/${id}`,
  secret_backend: (id) => `/settings/backends/${id}`,
  webhook_endpoint: (id) => `/webhooks/${id}`,
  notification_destination: (id) => `/notifications/${id}`,
  git_repository: (id) => `/git-repositories/${id}`,
  file_repository: (id) => `/settings/file-repositories/${id}`,
  stored_file: (id) => `/file-repositories/files/${id}`,
  organization: (id) => `/settings/organizations/${id}`,
  inventory_provider_config: (id) => `/settings/inventory-providers/${id}`,
  platform_sync_profile: (id) => `/settings/configuration-exchange/platform-git/${id}`,
};

/**
 * Where to link the object of an entry, or null when there is nowhere to go:
 * an unmapped type, no id, or an action after which the object is gone.
 */
export function resourceRoute(
  resourceType: string | null | undefined,
  resourceId: string | null | undefined,
  action: string | null | undefined,
): string | null {
  if (!resourceType || !resourceId) return null;
  if (action && DESTRUCTIVE_ACTIONS.has(action)) return null;
  const build = RESOURCE_ROUTES[resourceType];
  return build ? build(resourceId) : null;
}

/** Short org label for a table cell: the org's name, or a short id when unknown. */
export function shortId(id: string): string {
  return id.length > 8 ? `${id.slice(0, 8)}…` : id;
}
