// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SafeMarkdown - renders Markdown that is not first-party guidance: plugin
 * documentation pages and the notes authors place on flow and form canvases.
 *
 * The renderer holds on its own, whatever any server-side sanitizer did, so
 * relaxing one layer never silently relaxes both:
 *
 * - images render as their alt text, never as a request;
 * - raw HTML is never parsed (react-markdown default, no rehype-raw);
 * - links are inert except two explicitly allowed forms - `#fragment`
 *   scrolls within the page, and absolute `https://` opens in a new tab.
 */

import * as React from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

import { slugify } from '@/components/help/HelpMarkdown';
import { cn } from '@/lib/utils';

const linkClass = 'text-primary underline underline-offset-2';

interface SafeMarkdownProps {
  markdown: string;
  /** Give headings slug ids so `#fragment` links can reach them. Leave off
   * where several documents share a page (canvas notes), so ids never clash. */
  headingIds?: boolean;
  /** Extra classes for the wrapper (text size, spacing). */
  className?: string;
}

export function SafeMarkdown({ markdown, headingIds = false, className }: SafeMarkdownProps) {
  const heading = React.useCallback(
    (Tag: 'h3' | 'h4' | 'h5', headingClass: string) =>
      ({ children }: { children?: React.ReactNode }) => (
        <Tag id={headingIds ? slugify(textOf(children)) : undefined} className={headingClass}>
          {children}
        </Tag>
      ),
    [headingIds],
  );

  const renderLink = React.useCallback(
    ({ href, children }: { href?: string; children?: React.ReactNode }) => {
      if (href?.startsWith('#')) {
        return (
          <a
            href={href}
            className={linkClass}
            onClick={(event) => {
              event.preventDefault();
              document.getElementById(href.slice(1))?.scrollIntoView({ block: 'start' });
            }}
          >
            {children}
          </a>
        );
      }
      if (href?.startsWith('https://')) {
        return (
          <a href={href} target="_blank" rel="noreferrer noopener" className={linkClass}>
            {children}
          </a>
        );
      }
      // Anything else is inert: only https links and in-page anchors are live.
      return <span title={href}>{children}</span>;
    },
    [],
  );

  return (
    <div className={cn('space-y-2 text-sm leading-relaxed text-foreground', className)}>
      <ReactMarkdown
        // Never render (or echo as text) raw HTML.
        skipHtml
        remarkPlugins={[remarkGfm]}
        components={{
          a: renderLink,
          img: ({ alt }) => (alt ? <em>{alt}</em> : null),
          h1: heading('h3', 'border-b border-border pb-1 text-base font-semibold'),
          h2: heading('h4', 'pt-2 text-sm font-semibold'),
          h3: heading('h5', 'pt-1 text-sm font-medium'),
          p: ({ children }) => <p>{children}</p>,
          ul: ({ children }) => <ul className="list-disc space-y-1 pl-5">{children}</ul>,
          ol: ({ children }) => <ol className="list-decimal space-y-1 pl-5">{children}</ol>,
          blockquote: ({ children }) => (
            <blockquote className="border-l-2 border-border pl-3 text-muted-foreground">
              {children}
            </blockquote>
          ),
          code: ({ className: codeClass, children }) =>
            codeClass ? (
              <code className={codeClass}>{children}</code>
            ) : (
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-xs">{children}</code>
            ),
          pre: ({ children }) => (
            <pre className="overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs">
              {children}
            </pre>
          ),
          table: ({ children }) => (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-xs">{children}</table>
            </div>
          ),
          th: ({ children }) => (
            <th className="border-b border-border px-2 py-1 text-left font-semibold">{children}</th>
          ),
          td: ({ children }) => (
            <td className="border-b border-border/50 px-2 py-1 align-top">{children}</td>
          ),
          hr: () => <hr className="border-border" />,
        }}
      >
        {markdown}
      </ReactMarkdown>
    </div>
  );
}

function textOf(children: React.ReactNode): string {
  return React.Children.toArray(children)
    .map((child) => {
      if (typeof child === 'string' || typeof child === 'number') return String(child);
      if (React.isValidElement<{ children?: React.ReactNode }>(child)) {
        return textOf(child.props.children);
      }
      return '';
    })
    .join('');
}
