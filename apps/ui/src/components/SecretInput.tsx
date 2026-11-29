// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useId, useRef } from 'react';

import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { insertAtCursor } from '@/lib/insertAtCursor';
import { useSecretProviders, ValidationResult } from '@/lib/secrets';

// Re-export types for convenience
export type { ValidationResult };

interface SecretInputProps {
  /** Field label */
  label: string;
  /** Current value (e.g. {{ secret('vault://path/key') }}) */
  value: string;
  /** Change handler - receives full placeholder value */
  onChange: (value: string) => void;
  /** Placeholder text for the input */
  placeholder?: string;
  /** Whether the field is required */
  required?: boolean;
  /**
   * Platform configuration forms only (secret backends, inventory providers): accept
   * {{ env() }} and {{ file() }}, which read the platform's own environment and
   * secrets directory. Everywhere else they are refused by the server and warn here.
   */
  allowEnvAndFile?: boolean;
  /** VariablePicker context — controls which scopes/syntax help are shown. */
  pickerContext?:
    | 'flow'
    | 'notification'
    | 'notification_template'
    | 'approval_template'
    | 'notification_step'
    | 'destination_message'
    | 'config'
    | 'device';
  /** Additional className for the container */
  className?: string;
  /** Help text shown below the input */
  helpText?: string;
  /** Server-side default used when the field is left empty (shown as hint below input) */
  defaultHint?: string;
  /** Optional test hook for the field wrapper. */
  containerTestId?: string;
}

/**
 * Input component for secret references.
 *
 * Recommended formats:
 * - {{ secret('backend://path/key') }} - dynamic backend secret reference
 * - {{ vars.VARIABLE_NAME }} - flow variable reference
 * - {{ env('VAR_NAME') }} / {{ file('FILENAME') }} - platform configuration only
 *   (see `allowEnvAndFile`)
 *
 * Any value is accepted; non-template values produce an amber warning.
 * Includes a VariablePicker for inserting template expressions.
 */
export function SecretInput({
  label,
  value,
  onChange,
  placeholder,
  required = false,
  allowEnvAndFile = false,
  pickerContext = 'config',
  className = '',
  helpText,
  defaultHint,
  containerTestId,
}: SecretInputProps) {
  const inputId = useId();
  const inputRef = useRef<HTMLInputElement>(null);

  // Use hook for dynamic validation from API-fetched patterns
  const { validator } = useSecretProviders();

  const result = validator.validate(value, allowEnvAndFile);
  const warning = result.warning;
  const hasWarning = Boolean(warning);

  // Generate help text showing allowed formats
  const formatHelp = validator.getAllowedFormats(allowEnvAndFile).join(', ');

  const handlePickerInsert = (text: string) => {
    const { value: next, cursorPos } = insertAtCursor(inputRef.current, value, text);
    onChange(next);
    requestAnimationFrame(() => {
      inputRef.current?.focus();
      inputRef.current?.setSelectionRange(cursorPos, cursorPos);
    });
  };

  return (
    <div className={`space-y-2 ${className}`} data-testid={containerTestId}>
      <Label htmlFor={inputId}>
        {label}
        {required && <span className="text-destructive">*</span>}
      </Label>
      <div className="flex items-center gap-2">
        <Input
          ref={inputRef}
          id={inputId}
          type="text"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder || undefined}
          required={required}
          className={hasWarning ? 'flex-1 border-warning' : 'flex-1'}
        />
        <VariablePicker context={pickerContext} onInsert={handlePickerInsert} />
      </div>
      {hasWarning ? (
        <p className="text-xs text-warning">{warning}</p>
      ) : (
        <p className="text-xs text-muted-foreground">
          {helpText ||
            (defaultHint && !value
              ? `Default: ${defaultHint} — override with a value or template expression`
              : `Recommended: ${formatHelp}`)}
        </p>
      )}
    </div>
  );
}

interface SecretFieldProps {
  /** Label for the field */
  label: string;
  /** Secret reference value (e.g. {{ secret('backend://path') }}) */
  value: string | undefined;
  /** Default to display when value is not set */
  defaultValue?: string;
}

/**
 * Read-only display for secret reference configuration fields.
 * Shows the full reference with appropriate styling.
 */
export function SecretField({ label, value, defaultValue }: SecretFieldProps) {
  const isDefault = !value;

  return (
    <div>
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="font-mono text-sm">
        {isDefault ? (
          defaultValue ? (
            <>
              <span className="text-muted-foreground">{defaultValue}</span>
              <span className="text-xs text-foreground"> (default)</span>
            </>
          ) : (
            '—'
          )
        ) : (
          value
        )}
      </p>
    </div>
  );
}
