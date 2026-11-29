// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useState } from 'react';
import { ShieldCheck } from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ErrorBanner } from '@/components/ui/error-banner';

interface StepUpDialogProps {
  open: boolean;
  /** Sign in again; rejects when the sign-in window was closed or blocked. */
  onSignIn: () => Promise<void>;
  /** The user gave up: the action that asked is refused. */
  onCancel: () => void;
}

/**
 * Asks the user to sign in again before a sensitive action goes ahead (see
 * stepUp.ts).
 *
 * The sign-in window opens from the button here, not on its own when the API
 * refuses: browsers only allow a pop-up that a click opened.
 */
export function StepUpDialog({ open, onSignIn, onCancel }: StepUpDialogProps) {
  const [waiting, setWaiting] = useState(false);
  const [failed, setFailed] = useState(false);

  const signIn = useCallback(async () => {
    setWaiting(true);
    setFailed(false);
    try {
      await onSignIn();
    } catch (err) {
      console.warn('Signing in again failed:', err);
      setFailed(true);
    } finally {
      setWaiting(false);
    }
  }, [onSignIn]);

  const cancel = useCallback(() => {
    setFailed(false);
    onCancel();
  }, [onCancel]);

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && !waiting) cancel();
      }}
    >
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <ShieldCheck className="h-5 w-5 text-primary" />
            Confirm it is you
          </DialogTitle>
          <DialogDescription>
            This action needs a fresh sign-in. Sign in again in the window that opens, and the
            action continues here.
          </DialogDescription>
        </DialogHeader>
        {failed && (
          <ErrorBanner error="The sign-in window was closed or blocked. Allow pop-ups for this site, then try again." />
        )}
        <DialogFooter>
          <Button variant="outline" onClick={cancel} disabled={waiting}>
            Cancel
          </Button>
          <Button onClick={signIn} disabled={waiting}>
            {waiting ? 'Waiting for sign-in...' : failed ? 'Try again' : 'Sign in again'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
