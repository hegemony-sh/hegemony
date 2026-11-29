// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

'use client';

import { cn } from '@/lib/utils';

type BooleanSegmentedControlProps = {
  value: boolean | null | undefined;
  onValueChange: (value: boolean) => void;
  trueLabel?: string;
  falseLabel?: string;
  className?: string;
  disabled?: boolean;
  ariaLabel?: string;
  ariaLabelledBy?: string;
};

export function BooleanSegmentedControl({
  value,
  onValueChange,
  trueLabel = 'True',
  falseLabel = 'False',
  className,
  disabled = false,
  ariaLabel,
  ariaLabelledBy,
}: BooleanSegmentedControlProps) {
  const trueSelected = value === true;
  const falseSelected = value === false;

  const handleArrowNavigation = (event: React.KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) {
      return;
    }

    if (
      event.key === 'ArrowLeft' ||
      event.key === 'ArrowDown' ||
      event.key === 'ArrowRight' ||
      event.key === 'ArrowUp'
    ) {
      event.preventDefault();
      const currentValue = event.currentTarget.dataset.boolValue === 'true';
      onValueChange(!currentValue);
      // Move focus to the sibling radio button
      const group = event.currentTarget.closest('[role="radiogroup"]');
      const sibling = group?.querySelector<HTMLButtonElement>(`[role="radio"]:not(:focus)`);
      sibling?.focus();
    }
  };

  return (
    <div
      role="radiogroup"
      aria-label={ariaLabelledBy ? undefined : ariaLabel}
      aria-labelledby={ariaLabelledBy}
      className={cn('inline-flex rounded-md border border-border bg-muted/20 p-1', className)}
    >
      <button
        type="button"
        role="radio"
        aria-checked={trueSelected}
        tabIndex={value !== false ? 0 : -1}
        data-bool-value="true"
        onClick={() => onValueChange(true)}
        onKeyDown={handleArrowNavigation}
        disabled={disabled}
        className={cn(
          'flex items-center rounded-sm px-3 py-1.5 text-sm transition-colors cursor-pointer',
          'focus-visible:border-ring focus-visible:ring-ring/50 focus-visible:outline-none focus-visible:ring-[3px]',
          trueSelected ? 'bg-success/10 text-success shadow-sm' : 'text-muted-foreground',
          disabled && 'cursor-not-allowed opacity-50',
        )}
      >
        <span className="font-normal">{trueLabel}</span>
      </button>
      <button
        type="button"
        role="radio"
        aria-checked={falseSelected}
        tabIndex={falseSelected ? 0 : -1}
        data-bool-value="false"
        onClick={() => onValueChange(false)}
        onKeyDown={handleArrowNavigation}
        disabled={disabled}
        className={cn(
          'flex items-center rounded-sm px-3 py-1.5 text-sm transition-colors cursor-pointer',
          'focus-visible:border-ring focus-visible:ring-ring/50 focus-visible:outline-none focus-visible:ring-[3px]',
          falseSelected ? 'bg-destructive/10 text-destructive shadow-sm' : 'text-muted-foreground',
          disabled && 'cursor-not-allowed opacity-50',
        )}
      >
        <span className="font-normal">{falseLabel}</span>
      </button>
    </div>
  );
}
