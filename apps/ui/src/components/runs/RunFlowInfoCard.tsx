// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RunFlowInfoCard - the "Flow Information" card of the new-run page: which
 * flow, which committed version.
 *
 * The card is a controlled Collapsible so the page can fold it away once a
 * flow version with a run form is chosen (the form is what the operator came
 * to fill in), while the header keeps a one-line "Flow name · vN" summary of
 * what is selected. Radix unmounts the collapsed content, so every value here
 * is owned by the page and passed in.
 */
import { ChevronDown, Settings } from 'lucide-react';

import type { Flow } from '@/api/contract';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { Label } from '@/components/ui/label';
import { SearchableSelect, type SearchableSelectOption } from '@/components/ui/searchable-select';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { flowVersionLabel } from '@/lib/flowListView';

export interface RunFlowVersionOption {
  version: number;
  message: string | null;
}

interface RunFlowInfoCardProps {
  flows: Flow[];
  selectedFlowId: string;
  onFlowSelect: (flowId: string) => void;
  selectedVersion: number | null;
  onVersionSelect: (version: number | null) => void;
  availableVersions: RunFlowVersionOption[];
  loadingVersions: boolean;
  /** The selected flow has never been committed, so there is nothing to run. */
  needsCommit: boolean;
  /** The selected flow refuses hand-started runs, so this form cannot start one. */
  refusesManualRuns?: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/**
 * Picker rows: pinned flows first (they are the organisation's entry points),
 * then by name. The label carries the version suffix the library shows; the
 * description is the flow's own, prefixed with "Pinned" where that applies,
 * so it reads as a second line rather than a glyph nobody can search for.
 */
export function flowPickerOptions(flows: Flow[]): SearchableSelectOption[] {
  return [...flows]
    .sort((a, b) => {
      if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
      return a.name.localeCompare(b.name);
    })
    .map((flow) => {
      const description = flow.description?.trim() || 'No description';
      return {
        value: flow.id,
        label: `${flow.name} · ${flowVersionLabel(flow)}`,
        description: flow.pinned ? `Pinned · ${description}` : description,
      };
    });
}

/**
 * The newest committed version on offer, or null before the list has loaded.
 *
 * The API answers newest-first, but the marker has to agree with the rows the
 * operator is looking at whatever order they arrive in, so this is the largest
 * number in the list rather than the first entry.
 */
export function latestVersionOf(versions: RunFlowVersionOption[]): number | null {
  if (versions.length === 0) return null;
  return versions.reduce((newest, entry) => Math.max(newest, entry.version), versions[0].version);
}

/**
 * How a version reads wherever it is named: `v3`, or `v3 (latest)` when it is
 * the newest committed one.
 *
 * The marker qualifies the version, so it sits with the version rather than at
 * the end of a row that continues into the commit message - `v3 (latest) -
 * Raise the timeout` cannot be misread as part of what the commit said.
 */
export function runVersionLabel(version: number, latestVersion: number | null): string {
  return version === latestVersion ? `v${version} (latest)` : `v${version}`;
}

/** The collapsed header's summary of the selection, or null before there is one. */
export function runFlowInfoSummary(
  flow: Flow | undefined,
  version: number | null,
  latestVersion: number | null,
): string | null {
  if (!flow || version === null) return null;
  return `${flow.name} · ${runVersionLabel(version, latestVersion)}`;
}

export function RunFlowInfoCard({
  flows,
  selectedFlowId,
  onFlowSelect,
  selectedVersion,
  onVersionSelect,
  availableVersions,
  loadingVersions,
  needsCommit,
  refusesManualRuns = false,
  open,
  onOpenChange,
}: RunFlowInfoCardProps) {
  const selectedFlow = flows.find((flow) => flow.id === selectedFlowId);
  const latestVersion = latestVersionOf(availableVersions);
  const summary = runFlowInfoSummary(selectedFlow, selectedVersion, latestVersion);
  const options = flowPickerOptions(flows);

  return (
    <Collapsible open={open} onOpenChange={onOpenChange}>
      <Card>
        <CardHeader className="p-0">
          <CollapsibleTrigger asChild>
            <button
              type="button"
              className="flex w-full items-center justify-between gap-3 px-6 py-4 text-left select-none cursor-pointer hover:bg-muted/50 transition-colors"
            >
              <CardTitle className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                <span className="flex items-center gap-2">
                  <Settings className="h-5 w-5" />
                  Flow Information
                </span>
                {!open && summary && (
                  <span
                    className="truncate text-sm font-normal text-muted-foreground"
                    data-testid="run-flow-info-summary"
                  >
                    {summary}
                  </span>
                )}
              </CardTitle>
              <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground transition-transform [[data-state=open]>&]:rotate-180" />
            </button>
          </CollapsibleTrigger>
        </CardHeader>
        <CollapsibleContent>
          <CardContent className="grid gap-4 pt-0 md:grid-cols-2">
            {/* A wrapping label names the combobox trigger ("Name" - the
                flow's, inside a card that says Flow Information); the picker
                itself has no aria-label prop. The asterisk is hidden from
                that name. */}
            <label className="block space-y-1.5">
              <span className="text-xs font-medium leading-none">
                Name{' '}
                <span className="text-destructive" aria-hidden="true">
                  *
                </span>
              </span>
              <SearchableSelect
                options={options}
                value={selectedFlowId || undefined}
                onChange={(value) => {
                  // Picking the flow that is already selected changes nothing;
                  // it must not clear the version or the entered values.
                  const next = value ?? '';
                  if (next !== selectedFlowId) onFlowSelect(next);
                }}
                placeholder="Select a flow…"
                searchPlaceholder="Search flows…"
                emptyMessage="No flows match."
              />
            </label>

            <div className="space-y-1.5">
              <Label htmlFor="run-version">
                Version{' '}
                <span className="text-destructive" aria-hidden="true">
                  *
                </span>
              </Label>
              {!selectedFlowId ? (
                <div className="text-sm text-muted-foreground italic">Select a flow first.</div>
              ) : loadingVersions ? (
                <div className="text-sm text-muted-foreground">Loading versions...</div>
              ) : availableVersions.length > 0 ? (
                <>
                  <Select
                    value={selectedVersion?.toString() ?? ''}
                    onValueChange={(value) => onVersionSelect(value ? parseInt(value, 10) : null)}
                  >
                    <SelectTrigger id="run-version" aria-label="Version">
                      <SelectValue placeholder="Select version..." />
                    </SelectTrigger>
                    <SelectContent>
                      {availableVersions.map((version) => (
                        <SelectItem key={version.version} value={version.version.toString()}>
                          {runVersionLabel(version.version, latestVersion)} -{' '}
                          {version.message || 'No message'}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {selectedVersion === null && (
                    <p className="text-xs text-muted-foreground">
                      Select a version to load its parameters.
                    </p>
                  )}
                  {refusesManualRuns && (
                    <p className="text-xs text-amber-700 dark:text-amber-400">
                      Manual runs are turned off for this flow. Only a schedule, a webhook or
                      another flow&apos;s Run Flow step can start it.
                    </p>
                  )}
                </>
              ) : (
                <div className="text-sm text-muted-foreground italic">
                  {needsCommit
                    ? 'Commit this flow before starting a run.'
                    : 'No committed versions available.'}
                </div>
              )}
            </div>
          </CardContent>
        </CollapsibleContent>
      </Card>
    </Collapsible>
  );
}
