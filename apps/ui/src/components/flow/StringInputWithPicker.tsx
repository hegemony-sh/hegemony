// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * StringInputWithPicker — text input with an attached VariablePicker for
 * inserting template variable references at the cursor position.
 *
 * Shared across RunFlowForm, ScheduleForm, NotificationForm, and DeviceForm.
 */
import { useRef } from 'react';
import { Input } from '@/components/ui/input';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { insertAtCursor } from '@/lib/insertAtCursor';

export function StringInputWithPicker({
  flowId,
  context,
  value,
  onChange,
  placeholder,
  required,
  disabled,
  defaultHint,
}: {
  flowId?: string;
  context?:
    | 'flow'
    | 'notification'
    | 'notification_template'
    | 'approval_template'
    | 'notification_step'
    | 'destination_message'
    | 'config'
    | 'device';
  value: string;
  onChange: (val: string) => void;
  placeholder?: string;
  required?: boolean;
  disabled?: boolean;
  /** Server-side default used when the field is left empty (shown as hint below input) */
  defaultHint?: string;
}) {
  const ref = useRef<HTMLInputElement>(null);
  return (
    <div className="space-y-1">
      <div className="flex items-center gap-2">
        <Input
          ref={ref}
          type="text"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder}
          required={required}
          disabled={disabled}
          className="flex-1"
        />
        <VariablePicker
          flowId={flowId}
          context={context}
          disabled={disabled}
          onInsert={(text) => {
            const { value: next, cursorPos } = insertAtCursor(ref.current, value, text);
            onChange(next);
            requestAnimationFrame(() => {
              ref.current?.focus();
              ref.current?.setSelectionRange(cursorPos, cursorPos);
            });
          }}
        />
      </div>
      {defaultHint && !value && (
        <p className="text-xs text-muted-foreground">
          Default: {defaultHint} — override with a value or template expression
        </p>
      )}
    </div>
  );
}
