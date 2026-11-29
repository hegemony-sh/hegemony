// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsPlatformConfiguration — every platform setting (the HEGEMONY_*
 * environment variables) for platform admins, with the editable ones
 * changeable here.
 *
 * Every setting is listed, editable or not, by section, with the value the
 * API process runs with and where that value came from. Secrets arrive from
 * the API already masked (value null, only `is_set`): there is nothing here to
 * reveal, by design. A setting that can only come from the environment is
 * marked as such, with the reason. An editable one opens a dialog that stores
 * a value in the database, where it wins over the environment variable, or
 * resets it. Export downloads every setting as a file, secrets left out.
 */
import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Download,
  EyeOff,
  LoaderCircle,
  Lock,
  Pencil,
  RefreshCw,
  Search,
  ShieldAlert,
  SlidersHorizontal,
} from 'lucide-react';
import { downloadPlatformConfigurationExport, getPlatformConfiguration } from '@/api/client';
import type { PlatformSettingGroup, PlatformSettingRead } from '@/api/contract';
import { PageHeader } from '@/layout/PageHeader';
import { usePermissions } from '@/auth';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import {
  EditPlatformSettingDialog,
  afterRestartValue,
  formatValue,
} from '@/components/platform-configuration/EditPlatformSettingDialog';

const ROUTE = '/settings/platform-configuration';
const MANAGE_ROUTE = '/settings/platform-configuration/{key}';

const SOURCE_LABEL: Record<PlatformSettingRead['source'], string> = {
  environment: 'Environment',
  env_file: '.env file',
  default: 'Default',
  database: 'Set in UI',
};

function SettingValue({ setting }: { setting: PlatformSettingRead }) {
  if (setting.secret) {
    return (
      <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
        <EyeOff className="h-3.5 w-3.5" aria-hidden />
        {setting.is_set ? 'Set (hidden)' : 'Not set'}
      </span>
    );
  }
  const text = formatValue(setting.value);
  const muted = setting.value === null || setting.value === '';
  return (
    <span className={`break-all font-mono text-xs ${muted ? 'text-muted-foreground' : ''}`}>
      {text}
    </span>
  );
}

function SettingRow({
  setting,
  canEdit,
  onEdit,
}: {
  setting: PlatformSettingRead;
  canEdit: boolean;
  onEdit: (setting: PlatformSettingRead) => void;
}) {
  const changed = setting.differs_from_default;
  const stored = setting.source === 'database';
  return (
    <tr className="border-t border-border align-top">
      <td className="px-3 py-2">
        <div className="break-all font-mono text-xs font-medium">{setting.env_var}</div>
        {setting.env_var_aliases && setting.env_var_aliases.length > 0 && (
          <div className="mt-0.5 break-all font-mono text-[11px] text-muted-foreground">
            also read: {setting.env_var_aliases.join(', ')}
          </div>
        )}
        {setting.description && (
          <p
            className="mt-1 line-clamp-2 max-w-prose text-xs text-muted-foreground"
            title={setting.description}
          >
            {setting.description}
          </p>
        )}
        <div className="mt-1 font-mono text-[11px] text-muted-foreground">{setting.type}</div>
      </td>
      <td className="px-3 py-2">
        <SettingValue setting={setting} />
        {setting.pending_restart && (
          <div className="mt-1 break-all text-[11px] text-warning">
            after restart:{' '}
            <span className="font-mono">{formatValue(afterRestartValue(setting))}</span>
          </div>
        )}
        {stored && !setting.secret && (
          <div className="mt-1 break-all text-[11px] text-muted-foreground">
            environment: <span className="font-mono">{formatValue(setting.environment_value)}</span>
          </div>
        )}
        {changed && !setting.secret && (
          <div className="mt-1 break-all text-[11px] text-muted-foreground">
            default: <span className="font-mono">{formatValue(setting.default)}</span>
          </div>
        )}
      </td>
      <td className="px-3 py-2">
        <Badge
          variant={setting.source !== 'default' ? 'default' : 'secondary'}
          title={
            stored
              ? [setting.updated_by, setting.updated_at].filter(Boolean).join(', ') || undefined
              : (setting.source_env_var ?? undefined)
          }
        >
          {SOURCE_LABEL[setting.source]}
        </Badge>
      </td>
      <td className="px-3 py-2">
        <div className="flex flex-wrap gap-1">
          {setting.editable ? (
            <Badge variant="outline">Editable</Badge>
          ) : (
            <Badge
              variant="secondary"
              className="gap-1"
              title={setting.env_only_reason ?? undefined}
            >
              <Lock className="h-3 w-3" aria-hidden />
              Environment only
            </Badge>
          )}
          {setting.secret && (
            <Badge variant="secondary" className="gap-1">
              <EyeOff className="h-3 w-3" aria-hidden />
              Secret
            </Badge>
          )}
          {setting.security_sensitive && (
            <Badge variant="warning" className="gap-1">
              <ShieldAlert className="h-3 w-3" aria-hidden />
              Security
            </Badge>
          )}
          {setting.editable && setting.restart_required && (
            <Badge
              variant="secondary"
              className="gap-1"
              title="Read when a process starts: a change applies after a restart."
            >
              <RefreshCw className="h-3 w-3" aria-hidden />
              Restart needed
            </Badge>
          )}
        </div>
        {setting.editable && canEdit && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="mt-2 h-7 gap-1 px-2 text-xs"
            onClick={() => onEdit(setting)}
            aria-label={`Change ${setting.env_var}`}
          >
            <Pencil className="h-3 w-3" aria-hidden />
            Change
          </Button>
        )}
        {!setting.editable && setting.env_only_reason && (
          <p className="mt-1 max-w-56 text-[11px] text-muted-foreground">
            {setting.env_only_reason}
          </p>
        )}
      </td>
    </tr>
  );
}

