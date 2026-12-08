# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The load test's arithmetic: percentiles, run summaries, saturation, baselines.

Pure functions over plain data, so the report's numbers and the pass/fail
verdict can be checked without a stack (tests/perf/test_perf_load.py).
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

# Numbers compared against a baseline: True when higher is worse.
TRACKED: dict[str, bool] = {
    "http.create_run_steady.p95_ms": True,
    "http.create_run_burst.p95_ms": True,
    "http.list_runs.p95_ms": True,
    "runs.steady.start_delay_s.p95": True,
    "runs.steady.overhead_s.p95": True,
    "runs.burst.start_delay_s.p95": True,
    "runs.burst.makespan_s": True,
    "runs.steady.throughput_per_min": False,
    "ramp.sustained_rate": False,
    "ramp.largest_burst_cleared": False,
}


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def distribution(values: list[float]) -> dict[str, float | None]:
    """p50, p95, p99 and max of the values."""
    return {
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
        "max": max(values) if values else None,
    }


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def peak_in_flight(runs: list[dict[str, Any]]) -> int:
    """Most runs created but not yet finished at any one moment.

    A run still unfinished when the runs were read counts until the end.
    """
    edges: list[tuple[datetime, int]] = []
    for run in runs:
        created = _ts(run.get("created_at"))
        if not created:
            continue
        edges.append((created, 1))
        finished = _ts(run.get("finished_at"))
        if finished:
            edges.append((finished, -1))
    # At one instant a finish is counted before a start, so touching runs
    # do not overlap.
    peak = current = 0
    for _, step in sorted(edges):
        current += step
        peak = max(peak, current)
    return peak


def summarize_runs(runs: list[dict[str, Any]], sleep_seconds: float) -> dict[str, Any]:
    """Summarise one phase's runs from the API's own timestamps.

    ``finish_rate`` is runs finished per second between the first and the last
    finish. While the stack keeps up it equals the rate runs were started at;
    when it falls behind it is the rate the stack can actually finish them.
    """
    statuses: dict[str, int] = defaultdict(int)
    start_delays: list[float] = []
    overheads: list[float] = []
    created: list[datetime] = []
    finished: list[datetime] = []
    for run in runs:
        statuses[run["status"]] += 1
        c, s, f = (
            _ts(run.get("created_at")),
            _ts(run.get("started_at")),
            _ts(run.get("finished_at")),
        )
        if c:
            created.append(c)
        if c and s:
            start_delays.append((s - c).total_seconds())
        if s and f:
            overheads.append(max(0.0, (f - s).total_seconds() - sleep_seconds))
        if f:
            finished.append(f)
    makespan = (max(finished) - min(created)).total_seconds() if created and finished else None
    throughput = len(finished) / makespan * 60 if makespan and makespan > 0 and finished else None
    finish_rate = None
    if len(finished) >= 2:
        span = (max(finished) - min(finished)).total_seconds()
        if span > 0:
            finish_rate = (len(finished) - 1) / span
    return {
        "count": len(runs),
        "peak_in_flight": peak_in_flight(runs),
        "statuses": dict(statuses),
        "start_delay_s": distribution(start_delays),
        "overhead_s": distribution(overheads),
        "makespan_s": makespan,
        "throughput_per_min": throughput,
        "finish_rate": finish_rate,
    }


def summarize_http(samples: dict[str, list[tuple[float, bool]]]) -> dict[str, Any]:
    """Per-route latency (ms) and error counts from (seconds, ok) samples."""
    out: dict[str, Any] = {}
    for route, items in sorted(samples.items()):
        latencies = [seconds * 1000 for seconds, _ in items]
        errors = sum(1 for _, ok in items if not ok)
        dist = distribution(latencies)
        out[route] = {
            "count": len(items),
            "errors": errors,
            **{f"{k}_ms": v for k, v in dist.items()},
        }
    return out


@dataclass(frozen=True)
class Saturation:
    """When a ramp step counts as more than the stack can take."""

    min_finish_ratio: float = 0.85  # finished per second / started per second
    max_start_delay_p95_s: float = 10.0
    max_error_rate: float = 0.02
    # Runs that start on time but finish late are a backlog too, which the
    # finish rate can miss when the late runs finish close together.
    max_overhead_p95_s: float = 20.0


def saturation_reasons(
    rate: float | None,
    summary: dict[str, Any],
    expected: int,
    http: dict[str, Any] | None,
    limits: Saturation,
) -> list[str]:
    """Why a ramp step or burst overloaded the stack; empty when it kept up.

    ``rate`` is the step's start rate, or None for a burst, which has no rate
    to keep up with and is judged only on finishing. ``expected`` counts the
    runs the API accepted; refused starts show in ``http``, the step's own
    run-start route summary.
    """
    reasons: list[str] = []
    done = sum(v for k, v in summary["statuses"].items() if k in ("SUCCESS", "FAILED", "CANCELLED"))
    if done < expected:
        reasons.append(f"{expected - done} of {expected} runs still unfinished")
    bad = {k: v for k, v in summary["statuses"].items() if k in ("FAILED", "CANCELLED")}
    if bad:
        reasons.append(f"runs did not succeed: {bad}")
    if http and http["count"] and http["errors"] / http["count"] > limits.max_error_rate:
        reasons.append(f"{http['errors']} of {http['count']} run starts failed")
    finish_rate = summary.get("finish_rate")
    if (
        rate is not None
        and finish_rate is not None
        and finish_rate < limits.min_finish_ratio * rate
    ):
        reasons.append(f"finished {finish_rate:.2f} runs/s of {rate:g} started")
    p95 = summary["start_delay_s"]["p95"]
    if rate is not None and p95 is not None and p95 > limits.max_start_delay_p95_s:
        reasons.append(f"p95 start delay {p95:.1f} s")
    overhead = summary["overhead_s"]["p95"]
    if rate is not None and overhead is not None and overhead > limits.max_overhead_p95_s:
        reasons.append(f"p95 overhead {overhead:.1f} s: runs finished late")
    return reasons


def lookup(results: dict[str, Any], dotted: str) -> float | None:
    """Read ``a.b.c`` out of nested dicts; None when any part is missing."""
    node: Any = results
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return float(node) if isinstance(node, int | float) else None


def compare(current: dict[str, Any], baseline: dict[str, Any]) -> list[dict[str, Any]]:
    """Change of each tracked number against a baseline.

    ``worse`` is the fraction by which it got worse (negative when better), or
    None when either side lacks the number. Rows neither side has are left out.
    """
    rows = []
    for key, higher_is_worse in TRACKED.items():
        now, then = lookup(current, key), lookup(baseline, key)
        if now is None and then is None:
            continue
        worse = None
        if now is not None and then not in (None, 0.0):
            assert then is not None
            change = (now - then) / then
            worse = change if higher_is_worse else -change
        rows.append({"metric": key, "baseline": then, "current": now, "worse": worse})
    return rows


def regressions(rows: list[dict[str, Any]], max_regression: float) -> list[str]:
    """One message per tracked number worse than ``max_regression``."""
    return [
        f"{r['metric']} got {r['worse']:.0%} worse ({r['baseline']:.3g} -> {r['current']:.3g})"
        for r in rows
        if r["worse"] is not None and r["worse"] > max_regression
    ]
