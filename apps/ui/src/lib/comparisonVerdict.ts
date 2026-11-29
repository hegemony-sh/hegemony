// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The verdict line of an `evidence.compare` result artifact
 * (`kind: 'comparison_result'`).
 *
 * The artifact's `passed` field says whether the comparison's expectation
 * held, not whether both sides are equal: in `changed` mode a difference is
 * what passes the step. So the label says whether the check passed and, when
 * the artifact names its comparison type, what was expected. Artifacts
 * without a known type get a plain Passed/Failed.
 *
 * Only `passed` is read. The step also wrote the same value as `match` until
 * hegemony-step-plugins dropped it; every public step release writes
 * `passed`, so an artifact without it counts as failed.
 */

export interface ComparisonVerdict {
  passed: boolean;
  label: string;
}

/** What each comparison type expects, phrased for a pass and for a failure. */
const OUTCOMES: Record<string, { passed: string; failed: string }> = {
  exact: { passed: 'no differences', failed: 'differences found' },
  json_diff: { passed: 'no differences', failed: 'differences found' },
  changed: { passed: 'changed as expected', failed: 'expected a change' },
  // Subset and superset also compare list items and dict keys and values,
  // so the wording says "content", not "lines".
  subset: { passed: 'precheck content kept', failed: 'precheck content missing or changed' },
  superset: { passed: 'content kept and added', failed: 'expected content kept and added' },
};

function nonEmptyArray(value: unknown): boolean {
  return Array.isArray(value) && value.length > 0;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function hasCaptureError(value: unknown): boolean {
  return isRecord(value) && ('precheck_error' in value || 'postcheck_error' in value);
}

/**
 * Whether a capture failed on either side. The step records the error in
 * `diff` itself for a single named artifact, and in `diff[label].diff` per
 * artifact otherwise.
 */
function captureFailed(diff: unknown): boolean {
  if (!isRecord(diff)) return false;
  if (hasCaptureError(diff)) return true;
  return Object.values(diff).some((entry) => isRecord(entry) && hasCaptureError(entry.diff));
}

/** One compared output (a device and command) and whether it met the expectation. */
export interface ComparisonItem {
  label: string;
  passed: boolean;
  /** What the comparison type expects, phrased for this item's outcome. */
  outcome?: string;
}

/**
 * Every compared output with its own result, so a view can show the ones that
 * failed even when they have no diff to draw: in `changed` mode an output that
 * did not change fails the step, yet has no differences.
 *
 * With several outputs the step writes `diff[label] = { passed, diff }`. With
 * one named artifact `diff` is that artifact's own detail, and its result is
 * the comparison's.
 */
export function comparisonItems(
  content: Record<string, unknown> | null | undefined,
): ComparisonItem[] {
  const type = content?.comparison_type;
  const outcomes =
    typeof type === 'string' && Object.prototype.hasOwnProperty.call(OUTCOMES, type)
      ? OUTCOMES[type]
      : undefined;
  // An output whose capture failed was not compared: say so, as the verdict does.
  const item = (label: string, passed: boolean, captureError = false): ComparisonItem => ({
    label,
    passed,
    outcome: captureError
      ? 'capture failed'
      : outcomes
        ? passed
          ? outcomes.passed
          : outcomes.failed
        : undefined,
  });
  const diff = content?.diff;
  if (!isRecord(diff)) return [];
  if ('comparison_type' in diff) {
    const compared = content?.artifacts_compared;
    return Array.isArray(compared)
      ? compared.map((label) =>
          item(String(label), content?.passed === true, hasCaptureError(diff)),
        )
      : [];
  }
  return Object.entries(diff)
    .filter((entry): entry is [string, Record<string, unknown>] => isRecord(entry[1]))
    .map(([label, entry]) => item(label, entry.passed === true, hasCaptureError(entry.diff)));
}

/** The first few labels, then how many more. */
function preview(labels: string[], shown = 2): string {
  const head = labels.slice(0, shown).join(', ');
  return labels.length > shown ? `${head} and ${labels.length - shown} more` : head;
}

export function comparisonVerdict(
  content: Record<string, unknown> | null | undefined,
): ComparisonVerdict {
  const passed = content?.passed === true;
  const type = content?.comparison_type;
  // Own keys only: an inherited name such as "toString" is an unknown type.
  const outcome =
    typeof type === 'string' && Object.prototype.hasOwnProperty.call(OUTCOMES, type)
      ? OUTCOMES[type]
      : undefined;

  if (passed) {
    return { passed, label: outcome ? `✓ Passed — ${outcome.passed}` : '✓ Passed' };
  }
  if (!outcome) {
    return { passed, label: '✗ Failed' };
  }
  // A failure that is not about the content itself: say what went wrong
  // instead of the type's "expected ..." reason.
  if (Array.isArray(content?.artifacts_compared) && content.artifacts_compared.length === 0) {
    return { passed, label: '✗ Failed — nothing compared' };
  }
  if (nonEmptyArray(content?.missing_in_postcheck)) {
    return { passed, label: '✗ Failed — missing in postcheck' };
  }
  if (captureFailed(content?.diff)) {
    return { passed, label: '✗ Failed — capture failed' };
  }
  // With several outputs compared, name the ones that failed: the others may
  // be all a reader sees in the diff (an unchanged output has none).
  const items = comparisonItems(content);
  const failed = items.filter((item) => !item.passed).map((item) => item.label);
  if (items.length > 1 && failed.length > 0) {
    return { passed, label: `✗ Failed — ${outcome.failed}: ${preview(failed)}` };
  }
  return { passed, label: `✗ Failed — ${outcome.failed}` };
}
