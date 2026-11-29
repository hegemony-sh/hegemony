// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsExtensions - the installed extensions, and the switch for each.
 *
 * An extension is an optional feature shipped as its own Python package: API
 * routes, permissions, and pages the web app draws from data. Installing the
 * package is not enough; a platform admin switches it on here, for every
 * organization at once, with no restart. A refused extension (one the platform
 * will not run) shows why and has no switch until its package is fixed.
 *
 * Switching runs the extension's enable or disable hook first; when the hook
 * fails, the API answers 409 and the switch stays where it was, so the error
 * is shown and nothing else changes.
 */
import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Blocks } from 'lucide-react';
import { toast } from 'sonner';

import { listInstalledExtensions, setExtensionEnabled } from '@/api/client';
import type { ExtensionAdminRead } from '@/api/contract';
import { RequirePermission } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { EmptyState } from '@/components/EmptyState';
import { PermissionButton } from '@/components/PermissionButton';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent } from '@/components/ui/card';
import { PageHeader } from '@/layout/PageHeader';
import { ENABLED_EXTENSIONS_QUERY_KEY } from '@/lib/extensions';
import { formatDateWithOffset } from '@/lib/formatters';

const INSTALLED_EXTENSIONS_QUERY_KEY = ['extensions', 'installed'] as const;
const SWITCH_ROUTE = { method: 'PUT', path: '/settings/extensions/{extension_id}' };

function StateBadge({ extension }: { extension: ExtensionAdminRead }) {
  switch (extension.state) {
    case 'enabled':
      return <Badge variant="success">Enabled</Badge>;
    case 'refused':
      return <Badge variant="destructive">Refused</Badge>;
    default:
      return <Badge variant="secondary">Disabled</Badge>;
  }
}

function ExtensionRow({ extension }: { extension: ExtensionAdminRead }) {
  const queryClient = useQueryClient();
  const [confirmingDisable, setConfirmingDisable] = useState(false);
  const [switching, setSwitching] = useState(false);

  const setEnabled = async (enabled: boolean) => {
    setSwitching(true);
    try {
      await setExtensionEnabled(extension.id, enabled);
      toast.success(`${extension.name} ${enabled ? 'enabled' : 'disabled'}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to switch the extension');
      throw err;
    } finally {
      setSwitching(false);
      // Refetch either way: another admin may have switched it meanwhile.
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: INSTALLED_EXTENSIONS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: ENABLED_EXTENSIONS_QUERY_KEY }),
      ]);
    }
  };

  return (
    <div className="flex flex-wrap items-start gap-4 p-4" data-testid={`extension-${extension.id}`}>
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <p className="font-medium">{extension.name}</p>
          <code className="text-xs text-muted-foreground">{extension.id}</code>
          {extension.version && <Badge variant="outline">v{extension.version}</Badge>}
          <StateBadge extension={extension} />
        </div>
        {extension.description && (
          <p className="text-sm text-muted-foreground">{extension.description}</p>
        )}
        {extension.reason && (
          <p role="note" className="text-sm text-destructive">
            {extension.reason}
          </p>
        )}
        <p className="text-xs text-muted-foreground">
          {extension.distribution ?? 'unknown package'}
          {extension.updated_at && (
            <>
              {' · '}
              {extension.enabled ? 'Enabled' : 'Disabled'}
              {extension.updated_by ? ` by ${extension.updated_by}` : ''} on{' '}
              {formatDateWithOffset(extension.updated_at)}
            </>
          )}
        </p>
      </div>
      {extension.state !== 'refused' &&
        (extension.enabled ? (
          <PermissionButton
            requires={SWITCH_ROUTE}
            variant="outline"
            disabled={switching}
            onClick={() => setConfirmingDisable(true)}
          >
            Disable
          </PermissionButton>
        ) : (
          <PermissionButton
            requires={SWITCH_ROUTE}
            disabled={switching}
            onClick={() => {
              setEnabled(true).catch(() => {
                // Shown by setEnabled.
              });
            }}
          >
            {switching ? 'Enabling…' : 'Enable'}
          </PermissionButton>
        ))}
      <ConfirmDialog
        open={confirmingDisable}
        onOpenChange={setConfirmingDisable}
        title={`Disable ${extension.name}?`}
        description="Its pages leave the menu and its API answers 404 for everyone, in every organization, until it is enabled again."
        confirmLabel="Disable"
        variant="destructive"
        onConfirm={() => setEnabled(false)}
      />
    </div>
  );
}

function SettingsExtensionsContent() {
  const { data, isLoading, isError } = useQuery({
    queryKey: INSTALLED_EXTENSIONS_QUERY_KEY,
    queryFn: listInstalledExtensions,
  });
  const extensions = data?.items ?? [];

  return (
    <div className="space-y-6">
      <PageHeader title="Extensions" backTo={{ label: 'Settings', to: '/settings' }} />
      <p className="text-sm text-muted-foreground">
        Optional features installed as their own packages. Each brings its own pages, permissions
        and API routes, and does nothing until a platform admin enables it here. The switch applies
        to every organization at once.
      </p>

      {isError ? (
        <EmptyState
          icon={<Blocks className="h-8 w-8" />}
          title="Could not load the extensions"
          description="The installed-extensions endpoint is unavailable."
        />
      ) : isLoading ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : extensions.length === 0 ? (
        <EmptyState
          icon={<Blocks className="h-8 w-8" />}
          title="No extensions installed"
          description="Install an extension package in the API environment and restart the API to see it here."
        />
      ) : (
        <Card>
          <CardContent className="divide-y divide-border p-0">
            {extensions.map((extension) => (
              <ExtensionRow key={extension.id} extension={extension} />
            ))}
          </CardContent>
        </Card>
      )}
    </div>
  );
}

/**
 * Gate on the server-computed capability for GET /settings/extensions, so the
 * list never loads for a caller the backend would refuse. The switch buttons
 * are gated on their own route, which needs a platform admin.
 */
export default function SettingsExtensions() {
  return (
    <RequirePermission
      method="GET"
      path="/settings/extensions"
      message="You do not have permission to view the installed extensions."
    >
      <SettingsExtensionsContent />
    </RequirePermission>
  );
}
