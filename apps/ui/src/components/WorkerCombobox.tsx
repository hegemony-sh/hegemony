// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as React from 'react';
import { Check, ChevronsUpDown } from 'lucide-react';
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
import { listWorkers } from '@/api/client';
import type { WorkerInfo } from '@/api/contract';

interface WorkerComboboxProps {
  value: string;
  onChange: (worker: string) => void;
  disabled?: boolean;
  className?: string;
  placeholder?: string;
  triggerId?: string;
  triggerAriaLabelledBy?: string;
}

// Module-level cache so multiple comboboxes (flow + step panels) share one fetch.
const WORKERS_CACHE_TTL_MS = 30_000;
let workersCache: WorkerInfo[] | null = null;
let workersCacheTs = 0;
let workersInFlight: Promise<WorkerInfo[]> | null = null;

/**
 * Why a worker is not in step with the API, shown under its name.
 *
 * `null` and an empty list are different answers for the handlers: `null` is
 * a worker that did not say which it carries, `[]` one that carries them all.
 */
export function outOfStepReason(worker: WorkerInfo): string {
  const reasons: string[] = [];
  if (worker.build_matches == null) {
    reasons.push('It does not report its build.');
  } else if (!worker.build_matches) {
    reasons.push(`It runs ${worker.version ?? 'another build'}, not the API's build.`);
  }
  if (worker.missing_handlers == null) {
    reasons.push('It does not report its step handlers.');
  } else if (worker.missing_handlers.length > 0) {
    reasons.push(
      `It lacks step handlers the editor offers: ${worker.missing_handlers.join(', ')}.`,
    );
  }
  return reasons.join(' ') || 'It is not known to match the API.';
}

async function loadWorkers(): Promise<WorkerInfo[]> {
  if (workersCache && Date.now() - workersCacheTs <= WORKERS_CACHE_TTL_MS) return workersCache;
  if (!workersInFlight) {
    workersInFlight = listWorkers()
      .then((workers) => {
        workersCache = workers;
        workersCacheTs = Date.now();
        return workers;
      })
      .finally(() => {
        workersInFlight = null;
      });
  }
  return workersInFlight;
}

/**
 * Worker picker for 'explicit' execution affinity. Suggests workers known to
 * the heartbeat registry while still allowing a free-typed value so an offline
 * or not-yet-seen worker can be pre-pinned.
 */
export function WorkerCombobox({
  value,
  onChange,
  disabled = false,
  className,
  placeholder = 'Select or type a worker id…',
  triggerId,
  triggerAriaLabelledBy,
}: WorkerComboboxProps) {
  const [open, setOpen] = React.useState(false);
  const [search, setSearch] = React.useState('');
  const [workers, setWorkers] = React.useState<WorkerInfo[]>(workersCache ?? []);

  React.useEffect(() => {
    if (!open) return;
    let active = true;
    void loadWorkers().then((result) => {
      if (active) setWorkers(result);
    });
    return () => {
      active = false;
    };
  }, [open]);

  const trimmed = search.trim();
  const hasExactMatch = workers.some((w) => w.worker_id === trimmed);

  const handleSelect = (workerId: string) => {
    onChange(workerId);
    setSearch('');
    setOpen(false);
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          id={triggerId}
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open}
          aria-labelledby={triggerAriaLabelledBy}
          disabled={disabled}
          className={cn(
            'w-full justify-between font-normal',
            !value && 'text-muted-foreground',
            className,
          )}
        >
          <span className="flex-1 truncate text-left">{value || placeholder}</span>
          <ChevronsUpDown className="h-4 w-4 shrink-0 opacity-50 ml-2" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-(--radix-popover-trigger-width) p-0" align="start">
        <Command>
          <CommandInput placeholder="Search workers…" value={search} onValueChange={setSearch} />
          <CommandList>
            <CommandEmpty>No workers found.</CommandEmpty>
            {trimmed.length > 0 && !hasExactMatch && (
              <CommandGroup heading="Custom">
                <CommandItem value={`custom:${trimmed}`} onSelect={() => handleSelect(trimmed)}>
                  <Check
                    className={cn('mr-2 h-4 w-4', value === trimmed ? 'opacity-100' : 'opacity-0')}
                  />
                  Use “{trimmed}”
                </CommandItem>
              </CommandGroup>
            )}
            {workers.length > 0 && (
              <CommandGroup heading="Registered workers">
                {workers.map((worker) => (
                  <CommandItem
                    key={worker.worker_id}
                    value={worker.worker_id}
                    onSelect={() => handleSelect(worker.worker_id)}
                  >
                    <Check
                      className={cn(
                        'mr-2 h-4 w-4',
                        value === worker.worker_id ? 'opacity-100' : 'opacity-0',
                      )}
                    />
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="truncate">{worker.worker_id}</span>
                      {/* Visible text, not a tooltip: a keyboard user moving
                          through the options cannot open a tooltip. */}
                      {!worker.stale && !worker.in_step && (
                        <span className="text-xs text-muted-foreground">
                          {outOfStepReason(worker)}
                        </span>
                      )}
                    </span>
                    {worker.stale && (
                      <Badge variant="secondary" className="ml-2 text-[10px]">
                        offline
                      </Badge>
                    )}
                    {!worker.stale && !worker.in_step && (
                      <Badge variant="secondary" className="ml-2 text-[10px]">
                        out of step
                      </Badge>
                    )}
                  </CommandItem>
                ))}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
