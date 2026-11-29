// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MermaidDiagram - renders a mermaid fence from a bundled help page.
 *
 * The mermaid library is imported lazily on first render, so its chunk only
 * loads when a drawer page actually contains a diagram; nothing is fetched
 * from the network (the library ships in the build), keeping the drawer
 * air-gap-safe. Diagram source comes exclusively from this repository's own
 * documentation pages - plugin-shipped pages cannot contain mermaid (their
 * page contract rejects it and the server sanitizer replaces it), so
 * untrusted text never reaches this renderer.
 *
 * A diagram that fails to parse falls back to its fenced source with a
 * note, so a docs mistake degrades to what the page looked like before
 * diagrams rendered at all.
 */

import * as React from 'react';

async function renderMermaid(id: string, source: string): Promise<string> {
  const mermaid = (await import('mermaid')).default;
  mermaid.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    theme: document.documentElement.classList.contains('dark') ? 'dark' : 'neutral',
    fontFamily: 'inherit',
  });
  const { svg } = await mermaid.render(id, source);
  return svg;
}

interface MermaidDiagramProps {
  source: string;
}

export function MermaidDiagram({ source }: MermaidDiagramProps) {
  const elementId = `help-mermaid-${React.useId().replace(/:/g, '')}`;
  const [state, setState] = React.useState<{ svg: string | null; failed: boolean }>({
    svg: null,
    failed: false,
  });

  React.useEffect(() => {
    let active = true;
    renderMermaid(elementId, source)
      .then((svg) => {
        if (active) setState({ svg, failed: false });
      })
      .catch(() => {
        if (active) setState({ svg: null, failed: true });
      });
    return () => {
      active = false;
    };
  }, [elementId, source]);

  if (state.failed) {
    return (
      <div className="space-y-1">
        <p className="text-xs text-muted-foreground">This diagram failed to render:</p>
        <pre className="overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs">{source}</pre>
      </div>
    );
  }
  if (state.svg === null) {
    return <p className="text-xs text-muted-foreground">Rendering diagram…</p>;
  }
  return (
    <div
      className="overflow-x-auto rounded-md border border-border bg-card p-2 [&_svg]:mx-auto [&_svg]:h-auto [&_svg]:max-w-full"
      // Mermaid's own output over first-party source (see the module doc).
      dangerouslySetInnerHTML={{ __html: state.svg }}
    />
  );
}
