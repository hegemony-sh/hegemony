// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Live trigger data for one flow: the schedules and webhook endpoints that
 * target it. Shares the schedules/webhooks list caches (and their 15s poll)
 * with the list pages; degrades silently to empty lists on error so the
 * editor never breaks because a trigger query failed.
 */
import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listSchedules, listWebhooks } from '../../../api/client';
import { queryKeys } from '@/lib/queries';
import type { ScheduleListItem, WebhookEndpointListItem } from '../../../api/contract';

export interface FlowTriggers {
  schedules: ScheduleListItem[];
  webhooks: WebhookEndpointListItem[];
}

const EMPTY_SCHEDULES: ScheduleListItem[] = [];
const EMPTY_WEBHOOKS: WebhookEndpointListItem[] = [];

export function useFlowTriggers(flowId: string | undefined, enabled: boolean): FlowTriggers {
  const queriesEnabled = enabled && !!flowId;

  const schedulesQuery = useQuery({
    queryKey: queryKeys.schedules,
    queryFn: () => listSchedules(false),
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
    enabled: queriesEnabled,
  });
  const webhooksQuery = useQuery({
    queryKey: queryKeys.webhooks,
    queryFn: () => listWebhooks(false),
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
    enabled: queriesEnabled,
  });

  const schedules = schedulesQuery.data;
  const webhooks = webhooksQuery.data;

  return useMemo(
    () => ({
      schedules: schedules ?? EMPTY_SCHEDULES,
      webhooks: webhooks ?? EMPTY_WEBHOOKS,
    }),
    [schedules, webhooks],
  );
}
