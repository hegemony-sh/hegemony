// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { RefreshCw, TriangleAlert } from 'lucide-react';

import { DropdownMenuItem, DropdownMenuLabel } from '@/components/ui/dropdown-menu';
import { useSystemVersion } from '@/lib/queries';
import { UI_BUILD, isUiFromAnotherBuild, shortCommit } from '@/lib/version';

/**
 * The bottom of the user menu: which Hegemony release the instance runs.
 *
 * Reads the API's version (GET /system/version). When this UI bundle is from
 * another build, which happens to a tab left open across an upgrade, it says
 * so and offers a reload.
 */
export function VersionMenuSection() {
  const { data, isPending, isError } = useSystemVersion();

  if (isPending) {
    return (
      <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
        Loading version…
      </DropdownMenuLabel>
    );
  }

  if (isError) {
    return (
      <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
        Hegemony UI v{UI_BUILD.version} (server version unavailable)
      </DropdownMenuLabel>
    );
  }

  const commit = shortCommit(data.commit);
  const outdated = isUiFromAnotherBuild(data);

  return (
    <>
      <DropdownMenuLabel
        className="text-xs font-normal text-muted-foreground"
        data-testid="hegemony-version"
      >
        <span className="block">Hegemony v{data.version}</span>
        {commit && (
          <span className="block font-mono" title={data.commit}>
            Build {commit}
          </span>
        )}
      </DropdownMenuLabel>
      {outdated && (
        <>
          <DropdownMenuLabel className="flex items-start gap-2 text-xs font-normal text-warning">
            <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>
              This page is from v{UI_BUILD.version}
              {shortCommit(UI_BUILD.commit) ? ` (build ${shortCommit(UI_BUILD.commit)})` : ''}.
              Reload to use the current version.
            </span>
          </DropdownMenuLabel>
          <DropdownMenuItem className="cursor-pointer" onClick={() => window.location.reload()}>
            <RefreshCw className="mr-2 h-4 w-4" />
            Reload page
          </DropdownMenuItem>
        </>
      )}
    </>
  );
}
