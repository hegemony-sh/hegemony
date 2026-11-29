// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * CodeMirror 6 editor wrapper.
 *
 * Renders a CodeMirror editor with language detection, line numbers,
 * search, and one-dark theme in dark mode.
 */
import { useRef, useEffect, forwardRef, useImperativeHandle } from 'react';
import {
  EditorView,
  type ViewUpdate,
  scrollPastEnd,
  keymap,
  lineNumbers,
  highlightActiveLine,
} from '@codemirror/view';
import { EditorState, Compartment, type Extension } from '@codemirror/state';
import { defaultKeymap, history, historyKeymap, indentWithTab } from '@codemirror/commands';
import { searchKeymap, highlightSelectionMatches } from '@codemirror/search';
import {
  indentOnInput,
  bracketMatching,
  foldGutter,
  foldKeymap,
  StreamLanguage,
} from '@codemirror/language';
import { oneDark } from '@codemirror/theme-one-dark';

// Language imports
import { json } from '@codemirror/lang-json';
import { yaml } from '@codemirror/lang-yaml';
import { python } from '@codemirror/lang-python';
import { javascript } from '@codemirror/lang-javascript';
import { shell } from '@codemirror/legacy-modes/mode/shell';

interface CodeMirrorEditorProps {
  value: string;
  onChange: (value: string) => void;
  onSave?: () => void;
  filename?: string;
  readOnly?: boolean;
  autoHeight?: boolean;
  showLineNumbers?: boolean;
  /**
   * Extra extensions, swapped in place whenever the value changes identity.
   * Memoize it: a new value on every render reconfigures the editor each time.
   */
  extensions?: Extension;
}

export interface CodeMirrorEditorHandle {
  getView(): EditorView | null;
}

function getLanguageExtension(filename?: string) {
  if (!filename) return [];
  const ext = filename.split('.').pop()?.toLowerCase();
  switch (ext) {
    case 'json':
      return [json()];
    case 'yml':
    case 'yaml':
      return [yaml()];
    case 'py':
      return [python()];
    case 'js':
    case 'jsx':
      return [javascript()];
    case 'ts':
    case 'tsx':
      return [javascript({ typescript: true })];
    case 'sh':
    case 'bash':
      return [StreamLanguage.define(shell)];
    default:
      return [];
  }
}

