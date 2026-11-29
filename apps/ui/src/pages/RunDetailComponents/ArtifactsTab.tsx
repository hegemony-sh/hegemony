// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ArtifactsTab - Tab content showing collected artifacts with diff viewing
 */
import { Check, ChevronDown, ChevronRight, Copy, Download, MapPin } from 'lucide-react';
import { useState } from 'react';
import type { RunArtifact, StepRun } from '../../api/contract';
import { downloadRunArtifact } from '../../api/client';
import { Button } from '../../components/ui/button';
import { TagBadge } from '../../components/TagBadge';
import { DiffViewer } from '../../components/DiffViewer';
import { comparisonItems, comparisonVerdict } from '../../lib/comparisonVerdict';
import { formatBytes, formatTime } from '../../lib/formatters';
import { isMonitorHandler } from '../../lib/stepHandlers';
import { EgressArtifactContent } from './EgressReportView';
import type { ArtifactsTabProps } from './types';

/**
 * Filter out low-value artifacts that don't provide meaningful content.
 * Exported so RunDetail can use the same logic for tab counts.
 */
function getArtifactTextContent(artifact: RunArtifact): string | null {
  if (typeof artifact.content_text === 'string' && artifact.content_text.length > 0) {
    return artifact.content_text;
  }

  if (artifact.content_json !== undefined && artifact.content_json !== null) {
    return JSON.stringify(artifact.content_json, null, 2);
  }

  return null;
}

function isJsonBackedTextContent(artifact: RunArtifact): boolean {
  const hasTextContent =
    typeof artifact.content_text === 'string' && artifact.content_text.length > 0;
  return !hasTextContent && artifact.content_json !== undefined && artifact.content_json !== null;
}

export function filterArtifacts(artifacts: RunArtifact[], stepRuns: StepRun[]): RunArtifact[] {
  return artifacts.filter((artifact) => {
    // Get step info to check handler
    const stepRun = stepRuns.find((s) => s.id === artifact.step_run_id);
    const handler = stepRun?.handler || '';

    // Filter out step_result artifacts from non-essential handlers
    if (artifact.kind === 'step_result') {
      // Exact ids: with plugin namespaces a substring match could hide
      // unrelated third-party handlers (e.g. "myflow.notify"). monitor.start
      // and monitor.stop no longer exist, but runs recorded with them do.
      const lowValueHandlers = new Set([
        'general.sleep',
        'flow.notify',
        'monitor.start',
        'monitor.stop',
      ]);
      if (lowValueHandlers.has(handler)) {
        return false;
      }
    }

    // Filter out connectivity_monitor artifacts (samples are in Monitors tab)
    if (artifact.kind === 'connectivity_monitor') {
      return false;
    }

    // Filter out transport_meta artifacts from monitors (low-value startup info)
    if (artifact.kind === 'transport_meta' && isMonitorHandler(handler)) {
      return false;
    }

    return true;
  });
}

