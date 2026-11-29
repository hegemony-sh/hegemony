// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HelpTopicIndex - the Help drawer's "All topics" navigation.
 *
 * Lists every bundled documentation page, grouped by its section of the
 * docs tree, so the whole in-app help corpus is browsable from any screen -
 * the route-mapped topics only surface what is relevant to the current
 * page. Selecting a page opens it in place (as a visiting topic); the live
 * Installed Handlers catalog is offered alongside the reference section.
 */

import { BookOpen } from 'lucide-react';

import { HELP_TITLES } from '@/generated/help-manifest';

/** Section order and labels, keyed by the docs/ subdirectory. The bundle
 * carries user-facing sections only - developer documentation (architecture,
 * development) is web-only by design. */
const SECTIONS: readonly (readonly [string, string])[] = [
  ['', 'Overview'],
  ['guides', 'Guides'],
  ['features', 'Features'],
  ['reference', 'Reference'],
  ['operations', 'Operations'],
  ['deployment', 'Deployment'],
];

function sectionOf(path: string): string {
  const rest = path.replace(/^docs\//, '');
  return rest.includes('/') ? rest.split('/', 1)[0] : '';
}

interface HelpTopicIndexProps {
  /** Open a bundled page (repo path) in the drawer. */
  onOpenPage: (docPath: string) => void;
  /** Open the live Installed Handlers catalog. */
  onOpenHandlers: () => void;
}

export function HelpTopicIndex({ onOpenPage, onOpenHandlers }: HelpTopicIndexProps) {
  const paths = Object.keys(HELP_TITLES);
  const known = new Set(SECTIONS.map(([dir]) => dir));
  const sections: (readonly [string, string])[] = [
    ...SECTIONS,
    ...[...new Set(paths.map(sectionOf))]
      .filter((dir) => !known.has(dir))
      .map((dir) => [dir, dir] as const),
  ];

  return (
    <div className="space-y-3 text-sm">
      <p className="text-muted-foreground">
        Everything the in-app help covers. Pages relevant to the current screen also appear as
        topics at the top of this panel.
      </p>
      {sections.map(([dir, label]) => {
        const pages = paths.filter((path) => sectionOf(path) === dir);
        if (pages.length === 0) return null;
        return (
          <div key={label} className="space-y-1">
            <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              {label}
            </p>
            <ul className="space-y-0.5">
              {pages.map((path) => (
                <li key={path}>
                  <button
                    type="button"
                    onClick={() => onOpenPage(path)}
                    className="w-full rounded px-2 py-1 text-left text-primary underline-offset-2 hover:bg-muted/50 hover:underline"
                  >
                    {HELP_TITLES[path]}
                  </button>
                </li>
              ))}
              {dir === 'reference' && (
                <li>
                  <button
                    type="button"
                    onClick={onOpenHandlers}
                    className="flex w-full items-center gap-1.5 rounded px-2 py-1 text-left text-primary underline-offset-2 hover:bg-muted/50 hover:underline"
                  >
                    <BookOpen className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                    Installed Handlers (live catalog)
                  </button>
                </li>
              )}
            </ul>
          </div>
        );
      })}
    </div>
  );
}
