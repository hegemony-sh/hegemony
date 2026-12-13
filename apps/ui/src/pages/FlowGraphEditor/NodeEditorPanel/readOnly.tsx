// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Read-only mode for the node editor panel.
 *
 * The flow detail page, the run graph and a git-readonly flow all show the
 * same node panel the flow editor shows, minus the ability to change
 * anything. Rather than a second hand-written viewer that drifts from the
 * editor - which is exactly what happened to the old NodeDetailPanel - the
 * editor components read this context and swap their controls for static
 * value rows. A field added to the editor therefore shows up on every
 * read-only screen without a second edit.
 *
 * Values render as text, not as disabled inputs: a disabled input sits at half
 * opacity and cannot be selected, and reading a step's configuration is the
 * whole point of these screens.
 */
import { createContext, useContext } from 'react';
import { Badge } from '@/components/ui/badge';
import { Label } from '@/components/ui/label';
import { cn } from '@/lib/utils';
import { readGitSources } from '../gitSources';
import type { FieldSchema } from '../handlerTypes';

const ReadOnlyModeContext = createContext(false);

/** Publishes the panel's mode to every field component beneath it. */
export function ReadOnlyModeProvider({
  readOnly,
  children,
}: {
  readOnly: boolean;
  children: React.ReactNode;
}) {
  return <ReadOnlyModeContext.Provider value={readOnly}>{children}</ReadOnlyModeContext.Provider>;
}

/** True when the surrounding node panel may not be edited. */
export function useReadOnlyMode(): boolean {
  return useContext(ReadOnlyModeContext);
}

/** Placeholder for a field the author left empty. */
export function EmptyValue() {
  return <span className="text-muted-foreground italic">—</span>;
}

/** One label/value row, the read-only counterpart of a labelled input. */
export function ReadOnlyField({
  label,
  hint,
  children,
}: {
  label: React.ReactNode;
  hint?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div className="space-y-0.5">
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <div className="text-sm">{children}</div>
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </div>
  );
}

/**
 * The label above a field, whichever face the panel is showing.
 *
 * A read-only panel has no control for a `<label>` to point at, and a label
 * that labels nothing is announced as one by a screen reader, so it becomes
 * plain text - styled like the label rows the schema fields render, so both
 * kinds of row read alike.
 *
 * A caller's className merges with that styling rather than replacing it: a
 * partial override such as `font-normal` should change the weight and leave
 * the size and colour alone, which is what it does on the editable Label.
 */
export function FieldLabel({
  htmlFor,
  id,
  className,
  children,
}: {
  htmlFor?: string;
  id?: string;
  className?: string;
  children: React.ReactNode;
}) {
  const readOnly = useReadOnlyMode();
  if (readOnly) {
    return (
      <p id={id} className={cn('text-xs font-medium text-muted-foreground', className)}>
        {children}
      </p>
    );
  }
  return (
    <Label id={id} htmlFor={htmlFor} className={className}>
      {children}
    </Label>
  );
}

/** A monospace value: node ids, handler ids, expressions. */
export function ReadOnlyMono({ children }: { children: React.ReactNode }) {
  return (
    <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-xs">{children}</code>
  );
}

/** Section heading matching the editor's uppercase group labels. */
export function ReadOnlySectionLabel({ children }: { children: React.ReactNode }) {
  return (
    <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
      {children}
    </p>
  );
}

/** A yes/no value, shown the way the editor's segmented control reads. */
export function ReadOnlyBoolean({ value }: { value: boolean }) {
  return <Badge variant="outline">{value ? 'Yes' : 'No'}</Badge>;
}

/** A multi-line block: messages, templates, JSON. */
export function ReadOnlyBlock({ children }: { children: React.ReactNode }) {
  return (
    <pre className="overflow-x-auto whitespace-pre-wrap rounded bg-muted px-2 py-1 font-mono text-xs">
      {children}
    </pre>
  );
}

/** A list of plain values. */
export function ReadOnlyList({ items }: { items: readonly string[] }) {
  if (items.length === 0) {
    return <EmptyValue />;
  }
  return (
    <ul className="space-y-0.5">
      {items.map((item, idx) => (
        <li key={`${idx}-${item}`} className="break-all">
          {item}
        </li>
      ))}
    </ul>
  );
}

