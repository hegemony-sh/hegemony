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
import { Badge } from '@/components/ui/badge';

export interface MultiSelectOption {
  value: string;
  label: string;
  description?: string;
}

interface MultiSelectProps {
  options: MultiSelectOption[];
  selected: string[];
  onChange: (selected: string[]) => void;
  placeholder?: string;
  searchPlaceholder?: string;
  emptyMessage?: string;
  className?: string;
  disabled?: boolean;
  /** Notify on search input changes (for server-driven option fetching). */
  onSearchChange?: (query: string) => void;
  /** Options are already filtered server-side — skip client-side filtering. */
  serverFiltered?: boolean;
  /** Optional footer rendered under the option list (e.g. a truncation hint). */
  listFooter?: React.ReactNode;
  /** Notified when the dropdown opens/closes (e.g. to reset server search). */
  onOpenChange?: (open: boolean) => void;
  /** Accessible name for the combobox trigger (its visible text is the selection). */
  ariaLabel?: string;
}

/**
 * Multi-select combobox with a search input and checkable options, listing
 * the current selection as removable badges under the trigger. The
 * single-select counterpart is `SearchableSelect`.
 */
export function MultiSelect({
  options,
  selected,
  onChange,
  placeholder = 'Select items...',
  searchPlaceholder = 'Search...',
  emptyMessage = 'No items found.',
  className,
  disabled = false,
  onSearchChange,
  serverFiltered = false,
  listFooter,
  onOpenChange,
  ariaLabel,
}: MultiSelectProps) {
  const [open, setOpen] = React.useState(false);

  const handleSelect = (value: string) => {
    if (selected.includes(value)) {
      onChange(selected.filter((v) => v !== value));
    } else {
      onChange([...selected, value]);
    }
  };

  const handleRemove = (value: string, e: React.MouseEvent) => {
    e.stopPropagation();
    onChange(selected.filter((v) => v !== value));
  };

  const selectedLabels = selected
    .map((v) => options.find((o) => o.value === v)?.label)
    .filter(Boolean);

  const showClear = selected.length > 0 && !disabled;
  // Names the control after the field so several MultiSelects on one page
  // do not all announce as an identical "Clear selection".
  const clearLabel = ariaLabel ? `Clear ${ariaLabel}` : 'Clear selection';

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        onOpenChange?.(next);
      }}
    >
      <div className="relative w-full">
        <PopoverTrigger asChild>
          <Button
            variant="outline"
            role="combobox"
            aria-expanded={open}
            aria-label={ariaLabel}
            className={cn(
              'w-full justify-between font-normal',
              selected.length === 0 && 'text-muted-foreground',
              className,
            )}
            disabled={disabled}
          >
            <span className="flex-1 truncate text-left">
              {selected.length === 0
                ? placeholder
                : selected.length === 1
                  ? selectedLabels[0]
                  : `${selected.length} selected`}
            </span>
            {/* Widened while the clear control is shown so the label never
                runs under it (the control overlays the trigger). */}
            <div className={cn('ml-2 flex shrink-0 items-center justify-end', showClear && 'w-10')}>
              <ChevronsUpDown className="h-4 w-4 shrink-0 opacity-50" />
            </div>
          </Button>
        </PopoverTrigger>
        {/* Clearing is a separate focusable control — never nested inside the
            trigger button, where `[&_svg]:pointer-events-none` would swallow
            the click and the markup would be invalid. */}
        {showClear && (
          <button
            type="button"
            aria-label={clearLabel}
            onClick={() => onChange([])}
            className="absolute right-9 top-1/2 -translate-y-1/2 rounded p-0.5 opacity-50 hover:opacity-100 focus:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>
      <PopoverContent className="w-(--radix-popover-trigger-width) p-0" align="start">
        {/* Remount per open so the query box starts empty, matching the
            server-side search reset consumers do in onOpenChange. */}
        <Command key={open ? 'open' : 'closed'} shouldFilter={!serverFiltered}>
          <CommandInput placeholder={searchPlaceholder} onValueChange={onSearchChange} />
          <CommandList>
            <CommandEmpty>{emptyMessage}</CommandEmpty>
            <CommandGroup>
              {options.map((option) => (
                <CommandItem
                  key={option.value}
                  value={option.label}
                  onSelect={() => handleSelect(option.value)}
                >
                  <div
                    className={cn(
                      'mr-2 flex h-4 w-4 items-center justify-center rounded-sm border border-primary',
                      selected.includes(option.value)
                        ? 'bg-primary text-primary-foreground'
                        : 'opacity-50 [&_svg]:invisible',
                    )}
                  >
                    <Check className="h-3 w-3" />
                  </div>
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

      {/* Show selected items as badges below */}
      {selected.length > 0 && (
        <div className="flex flex-wrap gap-1 mt-2">
          {selected.map((value) => {
            const option = options.find((o) => o.value === value);
            return (
              <Badge key={value} variant="secondary" className="gap-1">
                {option?.label}
                <X
                  className="h-3 w-3 cursor-pointer hover:text-destructive"
                  onClick={(e) => handleRemove(value, e)}
                />
              </Badge>
            );
          })}
        </div>
      )}
    </Popover>
  );
}
