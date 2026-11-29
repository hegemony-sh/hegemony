// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowYamlPreview — the flow's export YAML, with a copy-to-clipboard button.
 *
 * While the saved draft differs from the last committed version, the changes
 * are marked inline: removed lines in red, added lines in green. The marks
 * disappear once the draft is committed (or reverted), because the two texts
 * are then the same.
 *
 * With `editable`, the text can also be edited and saved as the draft. Each
 * pause in typing checks it on the server, which runs the same checks as a
 * save from the canvas; problems are underlined on their line and listed below
 * the editor. The marks then compare the edit with the saved draft (what Apply
 * changes) or with the last commit. Only the flow's definition, name,
 * description and tags can change; the server refuses edits to the rest.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertCircle,
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Copy,
  GitCommit,
  Loader2,
  Pencil,
  Save,
  X,
} from 'lucide-react';
import { toast } from 'sonner';
import { Text, type Extension } from '@codemirror/state';
import { EditorView } from '@codemirror/view';
import { lintGutter, setDiagnostics, type Diagnostic } from '@codemirror/lint';
import { Chunk, goToNextChunk, goToPreviousChunk, unifiedMergeView } from '@codemirror/merge';

import {
  apiErrorStatus,
  applyFlowYaml,
  checkFlowYaml,
  getFlowYamlApplyIssues,
  getFlowYamlPreview,
} from '../api/client';
import type { FlowYamlCheck, FlowYamlIssue } from '../api/contract';
import { lineDiffConfig } from '@/lib/lineDiff';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { CodeMirrorEditor, type CodeMirrorEditorHandle } from '@/components/files/CodeMirrorEditor';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { EmptyState } from '@/components/EmptyState';

interface FlowYamlPreviewProps {
  flowId: string;
  /**
   * Last committed version; the draft is compared with it. `null` means the
   * flow has no commit yet. Leave it out to show the YAML without comparing.
   */
  committedVersion?: number | null;
  /**
   * Changes whenever the saved draft changes (its hash and save time). The
   * preview is fetched again for each new value, so it never shows an older
   * draft than the one just saved.
   */
  draftRevision?: string | null;
  /** Offer an Edit button that lets the user change the YAML and save it as the draft. */
  editable?: boolean;
  /**
   * Why editing cannot start or be applied right now (unsaved changes
   * elsewhere in the editor, say), shown on the disabled buttons. `null` when
   * nothing stands in the way.
   */
  editBlockedReason?: string | null;
  /** Called after an edit was saved as the draft, to reload the rest of the editor. */
  onApplied?: () => Promise<void> | void;
  /** Reports whether the YAML holds edits that are not saved yet. */
  onDirtyChange?: (dirty: boolean) => void;
  /**
   * Reports while an apply is saving and the page reloads after it; the page
   * keeps the other tabs from taking edits the reload would replace.
   */
  onApplyingChange?: (applying: boolean) => void;
}

export interface YamlChangeSummary {
  /** Separate changed places in the file. */
  changes: number;
  addedLines: number;
  removedLines: number;
}

type CompareTarget = 'draft' | 'committed';

interface CheckState {
  /** The text the result is for. */
  text: string;
  result: FlowYamlCheck | null;
  /** Set when the check itself failed (network, permissions). */
  failure?: string;
}

const CHECK_DELAY_MS = 500;

function toText(value: string): Text {
  return Text.of(value.split('\n'));
}

function lineSpan(doc: Text, from: number, end: number): number {
  if (from === end) return 0;
  return doc.lineAt(end).number - doc.lineAt(from).number + 1;
}

/** Count what a commit would change, line by line. */
export function summarizeYamlChanges(committed: string, draft: string): YamlChangeSummary {
  if (committed === draft) return { changes: 0, addedLines: 0, removedLines: 0 };
  const before = toText(committed);
  const after = toText(draft);
  const chunks = Chunk.build(before, after, lineDiffConfig);
  return {
    changes: chunks.length,
    addedLines: chunks.reduce((sum, c) => sum + lineSpan(after, c.fromB, c.endB), 0),
    removedLines: chunks.reduce((sum, c) => sum + lineSpan(before, c.fromA, c.endA), 0),
  };
}

