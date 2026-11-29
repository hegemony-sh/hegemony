// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PluginDocMarkdown - renders a plugin-shipped documentation page.
 *
 * Plugin markdown is third-party content (Pillar 8): the server already
 * sanitized it (HTML comments, raw HTML, and images dropped; mermaid replaced
 * by a placeholder), and `SafeMarkdown` independently blocks the same things,
 * so relaxing one layer never silently relaxes both.
 *
 * Content renders inside a visibly distinct attributed frame (see
 * `PluginDocFrame`) so plugin prose is never mistaken for first-party
 * guidance.
 */

import * as React from 'react';

import { SafeMarkdown } from '@/components/SafeMarkdown';

interface PluginDocMarkdownProps {
  markdown: string;
}

export function PluginDocMarkdown({ markdown }: PluginDocMarkdownProps) {
  return <SafeMarkdown markdown={markdown} headingIds />;
}

interface PluginDocFrameProps {
  /** Wheel name for attribution, e.g. "hegemony-steps-netcli 0.4.1". */
  attribution: string;
  children: React.ReactNode;
}

/** The visibly distinct, attributed frame every plugin page renders inside. */
export function PluginDocFrame({ attribution, children }: PluginDocFrameProps) {
  return (
    <div className="rounded-md border border-dashed border-border bg-muted/30">
      <p className="border-b border-dashed border-border px-3 py-1.5 text-xs text-muted-foreground">
        Plugin documentation — shipped by <span className="font-medium">{attribution}</span>, not
        platform guidance.
      </p>
      <div className="p-3">{children}</div>
    </div>
  );
}
