# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Load driver for the perf stack (scripts/perf/stack.sh).

It measures the platform, not the network: every run is a flow of
``general.sleep`` steps, which the engine waits out on a durable Temporal
timer, so a run exercises the API, the database, Temporal and the workers and
needs no device.

    uv run python -m scripts.perf.load --profile smoke --out .perf/results.json

A profile is made of these phases; each runs when the profile sizes it:

1. warmup: a few runs, waited out, so caches and connection pools are warm;
2. steady: start runs at a fixed rate (open loop: a slow answer does not slow
   the arrivals), then wait until they have finished;
3. burst: start many runs at once, as a schedule or webhook storm would, on
   the now idle stack, and wait them out;
4. ramp: start runs at rising rates, a fixed time each, and stop at the first
   rate the stack cannot keep up with (``stats.saturation_reasons``);
5. burst ladder: bursts of rising size, stopping at the first that does not
   clear in time.

Readers list runs and flows as an open UI would, from the first steady or
ramp step to the end. A sampler records the stack's CPU and memory every few
seconds throughout (``resources``). The report (``report``) has tables and
charts; ``--baseline`` compares with an earlier results file. The run fails
when a profile's limits break, and, with ``--max-regression``, when a tracked
number got worse than that fraction.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from scripts.perf.report import render_markdown
from scripts.perf.resources import (
    ResourceSampler,
    machine_info,
    summarize_by_phase,
    summarize_samples,
)
from scripts.perf.stats import (
    Saturation,
    compare,
    lookup,
    regressions,
    saturation_reasons,
    summarize_http,
    summarize_runs,
)

TERMINAL_STATUSES = frozenset({"SUCCESS", "FAILED", "CANCELLED"})


@dataclass(frozen=True)
class Profile:
    """One load shape, sized for a machine class."""

    description: str
    steps: int  # general.sleep steps per run, one after another
    step_seconds: int  # each step's sleep
    warmup_runs: int
    readers: int  # concurrent clients listing runs and flows
    drain_timeout_seconds: int
    # Limits the run must meet. Wide on purpose: shared runners are noisy.
    max_http_error_rate: float
    max_create_p95_ms: float
    max_start_delay_p95_s: float
    max_overhead_p95_s: float
    steady_rate: float = 0.0  # runs started per second
    steady_seconds: int = 0
    burst_runs: int = 0
    # Ramp: rates tried in order, each for ramp_step_seconds; then bursts.
    ramp_rates: tuple[float, ...] = ()
    ramp_step_seconds: int = 60
    ramp_bursts: tuple[int, ...] = ()
    saturation: Saturation = field(default_factory=Saturation)


PROFILES: dict[str, Profile] = {
    # A GitHub-hosted runner (4 CPUs, 16 GB) with the whole stack on it.
    "smoke": Profile(
        description="Short check for a shared CI runner",
        steps=5,
        step_seconds=6,
        warmup_runs=5,
        readers=4,
        drain_timeout_seconds=600,
        max_http_error_rate=0.01,
        max_create_p95_ms=2000,
        max_start_delay_p95_s=30,
        max_overhead_p95_s=60,
        # 1.5, not 2: with 30 s runs a hosted runner tops out near 2 runs/s,
        # where run starts brush the 2 s limit (ramp on #100, 2026-12-08).
        steady_rate=1.5,
        steady_seconds=120,
        burst_runs=50,
    ),
    # Longer and heavier at one fixed load; expect noise on a hosted runner.
    "stress": Profile(
        description="Hold a heavy load for five minutes",
        steps=5,
        step_seconds=6,
        warmup_runs=5,
        readers=8,
        drain_timeout_seconds=1800,
        max_http_error_rate=0.02,
        max_create_p95_ms=5000,
        max_start_delay_p95_s=120,
        max_overhead_p95_s=180,
        steady_rate=5.0,
        steady_seconds=300,
        burst_runs=200,
    ),
    # Raise the load until the stack falls behind: finds the machine's limit
    # instead of checking one load level. Passes unless even 1 run/s is too
    # much; the limit it finds is the result.
    "ramp": Profile(
        description="Find the highest load this machine keeps up with",
        steps=5,
        step_seconds=6,
        warmup_runs=5,
        readers=4,
        drain_timeout_seconds=180,
        max_http_error_rate=1.0,
        max_create_p95_ms=1e9,
        max_start_delay_p95_s=1e9,
        max_overhead_p95_s=1e9,
        ramp_rates=(1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 16, 20),
        # Long enough that runs in flight level off (a run lasts 30 s) and
        # the step measures the stack at that level for a full minute.
        ramp_step_seconds=90,
        ramp_bursts=(25, 50, 100, 200, 400, 800),
    ),
    # A minute of load to check the driver and the stack work at all.
    "tiny": Profile(
        description="Check the tooling, not the platform",
        steps=1,
        step_seconds=1,
        warmup_runs=1,
        readers=1,
        drain_timeout_seconds=120,
        max_http_error_rate=0.01,
        max_create_p95_ms=5000,
        max_start_delay_p95_s=60,
        max_overhead_p95_s=60,
        steady_rate=1.0,
        steady_seconds=10,
        burst_runs=5,
        ramp_rates=(1, 2),
        ramp_step_seconds=5,
        ramp_bursts=(5,),
    ),
}


