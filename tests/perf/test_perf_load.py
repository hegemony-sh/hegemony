# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The load test's arithmetic and verdicts (scripts/perf/).

The driver runs only in the perf workflow, against a whole stack, so a mistake
here would show up as a wrong number in a report nobody can check by hand, or
as a pass that should have been a failure. These tests hold the numbers, the
saturation verdict and the resource figures to small cases worked out by hand,
and hold the requests the driver sends to the API's own schemas, so a schema
change that would break the weekly run fails here first.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from apps.api.schemas import FlowDefinitionCreate, RunCreate
from scripts.perf import load, report, resources, stats


def _run(status: str, created: str, started: str | None, finished: str | None) -> dict[str, Any]:
    return {
        "status": status,
        "created_at": created,
        "started_at": started,
        "finished_at": finished,
    }


def test_percentile_is_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert stats.percentile(values, 50) == 50
    assert stats.percentile(values, 95) == 95
    assert stats.percentile(values, 100) == 100
    assert stats.percentile([7.0], 99) == 7
    assert stats.percentile([], 50) is None


def test_summarize_runs_reads_delay_overhead_and_rates_from_api_timestamps() -> None:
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
    summary = stats.summarize_runs(runs, sleep_seconds=3)

    assert summary["count"] == 3
    assert summary["statuses"] == {"SUCCESS": 2, "PENDING": 1}
    assert summary["start_delay_s"]["p50"] == 1
    assert summary["start_delay_s"]["max"] == 3
    assert summary["overhead_s"]["max"] == 1
    assert summary["overhead_s"]["p50"] == 0
    # First created at :00, last finished at :08; two finished runs.
    assert summary["makespan_s"] == 8
    assert summary["throughput_per_min"] == pytest.approx(15)
    # Finishes at :05 and :08: one more run finished every 3 s.
    assert summary["finish_rate"] == pytest.approx(1 / 3)


def _step(statuses: dict[str, int], finish_rate: float, start_p95: float) -> dict[str, Any]:
    return {
        "statuses": statuses,
        "finish_rate": finish_rate,
        "start_delay_s": {"p95": start_p95},
        "overhead_s": {"p95": 1.0},
    }


def test_saturation_passes_a_step_the_stack_kept_up_with() -> None:
    step = _step({"SUCCESS": 120}, finish_rate=1.95, start_p95=0.2)
    http = {"count": 120, "errors": 0}
    assert stats.saturation_reasons(2, step, 120, http, stats.Saturation()) == []


def test_saturation_names_every_way_a_step_fell_behind() -> None:
    step = _step({"SUCCESS": 100, "FAILED": 2, "RUNNING": 18}, finish_rate=3.0, start_p95=25.0)
    http = {"count": 120, "errors": 10}

    reasons = stats.saturation_reasons(6, step, 120, http, stats.Saturation())

    assert any("18 of 120 runs still unfinished" in r for r in reasons)
    assert any("FAILED" in r for r in reasons)
    assert any("10 of 120 run starts failed" in r for r in reasons)
    assert any("finished 3.00 runs/s of 6 started" in r for r in reasons)
    assert any("p95 start delay 25.0 s" in r for r in reasons)


def test_a_burst_is_judged_on_finishing_not_on_a_rate() -> None:
    # A burst has no start rate: a long start delay is expected, not a failure.
    burst = _step({"SUCCESS": 200}, finish_rate=5.0, start_p95=40.0)
    assert stats.saturation_reasons(None, burst, 200, None, stats.Saturation()) == []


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


def test_a_ramp_fails_only_when_even_its_first_rate_is_too_much() -> None:
    profile = load.PROFILES["ramp"]
    found_limit = {"http": {}, "runs": {}, "ramp": {"steps": [{"rate": 1}], "sustained_rate": 8}}
    assert load.check_limits(found_limit, profile) == []

    no_rate = {"http": {}, "runs": {}, "ramp": {"steps": [{"rate": 1}], "sustained_rate": None}}
    assert any("even at 1 runs/s" in p for p in load.check_limits(no_rate, profile))


