// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ToggleButtonGroup - a row of buttons of which exactly one is on, for
 * choosing how a list is shown: Library | Table on the Flows page, Grouped |
 * Flat child runs on the Runs page.
 *
 * Each option is a button carrying `aria-pressed`, inside a `role="group"`
 * named by `label`, so tests and assistive tech find it as "the Child runs
 * group, its Flat button". Unlike BooleanSegmentedControl it colours no
 * option as good or bad: neither view is the wrong one.
 */

import { cn } from '@/lib/utils';

export interface ToggleButtonOption<T extends string> {
  value: T;
  label: string;
}

interface ToggleButtonGroupProps<T extends string> {
  /** Accessible name of the group. */
  label: string;
  options: ReadonlyArray<ToggleButtonOption<T>>;
  value: T;
  onValueChange: (value: T) => void;
  hidden?: boolean;
  /** Disables every option (the current one stays shown as on). */
  disabled?: boolean;
  className?: string;
}

export function ToggleButtonGroup<T extends string>({
  label,
  options,
  value,
  onValueChange,
  hidden,
  disabled,
  className,
}: ToggleButtonGroupProps<T>) {
  return (
    <div
      role="group"
      aria-label={label}
      hidden={hidden}
      className={cn('inline-flex overflow-hidden rounded-md border border-input', className)}
    >
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          aria-pressed={value === option.value}
          disabled={disabled}
          onClick={() => onValueChange(option.value)}
          className={cn(
            value === option.value
              ? 'bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground'
              : 'px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground',
            'disabled:cursor-not-allowed disabled:opacity-50',
          )}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}
