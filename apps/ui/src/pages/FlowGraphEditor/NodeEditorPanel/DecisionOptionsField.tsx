// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * DecisionOptionsField - the option list of a decision node.
 *
 * Each option is an outcome handle `case:<id>`. The id follows the label
 * until it is edited by hand; renaming an id moves the edge on its handle and
 * deleting an option drops that edge (the editor's node-update cascade).
 */
import { useEffect, useMemo, useState } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import type { DecisionOption } from '../types';
import {
  DECISION_OPTION_ID_PATTERN,
  MAX_DECISION_OPTIONS,
  MAX_DECISION_OPTION_LABEL_LENGTH,
  MIN_DECISION_OPTIONS,
  decisionOptionProblems,
  deriveOptionId,
  isAutoOptionId,
  nextDecisionOption,
} from '../decisionOptions';
import { EmptyValue, FieldLabel, ReadOnlyMono, useReadOnlyMode } from './readOnly';

function OptionRow({
  option,
  index,
  otherIds,
  canDelete,
  onChange,
  onDelete,
}: {
  option: DecisionOption;
  index: number;
  otherIds: string[];
  canDelete: boolean;
  onChange: (index: number, next: DecisionOption) => void;
  onDelete: (index: number) => void;
}) {
  const [idDraft, setIdDraft] = useState(option.id);
  const [idError, setIdError] = useState<string | null>(null);

  // Follow id changes made elsewhere (label-derived ids, undo, reload).
  useEffect(() => {
    setIdDraft(option.id);
    setIdError(null);
  }, [option.id]);

  const handleLabelChange = (label: string) => {
    const id = isAutoOptionId(option, otherIds) ? deriveOptionId(label, otherIds) : option.id;
    onChange(index, { id, label });
  };

  const validateId = (value: string): string | null => {
    if (!DECISION_OPTION_ID_PATTERN.test(value)) {
      return 'Start with a letter; use letters, digits, _ or - (max 50).';
    }
    if (otherIds.includes(value)) {
      return `Another option already uses "${value}".`;
    }
    return null;
  };

  const commitId = () => {
    const value = idDraft.trim();
    if (value === option.id) {
      setIdDraft(option.id);
      setIdError(null);
      return;
    }
    const error = validateId(value);
    if (error) {
      // Keep the wired id; say why the edit was not taken.
      setIdError(error);
      setIdDraft(option.id);
      return;
    }
    setIdError(null);
    onChange(index, { ...option, id: value });
  };

  return (
    <div className="rounded-md border border-border bg-muted/20 p-2 space-y-1.5">
      <div className="flex items-center gap-1.5">
        <Input
          value={option.label}
          onChange={(e) => handleLabelChange(e.target.value)}
          placeholder="Option label"
          maxLength={MAX_DECISION_OPTION_LABEL_LENGTH}
          className="h-7 text-xs"
          aria-label={`Option ${index + 1} label`}
        />
        <Button
          variant="ghost"
          size="icon"
          className="h-7 w-7 shrink-0 text-muted-foreground hover:text-destructive"
          onClick={() => onDelete(index)}
          disabled={!canDelete}
          aria-label={`Delete option ${index + 1}`}
          title={
            canDelete
              ? 'Delete option'
              : `A decision needs at least ${MIN_DECISION_OPTIONS} options`
          }
        >
          <Trash2 className="w-3.5 h-3.5" />
        </Button>
      </div>
      <div className="flex items-center gap-1.5">
        <span className="text-[11px] text-muted-foreground shrink-0">id</span>
        <Input
          value={idDraft}
          onChange={(e) => {
            setIdDraft(e.target.value);
            setIdError(null);
          }}
          onBlur={commitId}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              commitId();
            } else if (e.key === 'Escape') {
              setIdDraft(option.id);
              setIdError(null);
            }
          }}
          className="h-6 font-mono text-[11px]"
          aria-label={`Option ${index + 1} id`}
          aria-invalid={idError ? true : undefined}
        />
      </div>
      {idError && <p className="text-xs text-destructive">{idError}</p>}
    </div>
  );
}

export function DecisionOptionsField({
  options,
  onChange,
}: {
  options: DecisionOption[];
  onChange: (options: DecisionOption[]) => void;
}) {
  const readOnly = useReadOnlyMode();
  const problems = useMemo(() => decisionOptionProblems(options), [options]);

  if (readOnly) {
    return (
      <div className="space-y-1.5">
        <FieldLabel>Options</FieldLabel>
        <div className="space-y-1.5">
          {options.map((option) => (
            <div
              key={option.id}
              className="flex items-center justify-between gap-2 rounded-md border border-border bg-muted/20 px-2 py-1.5"
            >
              <p className="text-xs font-medium">{option.label || <EmptyValue />}</p>
              <ReadOnlyMono>{option.id}</ReadOnlyMono>
            </div>
          ))}
          {options.length === 0 && (
            <p className="text-xs text-muted-foreground italic px-1">No options.</p>
          )}
        </div>
      </div>
    );
  }

  const handleChange = (index: number, next: DecisionOption) => {
    onChange(options.map((o, i) => (i === index ? next : o)));
  };

  const handleDelete = (index: number) => {
    onChange(options.filter((_, i) => i !== index));
  };

  const handleAdd = () => {
    onChange([...options, nextDecisionOption(options)]);
  };

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between">
        <FieldLabel>Options</FieldLabel>
        <Button
          variant="outline"
          size="sm"
          className="h-7 gap-1"
          onClick={handleAdd}
          disabled={options.length >= MAX_DECISION_OPTIONS}
          title={
            options.length >= MAX_DECISION_OPTIONS
              ? `A decision can have at most ${MAX_DECISION_OPTIONS} options`
              : undefined
          }
        >
          <Plus className="w-3.5 h-3.5" />
          Add option
        </Button>
      </div>
      <div className="space-y-1.5">
        {options.map((option, index) => (
          <OptionRow
            // Index key: an option's id changes while its label is typed, and
            // the row must keep focus through that.
            key={index}
            option={option}
            index={index}
            otherIds={options.filter((_, i) => i !== index).map((o) => o.id)}
            canDelete={options.length > MIN_DECISION_OPTIONS}
            onChange={handleChange}
            onDelete={handleDelete}
          />
        ))}
      </div>
      {problems.length > 0 && (
        <div role="status" aria-live="polite" className="space-y-0.5">
          {problems.map((problem, i) => (
            <p key={`${i}-${problem}`} className="text-xs text-warning">
              {problem}
            </p>
          ))}
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        Each option is an output of the node; the run continues down the edge of the option the
        person picks. Every option must be wired to a next node. Deleting an option also removes the
        edge connected to it.
      </p>
    </div>
  );
}
