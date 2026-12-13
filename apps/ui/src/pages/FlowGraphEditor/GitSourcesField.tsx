// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitSourcesField - the ``git-sources`` widget of a step's ``sources`` field.
 *
 * One row per source. A Git source names a registered Git repository (by its
 * name on the platform), a ref (blank for the repository's own branch) and a
 * folder (blank for the whole tree); the run pins the ref to one commit when it
 * starts. A File Repository source names a File Repository and a folder or one
 * file in it; the run pins each file by its checksum, and the step takes it as
 * a read-only copy or as short-lived download links. Either kind has a mount,
 * where the step sees it (blank for ``/sources/<repository>``).
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Plus, Trash2 } from 'lucide-react';
import { listFileRepositories, listGitRepositories } from '@/api/client';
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
import {
  readGitSources,
  toStoredSources,
  type GitSourceEntry,
  type SourceDelivery,
  type SourceKind,
} from './gitSources';
import type { FieldSchema } from './handlerTypes';

type SourceKey = 'repository' | 'ref' | 'path' | 'mount';

const KIND_LABELS: Record<SourceKind, string> = {
  git: 'Git',
  file: 'File Repository',
};

function sortedNames(items: { name: string }[] | undefined): string[] {
  return [...new Set((items ?? []).map((item) => item.name))].sort((a, b) => a.localeCompare(b));
}

