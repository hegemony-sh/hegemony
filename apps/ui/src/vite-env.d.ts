// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly HEGEMONY_UI_QUERY_DEVTOOLS_ENABLED?: string;
  /** "true" offers the light theme; it is off until its redesign (dark only). */
  readonly HEGEMONY_UI_LIGHT_THEME_ENABLED?: string;
}

/** Release of this UI bundle, from package.json (vite.config.ts `define`). */
declare const __HEGEMONY_UI_VERSION__: string;
/** Commit this UI bundle was built from, or "unknown" (vite.config.ts `define`). */
declare const __HEGEMONY_UI_COMMIT__: string;

// CSS module declarations
declare module '*.css' {
  const content: { [className: string]: string };
  export default content;
}
