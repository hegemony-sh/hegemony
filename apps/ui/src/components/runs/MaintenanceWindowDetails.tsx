// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MaintenanceWindowDetails - what the Runs list shows on hover for a run
 * waiting for its maintenance window: on the WAITING_WINDOW status badge
 * (flat and grouped lists) and on the "Waiting for maintenance window" note
 * of the grouped list's "Runs inside" cell.
 */
import type { RunMaintenanceWindow } from '@/api/contract';
import { formatWindowTime, viewerTimeZone, windowCountdown } from '@/lib/maintenanceWindow';

/** The window's start, end, the viewer's own times, a countdown and the node's message. */
export function MaintenanceWindowDetails({ window }: { window: RunMaintenanceWindow }) {
  const zone = window.timezone || 'UTC';
  const viewer = viewerTimeZone();
  const opensIn = windowCountdown(window.start);
  return (
    <div className="space-y-0.5 text-xs">
      <p>
        <span className="text-muted-foreground">Start:</span> {formatWindowTime(window.start, zone)}
      </p>
      <p>
        <span className="text-muted-foreground">End:</span> {formatWindowTime(window.end, zone)}
      </p>
      <p className="text-muted-foreground">{zone}</p>
      {viewer !== zone && (
        <p className="text-muted-foreground">
          Your time: {formatWindowTime(window.start)} to {formatWindowTime(window.end)}
        </p>
      )}
      {opensIn && <p className="font-medium">{opensIn}</p>}
      {window.message && <p className="text-muted-foreground">{window.message}</p>}
    </div>
  );
}
