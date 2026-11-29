// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

export interface TableTab {
  label: string;
  value: string;
  count?: number;
}

interface TableTabsProps {
  tabs: TableTab[];
  activeTab: string;
  onTabChange: (value: string) => void;
  className?: string;
}

/**
 * TableTabs - Standardized tab button group for table pages.
 *
 * Features:
 * - Tabs positioned in PageHeader (left of action buttons)
 * - Badge counts on tabs (primary accent color)
 * - Consistent styling matching Schedules pattern
 *
 * Usage:
 * ```tsx
 * <PageHeader title="Devices">
 *   <div className="flex items-center gap-4">
 *     <TableTabs
 *       tabs={[
 *         { label: 'Active', value: 'active', count: devices.length },
 *         { label: 'Deleted', value: 'deleted', count: deletedDevices.length },
 *       ]}
 *       activeTab={activeTab}
 *       onTabChange={setActiveTab}
 *     />
 *     <Button>Create Device</Button>
 *   </div>
 * </PageHeader>
 * ```
 */
export function TableTabs({ tabs, activeTab, onTabChange, className }: TableTabsProps) {
  return (
    <div
      role="tablist"
      className={`inline-flex h-9 items-center justify-center rounded-lg bg-muted p-1 text-muted-foreground ${className || ''}`}
    >
      {tabs.map((tab) => (
        <button
          key={tab.value}
          type="button"
          role="tab"
          id={`tab-${tab.value}`}
          aria-selected={activeTab === tab.value}
          aria-controls={`panel-${tab.value}`}
          onClick={() => onTabChange(tab.value)}
          className={`inline-flex items-center justify-center whitespace-nowrap rounded-md px-3 py-1 text-sm font-medium ring-offset-background transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 ${
            activeTab === tab.value
              ? 'bg-background text-foreground shadow'
              : 'hover:bg-background/50 hover:text-foreground'
          }`}
        >
          {tab.label}
          {tab.count !== undefined && (
            <span className="ml-2 rounded-full bg-primary px-2 py-0.5 text-xs text-primary-foreground font-medium">
              {tab.count}
            </span>
          )}
        </button>
      ))}
    </div>
  );
}
