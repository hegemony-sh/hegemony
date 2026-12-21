// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Settings Hub — Tile-based landing page for the settings sub-sections,
 * grouped into sections (see ``groups``).
 *
 * Open to every signed-in user: each tile names the API route its page needs
 * on open, and shows only when the caller may call that route in the active
 * organization (the same server-computed capabilities PermissionButton uses).
 * A viewer therefore sees the read-only pages their role grants, an
 * organization admin the organization-scoped ones, a platform admin all.
 */
import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import {
  Activity,
  BadgeCheck,
  Blocks,
  BookOpen,
  Boxes,
  Building2,
  Container,
  ExternalLink,
  GitBranch,
  HardDrive,
  History,
  Key,
  KeyRound,
  Puzzle,
  Shield,
  ShieldCheck,
  RadioTower,
  SlidersHorizontal,
  UserCog,
  Variable as VariableIcon,
} from 'lucide-react';
import { Loader2 } from 'lucide-react';
import { PageHeader } from '../layout/PageHeader';
import { GlobalBadge } from '../components/ScopeBadge';
import { useAuth, usePermissions } from '@/auth';
import { EmptyState } from '@/components/EmptyState';
import { Card, CardHeader, CardTitle, CardDescription } from '@/components/ui/card';

interface SettingsTile {
  title: string;
  description: string;
  icon: ReactNode;
  /**
   * True for tiles a non-platform (org-scoped) admin may use. Only consulted
   * when the capability lookup is unavailable: then the hub falls back to
   * the role-based rule (admins only; platform infrastructure hidden from
   * organization admins). Defaults to false.
   */
  orgAdminVisible?: boolean;
  /** The hub section the tile is listed under. */
  group: SettingsGroupId;
}

type SettingsGroupId = 'org' | 'connections' | 'platform' | 'tools';

/**
 * Hub sections, in display order. Only the Platform section is global: every
 * tile in it is shared by all organizations, so the section heading carries the
 * one Global badge. Org-scoped and mixed pages (File Repositories,
 * Configuration Exchange, Audit Log, ...) sit in the other sections unbadged.
 */
const groups: { id: SettingsGroupId; title: string; description: string; global?: boolean }[] = [
  {
    id: 'org',
    title: 'Organization & access',
    description:
      'Organizations and their members, API access, the audit trail, and configuration import and export.',
  },
  {
    id: 'connections',
    title: 'Connections & trust',
    description:
      'What steps in this organization use to reach outside systems, and which hosts and certificates they trust.',
  },
  {
    id: 'platform',
    title: 'Platform',
    description: 'Settings shared by every organization on the platform.',
    global: true,
  },
  {
    id: 'tools',
    title: 'Tools',
    description: 'Open in a new tab.',
  },
];

interface InternalSettingsTile extends SettingsTile {
  to: string;
  /**
   * The API route the page loads on open. The tile is shown only when the
   * caller may call it in the active organization, so nobody is led to a
   * page that answers 403.
   */
  requires: { method: string; path: string };
  /**
   * The page manages organizations and lists nothing for anyone else, so the
   * tile also needs the caller to administer at least one organization (the
   * route itself, ``GET /orgs``, is open to every signed-in user).
   */
  requiresOrgAdmin?: boolean;
}

interface ExternalSettingsTile extends SettingsTile {
  href: string;
  external: true;
}

type SettingsTileItem = InternalSettingsTile | ExternalSettingsTile;

