// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * EgressReportView - Structured rendering of a step's egress accounting.
 *
 * One parser, two mounts: the Events tab shows a compact expandable row in
 * the milestone stream, and the Artifacts tab renders the persisted
 * egress_report artifact as the same full table. Both read the attrs shape
 * the worker emits alongside the prose line — per-rule counters, totals,
 * scope, and the NFLOG-sampled denied destinations when the sidecar runs.
 *
 * Parsing is defensive rather than trusting the contract: the same artifact
 * kind carries two shapes — the container step's rule table and the worker
 * gate's connection report — each behind its own parser, and anything
 * unrecognised falls back to the raw JSON view, never an empty table.
 */
import { Fragment, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';

export interface EgressRule {
  packets: number;
  family: number;
  action: string;
  role: string;
  destination: string;
  qualifier: string;
  label: string;
}

export interface EgressDeniedDestination {
  destination: string;
  port: number | null;
  proto: string;
  packets: number;
}

export interface EgressReport {
  network: string;
  scope: 'step' | 'policy';
  accepted: number;
  dropped: number;
  rules: EgressRule[];
  /** null when the NFLOG sidecar is not deployed (key absent from the attrs). */
  denied: EgressDeniedDestination[] | null;
}

function asNumber(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function asRecords(value: unknown): Record<string, unknown>[] | null {
  if (!Array.isArray(value)) return null;
  return value.filter((item): item is Record<string, unknown> => {
    return typeof item === 'object' && item !== null;
  });
}

/**
 * Read the report out of event attrs or artifact content_json. Returns null
 * for anything that is not the step-report shape, and the callers fall back
 * to the prose message or the raw JSON view.
 */
export function parseEgressReport(json: unknown): EgressReport | null {
  if (typeof json !== 'object' || json === null) return null;
  const record = json as Record<string, unknown>;
  const ruleRecords = asRecords(record.egress_rules);
  if (ruleRecords === null) return null;
  const deniedRecords = asRecords(record.egress_denied_destinations);
  return {
    network: asString(record.egress_network),
    scope: record.egress_scope === 'step' ? 'step' : 'policy',
    accepted: asNumber(record.egress_packets_accepted),
    dropped: asNumber(record.egress_packets_dropped),
    rules: ruleRecords.map((rule) => ({
      packets: asNumber(rule.packets),
      family: asNumber(rule.family),
      action: asString(rule.action),
      role: asString(rule.role),
      destination: asString(rule.destination),
      qualifier: asString(rule.qualifier),
      label: asString(rule.label),
    })),
    denied:
      deniedRecords === null
        ? null
        : deniedRecords.map((entry) => ({
            destination: asString(entry.destination),
            port: typeof entry.port === 'number' ? entry.port : null,
            proto: asString(entry.proto),
            packets: asNumber(entry.packets),
          })),
  };
}

/** Mirrors the worker's prose form: "169.254.169.254:80/tcp". */
function formatDeniedTarget(entry: EgressDeniedDestination): string {
  let target = entry.destination;
  if (entry.port) target = `${target}:${entry.port}`;
  if (entry.proto) target = `${target}/${entry.proto}`;
  return target;
}

function actionBadgeClass(action: string): string {
  if (action === 'ACCEPT') return 'bg-green-100 text-green-700';
  if (action === 'DROP') return 'bg-destructive/10 text-destructive';
  return 'bg-muted text-muted-foreground';
}

function familyLabel(family: number): string {
  if (family === 4) return 'IPv4';
  if (family === 6) return 'IPv6';
  return 'Unparsed';
}

/**
 * Partition the rules into per-family runs without reordering anything:
 * within a family the row order is the match order, across families order
 * means nothing (they live in separate kernel tables), so each run gets its
 * own section header instead of a Family column pretending one list exists.
 */
function familyGroups(rules: EgressRule[]): { label: string; rules: EgressRule[] }[] {
  const groups: { label: string; rules: EgressRule[] }[] = [];
  for (const rule of rules) {
    const label = familyLabel(rule.family);
    const last = groups[groups.length - 1];
    if (last && last.label === label) last.rules.push(rule);
    else groups.push({ label, rules: [rule] });
  }
  return groups;
}

/**
 * The one-line identity of a report: which network, whose numbers, and the
 * accepted/dropped totals. Shared between the collapsed event row and the
 * full view's header so the two never disagree about what they describe.
 */
function SummaryChips({ report }: { report: EgressReport }) {
  return (
    <>
      <code
        className="max-w-56 truncate rounded bg-muted px-1.5 py-0.5 font-mono text-[11px]"
        title={report.network}
      >
        {report.network}
      </code>
      <span className="rounded bg-blue-100 px-1.5 py-0.5 text-[10px] font-medium text-blue-700">
        {report.scope === 'step' ? 'this step · sent only' : 'policy-wide · all steps'}
      </span>
      <span className="whitespace-nowrap text-xs font-medium text-green-700">
        {report.accepted.toLocaleString()} accepted
      </span>
      <span
        className={`whitespace-nowrap text-xs font-medium ${
          report.dropped > 0 ? 'text-destructive' : 'text-muted-foreground'
        }`}
      >
        {report.dropped.toLocaleString()} dropped
      </span>
    </>
  );
}

/**
 * Full table view: every rule including the zero counts — "the allow rule
 * for this destination matched nothing" is frequently the whole diagnosis —
 * with the sampled denied-destination names underneath when the sidecar
 * provided them.
 *
 * ``header`` is off when the mount already shows the summary chips: the
 * event row keeps them on its always-visible button, and repeating them at
 * the top of the expanded table would say everything twice.
 */
export function EgressReportView({
  report,
  header = true,
}: {
  report: EgressReport;
  header?: boolean;
}) {
  return (
    <div className="space-y-3">
      {header && (
        <div className="flex flex-wrap items-center gap-2">
          <SummaryChips report={report} />
        </div>
      )}

      {report.rules.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          No rule counters were read (the sandbox daemon may have restarted while the step ran).
        </p>
      ) : (
        <div className="overflow-x-auto rounded-md border border-border">
          <table className="w-full text-xs">
            <thead>
              <tr className="bg-muted text-left text-muted-foreground">
                <th className="px-2 py-1.5 font-medium">Action</th>
                <th className="px-2 py-1.5 text-right font-medium">Packets</th>
                <th className="px-2 py-1.5 font-medium">Destination</th>
                <th className="px-2 py-1.5 font-medium">Port/proto</th>
                <th className="px-2 py-1.5 font-medium">Role</th>
              </tr>
            </thead>
            <tbody>
              {familyGroups(report.rules).map((group, groupIdx) => (
                <Fragment key={`${group.label}-${groupIdx}`}>
                  <tr className="border-t border-border bg-muted/50">
                    <td
                      colSpan={5}
                      className="px-2 py-1 text-[10px] font-medium text-muted-foreground"
                    >
                      {group.label}
                      <span className="font-normal"> — first match wins</span>
                    </td>
                  </tr>
                  {group.rules.map((rule, idx) => (
                    <tr
                      key={idx}
                      className={`border-t border-border ${
                        rule.packets === 0 ? 'text-muted-foreground' : ''
                      }`}
                    >
                      <td className="px-2 py-1">
                        <span
                          className={`inline-block rounded px-1.5 py-0.5 text-[10px] font-medium ${actionBadgeClass(
                            rule.action,
                          )} ${rule.packets === 0 ? 'opacity-60' : ''}`}
                        >
                          {rule.action || '?'}
                        </span>
                      </td>
                      <td className="px-2 py-1 text-right font-mono tabular-nums">
                        {rule.packets.toLocaleString()}
                      </td>
                      <td className="px-2 py-1 font-mono" title={rule.label}>
                        {rule.destination || '—'}
                      </td>
                      <td className="px-2 py-1 font-mono">{rule.qualifier || '—'}</td>
                      <td className="px-2 py-1">{rule.role}</td>
                    </tr>
                  ))}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {report.denied !== null && (
        <div>
          <h4 className="text-xs font-medium text-muted-foreground">
            Denied destinations <span className="font-normal">(sampled)</span>
          </h4>
          {report.denied.length === 0 ? (
            <p className="mt-1 text-xs text-muted-foreground">
              Nothing sampled while this step ran.
            </p>
          ) : (
            <ul className="mt-1.5 flex flex-wrap gap-1.5">
              {report.denied.map((entry, idx) => (
                <li
                  key={idx}
                  className="inline-flex items-center gap-1 rounded border border-destructive/30 bg-destructive/5 px-1.5 py-0.5"
                >
                  <code className="font-mono text-[11px] text-destructive">
                    {formatDeniedTarget(entry)}
                  </code>
                  <span className="text-[10px] text-muted-foreground">
                    ×{entry.packets.toLocaleString()}
                  </span>
                </li>
              ))}
            </ul>
          )}
          <p className="mt-1.5 text-[10px] text-muted-foreground">
            Names are sampled through a rate limit; the packet counters above stay exact.
          </p>
        </div>
      )}
    </div>
  );
}

export interface WorkerEgressReport {
  refused: number;
  allowed: number;
  refusals: { count: number; reason: string }[];
  allowedTargets: { count: number; target: string }[];
}

/**
 * The worker-side report: the flow policy's connection gate instead of the
 * sandbox's packet counters. Connections by destination, not packets by
 * rule — the gate works per dial, so that is the honest granularity.
 */
export function parseWorkerEgressReport(json: unknown): WorkerEgressReport | null {
  if (typeof json !== 'object' || json === null) return null;
  const record = json as Record<string, unknown>;
  if (record.egress_scope !== 'worker') return null;
  const refusalRecords = asRecords(record.egress_refusals);
  if (refusalRecords === null) return null;
  const allowedRecords = asRecords(record.egress_allowed) ?? [];
  return {
    refused: asNumber(record.egress_connections_refused),
    allowed: asNumber(record.egress_connections_allowed),
    refusals: refusalRecords.map((entry) => ({
      count: asNumber(entry.count),
      reason: asString(entry.reason),
    })),
    allowedTargets: allowedRecords.map((entry) => ({
      count: asNumber(entry.count),
      target: asString(entry.target),
    })),
  };
}

function WorkerSummaryChips({ report }: { report: WorkerEgressReport }) {
  return (
    <>
      <span className="rounded bg-purple-100 px-1.5 py-0.5 text-[10px] font-medium text-purple-700">
        flow policy · worker connections
      </span>
      <span className="whitespace-nowrap text-xs font-medium text-green-700">
        {report.allowed.toLocaleString()} allowed
      </span>
      <span
        className={`whitespace-nowrap text-xs font-medium ${
          report.refused > 0 ? 'text-destructive' : 'text-muted-foreground'
        }`}
      >
        {report.refused.toLocaleString()} refused
      </span>
    </>
  );
}

export function WorkerEgressReportView({
  report,
  header = true,
}: {
  report: WorkerEgressReport;
  header?: boolean;
}) {
  return (
    <div className="space-y-3">
      {header && (
        <div className="flex flex-wrap items-center gap-2">
          <WorkerSummaryChips report={report} />
        </div>
      )}

      {report.refusals.length > 0 && (
        <div>
          <h4 className="text-xs font-medium text-muted-foreground">Refused</h4>
          <ul className="mt-1.5 space-y-1">
            {report.refusals.map((entry, idx) => (
              <li
                key={idx}
                className="flex items-start gap-2 rounded border border-destructive/30 bg-destructive/5 px-2 py-1 text-xs"
              >
                <span className="shrink-0 font-mono text-[10px] text-muted-foreground">
                  ×{entry.count.toLocaleString()}
                </span>
                <span className="min-w-0 text-destructive">{entry.reason}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {report.allowedTargets.length > 0 && (
        <div>
          <h4 className="text-xs font-medium text-muted-foreground">Allowed</h4>
          <ul className="mt-1.5 flex flex-wrap gap-1.5">
            {report.allowedTargets.map((entry, idx) => (
              <li
                key={idx}
                className="inline-flex items-center gap-1 rounded border border-border bg-muted px-1.5 py-0.5"
              >
                <code className="font-mono text-[11px]">{entry.target}</code>
                <span className="text-[10px] text-muted-foreground">
                  ×{entry.count.toLocaleString()}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      <p className="text-[10px] text-muted-foreground">
        Connections vetted by the flow policy before dialing; container traffic is counted
        separately by its own packet report.
      </p>
    </div>
  );
}

/**
 * Compact expandable row for the Events tab. The prose line the event
 * carries stays in the data (copy and pasted tickets read exactly as
 * before); this only replaces how the row is drawn.
 */
export function EgressEventRow({
  attrs,
  message,
}: {
  attrs: Record<string, unknown>;
  message: string;
}) {
  const report = parseEgressReport(attrs);
  if (report) return <StepEgressEventRow report={report} message={message} />;
  const worker = parseWorkerEgressReport(attrs);
  if (worker) return <WorkerEgressEventRow report={worker} message={message} />;
  return <span className="event-message">{message}</span>;
}

function StepEgressEventRow({ report, message }: { report: EgressReport; message: string }) {
  const [expanded, setExpanded] = useState(false);
  const topDenied = report.denied?.[0];
  return (
    <div className="event-message min-w-0">
      <button
        type="button"
        aria-expanded={expanded}
        className="flex w-full flex-wrap items-center gap-1.5 text-left"
        onClick={() => setExpanded(!expanded)}
        title={message}
      >
        {expanded ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        )}
        <span className="font-medium">Egress report</span>
        <SummaryChips report={report} />
        {!expanded && topDenied && (
          <span className="text-xs text-muted-foreground">
            top denied:{' '}
            <code className="font-mono text-[11px]">{formatDeniedTarget(topDenied)}</code> ×
            {topDenied.packets.toLocaleString()}
          </span>
        )}
      </button>
      {expanded && (
        <div className="mt-2">
          <EgressReportView report={report} header={false} />
        </div>
      )}
    </div>
  );
}

function WorkerEgressEventRow({
  report,
  message,
}: {
  report: WorkerEgressReport;
  message: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const topRefusal = report.refusals[0];
  return (
    <div className="event-message min-w-0">
      <button
        type="button"
        aria-expanded={expanded}
        className="flex w-full flex-wrap items-center gap-1.5 text-left"
        onClick={() => setExpanded(!expanded)}
        title={message}
      >
        {expanded ? (
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        )}
        <span className="font-medium">Egress report</span>
        <WorkerSummaryChips report={report} />
        {!expanded && topRefusal && (
          <span className="min-w-0 truncate text-xs text-muted-foreground">
            {topRefusal.reason}
          </span>
        )}
      </button>
      {expanded && (
        <div className="mt-2">
          <WorkerEgressReportView report={report} header={false} />
        </div>
      )}
    </div>
  );
}

/**
 * Artifact body for kind=egress_report. Both shapes render — the container
 * step's rule table and the worker gate's connection lists; anything
 * unrecognised keeps the raw JSON view it had before.
 */
export function EgressArtifactContent({ json }: { json: unknown }) {
  const report = parseEgressReport(json);
  if (report) return <EgressReportView report={report} />;
  const worker = parseWorkerEgressReport(json);
  if (worker) return <WorkerEgressReportView report={worker} />;
  return <pre>{JSON.stringify(json, null, 2)}</pre>;
}
