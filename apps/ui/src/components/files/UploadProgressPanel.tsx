// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * UploadProgressPanel - the uploads of a useFileUploads queue, bottom right.
 *
 * Each file shows its progress or state: queued, uploading (percent of its
 * size), done, already in the repository (same content stored before), failed
 * with the API's reason, or cancelled. A running or waiting file can be
 * cancelled, a failed or cancelled one retried. The batch's tags are edited at
 * the bottom. The panel stays until it is closed after the last upload.
 */

import { Check, Copy, RotateCcw, Upload, X } from 'lucide-react';

import { TagChipInput, chipsToTags, tagsToChips } from '@/components/TagChipInput';
import { Button } from '@/components/ui/button';
import type { FileUploads, UploadItem } from '@/hooks/useFileUploads';
import { formatBytes } from '@/lib/formatters';
import { cn } from '@/lib/utils';

export interface UploadProgressPanelProps {
  uploads: FileUploads;
}

function itemPath(item: UploadItem): string {
  return item.folder ? `${item.folder}/${item.file.name}` : item.file.name;
}

function statusText(item: UploadItem): string {
  switch (item.status) {
    case 'queued':
      return 'Queued';
    case 'uploading': {
      const percent = item.file.size > 0 ? Math.floor((item.loaded / item.file.size) * 100) : 0;
      return `${Math.min(percent, 99)}% of ${formatBytes(item.file.size)}`;
    }
    case 'done':
      return item.tagsError ?? formatBytes(item.file.size);
    case 'existing': {
      const stored = item.stored;
      const where = stored
        ? stored.folder_path
          ? `${stored.folder_path}/${stored.filename}`
          : stored.filename
        : '';
      return `Already in the repository as ${where}`;
    }
    case 'failed':
      return item.error ?? 'Failed';
    case 'cancelled':
      return 'Cancelled';
  }
}

function barPercent(item: UploadItem): number {
  if (item.status === 'done' || item.status === 'existing' || item.status === 'failed') return 100;
  if (item.status !== 'uploading' || item.file.size === 0) return 0;
  return Math.min(100, (item.loaded / item.file.size) * 100);
}

export function UploadProgressPanel({ uploads }: UploadProgressPanelProps) {
  const { items, active, totalBytes } = uploads;
  if (items.length === 0) return null;

  const stored = items.filter((item) => item.status === 'done' || item.status === 'existing');
  const count = (n: number) => `${n} ${n === 1 ? 'file' : 'files'}`;
  const title =
    active > 0
      ? `Uploading ${count(items.length)} · ${formatBytes(totalBytes)}`
      : `Uploaded ${stored.length} of ${count(items.length)}`;

  return (
    <section
      aria-label="Uploads"
      className="fixed right-4 bottom-4 z-40 w-[26rem] max-w-[calc(100vw-2rem)] rounded-lg border bg-popover text-popover-foreground shadow-lg"
    >
      <header className="flex items-center justify-between gap-2 border-b px-4 py-3">
        <h2 className="text-sm font-semibold" aria-live="polite">
          {title}
        </h2>
        {active > 0 ? (
          <Button variant="ghost" size="sm" onClick={uploads.cancelAll}>
            Cancel all
          </Button>
        ) : (
          <Button variant="ghost" size="icon" aria-label="Close uploads" onClick={uploads.clear}>
            <X className="h-4 w-4" />
          </Button>
        )}
      </header>

      <ul className="max-h-72 space-y-3 overflow-y-auto px-4 py-3">
        {items.map((item) => {
          const path = itemPath(item);
          const canCancel = item.status === 'queued' || item.status === 'uploading';
          const tagsFailed = item.status === 'done' && Boolean(item.tagsError);
          const canRetry = item.status === 'failed' || item.status === 'cancelled' || tagsFailed;
          return (
            <li key={item.id} aria-label={path} className="space-y-1">
              <div className="flex items-center gap-2 text-sm">
                {item.status === 'done' ? (
                  <Check className="h-4 w-4 shrink-0 text-success" aria-hidden="true" />
                ) : item.status === 'existing' ? (
                  <Copy className="h-4 w-4 shrink-0 text-info" aria-hidden="true" />
                ) : item.status === 'failed' ? (
                  <X className="h-4 w-4 shrink-0 text-destructive" aria-hidden="true" />
                ) : (
                  <Upload className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                )}
                <span className="min-w-0 flex-1 truncate" title={path}>
                  {path}
                </span>
                {canCancel && (
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-6 w-6"
                    aria-label={`Cancel ${path}`}
                    onClick={() => uploads.cancel(item.id)}
                  >
                    <X className="h-3.5 w-3.5" />
                  </Button>
                )}
                {canRetry && (
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-6 w-6"
                    aria-label={tagsFailed ? `Save tags again on ${path}` : `Retry ${path}`}
                    onClick={() => uploads.retry(item.id)}
                  >
                    <RotateCcw className="h-3.5 w-3.5" />
                  </Button>
                )}
              </div>
              <div
                role="progressbar"
                aria-label={`${path} progress`}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={Math.round(barPercent(item))}
                className="h-1.5 overflow-hidden rounded-full bg-muted"
              >
                <div
                  className={cn(
                    'h-full rounded-full transition-[width]',
                    item.status === 'failed'
                      ? 'bg-destructive'
                      : item.status === 'done'
                        ? 'bg-success'
                        : item.status === 'existing'
                          ? 'bg-info'
                          : 'bg-primary',
                  )}
                  style={{ width: `${barPercent(item)}%` }}
                />
              </div>
              <p
                className={cn(
                  'text-xs',
                  item.status === 'failed' || tagsFailed
                    ? 'text-destructive'
                    : 'text-muted-foreground',
                )}
              >
                {statusText(item)}
              </p>
            </li>
          );
        })}
      </ul>

      <footer className="space-y-1 border-t px-4 py-3">
        <label htmlFor="upload-batch-tags" className="text-xs text-muted-foreground">
          Tags for this batch
        </label>
        <TagChipInput
          id="upload-batch-tags"
          values={tagsToChips(uploads.batchTags)}
          onChange={(chips) => uploads.setBatchTags(chipsToTags(chips))}
          placeholder="role=firmware"
        />
      </footer>
    </section>
  );
}
