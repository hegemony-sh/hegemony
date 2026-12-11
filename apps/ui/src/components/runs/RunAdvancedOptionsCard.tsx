// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RunAdvancedOptionsCard - the collapsed "Advanced" card at the end of the
 * new-run form.
 *
 * Holds options most runs never need; today only step mode, which pauses the
 * run before each step. The page shows the card only to callers who hold
 * `run:debug`, and the API checks that again.
 */
import { ChevronDown, SlidersHorizontal } from 'lucide-react';

import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';

interface RunAdvancedOptionsCardProps {
  stepMode: boolean;
  onStepModeChange: (stepMode: boolean) => void;
}

export function RunAdvancedOptionsCard({
  stepMode,
  onStepModeChange,
}: RunAdvancedOptionsCardProps) {
  return (
    // Opens by itself when an option is on, so a chosen option is never hidden.
    <Collapsible defaultOpen={stepMode}>
      <Card>
        <CardHeader className="p-0">
          <CollapsibleTrigger asChild>
            <button
              type="button"
              className="flex w-full items-center justify-between gap-3 px-6 py-4 text-left select-none cursor-pointer hover:bg-muted/50 transition-colors"
            >
              <CardTitle className="flex items-center gap-2">
                <SlidersHorizontal className="h-5 w-5" />
                Advanced
                {stepMode && (
                  <span className="text-sm font-normal text-muted-foreground">Step mode on</span>
                )}
              </CardTitle>
              <ChevronDown className="h-4 w-4 shrink-0 text-muted-foreground transition-transform [[data-state=open]>&]:rotate-180" />
            </button>
          </CollapsibleTrigger>
        </CardHeader>
        <CollapsibleContent>
          <CardContent className="space-y-1.5 pt-0">
            <label htmlFor="runStepMode" className="flex items-center gap-2 text-sm font-medium">
              <Checkbox
                id="runStepMode"
                checked={stepMode}
                onCheckedChange={(checked) => onStepModeChange(checked === true)}
              />
              Pause before each step
            </label>
            <p className="text-xs text-muted-foreground">
              Step mode, for debugging a flow. The run pauses before every step. On the run page,
              Next step runs one step, and Continue to end turns step mode off.
            </p>
          </CardContent>
        </CollapsibleContent>
      </Card>
    </Collapsible>
  );
}
