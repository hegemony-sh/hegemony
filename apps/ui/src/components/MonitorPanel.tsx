// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Monitor Panel Component
 *
 * Displays connectivity monitor data with real-time updates via SSE.
 * Shows monitor status, targets, and sample metrics with charts.
 */

import { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { listRunMonitors, getMonitorSamples, createMonitorStreamWithAuth } from '../api/client';
import type { Monitor, MonitorSample, MonitorSampleMetrics, Device } from '../api/contract';
import { Radio, ChevronDown, ChevronRight, Download } from 'lucide-react';
import {
  LineChart,
  Line,
  XAxis,
  YAxis,
  Tooltip,
  Legend,
  ResponsiveContainer,
  CartesianGrid,
} from 'recharts';
import { formatTime } from '../lib/formatters';
import { getStatusClass } from '../lib/status-utils';
import './MonitorPanel.css';

interface MonitorPanelProps {
  runId: string;
  isRunning: boolean;
  devices: Device[];
  stepRuns?: Array<{ id: string; step_id: string; name: string }>;
}

function getMetricDisplay(metrics: MonitorSampleMetrics, checkId: string): string {
  if (checkId === 'icmp_ping' && metrics.rtt_ms !== undefined) {
    return `${metrics.rtt_ms.toFixed(1)}ms`;
  }
  if (checkId === 'tcp_connect' && metrics.connect_ms !== undefined) {
    return `${metrics.connect_ms.toFixed(1)}ms`;
  }
  // Fallback to first numeric metric
  for (const [key, value] of Object.entries(metrics)) {
    if (typeof value === 'number' && key.endsWith('_ms')) {
      return `${value.toFixed(1)}ms`;
    }
  }
  return '-';
}

// Metric series configuration
const METRIC_SERIES = [
  { key: 'rtt_ms', name: 'RTT', color: '#8884d8', unit: 'ms' },
  { key: 'connect_ms', name: 'Connect', color: '#82ca9d', unit: 'ms' },
  { key: 'jitter_ms', name: 'Jitter', color: '#ffc658', unit: 'ms' },
  { key: 'packet_loss_pct', name: 'Packet Loss', color: '#ff7c7c', unit: '%' },
] as const;

type MetricKey = (typeof METRIC_SERIES)[number]['key'];

interface ChartDataPoint {
  time: string;
  timestamp: number;
  ok: boolean;
  error_kind?: string;
  rtt_ms?: number;
  connect_ms?: number;
  jitter_ms?: number;
  packet_loss_pct?: number;
}

// Color palette for multiple targets
const TARGET_COLORS = [
  '#8884d8',
  '#82ca9d',
  '#ffc658',
  '#ff7c7c',
  '#a4de6c',
  '#d0ed57',
  '#83a6ed',
  '#8dd1e1',
];

interface MetricsChartProps {
  samples: MonitorSample[];
  getTargetLabel?: (targetId: string) => string;
}

// Single target chart component
function SingleTargetChart({
  samples,
  targetLabel,
  colorIndex,
  visibleSeries,
}: {
  samples: MonitorSample[];
  targetLabel: string;
  colorIndex: number;
  visibleSeries: Set<MetricKey>;
}) {
  const chartData = useMemo((): ChartDataPoint[] => {
    return samples.map((s) => {
      const metrics = s.metrics_json as MonitorSampleMetrics | undefined;
      // Don't include timing metrics for failed samples - they represent timeout duration, not success
      const isSuccess = s.ok;
      return {
        time: formatTime(s.ts),
        timestamp: new Date(s.ts).getTime(),
        ok: isSuccess,
        error_kind: s.error_kind ?? undefined,
        rtt_ms: isSuccess ? metrics?.rtt_ms : undefined,
        connect_ms: isSuccess ? metrics?.connect_ms : undefined,
        jitter_ms: isSuccess ? metrics?.jitter_ms : undefined,
        packet_loss_pct: metrics?.packet_loss_pct, // Always show packet loss
      };
    });
  }, [samples]);

  const availableMetrics = useMemo(() => {
    const available = new Set<MetricKey>();
    for (const sample of samples) {
      const metrics = sample.metrics_json as MonitorSampleMetrics | undefined;
      if (metrics?.rtt_ms !== undefined) available.add('rtt_ms');
      if (metrics?.connect_ms !== undefined) available.add('connect_ms');
      if (metrics?.jitter_ms !== undefined) available.add('jitter_ms');
      if (metrics?.packet_loss_pct !== undefined) available.add('packet_loss_pct');
    }
    return available;
  }, [samples]);

  if (chartData.length < 2) return null;

  const baseColor = TARGET_COLORS[colorIndex % TARGET_COLORS.length];
  const failureCount = chartData.filter((d) => !d.ok).length;
  const successCount = chartData.length - failureCount;

  return (
    <div className="target-chart">
      <div className="target-chart-header">
        <span className="target-indicator" style={{ backgroundColor: baseColor }} />
        <span className="target-label">{targetLabel}</span>
        <span className="sample-count">
          ({successCount} ok
          {failureCount > 0 && <span className="failure-count">, {failureCount} failed</span>})
        </span>
      </div>
      <ResponsiveContainer width="100%" height={120}>
        <LineChart data={chartData} margin={{ top: 5, right: 20, left: 0, bottom: 5 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border-color)" />
          <XAxis dataKey="time" stroke="var(--text-muted)" fontSize={10} tickLine={false} hide />
          <YAxis stroke="var(--text-muted)" fontSize={10} tickLine={false} width={40} />
          <Tooltip
            contentStyle={{
              backgroundColor: 'var(--bg-secondary)',
              border: '1px solid var(--border-color)',
              borderRadius: '6px',
              fontSize: '0.8rem',
            }}
            labelStyle={{ color: 'var(--text-muted)' }}
            formatter={(
              value: number | string,
              name: string,
              props: { payload?: ChartDataPoint },
            ) => {
              if (name === 'failure') {
                return [props.payload?.error_kind || 'failed', 'Status'];
              }
              const series = METRIC_SERIES.find((s) => s.key === name);
              return [`${Number(value).toFixed(2)}${series?.unit || ''}`, series?.name || name];
            }}
          />
          {METRIC_SERIES.filter((s) => availableMetrics.has(s.key) && visibleSeries.has(s.key)).map(
            (series) => (
              <Line
                key={series.key}
                type="monotone"
                dataKey={series.key}
                name={series.key}
                stroke={series.color}
                strokeWidth={1.5}
                dot={false}
                activeDot={{ r: 3 }}
                connectNulls
              />
            ),
          )}
          {/* Show failure markers at the bottom of the chart */}
          <Line
            type="monotone"
            dataKey={(d: ChartDataPoint) => (!d.ok ? 0 : undefined)}
            name="failure"
            stroke="transparent"
            dot={(props: {
              cx?: number;
              cy?: number;
              payload?: ChartDataPoint;
              index?: number;
            }) => {
              if (!props.payload || props.payload.ok) return <></>;
              return (
                <circle
                  key={`failure-dot-${props.index ?? props.cx}`}
                  cx={props.cx}
                  cy={props.cy}
                  r={4}
                  fill="#ff4444"
                  stroke="#cc0000"
                  strokeWidth={1}
                />
              );
            }}
            activeDot={{ r: 5, fill: '#ff4444' }}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

// Metrics chart component using recharts - shows per-target graphs when multiple targets
function MetricsChart({ samples, getTargetLabel }: MetricsChartProps) {
  // Group samples by target
  const samplesByTarget = useMemo(() => {
    const grouped: Record<string, MonitorSample[]> = {};
    for (const sample of samples) {
      const targetId = sample.target_instance_id;
      if (!grouped[targetId]) grouped[targetId] = [];
      grouped[targetId].push(sample);
    }
    return grouped;
  }, [samples]);

  const targetIds = Object.keys(samplesByTarget);
  const hasMultipleTargets = targetIds.length > 1;

  // Determine which metrics have data (across all samples)
  const availableMetrics = useMemo(() => {
    const available = new Set<MetricKey>();
    for (const sample of samples) {
      const metrics = sample.metrics_json as MonitorSampleMetrics | undefined;
      if (metrics?.rtt_ms !== undefined) available.add('rtt_ms');
      if (metrics?.connect_ms !== undefined) available.add('connect_ms');
      if (metrics?.jitter_ms !== undefined) available.add('jitter_ms');
      if (metrics?.packet_loss_pct !== undefined) available.add('packet_loss_pct');
    }
    return available;
  }, [samples]);

  // Default to showing ALL available metrics
  const [visibleSeries, setVisibleSeries] = useState<Set<MetricKey> | null>(null);

  // Initialize visible series to all available metrics when data arrives
  const effectiveVisibleSeries = useMemo(() => {
    if (visibleSeries !== null) return visibleSeries;
    return availableMetrics;
  }, [visibleSeries, availableMetrics]);

  // Transform samples to chart data (for single/combined view)
  const chartData = useMemo((): ChartDataPoint[] => {
    return samples.map((s) => {
      // Cast metrics_json to typed structure for safe access
      const metrics = s.metrics_json as MonitorSampleMetrics | undefined;
      // Don't include timing metrics for failed samples - they represent timeout duration, not success
      const isSuccess = s.ok;
      return {
        time: formatTime(s.ts),
        timestamp: new Date(s.ts).getTime(),
        ok: isSuccess,
        error_kind: s.error_kind ?? undefined,
        rtt_ms: isSuccess ? metrics?.rtt_ms : undefined,
        connect_ms: isSuccess ? metrics?.connect_ms : undefined,
        jitter_ms: isSuccess ? metrics?.jitter_ms : undefined,
        packet_loss_pct: metrics?.packet_loss_pct, // Always show packet loss
      };
    });
  }, [samples]);

  const toggleSeries = (key: MetricKey) => {
    setVisibleSeries((prev) => {
      // If null (using defaults), start from available metrics
      const current = prev ?? new Set(availableMetrics);
      const next = new Set(current);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  };

  if (samples.length < 2) {
    return (
      <div className="metrics-chart-empty">
        <span>Collecting samples...</span>
      </div>
    );
  }

  // For multiple targets, show separate charts per target
  if (hasMultipleTargets) {
    return (
      <div className="metrics-chart multi-target">
        <div className="chart-header">
          <h5>Metrics by Target</h5>
          <div className="series-toggles">
            {METRIC_SERIES.filter((s) => availableMetrics.has(s.key)).map((series) => (
              <button
                key={series.key}
                className={`series-toggle ${effectiveVisibleSeries.has(series.key) ? 'active' : ''}`}
                style={
                  {
                    '--series-color': series.color,
                    borderColor: effectiveVisibleSeries.has(series.key) ? series.color : undefined,
                  } as React.CSSProperties
                }
                onClick={() => toggleSeries(series.key)}
              >
                <span className="toggle-dot" style={{ backgroundColor: series.color }} />
                {series.name}
              </button>
            ))}
          </div>
        </div>
        <div className="target-charts-grid">
          {targetIds.map((targetId, idx) => (
            <SingleTargetChart
              key={targetId}
              samples={samplesByTarget[targetId]}
              targetLabel={getTargetLabel?.(targetId) || targetId.slice(0, 12)}
              colorIndex={idx}
              visibleSeries={effectiveVisibleSeries}
            />
          ))}
        </div>
      </div>
    );
  }

  // Single target - show combined chart
  return (
    <div className="metrics-chart">
      <div className="chart-header">
        <h5>Metrics Over Time</h5>
        <div className="series-toggles">
          {METRIC_SERIES.filter((s) => availableMetrics.has(s.key)).map((series) => (
            <button
              key={series.key}
              className={`series-toggle ${effectiveVisibleSeries.has(series.key) ? 'active' : ''}`}
              style={
                {
                  '--series-color': series.color,
                  borderColor: effectiveVisibleSeries.has(series.key) ? series.color : undefined,
                } as React.CSSProperties
              }
              onClick={() => toggleSeries(series.key)}
            >
              <span className="toggle-dot" style={{ backgroundColor: series.color }} />
              {series.name}
            </button>
          ))}
        </div>
      </div>
      <ResponsiveContainer width="100%" height={200}>
        <LineChart data={chartData} margin={{ top: 10, right: 30, left: 0, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border-color)" />
          <XAxis
            dataKey="time"
            stroke="var(--text-muted)"
            fontSize={11}
            tickLine={false}
            interval="preserveStartEnd"
          />
          <YAxis stroke="var(--text-muted)" fontSize={11} tickLine={false} width={45} />
          <Tooltip
            contentStyle={{
              backgroundColor: 'var(--bg-secondary)',
              border: '1px solid var(--border-color)',
              borderRadius: '6px',
              fontSize: '0.85rem',
            }}
            labelStyle={{ color: 'var(--text-muted)' }}
            formatter={(value: number, name: string) => {
              const series = METRIC_SERIES.find((s) => s.key === name);
              return [`${value.toFixed(2)}${series?.unit || ''}`, series?.name || name];
            }}
          />
          <Legend />
          {METRIC_SERIES.filter(
            (s) => effectiveVisibleSeries.has(s.key) && availableMetrics.has(s.key),
          ).map((series) => (
            <Line
              key={series.key}
              type="monotone"
              dataKey={series.key}
              name={series.key}
              stroke={series.color}
              strokeWidth={2}
              dot={false}
              activeDot={{ r: 4 }}
              connectNulls
            />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export function MonitorPanel({ runId, isRunning, devices, stepRuns = [] }: MonitorPanelProps) {
  const [monitors, setMonitors] = useState<Monitor[]>([]);
  // The selected monitor by database id: the passes of a monitor step in a
  // loop are separate monitors that share the step's monitor_id.
  const [selectedMonitorId, setSelectedMonitorId] = useState<string | null>(null);
  const [samples, setSamples] = useState<MonitorSample[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [streamConnected, setStreamConnected] = useState(false);
  const [samplesExpanded, setSamplesExpanded] = useState(false);
  const eventSourceRef = useRef<EventSource | null>(null);

  // Get monitor display name from the step run that started it (each pass of
  // a loop has its own), else its step, else the monitor_id
  const getMonitorName = useCallback(
    (monitor: Monitor): string => {
      const stepRun =
        stepRuns.find((s) => s.id === monitor.step_run_id) ??
        stepRuns.find((s) => s.step_id === monitor.step_id);
      return stepRun?.name || monitor.monitor_id;
    },
    [stepRuns],
  );

  const getDeviceName = useCallback(
    (deviceId: string | null): string => {
      if (!deviceId) return '-';
      const device = devices.find((d) => d.id === deviceId);
      return device?.name || deviceId.slice(0, 8);
    },
    [devices],
  );

  // Load monitors
  const loadMonitors = useCallback(async () => {
    try {
      const response = await listRunMonitors(runId);
      setMonitors(response.monitors);
      // Auto-select first monitor if none selected
      if (!selectedMonitorId && response.monitors.length > 0) {
        setSelectedMonitorId(response.monitors[0].id);
      }
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load monitors');
    } finally {
      setLoading(false);
    }
  }, [runId, selectedMonitorId]);

  const selectedMonitorData = monitors.find((m) => m.id === selectedMonitorId);
  // Samples and the live stream are asked for by monitor_id, which the passes
  // of a loop share: they show every pass's samples.
  const selectedMonitorKey = selectedMonitorData?.monitor_id ?? null;

  // Load samples for selected monitor
  const loadSamples = useCallback(async () => {
    if (!selectedMonitorKey) return;
    try {
      const response = await getMonitorSamples(runId, selectedMonitorKey, { limit: 200 });
      // Reverse to show oldest first for charting
      setSamples(response.samples.reverse());
    } catch (err) {
      console.error('Failed to load samples:', err);
    }
  }, [runId, selectedMonitorKey]);

  // Initial load
  useEffect(() => {
    loadMonitors();
  }, [loadMonitors]);

  // Load samples when monitor selected
  useEffect(() => {
    if (selectedMonitorKey) {
      loadSamples();
    }
  }, [selectedMonitorKey, loadSamples]);

  // SSE streaming for real-time updates
  useEffect(() => {
    if (!isRunning || !selectedMonitorKey) return;

    let cancelled = false;

    void (async () => {
      try {
        const eventSource = await createMonitorStreamWithAuth(runId, selectedMonitorKey);
        if (cancelled) {
          eventSource.close();
          return;
        }

        eventSourceRef.current = eventSource;

        eventSource.addEventListener('connected', () => {
          if (cancelled) return;
          setStreamConnected(true);
          setError(null);
        });

        eventSource.addEventListener('sample', (event) => {
          if (cancelled) return;
          const sample = JSON.parse(event.data) as MonitorSample;
          setSamples((prev) => [...prev.slice(-199), sample]); // Keep last 200
        });

        eventSource.addEventListener('monitor_status', (event) => {
          if (cancelled) return;
          const data = JSON.parse(event.data);
          // By database id: each pass of a monitor step in a loop is its own
          // monitor under the same monitor_id.
          setMonitors((prev) =>
            prev.map((m) =>
              m.id === data.id
                ? { ...m, status: data.status, total_samples: data.total_samples }
                : m,
            ),
          );
        });

        eventSource.addEventListener('stream_error', (event) => {
          if (cancelled) return;
          try {
            const data = JSON.parse(event.data) as { message?: string; detail?: string };
            setError(
              data.detail
                ? `${data.message || 'Monitor stream error'}: ${data.detail}`
                : data.message || 'Monitor stream error',
            );
          } catch {
            setError('Monitor stream error');
          }
          setStreamConnected(false);
        });

        eventSource.addEventListener('disconnected', () => {
          if (cancelled) return;
          setStreamConnected(false);
        });

        eventSource.onerror = () => {
          if (cancelled) return;
          setStreamConnected(false);
        };
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : 'Failed to connect to monitor stream');
        setStreamConnected(false);
      }
    })();

    return () => {
      cancelled = true;
      eventSourceRef.current?.close();
      eventSourceRef.current = null;
      setStreamConnected(false);
    };
  }, [runId, selectedMonitorKey, isRunning]);

  // Check if any monitor is still running
  const hasRunningMonitor = monitors.some((m) => m.status === 'running');

  // Poll for monitor updates when not streaming (also poll when monitors are running even if run is done)
  useEffect(() => {
    if ((isRunning || hasRunningMonitor) && !streamConnected) {
      const interval = setInterval(() => {
        loadMonitors();
        if (selectedMonitorKey) {
          loadSamples();
        }
      }, 3000);
      return () => clearInterval(interval);
    }
  }, [
    isRunning,
    hasRunningMonitor,
    streamConnected,
    loadMonitors,
    loadSamples,
    selectedMonitorKey,
  ]);

  // Calculate stats for selected monitor
  const stats =
    samples.length > 0
      ? (() => {
          const okSamples = samples.filter((s) => s.ok);
          const rttValues = samples
            .map((s) => s.metrics_json?.rtt_ms ?? s.metrics_json?.connect_ms)
            .filter((v): v is number => v !== undefined);

          // Collect jitter values from samples that have them
          const jitterValues = samples
            .map((s) => s.metrics_json?.jitter_ms)
            .filter((v): v is number => v !== undefined);

          return {
            total: samples.length,
            success: okSamples.length,
            successRate: ((okSamples.length / samples.length) * 100).toFixed(1),
            avgRtt:
              rttValues.length > 0
                ? (rttValues.reduce((a, b) => a + b, 0) / rttValues.length).toFixed(1)
                : null,
            minRtt: rttValues.length > 0 ? Math.min(...rttValues).toFixed(1) : null,
            maxRtt: rttValues.length > 0 ? Math.max(...rttValues).toFixed(1) : null,
            avgJitter:
              jitterValues.length > 0
                ? (jitterValues.reduce((a, b) => a + b, 0) / jitterValues.length).toFixed(2)
                : null,
            rttValues,
          };
        })()
      : null;

  // Group samples by target for the table view
  const samplesByTarget = samples.reduce(
    (acc, sample) => {
      if (!acc[sample.target_instance_id]) {
        acc[sample.target_instance_id] = [];
      }
      acc[sample.target_instance_id].push(sample);
      return acc;
    },
    {} as Record<string, MonitorSample[]>,
  );

  // Create target label function for charts
  const getTargetLabel = useCallback(
    (targetId: string): string => {
      const target = selectedMonitorData?.resolved_targets_json?.find(
        (t) => t.instance_id === targetId,
      );
      if (!target) return targetId.slice(0, 12);
      if (target.device_id) {
        return getDeviceName(target.device_id);
      }
      return target.address || targetId.slice(0, 12);
    },
    [selectedMonitorData, getDeviceName],
  );

  // Calculate per-target stats
  const getTargetStats = useCallback((targetSamples: MonitorSample[]) => {
    if (targetSamples.length === 0) return null;
    const okSamples = targetSamples.filter((s) => s.ok);
    const rttValues = targetSamples
      .map((s) => s.metrics_json?.rtt_ms ?? s.metrics_json?.connect_ms)
      .filter((v): v is number => v !== undefined);

    return {
      successRate: ((okSamples.length / targetSamples.length) * 100).toFixed(0),
      avgRtt:
        rttValues.length > 0
          ? (rttValues.reduce((a, b) => a + b, 0) / rttValues.length).toFixed(1)
          : null,
      minRtt: rttValues.length > 0 ? Math.min(...rttValues).toFixed(1) : null,
      maxRtt: rttValues.length > 0 ? Math.max(...rttValues).toFixed(1) : null,
    };
  }, []);

  // CSV download function
  const downloadSamplesCsv = useCallback(() => {
    if (!selectedMonitorData || samples.length === 0) return;

    const headers = [
      'timestamp',
      'target',
      'address',
      'ok',
      'rtt_ms',
      'connect_ms',
      'jitter_ms',
      'packet_loss_pct',
      'error_kind',
    ];
    const rows = samples.map((s) => [
      s.ts,
      getTargetLabel(s.target_instance_id),
      s.address,
      s.ok ? 'true' : 'false',
      s.metrics_json?.rtt_ms ?? '',
      s.metrics_json?.connect_ms ?? '',
      s.metrics_json?.jitter_ms ?? '',
      s.metrics_json?.packet_loss_pct ?? '',
      s.error_kind ?? '',
    ]);

    const csv = [headers.join(','), ...rows.map((r) => r.join(','))].join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${selectedMonitorData.monitor_id}-samples.csv`;
    a.click();
    URL.revokeObjectURL(url);
  }, [selectedMonitorData, samples, getTargetLabel]);

  if (loading) {
    return <div className="monitor-panel loading">Loading monitors...</div>;
  }

  if (error) {
    return <div className="monitor-panel error">{error}</div>;
  }

  if (monitors.length === 0) {
    return (
      <div className="monitor-panel empty">
        <div className="empty-icon">
          <Radio className="h-8 w-8 text-muted-foreground" />
        </div>
        <div className="empty-text">No connectivity monitors configured for this run</div>
      </div>
    );
  }

  return (
    <div className="monitor-panel">
      {/* Monitor selector - simplified without icons */}
      <div className="monitor-selector">
        {monitors.map((monitor) => (
          <button
            key={monitor.id}
            className={`monitor-tab ${selectedMonitorId === monitor.id ? 'active' : ''} ${getStatusClass(monitor.status)}`}
            onClick={() => setSelectedMonitorId(monitor.id)}
          >
            <span className="monitor-name">{getMonitorName(monitor)}</span>
            <span className={`monitor-status-dot ${getStatusClass(monitor.status)}`} />
          </button>
        ))}
        {streamConnected && (
          <span className="stream-indicator" title="Live streaming">
            <Radio className="h-3 w-3 text-red-500" /> Live
          </span>
        )}
      </div>

      {selectedMonitorData && (
        <div className="monitor-detail">
          {/* Monitor header - compact */}
          <div className="monitor-header compact">
            <div className="monitor-info">
              <h4>{getMonitorName(selectedMonitorData)}</h4>
              <span className={`status-badge ${getStatusClass(selectedMonitorData.status)}`}>
                {selectedMonitorData.status}
              </span>
              {stats && <span className="header-stat">{stats.successRate}% success</span>}
            </div>
            <div className="monitor-meta">
              <span>{selectedMonitorData.check_id}</span>
              {['tcp_connect', 'tls_handshake', 'ssh_banner'].includes(
                selectedMonitorData.check_id,
              ) &&
                (() => {
                  const cfg = selectedMonitorData.config_json as Record<string, unknown>;
                  const opts = cfg?.options as Record<string, unknown> | undefined;
                  const checkOpts = cfg?.[selectedMonitorData.check_id] as
                    | Record<string, unknown>
                    | undefined;
                  const port = cfg?.port ?? opts?.port ?? checkOpts?.port;
                  return typeof port === 'number' ? <span>:{port}</span> : null;
                })()}
              <span>•</span>
              <span>{selectedMonitorData.resolved_targets_json?.length || 0} targets</span>
              <span>•</span>
              <span>{selectedMonitorData.total_samples} samples</span>
              {selectedMonitorData.status !== 'running' && samples.length > 0 && (
                <>
                  <span>•</span>
                  <button
                    className="csv-download-btn"
                    onClick={downloadSamplesCsv}
                    title="Download samples as CSV"
                  >
                    <Download className="h-3 w-3" /> CSV
                  </button>
                </>
              )}
            </div>
          </div>

          {/* Live metrics chart */}
          <MetricsChart samples={samples} getTargetLabel={getTargetLabel} />

          {/* Targets table - with per-target stats */}
          <div className="targets-section">
            <h5>Targets</h5>
            <table className="targets-table">
              <thead>
                <tr>
                  <th>Target</th>
                  <th>Address</th>
                  <th>Status</th>
                  <th>Avg</th>
                  <th>Min</th>
                  <th>Max</th>
                  <th>Success</th>
                </tr>
              </thead>
              <tbody>
                {selectedMonitorData.resolved_targets_json?.map((target) => {
                  const targetSamples = samplesByTarget[target.instance_id] || [];
                  const lastSample = targetSamples[targetSamples.length - 1];
                  const targetStats = getTargetStats(targetSamples);

                  return (
                    <tr
                      key={target.instance_id}
                      className={lastSample && !lastSample.ok ? 'target-failed' : ''}
                    >
                      <td className="target-id">
                        {target.device_id
                          ? getDeviceName(target.device_id)
                          : target.role || target.instance_id.slice(0, 8)}
                      </td>
                      <td className="target-address">
                        <code>{target.address}</code>
                      </td>
                      <td className="target-status">
                        {lastSample ? (
                          <span className={lastSample.ok ? 'status-ok' : 'status-fail'}>
                            {lastSample.ok ? '✓' : '✗'}
                          </span>
                        ) : (
                          '-'
                        )}
                      </td>
                      <td className="target-rtt">{targetStats?.avgRtt ?? '-'}ms</td>
                      <td className="target-rtt">{targetStats?.minRtt ?? '-'}ms</td>
                      <td className="target-rtt">{targetStats?.maxRtt ?? '-'}ms</td>
                      <td className="target-samples">
                        {targetStats ? `${targetStats.successRate}%` : '-'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Recent samples - collapsed by default */}
          {samples.length > 0 && (
            <div className="samples-section">
              <button
                className="samples-toggle"
                onClick={() => setSamplesExpanded(!samplesExpanded)}
              >
                {samplesExpanded ? (
                  <ChevronDown className="h-4 w-4" />
                ) : (
                  <ChevronRight className="h-4 w-4" />
                )}
                <h5>Recent Samples ({samples.length})</h5>
              </button>
              {samplesExpanded && (
                <div className="samples-list">
                  {samples
                    .slice(-20)
                    .reverse()
                    .map((sample) => (
                      <div
                        key={sample.id}
                        className={`sample-item ${sample.ok ? 'sample-ok' : 'sample-fail'}`}
                      >
                        <span className="sample-time">{formatTime(sample.ts)}</span>
                        <span className="sample-status">{sample.ok ? '✓' : '✗'}</span>
                        <span className="sample-target">{sample.address}</span>
                        <span className="sample-metric">
                          {getMetricDisplay(sample.metrics_json, selectedMonitorData.check_id)}
                        </span>
                        {sample.error_kind && (
                          <span className="sample-error" title={sample.error_detail || ''}>
                            {sample.error_kind}
                          </span>
                        )}
                      </div>
                    ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
