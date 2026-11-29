// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared status utilities for consistent status display across components
 */
import {
  CheckCircle,
  AlertCircle,
  Loader2,
  Circle,
  Ban,
  Pause,
  Clock,
  CalendarClock,
  Search,
  Zap,
  Rocket,
  RefreshCw,
  FileText,
  XCircle,
  BarChart3,
  Bell,
  Wifi,
  Plug,
  Globe,
  Lock,
  Terminal,
  Radio,
} from 'lucide-react';

/**
 * Get CSS class for run/step status styling
 */
export function getStatusClass(status: string): string {
  const normalizedStatus = status.toLowerCase();
  switch (normalizedStatus) {
    case 'success':
    case 'completed':
    case 'stopped':
      return 'status-success';
    case 'failed':
      return 'status-failed';
    case 'running':
      return 'status-running';
    case 'pending':
      return 'status-pending';
    case 'skipped':
      return 'status-skipped';
    case 'cancelled':
      return 'status-cancelled';
    case 'paused':
    case 'waiting_approval':
      return 'status-paused';
    default:
      return '';
  }
}

/**
 * Get icon component for run/step status
 */
export function getStatusIcon(status: string): React.ReactNode {
  switch (status.toUpperCase()) {
    case 'SUCCESS':
      return <CheckCircle className="h-4 w-4 text-green-500" />;
    case 'FAILED':
      return <AlertCircle className="h-4 w-4 text-red-500" />;
    case 'RUNNING':
      return <Loader2 className="h-4 w-4 text-blue-500 animate-spin" />;
    case 'PENDING':
      return <Circle className="h-4 w-4 text-yellow-500" />;
    case 'SKIPPED':
    case 'CANCELLED':
      return <Ban className="h-4 w-4 text-gray-400" />;
    case 'PAUSED':
      return <Pause className="h-4 w-4 text-yellow-500" />;
    case 'WAITING_APPROVAL':
      return <Clock className="h-4 w-4 text-amber-500" />;
    case 'WAITING_WINDOW':
      return <CalendarClock className="h-4 w-4 text-info" />;
    default:
      return <Circle className="h-4 w-4 text-gray-400" />;
  }
}

/**
 * Get icon component for step kind
 */
export function getKindIcon(kind: string): React.ReactNode {
  switch (kind) {
    case 'CHECK':
      return <Search className="h-4 w-4" />;
    case 'ACTION':
      return <Zap className="h-4 w-4" />;
    case 'EXECUTE':
      return <Rocket className="h-4 w-4" />;
    case 'WAIT':
      return <Clock className="h-4 w-4" />;
    default:
      return <Circle className="h-4 w-4" />;
  }
}

/**
 * Get icon component for event kind
 */
export function getEventIcon(kind: string): React.ReactNode {
  switch (kind) {
    case 'stage_change':
      return <RefreshCw className="h-4 w-4 text-blue-500" />;
    case 'log':
      return <FileText className="h-4 w-4 text-muted-foreground" />;
    case 'error':
      return <XCircle className="h-4 w-4 text-red-500" />;
    case 'metric':
      return <BarChart3 className="h-4 w-4 text-purple-500" />;
    case 'notification':
      return <Bell className="h-4 w-4 text-amber-500" />;
    default:
      return <Circle className="h-4 w-4 text-muted-foreground" />;
  }
}

/**
 * Get icon component for check type
 */
export function getCheckIcon(checkId: string): React.ReactNode {
  switch (checkId) {
    case 'icmp_ping':
      return <Wifi className="h-4 w-4" />;
    case 'tcp_connect':
      return <Plug className="h-4 w-4" />;
    case 'dns_resolve':
      return <Globe className="h-4 w-4" />;
    case 'http_health':
      return <Globe className="h-4 w-4" />;
    case 'tls_handshake':
      return <Lock className="h-4 w-4" />;
    case 'ssh_banner':
      return <Terminal className="h-4 w-4" />;
    default:
      return <Radio className="h-4 w-4" />;
  }
}
