// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { X } from 'lucide-react';
import * as React from 'react';

import { cn } from '@/lib/utils';

/** Rows shown under the input; more would need scrolling to read anyway. */
const MAX_SUGGESTIONS = 8;

export interface ChipInputProps {
  /** Committed values, each rendered as a removable chip. */
  values: string[];
  onChange: (values: string[]) => void;
  /**
   * Return an error message to reject a token; null accepts it. `existing`
   * is the list the token would join: the committed values, plus the tokens
   * of the same paste already accepted ahead of it, so a rule that counts
   * or compares chips sees the pasted ones too.
   */
  validate?: (value: string, existing: string[]) => string | null;
  /** Normalize a token before validation/dedupe (runs after trim). */
  normalize?: (value: string) => string;
  /** Custom chip label content (default: the raw value). */
  renderChipContent?: (value: string) => React.ReactNode;
  /**
   * Keys that commit the pending text as a chip (Enter always commits,
   * blur commits a pending valid token). Defaults to comma and space;
   * pass [','] when values may contain spaces.
   */
  separators?: string[];
  /**
   * Completions for the pending text, called with the trimmed text whenever
   * it is non-empty. Up to eight are shown in a list under the input; Arrow
   * keys move through it, Enter/Tab or a click takes one. A suggestion that
   * ends with `=` is a key: taking it fills the text and keeps the list open
   * for its values. Any other suggestion commits like typed text would.
   */
  getSuggestions?: (pending: string) => string[];
  id?: string;
  placeholder?: string;
  disabled?: boolean;
  'aria-label'?: string;
  className?: string;
}

/**
 * Tag-style input for lists of short tokens (IPs, tags, enum values).
 *
 * Typing a separator (or Enter) validates the pending text and turns it into
 * a chip with a remove button; Backspace on an empty input removes the last
 * chip; pasting splits on separators and adds every valid token. Invalid
 * input stays editable in the text slot with the error shown below. With
 * `getSuggestions`, a list of completions opens under the input as the user
 * types (see the prop for how a suggestion is taken).
 */
