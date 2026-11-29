// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Extensions in the web app: which are enabled, and the helpers that draw
 * their data-described pages.
 *
 * An extension ships no front-end code. It describes pages (a table, a
 * detail view, a form) and sidebar entries as data, served by
 * `GET /extensions` while it is enabled, and the pages here draw them. Every
 * API call a page makes is one of the extension's own declared routes; the
 * values that fill a route's `{name}` placeholders and query parameters come
 * by key from the row or loaded object first, then from the page's own URL
 * query parameters.
 */
import type { ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  Archive,
  Box,
  Boxes,
  Container,
  Database,
  File,
  Folder,
  Globe,
  HardDrive,
  Layers,
  List,
  Network,
  Package,
  Puzzle,
  Server,
  Shield,
  Tag,
  Wrench,
} from 'lucide-react';

import { listEnabledExtensions } from '@/api/client';
import type {
  ExtensionPageColumnRead,
  ExtensionPageLinkRead,
  ExtensionPageRead,
  ExtensionRead,
} from '@/api/contract';
import { CodeValue } from '@/components/CodeValue';
import { Badge } from '@/components/ui/badge';
import { formatBytes, formatDateWithOffset } from '@/lib/formatters';

export const ENABLED_EXTENSIONS_QUERY_KEY = ['extensions', 'enabled'] as const;

/** The extensions enabled on this platform; an empty list while loading or on error. */
export function useEnabledExtensions() {
  return useQuery({
    queryKey: ENABLED_EXTENSIONS_QUERY_KEY,
    queryFn: listEnabledExtensions,
    staleTime: 60 * 1000,
    retry: 1,
    refetchOnWindowFocus: false,
    select: (data): ExtensionRead[] => data.items,
  });
}

const MENU_ICONS: Record<string, typeof Puzzle> = {
  archive: Archive,
  box: Box,
  boxes: Boxes,
  container: Container,
  database: Database,
  file: File,
  folder: Folder,
  globe: Globe,
  'hard-drive': HardDrive,
  layers: Layers,
  list: List,
  network: Network,
  package: Package,
  puzzle: Puzzle,
  server: Server,
  shield: Shield,
  tag: Tag,
  wrench: Wrench,
};

/** The sidebar icon an extension's menu entry names (a puzzle piece for an unknown one). */
export function extensionMenuIcon(name: string, className = 'h-5 w-5 shrink-0'): ReactNode {
  const Icon = MENU_ICONS[name] ?? Puzzle;
  return <Icon className={className} />;
}

/** Where the web app draws an extension's page. */
export function extensionPageUrl(
  extensionId: string,
  pageId: string,
  params: Record<string, string> = {},
): string {
  const query = new URLSearchParams(params).toString();
  return `/x/${encodeURIComponent(extensionId)}/${encodeURIComponent(pageId)}${query ? `?${query}` : ''}`;
}

/** The value under `key` in a row or object; a dotted key walks into it. */
export function valueAt(source: unknown, key: string): unknown {
  let current: unknown = source;
  for (const part of key.split('.')) {
    if (current !== null && typeof current === 'object' && part in current) {
      // Semgrep FP: a read along the path; nothing is ever written through it.
      current = (current as Record<string, unknown>)[part]; // nosemgrep: prototype-pollution-loop
    } else {
      return undefined;
    }
  }
  return current;
}

/** A value read by key: from `source` (a row or object), else from `params`. */
export function lookupValue(
  key: string,
  source: unknown,
  params: URLSearchParams,
): string | undefined {
  const value = valueAt(source, key);
  if (value !== undefined && value !== null && typeof value !== 'object') {
    return String(value);
  }
  return params.get(key) ?? undefined;
}

/**
 * A value that fills exactly one path segment. An empty value, `.` or `..`
 * (which the browser resolves away, `%2e` included) or one holding a `/`
 * (which the API decodes before it matches a route) would reach a route other
 * than the declared one the caller's capabilities were checked against.
 */
function isSegmentValue(value: string): boolean {
  return value !== '' && value !== '.' && value !== '..' && !value.includes('/');
}

/**
 * Fill a route template's `{name}` placeholders, each value URL-encoded.
 * Returns null when a value is missing or cannot fill one segment, so the
 * caller can leave the button out.
 */
export function fillPath(
  template: string,
  source: unknown,
  params: URLSearchParams,
): string | null {
  let missing = false;
  const path = template.replace(/\{([^}:]+)(?::[^}]+)?\}/g, (_match, name: string) => {
    const value = lookupValue(name, source, params);
    if (value === undefined || !isSegmentValue(value)) {
      missing = true;
      return '';
    }
    return encodeURIComponent(value);
  });
  return missing ? null : path;
}