def check_limits(results: dict[str, Any], profile: Profile) -> list[str]:
    """Return one message per broken limit; empty when all hold."""
    problems: list[str] = []
    http = results.get("http", {})
    total = sum(r["count"] for r in http.values())
    errors = sum(r["errors"] for r in http.values())
    if total and errors / total > profile.max_http_error_rate:
        problems.append(
            f"HTTP error rate {errors / total:.2%} is above {profile.max_http_error_rate:.2%}"
        )
    for phase, summary in (results.get("runs") or {}).items():
        # Judged per phase: reads elsewhere would dilute a phase's failed
        # starts in the overall HTTP error rate.
        attempted, accepted = summary.get("attempted"), summary.get("accepted")
        if attempted and (attempted - accepted) / attempted > profile.max_http_error_rate:
            problems.append(f"{phase}: {attempted - accepted} of {attempted} run starts failed")
        if accepted is not None and summary["count"] < accepted:
            problems.append(
                f"{phase}: only {summary['count']} of {accepted} accepted runs were found"
            )
        bad = {k: v for k, v in summary["statuses"].items() if k != "SUCCESS"}
        if bad:
            problems.append(f"{phase}: runs did not all succeed: {bad}")
    checks = (
        ("http.create_run_steady.p95_ms", profile.max_create_p95_ms, "ms"),
        ("runs.steady.start_delay_s.p95", profile.max_start_delay_p95_s, "s"),
        ("runs.burst.start_delay_s.p95", profile.max_start_delay_p95_s, "s"),
        ("runs.steady.overhead_s.p95", profile.max_overhead_p95_s, "s"),
        ("runs.burst.overhead_s.p95", profile.max_overhead_p95_s, "s"),
    )
    for key, limit, unit in checks:
        value = lookup(results, key)
        if value is not None and value > limit:
            problems.append(f"{key} = {value:.2f} {unit} is above the limit {limit:g} {unit}")
    ramp = results.get("ramp")
    if ramp and ramp["steps"] and ramp.get("sustained_rate") is None:
        problems.append(f"ramp: the stack fell behind even at {ramp['steps'][0]['rate']:g} runs/s")
    return problems


# ---------------------------------------------------------------------------
# Load generation
# ---------------------------------------------------------------------------


