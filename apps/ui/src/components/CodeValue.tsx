// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * CodeValue - a code-formatted value whose digests a table shows short.
 *
 * Digests (`sha256:…`, and the registry's `sha256_…` key tags) are some 70
 * characters of hex. In a table column they push the other columns aside and
 * wrap over several lines, while a reader compares only their first dozen
 * characters. So a compact value shows each such token as its start and end,
 * the whole token on hover, and a button that copies it whole. Everything else
 * in the value, paths included, stays as it is, and a detail page shows the
 * value whole.
 */

import { Check, Copy } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useCopyToClipboard } from '@/lib/useCopyToClipboard';

/** A run of hex this long makes a token a digest worth shortening. */
const LONG_HEX = /[0-9a-f]{24,}/i;
/** Hex characters kept at the start of the run, as short image ids do. */
const HEAD_HEX = 12;
/** Characters kept at the end of the token. */
const TAIL = 4;
/** Where a value splits into tokens: commas and whitespace, kept in the output. */
const SEPARATOR = /(,\s*|\s+)/;

/** The token shortened (`sha256:0123456789ab…cdef`), or null when it has no long hex run. */
export function shortenDigest(token: string): string | null {
  const run = LONG_HEX.exec(token);
  if (!run) {
    return null;
  }
  return `${token.slice(0, run.index + HEAD_HEX)}…${token.slice(-TAIL)}`;
}

interface CodeValueProps {
  text: string;
  /** Shorten digests, for a table cell; otherwise the value is shown whole. */
  compact?: boolean;
}

export function CodeValue({ text, compact = false }: CodeValueProps) {
  const parts = compact ? text.split(SEPARATOR) : [text];
  return (
    <code className="break-all font-mono text-xs">
      {parts.map((part, index) => {
        const short = compact ? shortenDigest(part) : null;
        return short ? <ShortDigest key={`${index}:${part}`} full={part} short={short} /> : part;
      })}
    </code>
  );
}

function ShortDigest({ full, short }: { full: string; short: string }) {
  const { state, copy } = useCopyToClipboard();
  return (
    <span className="inline-flex items-center gap-0.5 whitespace-nowrap">
      <span title={full}>{short}</span>
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        className="size-5 text-muted-foreground hover:text-foreground"
        aria-label={`Copy ${full}`}
        title={state === 'copied' ? 'Copied' : state === 'error' ? 'Copy failed' : 'Copy'}
        // The row behind may open a page on click.
        onClick={(event) => {
          event.stopPropagation();
          void copy(full);
        }}
      >
        {state === 'copied' ? <Check /> : <Copy />}
      </Button>
    </span>
  );
}
