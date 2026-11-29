// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useRef } from 'react';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { Button } from '@/components/ui/button';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { insertAtCursor } from '@/lib/insertAtCursor';
import { ReadOnlyBlock, ReadOnlyField, useReadOnlyMode } from './readOnly';

type PickerContext = 'notification_template' | 'approval_template' | 'notification_step';

interface NotificationTemplateFieldsProps {
  /** Prefix for input ids (must be unique on the page). */
  idPrefix: string;
  titleLabel?: string;
  bodyLabel?: string;
  /** Backend-owned default templates (used for prefill + reset comparison). */
  defaultTitle: string;
  defaultBody: string;
  defaultsLoading: boolean;
  /** Stored per-node override; undefined means "use the default". */
  titleOverride: string | undefined;
  bodyOverride: string | undefined;
  /**
   * Persist a change. The caller is responsible for clearing the override when
   * the value is empty or equals the default (so only real overrides are stored).
   */
  onChange: (field: 'title' | 'body', value: string) => void;
  /** VariablePicker scope. 'notification_step' also offers preceding step outputs. */
  pickerContext: PickerContext;
  /** Flow/node ids enable predecessor step-output candidates in the picker. */
  flowId?: string;
  nodeId?: string;
  /** Unsaved in-memory flow graph, so step outputs reflect pending edits. */
  definitionOverride?: Record<string, unknown>;
  bodyRows?: number;
}

/**
 * Title + body notification message template editor with backend-owned defaults,
 * per-node override, reset, and a context-aware VariablePicker. Shared by the
 * approval node editor and the in-flow notification handler so both behave the
 * same.
 */
export function NotificationTemplateFields({
  idPrefix,
  titleLabel = 'Notification title template',
  bodyLabel = 'Notification body template',
  defaultTitle,
  defaultBody,
  defaultsLoading,
  titleOverride,
  bodyOverride,
  onChange,
  pickerContext,
  flowId,
  nodeId,
  definitionOverride,
  bodyRows = 16,
}: NotificationTemplateFieldsProps) {
  const titleRef = useRef<HTMLInputElement>(null);
  const bodyRef = useRef<HTMLTextAreaElement>(null);
  const readOnly = useReadOnlyMode();

  const titleValue = titleOverride ?? defaultTitle;
  const bodyValue = bodyOverride ?? defaultBody;

  // A read-only panel shows what this node overrides. The defaults belong to
  // the backend and are the same for every node, so naming them is enough -
  // and it keeps the view-only screens from fetching them.
  if (readOnly) {
    return (
      <>
        <ReadOnlyField label={titleLabel}>
          {titleOverride ? (
            <ReadOnlyBlock>{titleOverride}</ReadOnlyBlock>
          ) : (
            <span className="text-muted-foreground italic">Default template</span>
          )}
        </ReadOnlyField>
        <ReadOnlyField label={bodyLabel}>
          {bodyOverride ? (
            <ReadOnlyBlock>{bodyOverride}</ReadOnlyBlock>
          ) : (
            <span className="text-muted-foreground italic">Default template</span>
          )}
        </ReadOnlyField>
      </>
    );
  }

  const handleInsert = (
    field: 'title' | 'body',
    element: HTMLInputElement | HTMLTextAreaElement | null,
    currentValue: string,
    text: string,
  ) => {
    const { value, cursorPos } = insertAtCursor(element, currentValue, text);
    onChange(field, value);
    requestAnimationFrame(() => {
      element?.setSelectionRange(cursorPos, cursorPos);
      element?.focus();
    });
  };

  return (
    <>
      <div className="space-y-1.5">
        <div className="flex items-center justify-between gap-3">
          <Label htmlFor={`${idPrefix}-title`}>{titleLabel}</Label>
          <div className="flex items-center gap-1">
            <VariablePicker
              context={pickerContext}
              flowId={flowId}
              nodeId={nodeId}
              definitionOverride={definitionOverride}
              disabled={defaultsLoading}
              onInsert={(text) => handleInsert('title', titleRef.current, titleValue, text)}
            />
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={defaultsLoading || titleOverride === undefined}
              onClick={() => onChange('title', defaultTitle)}
            >
              Reset
            </Button>
          </div>
        </div>
        <Input
          ref={titleRef}
          id={`${idPrefix}-title`}
          value={titleValue}
          disabled={defaultsLoading}
          onChange={(e) => onChange('title', e.target.value)}
          className="font-mono text-xs"
        />
      </div>

      <div className="space-y-1.5">
        <div className="flex items-center justify-between gap-3">
          <Label htmlFor={`${idPrefix}-body`}>{bodyLabel}</Label>
          <div className="flex items-center gap-1">
            <VariablePicker
              context={pickerContext}
              flowId={flowId}
              nodeId={nodeId}
              definitionOverride={definitionOverride}
              disabled={defaultsLoading}
              onInsert={(text) => handleInsert('body', bodyRef.current, bodyValue, text)}
            />
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={defaultsLoading || bodyOverride === undefined}
              onClick={() => onChange('body', defaultBody)}
            >
              Reset
            </Button>
          </div>
        </div>
        <Textarea
          ref={bodyRef}
          id={`${idPrefix}-body`}
          value={bodyValue}
          disabled={defaultsLoading}
          onChange={(e) => onChange('body', e.target.value)}
          rows={bodyRows}
          className="font-mono text-xs"
        />
      </div>
    </>
  );
}
