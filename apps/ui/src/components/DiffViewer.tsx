// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react';
import ReactDiffViewerImport, { DiffMethod } from 'react-diff-viewer-continued';
import { cn } from '@/lib/utils';
import { Checkbox } from '@/components/ui/checkbox';

// `react-diff-viewer-continued` ships as CommonJS (`exports.default = DiffViewer`).
// Depending on the bundler's CJS/ESM interop, the default import can resolve to
// the module namespace object ({ default: Component, ... }) instead of the
// component itself — which makes React throw "Element type is invalid ... got:
// object". Unwrap the nested `.default` when present so it works regardless of
// the interop behaviour.
const ReactDiffViewer = ((
  ReactDiffViewerImport as unknown as { default?: typeof ReactDiffViewerImport }
).default ?? ReactDiffViewerImport) as typeof ReactDiffViewerImport;

interface DiffViewerProps {
  beforeText: string;
  afterText: string;
  beforeTitle?: string;
  afterTitle?: string;
  artifactName?: string;
}

export function DiffViewer({
  beforeText,
  afterText,
  beforeTitle = 'Before',
  afterTitle = 'After',
  artifactName,
}: DiffViewerProps) {
  const [splitView, setSplitView] = useState(true);
  const [showDiffOnly, setShowDiffOnly] = useState(true);

  // Custom styles for dark theme - using CSS variables where possible
  const customStyles = {
    variables: {
      dark: {
        diffViewerBackground: 'hsl(var(--card))',
        diffViewerColor: 'hsl(var(--foreground))',
        addedBackground: 'hsl(142 76% 15%)',
        addedColor: 'hsl(142 76% 70%)',
        removedBackground: 'hsl(0 72% 15%)',
        removedColor: 'hsl(0 72% 70%)',
        wordAddedBackground: 'hsl(142 76% 20%)',
        wordRemovedBackground: 'hsl(0 72% 20%)',
        addedGutterBackground: 'hsl(142 76% 15%)',
        removedGutterBackground: 'hsl(0 72% 15%)',
        gutterBackground: 'hsl(var(--muted))',
        gutterBackgroundDark: 'hsl(var(--background))',
        highlightBackground: 'hsl(var(--accent))',
        highlightGutterBackground: 'hsl(var(--accent))',
        codeFoldGutterBackground: 'hsl(var(--muted))',
        codeFoldBackground: 'hsl(var(--muted))',
        emptyLineBackground: 'hsl(var(--card))',
        gutterColor: 'hsl(var(--muted-foreground))',
        addedGutterColor: 'hsl(142 76% 70%)',
        removedGutterColor: 'hsl(0 72% 70%)',
        codeFoldContentColor: 'hsl(var(--muted-foreground))',
        diffViewerTitleBackground: 'hsl(var(--muted))',
        diffViewerTitleColor: 'hsl(var(--foreground))',
        diffViewerTitleBorderColor: 'hsl(var(--border))',
      },
    },
    line: {
      padding: '2px 10px',
    },
    gutter: {
      padding: '0 10px',
      minWidth: '40px',
    },
    contentText: {
      fontSize: '12px',
    },
    titleBlock: {
      padding: '8px 12px',
      fontWeight: 600,
      borderBottom: '1px solid hsl(var(--border))',
    },
    codeFold: {
      fontSize: '11px',
      fontStyle: 'italic',
    },
  };

  return (
    <div className="h-full flex flex-col rounded-lg border border-border bg-card overflow-hidden">
      <div className="flex justify-between items-center px-3 py-2 bg-muted border-b border-border shrink-0">
        {artifactName && (
          <span className="font-mono text-sm font-medium text-accent-foreground">
            {artifactName}
          </span>
        )}
        <div className="flex gap-4">
          <label className="flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer select-none hover:text-foreground">
            <Checkbox
              checked={splitView}
              onCheckedChange={(checked) => setSplitView(checked === true)}
            />
            Split view
          </label>
          <label className="flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer select-none hover:text-foreground">
            <Checkbox
              checked={showDiffOnly}
              onCheckedChange={(checked) => setShowDiffOnly(checked === true)}
            />
            Show changes only
          </label>
        </div>
      </div>
      <div
        className={cn(
          'flex-1 overflow-auto font-mono min-h-0',
          '[&_pre]:m-0 [&_pre]:whitespace-pre-wrap',
          '[&_table]:w-full [&_table]:border-collapse',
          '[&_td]:align-top',
          // Line numbers must never wrap: the generic `pre` rule above would
          // otherwise split "151" into "15" / "1" when the gutter is narrow.
          // The library labels gutter cells with a `-gutter` class suffix, which
          // covers both sides in split view and both columns in unified view.
          "[&_td[class*='-gutter']_pre]:whitespace-nowrap",
        )}
      >
        <ReactDiffViewer
          oldValue={beforeText}
          newValue={afterText}
          splitView={splitView}
          showDiffOnly={showDiffOnly}
          useDarkTheme={true}
          styles={customStyles}
          leftTitle={beforeTitle}
          rightTitle={afterTitle}
          compareMethod={DiffMethod.WORDS}
          extraLinesSurroundingDiff={3}
        />
      </div>
    </div>
  );
}
