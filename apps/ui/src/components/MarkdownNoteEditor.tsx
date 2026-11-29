// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MarkdownNoteEditor - the text editor for notes on flow and form canvases.
 *
 * A label, the Markdown editor (MarkdownNoteInput, built on
 * @uiw/react-md-editor) and a character counter. The editor is loaded on
 * first use, so the pages that can show a note editor do not carry it until
 * one is opened. Both note editors use this, so they look and behave the same.
 */

import { lazy, Suspense } from 'react';

import { Label } from '@/components/ui/label';

const MarkdownNoteInput = lazy(() => import('@/components/MarkdownNoteInput'));

interface MarkdownNoteEditorProps {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  maxLength: number;
  placeholder?: string;
  /** Starting height in pixels; the author can drag it taller. */
  height?: number;
  /** Classes for the label, to match the panel it sits in. */
  labelClassName?: string;
}

export function MarkdownNoteEditor({
  id,
  label,
  value,
  onChange,
  maxLength,
  placeholder,
  height = 220,
  labelClassName,
}: MarkdownNoteEditorProps) {
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id} className={labelClassName}>
        {label}
      </Label>
      <Suspense
        fallback={
          <div
            style={{ height }}
            className="flex items-center justify-center rounded-md border border-input text-xs text-muted-foreground"
          >
            Loading editor…
          </div>
        }
      >
        <MarkdownNoteInput
          id={id}
          value={value}
          onChange={onChange}
          maxLength={maxLength}
          placeholder={placeholder}
          height={height}
        />
      </Suspense>
      <p className="flex justify-between gap-2 text-[11px] text-muted-foreground">
        <span>Markdown supported. Links must start with https://.</span>
        <span className="shrink-0">
          {value.length}/{maxLength}
        </span>
      </p>
    </div>
  );
}
