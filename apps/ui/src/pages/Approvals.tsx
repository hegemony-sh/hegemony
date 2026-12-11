// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Approvals - the queue of runs waiting for a human decision.
 *
 * Pending and historical approvals are separate views: the pending one is the
 * work queue, the historical one is the record. Each row links to the run that
 * raised it, since a decision without the run's context is a guess.
 */

import { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Clock,
  CheckCircle,
  XCircle,
  AlertTriangle,
  ExternalLink,
  Info,
  Signpost,
} from 'lucide-react';
import { overrideExternalApproval, submitApprovalDecisionById } from '../api/client';
import { usePendingApprovalsPage, useAllApprovalsPage, useInvalidateQueries } from '@/lib/queries';
import type { ApprovalListItem, ApprovalStatus } from '../api/contract';
import {
  buildApprovalDecisionRequest,
  chosenOptionLabel,
  type ApprovalDecisionAction,
} from '@/lib/approvalDecision';
import { badgeToneClass } from '../lib/badge-tones';
import { serverNow } from '../lib/serverClock';
import {
  DataTable,
  hasActiveTableFilters,
  selectFilterValues,
  textFilterValue,
  type Column,
  type ColumnFilterOption,
  type SortState,
  type TableFilterState,
} from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { PageHeader } from '../layout/PageHeader';
import {
  ApprovalDialog,
  externalApprovalFields,
  type ApprovalData,
} from '@/components/ApprovalDialog';
import { ExternalApprovalBadge } from '@/components/ExternalApprovalBadge';
import { Button } from '@/components/ui/button';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';
import { Card, CardContent } from '@/components/ui/card';
import { TableTabs } from '../components/TableTabsContainer';

// Format date with relative time for recent dates
function formatDate(dateStr: string): string {
  const date = new Date(dateStr);
  const diff = serverNow() - date.getTime();
  const seconds = Math.floor(diff / 1000);
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);

  if (seconds < 60) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  if (hours < 24) return `${hours}h ago`;
  return date.toLocaleString();
}

// Calculate remaining timeout
function getRemainingTimeout(approval: ApprovalListItem): string | null {
  if (approval.status !== 'PENDING' || !approval.timeout_seconds) return null;

  const requestedAt = new Date(approval.requested_at).getTime();
  const expiresAt = requestedAt + approval.timeout_seconds * 1000;
  const now = serverNow();
  const remaining = Math.floor((expiresAt - now) / 1000);

  if (remaining <= 0) return 'Expired';
  if (remaining < 60) return `${remaining}s`;
  if (remaining < 3600) return `${Math.floor(remaining / 60)}m`;
  if (remaining < 86400)
    return `${Math.floor(remaining / 3600)}h ${Math.floor((remaining % 3600) / 60)}m`;
  return `${Math.floor(remaining / 86400)}d`;
}

