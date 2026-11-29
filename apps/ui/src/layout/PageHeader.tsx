// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as React from 'react';
import { Link } from 'react-router-dom';
import { ArrowLeft } from 'lucide-react';

import { cn } from '@/lib/utils';

interface PageHeaderProps {
  /**
   * Simple title, or use titleAction + titleEntity for styled titles. Takes a node
   * rather than a string so a page whose subject is chosen on the page itself can put
   * that control in the heading (the object list's type picker).
   */
  title?: React.ReactNode;
  /** Action word (e.g., "Edit", "New") - displayed in lighter text */
  titleAction?: string;
  /** Entity type (e.g., "Device", "Schedule") - displayed in bold */
  titleEntity?: string;
  /** Item name to display (for edit/view pages) */
  itemName?: string;
  /** Custom item row (e.g. editable name with badges) — takes precedence over itemName */
  itemContent?: React.ReactNode;
  /** Back link configuration */
  backTo?: {
    label: string;
    to: string;
  };
  children?: React.ReactNode;
  className?: string;
}

/**
 * PageHeader - Consistent page header with title and optional actions.
 *
 * Usage (simple):
 * ```tsx
 * <PageHeader title="Devices">
 *   <Button>Add Device</Button>
 * </PageHeader>
 * ```
 *
 * Usage (styled with action/entity):
 * ```tsx
 * <PageHeader
 *   titleAction="Edit"
 *   titleEntity="Device"
 *   itemName="router-01"
 *   backTo={{ label: "Devices", to: "/devices" }}
 * />
 * ```
 */
export function PageHeader({
  title,
  titleAction,
  titleEntity,
  itemName,
  itemContent,
  backTo,
  children,
  className,
}: PageHeaderProps) {
  return (
    <div className={cn('mb-6', className)}>
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-foreground">
            {title ? (
              title
            ) : (
              <>
                <span className="font-normal text-muted-foreground">{titleAction}</span>{' '}
                <span className="font-semibold">{titleEntity}</span>
              </>
            )}
          </h1>
          {itemContent ? (
            <div className="mt-1 text-lg text-muted-foreground font-normal">{itemContent}</div>
          ) : (
            itemName && <p className="mt-1 text-lg text-muted-foreground font-normal">{itemName}</p>
          )}
        </div>
        {children && <div className="flex items-center gap-2">{children}</div>}
      </div>
      {backTo && (
        <Link
          to={backTo.to}
          className="mt-2 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
        >
          <ArrowLeft className="h-3 w-3" />
          Back to {backTo.label}
        </Link>
      )}
    </div>
  );
}