@dataclass
class Recorder:
    """Times every request, per route."""

    samples: dict[str, list[tuple[float, bool]]] = field(default_factory=lambda: defaultdict(list))

    async def call(
        self, client: httpx.AsyncClient, route: str, method: str, url: str, **kw: Any
    ) -> httpx.Response | None:
        """Send one request and record its time and outcome."""
        started = time.perf_counter()
        try:
            response = await client.request(method, url, **kw)
        except httpx.HTTPError as exc:
            self.samples[route].append((time.perf_counter() - started, False))
            print(f"{route}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return None
        ok = response.status_code < 400
        self.samples[route].append((time.perf_counter() - started, ok))
        if not ok:
            print(f"{route}: HTTP {response.status_code}: {response.text[:200]}", file=sys.stderr)
        return response


def flow_body(name: str, profile: Profile) -> dict[str, Any]:
    """A flow of ``profile.steps`` sleep steps in a row."""
    nodes: list[dict[str, Any]] = [{"id": "start", "type": "start", "name": "Start"}]
    edges: list[dict[str, Any]] = []
    previous, outcome = "start", "start"
    for i in range(1, profile.steps + 1):
        node_id = f"sleep{i}"
        nodes.append(
            {
                "id": node_id,
                "type": "step",
                "name": f"Sleep {i}",
                "handler": "general.sleep",
                "config": {"duration_seconds": profile.step_seconds},
            }
        )
        edges.append(
            {"id": f"e{i}", "source": previous, "source_outcome": outcome, "target": node_id}
        )
        previous, outcome = node_id, "success"
    nodes.append({"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"})
    edges.append({"id": "eend", "source": previous, "source_outcome": outcome, "target": "end"})
    return {
        "name": name,
        "description": "Created by scripts/perf/load.py",
        "graph": {"nodes": nodes, "edges": edges},
    }


# Reading the runs back: tries, and the wait before the next (times the try).
LIST_ATTEMPTS = 6
LIST_RETRY_SECONDS = 2.0


class Starts(NamedTuple):
    """Runs a phase tried to start, and how many the API accepted.

    A refused start leaves no run, so phases wait for the accepted ones and
    count the refused ones as start errors.
    """

    attempted: int
    accepted: int


def _phase_runs(summary: dict[str, Any], starts: Starts) -> dict[str, Any]:
    return {**summary, "attempted": starts.attempted, "accepted": starts.accepted}


@dataclass
class Session:
    """What every phase shares: the client, the timings and the test's names."""

    client: httpx.AsyncClient
    rec: Recorder
    profile: Profile
    prefix: str
    sampler: ResourceSampler

    async def new_flow(self, phase: str) -> tuple[str, str]:
        """Create and commit one flow for a phase; return (id, name).

        One flow per phase, so each phase's runs list apart by flow name.
        """
        name = f"{self.prefix}-{phase}"
        response = await self.rec.call(
            self.client, "create_flow", "POST", "/flows", json=flow_body(name, self.profile)
        )
        if response is None or response.status_code >= 400:
            raise SystemExit("could not create the test flow")
        flow_id = response.json()["id"]
        response = await self.rec.call(
            self.client, "commit_flow", "POST", f"/flows/{flow_id}/commit", json={}
        )
        if response is None or response.status_code >= 400:
            raise SystemExit("could not commit the test flow")
        return flow_id, name

    async def start_run(self, flow_id: str, name: str, route: str) -> str | None:
        """Start one run, timed under ``route``; return its id, or None when refused.

        Each phase times its run starts under its own route, so a burst's
        queueing does not hide in a steady phase's numbers.
        """
        response = await self.rec.call(
            self.client, route, "POST", "/runs", json={"flow_id": flow_id, "name": name}
        )
        if response is None or response.status_code >= 400:
            return None
        return response.json()["run_id"]

    async def list_runs(self, flow_name: str) -> list[dict[str, Any]]:
        """Every run of one test flow, all pages (an exact name match: `flow_name` would
        also match a longer name, as ramp-1 matches ramp-10)."""
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            params = {"flow_names": [flow_name], "per_page": 500, "page": page, "sort_dir": "asc"}
            # An overloaded API can drop a connection (an 800-run burst did on
            # a hosted runner); one failed read must not end the whole test.
            for attempt in range(1, LIST_ATTEMPTS + 1):
                response = await self.rec.call(
                    self.client, "list_runs_report", "GET", "/runs", params=params
                )
                if response is not None and response.status_code < 400:
                    break
                if attempt == LIST_ATTEMPTS:
                    raise SystemExit(f"could not list the test runs in {LIST_ATTEMPTS} attempts")
                await asyncio.sleep(LIST_RETRY_SECONDS * attempt)
            assert response is not None
            body = response.json()
            items += body["items"]
            if page >= body["total_pages"]:
                return items
            page += 1

    async def wait_finished(
        self, flow_name: str, expected: int, timeout: float
    ) -> list[dict[str, Any]]:
        """Poll until ``expected`` runs have finished or the timeout passes."""
        deadline = time.monotonic() + timeout
        while True:
            runs = await self.list_runs(flow_name)
            done = sum(1 for r in runs if r["status"] in TERMINAL_STATUSES)
            if done >= expected or time.monotonic() > deadline:
                print(f"  {done}/{expected} runs finished", file=sys.stderr)
                return runs
            await asyncio.sleep(2)

    async def at_once(self, flow_id: str, count: int, route: str, tag: str) -> Starts:
        """Start ``count`` runs together."""
        ids = await asyncio.gather(
            *(self.start_run(flow_id, f"{tag}-{i:05d}", route) for i in range(count))
        )
        return Starts(count, sum(1 for i in ids if i))

    async def open_loop(
        self, flow_id: str, rate: float, seconds: float, route: str, tag: str
    ) -> Starts:
        """Start runs at a fixed rate, whatever the answers' latency."""
        total = int(rate * seconds)
        began = time.monotonic()
        tasks = []
        for i in range(total):
            delay = began + i / rate - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            tasks.append(asyncio.create_task(self.start_run(flow_id, f"{tag}-{i:05d}", route)))
        ids = await asyncio.gather(*tasks)
        return Starts(total, sum(1 for i in ids if i))


async def reader(s: Session, stop: asyncio.Event) -> None:
    """What an open UI does: list recent runs and the flows."""
    while not stop.is_set():
        await s.rec.call(s.client, "list_runs", "GET", "/runs", params={"per_page": 50})
        await s.rec.call(s.client, "list_flows", "GET", "/flows")
        await asyncio.sleep(0.5)


def _route_http(s: Session, route: str) -> dict[str, Any] | None:
    return (
        summarize_http({route: s.rec.samples[route]}).get(route) if route in s.rec.samples else None
    )


# After a ramp step that fell behind, how long to wait for its runs to
# finish before the bursts, and how many may still be left (a stuck run or
# two should not cost the bursts).
BACKLOG_TIMEOUT_SECONDS = 600
BACKLOG_LEFT_MAX = 5


async def ramp(s: Session, sleep_total: float) -> dict[str, Any]:
    """Rising rates, then rising bursts; each ladder stops at the first overload."""
    p = s.profile
    steps: list[dict[str, Any]] = []
    sustained: float | None = None
    last: tuple[str, int] | None = None  # the last step's flow name and run count
    for rate in p.ramp_rates:
        phase = f"ramp {rate:g}/s"
        flow_id, name = await s.new_flow(f"ramp-{rate:g}")
        route = f"create_run_ramp_{rate:g}"
        print(f"{phase} for {p.ramp_step_seconds} s", file=sys.stderr)
        s.sampler.phase = phase
        starts = await s.open_loop(flow_id, rate, p.ramp_step_seconds, route, f"r{rate:g}")
        s.sampler.phase = f"draining {phase}"
        runs = await s.wait_finished(name, starts.accepted, p.drain_timeout_seconds)
        last = (name, starts.accepted)
        summary = summarize_runs(runs, sleep_total)
        http = _route_http(s, route)
        reasons = saturation_reasons(rate, summary, starts.accepted, http, p.saturation)
        steps.append(
            {
                "rate": rate,
                "phase": phase,
                "runs": summary,
                "create_p95_ms": http["p95_ms"] if http else None,
                "reasons": reasons,
            }
        )
        if reasons:
            print(f"  fell behind: {'; '.join(reasons)}", file=sys.stderr)
            break
        sustained = rate

    bursts: list[dict[str, Any]] = []
    largest: int | None = None
    bursts_note: str | None = None
    # Runs still queued from the last ramp step would load the first burst:
    # give them time to clear, and skip the bursts only if they never do.
    if last and steps and any("unfinished" in r for r in steps[-1]["reasons"]):
        s.sampler.phase = "clearing the ramp backlog"
        print("waiting for the ramp backlog to clear", file=sys.stderr)
        name, expected = last
        runs = await s.wait_finished(name, expected, BACKLOG_TIMEOUT_SECONDS)
        left = expected - sum(1 for r in runs if r["status"] in TERMINAL_STATUSES)
        if left > BACKLOG_LEFT_MAX:
            bursts_note = (
                f"Bursts skipped: {left} runs of the last ramp step were still unfinished "
                f"{BACKLOG_TIMEOUT_SECONDS} s after the normal wait."
            )
        elif left:
            bursts_note = f"Bursts ran with {left} runs of the last ramp step still unfinished."
    if bursts_note and bursts_note.startswith("Bursts skipped"):
        print(bursts_note, file=sys.stderr)
        # Skipped because the stack could not clear its queue: no burst
        # capacity left, which the baseline comparison must see.
        largest = 0
    else:
        for size in p.ramp_bursts:
            phase = f"burst of {size}"
            flow_id, name = await s.new_flow(f"burst-{size}")
            route = f"create_run_burst_{size}"
            print(phase, file=sys.stderr)
            s.sampler.phase = phase
            starts = await s.at_once(flow_id, size, route, f"b{size}")
            # Every run of a burst advances together, so they finish late and
            # close together: wait as long as clearing at 1 run/s would take.
            runs = await s.wait_finished(name, starts.accepted, max(p.drain_timeout_seconds, size))
            summary = summarize_runs(runs, sleep_total)
            http = _route_http(s, route)
            reasons = saturation_reasons(None, summary, starts.accepted, http, p.saturation)
            bursts.append(
                {
                    "size": size,
                    "phase": phase,
                    "runs": summary,
                    "create_p95_ms": http["p95_ms"] if http else None,
                    "reasons": reasons,
                }
            )
            if reasons:
                print(f"  did not clear: {'; '.join(reasons)}", file=sys.stderr)
                break
            largest = size
            s.sampler.phase = "between bursts"
        # Bursts that ran but none cleared count as zero, not as missing, so
        # the baseline comparison sees the loss (skipped ones are 0 too, above).
        if bursts and largest is None:
            largest = 0
    return {
        "steps": steps,
        "sustained_rate": sustained,
        "bursts": bursts,
        "largest_burst_cleared": largest,
        "bursts_note": bursts_note,
    }


async def run_test(
    base_url: str, profile_name: str, timeout: float, api_processes: int = 1
) -> dict[str, Any]:
    """Run every phase the profile sizes and return the results."""
    p = PROFILES[profile_name]
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    sleep_total = p.steps * p.step_seconds
    # No connection cap: a burst of 800 must reach the API at once, not queue
    # in the driver, where the wait would count as API latency. Idle
    # connections are dropped well before uvicorn's 5 s keep-alive timeout:
    # at an equal 5 s, a request sent on a connection the server was closing
    # failed with "Server disconnected" (seen after bursts on a hosted runner).
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=100, keepalive_expiry=2.0)
    sampler = ResourceSampler()
    requested_processes = api_processes
    measured = await sampler.api_processes()
    if measured is not None and measured != api_processes:
        print(
            f"API runs {measured} processes, not the {api_processes} asked for "
            "(an image from before HEGEMONY_API_WORKERS runs one); judging by "
            f"{measured}",
            file=sys.stderr,
        )
        api_processes = measured
    sampler_stop = asyncio.Event()
    sampler_task = asyncio.create_task(sampler.run(sampler_stop))
    runs: dict[str, Any] = {}
    ramp_results: dict[str, Any] | None = None
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client:
        s = Session(client, Recorder(), p, f"perf-{profile_name}-{stamp}", sampler)

        print(f"warmup: {p.warmup_runs} runs", file=sys.stderr)
        sampler.phase = "warmup"
        flow_id, name = await s.new_flow("warmup")
        warmup_starts = await s.at_once(flow_id, p.warmup_runs, "create_run_warmup", "w")
        await s.wait_finished(name, warmup_starts.accepted, p.drain_timeout_seconds)
        warmup_name = name

        stop = asyncio.Event()
        readers = [asyncio.create_task(reader(s, stop)) for _ in range(p.readers)]

        if p.steady_seconds:
            print(f"steady: {p.steady_rate:g}/s for {p.steady_seconds} s", file=sys.stderr)
            sampler.phase = "steady"
            flow_id, name = await s.new_flow("steady")
            starts = await s.open_loop(
                flow_id, p.steady_rate, p.steady_seconds, "create_run_steady", "s"
            )
            # Drain first, so the burst starts on an idle stack and neither
            # phase's numbers carry the other's queue.
            sampler.phase = "draining steady"
            finished = await s.wait_finished(name, starts.accepted, p.drain_timeout_seconds)
            runs["steady"] = _phase_runs(summarize_runs(finished, sleep_total), starts)

        if p.burst_runs:
            print(f"burst: {p.burst_runs} runs at once", file=sys.stderr)
            sampler.phase = "burst"
            flow_id, name = await s.new_flow("burst")
            starts = await s.at_once(flow_id, p.burst_runs, "create_run_burst", "b")
            finished = await s.wait_finished(name, starts.accepted, p.drain_timeout_seconds)
            runs["burst"] = _phase_runs(summarize_runs(finished, sleep_total), starts)

        if p.ramp_rates or p.ramp_bursts:
            ramp_results = await ramp(s, sleep_total)

        sampler.phase = "end"
        stop.set()
        await asyncio.gather(*readers)
        warmup = summarize_runs(await s.list_runs(warmup_name), sleep_total)
        runs = {"warmup": _phase_runs(warmup, warmup_starts), **runs}
        http = summarize_http(s.rec.samples)

    sampler_stop.set()
    await sampler_task

    by_phase = summarize_by_phase(sampler.samples, api_processes)
    if ramp_results:
        for item in ramp_results["steps"] + ramp_results["bursts"]:
            item["resources"] = by_phase.get(item["phase"])
    return {
        "meta": {
            "profile": profile_name,
            "started": stamp,
            "base_url": base_url,
            "machine": machine_info(),
            "api_processes": api_processes,
            "api_processes_requested": requested_processes,
            **asdict(p),
        },
        "http": http,
        "runs": runs,
        **({"ramp": ramp_results} if ramp_results else {}),
        "resources": {
            "note": sampler.note,
            "samples": sampler.samples,
            "by_phase": by_phase,
            "overall": summarize_samples(sampler.samples, api_processes),
        },
    }


