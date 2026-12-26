// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Runtime form renderer — normal sectioned form from a CompiledInterfaceContract.
 * Matches the canonical operator view mockup:
 *  - Numbered section cards with fields in a responsive grid (up to 4 cols)
 *  - iOS-style toggle for boolean fields
 *  - Helper text derived from edge conditions / option source filters
 *  - Run Summary sidebar (when used as RunFlowForm)
 *  - Save as Schedule + Start Run footer (when used as RunFlowForm)
 */

import { Calendar, CheckCircle2, ChevronDown, CircleX, TriangleAlert } from 'lucide-react';
import type { CSSProperties } from 'react';
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';

import type {
  CompiledField,
  CompiledInterfaceContract,
  CompiledNote,
  CompiledSection,
  InterfacePreviewResolveResponse,
} from '../../api/contract';
import { SafeMarkdown } from '../../components/SafeMarkdown';
import { RepositoryFileRefPicker } from '../../components/flow/RepositoryFileRefPicker';
import { fileFieldLimits, formatFileRef, readFileRefs } from '../../lib/fileRefs';
import { formatInputValue } from '../../lib/maintenanceWindow';
import { TimeWindowInput, type TimeWindowValue } from '../../components/TimeWindowInput';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { MultiSelect } from '../../components/ui/multi-select';
import { SearchableSelect } from '../../components/ui/searchable-select';
import { Textarea } from '../../components/ui/textarea';
import { NULL_FILTER_VALUE } from './optionSourceAuthoring';
import {
  TargetDevicePickerDialog,
  type LockedDeviceFilters,
} from '../../components/flow/TargetDevicePickerDialog';
import {
  describeDeviceQuery,
  isDeviceQueryValue,
  normalizeDeviceIdList,
} from '../../lib/deviceIdList';
import { useDevicesByIds, useInterfaceOptions, usePreviewResolve } from '../../lib/queries';
import {
  conditionFieldIds,
  contractConditionState,
  evaluateContractCondition,
} from '../../lib/validation';
import { collectContractIssues, isContractReady, type ContractFieldIssue } from './validation';

// ── Public types ──────────────────────────────────────────────────────────────

export interface RuntimeFormValues {
  [fieldId: string]: unknown;
}

interface RuntimeFormRendererProps {
  contract: CompiledInterfaceContract;
  flowId: string;
  version?: number | null;
  mode?: 'run' | 'schedule' | 'approval';
  values: RuntimeFormValues;
  onChange: (values: RuntimeFormValues) => void;
  /**
   * How many times the operator has tried to submit the form and was stopped
   * by a problem. Until then a value that breaks a rule gets a hint (amber);
   * after an attempt every problem shows as an error (red) until its field is
   * edited again, and the first one is scrolled into view.
   */
  submitAttempt?: number;
}

/**
 * What the form says under each field: its problems, and whether they show as
 * errors (after a submit attempt) or as hints (while the operator is typing).
 */
const FieldFeedbackContext = createContext<{
  issues: Map<string, ContractFieldIssue>;
  isError: (fieldId: string) => boolean;
}>({ issues: new Map(), isError: () => false });

/** Labels of the options each dynamic select has loaded, keyed by field id then
 * option value. Dynamic sources submit opaque values (a site UUID, a provider
 * id), so the only place their human-readable label exists on the client is the
 * select that fetched them — cascade hints on *other* fields read it from here
 * instead of printing the raw value. */
type OptionLabelMap = Record<string, Record<string, string>>;

const OptionLabelContext = createContext<{
  labels: OptionLabelMap;
  register: (fieldId: string, labels: Record<string, string>) => void;
}>({ labels: {}, register: () => {} });

// ── Main renderer (used in RunFlowForm / ScheduleForm) ────────────────────────

