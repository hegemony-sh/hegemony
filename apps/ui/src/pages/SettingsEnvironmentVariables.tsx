// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsEnvironmentVariables — read-only admin view of env var *names*
 * discovered across the API and worker processes. Values are intentionally
 * never displayed.
 */
import { useQuery } from '@tanstack/react-query';
import { LoaderCircle, Variable as VariableIcon } from 'lucide-react';
import { getEnvironmentVariables } from '@/api/client';
import type { EnvironmentVariableEntry } from '@/api/contract';
import { PageHeader } from '@/layout/PageHeader';
import { useAuth } from '@/auth';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';

function ScopeBadge({ scope }: { scope: EnvironmentVariableEntry['scope'] }) {
  const label = scope === 'both' ? 'API + Worker' : scope === 'api' ? 'API' : 'Worker';
  const tone =
    scope === 'both'
      ? 'bg-primary/10 text-primary'
      : scope === 'api'
        ? 'bg-secondary text-secondary-foreground'
        : 'bg-accent text-accent-foreground';
  return (
    <span
      className={`inline-flex items-center rounded px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-wider ${tone}`}
    >
      {label}
    </span>
  );
}

export default function SettingsEnvironmentVariables() {
  const { hasRole } = useAuth();

  const { data, isLoading, isError, error, refetch, isFetching } = useQuery({
    queryKey: ['settings', 'environment-variables'],
    queryFn: getEnvironmentVariables,
    enabled: hasRole('admin'),
    staleTime: 15_000,
  });

  if (!hasRole('admin')) {
    return <PermissionDenied message="You do not have permission to view Environment Variables." />;
  }

  return (
    <div>
      <PageHeader title="Environment Variables" backTo={{ label: 'Settings', to: '/settings' }} />

      <p className="mb-4 text-sm text-muted-foreground">
        Names of environment variables visible to the API and worker processes. Values are never
        exposed.
      </p>

      {isLoading ? (
        <div className="flex items-center justify-center py-12 text-muted-foreground">
          <LoaderCircle className="mr-2 h-4 w-4 animate-spin" />
          Loading…
        </div>
      ) : isError ? (
        <Card>
          <CardContent className="py-8 text-center">
            <p className="text-sm text-destructive">
              {error instanceof Error ? error.message : 'Failed to load environment variables'}
            </p>
            <Button
              type="button"
              variant="link"
              size="sm"
              onClick={() => refetch()}
              className="mt-3 h-auto p-0 text-sm"
            >
              Retry
            </Button>
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-6">
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <VariableIcon className="h-4 w-4 text-muted-foreground" />
                All discovered names
                {isFetching && (
                  <LoaderCircle className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                )}
                <span className="ml-auto font-mono text-xs text-muted-foreground">
                  {data?.merged?.length ?? 0} total
                </span>
              </CardTitle>
            </CardHeader>
            <CardContent>
              {data?.merged && data.merged.length > 0 ? (
                <div className="overflow-hidden rounded border border-border">
                  <table className="w-full text-sm">
                    <thead className="bg-muted/50 text-left text-xs uppercase tracking-wider text-muted-foreground">
                      <tr>
                        <th className="px-3 py-2 font-medium">Name</th>
                        <th className="px-3 py-2 font-medium">Scope</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.merged.map((entry) => (
                        <tr key={entry.name} className="border-t border-border">
                          <td className="px-3 py-1.5 font-mono text-xs">{entry.name}</td>
                          <td className="px-3 py-1.5">
                            <ScopeBadge scope={entry.scope} />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-sm text-muted-foreground">
                  No environment variables have been reported yet.
                </p>
              )}
            </CardContent>
          </Card>

          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="text-sm">
                  API process
                  <span className="ml-2 font-mono text-xs text-muted-foreground">
                    ({data?.api_keys?.length ?? 0})
                  </span>
                </CardTitle>
              </CardHeader>
              <CardContent>
                {data?.api_keys && data.api_keys.length > 0 ? (
                  <ul className="max-h-72 overflow-y-auto font-mono text-xs">
                    {data.api_keys.map((name) => (
                      <li key={name} className="border-b border-border/40 py-0.5">
                        {name}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="text-sm text-muted-foreground">No API env vars recorded.</p>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-sm">
                  Workers
                  <span className="ml-2 font-mono text-xs text-muted-foreground">
                    ({data?.workers?.length ?? 0})
                  </span>
                </CardTitle>
              </CardHeader>
              <CardContent>
                {data?.workers && data.workers.length > 0 ? (
                  <div className="space-y-3">
                    {data.workers.map((worker) => (
                      <div key={worker.worker_id}>
                        <p className="font-mono text-xs text-muted-foreground">
                          {worker.worker_id} ({worker.keys?.length ?? 0})
                        </p>
                        {worker.keys && worker.keys.length > 0 && (
                          <ul className="mt-1 max-h-48 overflow-y-auto pl-3 font-mono text-xs">
                            {worker.keys.map((name) => (
                              <li key={name} className="border-b border-border/40 py-0.5">
                                {name}
                              </li>
                            ))}
                          </ul>
                        )}
                      </div>
                    ))}
                  </div>
                ) : (
                  <p className="text-sm text-muted-foreground">No worker has registered yet.</p>
                )}
              </CardContent>
            </Card>
          </div>
        </div>
      )}
    </div>
  );
}