def test_compare_counts_lower_throughput_and_higher_latency_as_worse() -> None:
    baseline = {
        "http": {"create_run_steady": {"p95_ms": 100.0}},
        "runs": {"steady": {"throughput_per_min": 120.0}},
    }
    current = {
        "http": {"create_run_steady": {"p95_ms": 150.0}},
        "runs": {"steady": {"throughput_per_min": 60.0}},
    }
    rows = {r["metric"]: r for r in stats.compare(current, baseline)}

    assert rows["http.create_run_steady.p95_ms"]["worse"] == pytest.approx(0.5)
    assert rows["runs.steady.throughput_per_min"]["worse"] == pytest.approx(0.5)
    # Neither side has it: not reported at all.
    assert "runs.burst.makespan_s" not in rows

    assert stats.regressions(list(rows.values()), max_regression=0.6) == []
    flagged = stats.regressions(list(rows.values()), max_regression=0.4)
    assert len(flagged) == 2


def test_docker_stats_lines_parse_to_cpus_and_mib() -> None:
    line = json.dumps(
        {"Name": "hegemony-perf-worker-2", "CPUPerc": "150.25%", "MemUsage": "1.5GiB / 15.6GiB"}
    )
    assert resources.parse_stats_line(line, "hegemony-perf-") == ("worker-2", 1.5025, 1536.0)
    assert resources.parse_size_mib("103.9MiB") == pytest.approx(103.9)
    assert resources.parse_size_mib("0B") == 0
    assert resources.parse_stats_line("not json", "hegemony-perf-") is None


def test_resource_summary_names_single_services_and_adds_up_replicas() -> None:
    def sample(worker_cpus: tuple[float, float], api_cpus: float) -> dict[str, Any]:
        return {
            "t": 0.0,
            "phase": "steady",
            "machine_cpu_pct": 50.0,
            "machine_mem_gib": 2.0,
            "containers": {
                "api-1": {"cpus": api_cpus, "mem_mib": 300.0},
                "worker-1": {"cpus": worker_cpus[0], "mem_mib": 100.0},
                "worker-2": {"cpus": worker_cpus[1], "mem_mib": 110.0},
            },
        }

    summary = resources.summarize_samples([sample((0.4, 0.6), 0.8), sample((0.6, 0.8), 0.6)])
    containers = summary["containers"]

    assert set(containers) == {"api", "worker-1", "worker-2", "worker (all)"}
    assert containers["worker (all)"]["avg_cpus"] == pytest.approx(1.2)
    assert containers["worker (all)"]["peak_mem_mib"] == pytest.approx(210)
    assert containers["api"]["avg_cpus"] == pytest.approx(0.7)
    # The two workers together outweigh the API, though neither does alone.
    assert summary["busiest"] == "worker (all)"
    # But the API, one process, is the fullest: 0.7 of its one CPU.
    assert summary["fullest"]["name"] == "api"
    assert summary["fullest"]["share"] == pytest.approx(0.7)
    assert summary["machine"]["avg_cpu_pct"] == 50


def test_charts_start_at_zero_and_leave_out_missing_points() -> None:
    block = report.xychart(
        "t", "x", ["1", "2", "4"], "y", bar=[0.9, None, 3.6], line=[1.0, 2.0, 4.0]
    )
    text = "\n".join(block)

    assert block[0] == "```mermaid"
    assert '["1", "4"]' in text  # the point with no bar value is dropped
    assert "0 --> 5" in text
    assert "bar [0.9, 3.6]" in text
    # One point is not a chart.
    assert report.xychart("t", "x", ["1"], "y", line=[1.0]) == []


def test_chart_numbers_are_never_in_exponent_form() -> None:
    # Mermaid rejects "2.09e+03"; a run start p95 of 2093 ms broke a chart.
    text = "\n".join(report.xychart("t", "x", ["1", "2"], "y", line=[138.0, 2093.0]))

    assert "line [138, 2090]" in text
    assert "e+" not in text
    assert "0 --> 2500" in text


@pytest.mark.parametrize("profile", sorted(load.PROFILES))
def test_requests_the_driver_sends_match_the_api_schemas(profile: str) -> None:
    body = load.flow_body(f"perf-{profile}", load.PROFILES[profile])
    flow = FlowDefinitionCreate.model_validate(body)
    sleeps = [n for n in flow.graph.nodes if n.handler == "general.sleep"]
    assert len(sleeps) == load.PROFILES[profile].steps

    RunCreate.model_validate({"flow_id": "00000000-0000-0000-0000-000000000001", "name": "s-1"})


def _at_limit(
    machine_pct: float, temporal_cpus: float, api_cpus: float, api_processes: int = 1
) -> dict[str, Any]:
    containers = {
        "temporal": {"avg_cpus": temporal_cpus},
        "api": {"avg_cpus": api_cpus},
        "postgres-temporal": {"avg_cpus": 0.5},
    }
    return {
        "machine": {"avg_cpu_pct": machine_pct},
        "busiest": "temporal" if temporal_cpus >= api_cpus else "api",
        "containers": containers,
        "fullest": resources.fullest_process(containers, api_processes),
        "api_processes": api_processes,
    }


