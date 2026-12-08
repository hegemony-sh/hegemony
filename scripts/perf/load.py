# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Load driver for the perf stack (scripts/perf/stack.sh).

It measures the platform, not the network: every run is a flow of
``general.sleep`` steps, which the engine waits out on a durable Temporal
timer, so a run exercises the API, the database, Temporal and the workers and
needs no device.

Phases, in order:

1. setup: create and commit one flow per phase, named for this test run;
2. warmup: a few runs, waited out, so caches and connection pools are warm;
3. steady: start runs at a fixed rate (open loop: a slow answer does not slow
   the arrivals) while readers list runs and flows as the UI would, then wait
   until they have finished;
4. burst: start many runs at once, as a schedule or webhook storm would, on
   the now idle stack, and wait them out;
5. report: read the runs' own timestamps back from the API and summarise.

    uv run python scripts/perf/load.py --profile smoke --out .perf/results.json

The numbers it reports:

* HTTP latency per route (p50/p95/p99/max) and the share of failed requests;
* start delay: ``started_at - created_at``, how long a run waited for a worker;
* overhead: run duration minus the time it spends sleeping, the platform's own
  cost per run;
* throughput: finished runs per minute over the steady phase.

``--baseline`` compares with an earlier results file and reports the change.
The run fails when a profile's limits are broken, and, with
``--max-regression``, when a tracked number got worse than that fraction.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

TERMINAL_STATUSES = frozenset({"SUCCESS", "FAILED", "CANCELLED"})


@dataclass(frozen=True)
class Profile:
    """One load shape, sized for a machine class."""

    description: str
    steps: int  # general.sleep steps per run, one after another
    step_seconds: int  # each step's sleep
    warmup_runs: int
    steady_rate: float  # runs started per second
    steady_seconds: int
    burst_runs: int
    readers: int  # concurrent clients listing runs and flows
    drain_timeout_seconds: int
    # Limits the run must meet. Wide on purpose: shared runners are noisy.
    max_http_error_rate: float
    max_create_p95_ms: float
    max_start_delay_p95_s: float
    max_overhead_p95_s: float


PROFILES: dict[str, Profile] = {
    # A GitHub-hosted runner (4 CPUs, 16 GB) with the whole stack on it.
    "smoke": Profile(
        description="Short check for a shared CI runner",
        steps=3,
        step_seconds=1,
        warmup_runs=5,
        steady_rate=2.0,
        steady_seconds=120,
        burst_runs=50,
        readers=4,
        drain_timeout_seconds=600,
        max_http_error_rate=0.01,
        max_create_p95_ms=2000,
        max_start_delay_p95_s=30,
        max_overhead_p95_s=60,
    ),
    # Longer and heavier; still fits a hosted runner, but expect noise.
    "stress": Profile(
        description="Find where a single machine saturates",
        steps=3,
        step_seconds=1,
        warmup_runs=5,
        steady_rate=5.0,
        steady_seconds=300,
        burst_runs=200,
        readers=8,
        drain_timeout_seconds=1800,
        max_http_error_rate=0.02,
        max_create_p95_ms=5000,
        max_start_delay_p95_s=120,
        max_overhead_p95_s=180,
    ),
    # A minute of load to check the driver and the stack work at all.
    "tiny": Profile(
        description="Check the tooling, not the platform",
        steps=1,
        step_seconds=1,
        warmup_runs=1,
        steady_rate=1.0,
        steady_seconds=10,
        burst_runs=5,
        readers=1,
        drain_timeout_seconds=120,
        max_http_error_rate=0.01,
        max_create_p95_ms=5000,
        max_start_delay_p95_s=60,
        max_overhead_p95_s=60,
    ),
}

# Numbers compared against a baseline. Higher is worse for all but throughput.
TRACKED: dict[str, bool] = {
    "http.create_run_steady.p95_ms": True,
    "http.create_run_burst.p95_ms": True,
    "http.list_runs.p95_ms": True,
    "runs.steady.start_delay_s.p95": True,
    "runs.steady.overhead_s.p95": True,
    "runs.burst.start_delay_s.p95": True,
    "runs.burst.makespan_s": True,
    "runs.steady.throughput_per_min": False,
}


# ---------------------------------------------------------------------------
# Statistics (pure, unit-tested)
# ---------------------------------------------------------------------------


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