// Status icon component with tooltip
function ApprovalStatusIcon({
  status,
  comment,
  decidedBy,
  chosenLabel,
}: {
  status: ApprovalStatus;
  comment?: string | null;
  decidedBy?: string | null;
  chosenLabel?: string | null;
}) {
  const getTooltipContent = () => {
    let statusText = '';
    switch (status) {
      case 'PENDING':
        statusText = 'Waiting for a decision';
        break;
      case 'APPROVED':
        statusText = 'Approved';
        break;
      case 'REJECTED':
        statusText = 'Rejected';
        break;
      case 'DECIDED':
        statusText = chosenLabel ? `Decided: ${chosenLabel}` : 'Decided';
        break;
      case 'EXPIRED':
        statusText = 'Expired (timed out)';
        break;
      case 'CANCELLED':
        statusText = 'Cancelled';
        break;
      default:
        statusText = status;
    }

    const parts = [statusText];
    if (decidedBy) parts.push(`by ${decidedBy}`);
    if (comment) parts.push(`"${comment}"`);
    return parts.join(' ');
  };

  const getIcon = () => {
    switch (status) {
      case 'PENDING':
        return <Clock className="h-4 w-4 text-warning" />;
      case 'APPROVED':
        return <CheckCircle className="h-4 w-4 text-success" />;
      case 'REJECTED':
        return <XCircle className="h-4 w-4 text-destructive" />;
      case 'DECIDED':
        return <Signpost className="h-4 w-4 text-info" />;
      case 'EXPIRED':
        return <AlertTriangle className="h-4 w-4 text-muted-foreground" />;
      case 'CANCELLED':
        return <XCircle className="h-4 w-4 text-muted-foreground" />;
      default:
        return null;
    }
  };

  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="cursor-help">{getIcon()}</span>
        </TooltipTrigger>
        <TooltipContent>
          <p>{getTooltipContent()}</p>
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

const APPROVAL_STATUS_FILTER_OPTIONS: ColumnFilterOption[] = [
  { value: 'PENDING', label: 'Pending' },
  { value: 'APPROVED', label: 'Approved' },
  { value: 'REJECTED', label: 'Rejected' },
  { value: 'DECIDED', label: 'Decided' },
  { value: 'EXPIRED', label: 'Expired' },
  { value: 'CANCELLED', label: 'Cancelled' },
];

export default function Approvals() {
  const navigate = useNavigate();
  const [activeTab, setActiveTab] = useState<'pending' | 'all'>('pending');
  const [error, setError] = useState<string | null>(null);
  const [pendingPage, setPendingPage] = useState(1);
  const [pendingPerPage, setPendingPerPage] = useState(10);
  const [allPage, setAllPage] = useState(1);
  const [allPerPage, setAllPerPage] = useState(10);
  const [pendingSort, setPendingSort] = useState<SortState>({
    columnId: 'requested_at',
    direction: 'asc',
  });
  const [allSort, setAllSort] = useState<SortState>({
    columnId: 'requested_at',
    direction: 'desc',
  });
  const [pendingFilters, setPendingFilters] = useState<TableFilterState>({});
  const [allFilters, setAllFilters] = useState<TableFilterState>({});

  // Decision dialog
  const [selectedApproval, setSelectedApproval] = useState<ApprovalListItem | null>(null);
  const [approvalDialogMode, setApprovalDialogMode] = useState<'decision' | 'details'>('decision');

  // React Query hooks - automatic caching, deduplication, and smart polling
  const {
    data: pendingApprovalsPage,
    isLoading: pendingLoading,
    error: pendingError,
  } = usePendingApprovalsPage({
    page: pendingPage,
    perPage: pendingPerPage,
    sortBy:
      (pendingSort.columnId as
        | 'requested_at'
        | 'decided_at'
        | 'status'
        | 'title'
        | 'run_name'
        | 'flow_name'
        | null) ?? undefined,
    sortDir: pendingSort.direction,
    statusText: textFilterValue(pendingFilters, 'status'),
    title: textFilterValue(pendingFilters, 'title'),
    runName: textFilterValue(pendingFilters, 'run_name'),
    flowName: textFilterValue(pendingFilters, 'flow_name'),
  });
  const {
    data: allApprovalsPage,
    isLoading: allLoading,
    error: allError,
  } = useAllApprovalsPage({
    page: allPage,
    perPage: allPerPage,
    sortBy:
      (allSort.columnId as
        | 'requested_at'
        | 'decided_at'
        | 'status'
        | 'title'
        | 'run_name'
        | 'flow_name'
        | null) ?? undefined,
    sortDir: allSort.direction,
    statuses: selectFilterValues(allFilters, 'status'),
    title: textFilterValue(allFilters, 'title'),
    runName: textFilterValue(allFilters, 'run_name'),
  });
  const { invalidateApprovals } = useInvalidateQueries();

  const pendingApprovals = pendingApprovalsPage?.items ?? [];
  const pendingTotal = pendingApprovalsPage?.total ?? 0;
  const allApprovals = allApprovalsPage?.items ?? [];
  const allTotal = allApprovalsPage?.total ?? 0;

  const loading = pendingLoading || allLoading;

  // Set error from queries (clear error when queries recover)
  useEffect(() => {
    const queryError = pendingError || allError;
    if (queryError) {
      setError(queryError instanceof Error ? queryError.message : 'Failed to load approvals');
    } else {
      setError(null);
    }
  }, [pendingError, allError]);

  const handleDecision = async (
    decision: ApprovalDecisionAction,
    comment?: string,
    option?: string,
  ) => {
    if (!selectedApproval) return;

    await submitApprovalDecisionById(
      selectedApproval.id,
      buildApprovalDecisionRequest(decision, comment, option),
    );
    setSelectedApproval(null);
    invalidateApprovals();
  };

  // An admin deciding an external approval here instead of in its system.
  const handleOverride = async (
    decision: ApprovalDecisionAction,
    comment: string,
    option?: string,
  ) => {
    if (!selectedApproval) return;

    await overrideExternalApproval(
      selectedApproval.id,
      buildApprovalDecisionRequest(decision, comment, option),
    );
    setSelectedApproval(null);
    invalidateApprovals();
  };

  const openDecisionDialog = (approval: ApprovalListItem) => {
    setApprovalDialogMode('decision');
    setSelectedApproval(approval);
  };

  const openDetailsDialog = (approval: ApprovalListItem) => {
    setApprovalDialogMode('details');
    setSelectedApproval(approval);
  };

  // Convert ApprovalListItem to ApprovalData for the dialog
  // The open dialog follows the polled lists, so an external approval's ticket,
  // last check and error update while it is open; the clicked row is the
  // fallback when the approval has left the page shown.
  const liveApproval = selectedApproval
    ? ([...(pendingApprovalsPage?.items ?? []), ...(allApprovalsPage?.items ?? [])].find(
        (approval) => approval.id === selectedApproval.id,
      ) ?? selectedApproval)
    : null;
  const approvalDialogData: ApprovalData | null = liveApproval
    ? {
        id: liveApproval.id,
        title: liveApproval.title,
        message: liveApproval.message,
        run_id: liveApproval.run_id,
        run_name: liveApproval.run_name,
        flow_name: liveApproval.flow_name,
        timeout_seconds: liveApproval.timeout_seconds,
        requested_at: liveApproval.requested_at,
        status: liveApproval.status,
        decided_at: liveApproval.decided_at,
        decided_by: liveApproval.decided_by,
        decision_comment: liveApproval.decision_comment,
        kind: liveApproval.kind,
        options: liveApproval.options,
        chosen_option: liveApproval.chosen_option,
        ...externalApprovalFields(liveApproval),
      }
    : null;

  const pendingColumns: Column<ApprovalListItem>[] = [
    {
      id: 'status',
      header: 'Status',
      accessor: (approval) => (
        <div className="flex items-center gap-2">
          <ApprovalStatusIcon
            status={approval.status}
            comment={approval.decision_comment}
            decidedBy={approval.decided_by}
          />
          <span className="capitalize text-warning">{approval.status.toLowerCase()}</span>
        </div>
      ),
      sortValue: (approval) => approval.status,
      filterValue: (approval) => approval.status,
    },
    {
      id: 'title',
      header: 'Title',
      accessor: (approval) => (
        <div className="flex flex-col gap-1">
          <ApprovalTitle approval={approval} />
          {approval.message && (
            <span className="text-sm text-muted-foreground line-clamp-1">{approval.message}</span>
          )}
        </div>
      ),
      sortValue: (approval) => approval.title,
      filterValue: (approval) => `${approval.title} ${approval.message || ''}`.trim(),
    },
    {
      id: 'run_name',
      header: 'Run',
      accessor: (approval) => (
        <button
          onClick={(e) => {
            e.stopPropagation();
            navigate(`/runs/${approval.run_id}`);
          }}
          className="flex items-center gap-1 text-primary hover:underline"
        >
          {approval.run_name || approval.run_id.slice(0, 8)}
          <ExternalLink className="h-3 w-3" />
        </button>
      ),
      sortValue: (approval) => approval.run_name || approval.run_id,
      filterValue: (approval) => approval.run_name || approval.run_id,
    },
    {
      id: 'flow_name',
      header: 'Flow',
      accessor: (approval) => approval.flow_name || '-',
      sortValue: (approval) => approval.flow_name || '',
      filterValue: (approval) => approval.flow_name || '',
    },
    {
      id: 'requested_at',
      header: 'Requested',
      accessor: (approval) => formatDate(approval.requested_at),
      sortValue: (approval) => approval.requested_at,
      filterValue: (approval) => approval.requested_at,
      filterable: false,
    },
    {
      id: 'timeout',
      header: 'Timeout',
      accessor: (approval) => {
        const remaining = getRemainingTimeout(approval);
        if (!remaining) return '-';
        const isUrgent =
          remaining === 'Expired' || (remaining.endsWith('m') && parseInt(remaining) < 10);
        return (
          <span className={isUrgent ? 'text-destructive font-medium' : 'text-muted-foreground'}>
            {remaining}
          </span>
        );
      },
      sortValue: (approval) => approval.timeout_seconds || 0,
      filterValue: (approval) => String(approval.timeout_seconds || ''),
      sortable: false,
      filterable: false,
    },
    {
      header: 'Actions',
      accessor: (approval) => (
        <div className="flex gap-2">
          <Button
            size="sm"
            variant="default"
            onClick={(e) => {
              e.stopPropagation();
              openDecisionDialog(approval);
            }}
          >
            {approval.kind === 'decision' ? 'Decide' : 'Review'}
          </Button>
        </div>
      ),
      sortable: false,
      filterable: false,
    },
  ];

  const allColumns: Column<ApprovalListItem>[] = [
    {
      id: 'status',
      header: 'Status',
      accessor: (approval) => {
        const statusColors: Record<ApprovalStatus, string> = {
          PENDING: 'text-warning',
          APPROVED: 'text-success',
          REJECTED: 'text-destructive',
          DECIDED: 'text-info',
          EXPIRED: 'text-muted-foreground',
          CANCELLED: 'text-muted-foreground',
        };
        const chosenLabel = chosenOptionLabel(approval);
        return (
          <div className="flex items-center gap-2">
            <ApprovalStatusIcon
              status={approval.status}
              comment={approval.decision_comment}
              decidedBy={approval.decided_by}
              chosenLabel={chosenLabel}
            />
            <span className={`capitalize ${statusColors[approval.status] || ''}`}>
              {approval.status.toLowerCase()}
            </span>
            {chosenLabel && (
              <span className="text-sm text-muted-foreground">&middot; {chosenLabel}</span>
            )}
          </div>
        );
      },
      sortValue: (approval) => approval.status,
      filterValue: (approval) => approval.status,
      filterType: 'select',
      filterOptions: APPROVAL_STATUS_FILTER_OPTIONS,
    },
    {
      id: 'title',
      header: 'Title',
      accessor: (approval) => <ApprovalTitle approval={approval} />,
      sortValue: (approval) => approval.title,
      filterValue: (approval) => approval.title,
    },
    {
      id: 'run_name',
      header: 'Run',
      accessor: (approval) => (
        <button
          onClick={(e) => {
            e.stopPropagation();
            navigate(`/runs/${approval.run_id}`);
          }}
          className="flex items-center gap-1 text-primary hover:underline"
        >
          {approval.run_name || approval.run_id.slice(0, 8)}
          <ExternalLink className="h-3 w-3" />
        </button>
      ),
      sortValue: (approval) => approval.run_name || approval.run_id,
      filterValue: (approval) => approval.run_name || approval.run_id,
    },
    {
      id: 'requested_at',
      header: 'Requested',
      accessor: (approval) => formatDate(approval.requested_at),
      sortValue: (approval) => approval.requested_at,
      filterValue: (approval) => approval.requested_at,
      filterable: false,
    },
    {
      id: 'decided_at',
      header: 'Decided',
      accessor: (approval) => {
        if (!approval.decided_at) return '-';
        return (
          <div className="flex flex-col">
            <span>{formatDate(approval.decided_at)}</span>
            {approval.decided_by && (
              <span className="text-xs text-muted-foreground">by {approval.decided_by}</span>
            )}
          </div>
        );
      },
      sortValue: (approval) => approval.decided_at || '',
      filterValue: (approval) => approval.decided_at || '',
      filterable: false,
    },
    {
      header: 'Actions',
      accessor: (approval) => (
        <Button
          size="sm"
          variant="outline"
          onClick={(e) => {
            e.stopPropagation();
            openDetailsDialog(approval);
          }}
        >
          <Info className="h-4 w-4 mr-2" />
          Details
        </Button>
      ),
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div className="space-y-6">
      <PageHeader title="Approvals">
        <div className="flex items-center gap-4">
          {(pendingTotal > 0 || allTotal > 0) && (
            <TableTabs
              tabs={[
                { label: 'Pending', value: 'pending', count: pendingTotal },
                { label: 'All Approvals', value: 'all', count: allTotal },
              ]}
              activeTab={activeTab}
              onTabChange={(v) => setActiveTab(v as 'pending' | 'all')}
            />
          )}
        </div>
      </PageHeader>

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {activeTab === 'pending' && (
            <>
              {loading ? (
                <div className="text-muted-foreground">Loading...</div>
              ) : pendingTotal === 0 && !hasActiveTableFilters(pendingFilters) ? (
                <EmptyState
                  icon={<CheckCircle className="h-12 w-12 text-success" />}
                  title="No pending approvals"
                  description="All workflow approvals have been handled. New approval requests will appear here."
                />
              ) : (
                <DataTable
                  data={pendingApprovals}
                  columns={pendingColumns}
                  keyAccessor="id"
                  onRowClick={openDecisionDialog}
                  emptyMessage="No approvals match the current filters."
                  remoteOperations
                  sortState={pendingSort}
                  onSortStateChange={(next) => {
                    setPendingSort(next);
                    setPendingPage(1);
                  }}
                  filterState={pendingFilters}
                  onFilterStateChange={(next) => {
                    setPendingFilters(next);
                    setPendingPage(1);
                  }}
                  pagination={{
                    currentPage: pendingPage,
                    pageSize: pendingPerPage,
                    total: pendingTotal,
                    onPageChange: setPendingPage,
                    onPageSizeChange: (size) => {
                      setPendingPerPage(size);
                      setPendingPage(1);
                    },
                  }}
                />
              )}
            </>
          )}

          {activeTab === 'all' && (
            <>
              {loading ? (
                <div className="text-muted-foreground">Loading...</div>
              ) : allTotal === 0 && !hasActiveTableFilters(allFilters) ? (
                <EmptyState
                  icon={<Clock className="h-12 w-12" />}
                  title="No approvals yet"
                  description="Approval requests from workflows will appear here."
                />
              ) : (
                <DataTable
                  data={allApprovals}
                  columns={allColumns}
                  keyAccessor="id"
                  onRowClick={openDetailsDialog}
                  emptyMessage="No approvals match the current filters."
                  remoteOperations
                  sortState={allSort}
                  onSortStateChange={(next) => {
                    setAllSort(next);
                    setAllPage(1);
                  }}
                  filterState={allFilters}
                  onFilterStateChange={(next) => {
                    setAllFilters(next);
                    setAllPage(1);
                  }}
                  pagination={{
                    currentPage: allPage,
                    pageSize: allPerPage,
                    total: allTotal,
                    onPageChange: setAllPage,
                    onPageSizeChange: (size) => {
                      setAllPerPage(size);
                      setAllPage(1);
                    },
                  }}
                />
              )}
            </>
          )}
        </CardContent>
      </Card>

      {/* Approval Review Dialog */}
      <ApprovalDialog
        approval={approvalDialogData}
        open={!!selectedApproval}
        onOpenChange={(open) => !open && setSelectedApproval(null)}
        onDecision={handleDecision}
        onOverride={handleOverride}
        readOnly={approvalDialogMode === 'details'}
      />
    </div>
  );
}

/** An approval's title with its Decision and external-system badges, in both tabs. */
function ApprovalTitle({ approval }: { approval: ApprovalListItem }) {
  return (
    <span className="font-medium">
      {approval.title}
      {approval.kind === 'decision' && (
        <span
          className={`ml-2 rounded border px-1.5 py-0.5 text-[10px] font-normal uppercase tracking-wide ${badgeToneClass('sky')}`}
        >
          Decision
        </span>
      )}
      {approval.source === 'external' && (
        <span className="ml-2 align-middle">
          <ExternalApprovalBadge
            provider={approval.external_provider}
            reference={approval.external_ref}
          />
        </span>
      )}
    </span>
  );
}
