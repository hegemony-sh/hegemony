// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitSourcesField - the ``git-sources`` widget of a step's ``sources`` field.
 *
 * One row per folder of a registered Git repository: the repository (by its
 * name on the platform), a ref (blank for the repository's own branch), a
 * folder (blank for the whole tree) and where the step sees it (blank for
 * ``/sources/<repository>``). The run pins each ref to one commit when it
 * starts; the step plugins copy the folder in read-only.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Plus, Trash2 } from 'lucide-react';
import { listGitRepositories } from '@/api/client';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { readGitSources, type GitSourceEntry } from './gitSources';
import type { FieldSchema } from './handlerTypes';

type SourceKey = 'repository' | 'ref' | 'path' | 'mount';

/** The value to store: blank optional parts are left out, and no rows is unset. */
function toStored(entries: GitSourceEntry[]): GitSourceEntry[] | undefined {
  if (entries.length === 0) return undefined;
  return entries.map((entry) => {
    const out: GitSourceEntry = { kind: 'git', repository: entry.repository };
    for (const key of ['ref', 'path', 'mount'] as const) {
      const part = entry[key];
      if (part) out[key] = part;
    }
    return out;
  });
}

export function GitSourcesField({
  field,
  value,
  onChange,
  disabled,
}: {
  field: FieldSchema;
  value: unknown;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}) {
  const entries = useMemo(() => readGitSources(value), [value]);
  const rowCounter = useRef(0);
  const [rowIds, setRowIds] = useState<string[]>([]);
  const repositories = useQuery({
    queryKey: ['git-repositories'],
    queryFn: listGitRepositories,
  });

  // Stable row keys, so typing in one row does not remount the others.
  useEffect(() => {
    setRowIds((prev) => {
      if (prev.length === entries.length) return prev;
      if (prev.length > entries.length) return prev.slice(0, entries.length);
      const next = [...prev];
      while (next.length < entries.length) {
        rowCounter.current += 1;
        next.push(`git-source-row-${rowCounter.current}`);
      }
      return next;
    });
  }, [entries.length]);

  const names = useMemo(
    () => (repositories.data ?? []).map((repo) => repo.name).sort((a, b) => a.localeCompare(b)),
    [repositories.data],
  );

  const addSource = useCallback(() => {
    rowCounter.current += 1;
    setRowIds((prev) => [...prev, `git-source-row-${rowCounter.current}`]);
    onChange(field.key, toStored([...entries, { kind: 'git', repository: names[0] ?? '' }]));
  }, [entries, field.key, names, onChange]);

  const removeSource = useCallback(
    (index: number) => {
      setRowIds((prev) => prev.filter((_, i) => i !== index));
      onChange(field.key, toStored(entries.filter((_, i) => i !== index)));
    },
    [entries, field.key, onChange],
  );

  const update = useCallback(
    (index: number, key: SourceKey, part: string) => {
      const next = entries.map((entry, i) => (i === index ? { ...entry, [key]: part } : entry));
      // A cleared box stores nothing, so the step falls back to its default.
      onChange(field.key, toStored(next));
    },
    [entries, field.key, onChange],
  );

  const noRepositories = repositories.isSuccess && names.length === 0;

  return (
    <div className={`space-y-2 ${disabled ? 'opacity-60' : ''}`}>
      <div className="flex items-center justify-between">
        <Label className="text-sm">
          {field.label}
          {field.required && <span className="text-destructive ml-1">*</span>}
        </Label>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={addSource}
          // A row needs a repository to pick: not while the list loads or failed.
          disabled={disabled || !repositories.isSuccess || noRepositories}
        >
          <Plus className="mr-1 h-3 w-3" />
          Add source
        </Button>
      </div>
      {repositories.isLoading && (
        <p className="text-xs text-muted-foreground" role="status">
          Loading Git repositories…
        </p>
      )}
      {repositories.isError && (
        <div className="flex items-center gap-2 text-xs text-destructive" role="alert">
          <span>Could not load Git repositories.</span>
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto p-0 text-xs"
            onClick={() => void repositories.refetch()}
          >
            Retry
          </Button>
        </div>
      )}
      {noRepositories && (
        <p className="text-xs text-muted-foreground italic">
          No Git repositories are registered. Add one under Git Repositories first.
        </p>
      )}
      {entries.length === 0 && !noRepositories && (
        <p className="text-xs text-muted-foreground italic">
          No sources. Click "Add source" to copy a folder of a Git repository into the step.
        </p>
      )}
      {entries.map((entry, index) => {
        const label = entry.repository || `source ${index + 1}`;
        // A repository this flow names but the list lacks (deleted, or not
        // shared with this organization) stays visible rather than blank.
        const options =
          entry.repository && !names.includes(entry.repository)
            ? [entry.repository, ...names]
            : names;
        return (
          <div
            key={rowIds[index] ?? `${entry.repository}-${index}`}
            className="rounded-md border border-border bg-muted/30 p-2 space-y-1.5"
          >
            <div className="flex items-center gap-2">
              <Select
                value={entry.repository || undefined}
                onValueChange={(repo) => update(index, 'repository', repo)}
                disabled={disabled}
              >
                <SelectTrigger
                  className="h-7 text-xs flex-1"
                  aria-label={`Repository for source ${index + 1}`}
                >
                  <SelectValue placeholder="Repository" />
                </SelectTrigger>
                <SelectContent>
                  {options.map((name) => (
                    <SelectItem key={name} value={name}>
                      {names.includes(name) ? name : `${name} (not found)`}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 w-7 p-0 text-muted-foreground hover:text-destructive"
                onClick={() => removeSource(index)}
                disabled={disabled}
                aria-label={`Remove source ${label}`}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            </div>
            <div className="grid grid-cols-3 gap-2">
              <Input
                value={entry.ref ?? ''}
                onChange={(e) => update(index, 'ref', e.target.value)}
                placeholder="Default branch"
                title="Branch, tag or commit; blank for the repository's branch"
                className="h-7 text-xs font-mono"
                disabled={disabled}
                aria-label={`Ref for source ${index + 1}`}
              />
              <Input
                value={entry.path ?? ''}
                onChange={(e) => update(index, 'path', e.target.value)}
                placeholder="Folder (whole tree)"
                title="Folder in the repository; blank for the whole tree"
                className="h-7 text-xs font-mono"
                disabled={disabled}
                aria-label={`Folder for source ${index + 1}`}
              />
              <Input
                value={entry.mount ?? ''}
                onChange={(e) => update(index, 'mount', e.target.value)}
                placeholder={entry.repository ? `/sources/${entry.repository}` : 'Mount'}
                title={entry.mount || (entry.repository ? `/sources/${entry.repository}` : 'Mount')}
                className="h-7 text-xs font-mono"
                disabled={disabled}
                aria-label={`Mount for source ${index + 1}`}
              />
            </div>
          </div>
        );
      })}
      {field.helperText && <p className="text-xs text-muted-foreground">{field.helperText}</p>}
    </div>
  );
}
