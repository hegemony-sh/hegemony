// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * useCopyToClipboard — copy text, with the fallbacks a run view needs.
 *
 * `navigator.clipboard` is unavailable outside a secure context and can be
 * refused by permission policy, which is not hypothetical here: these views
 * are what someone reaches for to paste a failure into a ticket, and a
 * silently dead Copy button is worse than none. So the async API is tried
 * first and a hidden-textarea `execCommand` covers the rest, with the outcome
 * reported either way.
 *
 * Shared by the run detail views that offer "copy everything on screen", so
 * they cannot drift apart on which environments the button works in.
 */
import { useCallback, useEffect, useRef, useState } from 'react';

/** Idle, or the outcome of the most recent attempt (cleared after a moment). */
export type CopyState = 'idle' | 'copied' | 'error';

/** How long an outcome stays on the button before it returns to idle. */
const FEEDBACK_MS = 2000;

export interface UseCopyToClipboardResult {
  state: CopyState;
  copy: (text: string) => Promise<void>;
}

export function useCopyToClipboard(): UseCopyToClipboardResult {
  const [state, setState] = useState<CopyState>('idle');
  const resetTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (resetTimerRef.current !== null) {
        window.clearTimeout(resetTimerRef.current);
      }
    };
  }, []);

  const report = useCallback((outcome: Exclude<CopyState, 'idle'>) => {
    if (resetTimerRef.current !== null) {
      window.clearTimeout(resetTimerRef.current);
    }
    setState(outcome);
    resetTimerRef.current = window.setTimeout(() => {
      setState('idle');
      resetTimerRef.current = null;
    }, FEEDBACK_MS);
  }, []);

  const copy = useCallback(
    async (text: string) => {
      const fallbackCopy = () => {
        const textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.setAttribute('readonly', 'true');
        textarea.style.position = 'fixed';
        textarea.style.opacity = '0';
        textarea.style.pointerEvents = 'none';
        document.body.appendChild(textarea);
        textarea.focus();
        textarea.select();

        try {
          return document.execCommand('copy');
        } finally {
          document.body.removeChild(textarea);
        }
      };

      if (window.isSecureContext && navigator.clipboard) {
        try {
          await navigator.clipboard.writeText(text);
          report('copied');
          return;
        } catch {
          if (fallbackCopy()) {
            report('copied');
            return;
          }
        }
      } else if (fallbackCopy()) {
        report('copied');
        return;
      }

      report('error');
    },
    [report],
  );

  return { state, copy };
}
