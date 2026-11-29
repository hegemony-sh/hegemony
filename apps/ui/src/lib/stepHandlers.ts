// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** Return whether a step handler belongs to the background-monitor namespace. */
export function isMonitorHandler(handler: string | null | undefined): boolean {
  return handler?.startsWith('monitor.') ?? false;
}
