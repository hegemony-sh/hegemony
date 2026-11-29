// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { Badge } from '@/components/ui/badge';
import { getDeviceDisplayLabel, getShortDeviceIdLabel } from '@/lib/deviceLabels';
import { describeDeviceQuery, isDeviceQueryValue, normalizeDeviceIdList } from '@/lib/deviceIdList';
import { useDevicesByIds } from '@/lib/queries';
import { cn } from '@/lib/utils';

export function TargetDeviceDefaultBadges({
  value,
  label = 'Default devices',
  className,
}: {
  value: unknown;
  label?: string;
  className?: string;
}) {
  const deviceIds = normalizeDeviceIdList(value);
  const deviceQueries = useDevicesByIds(deviceIds, deviceIds.length > 0);

  if (isDeviceQueryValue(value)) {
    return (
      <div className={cn('mt-1 text-xs', className)}>
        {label && <span className="mr-1 text-muted-foreground">{label}:</span>}
        devices matching <code>{describeDeviceQuery(value)}</code> when the run starts
      </div>
    );
  }

  if (deviceIds.length === 0) {
    return null;
  }

  return (
    <div className={cn('mt-1 flex flex-wrap items-center gap-1 text-xs', className)}>
      {label && <span className="mr-1 text-muted-foreground">{label}:</span>}
      {deviceIds.map((deviceId, index) => {
        const query = deviceQueries[index];
        const device = query?.data;
        const unavailable = query?.isError && !device;
        const loading = (query?.isLoading || query?.isFetching) && !device;
        const fallbackLabel = getShortDeviceIdLabel(deviceId, { withEllipsis: true });
        const displayLabel = device
          ? getDeviceDisplayLabel(device)
          : loading
            ? `Loading ${fallbackLabel}`
            : fallbackLabel;

        return (
          <Badge
            key={deviceId}
            variant={unavailable ? 'warning' : 'secondary'}
            className="gap-1"
            title={deviceId}
          >
            {displayLabel}
            {unavailable && (
              <span className="font-normal opacity-90">(not currently available)</span>
            )}
          </Badge>
        );
      })}
    </div>
  );
}
