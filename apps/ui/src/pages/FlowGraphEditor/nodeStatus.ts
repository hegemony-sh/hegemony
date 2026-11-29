// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Node Status types and styling utilities
 *
 * Shared between FlowGraphEditor (design mode) and RunGraphTab (execution view).
 * In design mode, nodes have no status (neutral styling).
 * In run mode, nodes display execution status with color overlays.
 */

// Execution status for nodes in run visualization
export type NodeExecutionStatus =
  | 'pending' // Not yet started (grey/muted)
  | 'running' // Currently executing (blue, animated)
  | 'success' // Completed successfully (green)
  | 'failed' // Failed (red)
  | 'skipped' // Skipped/not reached (grey, faded)
  | 'cancelled' // Cancelled mid-execution (muted red)
  | 'waiting'; // Waiting for input/approval (amber)

// Status info for nodes (used in run visualization)
export interface NodeStatus {
  status: NodeExecutionStatus;
  // For join nodes
  arrived?: number;
  expected?: number;
  // For terminal nodes
  finalStatus?: string;
  // Monitor info
  monitor?: MonitorInfo;
  // Multi-fire tracking (trigger_limit > 1 or 0)
  executionCount?: number;
  executionStatuses?: NodeExecutionStatus[];
  // For loop nodes: iterations completed so far
  loopIteration?: number;
  // For loops running iterations concurrently: how many are running right now
  loopInFlight?: number;
  // For set_vars nodes: the values the latest firing assigned (name -> value),
  // from the step run's result_json.output.changed
  varValues?: Record<string, unknown>;
  // ISO timestamp the current wait ends at, driving the run view's live
  // countdown: a loop's inter-iteration delay, or a general.sleep step's timer.
  waitingUntil?: string;
  // Length of that wait in seconds — the countdown's clock-skew fallback and
  // the sleep step's progress-bar total.
  waitingDelaySec?: number;
  // Live image-pull progress while a running container.run step pulls its
  // image (from pull_progress run events; pct null = totals unknown yet)
  pullProgress?: {
    pct: number | null;
    bytesCurrent?: number;
    bytesTotal?: number;
    layersComplete?: number;
    layersTotal?: number;
    phase?: string;
    image?: string;
  };
}

export interface MonitorInfo {
  status: string;
  duration?: number; // seconds
  startedAt?: string;
  stoppedAt?: string;
}

// Status-based styling configuration
export interface StatusStyle {
  border: string;
  bg: string;
  text: string;
  ring?: string;
}

// Status color palette - maps status to Tailwind classes using semantic tokens.
// The two literal tints (green, amber) carry a dark variant: a run's node is
// the ground its tag chips sit on, and the chips switch to light ink in the
// dark theme, so a node that stayed a light card there would swallow them.
export const statusStyles: Record<NodeExecutionStatus, StatusStyle> = {
  pending: {
    border: 'border-muted',
    bg: 'bg-muted/50',
    text: 'text-muted-foreground',
    ring: 'ring-muted',
  },
  running: {
    border: 'border-primary',
    bg: 'bg-primary/10',
    text: 'text-primary',
    ring: 'ring-primary/30',
  },
  success: {
    border: 'border-green-500',
    bg: 'bg-green-50 dark:bg-green-950/40',
    text: 'text-green-700 dark:text-green-300',
    ring: 'ring-green-200 dark:ring-green-900',
  },
  failed: {
    border: 'border-destructive',
    bg: 'bg-destructive/10',
    text: 'text-destructive',
    ring: 'ring-destructive/30',
  },
  skipped: {
    border: 'border-muted',
    bg: 'bg-muted/30',
    text: 'text-muted-foreground/70',
    ring: 'ring-muted/50',
  },
  cancelled: {
    border: 'border-destructive/50',
    bg: 'bg-destructive/5',
    text: 'text-destructive/70',
    ring: 'ring-destructive/20',
  },
  waiting: {
    border: 'border-amber-400',
    bg: 'bg-amber-50 dark:bg-amber-950/40',
    text: 'text-amber-700 dark:text-amber-300',
    ring: 'ring-amber-200 dark:ring-amber-900',
  },
};

// Outcome handles rendered in a flex column on the node's edge sit there by
// relative positioning, which overrides React Flow's absolute default. These
// placement classes go in PortHandle's placementClassName, so a moved port
// drops them; the size classes stay with the handle wherever it is.
export const OUTCOME_HANDLE_PLACEMENT = '!relative !top-0 !-translate-y-0';
// Used by nodes with multiple stacked source handles on the right edge.
export const STACKED_HANDLE_PLACEMENT = `${OUTCOME_HANDLE_PLACEMENT} !translate-x-1/2`;
export const STACKED_HANDLE_BASE = '!w-3.5 !h-3.5';

// Get status style or null for design mode (no status)
export function getStatusStyle(status?: NodeStatus): StatusStyle | null {
  if (!status) return null;
  return statusStyles[status.status];
}

// Check if node should show running animation
export function isRunningStatus(status?: NodeStatus): boolean {
  return status?.status === 'running';
}

// Format monitor duration for display
export function formatMonitorDuration(monitor?: MonitorInfo): string | null {
  if (!monitor?.duration) return null;
  const mins = Math.floor(monitor.duration / 60);
  const secs = monitor.duration % 60;
  return mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
}