/** Editor diagnostics for the issues that name a line of *doc*. */
function toDiagnostics(
  doc: Text,
  issues: FlowYamlIssue[],
  severity: Diagnostic['severity'],
): Diagnostic[] {
  const diagnostics: Diagnostic[] = [];
  for (const issue of issues) {
    if (issue.line == null || issue.line < 1 || issue.line > doc.lines) continue;
    const line = doc.line(issue.line);
    const from = Math.min(line.from + Math.max((issue.column ?? 1) - 1, 0), line.to);
    diagnostics.push({ from, to: line.to, severity, message: issue.message });
  }
  return diagnostics;
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

// Translucent colors, so the marks read on both the light and the dark editor.
const diffTheme = EditorView.theme({
  '.cm-changedLine': { backgroundColor: 'rgb(34 197 94 / 0.14) !important' },
  '.cm-changedText': { background: 'rgb(34 197 94 / 0.32) !important' },
  '.cm-deletedChunk': {
    backgroundColor: 'rgb(239 68 68 / 0.12) !important',
    paddingLeft: '6px',
  },
  '.cm-deletedChunk .cm-deletedText': { background: 'rgb(239 68 68 / 0.3) !important' },
  '.cm-deletedLine': { textDecoration: 'none' },
  '.cm-changeGutter': { width: '4px', paddingLeft: '0' },
  '.cm-changedLineGutter': { background: '#16a34a !important' },
  '.cm-deletedLineGutter': { background: '#dc2626 !important' },
  '.cm-collapsedLines': {
    padding: '4px 12px',
    fontSize: '12px',
    color: 'var(--muted-foreground)',
    background: 'rgb(148 163 184 / 0.12)',
  },
});

export function FlowYamlPreview({
  flowId,
  committedVersion,
  draftRevision,
  editable = false,
  editBlockedReason = null,
  onApplied,
  onDirtyChange,
  onApplyingChange,
}: FlowYamlPreviewProps) {
  const [copied, setCopied] = useState(false);
  const [showChanges, setShowChanges] = useState(true);
  const [changedOnly, setChangedOnly] = useState(false);
  const editorRef = useRef<CodeMirrorEditorHandle>(null);
  const queryClient = useQueryClient();

  // ── Editing ──
  const [editing, setEditing] = useState(false);
  // The saved draft's text when editing started: what Apply must still find.
  const [baseYaml, setBaseYaml] = useState('');
  const [text, setText] = useState('');
  const [compareTarget, setCompareTarget] = useState<CompareTarget>('draft');
  const [check, setCheck] = useState<CheckState | null>(null);
  const [checking, setChecking] = useState(false);
  const [applying, setApplying] = useState(false);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const [confirmStartOver, setConfirmStartOver] = useState(false);
  // The text just applied, shown until the reloaded draft arrives so the
  // editor does not flash back to the previous draft (and editing cannot
  // restart from it). `reloaded` is set once the page has reloaded.
  const [applied, setApplied] = useState<{ text: string; reloaded: boolean } | null>(null);
  const checkRequestRef = useRef(0);
  // Bumped by Retry to check the same text again after a failed check.
  const [checkAttempt, setCheckAttempt] = useState(0);
  // The last answer the server gave (text and result), so returning to that
  // text reuses it rather than checking it again. A failed check is not kept.
  const lastAnswerRef = useRef<CheckState | null>(null);

  // The draft and the committed text are fetched as one pair. Both contain
  // fields a commit does not freeze (name, description, tags), so a pair taken
  // at different times would show a rename as a change waiting to be committed.
  const {
    data: preview,
    isLoading,
    isPlaceholderData,
    isFetching,
    error,
    refetch,
  } = useQuery({
    queryKey: ['flow-yaml-preview', flowId, committedVersion ?? null, draftRevision ?? null],
    queryFn: async () => {
      const [draft, committed] = await Promise.all([
        getFlowYamlPreview(flowId),
        committedVersion != null
          ? // Without the committed text the tab still shows the draft, just
            // without marks.
            getFlowYamlPreview(flowId, committedVersion).catch(() => null)
          : null,
      ]);
      return { draft, committed };
    },
    enabled: !!flowId,
    // Keep the last text on screen while a newer draft loads, so the editor
    // does not blink out after every save.
    placeholderData: keepPreviousData,
  });
  const yamlContent = preview?.draft;
  const committedYaml = preview?.committed;

  useEffect(() => {
    if (applied?.reloaded && !isPlaceholderData && !isFetching) setApplied(null);
  }, [applied, isPlaceholderData, isFetching]);

  const editDirty = editing && text !== baseYaml;
  useEffect(() => {
    onDirtyChange?.(editDirty);
  }, [editDirty, onDirtyChange]);
  // Clear the flag if the tab goes away while it is set.
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  // The draft was saved from somewhere else (the canvas, another tab, a
  // colleague) after editing started; Apply would be refused.
  const draftMovedOn =
    editing && yamlContent != null && !isPlaceholderData && yamlContent !== baseYaml;

  // What the marks compare against: in edit mode the saved draft (what Apply
  // would change) or the last commit; otherwise the last commit.
  const shownText = editing ? text : (applied?.text ?? yamlContent ?? '');
  const compareWith = editing && compareTarget === 'draft' ? baseYaml : committedYaml;
  const comparingWithDraft = editing && compareTarget === 'draft';

  const summary = useMemo(
    () =>
      compareWith != null && (editing || yamlContent != null)
        ? summarizeYamlChanges(compareWith, editing ? text : (yamlContent ?? ''))
        : null,
    [compareWith, editing, text, yamlContent],
  );
  const hasChanges = (summary?.changes ?? 0) > 0;

  // Outside edit mode the marks are computed against the text in the editor,
  // so they are rebuilt whenever that text changes. In edit mode the merge
  // view follows the typing itself and is only rebuilt when what it compares
  // with changes, so typing never resets it.
  const marked = editing ? compareWith != null : hasChanges;
  const markedText = editing ? null : yamlContent;
  const diffExtensions = useMemo<Extension>(() => {
    const lint = editing ? [lintGutter()] : [];
    // `markedText` is a dependency on purpose; see above.
    if (!showChanges || !marked || compareWith == null || markedText === undefined) return lint;
    return [
      unifiedMergeView({
        original: compareWith,
        diffConfig: lineDiffConfig,
        mergeControls: false,
        gutter: true,
        syntaxHighlightDeletions: true,
        ...(changedOnly ? { collapseUnchanged: { margin: 2, minSize: 4 } } : {}),
      }),
      diffTheme,
      ...lint,
    ];
  }, [showChanges, marked, compareWith, editing, changedOnly, markedText]);

  // ── Checking as the user types ──
  useEffect(() => {
    if (!editing) return;
    const lastAnswer = lastAnswerRef.current;
    if (lastAnswer?.text === text) {
      // Back to a text already checked (typed and undone before the pause
      // ended, or after another text's check failed): its result stands, so
      // drop any pending check and show that result again.
      checkRequestRef.current += 1;
      setChecking(false);
      setCheck(lastAnswer);
      return;
    }
    const requestId = ++checkRequestRef.current;
    setChecking(true);
    const timer = window.setTimeout(() => {
      checkFlowYaml(flowId, text)
        .then((result) => {
          if (checkRequestRef.current !== requestId) return;
          const answer = { text, result };
          lastAnswerRef.current = answer;
          setCheck(answer);
        })
        .catch((err: unknown) => {
          if (checkRequestRef.current !== requestId) return;
          // Not remembered as checked, so the next keystroke tries again.
          setCheck({ text, result: null, failure: errorMessage(err, 'Check failed') });
        })
        .finally(() => {
          if (checkRequestRef.current === requestId) setChecking(false);
        });
    }, CHECK_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [editing, text, flowId, checkAttempt]);

  // Underline the problems once their result matches what is in the editor.
  // CodeMirror then keeps them in place while the text around them changes.
  useEffect(() => {
    const view = editorRef.current?.getView();
    if (!view) return;
    if (!editing || !check?.result) {
      view.dispatch(setDiagnostics(view.state, []));
      return;
    }
    if (view.state.doc.toString() !== check.text) return;
    const doc = view.state.doc;
    view.dispatch(
      setDiagnostics(view.state, [
        ...toDiagnostics(doc, check.result.errors ?? [], 'error'),
        ...toDiagnostics(doc, check.result.warnings ?? [], 'warning'),
      ]),
    );
  }, [check, editing]);

  const currentCheck = check?.text === text ? check : null;
  const errors = currentCheck?.result?.errors ?? [];
  const warnings = currentCheck?.result?.warnings ?? [];
  const canApply =
    editing &&
    !applying &&
    !checking &&
    !draftMovedOn &&
    editBlockedReason == null &&
    currentCheck?.result?.valid === true &&
    currentCheck.result.changed === true;

  const startEditing = useCallback(() => {
    if (yamlContent == null) return;
    setBaseYaml(yamlContent);
    setText(yamlContent);
    lastAnswerRef.current = null;
    setCheck(null);
    setCompareTarget('draft');
    setEditing(true);
  }, [yamlContent]);

  const stopEditing = useCallback(() => {
    checkRequestRef.current += 1;
    setEditing(false);
    setChecking(false);
    setCheck(null);
  }, []);

  const handleApply = async () => {
    if (!canApply) return;
    setApplying(true);
    // Until the page has reloaded: the reload replaces what the other tabs
    // hold, so they must not take new edits meanwhile.
    onApplyingChange?.(true);
    try {
      await applyFlowYaml(flowId, text, baseYaml);
    } catch (err) {
      const issues = getFlowYamlApplyIssues(err);
      if (issues) {
        const answer = {
          text,
          result: { valid: false, errors: issues, warnings: [], changed: false },
        };
        lastAnswerRef.current = answer;
        setCheck(answer);
        toast.error('The YAML cannot be saved. See the problems below the editor.');
      } else if (apiErrorStatus(err) === 409) {
        toast.error(
          'The draft changed since you started editing. Copy your edits, start over, and apply them again.',
        );
        // Load the newer draft, so the notice above the editor appears and
        // Start over begins from it rather than from the text just refused.
        void queryClient.invalidateQueries({ queryKey: ['flow-yaml-preview', flowId] });
      } else {
        toast.error(errorMessage(err, 'Failed to save the YAML'));
      }
      setApplying(false);
      onApplyingChange?.(false);
      return;
    }
    // Saved. A failure from here on is reloading the editor, not saving.
    setApplied({ text, reloaded: false });
    stopEditing();
    setApplying(false);
    toast.success('YAML saved as the draft');
    try {
      await onApplied?.();
    } catch (err) {
      toast.error(
        `The YAML was saved, but the editor could not reload: ${errorMessage(err, 'unknown error')}. Reload the page.`,
      );
      void queryClient.invalidateQueries({ queryKey: ['flow-yaml-preview', flowId] });
    } finally {
      setApplied((current) => (current ? { ...current, reloaded: true } : current));
      onApplyingChange?.(false);
    }
  };

  const handleCopy = async () => {
    const content = editing ? text : yamlContent;
    if (!content) return;
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // clipboard API may be unavailable in insecure contexts
    }
  };

  const goToChange = (direction: 'next' | 'previous') => {
    const view = editorRef.current?.getView();
    if (!view) return;
    (direction === 'next' ? goToNextChunk : goToPreviousChunk)(view);
    view.dispatch({
      effects: EditorView.scrollIntoView(view.state.selection.main.head, { y: 'center' }),
    });
  };

  const goToLine = (line: number) => {
    const view = editorRef.current?.getView();
    if (!view || line < 1 || line > view.state.doc.lines) return;
    const pos = view.state.doc.line(line).from;
    view.dispatch({
      selection: { anchor: pos },
      effects: EditorView.scrollIntoView(pos, { y: 'center' }),
    });
    view.focus();
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-full text-muted-foreground gap-2">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading YAML preview...
      </div>
    );
  }

  // A failed first load has nothing to show. A failed refetch keeps the text
  // already loaded (and any edits on screen), with a notice below.
  if (error && !preview) {
    return (
      <div className="flex items-center justify-center h-full px-4 text-sm text-destructive">
        {error instanceof Error ? error.message : 'Failed to load YAML preview'}
      </div>
    );
  }

  if (!yamlContent?.trim()) {
    return (
      <EmptyState title="No YAML preview" description="No YAML content available for this flow." />
    );
  }

  const changeLabel = comparingWithDraft
    ? `${summary?.changes ?? 0} ${summary?.changes === 1 ? 'edit' : 'edits'} to the saved draft`
    : `${summary?.changes ?? 0} ${summary?.changes === 1 ? 'change' : 'changes'} since v${committedVersion}`;
  const issues: Array<FlowYamlIssue & { severity: 'error' | 'warning' }> = [
    ...errors.map((issue) => ({ ...issue, severity: 'error' as const })),
    ...warnings.map((issue) => ({ ...issue, severity: 'warning' as const })),
  ];

  return (
    <div className="flex flex-col h-full">
      <div className="flex-shrink-0 flex flex-wrap items-center gap-x-3 gap-y-1 border-b bg-muted/30 px-3 py-2">
        <span className="text-xs font-mono text-muted-foreground">flow.yaml</span>
        {editing && (
          <span className="rounded bg-info/10 px-1.5 py-0.5 text-xs text-info">Editing</span>
        )}
        {!editing && summary && hasChanges && (
          <span className="rounded bg-warning/15 px-1.5 py-0.5 text-xs text-foreground">
            Draft · not committed
          </span>
        )}
        {summary && (hasChanges || editing) && (
          <span className="text-xs text-muted-foreground" data-testid="yaml-change-summary">
            {changeLabel}
            <span className="ml-2 font-mono text-success">+{summary.addedLines}</span>
            <span className="ml-1 font-mono text-destructive">−{summary.removedLines}</span>
          </span>
        )}
        {!editing && summary && !hasChanges && (
          <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <GitCommit className="h-3.5 w-3.5 text-success" />
            Same as committed v{committedVersion}
          </span>
        )}
        {!editing && committedVersion === null && (
          <span className="text-xs text-muted-foreground">Not committed yet</span>
        )}
        {editing && (
          <span className="flex items-center gap-1.5 text-xs" data-testid="yaml-check-status">
            {checking || !currentCheck ? (
              <>
                <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                <span className="text-muted-foreground">Checking…</span>
              </>
            ) : currentCheck.failure ? (
              <>
                <span className="text-destructive">{currentCheck.failure}</span>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-6 text-xs"
                  onClick={() => setCheckAttempt((n) => n + 1)}
                >
                  Retry
                </Button>
              </>
            ) : errors.length > 0 ? (
              <>
                <AlertCircle className="h-3.5 w-3.5 text-destructive" />
                <span className="text-destructive">
                  {errors.length} {errors.length === 1 ? 'problem' : 'problems'}
                </span>
              </>
            ) : (
              <>
                <CheckCircle2 className="h-3.5 w-3.5 text-success" />
                <span className="text-success">Valid</span>
                {warnings.length > 0 && (
                  <span className="text-warning">
                    · {warnings.length} {warnings.length === 1 ? 'warning' : 'warnings'}
                  </span>
                )}
              </>
            )}
          </span>
        )}
        <div className="ml-auto flex flex-wrap items-center gap-1">
          {editing && committedYaml != null && (
            <div
              className="mr-2 flex items-center rounded-md border text-xs"
              role="group"
              aria-label="Compare with"
            >
              <span className="px-2 text-muted-foreground">Compare with</span>
              {(['draft', 'committed'] as const).map((target) => (
                <button
                  key={target}
                  type="button"
                  aria-pressed={compareTarget === target}
                  className={
                    compareTarget === target
                      ? 'border-l bg-muted px-2 py-1 font-medium'
                      : 'border-l px-2 py-1 text-muted-foreground hover:bg-muted/60'
                  }
                  onClick={() => setCompareTarget(target)}
                >
                  {target === 'draft' ? 'Saved draft' : `v${committedVersion}`}
                </button>
              ))}
            </div>
          )}
          {(hasChanges || editing) && compareWith != null && (
            <>
              <label className="mr-2 flex cursor-pointer items-center gap-1.5 text-xs">
                <Checkbox
                  checked={showChanges}
                  onCheckedChange={(checked) => setShowChanges(checked === true)}
                />
                Show changes
              </label>
              <label
                className={
                  showChanges
                    ? 'mr-2 flex cursor-pointer items-center gap-1.5 text-xs'
                    : 'mr-2 flex items-center gap-1.5 text-xs text-muted-foreground'
                }
              >
                <Checkbox
                  checked={showChanges && changedOnly}
                  disabled={!showChanges}
                  onCheckedChange={(checked) => setChangedOnly(checked === true)}
                />
                Changed parts only
              </label>
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-1.5"
                aria-label="Previous change"
                title="Previous change"
                disabled={!showChanges || !hasChanges}
                onClick={() => goToChange('previous')}
              >
                <ChevronUp className="h-3.5 w-3.5" />
              </Button>
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-1.5"
                aria-label="Next change"
                title="Next change"
                disabled={!showChanges || !hasChanges}
                onClick={() => goToChange('next')}
              >
                <ChevronDown className="h-3.5 w-3.5" />
              </Button>
            </>
          )}
          <Button variant="ghost" size="sm" className="h-7 gap-1.5 text-xs" onClick={handleCopy}>
            {copied ? (
              <>
                <Check className="h-3.5 w-3.5" />
                Copied
              </>
            ) : (
              <>
                <Copy className="h-3.5 w-3.5" />
                Copy
              </>
            )}
          </Button>
          {editable && !editing && (
            // The span carries the reason: a disabled button shows no tooltip.
            <span title={editBlockedReason ?? 'Edit the YAML and save it as the draft'}>
              <Button
                variant="outline"
                size="sm"
                className="h-7 gap-1.5 text-xs"
                // Not while a newer draft is loading (after a conflict, say):
                // editing would start from the text about to be replaced.
                disabled={
                  editBlockedReason != null ||
                  isPlaceholderData ||
                  isFetching ||
                  applied != null ||
                  // A failed reload leaves an older draft on screen (after a
                  // conflict, say); editing must start from the latest one.
                  error != null
                }
                onClick={startEditing}
              >
                <Pencil className="h-3.5 w-3.5" />
                Edit YAML
              </Button>
            </span>
          )}
          {editing && (
            <>
              <Button
                variant="ghost"
                size="sm"
                className="h-7 gap-1.5 text-xs"
                disabled={applying}
                onClick={() => (editDirty ? setConfirmDiscard(true) : stopEditing())}
              >
                <X className="h-3.5 w-3.5" />
                {editDirty ? 'Discard' : 'Done'}
              </Button>
              <span
                title={
                  editBlockedReason ??
                  (currentCheck?.result?.valid && !currentCheck.result.changed
                    ? 'Nothing to save: the YAML is the same as the saved draft'
                    : 'Save the YAML as the draft (Ctrl+S)')
                }
              >
                <Button
                  size="sm"
                  className="h-7 gap-1.5 text-xs"
                  disabled={!canApply}
                  onClick={handleApply}
                >
                  {applying ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Save className="h-3.5 w-3.5" />
                  )}
                  Apply to draft
                </Button>
              </span>
            </>
          )}
        </div>
      </div>
      {draftMovedOn && (
        <div className="flex-shrink-0 flex flex-wrap items-center gap-2 border-b bg-warning/10 px-3 py-2 text-xs text-foreground">
          <AlertTriangle className="h-3.5 w-3.5 text-warning" />
          The draft was saved elsewhere since you started editing, so these edits can't be applied.
          Copy them if you need them, then start over from the new draft.
          <Button
            variant="outline"
            size="sm"
            className="h-6 text-xs"
            disabled={isFetching}
            onClick={() => (editDirty ? setConfirmStartOver(true) : startEditing())}
          >
            Start over
          </Button>
        </div>
      )}
      {error && preview && (
        <div className="flex-shrink-0 flex flex-wrap items-center gap-2 border-b bg-destructive/10 px-3 py-2 text-xs text-foreground">
          <AlertCircle className="h-3.5 w-3.5 text-destructive" />
          Could not load the latest draft:{' '}
          {error instanceof Error ? error.message : 'unknown error'}
          <Button
            variant="outline"
            size="sm"
            className="h-6 text-xs"
            disabled={isFetching}
            onClick={() => void refetch()}
          >
            Retry
          </Button>
        </div>
      )}
      {editing && editBlockedReason && (
        <div className="flex-shrink-0 flex items-center gap-2 border-b bg-warning/10 px-3 py-2 text-xs text-foreground">
          <AlertTriangle className="h-3.5 w-3.5 text-warning" />
          {editBlockedReason}
        </div>
      )}
      <div className="flex-1 min-h-0 overflow-hidden">
        <CodeMirrorEditor
          ref={editorRef}
          value={shownText}
          onChange={(value) => {
            if (editing) setText(value);
          }}
          onSave={editing ? () => void handleApply() : undefined}
          filename="flow.yaml"
          // Read-only while applying: the request carries the text from when
          // Apply was pressed, and success replaces the editor's text.
          readOnly={!editing || applying}
          extensions={diffExtensions}
        />
      </div>
      {editing && issues.length > 0 && (
        <ul
          className="flex-shrink-0 max-h-40 overflow-auto border-t bg-muted/20 py-1 text-xs"
          aria-label="Problems"
          data-testid="yaml-issues"
        >
          {issues.map((issue, index) => (
            <li key={`${issue.severity}-${index}`}>
              <button
                type="button"
                className="flex w-full items-start gap-2 px-3 py-1 text-left hover:bg-muted/60 disabled:cursor-default"
                disabled={issue.line == null}
                onClick={() => issue.line != null && goToLine(issue.line)}
              >
                {issue.severity === 'error' ? (
                  <AlertCircle className="mt-px h-3.5 w-3.5 flex-shrink-0 text-destructive" />
                ) : (
                  <AlertTriangle className="mt-px h-3.5 w-3.5 flex-shrink-0 text-warning" />
                )}
                <span className="flex-1">
                  {issue.message}
                  {issue.blocks_commit && (
                    <span className="text-muted-foreground"> (saves, but blocks a commit)</span>
                  )}
                </span>
                {issue.line != null && (
                  <span className="font-mono text-muted-foreground">line {issue.line}</span>
                )}
              </button>
            </li>
          ))}
        </ul>
      )}
      <ConfirmDialog
        open={confirmDiscard}
        onOpenChange={setConfirmDiscard}
        title="Discard YAML edits?"
        description="Your edits to the YAML are not saved. Discard them and go back to the saved draft?"
        confirmLabel="Discard edits"
        cancelLabel="Keep editing"
        variant="destructive"
        onConfirm={stopEditing}
      />
      <ConfirmDialog
        open={confirmStartOver}
        onOpenChange={setConfirmStartOver}
        title="Start over from the new draft?"
        description="Your edits to the YAML are not saved and will be replaced by the newer draft. Copy them first if you need them."
        confirmLabel="Discard edits and start over"
        cancelLabel="Keep my edits"
        variant="destructive"
        onConfirm={startEditing}
      />
    </div>
  );
}
