// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowNameField - the flow's name, edited inline in the editor header.
 *
 * This is the only place the name is edited; the Settings tab no longer
 * carries a second copy, so the two cannot drift. On a new flow the field
 * stays open with a generated name and its confirm button creates the flow -
 * see NewFlowGate for the rest of that first-save gate.
 *
 * The same click-to-edit control names other things that live in a page
 * header (the new-run page uses it for the run name), so the noun in its
 * accessible strings is a prop; the defaults keep every flow caller as is.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Check, Loader2, Pencil, X } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';
import { clampDisplayName, validateDisplayName } from '@/lib/validation';

/**
 * Suggested name for a brand-new flow: "New Flow" plus a short random hash.
 *
 * Pre-filled as a real value rather than a greyed placeholder, so the
 * mandatory first save is one click away and never a dead end, and unique
 * enough that a list of untouched drafts stays tellable apart.
 */
export function generateNewFlowName(): string {
  const bytes = new Uint8Array(3);
  crypto.getRandomValues(bytes);
  const hash = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
  return `New Flow ${hash}`;
}

interface FlowNameFieldProps {
  /** Name currently held by the editor draft. */
  name: string;
  /** Confirm the edit. Receives the trimmed value. */
  onSave: (name: string) => void | Promise<void>;
  /** Keep the field open - a new flow has no saved name to fall back to. */
  alwaysEditing?: boolean;
  /** Mirror of the in-progress text, so callers can act on the same value. */
  onDraftChange?: (draft: string) => void;
  /** Label of the confirm button (tooltip + accessible name). */
  saveLabel?: string;
  /** Confirm is in flight. */
  busy?: boolean;
  /** Block confirming, e.g. while the editor state this saves through loads. */
  disabled?: boolean;
  readOnly?: boolean;
  /**
   * The noun in the accessible strings and validation messages: 'flow' gives
   * "Edit flow name" and "Flow name", 'run' gives "Edit run name" and
   * "Run name".
   */
  entityLabel?: string;
  /** Extra classes for the open input, e.g. a smaller font outside the editor. */
  inputClassName?: string;
}

export function FlowNameField({
  name,
  onSave,
  alwaysEditing = false,
  onDraftChange,
  saveLabel = 'Save name',
  busy = false,
  disabled = false,
  readOnly = false,
  entityLabel = 'flow',
  inputClassName,
}: FlowNameFieldProps) {
  const fieldLabel = `${entityLabel.charAt(0).toUpperCase()}${entityLabel.slice(1)} name`;
  const editLabel = `Edit ${entityLabel} name`;
  const [editing, setEditing] = useState(alwaysEditing);
  const [draft, setDraft] = useState(name);
  const inputRef = useRef<HTMLInputElement>(null);

  // Follow the editor's name while the field is closed (version restore,
  // draft revert, reload). While open the user's typing wins.
  useEffect(() => {
    if (editing) return;
    setDraft(name);
  }, [editing, name]);

  useEffect(() => {
    onDraftChange?.(draft);
  }, [draft, onDraftChange]);

  // An uncreated flow can never close the field; once created it closes.
  useEffect(() => {
    setEditing(alwaysEditing);
  }, [alwaysEditing]);

  useEffect(() => {
    if (!editing) return;
    const input = inputRef.current;
    if (!input) return;
    input.focus();
    input.select();
  }, [editing]);

  const trimmed = draft.trim();
  // Same rules the API enforces, checked here so a bad name is caught before
  // the round trip rather than coming back as a 422.
  const nameError = validateDisplayName(draft, fieldLabel).error;
  const canSave = !nameError && !busy && !disabled;

  const commit = useCallback(async () => {
    if (!canSave) return;
    await onSave(trimmed);
    if (!alwaysEditing) setEditing(false);
  }, [alwaysEditing, canSave, onSave, trimmed]);

  if (readOnly) {
    return <span>{name || 'Untitled'}</span>;
  }

  if (!editing) {
    return (
      <div className="flex flex-wrap items-center gap-2">
        <span>{name || 'Untitled'}</span>
        <Button
          size="icon"
          variant="ghost"
          className="h-7 w-7 shrink-0"
          title={editLabel}
          aria-label={editLabel}
          onClick={() => setEditing(true)}
        >
          <Pencil className="h-3.5 w-3.5" />
        </Button>
      </div>
    );
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      {/* Stepped widths keep the desktop size while fitting the input into
          narrow headers instead of overflowing them. */}
      <Input
        ref={inputRef}
        value={draft}
        onChange={(event) => setDraft(clampDisplayName(event.target.value))}
        placeholder={fieldLabel}
        aria-label={fieldLabel}
        className={cn(
          'h-9 w-48 text-lg font-medium text-foreground sm:w-64 md:w-80',
          inputClassName,
        )}
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            event.preventDefault();
            void commit();
          }
          if (event.key === 'Escape' && !alwaysEditing) {
            setDraft(name);
            setEditing(false);
          }
        }}
      />
      <Button
        size="icon"
        variant="ghost"
        className="h-8 w-8 shrink-0"
        title={saveLabel}
        aria-label={saveLabel}
        disabled={!canSave}
        onClick={() => void commit()}
      >
        {busy ? (
          <Loader2 className="h-4 w-4 animate-spin" />
        ) : (
          <Check className="h-4 w-4 text-success" />
        )}
      </Button>
      {!alwaysEditing && (
        <Button
          size="icon"
          variant="ghost"
          className="h-8 w-8 shrink-0"
          title="Cancel rename"
          aria-label="Cancel rename"
          disabled={busy}
          onClick={() => {
            setDraft(name);
            setEditing(false);
          }}
        >
          <X className="h-4 w-4 text-destructive" />
        </Button>
      )}
      {/* Only once the user has typed something: an empty field on a fresh
          flow is a starting point, not a mistake to scold them for. Keyed on
          the raw draft, not the trimmed one — spaces are typed input, and
          gating on `trimmed` left a name of only spaces disabling the button
          with nothing on screen to say why. */}
      {nameError && draft.length > 0 && (
        <p className="w-full text-sm text-destructive">{nameError}</p>
      )}
    </div>
  );
}
