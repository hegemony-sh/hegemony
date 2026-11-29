// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * CommitDialog - Modal for committing a flow version
 */
import { useState } from 'react';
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
import { GitCommit, Upload } from 'lucide-react';

interface CommitDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  nextVersion: number;
  onCommit: (message: string) => Promise<void>;
  gitRepoName?: string;
  gitBranch?: string;
}

export function CommitDialog({
  open,
  onOpenChange,
  nextVersion,
  onCommit,
  gitRepoName,
  gitBranch,
}: CommitDialogProps) {
  const [message, setMessage] = useState('');
  const [isCommitting, setIsCommitting] = useState(false);

  const handleCommit = async () => {
    if (isCommitting) return; // Prevent duplicate submissions
    setIsCommitting(true);
    try {
      await onCommit(message || `Version ${nextVersion}`);
      setMessage('');
    } finally {
      setIsCommitting(false);
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey && !isCommitting) {
      e.preventDefault();
      handleCommit();
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <GitCommit className="w-5 h-5" />
            Commit Changes
          </DialogTitle>
          <DialogDescription>
            Create version v{nextVersion} as an immutable snapshot. Runs will use this committed
            version.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4 py-4">
          <div className="space-y-2">
            <Label htmlFor="commit-message">Commit message (optional)</Label>
            <Input
              id="commit-message"
              placeholder={`Version ${nextVersion}`}
              value={message}
              onChange={(e) => setMessage(e.target.value)}
              onKeyDown={handleKeyDown}
              autoFocus
            />
          </div>

          {gitRepoName && gitBranch && (
            <div className="flex items-center gap-2 rounded-md border border-border bg-muted/50 px-3 py-2 text-sm text-muted-foreground">
              <Upload className="h-4 w-4 shrink-0" />
              <span>
                This commit will be pushed to{' '}
                <span className="font-medium text-foreground">
                  {gitRepoName}/{gitBranch}
                </span>
              </span>
            </div>
          )}
        </div>

        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={() => onOpenChange(false)}
            disabled={isCommitting}
          >
            Cancel
          </Button>
          <Button type="button" onClick={handleCommit} disabled={isCommitting}>
            {isCommitting ? 'Committing...' : `Commit v${nextVersion}`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