/** A list that failed to load, with a way to try again. */
function LoadError({ what, onRetry }: { what: string; onRetry: () => void }) {
  return (
    <div className="flex items-center gap-2 text-xs text-destructive" role="alert">
      <span>Could not load {what}.</span>
      <Button
        type="button"
        variant="link"
        size="sm"
        className="h-auto p-0 text-xs"
        onClick={onRetry}
        aria-label={`Retry loading ${what}`}
      >
        Retry
      </Button>
    </div>
  );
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
  const gitRepositories = useQuery({
    queryKey: ['git-repositories'],
    queryFn: listGitRepositories,
  });
  const fileRepositories = useQuery({
    queryKey: ['file-repositories'],
    queryFn: listFileRepositories,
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

  const names: Record<SourceKind, string[]> = useMemo(
    () => ({
      git: sortedNames(gitRepositories.data),
      file: sortedNames(fileRepositories.data),
    }),
    [gitRepositories.data, fileRepositories.data],
  );
  // A kind can be picked once its list has loaded with at least one repository.
  const pickable: SourceKind[] = useMemo(
    () =>
      (['git', 'file'] as const).filter(
        (kind) =>
          (kind === 'git' ? gitRepositories.isSuccess : fileRepositories.isSuccess) &&
          names[kind].length > 0,
      ),
    [gitRepositories.isSuccess, fileRepositories.isSuccess, names],
  );

  const addSource = useCallback(() => {
    const kind = pickable[0];
    if (!kind) return;
    rowCounter.current += 1;
    setRowIds((prev) => [...prev, `git-source-row-${rowCounter.current}`]);
    onChange(field.key, toStoredSources([...entries, { kind, repository: names[kind][0] ?? '' }]));
  }, [entries, field.key, names, onChange, pickable]);

  const removeSource = useCallback(
    (index: number) => {
      setRowIds((prev) => prev.filter((_, i) => i !== index));
      onChange(field.key, toStoredSources(entries.filter((_, i) => i !== index)));
    },
    [entries, field.key, onChange],
  );

  const replace = useCallback(
    (index: number, entry: GitSourceEntry) => {
      // A cleared box stores nothing, so the step falls back to its default.
      onChange(field.key, toStoredSources(entries.map((e, i) => (i === index ? entry : e))));
    },
    [entries, field.key, onChange],
  );

  const update = useCallback(
    (index: number, key: SourceKey, part: string) =>
      replace(index, { ...entries[index], [key]: part }),
    [entries, replace],
  );

  const changeKind = useCallback(
    (index: number, kind: SourceKind) => {
      const current = entries[index];
      if (current.kind === kind) return;
      // The repository lists differ, so the row starts over with the first of the new kind.
      replace(index, {
        kind,
        repository: names[kind][0] ?? '',
        path: current.path,
        mount: current.mount,
      });
    },
    [entries, names, replace],
  );

  const loading = gitRepositories.isLoading || fileRepositories.isLoading;
  const nothingToPick =
    gitRepositories.isSuccess && fileRepositories.isSuccess && pickable.length === 0;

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
          // A row needs a repository to pick: not while the lists load, or when none can be.
          disabled={disabled || pickable.length === 0}
        >
          <Plus className="mr-1 h-3 w-3" />
          Add source
        </Button>
      </div>
      {loading && (
        <p className="text-xs text-muted-foreground" role="status">
          Loading repositories…
        </p>
      )}
      {gitRepositories.isError && (
        <LoadError what="Git repositories" onRetry={() => void gitRepositories.refetch()} />
      )}
      {fileRepositories.isError && (
        <LoadError what="File Repositories" onRetry={() => void fileRepositories.refetch()} />
      )}
      {nothingToPick && (
        <p className="text-xs text-muted-foreground italic">
          No Git repositories or File Repositories are set up. Add one under Git Repositories or
          File Repositories first.
        </p>
      )}
      {entries.length === 0 && !nothingToPick && (
        <p className="text-xs text-muted-foreground italic">
          No sources. Click "Add source" to give the step a folder of a Git repository or a File
          Repository.
        </p>
      )}
      {entries.map((entry, index) => {
        const label = entry.repository || `source ${index + 1}`;
        const known = names[entry.kind];
        // A repository this flow names but the list lacks (deleted, or not
        // shared with this organization) stays visible rather than blank.
        const options =
          entry.repository && !known.includes(entry.repository)
            ? [entry.repository, ...known]
            : known;
        const isFile = entry.kind === 'file';
        const kinds: SourceKind[] = pickable.includes(entry.kind)
          ? pickable
          : [entry.kind, ...pickable];
        return (
          <div
            key={rowIds[index] ?? `${entry.repository}-${index}`}
            className="rounded-md border border-border bg-muted/30 p-2 space-y-1.5"
          >
            <div className="flex items-center gap-2">
              <Select
                value={entry.kind}
                onValueChange={(kind) => changeKind(index, kind as SourceKind)}
                disabled={disabled}
              >
                <SelectTrigger
                  className="h-7 text-xs w-36 shrink-0"
                  aria-label={`Type of source ${index + 1}`}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {kinds.map((kind) => (
                    <SelectItem key={kind} value={kind}>
                      {KIND_LABELS[kind]}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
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
                      {known.includes(name) ? name : `${name} (not found)`}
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
              {isFile ? (
                <Select
                  value={entry.delivery ?? 'copy'}
                  onValueChange={(delivery) =>
                    replace(index, {
                      ...entry,
                      delivery: delivery as SourceDelivery,
                    })
                  }
                  disabled={disabled}
                >
                  <SelectTrigger
                    className="h-7 text-xs"
                    aria-label={`Delivery for source ${index + 1}`}
                    title="Copy: a read-only copy in the container. Link: short-lived download links, listed in links.json"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="copy">Copy</SelectItem>
                    <SelectItem value="link">Download links</SelectItem>
                  </SelectContent>
                </Select>
              ) : (
                <Input
                  value={entry.ref ?? ''}
                  onChange={(e) => update(index, 'ref', e.target.value)}
                  placeholder="Default branch"
                  title="Branch, tag or commit; blank for the repository's branch"
                  className="h-7 text-xs font-mono"
                  disabled={disabled}
                  aria-label={`Ref for source ${index + 1}`}
                />
              )}
              <Input
                value={entry.path ?? ''}
                onChange={(e) => update(index, 'path', e.target.value)}
                placeholder={isFile ? 'Folder or file (all)' : 'Folder (whole tree)'}
                title={
                  isFile
                    ? 'A folder (with its subfolders) or one file; blank for the whole repository'
                    : 'Folder in the repository; blank for the whole tree'
                }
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
