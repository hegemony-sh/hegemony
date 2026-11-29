// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The graph editor's pane element, for overlays that centre on it.
 *
 * Dialogs opened from the side panel (the step handler browser) centre on
 * the whole editor - canvas plus panel - instead of the browser window, so
 * they sit over the work they change. Outside the editor the context is
 * empty and those dialogs centre on the window as usual.
 */

import { createContext, useContext, type MutableRefObject } from 'react';

export const EditorPaneContext = createContext<MutableRefObject<HTMLElement | null> | null>(null);

/** The editor pane's ref, or null outside the graph editor. */
export function useEditorPaneRef(): MutableRefObject<HTMLElement | null> | null {
  return useContext(EditorPaneContext);
}
