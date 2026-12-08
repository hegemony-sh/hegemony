# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The load driver's arithmetic and verdicts (scripts/perf/load.py).

The driver runs only in the perf workflow, against a whole stack, so a mistake
here would show up as a wrong number in a report nobody can check by hand, or
as a pass that should have been a failure. These tests hold the numbers and
the verdicts to small cases worked out by hand, and hold the requests the
driver sends to the API's own schemas, so a schema change that would break
the weekly run fails here first.
"""

from __future__ import annotations

from typing import Any

import pytest

from apps.api.schemas import FlowDefinitionCreate, RunCreate
from scripts.perf import load


def _run(status: str, created: str, started: str | None, finished: str | None) -> dict[str, Any]:
    return {
        "status": status,
        "created_at": created,
        "started_at": started,
        "finished_at": finished,
    }


def test_percentile_is_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert load.percentile(values, 50) == 50
    assert load.percentile(values, 95) == 95
    assert load.percentile(values, 100) == 100
    assert load.percentile([7.0], 99) == 7
    assert load.percentile([], 50) is None


def test_summarize_runs_reads_delay_and_overhead_from_api_timestamps() -> None:
    runs = [
        # Waited 1 s for a worker, ran 4 s of which 3 s were sleeping.
        _run("SUCCESS", "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "2026-01-01T00:00:05Z"),
        # Waited 3 s, ran exactly its sleep.
        _run(
            "SUCCESS",
            "2026-01-01T00:00:02+00:00",
            "2026-01-01T00:00:05+00:00",
            "2026-01-01T00:00:08+00:00",
        ),
        # Never started: counted, but no delay or overhead to report.
        _run("PENDING", "2026-01-01T00:00:03Z", None, None),
    ]
    summary = load.summarize_runs(runs, sleep_seconds=3)

    assert summary["count"] == 3
    assert summary["statuses"] == {"SUCCESS": 2, "PENDING": 1}
    assert summary["start_delay_s"]["p50"] == 1
    assert summary["start_delay_s"]["max"] == 3
    assert summary["overhead_s"]["max"] == 1
    assert summary["overhead_s"]["p50"] == 0
    # First created at :00, last finished at :08; two finished runs.
    assert summary["makespan_s"] == 8
    assert summary["throughput_per_min"] == pytest.approx(15)


def _results(**runs: dict[str, Any]) -> dict[str, Any]:
    return {
        "http": {"create_run_steady": {"count": 100, "errors": 0, "p95_ms": 100.0}},
        "runs": runs,
    }


def _phase(statuses: dict[str, int], start_p95: float = 1.0, overhead_p95: float = 1.0) -> dict:
    return {
        "statuses": statuses,
        "start_delay_s": {"p95": start_p95},
        "overhead_s": {"p95": overhead_p95},
    }


def test_check_limits_passes_a_clean_run() -> None:
    results = _results(steady=_phase({"SUCCESS": 10}), burst=_phase({"SUCCESS": 5}))
    assert load.check_limits(results, load.PROFILES["smoke"]) == []


def test_check_limits_fails_on_unfinished_runs_errors_and_slow_starts() -> None:
    profile = load.PROFILES["smoke"]
    results = _results(
        steady=_phase({"SUCCESS": 9, "RUNNING": 1}),
        burst=_phase({"SUCCESS": 5}, start_p95=profile.max_start_delay_p95_s + 1),
    )
    results["http"]["create_run_steady"]["errors"] = 50

    problems = load.check_limits(results, profile)

    assert any("HTTP error rate" in p for p in problems)
    assert any("steady: runs did not all succeed" in p and "RUNNING" in p for p in problems)
    assert any("runs.burst.start_delay_s.p95" in p for p in problems)


def test_compare_counts_lower_throughput_and_higher_latency_as_worse() -> None:
    baseline = {
        "http": {"create_run_steady": {"p95_ms": 100.0}},
        "runs": {"steady": {"throughput_per_min": 120.0}},
    }
    current = {
        "http": {"create_run_steady": {"p95_ms": 150.0}},
        "runs": {"steady": {"throughput_per_min": 60.0}},
    }
    rows = {r["metric"]: r for r in load.compare(current, baseline)}

    assert rows["http.create_run_steady.p95_ms"]["worse"] == pytest.approx(0.5)
    assert rows["runs.steady.throughput_per_min"]["worse"] == pytest.approx(0.5)
    # Missing on either side: reported, never judged.
    assert rows["runs.burst.makespan_s"]["worse"] is None

    assert load.regressions(list(rows.values()), max_regression=0.6) == []
    flagged = load.regressions(list(rows.values()), max_regression=0.4)
    assert len(flagged) == 2


@pytest.mark.parametrize("profile", sorted(load.PROFILES))
def test_requests_the_driver_sends_match_the_api_schemas(profile: str) -> None:
    body = load.flow_body(f"perf-{profile}", load.PROFILES[profile])
    flow = FlowDefinitionCreate.model_validate(body)
    sleeps = [n for n in flow.graph.nodes if n.handler == "general.sleep"]
    assert len(sleeps) == load.PROFILES[profile].steps

    RunCreate.model_validate({"flow_id": "00000000-0000-0000-0000-000000000001", "name": "s-1"})