const tiles: InternalSettingsTile[] = [
  {
    title: 'Organizations',
    group: 'org',
    description:
      'Manage organizations (tenants), their members and per-org roles, and IdP group-claim mappings for Azure AD, Okta, or Keycloak-local users.',
    icon: <Building2 className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/organizations',
    requires: { method: 'GET', path: '/orgs' },
    requiresOrgAdmin: true,
    orgAdminVisible: true,
  },
  {
    title: 'Secret Backends',
    group: 'platform',
    description:
      'Configure backends for storing and retrieving secrets (e.g., OpenBao, HashiCorp Vault).',
    icon: <Key className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/backends',
    requires: { method: 'GET', path: '/settings/secrets-backends' },
  },
  {
    title: 'Permissions',
    group: 'platform',
    description:
      'Allocate RBAC actions (resource:verb) to roles, and pin individual API routes with per-route overrides.',
    icon: <Shield className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/permissions',
    requires: { method: 'GET', path: '/settings/permissions' },
  },
  {
    title: 'API Tokens',
    group: 'org',
    description:
      'Issue and revoke Personal Access Tokens for human and script API access. Tokens are admin-only and shown exactly once.',
    icon: <KeyRound className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/api-tokens',
    requires: { method: 'GET', path: '/api-tokens' },
  },
  {
    title: 'Registry Credentials',
    group: 'connections',
    description:
      'Logins for external container registries (ghcr.io, Docker Hub, a company registry). Container steps pull private images with them automatically.',
    icon: <Container className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/registry-credentials',
    requires: { method: 'GET', path: '/registry-credentials' },
    orgAdminVisible: true,
  },
  {
    title: 'SSH Host Keys',
    group: 'connections',
    description:
      'The SSH host keys steps trust for devices and jump hosts, and how they check them: learn on first contact, stored keys only, or off.',
    icon: <ShieldCheck className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/ssh-host-keys',
    requires: { method: 'GET', path: '/ssh-host-keys' },
    orgAdminVisible: true,
  },
  {
    title: 'Trusted CAs',
    group: 'connections',
    description:
      'CA certificates steps trust for TLS beyond the public authorities, such as a private or lab PKI. TLS and HTTP checks, HTTP requests and NetBox steps use them.',
    icon: <BadgeCheck className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/trusted-cas',
    requires: { method: 'GET', path: '/trusted-cas' },
    orgAdminVisible: true,
  },
  {
    title: 'Platform Configuration',
    group: 'platform',
    description:
      'Every platform setting with its value and where it comes from. Secrets stay hidden; settings that can only come from the environment are marked.',
    icon: <SlidersHorizontal className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/platform-configuration',
    requires: { method: 'GET', path: '/settings/platform-configuration' },
  },
  {
    title: 'Environment Variables',
    group: 'platform',
    description:
      'Browse environment variable names visible to the API and worker processes. Names only — values are never exposed.',
    icon: <VariableIcon className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/environment-variables',
    requires: { method: 'GET', path: '/settings/environment-variables' },
  },
  {
    title: 'Maintenance Jobs',
    group: 'platform',
    description:
      'Monitor internal scheduler-owned maintenance jobs, including last run, next run, and health state.',
    icon: <Activity className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/maintenance',
    requires: { method: 'GET', path: '/settings/maintenance/jobs' },
  },
  {
    title: 'Audit Streaming',
    group: 'platform',
    description:
      'Stream every audit entry, in order, to a SIEM or log collector such as Splunk, Elastic or a syslog server, and watch each destination keep up.',
    icon: <RadioTower className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/audit-streaming',
    requires: { method: 'GET', path: '/settings/audit-sinks' },
  },
  {
    // Organization-scoped: auditors, operators, editors and admins of the active
    // organization read its entries; only a platform admin sees every
    // organization's and runs the retention cleanup.
    title: 'Audit Log',
    group: 'org',
    description:
      "Review the active organization's audit entries and inspect resource diffs; platform admins see every organization and run retention cleanup.",
    icon: <History className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/audit-log',
    requires: { method: 'GET', path: '/audit-logs' },
    orgAdminVisible: true,
  },
  {
    title: 'Inventory Providers',
    group: 'connections',
    description: 'Configure external inventory providers and test connectivity.',
    icon: <Boxes className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/inventory-providers',
    requires: { method: 'GET', path: '/inventory/providers' },
  },
  {
    title: 'Installed Plugins',
    group: 'platform',
    description:
      'View installed plugin wheels and every registered type — inventory providers, notification transports, and secret backends — with their configuration fields.',
    icon: <Puzzle className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/plugins',
    requires: { method: 'GET', path: '/settings/plugins' },
  },
  {
    title: 'Extensions',
    group: 'platform',
    description:
      'See the installed extensions, optional features with their own pages and permissions, and switch each on or off for the whole platform.',
    icon: <Blocks className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/extensions',
    requires: { method: 'GET', path: '/settings/extensions' },
  },
  {
    title: 'Configuration Exchange',
    group: 'org',
    description:
      'Import and export configuration as YAML, export the platform to Git on a schedule, see flows linked to Git, and review every operation.',
    icon: <GitBranch className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/configuration-exchange',
    requires: { method: 'GET', path: '/config-exchange/schema' },
  },
  {
    title: 'File Repositories',
    group: 'connections',
    description:
      'Manage file repository configuration while keeping file browsing and file selection on the File Repositories page.',
    icon: <HardDrive className="h-6 w-6 shrink-0 text-muted-foreground" />,
    to: '/settings/file-repositories',
    requires: { method: 'GET', path: '/file-repositories' },
  },
];