/**
 * A plain value in place of an input: the read-only half of a labelled control.
 *
 * The label and helper text around it stay shared with the editor, so a
 * read-only panel reads like the editor rather than like a second screen.
 */
export function ReadOnlyText({
  value,
  multiline = false,
  mono = false,
}: {
  value: string | number | null | undefined;
  /** Render in a bordered block, for messages and templates. */
  multiline?: boolean;
  mono?: boolean;
}) {
  const text = value === null || value === undefined ? '' : String(value);
  if (!text) {
    return <EmptyValue />;
  }
  if (multiline) {
    return <ReadOnlyBlock>{text}</ReadOnlyBlock>;
  }
  return <p className={`text-sm break-all${mono ? ' font-mono' : ''}`}>{text}</p>;
}

/** A select's chosen option, by label rather than stored value. */
export function ReadOnlySelectValue({
  value,
  options,
}: {
  value: string | undefined;
  options: ReadonlyArray<{ value: string; label: string }>;
}) {
  if (!value) {
    return <EmptyValue />;
  }
  const option = options.find((candidate) => candidate.value === value);
  return <Badge variant="outline">{option ? option.label : value}</Badge>;
}

/**
 * Format a schema field's value for display.
 *
 * Takes the field, not just its type, so a select shows the option label the
 * editor would show rather than the raw stored value.
 */
export function renderReadOnlyValue(field: FieldSchema, value: unknown): React.ReactNode {
  if (value === undefined || value === null || value === '') {
    return <EmptyValue />;
  }

  if (typeof value === 'boolean') {
    return <ReadOnlyBoolean value={value} />;
  }

  if (Array.isArray(value)) {
    if (value.length === 0) {
      return <EmptyValue />;
    }
    // inline-files carry {path, content}; show the paths, the content is the file.
    if (field.type === 'inline-files') {
      return (
        <ReadOnlyList
          items={value.map((item) =>
            item && typeof item === 'object' && 'path' in item
              ? String((item as { path: unknown }).path ?? '')
              : String(item),
          )}
        />
      );
    }
    // cli-prompts carry {command, expect, answer, repeat}; one line per question.
    if (field.type === 'cli-prompts') {
      return (
        <ReadOnlyList
          items={value.map((item) => {
            const entry = (item && typeof item === 'object' ? item : {}) as Record<string, unknown>;
            const command = String(entry.command ?? '') || 'any command';
            const answer = String(entry.answer ?? '') || 'Enter';
            const repeat = entry.repeat === true ? ', every time' : '';
            return `${command}: ${String(entry.expect ?? '')} → ${answer}${repeat}`;
          })}
        />
      );
    }
    // git-sources carry {repository, ref, path, mount}; one line per folder.
    if (field.type === 'git-sources') {
      return (
        <ReadOnlyList
          items={readGitSources(value).map((entry) => {
            const ref = entry.ref ? `@${entry.ref}` : '';
            const path = entry.path ? `:${entry.path}` : '';
            const mount = entry.mount ?? `/sources/${entry.repository}`;
            return `${entry.repository}${ref}${path} → ${mount}`;
          })}
        />
      );
    }
    return (
      <ReadOnlyList
        items={value.map((item) =>
          typeof item === 'object' && item !== null ? JSON.stringify(item) : String(item),
        )}
      />
    );
  }

  if (typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>);
    if (entries.length === 0) {
      return <EmptyValue />;
    }
    if (field.type === 'env-vars' || field.type === 'key-value') {
      return (
        <ul className="space-y-0.5 font-mono text-xs">
          {entries.map(([key, entryValue]) => (
            <li key={key} className="break-all">
              {key}={String(entryValue ?? '')}
            </li>
          ))}
        </ul>
      );
    }
    return <ReadOnlyBlock>{JSON.stringify(value, null, 2)}</ReadOnlyBlock>;
  }

  if (field.type === 'select' || field.type === 'destination-select') {
    const option = field.options?.find((candidate) => candidate.value === value);
    return <span className="break-all">{option ? option.label : String(value)}</span>;
  }

  if (field.type === 'textarea' || field.type === 'commands') {
    const text = String(value);
    return text.includes('\n') ? (
      <ReadOnlyBlock>{text}</ReadOnlyBlock>
    ) : (
      <span className="break-all">{text}</span>
    );
  }

  return <span className="break-all">{String(value)}</span>;
}
