// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ProviderConfigView - a provider's redacted configuration as readable sections.
 *
 * The shape belongs to the provider plugin, so it is rendered generically rather
 * than interpreted: top-level scalars become one "General" list, each nested
 * object its own section, and a secret reference shows as a reference, never a
 * value. The raw JSON stays one click away.
 */

import { useState, type ReactNode } from 'react';
import { KeyRound } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { formatBytes, formatDuration } from '@/lib/formatters';

type Json = string | number | boolean | null | Json[] | { [key: string]: Json };

const SECRET_REF = /^\{\{\s*secret\(\s*'([^']+)'\s*\)\s*\}\}$/;

function humanize(key: string): string {
  const words = key.replace(/[._]/g, ' ').trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function isObject(value: Json): value is { [key: string]: Json } {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

/** Nested keys flattened to dotted paths, so a section is one flat list. */
function flatten(value: { [key: string]: Json }, prefix = ''): Array<[string, Json]> {
  return Object.entries(value).flatMap(([key, item]): Array<[string, Json]> => {
    const path = prefix ? `${prefix}.${key}` : key;
    return isObject(item) && Object.keys(item).length > 0 ? flatten(item, path) : [[path, item]];
  });
}

/** An identifier-like string (a field path, a slug) reads best in monospace. */
function isIdentifier(value: string): boolean {
  return /^[\w.:-]+$/.test(value) && /[._]/.test(value);
}

function ConfigValue({ name, value }: { name: string; value: Json }) {
  if (typeof value === 'number' && name.endsWith('_seconds')) {
    return <span>{formatDuration(value)}</span>;
  }
  if (typeof value === 'number' && name.endsWith('_bytes')) {
    return <span>{formatBytes(value)}</span>;
  }
  if (value === null || value === '') return <span className="text-muted-foreground">Not set</span>;
  if (typeof value === 'boolean') {
    return (
      <span className={value ? 'text-success' : 'text-muted-foreground'}>
        {value ? 'On' : 'Off'}
      </span>
    );
  }
  if (typeof value === 'number')
    return <span className="tabular-nums">{value.toLocaleString()}</span>;
  if (Array.isArray(value)) {
    return value.length ? (
      <span>
        {value
          .map((item) => (typeof item === 'object' ? JSON.stringify(item) : String(item)))
          .join(', ')}
      </span>
    ) : (
      <span className="text-muted-foreground">None</span>
    );
  }
  if (isObject(value)) return <span className="text-muted-foreground">None</span>;
  const secret = SECRET_REF.exec(value);
  if (secret) {
    return (
      <span className="inline-flex flex-wrap items-center gap-2">
        <Badge variant="secondary" className="gap-1">
          <KeyRound className="h-3 w-3" />
          Secret
        </Badge>
        <span className="font-mono text-xs break-all">{secret[1]}</span>
      </span>
    );
  }
  if (/^[a-z]+:\/\//i.test(value) || isIdentifier(value)) {
    return <span className="font-mono text-xs break-all">{value}</span>;
  }
  return <span className="break-words">{value}</span>;
}

function Section({
  title,
  rows,
  rawKeys = false,
}: {
  title: string;
  rows: Array<[string, Json]>;
  /** Show keys as written: in a mapping they are identifiers, not labels. */
  rawKeys?: boolean;
}) {
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base">{title}</CardTitle>
      </CardHeader>
      <CardContent>
        {rows.length === 0 ? (
          <p className="text-sm text-muted-foreground">Nothing set.</p>
        ) : (
          <dl className="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-x-4 gap-y-2 text-sm">
            {rows.map(([key, value]) => (
              <div key={key} className="contents">
                <dt
                  className={
                    rawKeys
                      ? 'font-mono text-xs break-all text-muted-foreground'
                      : 'text-muted-foreground'
                  }
                  title={key}
                >
                  {rawKeys ? key : humanize(key)}
                </dt>
                <dd>
                  <ConfigValue name={key} value={value} />
                </dd>
              </div>
            ))}
          </dl>
        )}
      </CardContent>
    </Card>
  );
}

export function ProviderConfigView({
  config,
  caption,
}: {
  config: Record<string, unknown>;
  /** A line about the stored version, shown beside the view switch. */
  caption?: ReactNode;
}) {
  const [raw, setRaw] = useState(false);
  const entries = Object.entries(config as { [key: string]: Json });
  const general = entries.filter(([, value]) => !isObject(value));
  const sections = entries.filter(([, value]) => isObject(value)) as Array<
    [string, { [key: string]: Json }]
  >;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="text-sm text-muted-foreground">{caption}</div>
        <div
          className="inline-flex rounded-lg bg-muted p-1"
          role="group"
          aria-label="Configuration view"
        >
          <Button
            size="sm"
            variant={raw ? 'ghost' : 'secondary'}
            onClick={() => setRaw(false)}
            aria-pressed={!raw}
          >
            Readable
          </Button>
          <Button
            size="sm"
            variant={raw ? 'secondary' : 'ghost'}
            onClick={() => setRaw(true)}
            aria-pressed={raw}
          >
            Raw JSON
          </Button>
        </div>
      </div>
      {raw ? (
        <pre className="overflow-x-auto rounded-md border bg-muted p-3 text-xs">
          {JSON.stringify(config, null, 2)}
        </pre>
      ) : (
        <div className="columns-1 gap-4 space-y-4 lg:columns-2 [&>*]:break-inside-avoid">
          <Section title="General" rows={general} />
          {sections.map(([key, value]) => (
            <Section key={key} title={humanize(key)} rows={flatten(value)} rawKeys />
          ))}
        </div>
      )}
    </div>
  );
}
