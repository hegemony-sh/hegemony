// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RenameFileDialog - give one stored file a new name in its folder.
 *
 * The name is checked as the API checks it (one path segment), so a slash is
 * caught before the request. The API still refuses a name another file in the
 * folder has, or a rename that would break a flow naming the file by path;
 * the caller reports that.
 */

import { useEffect, useRef, useState } from 'react';
import { PenLine } from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';

export interface RenameFileDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The file's current name. */
  filename: string;
  /** Renames the file; the dialog stays open while it runs. */
  onRename: (filename: string) => Promise<void>;
}

/** Why *name* cannot be a file name, or null when it can. */
export function filenameProblem(name: string): string | null {
  if (!name) return 'Enter a name.';
  if (name === '.' || name === '..') return 'The name cannot be "." or "..".';
  if (/[/\\\0]/.test(name)) return 'The name cannot contain "/" or "\\".';
  if (new TextEncoder().encode(name).length > 255) return 'The name is too long.';
  return null;
}

export function RenameFileDialog({
  open,
  onOpenChange,
  filename,
  onRename,
}: RenameFileDialogProps) {
  const [name, setName] = useState(filename);
  const [renaming, setRenaming] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open) setName(filename);
  }, [open, filename]);

  const trimmed = name.trim();
  const problem = filenameProblem(trimmed);
  const unchanged = trimmed === filename;

  const submit = async () => {
    if (problem || unchanged || renaming) return;
    setRenaming(true);
    try {
      await onRename(trimmed);
    } finally {
      setRenaming(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        onOpenAutoFocus={(event) => {
          // Select the name without its extension, as file managers do.
          event.preventDefault();
          const input = inputRef.current;
          if (!input) return;
          input.focus();
          const dot = filename.lastIndexOf('.');
          input.setSelectionRange(0, dot > 0 ? dot : filename.length);
        }}
      >
        <DialogHeader>
          <DialogTitle>Rename file</DialogTitle>
          <DialogDescription>
            The file stays in its folder; only its name changes.
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-2"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <Label htmlFor="rename-file-name">New name</Label>
          <Input
            id="rename-file-name"
            ref={inputRef}
            value={name}
            onChange={(event) => setName(event.target.value)}
            aria-invalid={problem ? true : undefined}
            aria-describedby={problem ? 'rename-file-problem' : undefined}
            autoComplete="off"
          />
          {problem && trimmed !== '' && (
            <p id="rename-file-problem" className="text-sm text-destructive">
              {problem}
            </p>
          )}
        </form>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={renaming}>
            Cancel
          </Button>
          <Button onClick={() => void submit()} disabled={!!problem || unchanged || renaming}>
            <PenLine className="h-4 w-4 mr-2" aria-hidden="true" />
            {renaming ? 'Renaming…' : 'Rename'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
