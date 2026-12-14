// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MoveFilesDialog - pick the folder one or more files move to.
 *
 * The destination is picked in the same folder tree the page shows, not in a
 * long list of paths. Files keep their names; the caller moves them.
 */

import { useEffect, useState } from 'react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { FolderTree, type FolderTreeEntry } from '@/components/files/FolderTree';

export interface MoveFilesDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** How many files move, for the title. */
  fileCount: number;
  folders: FolderTreeEntry[];
  /** Where the tree starts: the folder the files are in. */
  initialPath: string;
  /** Moves the files; the dialog stays open while it runs. */
  onMove: (destination: string) => Promise<void>;
}

export function MoveFilesDialog({
  open,
  onOpenChange,
  fileCount,
  folders,
  initialPath,
  onMove,
}: MoveFilesDialogProps) {
  const [destination, setDestination] = useState(initialPath);
  const [moving, setMoving] = useState(false);

  useEffect(() => {
    if (open) setDestination(initialPath);
  }, [open, initialPath]);

  const title = fileCount === 1 ? 'Move file' : `Move ${fileCount} files`;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>Pick the folder the files move to.</DialogDescription>
        </DialogHeader>
        <div className="max-h-80 overflow-y-auto rounded-md border p-2">
          <FolderTree
            label="Destination folder"
            folders={folders}
            currentPath={destination}
            onNavigate={setDestination}
          />
        </div>
        <p className="text-sm text-muted-foreground">
          Move to <span className="font-mono text-foreground">{destination || '/'}</span>
        </p>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={moving}>
            Cancel
          </Button>
          <Button
            disabled={moving}
            onClick={async () => {
              setMoving(true);
              try {
                await onMove(destination);
              } finally {
                setMoving(false);
              }
            }}
          >
            {moving ? 'Moving…' : 'Move'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