def test_limit_cause_tells_a_full_machine_from_a_full_process() -> None:
    assert "machine's CPU is close to full" in report.limit_cause(_at_limit(80, 0.8, 0.5))
    # Temporal uses the most CPUs, but the API's one process is the one full.
    full_api = report.limit_cause(_at_limit(25, 1.4, 0.98))
    assert "`api` was full: it is the likely bottleneck" in full_api
    assert "HEGEMONY_API_WORKERS" in full_api
    # Temporal spreads over many cores: a whole CPU of it is no verdict.
    assert "limit is elsewhere" in report.limit_cause(_at_limit(25, 1.4, 0.5))


def test_a_process_count_widens_what_the_api_can_use() -> None:
    # 1.9 CPUs over 4 processes is under half full on average; over 2 it is full.
    four = report.limit_cause(_at_limit(30, 1.2, 1.9, api_processes=4))
    assert "`api` was full" not in four
    assert "`api` was full" in report.limit_cause(_at_limit(30, 1.2, 1.9, api_processes=2))
    cell = report.fullest_cell(_at_limit(30, 1.2, 1.9, api_processes=4))
    assert cell == "api 48% of 4 CPUs"


def test_each_worker_replica_counts_as_one_process() -> None:
    containers = {
        "worker-1": {"avg_cpus": 0.95},
        "worker-2": {"avg_cpus": 0.4},
        "worker (all)": {"avg_cpus": 1.35},
        "temporal": {"avg_cpus": 2.0},
    }
    fullest = resources.fullest_process(containers)
    assert fullest is not None
    assert (fullest["name"], fullest["processes"]) == ("worker-1", 1)


@pytest.mark.parametrize(
    ("cpuinfo", "model"),
    [
        (
            "processor\t: 0\nmodel name\t: AMD EPYC  7763 64-Core Processor\n",
            "AMD EPYC 7763 64-Core Processor",
        ),
        ("processor\t: 0\nBogoMIPS\t: 50.00\n", None),
    ],
)
def test_the_cpu_model_comes_from_cpuinfo(cpuinfo: str, model: str | None) -> None:
    assert resources.cpu_model(cpuinfo) == model


def test_a_phase_is_judged_on_its_own_refused_starts_and_missing_runs() -> None:
    # Refused starts leave no run behind, and reads can dilute the HTTP errors.
    refused = {**_phase({"SUCCESS": 228}), "count": 228, "attempted": 240, "accepted": 228}
    assert load.check_limits(_results(steady=refused), load.PROFILES["smoke"]) == [
        "steady: 12 of 240 run starts failed"
    ]

    # One refused start in 240 is within the 1% budget, and is not waited for.
    one = {**_phase({"SUCCESS": 239}), "count": 239, "attempted": 240, "accepted": 239}
    assert load.check_limits(_results(steady=one), load.PROFILES["smoke"]) == []

    lost = {**_phase({"SUCCESS": 230}), "count": 230, "attempted": 240, "accepted": 240}
    assert load.check_limits(_results(steady=lost), load.PROFILES["smoke"]) == [
        "steady: only 230 of 240 accepted runs were found"
    ]


def test_runs_that_start_on_time_but_finish_late_are_a_backlog() -> None:
    # 120 runs started at 2/s that all finish together much later.
    late = {**_step({"SUCCESS": 120}, finish_rate=23.8, start_p95=0.5), "overhead_s": {"p95": 60.0}}
    reasons = stats.saturation_reasons(2, late, 120, None, stats.Saturation())
    assert reasons == ["p95 overhead 60.0 s: runs finished late"]


def test_peak_in_flight_counts_runs_open_at_the_same_moment() -> None:
    runs = [
        _run("SUCCESS", "2026-01-01T00:00:00Z", None, "2026-01-01T00:00:30Z"),
        _run("SUCCESS", "2026-01-01T00:00:10Z", None, "2026-01-01T00:00:40Z"),
        # Starts the moment the first one finishes: not counted together.
        _run("SUCCESS", "2026-01-01T00:00:30Z", None, "2026-01-01T00:01:00Z"),
        _run("RUNNING", "2026-01-01T00:00:35Z", None, None),
    ]
    assert stats.peak_in_flight(runs) == 3


