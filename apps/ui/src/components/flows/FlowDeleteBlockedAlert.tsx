// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { Link } from 'react-router-dom';

import type { FlowDeleteConflictDetail, FlowDeleteReference } from '@/api/contract';

type FlowDeleteBlockedAlertProps = {
  conflict: FlowDeleteConflictDetail;
};

function ReferenceList({
  title,
  references,
}: {
  title: string;
  references: FlowDeleteReference[];
}) {
  if (references.length === 0) {
    return null;
  }

  return (
    <div className="space-y-2">
      <p className="text-xs font-semibold uppercase tracking-wide text-destructive/80">{title}</p>
      <ul className="space-y-2">
        {references.map((reference) => (
          <li
            key={reference.id}
            className="rounded-md border border-destructive/20 bg-background/80 px-3 py-2"
          >
            <Link
              to={reference.route}
              className="font-medium text-foreground underline-offset-2 hover:underline"
            >
              {reference.name}
            </Link>
            <p className="mt-1 font-mono text-xs text-muted-foreground">{reference.id}</p>
          </li>
        ))}
      </ul>
    </div>
  );
}

function FlowDeleteBlockedAlert({ conflict }: FlowDeleteBlockedAlertProps) {
  const schedules = conflict.schedules ?? [];
  const webhooks = conflict.webhooks ?? [];

  return (
    <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
      <p className="font-medium">{conflict.detail}</p>
      <p className="mt-1 text-destructive/90">
        Update or remove these references, then try deleting the flow again.
      </p>

      <div className="mt-4 grid gap-4 md:grid-cols-2">
        <ReferenceList title="Schedules" references={schedules} />
        <ReferenceList title="Webhook endpoints" references={webhooks} />
      </div>
    </div>
  );
}

export { FlowDeleteBlockedAlert };
export default FlowDeleteBlockedAlert;
