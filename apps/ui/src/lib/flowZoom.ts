// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Lowest zoom level allowed on flow canvases (React Flow defaults to 0.5).
 * Kept low so large flows can always be zoomed out — and fit-to-view — to
 * show the whole graph in the window.
 */
export const FLOW_MIN_ZOOM = 0.05;