class _FakeSession:
    """Answers ramp() as a stack that keeps up with ``ok_rates`` and clears
    bursts up to ``ok_burst``; ``stuck`` runs of a failed step never finish
    until ``backlog_clears`` lets them."""

    def __init__(self, ok_rates: set[float], ok_burst: int, stuck: int, backlog_clears: bool):
        self.profile = load.PROFILES["ramp"]
        self.sampler = resources.ResourceSampler()
        self.rec = load.Recorder()
        self.ok_rates, self.ok_burst = ok_rates, ok_burst
        self.stuck, self.backlog_clears = stuck, backlog_clears
        self.waits: dict[str, int] = {}

    async def new_flow(self, phase: str) -> tuple[str, str]:
        return phase, phase

    async def open_loop(self, flow_id: str, rate: float, seconds: float, *_: str) -> load.Starts:
        return load.Starts(int(rate * seconds), int(rate * seconds))

    async def at_once(self, flow_id: str, count: int, *_: str) -> load.Starts:
        return load.Starts(count, count)

    async def wait_finished(self, name: str, expected: int, timeout: float) -> list[dict]:
        self.waits[name] = self.waits.get(name, 0) + 1
        if name.startswith("ramp-"):
            fine = float(name.removeprefix("ramp-")) in self.ok_rates
            fine = fine or (self.waits[name] > 1 and self.backlog_clears)
            done = expected if fine else expected - self.stuck
        else:
            done = expected if int(name.removeprefix("burst-")) <= self.ok_burst else 0
        start, end = "2026-01-01T00:00:00Z", "2026-01-01T00:00:31Z"
        return [_run("SUCCESS", start, start, end)] * done + [
            _run("RUNNING", start, start, None)
        ] * (expected - done)


def test_bursts_run_once_a_ramp_backlog_clears_and_count_zero_when_none_clears() -> None:
    s = _FakeSession({1, 1.5}, ok_burst=0, stuck=3, backlog_clears=True)

    result = asyncio.run(load.ramp(s, 30))  # type: ignore[arg-type]

    assert result["sustained_rate"] == 1.5
    assert s.waits["ramp-2"] == 2  # the backlog of the failed step was waited out
    assert [b["size"] for b in result["bursts"]] == [25]
    # Bursts ran but none cleared: zero, so a baseline comparison flags it.
    assert result["largest_burst_cleared"] == 0
    assert stats.regressions(
        stats.compare(
            {"ramp": result}, {"ramp": {"largest_burst_cleared": 400, "sustained_rate": 1.5}}
        ),
        0.5,
    )


def test_bursts_are_skipped_when_a_ramp_backlog_never_clears() -> None:
    s = _FakeSession({1}, ok_burst=800, stuck=load.BACKLOG_LEFT_MAX + 1, backlog_clears=False)

    result = asyncio.run(load.ramp(s, 30))  # type: ignore[arg-type]

    assert result["bursts"] == []
    assert result["bursts_note"].startswith("Bursts skipped: 6 runs")
    # Skipped for an overloaded stack: zero capacity, which a baseline flags.
    assert result["largest_burst_cleared"] == 0
    baseline = {"ramp": {"largest_burst_cleared": 400, "sustained_rate": 1}}
    assert stats.regressions(stats.compare({"ramp": result}, baseline), 0.5)


def test_reading_runs_back_survives_dropped_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    # An overloaded API dropped connections in an 800-run burst; the read
    # must retry, not end the test.
    monkeypatch.setattr(load, "LIST_RETRY_SECONDS", 0.0)
    calls = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise httpx.ReadError("dropped", request=request)
        if calls == 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"items": [{"id": "r1"}], "total_pages": 1})

    async def read() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(
            base_url="http://api", transport=httpx.MockTransport(answer)
        ) as client:
            s = load.Session(
                client, load.Recorder(), load.PROFILES["tiny"], "p", resources.ResourceSampler()
            )
            return await s.list_runs("p-ramp-1")

    assert asyncio.run(read()) == [{"id": "r1"}]
    assert calls == 4

    calls = -100  # never answers within the attempts
    with pytest.raises(SystemExit, match="in 6 attempts"):
        asyncio.run(read())


