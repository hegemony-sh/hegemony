// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A Button that renders as a disabled, lock-badged control with an
 * explanatory tooltip when the caller lacks permission — so create/mutate
 * actions read as "locked" up front instead of failing only on submit.
 *
 * Prefer the RBAC-driven form: pass `requires={{ method, path }}` and the
 * button resolves the caller's actual capability (and the required policy for
 * the tooltip) from `/auth/capabilities`. Hardcoded role names are never
 * needed. `allowed` is kept as an escape hatch for non-route gating.
 */
import * as React from 'react';
import { Lock } from 'lucide-react';
import { usePermissions } from '@/auth';
import { Button } from '@/components/ui/button';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';

type ButtonProps = React.ComponentProps<typeof Button>;

interface PermissionButtonProps extends ButtonProps {
  /** The API route this action calls; resolves the real RBAC decision. */
  requires?: { method: string; path: string };
  /** Explicit allow flag, used only when `requires` is not given. */
  allowed?: boolean;
  /** Override the tooltip shown when disabled. */
  deniedReason?: string;
}

/**
 * Why an action is unavailable, given the policy the route resolves to.
 *
 * Only the role policies name a role the caller could be granted, and which
 * role depends on the route's scope: an organization membership role on an
 * org-scoped route, a platform-wide role (granted in the identity provider,
 * not by any membership) on a platform-scoped one — an organization admin
 * refused on a platform route must not be told to get a role they hold. The
 * target-org policies name a membership instead (`org_member` is any
 * membership, `org_admin` the `admin` one), `disabled` is a kill switch an
 * administrator set, and the structural policies are not grants at all — so
 * none of them may be rendered as "requires the X role".
 */
function deniedReasonForPolicy(
  policy: string | undefined,
  scope: 'org' | 'platform' | undefined,
): string {
  switch (policy) {
    case 'viewer':
    case 'auditor':
    case 'operator':
    case 'editor':
    case 'approver':
    case 'admin':
      return scope === 'platform'
        ? `Requires the platform-wide “${policy}” role; organization roles do not apply here.`
        : `Requires the “${policy}” role in this organization.`;
    case 'org_member':
      return 'Requires membership in this organization.';
    case 'org_admin':
      return 'Requires the “admin” membership role in this organization.';
    case 'disabled':
      return 'An administrator has disabled this action.';
    default:
      // public/authenticated never deny an authenticated caller;
      // service/custom are not grants; an unknown name says nothing useful.
      return 'You do not have permission for this action.';
  }
}

export function PermissionButton({
  requires,
  allowed,
  deniedReason,
  children,
  className,
  onClick,
  ...props
}: PermissionButtonProps) {
  const { can, requiredPolicy, requiredScope, isLoading } = usePermissions();

  // While capabilities load, can() has no data and would fail open; keep
  // route-gated actions disabled until the real decision is available.
  if (requires && isLoading) {
    return (
      <Button {...props} disabled className={className}>
        {children}
      </Button>
    );
  }

  let isAllowed: boolean;
  let reason: string;
  if (requires) {
    isAllowed = can(requires.method, requires.path);
    const policy = requiredPolicy(requires.method, requires.path);
    const scope = requiredScope(requires.method, requires.path);
    reason = deniedReason ?? deniedReasonForPolicy(policy, scope);
  } else {
    isAllowed = allowed ?? true;
    reason = deniedReason ?? 'You do not have permission for this action.';
  }

  if (isAllowed) {
    return (
      <Button className={className} onClick={onClick} {...props}>
        {children}
      </Button>
    );
  }

  return (
    <Tooltip delayDuration={0}>
      {/* A disabled button swallows pointer events, so wrap it in a span that
          receives hover and drives the tooltip. */}
      <TooltipTrigger asChild>
        <span className="inline-flex cursor-not-allowed">
          <Button {...props} disabled aria-disabled className={cn('gap-2', className)}>
            <Lock className="h-4 w-4" />
            {children}
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent>{reason}</TooltipContent>
    </Tooltip>
  );
}
