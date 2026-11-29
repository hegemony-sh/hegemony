// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MarkdownNoteInput - the Markdown editor inside MarkdownNoteEditor, loaded
 * on first use so the flow pages do not carry it until a note is edited.
 *
 * Built on @uiw/react-md-editor (MIT): its toolbar, keyboard shortcuts and
 * Write/Preview switch. Three things are ours:
 *
 * - the preview renders through SafeMarkdown, the renderer the note itself
 *   uses, never the library's own (which keeps any link scheme live, such
 *   as javascript:, and loads images);
 * - the toolbar offers only what a note can show (no images, HTML comments
 *   or task lists), plus a cheat sheet of the Markdown that works;
 * - the colours follow the app theme (MarkdownNoteInput.css).
 */

import MDEditor, {
  commands,
  type ICommand,
  type RefMDEditor,
} from '@uiw/react-md-editor/nohighlight';
import { CircleHelp, Heading2 } from 'lucide-react';
import { useEffect, useRef, type ReactNode } from 'react';

import { SafeMarkdown } from '@/components/SafeMarkdown';

import './MarkdownNoteInput.css';

const CHEAT_SHEET: { syntax: string; result: ReactNode }[] = [
  { syntax: '## Heading', result: <span className="font-semibold">Heading</span> },
  { syntax: '**bold**', result: <strong>bold</strong> },
  { syntax: '_italic_', result: <em>italic</em> },
  { syntax: '~~struck~~', result: <s>struck</s> },
  { syntax: '`code`', result: <code className="rounded bg-muted px-1 font-mono">code</code> },
  { syntax: '[text](https://…)', result: <span className="text-primary underline">text</span> },
  { syntax: '- item', result: '• item' },
  { syntax: '1. item', result: '1. item' },
  { syntax: '> quote', result: <span className="border-l-2 border-border pl-2">quote</span> },
  { syntax: '| a | b |', result: 'table' },
];

const markdownHelp: ICommand = commands.group([], {
  name: 'help',
  groupName: 'help',
  icon: <CircleHelp className="h-3.5 w-3.5" />,
  buttonProps: { 'aria-label': 'Markdown help', title: 'Markdown help' },
  children: () => (
    <div className="w-64 p-3 text-xs text-popover-foreground">
      <p className="mb-2 font-medium">Markdown</p>
      <table className="w-full">
        <tbody>
          {CHEAT_SHEET.map(({ syntax, result }) => (
            <tr key={syntax}>
              <td className="py-0.5 pr-3 font-mono text-muted-foreground">{syntax}</td>
              <td className="py-0.5">{result}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="mt-2 text-muted-foreground">
        Leave an empty line between paragraphs. Only links that start with https:// work; images and
        HTML are not shown.
      </p>
    </div>
  ),
});

const TOOLBAR: ICommand[] = [
  // The library labels this button with the words "Heading 2"; an icon fits
  // the narrow side panels.
  {
    ...commands.title2,
    icon: <Heading2 className="h-3.5 w-3.5" />,
    buttonProps: { 'aria-label': 'Heading (ctrl + 2)', title: 'Heading (ctrl + 2)' },
  },
  commands.bold,
  commands.italic,
  commands.strikethrough,
  commands.divider,
  commands.link,
  commands.quote,
  commands.code,
  commands.codeBlock,
  commands.table,
  commands.divider,
  commands.unorderedListCommand,
  commands.orderedListCommand,
  commands.divider,
  markdownHelp,
];

// Text labels rather than the library's icons, which do not say "write" or
// "preview" to anyone who has not seen them before.
const MODES: ICommand[] = [
  {
    ...commands.codeEdit,
    icon: <span className="px-1 text-xs font-medium">Write</span>,
    buttonProps: { 'aria-label': 'Write', title: 'Write (Ctrl+7)' },
  },
  {
    ...commands.codePreview,
    icon: <span className="px-1 text-xs font-medium">Preview</span>,
    buttonProps: { 'aria-label': 'Preview', title: 'Preview (Ctrl+9)' },
  },
];

function renderPreview(source: string) {
  return source.trim() ? (
    <SafeMarkdown markdown={source} className="space-y-1 text-[13px]" />
  ) : (
    <p className="text-xs italic text-muted-foreground">Nothing to preview</p>
  );
}

export interface MarkdownNoteInputProps {
  id: string;
  value: string;
  onChange: (value: string) => void;
  maxLength: number;
  placeholder?: string;
  height: number;
}

export default function MarkdownNoteInput({
  id,
  value,
  onChange,
  maxLength,
  placeholder,
  height,
}: MarkdownNoteInputProps) {
  const editorRef = useRef<RefMDEditor>(null);

  // The library closes the cheat sheet only on a click inside the editor;
  // close it on a click anywhere else, or on Escape, too.
  useEffect(() => {
    const close = (event: PointerEvent | KeyboardEvent) => {
      const editor = editorRef.current;
      if (!editor?.dispatch || !Object.values(editor.barPopup ?? {}).some(Boolean)) return;
      if (event instanceof KeyboardEvent) {
        if (event.key !== 'Escape') return;
      } else if (editor.container?.contains(event.target as Node)) {
        return;
      }
      editor.dispatch({ barPopup: {} });
    };
    document.addEventListener('pointerdown', close);
    document.addEventListener('keydown', close);
    return () => {
      document.removeEventListener('pointerdown', close);
      document.removeEventListener('keydown', close);
    };
  }, []);

  return (
    <MDEditor
      ref={editorRef}
      className="note-md-editor"
      value={value}
      // A toolbar insert can run past the limit the textarea enforces on
      // typing; such a change is dropped, and the editor shows `value` again.
      onChange={(next = '') => {
        if (next.length <= maxLength) onChange(next);
      }}
      commands={TOOLBAR}
      extraCommands={MODES}
      preview="edit"
      height={height}
      minHeight={120}
      components={{ preview: renderPreview }}
      textareaProps={{ id, placeholder, maxLength }}
    />
  );
}
