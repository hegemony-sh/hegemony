// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared helpers for rendering organization roles and membership sources.
 * Used by the Organizations, Org Members, and IdP Mappings admin pages.
 */
import { Badge } from '@/components/ui/badge';
import { badgeToneClass } from '@/lib/badge-tones';
import { cn } from '@/lib/utils';

export type OrgRole = 'admin' | 'editor' | 'operator' | 'approver' | 'auditor' | 'viewer';

/** Ordered strongest → weakest, matching the API's role precedence. */
export const ORG_ROLES: OrgRole[] = [
  'admin',
  'editor',
  'operator',
  'approver',
  'auditor',
  'viewer',
];

export const ORG_ROLE_DESCRIPTIONS: Record<OrgRole, string> = {
  admin: 'Full control of the organization, its members, and settings.',
  editor:
    'Build flows: edit and commit them, git sync, schedules, webhooks and Terraform state. Can also run them.',
  operator: 'Run flows and control runs; cannot change flows.',
  approver: 'Approve or reject pending approval requests.',
  auditor: 'Read-only plus audit-log access.',
  viewer: 'Read-only access to organization resources.',
};

export function roleBadgeClass(role: OrgRole): string {
  switch (role) {
    case 'admin':
      return badgeToneClass('red');
    case 'editor':
      return badgeToneClass('fuchsia');
    case 'operator':
      return badgeToneClass('violet');
    case 'approver':
      return badgeToneClass('amber');
    case 'auditor':
      return badgeToneClass('cyan');
    case 'viewer':
      return badgeToneClass('sky');
    default:
      return 'border-border bg-muted text-muted-foreground';
  }
}

export function RoleBadge({ role }: { role: OrgRole }) {
  return (
    <Badge
      variant="outline"
      className={cn(
        'h-6 rounded-md px-2 py-0 font-medium text-xs capitalize',
        roleBadgeClass(role),
      )}
    >
      {role}
    </Badge>
  );
}

export function MemberSourceBadge({ source }: { source: 'manual' | 'idp' }) {
  if (source === 'idp') {
    return (
      <Badge
        variant="outline"
        className={cn('h-6 rounded-md px-2 py-0 text-xs font-medium', badgeToneClass('emerald'))}
      >
        IdP
      </Badge>
    );
  }
  return (
    <Badge variant="secondary" className="h-6 rounded-md px-2 py-0 text-xs font-medium">
      Manual
    </Badge>
  );
}
