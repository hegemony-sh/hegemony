// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Configuration Exchange — unified admin page (techspec §0).
 *
 * Surfaces YAML import/export, copying flows between organizations, platform
 * export profiles (platform to Git), per-flow Git, and the unified operations
 * history projection in a single shell.
 */
import { useAuth } from '@/auth';
import { Card, CardContent } from '@/components/ui/card';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { PageHeader } from '@/layout/PageHeader';
import { useSearchParams } from 'react-router-dom';

import { FlowGitPanel } from './FlowGitPanel';
import { GitProfilesPanel } from './GitProfilesPanel';
import { OperationsHistory } from './OperationsHistory';
import { TransferPanel } from './TransferPanel';
import { YamlPanel } from './YamlPanel';

export default function SettingsConfigurationExchange() {
  const { hasRole } = useAuth();
  const [searchParams, setSearchParams] = useSearchParams();

  const requestedTab = searchParams.get('tab') ?? 'yaml';
  const activeTab = ['yaml', 'transfer', 'git-profiles', 'flow-git', 'history'].includes(
    requestedTab,
  )
    ? requestedTab
    : 'yaml';

  if (!hasRole('admin')) {
    return (
      <PermissionDenied message="You do not have permission to view Configuration Exchange." />
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader title="Configuration Exchange" backTo={{ label: 'Settings', to: '/settings' }} />

      <p className="text-sm text-muted-foreground">
        Import, export, and review configuration moves between Hegemony and external sources (YAML
        files, Git repositories) in one place.
      </p>

      <Tabs
        value={activeTab}
        onValueChange={(value) => {
          setSearchParams((current) => {
            const next = new URLSearchParams(current);
            if (value === 'yaml') {
              next.delete('tab');
            } else {
              next.set('tab', value);
            }
            return next;
          });
        }}
        className="space-y-4"
      >
        <TabsList aria-label="Configuration Exchange sections">
          <TabsTrigger value="yaml">Platform&lt;&gt;YAML</TabsTrigger>
          <TabsTrigger value="transfer">Org→Org</TabsTrigger>
          <TabsTrigger value="git-profiles">Platform→Git</TabsTrigger>
          <TabsTrigger value="flow-git">Flows&lt;&gt;Git</TabsTrigger>
          <TabsTrigger value="history">Operations History</TabsTrigger>
        </TabsList>

        <TabsContent value="yaml">
          <Card>
            <CardContent className="space-y-4 pt-6">
              <YamlPanel />
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="transfer">
          <Card>
            <CardContent className="space-y-4 pt-6">
              <TransferPanel />
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="git-profiles">
          <Card>
            <CardContent className="pt-6">
              <GitProfilesPanel />
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="flow-git">
          <Card>
            <CardContent className="pt-6">
              <FlowGitPanel />
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="history">
          <Card>
            <CardContent className="pt-6">
              <OperationsHistory />
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>
    </div>
  );
}