@pytest.mark.parametrize(
    ("per_min", "shown"),
    [
        (60.0, "1.00"),  # 100 finished runs over 100 s
        (None, "–"),  # no run finished, so there is no rate
    ],
)
def test_a_burst_reports_the_runs_it_cleared_not_the_runs_it_started(
    per_min: float | None, shown: str
) -> None:
    """A burst of 800 that timed out with 100 finished cleared 100, not 800."""
    burst = {
        "size": 800,
        "runs": {
            "makespan_s": 100.0,
            "throughput_per_min": per_min,
            "start_delay_s": {"p95": 1.0},
        },
        "create_p95_ms": 50.0,
        "reasons": ["only 100 of 800 runs finished"],
    }

    lines = report._bursts_section({"ramp": {"bursts": [burst]}})

    row = next(line for line in lines if line.startswith("| 800 |"))
    assert row.split(" | ")[2] == shown


def test_an_average_under_full_does_not_clear_several_api_processes() -> None:
    # The kernel spreads connections unevenly: 1.0, 0.3, 0.3 and 0.3 CPUs
    # average 48%, yet one process is full. 90% of one CPU or more in total
    # means one may be full (the same 90% that counts a process as full);
    # under it, none is.
    uneven = report.limit_cause(_at_limit(30, 1.2, 1.9, api_processes=4))
    assert "one of them may have been full" in uneven
    near_one = report.limit_cause(_at_limit(30, 1.2, 0.95, api_processes=4))
    assert "90% or more of one CPU" in near_one
    idle = report.limit_cause(_at_limit(30, 1.2, 0.5, api_processes=4))
    assert "Neither the machine nor a Python process was full" in idle
    # One process: its own share decides, as before.
    assert "may have been full" not in report.limit_cause(_at_limit(25, 1.4, 0.5))


@pytest.mark.parametrize(
    ("top", "expected"),
    [
        # One process: uvicorn serves from its own and starts no child.
        ("COMMAND\npython -m apps.api.run\n", 1),
        (
            "COMMAND\n"
            "python -m apps.api.run\n"
            "python -c from multiprocessing.resource_tracker import main;main(6)\n"
            "python -c from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=7, "
            "pipe_handle=9) --multiprocessing-fork\n"
            "python -c from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=7, "
            "pipe_handle=13) --multiprocessing-fork\n",
            2,
        ),
    ],
)
def test_the_api_process_count_is_read_from_the_container(top: str, expected: int) -> None:
    assert resources.count_server_processes(top) == expected


def test_the_header_says_when_the_image_ran_fewer_processes_than_asked() -> None:
    meta = {
        "description": "Ramp",
        "steps": 5,
        "step_seconds": 6,
        "steady_seconds": 0,
        "burst_runs": 0,
        "ramp_rates": [],
        "ramp_bursts": [],
        "readers": 4,
        "api_processes": 1,
        "api_processes_requested": 4,
    }
    line = report._profile_line(meta)  # noqa: SLF001
    assert "1 API processes (4 asked for; the image runs 1)" in line
    assert "asked for" not in report._profile_line({**meta, "api_processes_requested": 1})  # noqa: SLF001


_STACK = Path(__file__).resolve().parents[2] / "scripts" / "perf" / "stack.sh"


def _stack_env(tmp_path: Path, api_workers: str) -> subprocess.CompletedProcess[str]:
    """Run stack.sh with a stand-in docker that prints what compose would get."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'echo "workers=$HEGEMONY_PERF_API_WORKERS pg=$HEGEMONY_PERF_PG_MAX_CONNECTIONS"\n'
    )
    docker.chmod(0o755)
    perf_dir = tmp_path / "perf"
    perf_dir.mkdir()
    (perf_dir / ".env.perf").write_text("")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HEGEMONY_PERF_DIR": str(perf_dir),
        "HEGEMONY_PERF_API_WORKERS": api_workers,
    }
    return subprocess.run(
        ["bash", str(_STACK), "compose", "config"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("asked", "workers"),
    [("1", 1), ("4", 4), ("08", 8), ("010", 10), ("64", 64), ("0064", 64)],
)
def test_the_stack_reads_the_api_process_count_as_decimal(
    tmp_path: Path, asked: str, workers: int
) -> None:
    # Bash would take 08 as bad octal and 010 as 8.
    result = _stack_env(tmp_path, asked)
    assert result.returncode == 0, result.stderr
    assert f"workers={workers} pg={workers * 51 + 50}" in result.stdout


@pytest.mark.parametrize("asked", ["0", "00", "two", "-1", "65", "100", "18446744073709551617"])
def test_the_stack_refuses_an_api_process_count_outside_1_to_64(tmp_path: Path, asked: str) -> None:
    result = _stack_env(tmp_path, asked)
    assert result.returncode == 2
    assert "whole number from 1 to 64" in result.stderr
