// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ProblemsPanel - lists the current form's validation problems by severity.
 *
 * Errors, warnings, and information are grouped rather than interleaved, so an
 * author can tell what blocks a save from what is merely advice.
 */

import { AlertCircle, AlertTriangle, X } from 'lucide-react';

import type { ValidationProblem } from '../../api/contract';
import { Button } from '../../components/ui/button';

interface ProblemsPanelProps {
  problems: ValidationProblem[];
  onClose: () => void;
}

export function ProblemsPanel({ problems, onClose }: ProblemsPanelProps) {
  const errors = problems.filter((p) => p.severity === 'error');
  const warnings = problems.filter((p) => p.severity === 'warning');
  const infos = problems.filter((p) => p.severity === 'info');

  return (
    <div className="border-t border-border bg-card max-h-48 overflow-hidden flex flex-col">
      <div className="flex items-center justify-between px-3 py-1.5 border-b border-border shrink-0">
        <span className="text-xs font-semibold text-foreground">Problems ({problems.length})</span>
        <Button
          size="sm"
          variant="ghost"
          className="h-6 w-6 p-0"
          onClick={onClose}
          aria-label="Close problems panel"
        >
          <X className="h-3.5 w-3.5" />
        </Button>
      </div>
      <div className="overflow-y-auto">
        {problems.length === 0 && (
          <p className="text-xs text-muted-foreground px-3 py-2">No problems detected.</p>
        )}
        {[...errors, ...warnings, ...infos].map((p, i) => (
          <div
            key={i}
            className={`flex items-start gap-2 px-3 py-1.5 text-xs border-b border-border/50 ${
              p.severity === 'error'
                ? 'text-destructive'
                : p.severity === 'warning'
                  ? 'text-warning'
                  : 'text-muted-foreground'
            }`}
          >
            {p.severity === 'error' ? (
              <AlertCircle className="h-3.5 w-3.5 shrink-0 mt-0.5" />
            ) : (
              <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" />
            )}
            <div className="min-w-0">
              <span className="font-mono text-[10px] text-muted-foreground mr-1.5">[{p.code}]</span>
              {p.message}
              {p.node_id && (
                <span className="ml-1.5 text-[10px] text-muted-foreground font-mono">
                  ({p.node_id})
                </span>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