def main(argv: list[str] | None = None) -> int:
    """Run the test, write the report, return 1 when it failed."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:18000")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="smoke")
    parser.add_argument("--out", type=Path, help="write the results as JSON here")
    parser.add_argument("--summary", type=Path, help="append the Markdown report here")
    parser.add_argument("--baseline", type=Path, help="an earlier results JSON to compare with")
    parser.add_argument(
        "--max-regression",
        type=float,
        help="fail when a tracked number is worse than the baseline by more than this "
        "fraction (e.g. 0.5); without it the comparison only reports",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="per-request timeout (s)")
    parser.add_argument(
        "--api-processes",
        type=int,
        default=int(os.environ.get("HEGEMONY_PERF_API_WORKERS") or 1),
        help="API server processes the stack runs, to judge how full the API is "
        "(default: HEGEMONY_PERF_API_WORKERS, else 1)",
    )
    args = parser.parse_args(argv)

    results = asyncio.run(
        run_test(args.base_url, args.profile, args.timeout, max(args.api_processes, 1))
    )

    problems = check_limits(results, PROFILES[args.profile])
    rows = None
    if args.baseline and args.baseline.is_file():
        rows = compare(results, json.loads(args.baseline.read_text(encoding="utf-8")))
        if args.max_regression is not None:
            problems += regressions(rows, args.max_regression)
    results["problems"] = problems

    report = render_markdown(results, problems, rows)
    print(report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(report)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
