// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * DefinitionDiff - the unified diff a flow entry carries, rendered as a patch.
 *
 * The entry snapshots the definition as a digest, so the field diff can only
 * say it changed. This is the change itself, in the canonical YAML the flow
 * exports as and git stores, coloured the way every other patch is: additions
 * green, removals red, hunk headers muted.
 */

import type { DefinitionDiff as DefinitionDiffData } from '@/lib/auditDiff';
import { cn } from '@/lib/utils';

interface DefinitionDiffProps {
  diff: DefinitionDiffData;
  className?: string;
}

function lineClass(line: string): string {
  if (line.startsWith('+++') || line.startsWith('---')) return 'text-muted-foreground';
  if (line.startsWith('@@')) return 'text-muted-foreground bg-muted/60';
  if (line.startsWith('+')) return 'bg-success/10 text-success';
  if (line.startsWith('-')) return 'bg-destructive/10 text-destructive';
  return 'text-foreground/80';
}

export function DefinitionDiff({ diff, className }: DefinitionDiffProps) {
  const lines = diff.patch.split('\n');
  return (
    <div className={cn('space-y-2', className)} data-testid="audit-definition-diff">
      <div className="overflow-auto rounded border">
        <pre className="w-max min-w-full text-xs leading-5">
          {lines.map((line, index) => (
            <div
              // Patch lines have no id and repeat; the index is their identity.
              key={index}
              className={cn('px-3 font-mono whitespace-pre', lineClass(line))}
            >
              {line === '' ? ' ' : line}
            </div>
          ))}
        </pre>
      </div>
      {diff.truncated && (
        <p className="text-muted-foreground text-xs" data-testid="audit-diff-truncated">
          Showing the first {lines.length} lines
          {diff.totalLines !== null ? ` of ${diff.totalLines}` : ''}. The full definition is on the
          flow.
        </p>
      )}
    </div>
  );
}