export function ChipInput({
  values,
  onChange,
  validate,
  normalize,
  renderChipContent,
  separators = [',', ' '],
  getSuggestions,
  id,
  placeholder,
  disabled,
  'aria-label': ariaLabel,
  className,
}: ChipInputProps) {
  const [text, setText] = React.useState('');
  const [error, setError] = React.useState<string | null>(null);
  const inputRef = React.useRef<HTMLInputElement>(null);
  const errorId = React.useId();
  const listId = React.useId();
  // Escape, blur and a commit dismiss the list; typing brings it back.
  const [listDismissed, setListDismissed] = React.useState(false);
  const [activeIndex, setActiveIndex] = React.useState(-1);

  const suggestions = React.useMemo(() => {
    const pending = text.trim();
    if (!getSuggestions || !pending || listDismissed) return [];
    return getSuggestions(pending).slice(0, MAX_SUGGESTIONS);
  }, [getSuggestions, text, listDismissed]);
  const listOpen = suggestions.length > 0;
  // The active row is kept by index so it survives the list re-rendering, but
  // a shorter list must not leave it pointing past the end.
  const active = activeIndex < suggestions.length ? activeIndex : -1;

  const toToken = React.useCallback(
    (raw: string) => {
      const trimmed = raw.trim();
      return normalize && trimmed ? normalize(trimmed) : trimmed;
    },
    [normalize],
  );

  const commitToken = React.useCallback(
    (raw: string) => {
      setListDismissed(true);
      setActiveIndex(-1);
      const token = toToken(raw);
      if (!token) {
        setText('');
        return;
      }
      if (values.includes(token)) {
        // Silent dedupe — the value is already a chip.
        setText('');
        setError(null);
        return;
      }
      const message = validate ? validate(token, values) : null;
      if (message) {
        // Leave the rejected text in the slot so the user can fix it.
        setText(raw);
        setError(message);
        return;
      }
      onChange([...values, token]);
      setText('');
      setError(null);
    },
    [toToken, validate, values, onChange],
  );

  const commitText = React.useCallback(() => commitToken(text), [commitToken, text]);

  const acceptSuggestion = (suggestion: string) => {
    if (suggestion.endsWith('=')) {
      // A key: fill it in and keep the list open for the key's values.
      setText(suggestion);
      setError(null);
      setActiveIndex(-1);
      setListDismissed(false);
      return;
    }
    commitToken(suggestion);
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (listOpen) {
      const count = suggestions.length;
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        setActiveIndex((active + 1) % count);
        return;
      }
      if (event.key === 'ArrowUp') {
        event.preventDefault();
        // With nothing active yet, the first press lands on the last item.
        setActiveIndex(active < 0 ? count - 1 : (active - 1 + count) % count);
        return;
      }
      if (event.key === 'Escape') {
        // Only the list closes; whatever Escape means to the surrounding
        // panel waits for the next press.
        event.preventDefault();
        event.stopPropagation();
        setListDismissed(true);
        setActiveIndex(-1);
        return;
      }
      if (active >= 0 && (event.key === 'Enter' || event.key === 'Tab')) {
        event.preventDefault();
        acceptSuggestion(suggestions[active]);
        return;
      }
    }
    if (event.key === 'Enter' || separators.includes(event.key)) {
      event.preventDefault();
      commitText();
      return;
    }
    if (event.key === 'Backspace' && text === '' && values.length > 0) {
      onChange(values.slice(0, -1));
    }
  };

  const handlePaste = (event: React.ClipboardEvent<HTMLInputElement>) => {
    const pasted = event.clipboardData.getData('text');
    if (!pasted) return;
    event.preventDefault();

    const splitter = new RegExp(
      `[${separators.map((s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('')}\\n\\r\\t]+`,
    );
    const tokens = (text + pasted).split(splitter).map(toToken).filter(Boolean);

    const accepted: string[] = [];
    const rejected: string[] = [];
    let firstError: string | null = null;
    for (const token of tokens) {
      if (values.includes(token) || accepted.includes(token)) continue;
      // Validated against the list as it will be once the tokens before this
      // one land, not the pre-paste chips: a cap or a duplicate-key rule
      // would otherwise wave through a whole pasted batch.
      const message = validate ? validate(token, [...values, ...accepted]) : null;
      if (message) {
        rejected.push(token);
        firstError = firstError ?? message;
      } else {
        accepted.push(token);
      }
    }
    if (accepted.length > 0) onChange([...values, ...accepted]);
    // Leave rejected tokens in the text slot so the user can fix them.
    const rejoin = separators[0] === ' ' ? ' ' : `${separators[0]} `;
    setText(rejected.join(rejoin));
    setError(firstError);
  };

  return (
    <div className="relative w-full">
      <div
        className={cn(
          'flex min-h-8 w-full flex-wrap items-center gap-1 rounded-md border border-input bg-transparent px-2 py-1 text-sm shadow-sm transition-colors focus-within:ring-1 focus-within:ring-ring',
          error && 'border-destructive focus-within:ring-destructive',
          disabled ? 'cursor-not-allowed opacity-50' : 'cursor-text',
          className,
        )}
        onClick={() => inputRef.current?.focus()}
      >
        {values.map((value, index) => (
          // Index-based key/removal: entry paths dedupe, but externally
          // supplied values may contain duplicates and each chip must stay
          // individually removable.
          <span
            key={`${value}:${index}`}
            className="inline-flex max-w-full items-center gap-1 rounded border border-border bg-muted px-1.5 py-0.5 text-xs text-foreground"
          >
            <span className="truncate">{renderChipContent ? renderChipContent(value) : value}</span>
            {!disabled && (
              <button
                type="button"
                aria-label={`Remove ${value}`}
                className="shrink-0 rounded-sm text-muted-foreground transition-colors hover:text-destructive focus:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                // Keep focus in the input on mouse removal: without this,
                // removing a chip blurs the field and races the blur-commit of
                // any pending text. Keyboard users Tab to the button directly.
                onMouseDown={(event) => event.preventDefault()}
                onClick={(event) => {
                  event.stopPropagation();
                  onChange(values.filter((_, i) => i !== index));
                }}
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </span>
        ))}
        <input
          ref={inputRef}
          id={id}
          value={text}
          disabled={disabled}
          placeholder={values.length === 0 ? placeholder : undefined}
          aria-label={ariaLabel}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? errorId : undefined}
          role={getSuggestions ? 'combobox' : undefined}
          aria-autocomplete={getSuggestions ? 'list' : undefined}
          aria-expanded={getSuggestions ? listOpen : undefined}
          aria-controls={listOpen ? listId : undefined}
          aria-activedescendant={active >= 0 ? `${listId}-option-${active}` : undefined}
          className="h-6 min-w-[8ch] flex-1 border-0 bg-transparent p-0 text-sm outline-none placeholder:text-muted-foreground disabled:cursor-not-allowed"
          onChange={(event) => {
            setText(event.target.value);
            setListDismissed(false);
            setActiveIndex(-1);
            if (error) setError(null);
          }}
          onKeyDown={handleKeyDown}
          onPaste={handlePaste}
          onBlur={commitText}
        />
      </div>
      {listOpen && (
        <ul
          id={listId}
          role="listbox"
          aria-label="Suggestions"
          className="absolute left-0 right-0 top-full z-10 mt-1 max-h-56 overflow-auto rounded-md border border-border bg-popover p-1 text-popover-foreground shadow-md"
        >
          {suggestions.map((suggestion, index) => (
            <li
              key={suggestion}
              id={`${listId}-option-${index}`}
              role="option"
              aria-selected={index === active}
              className={cn(
                'cursor-pointer rounded-sm px-2 py-1 text-sm',
                index === active && 'bg-accent text-accent-foreground',
              )}
              // Keep focus in the input: a mousedown would blur it, and the
              // blur-commit would take the half-typed text before the click.
              onMouseDown={(event) => event.preventDefault()}
              onMouseEnter={() => setActiveIndex(index)}
              onClick={(event) => {
                event.stopPropagation();
                acceptSuggestion(suggestion);
              }}
            >
              {suggestion}
            </li>
          ))}
        </ul>
      )}
      {error && (
        <p id={errorId} className="mt-1 text-xs text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