export function RuntimeFormRenderer({
  contract,
  flowId,
  version,
  mode: _mode = 'run',
  values,
  onChange,
  submitAttempt = 0,
}: RuntimeFormRendererProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  // Fields edited since the last submit attempt: their problems are hints
  // again, since the operator is working on them.
  const [editedSinceAttempt, setEditedSinceAttempt] = useState<ReadonlySet<string>>(new Set());
  // The refused submit whose problems show as errors, and the form it was made
  // on: another flow or version starts with hints again.
  const [attempt, setAttempt] = useState<{
    count: number;
    contract: CompiledInterfaceContract;
  } | null>(null);
  const contractRef = useRef(contract);
  contractRef.current = contract;
  // The counter this form mounted with belongs to an earlier form (the page
  // keeps it across a flow or version change), so only a later one counts.
  const handledAttempt = useRef(submitAttempt);
  const issues = useMemo(() => {
    const byField = new Map<string, ContractFieldIssue>();
    for (const issue of collectContractIssues(contract, values as Record<string, unknown>)) {
      byField.set(issue.fieldId, issue);
    }
    return byField;
    // A submit attempt checks again: a rule that reads the clock (a window
    // that must start an hour from now) may fail now with no edit made.
  }, [contract, values, attempt]);
  const feedback = useMemo(
    () => ({
      issues,
      isError: (fieldId: string) =>
        attempt?.contract === contract && !editedSinceAttempt.has(fieldId),
    }),
    [issues, attempt, contract, editedSinceAttempt],
  );

  useEffect(() => {
    if (submitAttempt === handledAttempt.current) return;
    handledAttempt.current = submitAttempt;
    // Both updates land in one render, so the errors below are this attempt's.
    setAttempt({ count: submitAttempt, contract: contractRef.current });
    setEditedSinceAttempt(new Set());
  }, [submitAttempt]);

  // Runs once per attempt, in the render that shows its errors: bring the
  // first one into view.
  useEffect(() => {
    if (!attempt) return;
    const first = containerRef.current?.querySelector<HTMLElement>('[data-field-state="error"]');
    if (!first) return;
    // The browser stopped the submit on one of the page's own required
    // inputs and focused it: leave the operator there.
    if (document.activeElement?.matches(':invalid')) return;
    first.scrollIntoView({ block: 'center', behavior: 'smooth' });
    // A disabled control (a select with no options) cannot take focus: the
    // field itself does then, so the cursor still lands on the first error.
    const control = first.querySelector<HTMLElement>(
      'input:not(:disabled), textarea:not(:disabled), select:not(:disabled), button:not(:disabled), [tabindex]:not([tabindex="-1"])',
    );
    (control ?? first).focus({ preventScroll: true });
  }, [attempt]);

  useEffect(() => {
    const seeds: RuntimeFormValues = {};
    for (const [fieldId, field] of Object.entries(contract.fields ?? {})) {
      if (Object.prototype.hasOwnProperty.call(values, fieldId)) continue;
      if (field.type === 'core.bool') {
        seeds[fieldId] = field.default_value != null ? Boolean(field.default_value) : false;
      } else if (
        field.option_source &&
        field.default_value != null &&
        field.routes_to !== 'related_targets'
      ) {
        // Seed option-field defaults so single-selects with clearing disabled
        // start on their default instead of a blank state.
        seeds[fieldId] = field.default_value;
      }
    }

    if (Object.keys(seeds).length > 0) {
      onChange({ ...seeds, ...values });
    }
  }, [contract, values, onChange]);

  const setField = useCallback(
    (fieldId: string, value: unknown) => {
      if (attempt) {
        setEditedSinceAttempt((previous) =>
          previous.has(fieldId) ? previous : new Set(previous).add(fieldId),
        );
      }
      onChange({ ...values, [fieldId]: value });
    },
    [values, onChange, attempt],
  );

  const [optionLabels, setOptionLabels] = useState<OptionLabelMap>({});
  const registerOptionLabels = useCallback((fieldId: string, labels: Record<string, string>) => {
    setOptionLabels((previous) => {
      const existing = previous[fieldId] ?? {};
      let changed = false;
      const merged = { ...existing };
      for (const [value, label] of Object.entries(labels)) {
        if (merged[value] !== label) {
          merged[value] = label;
          changed = true;
        }
      }
      // Merge rather than replace: a narrowed (searched or cascaded) fetch
      // must not forget the label of an already-selected value.
      return changed ? { ...previous, [fieldId]: merged } : previous;
    });
  }, []);
  const optionLabelRegistry = useMemo(
    () => ({ labels: optionLabels, register: registerOptionLabels }),
    [optionLabels, registerOptionLabels],
  );

  const sections = contract.sections ?? [];
  // Group sections into page rows. Sections sharing a `row_index` sit
  // side-by-side and split the page width equally; rows read top-to-bottom.
  const sectionRows = groupByRow(sections);
  let sectionCounter = 0;

  return (
    <OptionLabelContext.Provider value={optionLabelRegistry}>
      <FieldFeedbackContext.Provider value={feedback}>
        <div className="space-y-4" ref={containerRef}>
          {sectionRows.map((row, ri) => {
            const rendered = row.map((section) => {
              // Untitled sections hold loose fields and notes; they get no number.
              if (section.title) sectionCounter += 1;
              return (
                <FormSection
                  key={section.id}
                  sectionNumber={sectionCounter}
                  section={section}
                  fields={contract.fields ?? {}}
                  notes={contract.notes ?? {}}
                  values={values}
                  flowId={flowId}
                  version={version}
                  onFieldChange={setField}
                />
              );
            });
            if (row.length <= 1) return rendered;
            // Multiple sections on one row → equal split at md+, stacked on mobile.
            return (
              <div
                key={`row-${ri}`}
                className="grid grid-cols-1 gap-4 md:[grid-template-columns:var(--section-cols)]"
                style={
                  { '--section-cols': `repeat(${row.length}, minmax(0, 1fr))` } as CSSProperties
                }
              >
                {rendered}
              </div>
            );
          })}
        </div>
      </FieldFeedbackContext.Provider>
    </OptionLabelContext.Provider>
  );
}

// Group an ordered list of sections into rows by `row_index`. Sections that
// predate the row model (no `row_index`) each get their own row (stacked).
function groupByRow(sections: CompiledSection[]): CompiledSection[][] {
  const groups = new Map<number, CompiledSection[]>();
  sections.forEach((s, i) => {
    const key = s.row_index ?? i;
    const arr = groups.get(key);
    if (arr) arr.push(s);
    else groups.set(key, [s]);
  });
  return [...groups.keys()].sort((a, b) => a - b).map((k) => groups.get(k)!);
}

// ── Designer Preview (no Run Summary, no footer) ──────────────────────────────

