// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Insert text at the current cursor position in an input or textarea element.
 *
 * Returns the updated value and the new cursor position (placed after the inserted text).
 */
export function insertAtCursor(
  element: HTMLInputElement | HTMLTextAreaElement | null,
  currentValue: string,
  insertText: string,
): { value: string; cursorPos: number } {
  if (!element) {
    // Fallback: append
    return { value: currentValue + insertText, cursorPos: (currentValue + insertText).length };
  }

  const live = element.value;
  const start = element.selectionStart ?? live.length;
  const end = element.selectionEnd ?? start;

  const before = live.slice(0, start);
  const after = live.slice(end);
  const value = before + insertText + after;
  const cursorPos = start + insertText.length;

  return { value, cursorPos };
}
