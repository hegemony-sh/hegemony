// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Triggers — one nav destination for everything that starts flow runs on its
 * own: schedules and inbound webhook endpoints. Hosts the existing list pages
 * as tabs; the tab is part of the route so links and reloads keep their place.
 */
import { useLocation, useNavigate } from 'react-router-dom';
import { PageHeader } from '../layout/PageHeader';
import { TableTabs } from '@/components/TableTabsContainer';
import Schedules from './Schedules';
import Webhooks from './Webhooks';

type TriggersTab = 'schedules' | 'webhooks';

export default function Triggers() {
  const location = useLocation();
  const navigate = useNavigate();
  const tab: TriggersTab = location.pathname.endsWith('/webhooks') ? 'webhooks' : 'schedules';

  return (
    <div className="space-y-6">
      <PageHeader title="Triggers">
        <TableTabs
          tabs={[
            { label: 'Schedules', value: 'schedules' },
            { label: 'Webhooks', value: 'webhooks' },
          ]}
          activeTab={tab}
          onTabChange={(value) => navigate(`/triggers/${value}`)}
        />
      </PageHeader>

      {tab === 'schedules' ? <Schedules embedded /> : <Webhooks embedded />}
    </div>
  );
}