/** Build query parameters (parameter -> value key), leaving out the ones with no value. */
export function fillQuery(
  mapping: Record<string, string>,
  source: unknown,
  params: URLSearchParams,
): Record<string, string> {
  const query: Record<string, string> = {};
  for (const [parameter, key] of Object.entries(mapping)) {
    const value = lookupValue(key, source, params);
    if (value !== undefined) {
      query[parameter] = value;
    }
  }
  return query;
}

/**
 * The route a page needs: the GET route that loads a table or detail page,
 * the route a form sends to. The menu and links leave out a page whose route
 * the caller may not call, and the page itself refuses to draw.
 */
export function pageRequirement(page: ExtensionPageRead): { method: string; path: string } | null {
  if (page.kind === 'form') {
    return page.submit ? { method: page.submit.method, path: page.submit.path } : null;
  }
  return page.source ? { method: 'GET', path: page.source } : null;
}

/** Where a link leads: the target page with its URL query parameters filled by key. */
export function linkUrl(
  extensionId: string,
  link: ExtensionPageLinkRead,
  source: unknown,
  params: URLSearchParams,
): string {
  return extensionPageUrl(extensionId, link.page, fillQuery(link.params, source, params));
}

/** The value a condition's key names: from the row or object, else from the URL. */
function conditionValue(key: string, source: unknown, params: URLSearchParams): unknown {
  const value = valueAt(source, key);
  return value !== undefined ? value : (params.get(key) ?? undefined);
}

function isTruthy(value: unknown): boolean {
  if (value === undefined || value === null || value === false) return false;
  if (typeof value === 'number') return value !== 0;
  if (typeof value === 'string') return value !== '' && value !== 'false' && value !== '0';
  if (Array.isArray(value)) return value.length > 0;
  return true;
}

function asText(value: unknown): string {
  if (value === undefined || value === null) return '';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

/**
 * Whether one ``when`` condition holds: ``key`` (the value is true, a number
 * other than 0, a non-empty list, an object, or a text other than empty,
 * "false" and "0", since URL parameters are text), ``!key``, ``key=text`` or
 * ``key!=text``. The platform checked the syntax when it loaded the extension.
 */
export function conditionHolds(condition: string, source: unknown, params: URLSearchParams) {
  const comparison = /^([^!=]+)(!?=)(.*)$/.exec(condition);
  if (comparison) {
    const [, key, operator, text] = comparison;
    const equal = asText(conditionValue(key, source, params)) === text;
    return operator === '=' ? equal : !equal;
  }
  if (condition.startsWith('!')) {
    return !isTruthy(conditionValue(condition.slice(1), source, params));
  }
  return isTruthy(conditionValue(condition, source, params));
}

/** Whether every condition holds (an empty list always does). */
export function conditionsHold(
  when: readonly string[] | undefined,
  source: unknown,
  params: URLSearchParams,
): boolean {
  return (when ?? []).every((condition) => conditionHolds(condition, source, params));
}

/**
 * A column's value drawn in its declared format; a dash when there is none.
 * ``compact`` is for a table cell: a ``code`` value shows its digests short,
 * each with a button that copies it whole.
 */
export function formatColumnValue(
  column: ExtensionPageColumnRead,
  row: unknown,
  { compact = false }: { compact?: boolean } = {},
): ReactNode {
  const value = valueAt(row, column.key);
  if (value === undefined || value === null || value === '') {
    return <span className="text-muted-foreground">—</span>;
  }
  switch (column.format) {
    case 'bytes':
      return typeof value === 'number' ? formatBytes(value) : String(value);
    case 'datetime':
      return typeof value === 'string' ? formatDateWithOffset(value) : String(value);
    case 'number':
      return typeof value === 'number' ? value.toLocaleString() : String(value);
    case 'boolean':
      return value ? <Badge variant="success">Yes</Badge> : <Badge variant="outline">No</Badge>;
    case 'code':
      return <CodeValue text={stringify(value)} compact={compact} />;
    case 'badge':
      return <Badge variant="secondary">{stringify(value)}</Badge>;
    case 'progress': {
      const percent = typeof value === 'number' ? value : Number(value);
      if (!Number.isFinite(percent)) {
        return <span className="text-muted-foreground">—</span>;
      }
      const clamped = Math.min(100, Math.max(0, percent));
      return (
        <div className="flex min-w-24 items-center gap-2">
          <div
            className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted"
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(clamped)}
          >
            <div className="h-full bg-primary" style={{ width: `${clamped}%` }} />
          </div>
          <span className="text-xs tabular-nums text-muted-foreground">{Math.round(clamped)}%</span>
        </div>
      );
    }
    default:
      return stringify(value);
  }
}

function stringify(value: unknown): string {
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}
