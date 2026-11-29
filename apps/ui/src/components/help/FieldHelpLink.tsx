// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FieldHelpLink - "What does this allow?" under a setting whose schema names a
 * help topic (`x_help`). It opens that topic's page in the Help drawer, so a
 * security opt-in is never a switch without its exact effect next to it.
 */

import { CircleHelp } from 'lucide-react';

import { openHelp } from '@/components/help/helpBus';
import { Button } from '@/components/ui/button';

/** Help topics a field's schema may name, and the bundled page each opens. */
export const FIELD_HELP_PAGES: Record<string, string> = {
  'legacy-ssh-algorithms': 'docs/reference/legacy-ssh-algorithms.md',
};

export function FieldHelpLink({ topic }: { topic?: string }) {
  const page = topic ? FIELD_HELP_PAGES[topic] : undefined;
  if (!page) return null;
  return (
    <Button
      type="button"
      variant="link"
      size="sm"
      className="h-auto gap-1 p-0 text-xs font-medium"
      onClick={() => openHelp({ page })}
    >
      <CircleHelp className="h-3.5 w-3.5 text-muted-foreground" aria-hidden />
      What does this allow?
    </Button>
  );
}