export function RuntimeFormPreview({
  contract,
  flowId,
  version,
}: {
  contract: CompiledInterfaceContract;
  flowId: string;
  version?: number | null;
}) {
  const [values, setValues] = useState<RuntimeFormValues>({});
  const previewResolve = usePreviewResolve();
  const mutatePreviewResolve = previewResolve.mutate;
  const [resolvedPreview, setResolvedPreview] = useState<InterfacePreviewResolveResponse | null>(
    null,
  );
  const requestSeqRef = useRef(0);

  useEffect(() => {
    if (!flowId) return;

    const seq = ++requestSeqRef.current;
    const timer = window.setTimeout(() => {
      mutatePreviewResolve(
        {
          flowId,
          version,
          body: { submitted_values: values as Record<string, unknown> },
        },
        {
          onSuccess: (data) => {
            if (requestSeqRef.current === seq) {
              setResolvedPreview(data);
            }
          },
        },
      );
    }, 200);

    return () => window.clearTimeout(timer);
  }, [flowId, mutatePreviewResolve, values, version]);

  return (
    <div className="overflow-auto h-full p-6 bg-background">
      <div className="space-y-6">
        <RuntimeFormRenderer
          contract={contract}
          flowId={flowId}
          version={version}
          mode="run"
          values={values}
          onChange={setValues}
        />

        <div className="rounded-xl border border-border bg-card overflow-hidden">
          <div className="border-b border-border px-4 py-3">
            <p className="text-sm font-semibold text-foreground">Rendered variables</p>
            <p className="text-xs text-muted-foreground">
              Values as flow steps see them: <code>{'{{ inputs.* }}'}</code> and targets (devices)
              under <code>related_targets</code>.
            </p>
          </div>
          <div className="space-y-3 px-4 py-4">
            {previewResolve.error && (
              <div className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive">
                Failed to preview-resolve variables. Check API logs for details.
              </div>
            )}

            {resolvedPreview?.errors?.length ? (
              <div className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2">
                <p className="text-xs font-medium text-destructive">Preview errors</p>
                <ul className="mt-1 list-disc pl-4 text-xs text-destructive space-y-0.5">
                  {resolvedPreview.errors.map((err) => (
                    <li key={err}>{err}</li>
                  ))}
                </ul>
              </div>
            ) : null}

            {resolvedPreview?.warnings?.length ? (
              <div className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 dark:border-amber-700 dark:bg-amber-950/30">
                <p className="text-xs font-medium text-amber-700 dark:text-amber-300">
                  Preview warnings
                </p>
                <ul className="mt-1 list-disc pl-4 text-xs text-amber-700 dark:text-amber-300 space-y-0.5">
                  {resolvedPreview.warnings.map((warning) => (
                    <li key={warning}>{warning}</li>
                  ))}
                </ul>
              </div>
            ) : null}

            <pre className="overflow-auto rounded-md border border-border bg-muted/30 p-3 font-mono text-xs whitespace-pre-wrap break-all">
              {JSON.stringify(
                {
                  inputs: resolvedPreview?.resolved ?? {},
                  related_targets: resolvedPreview?.related_targets ?? {},
                },
                null,
                2,
              )}
            </pre>

            {previewResolve.isPending && (
              <p className="text-xs text-muted-foreground">Updating rendered variables…</p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

// ── Full run-start view (with Run Summary sidebar + footer) ───────────────────

export interface RunFormViewProps {
  contract: CompiledInterfaceContract;
  flowId: string;
  flowName: string;
  values: RuntimeFormValues;
  onChange: (values: RuntimeFormValues) => void;
  onStartRun: () => void;
  onSaveAsSchedule?: () => void;
  isSubmitting?: boolean;
}

export function RunFormView({
  contract,
  flowId,
  flowName: _flowName,
  values,
  onChange,
  onStartRun,
  onSaveAsSchedule,
  isSubmitting,
}: RunFormViewProps) {
  const isReady = isContractReady(contract, values);

  return (
    <div className="flex gap-6 items-start">
      {/* Left: form */}
      <div className="flex-1 min-w-0 space-y-4">
        <RuntimeFormRenderer
          contract={contract}
          flowId={flowId}
          mode="run"
          values={values}
          onChange={onChange}
        />
      </div>

      {/* Right: Run Summary */}
      <div className="w-64 shrink-0 space-y-4 sticky top-0">
        <div className="rounded-lg border border-border bg-card p-4 space-y-3">
          <p className="text-sm font-semibold text-foreground">Run Summary</p>
          <div className="space-y-2">
            {(contract.sections ?? []).flatMap((s) =>
              (s.rows ?? [])
                .flatMap((r) => r.field_ids ?? [])
                .map((fid) => {
                  const field = contract.fields?.[fid];
                  const val = values[fid];
                  // Don't summarise hidden fields — their value is dropped at run
                  // creation, so showing it here would be misleading.
                  const visible =
                    !field?.visible_when || evaluateContractCondition(field.visible_when, values);
                  if (!field || val === undefined || !visible) return null;
                  return (
                    <div key={fid} className="flex items-start gap-2">
                      <span className="text-xs text-muted-foreground w-28 shrink-0 pt-0.5 truncate">
                        {field.label}
                      </span>
                      <span
                        className={`text-xs font-medium break-all ${
                          field.type === 'core.bool'
                            ? val
                              ? 'text-green-600 dark:text-green-400'
                              : 'text-muted-foreground'
                            : 'text-foreground'
                        }`}
                      >
                        {field.type === 'core.bool'
                          ? val
                            ? 'Enabled'
                            : 'Disabled'
                          : formatInputValue(val)}
                      </span>
                    </div>
                  );
                }),
            )}
          </div>

          {/* Ready state */}
          {isReady ? (
            <div className="flex items-start gap-2 rounded-lg bg-green-50 dark:bg-green-950/30 border border-green-200 dark:border-green-800 px-3 py-2.5 mt-2">
              <CheckCircle2 className="h-4 w-4 text-green-600 dark:text-green-400 shrink-0 mt-0.5" />
              <div>
                <p className="text-xs font-semibold text-green-800 dark:text-green-300">
                  Ready to start
                </p>
                <p className="text-[11px] text-green-700 dark:text-green-400">
                  All required fields are complete and validations passed.
                </p>
              </div>
            </div>
          ) : (
            <div className="rounded-lg bg-muted px-3 py-2.5 mt-2">
              <p className="text-xs text-muted-foreground">Fill in all required fields to start</p>
            </div>
          )}
        </div>

        {/* Footer buttons */}
        <div className="flex flex-col gap-2">
          {onSaveAsSchedule && (
            <Button
              variant="outline"
              className="w-full gap-2"
              onClick={onSaveAsSchedule}
              type="button"
            >
              <Calendar className="h-4 w-4" />
              Save as Schedule
            </Button>
          )}
          <Button
            className="w-full gap-2"
            onClick={onStartRun}
            disabled={!isReady || isSubmitting}
            type="button"
          >
            <CheckCircle2 className="h-4 w-4" />
            {isSubmitting ? 'Starting…' : 'Start Run'}
          </Button>
        </div>
      </div>
    </div>
  );
}

// ── Section ───────────────────────────────────────────────────────────────────

function FormSection({
  sectionNumber,
  section,
  fields,
  notes,
  values,
  flowId,
  version,
  onFieldChange,
}: {
  sectionNumber: number;
  section: CompiledSection;
  fields: Record<string, CompiledField>;
  notes: Record<string, CompiledNote>;
  values: RuntimeFormValues;
  flowId: string;
  version?: number | null;
  onFieldChange: (id: string, value: unknown) => void;
}) {
  const isVisible = (id: string) => {
    const f = fields[id];
    if (!f) return false;
    if (f.visible_when && !evaluateContractCondition(f.visible_when, values)) return false;
    return true;
  };

  const rows = section.rows ?? [];

  const rowNotes = (row: { note_ids?: string[] }) => (row.note_ids ?? []).filter((id) => notes[id]);

  // Hide the whole section when none of its fields are visible (view mode)
  // and it holds no notes.
  const hasContent = rows.some(
    (row) => (row.field_ids ?? []).some(isVisible) || rowNotes(row).length > 0,
  );
  if (!hasContent) return null;

  const renderField = (fieldId: string) => {
    const field = fields[fieldId];
    if (!field) return null;
    return (
      <FieldRenderer
        key={fieldId}
        fieldId={fieldId}
        field={field}
        fields={fields}
        values={values}
        flowId={flowId}
        version={version}
        onChange={onFieldChange}
      />
    );
  };

  // An untitled section holds the fields and notes placed outside every
  // section on the canvas. It has no header, and when it holds only notes
  // they stand on the page without a card around them.
  const untitled = !section.title;
  const notesOnly = untitled && rows.every((row) => (row.field_ids ?? []).length === 0);

  const body = (
    <div className={notesOnly ? 'space-y-3' : 'px-5 py-4 space-y-5'}>
      {rows.map((row, rowIdx) => {
        // A note row: display-only instruction blocks, never inputs.
        const noteIds = rowNotes(row);
        if (noteIds.length > 0) {
          return (
            <div
              key={rowIdx}
              className="grid grid-cols-1 gap-x-6 gap-y-3 sm:[grid-template-columns:var(--row-cols)]"
              style={{ '--row-cols': `repeat(${noteIds.length}, minmax(0, 1fr))` } as CSSProperties}
            >
              {noteIds.map((noteId) => (
                <FormNote key={noteId} note={notes[noteId]} />
              ))}
            </div>
          );
        }
        const vis = (row.field_ids ?? []).filter(isVisible);
        if (vis.length === 0) return null;
        // Equal split at >=sm; stacked on mobile.
        return (
          <div
            key={rowIdx}
            className="grid grid-cols-1 gap-x-6 gap-y-5 sm:[grid-template-columns:var(--row-cols)]"
            style={{ '--row-cols': `repeat(${vis.length}, minmax(0, 1fr))` } as CSSProperties}
          >
            {vis.map((fieldId) => renderField(fieldId))}
          </div>
        );
      })}
    </div>
  );

  if (notesOnly) return body;

  return (
    <div className="rounded-xl border border-border bg-card overflow-hidden">
      {!untitled && (
        <div className="flex items-center gap-3 px-5 py-3.5 border-b border-border">
          <span className="flex h-7 w-7 items-center justify-center rounded-full bg-primary/10 text-primary text-xs font-bold shrink-0">
            {sectionNumber}
          </span>
          <div>
            <h3 className="text-sm font-semibold text-foreground leading-tight">{section.title}</h3>
            {section.description && (
              <p className="text-xs text-muted-foreground">{section.description}</p>
            )}
          </div>
        </div>
      )}
      {/* Fields — rows from canvas position; fields on a row split width equally */}
      {body}
    </div>
  );
}

// ── Note ──────────────────────────────────────────────────────────────────────

/** An instruction note authored in the form builder. Markdown, display only. */
function FormNote({ note }: { note: CompiledNote }) {
  const title = note.title?.trim();
  const text = note.text?.trim();
  return (
    <div
      role="note"
      aria-label={title || 'Note'}
      className="rounded-lg border border-border bg-muted/40 px-4 py-3 space-y-1"
    >
      {title && <p className="text-sm font-semibold text-foreground">{title}</p>}
      {text && <SafeMarkdown markdown={text} className="text-[13px] text-muted-foreground" />}
    </div>
  );
}

// ── Field renderer ────────────────────────────────────────────────────────────

function FieldRenderer({
  fieldId,
  field,
  fields,
  values,
  flowId,
  version,
  onChange,
}: {
  fieldId: string;
  field: CompiledField;
  fields: Record<string, CompiledField>;
  values: RuntimeFormValues;
  flowId: string;
  version?: number | null;
  onChange: (id: string, value: unknown) => void;
}) {
  const { labels: optionLabels } = useContext(OptionLabelContext);
  const isEnabled = field.enabled_when
    ? evaluateContractCondition(field.enabled_when, values)
    : true;
  // `required_when` OVERRIDES the base `required` flag (set via the inspector's
  // Selection behavior). When an edge exists the condition decides requiredness
  // each render, so it can flip the field either way: required -> optional when
  // the condition is false, or optional -> required when it is true.
  // A field whose visibility or enabledness the browser cannot decide is shown
  // and enabled, but not marked required: the server may find it inactive.
  const activationUndecided =
    (field.visible_when ? contractConditionState(field.visible_when, values) : true) === null ||
    (field.enabled_when ? contractConditionState(field.enabled_when, values) : true) === null;
  const isRequired =
    !activationUndecided &&
    (field.required_when
      ? evaluateContractCondition(field.required_when, values, false)
      : field.required);
  const helperText = buildHelperText(field, values, isEnabled, isRequired, fields, optionLabels);

  // Problems show as hints while the operator types and as errors once they
  // tried to submit. A field left empty gets no hint: "required" is only said
  // after the attempt.
  const feedback = useContext(FieldFeedbackContext);
  const issue = isEnabled ? feedback.issues.get(fieldId) : undefined;
  const feedbackState: 'error' | 'hint' | 'none' = !issue
    ? 'none'
    : feedback.isError(fieldId)
      ? 'error'
      : issue.kind === 'invalid'
        ? 'hint'
        : 'none';
  // The maintenance window input names a bad time itself, so that message is
  // not repeated here; the field still counts as the first error. A broken
  // rule of the window (too short, wrong day) is shown here like any other.
  const ownsMessage = issue?.shownByInput === true;
  const validationErrors = feedbackState === 'none' || ownsMessage ? [] : (issue?.messages ?? []);

  // Tell assistive tech which control an error belongs to. The inputs are of
  // many kinds (text, select, pickers), so the field's first control is marked
  // here rather than threading the attributes through each of them.
  const wrapperRef = useRef<HTMLDivElement>(null);
  const feedbackId = `field-${fieldId}-feedback`;
  const hasMessages = validationErrors.length > 0;
  useEffect(() => {
    const control = wrapperRef.current?.querySelector<HTMLElement>(
      'input, textarea, select, [role="combobox"], button',
    );
    if (!control) return;
    if (feedbackState === 'error') control.setAttribute('aria-invalid', 'true');
    else control.removeAttribute('aria-invalid');
    if (hasMessages) control.setAttribute('aria-describedby', feedbackId);
    else if (control.getAttribute('aria-describedby') === feedbackId) {
      control.removeAttribute('aria-describedby');
    }
  }, [feedbackState, hasMessages, feedbackId]);

  return (
    <div
      ref={wrapperRef}
      // Focusable by script only, as the fallback target of the first error.
      tabIndex={-1}
      className={`space-y-1.5 outline-none ${!isEnabled ? 'opacity-50 pointer-events-none' : ''}`}
      data-field-id={fieldId}
      data-field-state={feedbackState}
    >
      <div className="flex items-center gap-1">
        <Label className="text-sm font-medium text-foreground">
          {field.label}
          {isRequired && <span className="text-destructive ml-0.5">*</span>}
        </Label>
      </div>
      {field.description && <p className="text-xs text-muted-foreground">{field.description}</p>}
      <FieldInput
        fieldId={fieldId}
        field={field}
        fields={fields}
        value={values[fieldId]}
        disabled={!isEnabled}
        flowId={flowId}
        version={version}
        values={values}
        onChange={(v) => onChange(fieldId, v)}
      />
      {hasMessages && (
        <div id={feedbackId} className="space-y-1">
          {validationErrors.map((err) =>
            feedbackState === 'error' ? (
              <p key={err} role="alert" className="flex items-start gap-1 text-xs text-destructive">
                <CircleX className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>
                  <span className="sr-only">Error: </span>
                  {err}
                </span>
              </p>
            ) : (
              // Not colour alone: a different icon, and "Not valid yet" for
              // screen readers. The text keeps the normal colour, since amber
              // text on a light background is hard to read.
              <p key={err} role="status" className="flex items-start gap-1 text-xs text-foreground">
                <TriangleAlert
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning"
                  aria-hidden="true"
                />
                <span>
                  <span className="sr-only">Not valid yet: </span>
                  {err}
                </span>
              </p>
            ),
          )}
        </div>
      )}
      {helperText && validationErrors.length === 0 && (
        <p className="text-xs text-muted-foreground">{helperText}</p>
      )}
    </div>
  );
}

function DeviceTargetInput({
  fieldId,
  field,
  value,
  disabled,
  values,
  fields,
  onChange,
}: {
  fieldId: string;
  field: CompiledField;
  value: unknown;
  disabled: boolean;
  values: RuntimeFormValues;
  fields: Record<string, CompiledField>;
  onChange: (v: unknown) => void;
}) {
  const selectedIds = normalizeDeviceIdList(value);
  const defaultDeviceIds = useMemo(() => {
    const ids = normalizeDeviceIdList(field.default_value);
    return field.multiple ? ids : ids.slice(0, 1);
  }, [field.default_value, field.multiple]);
  const defaultDeviceQueries = useDevicesByIds(defaultDeviceIds, defaultDeviceIds.length > 0);
  const defaultsResolved =
    defaultDeviceIds.length === 0 ||
    defaultDeviceQueries.every((query) => query.isSuccess || query.isError);
  const availableDefaultDeviceIds = useMemo(
    () => defaultDeviceIds.filter((_, index) => Boolean(defaultDeviceQueries[index]?.data)),
    [defaultDeviceIds, defaultDeviceQueries],
  );
  const unavailableDefaultDeviceIds = useMemo(
    () =>
      defaultDeviceIds.filter(
        (_, index) =>
          defaultDeviceQueries[index]?.isError && !selectedIds.includes(defaultDeviceIds[index]),
      ),
    [defaultDeviceIds, defaultDeviceQueries, selectedIds],
  );

  useEffect(() => {
    if (defaultDeviceIds.length === 0 || value !== undefined || !defaultsResolved) {
      return;
    }
    onChange(field.multiple ? availableDefaultDeviceIds : availableDefaultDeviceIds.slice(0, 1));
  }, [
    availableDefaultDeviceIds,
    defaultDeviceIds.length,
    defaultsResolved,
    field.multiple,
    onChange,
    value,
  ]);

  // Device targets are picked in their own dialog rather than through the
  // options endpoint, so the field's option-source filters (cascading edges
  // and fixed filters) have to be handed to that dialog explicitly — without
  // this the picker would offer every device regardless of the cascade.
  const { filters: lockedFilters, sources } = useMemo(
    () => resolveDeviceTargetFilters(field, values),
    [field, values],
  );
  const lockedFiltersHint = useMemo(() => {
    // No filters means the picker really is unfiltered — e.g. the only parent
    // filter was multi-valued and resolveDeviceTargetFilters dropped it. The
    // dialog only renders this hint next to a control it actually locked, so
    // today nothing shows it in that state; returning null keeps it that way
    // if a future unguarded render is added.
    if (Object.keys(lockedFilters).length === 0) return null;
    const names = sources
      .map((sourceFieldId) => fields[sourceFieldId]?.label || sourceFieldId)
      .filter((name, index, all) => all.indexOf(name) === index);
    if (names.length === 0) return 'Set by this form.';
    return `Set by ${names.join(' and ')}.`;
  }, [fields, lockedFilters, sources]);

  // A device query (the field's value, or its default while the field is left
  // unset) is resolved by the API when the run starts; picking devices replaces it.
  // A cleared picker holds [], which is sent as is and gets no default.
  const queryValue = isDeviceQueryValue(value)
    ? value
    : value === undefined && isDeviceQueryValue(field.default_value)
      ? field.default_value
      : null;
  const querySummary =
    queryValue &&
    `${value === undefined ? 'Default: devices' : 'Devices'} matching ${describeDeviceQuery(queryValue)}`;

  return (
    <>
      <TargetDevicePickerDialog
        role={{
          role: field.role || fieldId,
          description: field.description ?? null,
          required: field.required,
          multiple: field.multiple ?? false,
        }}
        selectedDeviceIds={selectedIds}
        unavailableDefaultDeviceIds={unavailableDefaultDeviceIds}
        onChange={(ids) => onChange(field.multiple ? ids : ids.slice(0, 1))}
        disabled={disabled}
        lockedFilters={lockedFilters}
        lockedFiltersHint={lockedFiltersHint}
        emptySummary={querySummary}
      />
      {queryValue && (
        <p className="text-xs text-muted-foreground" data-testid={`device-query-${fieldId}`}>
          Matched when the run starts. Pick devices to target those instead.
        </p>
      )}
    </>
  );
}

/** Translate a device field's compiled option-source filters into the device
 * picker's search constraints.
 *
 * Only keys the device search API can express are applied (`site_id`,
 * `provider_id`, `platform`, `tag.*`); anything else is ignored rather than
 * silently misfiltering. A multi-valued parent (e.g. a multi-select site) has
 * no single-key equivalent in that API either, so it is left unapplied — the
 * form-level hint still tells the operator which field drives the constraint.
 */
function resolveDeviceTargetFilters(
  field: CompiledField,
  values: RuntimeFormValues,
): { filters: LockedDeviceFilters; sources: string[] } {
  const filters: LockedDeviceFilters = {};
  const sources: string[] = [];
  for (const [key, filter] of Object.entries(field.option_source?.filters ?? {})) {
    const raw = filter.from_field ? values[filter.from_field] : filter.static_value;
    if (raw == null || raw === '' || Array.isArray(raw)) continue;
    const text = String(raw);
    // The "explicitly unset" sentinel has no device-search equivalent.
    if (text === NULL_FILTER_VALUE) continue;
    if (key === 'site_id' || key === 'provider_id' || key === 'platform') {
      filters[key] = text;
    } else if (key.startsWith('tag.') && key.length > 4) {
      filters.tags = { ...filters.tags, [key.slice(4)]: text };
    } else {
      continue;
    }
    if (filter.from_field) sources.push(filter.from_field);
  }
  return { filters, sources };
}

// ── Field input widgets ───────────────────────────────────────────────────────

function FieldInput({
  fieldId,
  field,
  fields,
  value,
  disabled,
  flowId,
  version,
  values,
  onChange,
}: {
  fieldId: string;
  field: CompiledField;
  fields: Record<string, CompiledField>;
  value: unknown;
  disabled: boolean;
  flowId: string;
  version?: number | null;
  values: RuntimeFormValues;
  onChange: (v: unknown) => void;
}) {
  if (field.type === 'core.bool') {
    const on = value != null ? Boolean(value) : Boolean(field.default_value);
    return (
      <div className="space-y-1">
        <button
          type="button"
          role="switch"
          aria-checked={on}
          aria-label={field.label}
          disabled={disabled}
          onClick={() => onChange(!on)}
          className={`relative inline-flex h-7 w-12 items-center rounded-full transition-colors focus:outline-none disabled:opacity-50 ${
            on ? 'bg-green-500' : 'bg-muted-foreground/30'
          }`}
        >
          <span
            className={`inline-block h-5 w-5 rounded-full bg-white shadow transition-transform ${
              on ? 'translate-x-6' : 'translate-x-1'
            }`}
          />
        </button>
        <p
          className={`text-xs font-medium ${on ? 'text-green-600 dark:text-green-400' : 'text-muted-foreground'}`}
        >
          {on ? 'Enabled' : 'Disabled'}
        </p>
      </div>
    );
  }

  // Maintenance window: a start, a length and a time zone. The server turns
  // the wall-clock times into UTC instants (TimeWindowField.resolve_value).
  if (field.type === 'core.time_window') {
    return (
      <TimeWindowInput
        idPrefix={`field-${fieldId}`}
        value={value && typeof value === 'object' ? (value as Partial<TimeWindowValue>) : undefined}
        disabled={disabled}
        onChange={onChange}
      />
    );
  }

  // Device-target field: pick inventory devices. The submitted value is an
  // array of device ids, routed server-side to related_targets.
  if (field.type === 'inventory.device' || field.routes_to === 'related_targets') {
    return (
      <DeviceTargetInput
        fieldId={fieldId}
        field={field}
        fields={fields}
        value={value}
        disabled={disabled}
        values={values}
        onChange={onChange}
      />
    );
  }

  // Repository file: stored files picked as `{repository, path}` refs, a list
  // when the field takes several. The server checks each file exists, is
  // readable and lies inside the field's repository / folder restriction.
  if (field.type === 'files.repository_file') {
    const config = (field.config ?? {}) as Record<string, unknown>;
    const defaults = readFileRefs(field.default_value);
    // The folder or repository may come from another field (a Filter options
    // edge), so the limits follow the form's current values.
    // A source field left untouched counts with its default, as run creation
    // reads it.
    const linkedValues = { ...values };
    for (const key of ['folder_from', 'repository_from']) {
      const sourceId = config[key];
      if (typeof sourceId === 'string' && linkedValues[sourceId] === undefined) {
        linkedValues[sourceId] = fields[sourceId]?.default_value ?? undefined;
      }
    }
    const limits = fileFieldLimits(config, linkedValues);
    return (
      <div className="flex flex-col gap-1">
        <RepositoryFileRefPicker
          value={value}
          onChange={onChange}
          multiple={config.multiple === true}
          repository={limits.repository}
          folder={limits.folder}
          includeSubfolders={limits.includeSubfolders}
          disabled={disabled}
          label={field.label || fieldId}
          emptyHint={
            value === undefined && defaults.length > 0
              ? `Default: ${defaults.map(formatFileRef).join(', ')}`
              : undefined
          }
        />
        {limits.problem && <p className="text-xs text-destructive">{limits.problem}</p>}
      </div>
    );
  }

  if (field.option_source) {
    // Static option sources carry their options inline in the compiled
    // contract, so render them directly without a server round-trip. This
    // works in preview (unsaved drafts) and run mode alike.
    if (field.option_source.kind === 'core.static' && !field.option_source.filters) {
      return <StaticSelect field={field} value={value} disabled={disabled} onChange={onChange} />;
    }
    return (
      <DynamicSelect
        fieldId={fieldId}
        field={field}
        value={value}
        disabled={disabled}
        flowId={flowId}
        version={version}
        values={values}
        onChange={onChange}
      />
    );
  }

  if (field.type === 'core.number') {
    return (
      <Input
        type="number"
        className="h-9"
        disabled={disabled}
        placeholder={field.default_value != null ? `Default: ${String(field.default_value)}` : ''}
        value={value != null ? String(value) : ''}
        // Keep the raw string so mid-typing values like "1." or "-" aren't
        // clobbered by eager Number() coercion + rebind. The backend
        // (NumberField.resolve_value) and the client validators coerce strings.
        onChange={(e) => onChange(e.target.value === '' ? undefined : e.target.value)}
      />
    );
  }

  const config = (field.config ?? {}) as Record<string, unknown>;
  if (config.multiline) {
    return (
      <Textarea
        className="text-sm"
        rows={4}
        disabled={disabled}
        placeholder={field.default_value != null ? `Default: ${String(field.default_value)}` : ''}
        value={value != null ? String(value) : ''}
        onChange={(e) => onChange(e.target.value || undefined)}
      />
    );
  }

  return (
    <Input
      type="text"
      className="h-9"
      disabled={disabled}
      placeholder={field.default_value != null ? `Default: ${String(field.default_value)}` : ''}
      value={value != null ? String(value) : ''}
      onChange={(e) => onChange(e.target.value || undefined)}
    />
  );
}

// ── Static select ─────────────────────────────────────────────────────────────

function StaticSelect({
  field,
  value,
  disabled,
  onChange,
}: {
  field: CompiledField;
  value: unknown;
  disabled: boolean;
  onChange: (v: unknown) => void;
}) {
  const options = (field.option_source?.static_options ?? [])
    .map((opt) => {
      const row = opt as Record<string, unknown>;
      const optValue = String(row.value ?? row.label ?? '');
      const optLabel = String(row.label ?? row.value ?? '');
      return { value: optValue, label: optLabel };
    })
    .filter((opt) => opt.value !== '');
  const noOptions = options.length === 0;
  const allowClear = field.option_source?.allow_clear !== false;

  if (field.multiple) {
    const selected = Array.isArray(value)
      ? (value as unknown[]).map(String)
      : value != null && value !== ''
        ? [String(value)]
        : [];
    return (
      <MultiSelect
        options={options}
        selected={selected}
        onChange={(vals) => {
          // When clearing is disabled, keep at least one selection: ignore an
          // edit that would empty an already-populated multi-select.
          if (!allowClear && vals.length === 0 && selected.length > 0) return;
          onChange(vals.length > 0 ? vals : undefined);
        }}
        disabled={disabled || noOptions}
        placeholder={noOptions ? 'No options available' : 'Select…'}
        emptyMessage="No options defined for this field."
      />
    );
  }

  const placeholder = noOptions
    ? 'No options available'
    : field.default_value != null
      ? `Default: ${String(field.default_value)}`
      : 'Select…';

  return (
    <div className="relative">
      <select
        value={value != null ? String(value) : ''}
        onChange={(e) => onChange(e.target.value || undefined)}
        disabled={disabled || noOptions}
        className="h-9 w-full appearance-none rounded border border-border bg-background px-3 pr-8 text-sm focus:outline-none focus:ring-1 focus:ring-ring disabled:opacity-50 text-foreground"
      >
        <option value="" disabled={!allowClear}>
          {placeholder}
        </option>
        {options.map((opt) => (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        ))}
      </select>
      <ChevronDown className="absolute right-2.5 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground pointer-events-none" />
      {noOptions && (
        <p className="mt-1 text-xs text-muted-foreground">No options defined for this field.</p>
      )}
    </div>
  );
}

// ── Dynamic select ────────────────────────────────────────────────────────────

function DynamicSelect({
  fieldId,
  field,
  value,
  disabled,
  flowId,
  version,
  values,
  onChange,
}: {
  fieldId: string;
  field: CompiledField;
  value: unknown;
  disabled: boolean;
  flowId: string;
  version?: number | null;
  values: RuntimeFormValues;
  onChange: (v: unknown) => void;
}) {
  const optionsMutation = useInterfaceOptions();
  const { register: registerOptionLabels } = useContext(OptionLabelContext);
  const [options, setOptions] = useState<{ value: string; label: string }[]>([]);
  const [total, setTotal] = useState(0);
  const [truncated, setTruncated] = useState(false);
  // The request key whose response produced `options`. Pruning may only run
  // when this matches the *current* key: after a search is cleared or a parent
  // filter changes, `options` still describes the previous request for one
  // render (mutation state updates land a commit later than our own), and
  // pruning against that partial/stale list would drop valid selections.
  const [loadedKey, setLoadedKey] = useState('');
  const prevRef = useRef<string>('');

  // Server-side search: all dynamic sources support it, and the fetch limit
  // means large option sets (big CSVs, many devices) are only reachable by
  // narrowing. Debounced so a keystroke burst issues one request.
  const [searchInput, setSearchInput] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  useEffect(() => {
    const handle = setTimeout(() => setDebouncedSearch(searchInput.trim()), 300);
    return () => clearTimeout(handle);
  }, [searchInput]);
  // Radix unmounts the popover content on close, so the search input remounts
  // empty on reopen — reset our state too or the option list stays narrowed
  // by a term the operator can no longer see.
  const handleDropdownOpenChange = useCallback((isOpen: boolean) => {
    if (!isOpen) {
      setSearchInput('');
      setDebouncedSearch('');
    }
  }, []);

  const filterValues: Record<string, unknown> = {};
  if (field.option_source?.filters) {
    for (const [key, filter] of Object.entries(field.option_source.filters)) {
      if (filter.from_field && values[filter.from_field] !== undefined) {
        filterValues[key] = values[filter.from_field];
      }
    }
  }
  const requestKey = JSON.stringify({
    fieldId,
    flowId,
    version: version ?? null,
    filters: filterValues,
    search: debouncedSearch,
    // In the builder preview the contract can change while this field stays
    // mounted — a CSV filename/column/delimiter or fixed-filter edit must
    // invalidate the loaded options even with the same field/flow/version.
    source: field.option_source ?? null,
  });

  const loadOptions = useCallback(() => {
    if (disabled || !flowId) return;

    optionsMutation.mutate(
      {
        flowId,
        version,
        body: {
          field_id: fieldId,
          current_values: values as Record<string, unknown>,
          limit: 200,
          search: debouncedSearch || undefined,
        },
      },
      {
        onSuccess: (data) => {
          const items = data.options?.map((o) => ({ value: o.value, label: o.label })) ?? [];
          setOptions(items);
          setTotal(data.total ?? items.length);
          setTruncated(Boolean(data.truncated));
          setLoadedKey(requestKey);
          // Publish the value → label mapping so cascade hints on dependent
          // fields can name the selection instead of echoing its raw id.
          registerOptionLabels(
            fieldId,
            Object.fromEntries(items.map((item) => [item.value, item.label])),
          );
        },
        onError: () => {
          setOptions([]);
          setTotal(0);
          setTruncated(false);
          // The emptied list is an error artifact, not a real (possibly empty)
          // option set — never treat it as authoritative for any request.
          setLoadedKey('');
        },
      },
    );
  }, [
    debouncedSearch,
    disabled,
    fieldId,
    flowId,
    optionsMutation,
    registerOptionLabels,
    requestKey,
    values,
    version,
  ]);

  useEffect(() => {
    if (disabled || !flowId || requestKey === prevRef.current) return;
    prevRef.current = requestKey;
    loadOptions();
  }, [disabled, flowId, loadOptions, requestKey]);

  // Clear a stale selection when a cascading parent filter changes and the prior
  // value is no longer offered, so an invalid id isn't silently submitted.
  // Multi-select values are pruned entry-by-entry instead of wholesale.
  const hasCascadingFilters = Boolean(
    field.option_source?.filters && Object.keys(field.option_source.filters).length > 0,
  );
  useEffect(() => {
    if (!hasCascadingFilters) return;
    if (disabled || optionsMutation.isPending || optionsMutation.isError) return;
    // While a search narrows the fetched list, absence from it says nothing
    // about validity — only prune against the unfiltered option set.
    if (debouncedSearch !== '') return;
    // A capped result is a partial view of the option set — absence from it
    // says nothing about validity.
    if (truncated) return;
    if (value == null || value === '') return;
    // Only prune against the response for the *current* request. This also
    // covers the pre-load initial state (loadedKey starts empty) while still
    // allowing a legitimately-empty cascade result (e.g. a region with no
    // datacenters) to clear a stale selection.
    if (loadedKey !== requestKey) return;
    if (field.option_source?.allow_clear === false) return;
    if (Array.isArray(value)) {
      const kept = (value as unknown[]).filter((v) =>
        options.some((opt) => opt.value === String(v)),
      );
      if (kept.length !== (value as unknown[]).length) {
        onChange(kept.length > 0 ? kept : undefined);
      }
      return;
    }
    if (!options.some((opt) => opt.value === String(value))) {
      onChange(undefined);
    }
  }, [
    hasCascadingFilters,
    loadedKey,
    requestKey,
    options,
    truncated,
    value,
    disabled,
    debouncedSearch,
    optionsMutation.isPending,
    optionsMutation.isError,
    field.option_source?.allow_clear,
    onChange,
  ]);

  const noOptions = !optionsMutation.isPending && !optionsMutation.isError && options.length === 0;
  const placeholder = optionsMutation.isPending
    ? 'Loading…'
    : optionsMutation.isError
      ? 'Failed to load options'
      : noOptions
        ? 'No options available'
        : field.default_value != null
          ? `Default: ${String(field.default_value)}`
          : 'Select…';

  const errorHint = optionsMutation.isError && (
    <div className="mt-1 flex items-center justify-between gap-2 text-xs text-destructive">
      <span className="min-w-0 truncate">
        {optionsMutation.error instanceof Error
          ? optionsMutation.error.message
          : 'Failed to load options'}
      </span>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-auto px-1.5 py-0 text-xs text-destructive hover:text-destructive"
        onClick={loadOptions}
      >
        Retry
      </Button>
    </div>
  );

  // Truncation hint inside the dropdown: the server capped the result, so
  // narrowing by search is the way to reach the rest.
  const truncationFooter = truncated ? (
    <p className="border-t border-border px-3 py-1.5 text-[11px] text-muted-foreground">
      Showing {options.length} of {total} — type to search
    </p>
  ) : undefined;

  const allowClear = field.option_source?.allow_clear !== false;
  const emptyMessage = optionsMutation.isPending
    ? 'Loading…'
    : debouncedSearch
      ? 'No options match this search.'
      : 'No options match the current filters.';

  if (field.multiple) {
    const selected = Array.isArray(value)
      ? (value as unknown[]).map(String)
      : value != null && value !== ''
        ? [String(value)]
        : [];
    return (
      <div>
        <MultiSelect
          options={options}
          selected={selected}
          onChange={(vals) => {
            // When clearing is disabled, keep at least one selection: ignore an
            // edit that would empty an already-populated multi-select.
            if (!allowClear && vals.length === 0 && selected.length > 0) return;
            onChange(vals.length > 0 ? vals : undefined);
          }}
          disabled={disabled || optionsMutation.isError}
          placeholder={placeholder}
          emptyMessage={emptyMessage}
          onSearchChange={setSearchInput}
          serverFiltered
          listFooter={truncationFooter}
          onOpenChange={handleDropdownOpenChange}
        />
        {errorHint}
      </div>
    );
  }

  return (
    <div>
      <SearchableSelect
        options={options}
        value={value != null ? String(value) : undefined}
        onChange={(v) => onChange(v)}
        disabled={disabled || optionsMutation.isError}
        placeholder={placeholder}
        emptyMessage={emptyMessage}
        allowClear={allowClear}
        onSearchChange={setSearchInput}
        serverFiltered
        listFooter={truncationFooter}
        onOpenChange={handleDropdownOpenChange}
      />
      {errorHint}
      {noOptions && !debouncedSearch && (
        <p className="mt-1 text-xs text-muted-foreground">No options match the current filters.</p>
      )}
    </div>
  );
}

// ── Helpers ───────────────────────────────────────────────────────────────────

function buildHelperText(
  field: CompiledField,
  values: RuntimeFormValues,
  isEnabled: boolean,
  isRequired: boolean,
  fields: Record<string, CompiledField>,
  optionLabels: OptionLabelMap,
): string | null {
  const fieldLabel = (id: string) => fields[id]?.label || id;
  // A condition joined from several fields names them all ("A and B", "A or B").
  const sources = (condition: NonNullable<CompiledField['enabled_when']>) =>
    conditionFieldIds(condition)
      .map(fieldLabel)
      .join(condition.combinator === 'OR' ? ' or ' : ' and ');
  const isGroup = (condition: NonNullable<CompiledField['enabled_when']>) =>
    conditionFieldIds(condition).length > 1;
  if (field.enabled_when && !isEnabled) {
    return isGroup(field.enabled_when)
      ? `Enabled when ${sources(field.enabled_when)} allow it`
      : `Enabled when ${sources(field.enabled_when)} is set`;
  }
  if (field.enabled_when && isEnabled) {
    if (isGroup(field.enabled_when)) return `Enabled by ${sources(field.enabled_when)}`;
    const val = values[conditionFieldIds(field.enabled_when)[0] ?? ''];
    return `Enabled because ${sources(field.enabled_when)} is ${val ? 'on' : 'off'}`;
  }
  if (field.required_when && isRequired) {
    return isGroup(field.required_when)
      ? `Required because of ${sources(field.required_when)}`
      : `Required when ${sources(field.required_when)} is set`;
  }
  if (field.option_source?.filters) {
    const descs = Object.entries(field.option_source.filters)
      .filter(([, f]) => f.from_field)
      .map(([, f]) => {
        const src = f.from_field!;
        const chosen = describeSelection(src, values, fields, optionLabels);
        return chosen
          ? `Filtered by ${fieldLabel(src)} (${chosen})`
          : `Filtered by ${fieldLabel(src)}`;
      });
    if (descs.length) return descs.join(', ');
  }
  return null;
}

/** Human-readable rendering of what a field currently holds.
 *
 * Dynamic sources submit opaque values (site UUIDs, provider ids), so prefer
 * the label the field's own select published, then a static option's label,
 * and only fall back to the raw value when neither is known. */
function describeSelection(
  fieldId: string,
  values: RuntimeFormValues,
  fields: Record<string, CompiledField>,
  optionLabels: OptionLabelMap,
): string | null {
  const raw = values[fieldId];
  if (raw == null || raw === '') return null;
  const entries = Array.isArray(raw) ? raw : [raw];
  if (entries.length === 0) return null;
  const staticOptions = fields[fieldId]?.option_source?.static_options ?? [];
  const described = entries.map((entry) => {
    const key = String(entry);
    const registered = optionLabels[fieldId]?.[key];
    if (registered) return registered;
    const staticMatch = staticOptions.find(
      (option) => String(option.value ?? option.label ?? '') === key,
    );
    return staticMatch?.label ? String(staticMatch.label) : key;
  });
  return described.join(', ');
}
