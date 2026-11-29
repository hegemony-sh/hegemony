// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HandlerDocsLink - opens the selected handler's plugin-shipped documentation
 * page in the Help drawer.
 *
 * Rendered only when the handler catalog says the handler's installed wheel
 * ships a page (`has_docs`). The page itself renders in the Help drawer's
 * Installed Handlers topic (reached through the help bus deep link), not
 * inline between form fields - the Handler tab stays compact and the
 * documentation gets the drawer's full width, resizing, and navigation.
 */

import { BookOpen } from 'lucide-react';

import { openHelp } from '@/components/help/helpBus';
import { Button } from '@/components/ui/button';

interface HandlerDocsLinkProps {
  handlerId: string;
}

export function HandlerDocsLink({ handlerId }: HandlerDocsLinkProps) {
  return (
    <div className="border-t pt-2">
      <Button
        variant="link"
        size="sm"
        className="h-auto gap-1.5 p-0 text-sm font-medium"
        onClick={() => openHelp({ handlerId })}
      >
        <BookOpen className="h-4 w-4 text-muted-foreground" />
        Open handler documentation
      </Button>
    </div>
  );
}
