// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as React from 'react';
import { Check, ChevronsUpDown, X } from 'lucide-react';
import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/button';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';

export interface SearchableSelectOption {
  value: string;
  label: string;
  description?: string;
}

interface SearchableSelectProps {
  options: SearchableSelectOption[];
  value?: string;
  onChange: (value: string | undefined) => void;
  placeholder?: string;
  searchPlaceholder?: string;
  emptyMessage?: string;
  className?: string;
  disabled?: boolean;
  /** Allow clearing the selection back to empty. */
  allowClear?: boolean;
  /** Notify on search input changes (for server-driven option fetching). */
  onSearchChange?: (query: string) => void;
  /** Options are already filtered server-side — skip client-side filtering. */
  serverFiltered?: boolean;
  /** Optional footer rendered under the option list (e.g. a truncation hint). */
  listFooter?: React.ReactNode;
  /** Notified when the dropdown opens/closes (e.g. to reset server search). */
  onOpenChange?: (open: boolean) => void;
  /** Accessible name, for a select with no visible <label> of its own. */
  ariaLabel?: string;
}

/**
 * Single-select combobox with a search input, for option lists that are
 * fetched (and optionally filtered) server-side. The multi-select counterpart
 * is `MultiSelect`.
 */
export function SearchableSelect({
  options,
  value,
  onChange,
  placeholder = 'Select…',
  searchPlaceholder = 'Search…',
  emptyMessage = 'No options found.',
  className,
  disabled = false,
  allowClear = true,
  onSearchChange,
  serverFiltered = false,
  listFooter,
  onOpenChange,
  ariaLabel,
}: SearchableSelectProps) {
  const [open, setOpen] = React.useState(false);

  const selectedLabel =
    value != null && value !== '' ? (options.find((o) => o.value === value)?.label ?? value) : '';

  const showClear = allowClear && selectedLabel !== '' && !disabled;

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        onOpenChange?.(next);
      }}
    >
      <div className={cn('relative', className)}>
        <PopoverTrigger asChild>
          <Button
            variant="outline"
            role="combobox"
            aria-label={ariaLabel}
            aria-expanded={open}
            className={cn(
              'w-full justify-between font-normal',
              selectedLabel === '' && 'text-muted-foreground',
              showClear && 'pr-12',
            )}
            disabled={disabled}
          >
            <span className="flex-1 truncate text-left">{selectedLabel || placeholder}</span>
            <ChevronsUpDown className="h-4 w-4 shrink-0 opacity-50 ml-2" />
          </Button>
        </PopoverTrigger>
        {/* Clearing is a separate focusable control — never a nested button. */}
        {showClear && (
          <button
            type="button"
            aria-label="Clear selection"
            onClick={() => onChange(undefined)}
            className="absolute right-8 top-1/2 -translate-y-1/2 rounded p-0.5 opacity-50 hover:opacity-100 focus:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>
      <PopoverContent className="w-(--radix-popover-trigger-width) p-0" align="start">
        <Command shouldFilter={!serverFiltered}>
          <CommandInput placeholder={searchPlaceholder} onValueChange={onSearchChange} />
          <CommandList>
            <CommandEmpty>{emptyMessage}</CommandEmpty>
            <CommandGroup>
              {options.map((option) => (
                <CommandItem
                  key={option.value}
                  value={option.label}
                  onSelect={() => {
                    onChange(option.value);
                    setOpen(false);
                  }}
                >
                  <Check
                    className={cn(
                      'mr-2 h-4 w-4',
                      value === option.value ? 'opacity-100' : 'opacity-0',
                    )}
                  />
                  <div className="flex flex-col">
                    <span>{option.label}</span>
                    {option.description && (
                      <span className="text-xs text-muted-foreground">{option.description}</span>
                    )}
                  </div>
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
          {listFooter}
        </Command>
      </PopoverContent>
    </Popover>
  );
}