def summarize_runs(runs: list[dict[str, Any]], sleep_seconds: float) -> dict[str, Any]:
    """Summarise one phase's runs from the API's own timestamps."""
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
    return {
        "count": len(runs),
        "statuses": dict(statuses),
        "start_delay_s": distribution(start_delays),
        "overhead_s": distribution(overheads),
        "makespan_s": makespan,
        "throughput_per_min": throughput,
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


def lookup(results: dict[str, Any], dotted: str) -> float | None:
    """Read ``a.b.c`` out of nested dicts; None when any part is missing."""
    node: Any = results
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return float(node) if isinstance(node, int | float) else None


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
    for phase in ("warmup", "steady", "burst"):
        summary = results.get("runs", {}).get(phase)
        if not summary:
            continue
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
    return problems


def compare(current: dict[str, Any], baseline: dict[str, Any]) -> list[dict[str, Any]]:
    """Change of each tracked number against a baseline.

    ``worse`` is the fraction by which it got worse (negative when better), or
    None when either side lacks the number.
    """
    rows = []
    for key, higher_is_worse in TRACKED.items():
        now, then = lookup(current, key), lookup(baseline, key)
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


def _fmt(value: float | None, digits: int = 2) -> str:
    return "–" if value is None else f"{value:.{digits}f}"


def render_markdown(
    results: dict[str, Any], problems: list[str], rows: list[dict[str, Any]] | None
) -> str:
    """The report for a CI step summary or a terminal."""
    meta = results["meta"]
    lines = [
        f"## Load test: `{meta['profile']}` profile",
        "",
        f"{meta['description']}. Flow: {meta['steps']} × {meta['step_seconds']} s sleep; "
        f"steady {meta['steady_rate']} runs/s for {meta['steady_seconds']} s; "
        f"burst {meta['burst_runs']} runs; {meta['readers']} readers.",
        "",
        "**Result: " + ("FAILED" if problems else "passed") + "**",
        "",
    ]
    lines += [f"- {p}" for p in problems]
    lines += [
        "",
        "### Runs",
        "",
        "| Phase | Runs | Statuses | Start delay p50 / p95 / max (s) "
        "| Overhead p50 / p95 / max (s) | Makespan (s) | Runs/min |",
        "| --- | ---: | --- | --- | --- | ---: | ---: |",
    ]
    for phase, s in results["runs"].items():
        sd, ov = s["start_delay_s"], s["overhead_s"]
        statuses = ", ".join(f"{k} {v}" for k, v in sorted(s["statuses"].items()))
        lines.append(
            f"| {phase} | {s['count']} | {statuses} "
            f"| {_fmt(sd['p50'])} / {_fmt(sd['p95'])} / {_fmt(sd['max'])} "
            f"| {_fmt(ov['p50'])} / {_fmt(ov['p95'])} / {_fmt(ov['max'])} "
            f"| {_fmt(s['makespan_s'], 1)} | {_fmt(s['throughput_per_min'], 1)} |"
        )
    lines += [
        "",
        "### HTTP",
        "",
        "| Route | Requests | Errors | p50 / p95 / p99 / max (ms) |",
        "| --- | ---: | ---: | --- |",
    ]
    for route, h in results["http"].items():
        lines.append(
            f"| {route} | {h['count']} | {h['errors']} | {_fmt(h['p50_ms'], 0)} / "
            f"{_fmt(h['p95_ms'], 0)} / {_fmt(h['p99_ms'], 0)} / {_fmt(h['max_ms'], 0)} |"
        )
    if rows is not None:
        lines += [
            "",
            "### Against the baseline",
            "",
            "| Metric | Baseline | Now | Change |",
            "| --- | ---: | ---: | ---: |",
        ]
        for r in rows:
            if r["worse"] is None:
                change = "–"
            else:
                change = f"{abs(r['worse']):.0%} " + ("worse" if r["worse"] > 0 else "better")
            lines.append(
                f"| {r['metric']} | {_fmt(r['baseline'])} | {_fmt(r['current'])} | {change} |"
            )
    return "\n".join(lines) + "\n"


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


async def setup_flow(client: httpx.AsyncClient, rec: Recorder, name: str, profile: Profile) -> str:
    """Create and commit the test flow; return its id."""
    response = await rec.call(
        client, "create_flow", "POST", "/flows", json=flow_body(name, profile)
    )
    if response is None or response.status_code >= 400:
        raise SystemExit("could not create the test flow")
    flow_id = response.json()["id"]
    response = await rec.call(client, "commit_flow", "POST", f"/flows/{flow_id}/commit", json={})
    if response is None or response.status_code >= 400:
        raise SystemExit("could not commit the test flow")
    return flow_id


async def start_run(
    client: httpx.AsyncClient, rec: Recorder, flow_id: str, name: str, phase: str
) -> str | None:
    """Start one run; return its id, or None when the API refused.

    Timed per phase (``create_run_steady``, ``create_run_burst``): a burst's
    queueing would otherwise hide in the steady phase's numbers.
    """
    response = await rec.call(
        client, f"create_run_{phase}", "POST", "/runs", json={"flow_id": flow_id, "name": name}
    )
    if response is None or response.status_code >= 400:
        return None
    return response.json()["run_id"]


async def list_runs(
    client: httpx.AsyncClient, rec: Recorder, flow_name: str
) -> list[dict[str, Any]]:
    """Every run of the test flow, all pages."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        response = await rec.call(
            client,
            "list_runs_report",
            "GET",
            "/runs",
            params={"flow_name": flow_name, "per_page": 500, "page": page, "sort_dir": "asc"},
        )
        if response is None or response.status_code >= 400:
            raise SystemExit("could not list the test runs")
        body = response.json()
        items += body["items"]
        if page >= body["total_pages"]:
            return items
        page += 1


async def wait_finished(
    client: httpx.AsyncClient, rec: Recorder, flow_name: str, expected: int, timeout: float
) -> list[dict[str, Any]]:
    """Poll until ``expected`` runs have finished or the timeout passes."""
    deadline = time.monotonic() + timeout
    while True:
        runs = await list_runs(client, rec, flow_name)
        done = sum(1 for r in runs if r["status"] in TERMINAL_STATUSES)
        if done >= expected or time.monotonic() > deadline:
            print(f"  {done}/{expected} runs finished", file=sys.stderr)
            return runs
        await asyncio.sleep(2)


async def reader(client: httpx.AsyncClient, rec: Recorder, stop: asyncio.Event) -> None:
    """What an open UI does: list recent runs and the flows."""
    while not stop.is_set():
        await rec.call(client, "list_runs", "GET", "/runs", params={"per_page": 50})
        await rec.call(client, "list_flows", "GET", "/flows")
        await asyncio.sleep(0.5)


async def open_loop(
    client: httpx.AsyncClient,
    rec: Recorder,
    flow_id: str,
    prefix: str,
    rate: float,
    seconds: float,
) -> int:
    """Start runs at a fixed rate, whatever the answers' latency."""
    total = int(rate * seconds)
    began = time.monotonic()
    tasks = []
    for i in range(total):
        delay = began + i / rate - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(
            asyncio.create_task(start_run(client, rec, flow_id, f"{prefix}-{i:05d}", "steady"))
        )
    await asyncio.gather(*tasks)
    return total


async def run_test(base_url: str, profile_name: str, timeout: float) -> dict[str, Any]:
    """Run every phase and return the results."""
    profile = PROFILES[profile_name]
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    names = {
        phase: f"perf-{profile_name}-{stamp}-{phase}" for phase in ("warmup", "steady", "burst")
    }
    sleep_total = profile.steps * profile.step_seconds
    rec = Recorder()
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=50)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client:
        # One flow per phase, so each phase's runs list apart by flow name.
        print("setup", file=sys.stderr)
        flows = {
            phase: await setup_flow(client, rec, name, profile) for phase, name in names.items()
        }

        print(f"warmup: {profile.warmup_runs} runs", file=sys.stderr)
        await asyncio.gather(
            *(
                start_run(client, rec, flows["warmup"], f"w-{i}", "warmup")
                for i in range(profile.warmup_runs)
            )
        )
        await wait_finished(
            client, rec, names["warmup"], profile.warmup_runs, profile.drain_timeout_seconds
        )

        print(
            f"steady: {profile.steady_rate}/s for {profile.steady_seconds} s, "
            f"{profile.readers} readers",
            file=sys.stderr,
        )
        stop = asyncio.Event()
        readers = [asyncio.create_task(reader(client, rec, stop)) for _ in range(profile.readers)]
        steady = await open_loop(
            client, rec, flows["steady"], "s", profile.steady_rate, profile.steady_seconds
        )

        # Drain the steady runs first, so the burst starts on an idle stack
        # and neither phase's numbers carry the other's queue.
        steady_runs = await wait_finished(
            client, rec, names["steady"], steady, profile.drain_timeout_seconds
        )

        print(f"burst: {profile.burst_runs} runs at once", file=sys.stderr)
        await asyncio.gather(
            *(
                start_run(client, rec, flows["burst"], f"b-{i:05d}", "burst")
                for i in range(profile.burst_runs)
            )
        )
        burst_runs = await wait_finished(
            client, rec, names["burst"], profile.burst_runs, profile.drain_timeout_seconds
        )
        stop.set()
        await asyncio.gather(*readers)
        warmup_runs = await list_runs(client, rec, names["warmup"])

    return {
        "meta": {
            "profile": profile_name,
            "started": stamp,
            "base_url": base_url,
            **asdict(profile),
        },
        "http": summarize_http(rec.samples),
        "runs": {
            "warmup": summarize_runs(warmup_runs, sleep_total),
            "steady": summarize_runs(steady_runs, sleep_total),
            "burst": summarize_runs(burst_runs, sleep_total),
        },
    }


def main(argv: list[str] | None = None) -> int:
    """Run the test, write the report, return 1 when it failed."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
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
    args = parser.parse_args(argv)

    results = asyncio.run(run_test(args.base_url, args.profile, args.timeout))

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