function matches(setting: PlatformSettingRead, needle: string): boolean {
  if (!needle) return true;
  const haystack = [
    setting.env_var,
    setting.key,
    setting.description ?? '',
    ...(setting.env_var_aliases ?? []),
    setting.secret ? '' : formatValue(setting.value),
  ]
    .join(' ')
    .toLowerCase();
  return haystack.includes(needle);
}

function filterGroups(
  groups: PlatformSettingGroup[],
  needle: string,
  onlyChanged: boolean,
): PlatformSettingGroup[] {
  return (
    groups
      .map((group) => ({
        ...group,
        settings: group.settings.filter(
          (setting) => matches(setting, needle) && (!onlyChanged || setting.differs_from_default),
        ),
      }))
      // A section that cannot list its settings keeps its note while nothing filters.
      .filter((group) => group.settings.length > 0 || (!!group.note && !needle && !onlyChanged))
  );
}

export default function SettingsPlatformConfiguration() {
  const queryClient = useQueryClient();
  const { can, isLoading: permissionsLoading, isError: permissionsFailed } = usePermissions();
  // can() allows an unknown route while capabilities load or after they fail;
  // fetch only once they have loaded and say so.
  const allowed = !permissionsLoading && !permissionsFailed && can('GET', ROUTE);
  const canEdit = allowed && can('PUT', MANAGE_ROUTE);
  const [search, setSearch] = useState('');
  const [onlyChanged, setOnlyChanged] = useState(false);
  const [editing, setEditing] = useState<PlatformSettingRead | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);

  const runExport = async () => {
    setExporting(true);
    setExportError(null);
    try {
      await downloadPlatformConfigurationExport();
    } catch (exc) {
      setExportError(exc instanceof Error ? exc.message : 'Export failed');
    } finally {
      setExporting(false);
    }
  };

  const { data, isLoading, isError, error, refetch, isFetching } = useQuery({
    queryKey: ['settings', 'platform-configuration'],
    queryFn: getPlatformConfiguration,
    enabled: allowed,
    staleTime: 15_000,
  });

  const groups = useMemo(
    () => filterGroups(data?.groups ?? [], search.trim().toLowerCase(), onlyChanged),
    [data, search, onlyChanged],
  );
  const total = useMemo(
    () => (data?.groups ?? []).reduce((sum, group) => sum + group.settings.length, 0),
    [data],
  );
  const shown = groups.reduce((sum, group) => sum + group.settings.length, 0);

  if (permissionsFailed) {
    return (
      <div>
        <PageHeader
          title="Platform Configuration"
          backTo={{ label: 'Settings', to: '/settings' }}
        />
        <Card>
          <CardContent className="py-8 text-center">
            <p className="text-sm text-destructive">Could not check your permissions.</p>
            <Button
              type="button"
              variant="link"
              size="sm"
              onClick={() => queryClient.refetchQueries({ queryKey: ['auth', 'capabilities'] })}
              className="mt-3 h-auto p-0 text-sm"
            >
              Retry
            </Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  if (!permissionsLoading && !allowed) {
    return (
      <PermissionDenied message="Only a platform admin can view the platform configuration." />
    );
  }

  return (
    <div>
      <PageHeader title="Platform Configuration" backTo={{ label: 'Settings', to: '/settings' }}>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={!allowed || exporting}
          onClick={runExport}
        >
          {exporting ? (
            <LoaderCircle className="mr-1 h-4 w-4 animate-spin" />
          ) : (
            <Download className="mr-1 h-4 w-4" />
          )}
          Export
        </Button>
      </PageHeader>

      <p className="mb-4 max-w-3xl text-sm text-muted-foreground">
        Every platform setting, with the value the API process runs with and where it came from. A
        value changed here is stored in the database and wins over the environment variable in every
        process, within seconds; settings marked <em>Restart needed</em> apply after a restart.
        Secrets are always hidden and cannot be revealed or changed here.
      </p>
      {exportError && (
        <p role="alert" className="mb-4 text-sm text-destructive">
          {exportError}
        </p>
      )}

      {isLoading || permissionsLoading ? (
        <div className="flex items-center justify-center py-12 text-muted-foreground">
          <LoaderCircle className="mr-2 h-4 w-4 animate-spin" />
          Loading…
        </div>
      ) : isError ? (
        <Card>
          <CardContent className="py-8 text-center">
            <p className="text-sm text-destructive">
              {error instanceof Error ? error.message : 'Failed to load the platform configuration'}
            </p>
            <Button
              type="button"
              variant="link"
              size="sm"
              onClick={() => refetch()}
              className="mt-3 h-auto p-0 text-sm"
            >
              Retry
            </Button>
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-6">
          <div className="flex flex-wrap items-center gap-4">
            <div className="relative w-full max-w-sm">
              <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
              <Input
                type="search"
                placeholder="Search settings"
                aria-label="Search settings"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                className="pl-8"
              />
            </div>
            <div className="flex items-center gap-2">
              <Checkbox
                id="platform-config-only-changed"
                checked={onlyChanged}
                onCheckedChange={(checked) => setOnlyChanged(checked === true)}
              />
              <Label htmlFor="platform-config-only-changed" className="text-sm font-normal">
                Only values not at their default
              </Label>
            </div>
            <span className="ml-auto font-mono text-xs text-muted-foreground">
              {isFetching && <LoaderCircle className="mr-1 inline h-3.5 w-3.5 animate-spin" />}
              {shown} of {total}
            </span>
          </div>

          {groups.length === 0 ? (
            <p className="text-sm text-muted-foreground">No setting matches.</p>
          ) : (
            groups.map((group) => (
              <Card key={group.id}>
                <CardHeader>
                  <CardTitle className="flex items-center gap-2 text-base">
                    <SlidersHorizontal className="h-4 w-4 text-muted-foreground" />
                    {group.title}
                    <span className="ml-auto font-mono text-xs text-muted-foreground">
                      {group.settings.length}
                    </span>
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  {group.note && <p className="text-sm text-muted-foreground">{group.note}</p>}
                  {group.settings.length > 0 && (
                    <div className="overflow-x-auto rounded border border-border">
                      <table className="w-full text-sm">
                        <thead className="bg-muted/50 text-left text-xs uppercase tracking-wider text-muted-foreground">
                          <tr>
                            <th className="w-[45%] px-3 py-2 font-medium">Setting</th>
                            <th className="w-[25%] px-3 py-2 font-medium">Value</th>
                            <th className="px-3 py-2 font-medium">Source</th>
                            <th className="px-3 py-2 font-medium">Status</th>
                          </tr>
                        </thead>
                        <tbody>
                          {group.settings.map((setting) => (
                            <SettingRow
                              key={setting.key}
                              setting={setting}
                              canEdit={canEdit}
                              onEdit={setEditing}
                            />
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </CardContent>
              </Card>
            ))
          )}
        </div>
      )}
      <EditPlatformSettingDialog setting={editing} onClose={() => setEditing(null)} />
    </div>
  );
}
