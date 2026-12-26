// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * What the Installed Plugins page shows, derived from GET /settings/plugins:
 * one row per plugin with the types it adds, and what to do about a plugin
 * that is not simply loaded.
 */
import type {
  InstalledPluginGroup,
  InstalledPluginInfo,
  InstalledPluginTypeInfo,
} from '@/api/contract';

interface PluginKind {
  /** What the kind is for, shown beside its heading. */
  hint: string;
  /** Where its types are used, with the API route that page needs on open. */
  usedOn?: {
    label: string;
    to: string;
    requires: { method: string; path: string };
  };
}

const KINDS: Record<string, PluginKind> = {
  'hegemony.step_handlers': {
    hint: 'steps you can add to a flow',
    usedOn: {
      label: 'Open flows',
      to: '/flows',
      requires: { method: 'GET', path: '/flows' },
    },
  },
  'hegemony.inventory_plugins': {
    hint: 'sources that sync sites and devices',
    usedOn: {
      label: 'Open inventory providers',
      to: '/settings/inventory-providers',
      requires: { method: 'GET', path: '/inventory/providers' },
    },
  },
  'hegemony.notification_providers': {
    hint: 'ways to send notifications',
    usedOn: {
      label: 'Open notifications',
      to: '/notifications',
      requires: { method: 'GET', path: '/notifications/destinations' },
    },
  },
  'hegemony.secret_backends': {
    hint: 'places to keep secrets',
    usedOn: {
      label: 'Open secret backends',
      to: '/settings/backends',
      requires: { method: 'GET', path: '/settings/secrets-backends' },
    },
  },
  'hegemony.approval_providers': {
    hint: 'outside systems that can decide an approval',
  },
  'hegemony.audit_sinks': {
    hint: 'outside systems the audit log is streamed to',
    usedOn: {
      label: 'Open audit streaming',
      to: '/settings/audit-streaming',
      requires: { method: 'GET', path: '/settings/audit-sinks' },
    },
  },
  'hegemony.probes': { hint: 'checks that monitors run' },
  'hegemony.device_transports': { hint: 'how CLI steps reach devices' },
};

export interface PluginRow {
  /** Unique across groups: the same name can add both steps and approvals. */
  key: string;
  plugin: InstalledPluginInfo;
  group: string;
  groupLabel: string;
  groupHint?: string;
  /** Position of the group in the response, which is the display order. */
  groupRank: number;
  usedOn?: PluginKind['usedOn'];
  types: InstalledPluginTypeInfo[];
}

export function pluginRows(groups: InstalledPluginGroup[]): PluginRow[] {
  return groups.flatMap((group, groupRank) => {
    const kind = KINDS[group.group];
    const types = group.types ?? [];
    return group.plugins.map((plugin) => ({
      key: [group.group, plugin.name, plugin.distribution].filter(Boolean).join(':'),
      plugin,
      group: group.group,
      groupLabel: group.label,
      groupHint: kind?.hint,
      groupRank,
      usedOn: kind?.usedOn,
      // A plugin that failed partway keeps the types it had already added. Two
      // packages can share a name, though; then the types belong to the one that loaded.
      types:
        plugin.state === 'failed' &&
        group.plugins.some((other) => other.name === plugin.name && other.state !== 'failed')
          ? []
          : types.filter((type) => type.plugin === plugin.name),
    }));
  });
}

/** Whether the type matches a lower-case search text, by display name or id. */
export function typeMatches(type: InstalledPluginTypeInfo, query: string): boolean {
  return (
    type.display_name.toLowerCase().includes(query) || type.type_name.toLowerCase().includes(query)
  );
}

/** Whether the plugin, its package or anything it adds matches a lower-case search text. */
export function rowMatches(row: PluginRow, query: string): boolean {
  return (
    row.plugin.name.toLowerCase().includes(query) ||
    (row.plugin.distribution ?? '').toLowerCase().includes(query) ||
    row.types.some((type) => typeMatches(type, query))
  );
}

export interface PluginProblem {
  what: string;
  fix: string;
}

/** What is wrong with the plugin and how to put it right; null when it is loaded. */
export function pluginProblem(plugin: InstalledPluginInfo): PluginProblem | null {
  if (plugin.state === 'loaded') return null;
  if (plugin.state === 'failed') {
    return {
      what: plugin.load_error ?? 'It could not be loaded. Only platform admins can see the error.',
      fix: 'A restart alone will not fix this. Install a working version, with everything it depends on, for the API and the workers. Then restart both.',
    };
  }
  const running = plugin.loaded_version ? `version ${plugin.loaded_version}` : 'the old version';
  if (!plugin.loaded) {
    return {
      what: 'It was installed after the API started, so it is not running yet.',
      fix: 'Restart the API and the workers to load it.',
    };
  }
  if (!plugin.version) {
    return {
      what: `It was removed, but ${running} is still running.`,
      fix: 'Restart the API and the workers to finish removing it, or install it again to keep it.',
    };
  }
  return {
    what: `Version ${plugin.version} is installed, but ${running} is still running.`,
    fix: 'Restart the API and the workers to load the new version.',
  };
}
