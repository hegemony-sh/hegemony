// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HelpMarkdown - renders a bundled documentation page inside the Help drawer.
 *
 * Uses react-markdown with `skipHtml`, so raw HTML never renders - without
 * it, react-markdown shows HTML as literal text, and every generated page
 * opens with an HTML-comment banner (SPDX + GENERATED notice) that must
 * disappear here. Compact, token-based styling suited to a side panel.
 * Link handling:
 * - `#fragment` links scroll to the matching heading inside the drawer
 *   (headings get GitHub-style slug ids).
 * - Relative `.md` links whose target is also bundled switch the drawer
 *   topic in place (shared Button primitive, link variant).
 * - Other targets link to the documentation site root when a docs base URL
 *   is configured; deep page URLs are not fabricated because the site's URL
 *   scheme is owned by the site (Pillar 4). Without a base URL they render
 *   as plain text.
 *
 * UX notes:
 * - Headings are stepped down one visual size vs. full docs pages.
 * - Wide content (tables, code blocks) scrolls horizontally inside the panel.
 * - Mermaid fences render as diagrams (MermaidDiagram, lazily loaded);
 *   images are handled at generation time (alt text or dropped), and the
 *   generated banner comment is what `skipHtml` swallows here.
 * - With `handlerDocs` set (the step-handler reference page), handler ids in
 *   inline code that the live catalog ships documentation for render as
 *   links opening the per-handler page in the Installed Handlers topic.
 */

import * as React from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

import { MermaidDiagram } from '@/components/help/MermaidDiagram';
import { Button } from '@/components/ui/button';
import { HELP_TITLES } from '@/generated/help-manifest';

/** Resolve a relative markdown link against the directory of `fromPath`. */
export function resolveDocLink(fromPath: string, href: string): string {
  const baseDir = fromPath.split('/').slice(0, -1);
  const segments = [...baseDir];
  for (const part of href.split('/')) {
    if (part === '' || part === '.') continue;
    if (part === '..') {
      segments.pop();
    } else {
      segments.push(part);
    }
  }
  return segments.join('/');
}

/** GitHub-style heading slug (lowercase, spaces to dashes, punctuation out). */
export function slugify(text: string): string {
  return text
    .toLowerCase()
    .trim()
    .replace(/[^\w\s-]/g, '')
    .replace(/\s+/g, '-');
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

const linkClass = 'text-primary underline underline-offset-2';

interface HelpMarkdownProps {
  docPath: string;
  markdown: string;
  /** Documentation site base URL; empty/absent hides external links. */
  docsBaseUrl: string;
  onNavigate: (docPath: string) => void;
  /** Ids with live documentation pages; inline-code mentions become links. */
  handlerDocs?: { available: ReadonlySet<string>; open: (handlerId: string) => void };
}

export function HelpMarkdown({
  docPath,
  markdown,
  docsBaseUrl,
  onNavigate,
  handlerDocs,
}: HelpMarkdownProps) {
  const heading = React.useCallback(
    (Tag: 'h2' | 'h3' | 'h4' | 'h5', className: string) =>
      ({ children }: { children?: React.ReactNode }) => (
        <Tag id={slugify(textOf(children))} className={className}>
          {children}
        </Tag>
      ),
    [],
  );

  const renderLink = React.useCallback(
    ({ href, children }: { href?: string; children?: React.ReactNode }) => {
      if (!href) {
        return <span>{children}</span>;
      }
      if (href.startsWith('#')) {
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
      if (/^[a-z]+:/i.test(href)) {
        return (
          <a href={href} target="_blank" rel="noreferrer" className={linkClass}>
            {children}
          </a>
        );
      }
      const resolved = resolveDocLink(docPath, href.split('#', 1)[0]);
      if (HELP_TITLES[resolved] !== undefined) {
        return (
          <Button
            variant="link"
            className={`h-auto p-0 text-sm font-normal align-baseline ${linkClass}`}
            onClick={() => onNavigate(resolved)}
          >
            {children}
          </Button>
        );
      }
      if (docsBaseUrl) {
        // Not bundled (developer-audience sections are web-only): deep-link
        // the page on the documentation site, whose URL scheme mirrors the
        // docs tree (fragments carry over - same slug algorithm).
        const fragment = href.includes('#') ? `#${href.split('#')[1]}` : '';
        const sitePath = resolved.startsWith('docs/')
          ? `${docsBaseUrl}/docs/platform/${resolved.slice(5).replace(/\.md$/, '')}${fragment}`
          : docsBaseUrl;
        return (
          <a
            href={sitePath}
            target="_blank"
            rel="noreferrer"
            title="Opens on the documentation site"
            className={linkClass}
          >
            {children}
          </a>
        );
      }
      return <span title={`Covered by ${resolved} in the full documentation`}>{children}</span>;
    },
    [docPath, docsBaseUrl, onNavigate],
  );

  return (
    <div className="space-y-3 text-sm leading-relaxed text-foreground">
      <ReactMarkdown
        skipHtml
        remarkPlugins={[remarkGfm]}
        components={{
          a: renderLink,
          h1: heading('h2', 'border-b border-border pb-1 text-lg font-semibold'),
          h2: heading('h3', 'pt-2 text-base font-semibold'),
          h3: heading('h4', 'pt-1 text-sm font-semibold'),
          h4: heading('h5', 'text-sm font-medium'),
          p: ({ children }) => <p>{children}</p>,
          ul: ({ children }) => <ul className="list-disc space-y-1 pl-5">{children}</ul>,
          ol: ({ children }) => <ol className="list-decimal space-y-1 pl-5">{children}</ol>,
          blockquote: ({ children }) => (
            <blockquote className="border-l-2 border-border pl-3 text-muted-foreground">
              {children}
            </blockquote>
          ),
          code: ({ className, children }) => {
            if (className) {
              return <code className={className}>{children}</code>;
            }
            const text = textOf(children);
            if (handlerDocs?.available.has(text)) {
              return (
                <button
                  type="button"
                  onClick={() => handlerDocs.open(text)}
                  title="Open this handler's documentation page"
                  className="rounded bg-muted px-1 py-0.5 font-mono text-xs text-primary underline underline-offset-2"
                >
                  {children}
                </button>
              );
            }
            return (
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-xs">{children}</code>
            );
          },
          pre: ({ children }) => {
            const [first] = React.Children.toArray(children);
            if (
              React.isValidElement<{ className?: string; children?: React.ReactNode }>(first) &&
              /\blanguage-mermaid\b/.test(first.props.className ?? '')
            ) {
              return <MermaidDiagram source={textOf(first.props.children)} />;
            }
            return (
              <pre className="overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs">
                {children}
              </pre>
            );
          },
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
