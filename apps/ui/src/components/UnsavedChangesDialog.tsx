// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useRef } from 'react';
import type { Blocker } from 'react-router-dom';

import { ConfirmDialog } from '@/components/ConfirmDialog';

interface UnsavedChangesDialogProps {
  blocker?: Blocker;
  open?: boolean;
  onCancel?: () => void;
  onConfirm?: () => void;
}

export function UnsavedChangesDialog({
  blocker,
  open,
  onCancel,
  onConfirm,
}: UnsavedChangesDialogProps) {
  const isOpen = blocker ? blocker.state === 'blocked' : (open ?? false);
  const confirmedRef = useRef(false);

  const handleCancel = useCallback(() => {
    if (blocker) {
      blocker.reset?.();
    }
    onCancel?.();
  }, [blocker, onCancel]);

  const handleDiscard = useCallback(() => {
    confirmedRef.current = true;
    if (blocker) {
      blocker.proceed?.();
    }
    onConfirm?.();
  }, [blocker, onConfirm]);

  return (
    <ConfirmDialog
      open={isOpen}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) {
          if (confirmedRef.current) {
            confirmedRef.current = false;
            return;
          }
          handleCancel();
        }
      }}
      title="Discard unsaved changes?"
      description="You have unsaved changes. Discard them and leave this page?"
      confirmLabel="Discard changes"
      cancelLabel="Stay on page"
      variant="destructive"
      onConfirm={handleDiscard}
    />
  );
}