export const CodeMirrorEditor = forwardRef<CodeMirrorEditorHandle, CodeMirrorEditorProps>(
  function CodeMirrorEditor(
    {
      value,
      onChange,
      onSave,
      filename,
      readOnly = false,
      autoHeight = false,
      showLineNumbers = true,
      extensions,
    },
    ref,
  ) {
    const containerRef = useRef<HTMLDivElement>(null);
    const viewRef = useRef<EditorView | null>(null);
    const langCompartment = useRef(new Compartment());
    const readOnlyCompartment = useRef(new Compartment());
    const paddingCompartment = useRef(new Compartment());
    const themeCompartment = useRef(new Compartment());
    const extraCompartment = useRef(new Compartment());
    const onChangeRef = useRef(onChange);
    const onSaveRef = useRef(onSave);
    const needsEndPadding = !readOnly && !autoHeight;
    onChangeRef.current = onChange;
    onSaveRef.current = onSave;

    useImperativeHandle(ref, () => ({
      getView: () => viewRef.current,
    }));

    // Create editor on mount
    useEffect(() => {
      if (!containerRef.current) return;

      const saveKeymap = keymap.of([
        {
          key: 'Mod-s',
          run: () => {
            onSaveRef.current?.();
            return true;
          },
        },
      ]);

      const updateListener = EditorView.updateListener.of((update: ViewUpdate) => {
        if (update.docChanged) {
          onChangeRef.current(update.state.doc.toString());
        }
      });

      // Detect dark mode
      const isDark = document.documentElement.classList.contains('dark');

      const state = EditorState.create({
        doc: value,
        extensions: [
          ...(showLineNumbers ? [lineNumbers()] : []),
          foldGutter({
            openText: '▾',
            closedText: '▸',
          }),
          highlightActiveLine(),
          highlightSelectionMatches(),
          history(),
          indentOnInput(),
          bracketMatching(),
          paddingCompartment.current.of(needsEndPadding ? [scrollPastEnd()] : []),
          EditorView.scrollMargins.of(() => ({ top: 0, bottom: 24 })),
          keymap.of([
            ...defaultKeymap,
            ...historyKeymap,
            ...searchKeymap,
            ...foldKeymap,
            indentWithTab,
          ]),
          saveKeymap,
          updateListener,
          langCompartment.current.of(getLanguageExtension(filename)),
          themeCompartment.current.of(isDark ? [oneDark] : []),
          readOnlyCompartment.current.of(readOnly ? [EditorState.readOnly.of(true)] : []),
          extraCompartment.current.of(extensions ?? []),
          EditorView.theme({
            '&': { height: autoHeight ? 'auto' : '100%' },
            '.cm-editor': {
              height: autoHeight ? 'auto' : '100%',
              minHeight: autoHeight ? 'auto' : '100%',
            },
            '.cm-scroller': {
              overflowX: 'auto',
              overflowY: autoHeight ? 'hidden' : 'auto',
            },
            '.cm-content': {
              minHeight: autoHeight ? 'auto' : '100%',
              paddingBottom: needsEndPadding ? '1.5em' : null,
            },
            '.cm-gutters': {
              minHeight: autoHeight ? 'auto' : '100%',
            },
            '.cm-foldGutter .cm-gutterElement': {
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontSize: '1.1em',
              width: '1.2em',
              cursor: 'pointer',
              opacity: '0.6',
            },
            '.cm-foldGutter .cm-gutterElement:hover': {
              opacity: '1',
            },
          }),
        ],
      });

      const view = new EditorView({
        state,
        parent: containerRef.current,
      });

      viewRef.current = view;

      return () => {
        view.destroy();
        viewRef.current = null;
      };
      // Intentionally only run on mount — value/filename changes handled below
    }, []);

    // Sync external value changes (e.g., switching files)
    const prevValueRef = useRef(value);
    useEffect(() => {
      const view = viewRef.current;
      if (!view) return;
      // Only update if external value differs from editor content
      const currentDoc = view.state.doc.toString();
      if (value !== currentDoc && value !== prevValueRef.current) {
        view.dispatch({
          changes: { from: 0, to: currentDoc.length, insert: value },
        });
      }
      prevValueRef.current = value;
    }, [value]);

    // Swap the extra extensions when the caller hands over a new set. Declared
    // after the value sync above, so extensions that depend on the document
    // (a diff against it, say) are applied to the already updated text.
    const prevExtensionsRef = useRef(extensions);
    useEffect(() => {
      const view = viewRef.current;
      if (!view || extensions === prevExtensionsRef.current) return;
      prevExtensionsRef.current = extensions;
      view.dispatch({ effects: extraCompartment.current.reconfigure(extensions ?? []) });
    }, [extensions]);

    // Reconfigure language when filename changes
    const prevFilenameRef = useRef(filename);
    useEffect(() => {
      const view = viewRef.current;
      if (!view || filename === prevFilenameRef.current) return;
      prevFilenameRef.current = filename;
      view.dispatch({
        effects: langCompartment.current.reconfigure(getLanguageExtension(filename)),
      });
    }, [filename]);

    // Reconfigure readOnly when prop changes
    const prevReadOnlyRef = useRef(readOnly);
    useEffect(() => {
      const view = viewRef.current;
      if (!view) return;
      if (readOnly === prevReadOnlyRef.current) return;
      prevReadOnlyRef.current = readOnly;
      const wantPadding = !readOnly && !autoHeight;
      view.dispatch({
        effects: [
          readOnlyCompartment.current.reconfigure(readOnly ? [EditorState.readOnly.of(true)] : []),
          paddingCompartment.current.reconfigure(wantPadding ? [scrollPastEnd()] : []),
        ],
      });
    }, [readOnly, autoHeight]);

    // Reconfigure theme when dark mode changes
    useEffect(() => {
      const view = viewRef.current;
      if (!view) return;
      let wasDark = document.documentElement.classList.contains('dark');
      const observer = new MutationObserver(() => {
        const nowDark = document.documentElement.classList.contains('dark');
        if (nowDark !== wasDark) {
          wasDark = nowDark;
          view.dispatch({
            effects: themeCompartment.current.reconfigure(nowDark ? [oneDark] : []),
          });
        }
      });
      observer.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['class'],
      });
      return () => observer.disconnect();
    }, []);

    return (
      <div
        ref={containerRef}
        className={
          autoHeight ? 'w-full overflow-hidden text-sm' : 'h-full w-full overflow-hidden text-sm'
        }
      />
    );
  },
);
