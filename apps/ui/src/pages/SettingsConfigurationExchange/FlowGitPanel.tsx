// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowGitPanel — lists Git-linked flows with deep-link actions.
 *
 * Per spec §10, the Configuration Exchange unified page surfaces all flows
 * that are linked to a Git repository together with quick-access actions.
 * Per-flow Pull/Push/Detach controls remain on the flow detail page; rows
 * here deep-link there to preserve the existing UX.
 */
import { ExternalLink, GitBranch } from 'lucide-react';
import { Link } from 'react-router-dom';

import { Button } from '@/components/ui/button';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { GitSyncBadge } from '@/components/git/GitSyncBadge';
import { useFlows } from '@/lib/queries';
import { formatDateWithOffset } from '@/lib/formatters';
import type { Flow } from '@/api/contract';

function flowGitColumns(): Column<Flow>[] {
  return [
    {
      id: 'name',
      header: 'Flow',
      accessor: (flow) => (
        <Link to={`/flows/${flow.id}`} className="font-medium text-primary hover:underline">
          {flow.name}
        </Link>
      ),
    },
    {
      id: 'repo',
      header: 'Repository',
      accessor: (flow) => (
        <span className="text-sm">{flow.git?.git_repo_name ?? flow.git?.git_repo_id ?? '—'}</span>
      ),
    },
    {
      id: 'branch',
      header: 'Branch',
      accessor: (flow) => <span className="text-sm">{flow.git?.git_branch ?? '—'}</span>,
    },
    {
      id: 'path',
      header: 'Path',
      accessor: (flow) => (
        <span className="font-mono text-xs text-muted-foreground">{flow.git?.git_path ?? '—'}</span>
      ),
    },
    {
      id: 'mode',
      header: 'Sync mode',
      accessor: (flow) => <span className="text-sm">{flow.git?.sync_mode ?? '—'}</span>,
    },
    {
      id: 'status',
      header: 'Status',
      accessor: (flow) => <GitSyncBadge git={flow.git} />,
    },
    {
      id: 'last_synced',
      header: 'Last synced',
      accessor: (flow) =>
        flow.git?.last_synced_at ? (
          <span className="text-xs text-muted-foreground">
            {formatDateWithOffset(flow.git.last_synced_at)}
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">Never</span>
        ),
    },
    {
      id: 'actions',
      header: 'Actions',
      accessor: (flow) => (
        <Button asChild size="sm" variant="outline" className="gap-1">
          <Link to={`/flows/${flow.id}`}>
            <ExternalLink className="h-3.5 w-3.5" />
            Open
          </Link>
        </Button>
      ),
    },
  ];
}

const FLOW_GIT_COLUMNS = flowGitColumns();

export function FlowGitPanel() {
  const flowsQuery = useFlows();
  const linkedFlows = (flowsQuery.data ?? []).filter((flow) => Boolean(flow.git?.git_repo_id));

  if (flowsQuery.isLoading) {
    return <p className="text-sm text-muted-foreground">Loading flows…</p>;
  }

  if (flowsQuery.isError) {
    return (
      <p className="text-sm text-destructive">
        Failed to load flows:{' '}
        {flowsQuery.error instanceof Error ? flowsQuery.error.message : 'unknown error'}
      </p>
    );
  }

  return (
    <div className="space-y-4">
      <div>
        <h2 className="text-base font-medium text-foreground">Flows&lt;&gt;Git</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          Flows currently linked to a Git repository. Open a flow to pull, push, or detach it from
          its repo.
        </p>
      </div>

      {linkedFlows.length === 0 ? (
        <EmptyState
          icon={<GitBranch className="h-12 w-12" />}
          title="No Git-linked flows"
          description="Link a flow to a Git repository from the flow editor to manage Git sync from here."
          action={
            <Button asChild variant="outline">
              <Link to="/flows">Browse flows</Link>
            </Button>
          }
        />
      ) : (
        <DataTable columns={FLOW_GIT_COLUMNS} data={linkedFlows} keyAccessor="id" />
      )}
    </div>
  );
}
