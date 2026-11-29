// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * WorkflowIdentifiers - the Temporal ids behind a run, for platform admins.
 *
 * The app deliberately does not link out to the Temporal console: it
 * authenticates nobody and is scoped to no organization, so it is closed by
 * default and opened on demand from the host (see
 * docs/operations/temporal-admin-access.md). That leaves an admin who has
 * legitimately opened it needing to find the workflow, and nothing else in the
 * UI renders either id.
 *
 * So this shows them, read-only, to platform admins. The gate is tidiness
 * rather than secrecy - both values are already on the Run schema and reach
 * every reader of the run - and copying them is the point, because they are
 * pasted into `tctl` or the console's search box.
 */

import { useId, useState } from 'react';
import { Check, Copy } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useAuth } from '@/auth';
import { useCopyToClipboard } from '../../lib/useCopyToClipboard';
import type { RunDetail } from '../../api/contract';

interface WorkflowIdentifiersProps {
  run: RunDetail['run'];
}

interface IdentifierRowProps {
  label: string;
  value: string;
}

function IdentifierRow({ label, value }: IdentifierRowProps) {
  const { state, copy } = useCopyToClipboard();

  return (
    <div className="flex items-center gap-2 min-w-0">
      <span className="shrink-0">{label}:</span>
      <code className="truncate font-mono text-xs text-foreground/80" title={value}>
        {value}
      </code>
      <Button
        variant="ghost"
        size="sm"
        onClick={() => void copy(value)}
        aria-label={`Copy ${label}`}
        className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground"
      >
        {state === 'copied' ? (
          <>
            <Check className="w-3 h-3 mr-1" />
            Copied!
          </>
        ) : state === 'error' ? (
          <>
            <Copy className="w-3 h-3 mr-1" />
            Copy failed
          </>
        ) : (
          <>
            <Copy className="w-3 h-3 mr-1" />
            Copy
          </>
        )}
      </Button>
    </div>
  );
}

export function WorkflowIdentifiers({ run }: WorkflowIdentifiersProps) {
  const { isPlatformAdmin } = useAuth();
  const [expanded, setExpanded] = useState(false);
  const contentId = useId();

  if (!isPlatformAdmin || !run.workflow_id) {
    return null;
  }

  return (
    <div className="mt-4 text-sm text-muted-foreground">
      <Button
        variant="ghost"
        size="sm"
        onClick={() => setExpanded((open) => !open)}
        aria-expanded={expanded}
        aria-controls={contentId}
        className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground"
      >
        {expanded ? 'Hide' : 'Show'} Temporal identifiers
      </Button>
      {expanded && (
        <div id={contentId} className="mt-2 space-y-1">
          <IdentifierRow label="Workflow ID" value={run.workflow_id} />
          {run.temporal_run_id && (
            <IdentifierRow label="Temporal run ID" value={run.temporal_run_id} />
          )}
        </div>
      )}
    </div>
  );
}