export function ArtifactsTab({
  artifacts,
  stepRuns,
  expandedArtifact,
  onToggleArtifact,
  runId,
}: ArtifactsTabProps) {
  const filteredArtifacts = filterArtifacts(artifacts, stepRuns);

  // Sort artifacts by created_at time
  const sortedArtifacts = [...filteredArtifacts].sort((a, b) => {
    return new Date(a.created_at).getTime() - new Date(b.created_at).getTime();
  });

  return (
    <div className="artifacts-view">
      {sortedArtifacts.length === 0 ? (
        <div className="empty-state">
          {artifacts.length === 0 ? 'No artifacts collected' : 'No meaningful artifacts to display'}
        </div>
      ) : (
        <div className="artifacts-list">
          {sortedArtifacts.map((artifact) => {
            const stepRun = stepRuns.find((s) => s.id === artifact.step_run_id);
            const stepName = stepRun?.name || 'Unknown Step';
            const handler = stepRun?.handler || null;
            // Phase is an optional tag: with none set, the row shows no chip
            // rather than an invented one.
            const phase = artifact.phase || stepRun?.tags?.phase || null;
            const hasError =
              artifact.content_json?.success === false ||
              (artifact.content_json?.exit_code !== undefined &&
                artifact.content_json.exit_code !== 0);
            const errorMsg = artifact.content_json?.error as string | undefined;
            const isDownloadable =
              artifact.kind === 'downloadable_file' || Boolean(artifact.content_object_key);
            const contentDeleted =
              isDownloadable &&
              Boolean(artifact.content_deleted_at) &&
              !artifact.content_object_key;
            const artifactTextContent = getArtifactTextContent(artifact);
            const hasText = Boolean(artifactTextContent && artifactTextContent.length > 0);
            const expandable = !isDownloadable;
            const isExpanded = expandable && expandedArtifact === artifact.id;

            return (
              <div
                key={artifact.id}
                className={`artifact-item @container ${hasError ? 'artifact-error' : ''}`}
              >
                <div
                  className={`artifact-header ${expandable ? '' : '!cursor-default'}`}
                  onClick={
                    expandable
                      ? () =>
                          onToggleArtifact(expandedArtifact === artifact.id ? null : artifact.id)
                      : undefined
                  }
                >
                  <span className="artifact-time">{formatTime(artifact.created_at)}</span>
                  <span className="artifact-status">{hasError ? '✗' : '✓'}</span>
                  <span className="flex min-w-0 flex-1 items-center gap-2">
                    {artifact.kind === 'cli_output' && artifact.name !== 'Configuration' ? (
                      // inline-block so truncate applies to <code>; long script
                      // commands must ellipsize instead of painting over the chips
                      <code
                        className="artifact-name artifact-name-code inline-block min-w-0 max-w-full flex-[0_1_auto] truncate"
                        title={artifact.name}
                      >
                        {artifact.name}
                      </code>
                    ) : (
                      <span className="artifact-name min-w-0 truncate" title={artifact.name}>
                        {artifact.name}
                      </span>
                    )}
                    {isDownloadable && typeof artifact.size_bytes === 'number' && (
                      <span className="shrink-0 font-mono text-xs text-muted-foreground">
                        {formatBytes(artifact.size_bytes)}
                      </span>
                    )}
                    {contentDeleted ? (
                      <span
                        className="shrink-0 text-[0.7rem] italic text-destructive"
                        title="Content was deleted"
                      >
                        deleted
                      </span>
                    ) : (
                      <ArtifactRowActions
                        artifact={artifact}
                        runId={runId}
                        isDownloadable={isDownloadable}
                        hasText={hasText}
                        textContent={artifactTextContent}
                      />
                    )}
                  </span>
                  {phase && (
                    <span className="whitespace-nowrap @max-[780px]:hidden">
                      <TagBadge tagKey="phase" value={phase} compact />
                    </span>
                  )}
                  <span
                    className="artifact-step-label min-w-0 max-w-72 shrink truncate @max-[660px]:hidden"
                    title={stepName}
                  >
                    {stepName}
                  </span>
                  {handler && (
                    <code
                      className="text-xs bg-muted px-1 py-0.5 rounded whitespace-nowrap @max-[780px]:hidden"
                      title={handler}
                    >
                      {handler}
                    </code>
                  )}
                  {Boolean(artifact.device_id || artifact.content_json?.device_name) && (
                    <span
                      className="artifact-device min-w-0 max-w-48 shrink truncate @max-[540px]:hidden"
                      title={String((artifact.content_json?.device_name as string) || 'device')}
                    >
                      <MapPin className="h-3 w-3 inline mr-1" />
                      {String((artifact.content_json?.device_name as string) || 'device')}
                    </span>
                  )}
                  <span className="artifact-kind whitespace-nowrap @max-[900px]:hidden">
                    {artifact.kind}
                  </span>
                  {expandable && (
                    <span className="artifact-expand">
                      {isExpanded ? (
                        <ChevronDown className="h-4 w-4" />
                      ) : (
                        <ChevronRight className="h-4 w-4" />
                      )}
                    </span>
                  )}
                </div>
                {hasError && errorMsg && <div className="artifact-error-msg">{errorMsg}</div>}
                {isExpanded && (
                  <div className="artifact-content">
                    {artifact.kind === 'container_output' && artifact.content_json ? (
                      <ContainerOutputView artifact={artifact} />
                    ) : artifact.kind === 'comparison_result' && artifact.content_json ? (
                      <ComparisonResult artifact={artifact} />
                    ) : artifact.kind === 'egress_report' && artifact.content_json ? (
                      <EgressArtifactContent json={artifact.content_json} />
                    ) : artifact.content_text ? (
                      <pre>{artifact.content_text}</pre>
                    ) : artifact.content_json ? (
                      <pre>{JSON.stringify(artifact.content_json, null, 2)}</pre>
                    ) : (
                      <span className="no-content">No content</span>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function sanitizeArtifactFilename(filename: string, fallback = 'artifact.txt'): string {
  const basename = (filename || fallback).replace(/\\/g, '/').split('/').pop() || fallback;
  const withoutUnsafeChars = Array.from(basename)
    .map((char) => {
      const code = char.charCodeAt(0);
      return code < 32 || code === 127 || char === '"' || char === '\\' || char === '/'
        ? '_'
        : char;
    })
    .join('');
  const cleaned = withoutUnsafeChars
    .replace(/[^\p{L}\p{N}\p{M}._ -]+/gu, '_')
    .trim()
    .replace(/^[. ]+|[. ]+$/g, '');
  return cleaned || fallback;
}

/**
 * Trigger a client-side download of plain-text artifact content as a file.
 */
function downloadTextContent(filename: string, text: string): void {
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement('a');
    a.href = url;
    a.download = sanitizeArtifactFilename(filename);
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    URL.revokeObjectURL(url);
  }
}

/**
 * ArtifactRowActions - Inline action icons shown next to an artifact name.
 *
 * - Downloadable (binary) artifacts get a single download icon that streams the
 *   stored object from the API.
 * - Text artifacts get copy-to-clipboard and download icons that operate on the
 *   inline text content (no object storage involved).
 */
function ArtifactRowActions({
  artifact,
  runId,
  isDownloadable,
  hasText,
  textContent,
}: {
  artifact: RunArtifact;
  runId?: string;
  isDownloadable: boolean;
  hasText: boolean;
  textContent: string | null;
}) {
  const [copied, setCopied] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleServerDownload = async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!runId) return;
    setError(null);
    setDownloading(true);
    try {
      await downloadRunArtifact(runId, artifact.id, artifact.name);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Download failed');
    } finally {
      setDownloading(false);
    }
  };

  const handleTextDownload = (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!textContent) return;

    const fallbackName = isJsonBackedTextContent(artifact) ? 'artifact.json' : 'artifact.txt';
    const baseName = artifact.name || fallbackName;
    const filename =
      isJsonBackedTextContent(artifact) && !baseName.toLowerCase().endsWith('.json')
        ? `${baseName}.json`
        : baseName;
    downloadTextContent(filename, textContent);
  };

  const handleCopy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!textContent) return;
    try {
      await navigator.clipboard.writeText(textContent);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      setError('Copy failed');
    }
  };

  if (!isDownloadable && !hasText) return null;

  return (
    <span className="inline-flex shrink-0 items-center gap-1">
      {hasText && (
        <>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            title={copied ? 'Copied' : 'Copy to clipboard'}
            aria-label="Copy to clipboard"
            onClick={handleCopy}
          >
            {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            title="Download"
            aria-label="Download"
            onClick={handleTextDownload}
          >
            <Download className="h-4 w-4" />
          </Button>
        </>
      )}
      {isDownloadable && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="h-7 w-7"
          title={downloading ? 'Downloading…' : 'Download'}
          aria-label="Download"
          onClick={handleServerDownload}
          disabled={downloading || !runId}
        >
          <Download className="h-4 w-4" />
        </Button>
      )}
      {error && <span className="text-xs text-destructive ml-1">{error}</span>}
    </span>
  );
}

/**
 * ComparisonResult - Renders diff viewer for comparison artifacts
 */
/**
 * ComparisonItems - Each compared output with its own result. Shown when
 * several were compared: one that failed may have no diff to draw (in
 * `changed` mode an output that did not change), so the diffs alone hide it.
 */
function ComparisonItems({ content }: { content: Record<string, unknown> | null | undefined }) {
  const items = comparisonItems(content);
  if (items.length < 2) return null;
  return (
    <ul className="diff-items" aria-label="Compared outputs">
      {items.map((item) => (
        <li key={item.label} className={item.passed ? 'diff-item-pass' : 'diff-item-fail'}>
          <span aria-hidden="true">{item.passed ? '✓' : '✗'}</span> {item.label}
          {item.outcome ? <span className="diff-item-outcome"> — {item.outcome}</span> : null}
        </li>
      ))}
    </ul>
  );
}

function ComparisonResult({ artifact }: { artifact: RunArtifact }) {
  const verdict = comparisonVerdict(artifact.content_json);
  // Extract diff data from nested structure
  const diffData = artifact.content_json?.diff as
    | Record<
        string,
        {
          diff?: {
            differences?: Array<{
              text_diff?: string[];
              before_text?: string;
              after_text?: string;
              type?: string;
            }>;
          };
        }
      >
    | undefined;

  // Collect all diffs with their artifact names for side-by-side view
  const allDiffs: Array<{
    artifactName: string;
    beforeText: string;
    afterText: string;
    textDiff?: string[];
  }> = [];

  if (diffData) {
    for (const [artifactName, artifactDiff] of Object.entries(diffData)) {
      const differences = artifactDiff?.diff?.differences;
      if (differences && Array.isArray(differences)) {
        for (const d of differences) {
          if (d.before_text && d.after_text) {
            allDiffs.push({
              artifactName,
              beforeText: d.before_text,
              afterText: d.after_text,
              textDiff: d.text_diff,
            });
          } else if (d.text_diff && Array.isArray(d.text_diff)) {
            // Legacy format without raw text
            allDiffs.push({
              artifactName,
              beforeText: '',
              afterText: '',
              textDiff: d.text_diff,
            });
          }
        }
      }
    }
  }

  const beforeStep = String(
    artifact.content_json?.before_step || artifact.content_json?.precheck_step_id || 'baseline',
  );
  const afterStep = String(
    artifact.content_json?.after_step || artifact.content_json?.postcheck_step_id || 'current',
  );

  if (allDiffs.length > 0) {
    return (
      <div className="diff-view">
        <div className="diff-summary">
          <span className={`diff-verdict ${verdict.passed ? 'diff-match' : 'diff-mismatch'}`}>
            {verdict.label}
          </span>
          <span className="diff-stats">
            {beforeStep} → {afterStep}
          </span>
        </div>
        <ComparisonItems content={artifact.content_json} />
        {allDiffs.map((diff, idx) => (
          <div key={idx} className="diff-artifact-section">
            {diff.beforeText && diff.afterText ? (
              <DiffViewer
                beforeText={diff.beforeText}
                afterText={diff.afterText}
                beforeTitle={`${beforeStep}`}
                afterTitle={`${afterStep}`}
                artifactName={diff.artifactName}
              />
            ) : diff.textDiff ? (
              // Legacy unified diff view
              <div className="legacy-diff">
                <div className="diff-artifact-header">{diff.artifactName}</div>
                <pre className="diff-content">
                  {diff.textDiff.map((line: string, lineIdx: number) => {
                    let className = 'diff-line';
                    if (line.startsWith('+') && !line.startsWith('+++')) {
                      className += ' diff-added';
                    } else if (line.startsWith('-') && !line.startsWith('---')) {
                      className += ' diff-removed';
                    } else if (line.startsWith('@@')) {
                      className += ' diff-hunk';
                    }
                    return (
                      <div key={lineIdx} className={className}>
                        {line}
                      </div>
                    );
                  })}
                </pre>
              </div>
            ) : null}
          </div>
        ))}
      </div>
    );
  }

  // Fallback: show the verdict and JSON
  return (
    <div className="diff-view">
      <div className="diff-summary">
        <span className={`diff-verdict ${verdict.passed ? 'diff-match' : 'diff-mismatch'}`}>
          {verdict.label}
        </span>
        <span className="diff-stats">
          {(artifact.content_json?.artifacts_compared as unknown[] | undefined)?.length || 0}{' '}
          artifact(s) compared
        </span>
      </div>
      <ComparisonItems content={artifact.content_json} />
      <pre>{JSON.stringify(artifact.content_json, null, 2)}</pre>
    </div>
  );
}

/**
 * OutputStreamBlock - A labelled stdout/stderr/output stream with copy and
 * download icons. Used inside container output and similar multi-stream views.
 */
function OutputStreamBlock({
  label,
  text,
  filename,
  variant = 'default',
}: {
  label: string;
  text: string;
  filename: string;
  variant?: 'default' | 'error';
}) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard unavailable; silently ignore.
    }
  };

  return (
    <div>
      <div className="flex items-center justify-between mb-1">
        <span className="text-xs font-medium text-muted-foreground">{label}</span>
        <span className="inline-flex shrink-0 items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            title={copied ? 'Copied' : 'Copy to clipboard'}
            aria-label={`Copy ${label}`}
            onClick={handleCopy}
          >
            {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="h-7 w-7"
            title="Download"
            aria-label={`Download ${label}`}
            onClick={() => downloadTextContent(filename, text)}
          >
            <Download className="h-4 w-4" />
          </Button>
        </span>
      </div>
      <pre
        className={`rounded-md p-3 text-sm font-mono overflow-x-auto max-h-96 overflow-y-auto ${
          variant === 'error' ? 'bg-destructive/10' : 'bg-muted'
        }`}
      >
        {text}
      </pre>
    </div>
  );
}

/**
 * ContainerOutputView - Renders container execution output with metadata header
 */
function ContainerOutputView({ artifact }: { artifact: RunArtifact }) {
  const json = artifact.content_json as Record<string, unknown> | undefined;
  const exitCodeRaw = json?.exit_code;
  const exitCode = typeof exitCodeRaw === 'number' ? exitCodeRaw : undefined;
  const imageRaw = json?.image;
  const image = typeof imageRaw === 'string' ? imageRaw : undefined;
  const durationRaw = json?.duration_seconds;
  const duration =
    typeof durationRaw === 'number' && Number.isFinite(durationRaw) ? durationRaw : undefined;
  const stdout = typeof json?.stdout === 'string' ? json.stdout : '';
  const stderr = typeof json?.stderr === 'string' ? json.stderr : '';
  const truncatedRaw = json?.truncated;
  const truncated = typeof truncatedRaw === 'boolean' ? truncatedRaw : undefined;

  const baseName = artifact.name.replace(/\.[^./\\]+$/, '') || 'container-output';

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-3 text-xs text-muted-foreground">
        {image && (
          <span>
            Image: <code className="text-foreground">{image}</code>
          </span>
        )}
        {exitCode !== undefined && (
          <span>
            Exit:{' '}
            <code className={exitCode === 0 ? 'text-success' : 'text-destructive'}>{exitCode}</code>
          </span>
        )}
        {duration !== undefined && <span>Duration: {duration.toFixed(1)}s</span>}
      </div>
      {stdout ? (
        <OutputStreamBlock label="stdout" text={stdout} filename={`${baseName}.stdout.txt`} />
      ) : !stderr && artifact.content_text ? (
        <OutputStreamBlock
          label="output"
          text={artifact.content_text}
          filename={`${baseName}.output.txt`}
        />
      ) : null}
      {stderr && (
        <OutputStreamBlock
          label="stderr"
          text={stderr}
          filename={`${baseName}.stderr.txt`}
          variant="error"
        />
      )}
      {truncated && (
        <div className="text-xs text-muted-foreground">
          ⚠ Output was truncated (exceeded size limit)
        </div>
      )}
    </div>
  );
}
