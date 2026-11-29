// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * NewFlowGate - what /flows/new shows until the flow actually exists.
 *
 * Naming and creating the flow is the first action, so the editor tabs stay
 * out of reach until the create succeeds. That is not busywork: files, the
 * form builder, YAML and Git all need a flow id, and half of them are simply
 * missing on an uncreated flow. Creating first unlocks the whole editor and
 * puts the work on the server before anything can be lost.
 */
import { PenLine } from 'lucide-react';

import { Button } from '@/components/ui/button';

interface NewFlowGateProps {
  /** Name currently typed in the header field. */
  name: string;
  /** Create is in flight. */
  saving: boolean;
  /** The editor has not yet handed the page the state the create saves through. */
  disabled?: boolean;
  onCreate: () => void | Promise<void>;
}

export function NewFlowGate({ name, saving, disabled = false, onCreate }: NewFlowGateProps) {
  const named = name.trim().length > 0;
  const canCreate = named && !saving && !disabled;

  return (
    <div className="flex h-full items-center justify-center p-8">
      <div className="max-w-md text-center">
        <div className="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-full bg-muted">
          <PenLine className="h-6 w-6 text-muted-foreground" />
        </div>
        <h2 className="text-lg font-semibold text-foreground">Name this flow to start</h2>
        <p className="mt-2 text-sm text-muted-foreground">
          A flow is created as soon as it has a name. The graph, files, form, settings and Git tabs
          open once it exists - they all work against the saved flow.
        </p>
        <p className="mt-2 text-sm text-muted-foreground">
          The suggested name above is only a starting point; rename the flow whenever you like.
        </p>
        <Button className="mt-5" onClick={() => void onCreate()} disabled={!canCreate}>
          {saving ? 'Creating...' : 'Create flow'}
        </Button>
        {!named && (
          <p className="mt-3 text-sm text-destructive">Enter a name in the header first.</p>
        )}
      </div>
    </div>
  );
}
