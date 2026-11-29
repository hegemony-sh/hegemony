// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FieldDiffTable - one row per changed field, old value beside new value.
 *
 * Small values render inline; large ones (a nested object, a long string)
 * render as a pre block so the row stays readable. A `{sha256, bytes}` digest
 * reads as "digest …", which is what the API stores for values too large to
 * snapshot, so the row still says *that* the graph changed.
 */

import type { FieldChange } from '@/lib/auditDiff';
import { formatValue, isLargeValue } from '@/lib/auditDiff';
import { cn } from '@/lib/utils';

interface FieldDiffTableProps {
  changes: FieldChange[];
  className?: string;
}

function Value({ value, tone }: { value: unknown; tone: 'from' | 'to' }) {
  const text = formatValue(value);
  const toneClass =
    tone === 'from' ? 'bg-destructive/10 text-destructive' : 'bg-success/10 text-success';
  if (isLargeValue(value)) {
    return (
      <pre className={cn('max-h-48 overflow-auto rounded px-2 py-1 text-xs', toneClass)}>
        {text}
      </pre>
    );
  }
  return (
    <span
      className={cn('inline-block max-w-full break-all rounded px-1.5 py-0.5 text-xs', toneClass)}
    >
      {text}
    </span>
  );
}

export function FieldDiffTable({ changes, className }: FieldDiffTableProps) {
  if (changes.length === 0) {
    return (
      <p className={cn('text-sm text-muted-foreground', className)} data-testid="audit-no-changes">
        No field changes recorded.
      </p>
    );
  }
  return (
    <div className={cn('overflow-x-auto rounded-md border border-border', className)}>
      <table className="w-full text-sm" data-testid="audit-field-diff">
        <thead className="bg-muted/50 text-left text-xs uppercase text-muted-foreground">
          <tr>
            <th className="px-3 py-2 font-medium">Field</th>
            <th className="px-3 py-2 font-medium">Before</th>
            <th className="px-3 py-2 font-medium">After</th>
          </tr>
        </thead>
        <tbody>
          {changes.map((change) => (
            <tr key={change.field} className="border-t border-border align-top">
              <td className="whitespace-nowrap px-3 py-2 font-mono text-xs">{change.field}</td>
              <td className="px-3 py-2">
                <Value value={change.from} tone="from" />
              </td>
              <td className="px-3 py-2">
                <Value value={change.to} tone="to" />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