function isExternalTile(tile: SettingsTileItem): tile is ExternalSettingsTile {
  return 'external' in tile;
}

export default function Settings() {
  const { hasRole, isPlatformAdmin, orgs, keycloakManagementUrl } = useAuth();
  const { can, isLoading, isError } = usePermissions();

  // Capabilities load once and cache; avoid flashing every tile (can() fails
  // open without data) at a caller who may open only a few.
  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-16" role="status" aria-label="Loading">
        <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-hidden="true" />
      </div>
    );
  }

  const isAdmin = hasRole('admin');
  const administersAnOrg = isPlatformAdmin || orgs.some((org) => org.role === 'admin');
  const apiDocsTile: ExternalSettingsTile = {
    title: 'API Docs (Swagger UI)',
    description: 'Open the interactive OpenAPI / Swagger UI for the Hegemony API in a new tab.',
    icon: <BookOpen className="h-6 w-6 shrink-0 text-muted-foreground" />,
    href: '/api/docs',
    external: true,
    group: 'tools',
  };

  const allTiles: SettingsTileItem[] = keycloakManagementUrl
    ? [
        ...tiles,
        apiDocsTile,
        {
          title: 'Keycloak Management',
          description:
            'Open the Keycloak admin login in a new window to manage realms, users, groups, and clients.',
          icon: <UserCog className="h-6 w-6 shrink-0 text-muted-foreground" />,
          href: keycloakManagementUrl,
          external: true,
          group: 'tools',
        },
      ]
    : [...tiles, apiDocsTile];

  const settingsTiles = allTiles.filter((tile) => {
    // The external links carry no API route of their own: admins only.
    if (isExternalTile(tile)) return isAdmin;
    if (isError) {
      // No capability data: fall back to the role rule. Platform infrastructure
      // (everything but the org-admin-visible tiles) requires the realm
      // `admin` role on the backend; hide it from org admins.
      return isAdmin && (isPlatformAdmin || Boolean(tile.orgAdminVisible));
    }
    if (tile.requiresOrgAdmin && !administersAnOrg) return false;
    return can(tile.requires.method, tile.requires.path);
  });

  const renderTile = (tile: SettingsTileItem) => {
    const card = (
      <Card className="h-full transition-colors hover:border-primary/40 hover:bg-accent/50">
        <CardHeader>
          <div className="flex items-center gap-3">
            {tile.icon}
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <CardTitle className="text-base">{tile.title}</CardTitle>
                {isExternalTile(tile) && (
                  <ExternalLink aria-hidden="true" className="h-3.5 w-3.5 text-muted-foreground" />
                )}
              </div>
              <CardDescription className="mt-1 text-xs">{tile.description}</CardDescription>
            </div>
          </div>
        </CardHeader>
      </Card>
    );

    if (isExternalTile(tile)) {
      return (
        <a
          key={tile.href}
          href={tile.href}
          target="_blank"
          rel="noopener noreferrer"
          className="no-underline"
        >
          {card}
        </a>
      );
    }

    return (
      <Link key={tile.to} to={tile.to} className="no-underline">
        {card}
      </Link>
    );
  };

  return (
    <div>
      <PageHeader title="Settings" />

      {settingsTiles.length === 0 && (
        <EmptyState
          title="No settings pages for your role"
          description="None of the settings pages are open to your role in this organization."
        />
      )}

      <div className="space-y-8">
        {groups.map((group) => {
          const groupTiles = settingsTiles.filter((tile) => tile.group === group.id);
          if (groupTiles.length === 0) return null;
          return (
            <section key={group.id} aria-labelledby={`settings-group-${group.id}`}>
              <div className="mb-3 border-b border-border pb-2">
                <div className="flex items-center gap-2">
                  <h2 id={`settings-group-${group.id}`} className="text-lg font-semibold">
                    {group.title}
                  </h2>
                  {group.global && <GlobalBadge className="h-5 px-1.5 text-[10px]" />}
                </div>
                <p className="text-sm text-muted-foreground">{group.description}</p>
              </div>
              <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
                {groupTiles.map(renderTile)}
              </div>
            </section>
          );
        })}
      </div>
    </div>
  );
}
