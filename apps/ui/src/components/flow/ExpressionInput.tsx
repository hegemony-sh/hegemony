// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ExpressionInput — text input for a BARE Jinja expression (no `{{ }}`),
 * e.g. a branch condition like `steps.check.output.free_gb | int < 10`.
 *
 * Differences from StringInputWithPicker:
 * - Accepts `nodeId` + `definitionOverride` so the VariablePicker scopes step
 *   outputs to topological predecessors of the node being edited (including
 *   unsaved graphs).
 * - Inserted variable references get their `{{ }}` delimiters stripped — the
 *   whole field is already an expression.
 * - Debounced server-side lint via POST /variable-contexts/validate (the
 *   expression is wrapped as `{{ <expr> }}` for the template parser); errors
 *   and warnings render inline below the input.
 */
import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { Input } from '@/components/ui/input';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { insertAtCursor } from '@/lib/insertAtCursor';
import { validateTemplate } from '@/api/client';

const LINT_DEBOUNCE_MS = 500;

/** Strip a single outer pair of Jinja expression delimiters, if present. */
function stripJinjaDelimiters(text: string): string {
  const trimmed = text.trim();
  const match = /^\{\{\s*([\s\S]*?)\s*\}\}$/.exec(trimmed);
  return match ? match[1] : text;
}

export function ExpressionInput({
  flowId,
  nodeId,
  definitionOverride,
  value,
  onChange,
  placeholder,
  disabled,
  ariaLabel,
}: {
  flowId?: string;
  /** Node being edited — scopes picker step outputs to its predecessors */
  nodeId?: string;
  /** In-memory flow definition for unsaved graphs. Caller must memoize. */
  definitionOverride?: Record<string, unknown>;
  value: string;
  onChange: (val: string) => void;
  placeholder?: string;
  disabled?: boolean;
  ariaLabel?: string;
}) {
  const ref = useRef<HTMLInputElement>(null);
  const lintId = useId();
  const [lint, setLint] = useState<{ errors: string[]; warnings: string[] }>({
    errors: [],
    warnings: [],
  });
  const hasLintMessages = lint.errors.length > 0 || lint.warnings.length > 0;

  const trimmed = useMemo(() => value.trim(), [value]);

  useEffect(() => {
    if (!trimmed) {
      setLint({ errors: [], warnings: [] });
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      validateTemplate(`{{ ${trimmed} }}`, flowId)
        .then((result) => {
          if (!cancelled) {
            setLint({ errors: result.errors ?? [], warnings: result.warnings ?? [] });
          }
        })
        .catch(() => {
          // Lint is best-effort — network errors must not block editing
          if (!cancelled) {
            setLint({ errors: [], warnings: [] });
          }
        });
    }, LINT_DEBOUNCE_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [trimmed, flowId]);

  return (
    <div className="space-y-1 flex-1">
      <div className="flex items-center gap-2">
        <Input
          ref={ref}
          type="text"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder}
          disabled={disabled}
          aria-label={ariaLabel}
          aria-invalid={lint.errors.length > 0 || undefined}
          aria-describedby={hasLintMessages ? lintId : undefined}
          className={`flex-1 font-mono text-xs ${lint.errors.length ? 'border-destructive' : ''}`}
        />
        <VariablePicker
          flowId={flowId}
          nodeId={nodeId}
          context="flow"
          definitionOverride={definitionOverride}
          disabled={disabled}
          onInsert={(text) => {
            const bare = stripJinjaDelimiters(text);
            const { value: next, cursorPos } = insertAtCursor(ref.current, value, bare);
            onChange(next);
            requestAnimationFrame(() => {
              ref.current?.focus();
              ref.current?.setSelectionRange(cursorPos, cursorPos);
            });
          }}
        />
      </div>
      {hasLintMessages && (
        /* Programmatically associated with the input (aria-describedby) and
           announced on change so assistive tech hears lint results too. */
        <div id={lintId} role="status" aria-live="polite">
          {lint.errors.map((error, i) => (
            <p key={`${i}-${error}`} className="text-xs text-destructive">
              {error}
            </p>
          ))}
          {lint.warnings.map((warning, i) => (
            <p key={`${i}-${warning}`} className="text-xs text-warning">
              {warning}
            </p>
          ))}
        </div>
      )}
    </div>
  );
}
