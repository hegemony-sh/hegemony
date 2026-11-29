// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RepositoryFileRefPicker - picks stored files as file references
 * (`{repository, path}`) through the file repository browser and lists them as
 * `repository: path`, each removable.
 *
 * Used by the run form's Repository file field, its default in the form
 * builder, and the download steps' File setting. With `multiple`, each pick
 * adds to the list (files may come from several repositories); otherwise it
 * replaces the one file. A repository / folder restriction opens the browser
 * on that repository and folder, and a file picked outside it is refused with
 * a message rather than stored. A listed file the restriction rejects (it was
 * picked before the restriction changed, or another field the folder comes
 * from changed) is flagged. A list holds at most
 * MAX_FILE_REFS files, however many browser sessions picked them.
 */

import { useState, type ReactNode } from 'react';
import { X } from 'lucide-react';

import type { FileRepository, StoredFileSummary } from '@/api/contract';
import { FileRepositoryFileSelectDialog } from '@/components/FileRepositoryFileSelectDialog';
import { Button } from '@/components/ui/button';
import {
  fileRefFromStoredFile,
  fileRefKey,
  fileRefRestrictionProblem,
  fileRefValue,
  formatFileRef,
  MAX_FILE_REFS,
  readFileRefs,
  type FileRef,
} from '@/lib/fileRefs';

interface RepositoryFileRefPickerProps {
  /** The stored value: a ref, a list of refs, or nothing. */
  value: unknown;
  onChange: (next: FileRef | FileRef[] | undefined) => void;
  multiple?: boolean;
  /** Only files of the repository with this name. */
  repository?: string | null;
  /** Only files in this folder (and, unless includeSubfolders is false, below it). */
  folder?: string | null;
  /** Whether files in folders below *folder* may be picked (default true). */
  includeSubfolders?: boolean;
  disabled?: boolean;
  /** Shown under the button while nothing is picked (e.g. the field's default). */
  emptyHint?: ReactNode;
  /** The field's label, naming the Browse button for assistive tech. */
  label?: string;
}

export function RepositoryFileRefPicker({
  value,
  onChange,
  multiple = false,
  repository,
  folder,
  includeSubfolders = true,
  disabled,
  emptyHint,
  label,
}: RepositoryFileRefPickerProps) {
  const [dialogOpen, setDialogOpen] = useState(false);
  const [problems, setProblems] = useState<string[]>([]);
  const refs = readFileRefs(value);
  const repositoryName = repository?.trim() || undefined;

  const handleConfirm = (files: StoredFileSummary[], picked?: FileRepository) => {
    if (!picked) return;
    const nextProblems: string[] = [];
    const accepted: FileRef[] = [];
    for (const file of files) {
      const ref = fileRefFromStoredFile(file, picked.name);
      const problem = fileRefRestrictionProblem(ref, repositoryName, folder, includeSubfolders);
      if (problem) nextProblems.push(problem);
      else accepted.push(ref);
    }
    if (accepted.length > 0 && !multiple) {
      onChange(fileRefValue(accepted.slice(0, 1), false));
    } else if (accepted.length > 0) {
      // Add to the list, keeping what is there; files past the limit are left
      // out and named, so the list never holds more than the server accepts.
      const merged = [...refs];
      const seen = new Set(refs.map(fileRefKey));
      const overLimit: string[] = [];
      for (const ref of accepted) {
        if (seen.has(fileRefKey(ref))) continue;
        seen.add(fileRefKey(ref));
        if (merged.length >= MAX_FILE_REFS) overLimit.push(formatFileRef(ref));
        else merged.push(ref);
      }
      if (overLimit.length > 0) {
        const more = overLimit.length > 3 ? ` and ${overLimit.length - 3} more` : '';
        nextProblems.push(
          `At most ${MAX_FILE_REFS} files may be picked; not added: ${overLimit.slice(0, 3).join(', ')}${more}.`,
        );
      }
      if (merged.length !== refs.length) onChange(fileRefValue(merged, true));
    }
    setProblems(nextProblems);
  };

  const handleRemove = (key: string) => {
    setProblems([]);
    onChange(
      fileRefValue(
        refs.filter((ref) => fileRefKey(ref) !== key),
        multiple,
      ),
    );
  };

  return (
    <div className="flex flex-col gap-2">
      <Button
        type="button"
        variant="outline"
        onClick={() => setDialogOpen(true)}
        className="w-full justify-start text-left font-normal"
        disabled={disabled}
        aria-label={label ? `Browse File Repositories for ${label}` : undefined}
      >
        Browse File Repositories...
      </Button>

      {refs.length > 0 ? (
        <ul className="flex flex-col gap-1">
          {refs.map((ref) => {
            const refLabel = formatFileRef(ref);
            const key = fileRefKey(ref);
            const outside = fileRefRestrictionProblem(
              ref,
              repositoryName,
              folder,
              includeSubfolders,
            );
            return (
              <li
                key={key}
                className={`flex items-center justify-between gap-2 rounded-md border px-3 py-1.5 text-sm ${
                  outside ? 'border-destructive/50 bg-destructive/10' : 'bg-muted/50'
                }`}
              >
                <span className="min-w-0">
                  <span className="block truncate" title={refLabel}>
                    {refLabel}
                  </span>
                  {outside && (
                    <span className="block text-xs text-destructive">
                      {outside} Remove it or pick another file.
                    </span>
                  )}
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  className="shrink-0 text-muted-foreground hover:text-destructive"
                  aria-label={`Remove ${refLabel}`}
                  onClick={() => handleRemove(key)}
                  disabled={disabled}
                >
                  <X className="size-3.5" />
                </Button>
              </li>
            );
          })}
        </ul>
      ) : (
        emptyHint && <p className="text-xs text-muted-foreground">{emptyHint}</p>
      )}

      {problems.map((problem) => (
        <p key={problem} className="text-xs text-destructive">
          {problem}
        </p>
      ))}

      {dialogOpen && (
        <FileRepositoryFileSelectDialog
          open={dialogOpen}
          onOpenChange={setDialogOpen}
          onConfirm={handleConfirm}
          selectionMode={multiple ? 'multiple' : 'single'}
          repositoryName={repositoryName}
          initialFolderPath={folder ?? undefined}
          hideShadowedShared
        />
      )}
    </div>
  );
}
