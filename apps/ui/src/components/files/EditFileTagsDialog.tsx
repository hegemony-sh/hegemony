// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * EditFileTagsDialog - add, change or remove tags on one or more files.
 *
 * Only the keys named change, as the file PATCH route does: ticked keys are
 * removed and typed `key=value` pairs are set, on every file. Each file keeps
 * its other tags, so files with different tags can be edited together.
 */

import { useEffect, useMemo, useState } from 'react';

import type { StoredFileSummary, StoredFileUpdate } from '@/api/contract';
import { TagChipInput, chipsToTags } from '@/components/TagChipInput';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Label } from '@/components/ui/label';

export interface EditFileTagsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  files: StoredFileSummary[];
  /** Applies the edit to every file; the dialog stays open while it runs. */
  onSave: (update: StoredFileUpdate) => Promise<void>;
}

export function EditFileTagsDialog({ open, onOpenChange, files, onSave }: EditFileTagsDialogProps) {
  const [added, setAdded] = useState<string[]>([]);
  const [removed, setRemoved] = useState<Set<string>>(new Set());
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (open) {
      setAdded([]);
      setRemoved(new Set());
    }
  }, [open]);

  // Every tag key the files carry: its values, and how many files carry it.
  // Removal goes by key, so a key with several values is one checkbox.
  const existing = useMemo(() => {
    const keys = new Map<string, { values: Set<string>; count: number }>();
    for (const file of files) {
      for (const [key, value] of Object.entries(file.tags ?? {})) {
        const entry = keys.get(key) ?? { values: new Set<string>(), count: 0 };
        entry.values.add(String(value));
        entry.count += 1;
        keys.set(key, entry);
      }
    }
    return [...keys.entries()].sort(([a], [b]) => a.localeCompare(b));
  }, [files]);

  const tags = chipsToTags(added);
  // A key set here replaces its old value; removing it as well would be refused.
  // Own keys only: `constructor` or `toString` are valid tag keys too.
  const removeKeys = [...removed].filter((key) => !Object.prototype.hasOwnProperty.call(tags, key));
  const nothingToDo = Object.keys(tags).length === 0 && removeKeys.length === 0;

  const toggleRemoved = (key: string, remove: boolean) =>
    setRemoved((previous) => {
      const next = new Set(previous);
      if (remove) next.add(key);
      else next.delete(key);
      return next;
    });

  const title =
    files.length === 1 ? `Edit tags of ${files[0].filename}` : `Edit tags of ${files.length} files`;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            Only the tags named here change. Each file keeps its other tags.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          {existing.length > 0 && (
            <fieldset className="space-y-2">
              <legend className="text-sm font-medium">Remove</legend>
              {/* A file may carry 64 tags, a bulk choice more: the list scrolls. */}
              <div className="max-h-60 space-y-1.5 overflow-y-auto pr-1">
                {existing.map(([key, { values, count }]) => {
                  const id = `remove-tag-${key}`;
                  return (
                    <div key={key} className="flex items-center gap-2">
                      <Checkbox
                        id={id}
                        checked={removed.has(key)}
                        onCheckedChange={(checked) => toggleRemoved(key, checked === true)}
                      />
                      <Label htmlFor={id} className="font-mono text-xs font-normal">
                        {key}={[...values].sort().join(', ')}
                      </Label>
                      {files.length > 1 && (
                        <span className="text-xs text-muted-foreground">
                          on {count} of {files.length}
                        </span>
                      )}
                    </div>
                  );
                })}
              </div>
            </fieldset>
          )}
          <div className="space-y-2">
            <Label htmlFor="add-file-tags">Add or change</Label>
            <TagChipInput
              id="add-file-tags"
              values={added}
              onChange={setAdded}
              placeholder="role=firmware"
            />
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={saving}>
            Cancel
          </Button>
          <Button
            disabled={saving || nothingToDo}
            onClick={async () => {
              setSaving(true);
              try {
                const update: StoredFileUpdate = {};
                if (Object.keys(tags).length > 0) update.tags = tags;
                if (removeKeys.length > 0) update.remove_tags = removeKeys;
                await onSave(update);
              } finally {
                setSaving(false);
              }
            }}
          >
            {saving ? 'Saving…' : 'Save'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
