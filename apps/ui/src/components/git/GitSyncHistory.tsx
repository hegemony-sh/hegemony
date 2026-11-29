// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitSyncHistory — Table showing sync history entries.
 */
import { useEffect, useState } from 'react';
import { ChevronDown } from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { StatusBadge } from '@/components/StatusBadge';
import { EmptyState } from '@/components/EmptyState';
import type { GitSyncHistoryItem } from '@/api/contract';
import { getFlowGitSyncHistory, getGitRepoSyncHistory } from '@/api/client';

interface GitSyncHistoryProps {
  flowId?: string;
  repoId?: string;
  limit?: number;
  /** When true, the card header toggles content visibility (default collapsed). */
  collapsible?: boolean;
}

export function GitSyncHistory({
  flowId,
  repoId,
  limit = 20,
  collapsible = false,
}: GitSyncHistoryProps) {
  const [items, setItems] = useState<GitSyncHistoryItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      setLoading(true);
      try {
        const result = flowId
          ? await getFlowGitSyncHistory(flowId, limit)
          : repoId
            ? await getGitRepoSyncHistory(repoId, limit)
            : { items: [] };
        if (!cancelled) {
          setItems(result.items);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : 'Failed to load sync history');
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [flowId, repoId, limit]);

  const statusMap: Record<
    string,
    'success' | 'running' | 'queued' | 'failed' | 'error' | 'default'
  > = {
    succeeded: 'success',
    running: 'running',
    queued: 'queued',
    failed: 'failed',
    conflict: 'error',
    skipped: 'default',
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-32">
        <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-primary" />
      </div>
    );
  }

  if (error) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {error}
      </div>
    );
  }

  if (items.length === 0) {
    return <EmptyState title="No sync history" description="No sync history yet." />;
  }

  const content = (
    <div className="space-y-2">
      {items.map((item) => (
        <div
          key={item.id}
          className="flex items-center justify-between rounded border px-3 py-2 text-sm"
        >
          <div className="flex items-center gap-3">
            <StatusBadge status={statusMap[item.status] ?? 'default'} showDot>
              {item.status}
            </StatusBadge>
            <span className="text-muted-foreground">{item.operation}</span>
            {item.result_sha && (
              <span className="font-mono text-xs text-muted-foreground">
                {item.result_sha.slice(0, 8)}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            {item.git_branch && <span>{item.git_branch}</span>}
            <span>{item.started_at ? new Date(item.started_at).toLocaleString() : '—'}</span>
          </div>
        </div>
      ))}
    </div>
  );

  if (collapsible) {
    return (
      <Collapsible defaultOpen={false}>
        <Card>
          <CardHeader className="p-0">
            <CollapsibleTrigger asChild>
              <button
                type="button"
                className="flex w-full items-center justify-between px-6 py-3 text-left select-none cursor-pointer hover:bg-muted/50 transition-colors"
              >
                <CardTitle className="flex w-full items-center justify-between text-sm font-medium">
                  Sync History
                  <ChevronDown className="h-4 w-4 text-muted-foreground transition-transform [[data-state=open]>&]:rotate-180" />
                </CardTitle>
              </button>
            </CollapsibleTrigger>
          </CardHeader>
          <CollapsibleContent>
            <CardContent className="pt-0">{content}</CardContent>
          </CollapsibleContent>
        </Card>
      </Collapsible>
    );
  }

  return (
    <Card>
      <CardHeader className="py-3">
        <CardTitle className="text-sm font-medium">Sync History</CardTitle>
      </CardHeader>
      <CardContent className="pt-0">{content}</CardContent>
    </Card>
  );
}
