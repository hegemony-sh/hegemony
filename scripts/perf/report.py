# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The load test's Markdown report, for a CI step summary or a terminal.

Every chart is a Mermaid ``xychart-beta`` block, which GitHub renders in a job
summary; a terminal shows the block as text. Mermaid's xychart draws no
legend, so each chart holds one series, or one bar series and one line series
that its title names. Each chart sits next to a table with the same numbers,
so nothing is read off a chart alone.
"""

from __future__ import annotations

import json
import math
from typing import Any


def _fmt(value: float | None, digits: int = 2) -> str:
    return "–" if value is None else f"{value:.{digits}f}"


def _nice_max(values: list[float]) -> float:
    """A round axis top a little above the largest value."""
    top = max(values, default=0.0)
    if top <= 0:
        return 1.0
    magnitude = 10 ** math.floor(math.log10(top))
    for step in (1, 2, 2.5, 5, 10):
        if top * 1.05 <= step * magnitude:
            return step * magnitude
    return 10 * magnitude


def xychart(
    title: str,
    x_title: str,
    categories: list[str],
    y_title: str,
    bar: list[float | None] | None = None,
    line: list[float | None] | None = None,
    y_max: float | None = None,
) -> list[str]:
    """A Mermaid xychart block; points with no value are left out.

    The y axis starts at zero, so bar heights compare honestly.
    """
    keep = [
        i
        for i in range(len(categories))
        if (bar is None or bar[i] is not None) and (line is None or line[i] is not None)
    ]
    if len(keep) < 2:
        return []
    cats = [categories[i] for i in keep]
    series = {k: [float(v[i] or 0.0) for i in keep] for k, v in (("bar", bar), ("line", line)) if v}
    top = y_max or _nice_max([x for values in series.values() for x in values])
    out = [
        "```mermaid",
        "xychart-beta",
        f"    title {json.dumps(title)}",
        f"    x-axis {json.dumps(x_title)} [{', '.join(json.dumps(c) for c in cats)}]",
        f"    y-axis {json.dumps(y_title)} 0 --> {_num(top)}",
    ]
    for kind, values in series.items():
        out.append(f"    {kind} [{', '.join(_num(v) for v in values)}]")
    out += ["```", ""]
    return out


def _num(value: float) -> str:
    """Three significant digits, never in exponent form: Mermaid cannot parse ``2.09e+03``."""
    text = f"{float(f'{value:.3g}'):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _clock(seconds: float) -> str:
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def _thin(samples: list[dict[str, Any]], most: int) -> list[dict[str, Any]]:
    step = max(1, math.ceil(len(samples) / most))
    return samples[::step]


def _profile_line(meta: dict[str, Any]) -> str:
    parts = [f"Flow: {meta['steps']} × {meta['step_seconds']} s sleep"]
    if meta["steady_seconds"]:
        parts.append(f"steady {meta['steady_rate']:g} runs/s for {meta['steady_seconds']} s")
    if meta["burst_runs"]:
        parts.append(f"burst {meta['burst_runs']} runs")
    if meta["ramp_rates"]:
        rates = ", ".join(f"{r:g}" for r in meta["ramp_rates"])
        parts.append(f"ramp {rates} runs/s, {meta['ramp_step_seconds']} s each")
    if meta["ramp_bursts"]:
        parts.append("bursts of " + ", ".join(str(b) for b in meta["ramp_bursts"]))
    parts.append(f"{meta['readers']} readers")
    if meta.get("api_processes"):
        processes = f"{meta['api_processes']} API processes"
        requested = meta.get("api_processes_requested")
        if requested and requested != meta["api_processes"]:
            processes += f" ({requested} asked for; the image runs {meta['api_processes']})"
        parts.append(processes)
    machine = meta.get("machine") or {}
    if machine.get("cpus"):
        model = f" ({machine['cpu_model']})" if machine.get("cpu_model") else ""
        parts.append(
            f"machine: {machine['cpus']} CPUs{model}, "
            f"{_fmt(machine.get('memory_gib'), 1)} GiB memory"
        )
    return f"{meta['description']}. " + "; ".join(parts) + "."


def _headline(results: dict[str, Any]) -> list[str]:
    ramp = results.get("ramp")
    if not ramp:
        return []
    lines = ["### Limits found", ""]
    sustained = ramp.get("sustained_rate")
    lines.append(
        f"- **Highest start rate the stack kept up with: {_fmt(sustained, 1)} runs/s**"
        if sustained is not None
        else "- **The stack did not keep up even at the lowest rate.**"
    )
    kept = next((x for x in ramp["steps"] if x["rate"] == sustained), None)
    if kept and kept["runs"].get("peak_in_flight"):
        lines.append(f"- At that rate up to {kept['runs']['peak_in_flight']} runs were in flight")
    first_bad = next((s for s in ramp["steps"] if s["reasons"]), None)
    if first_bad:
        lines.append(
            f"- It fell behind at {first_bad['rate']:g} runs/s: " + "; ".join(first_bad["reasons"])
        )
    else:
        lines.append("- It kept up at every rate tried; raise `ramp_rates` to find the limit.")
    if first_bad and first_bad.get("resources"):
        lines += _limit_cause(first_bad["resources"])
    bursts = ramp.get("bursts") or []
    if bursts:
        largest = ramp.get("largest_burst_cleared")
        lines.append(
            f"- Largest burst cleared: {largest} runs" if largest else "- No burst cleared in time."
        )
    if ramp.get("bursts_note"):
        lines.append(f"- {ramp['bursts_note']}")
    return lines + [""]


# Above this share of all CPUs the machine itself is what runs out.
MACHINE_FULL_PCT = 75.0
# A Python process (the API's, a worker's) uses at most one CPU. One busy this
# share of the time is full, however idle the machine is. The part using the
# most CPUs is not the test: Temporal and PostgreSQL spread over many cores.
FULL_PROCESS_SHARE = 0.9


def _cpus_word(n: int) -> str:
    return "1 CPU" if n == 1 else f"{n} CPUs"


def fullest_cell(resources: dict[str, Any]) -> str:
    """The fullest Python process for a table cell: ``api 98% of 1 CPU``."""
    fullest = resources.get("fullest")
    if not fullest:
        return "–"
    return (
        f"{fullest['name']} {_fmt(100 * fullest['share'], 0)}% "
        f"of {_cpus_word(fullest['processes'])}"
    )


def _one_api_process_may_be_full(resources: dict[str, Any]) -> bool:
    """Whether one of several API processes could have been full, given their total."""
    if resources.get("api_processes", 1) < 2:
        return False
    api = resources["containers"].get("api") or {}
    return (api.get("avg_cpus") or 0.0) >= FULL_PROCESS_SHARE


def limit_cause(resources: dict[str, Any]) -> str:
    """One sentence on what ran out at the rate the stack fell behind."""
    machine = resources["machine"]["avg_cpu_pct"]
    busiest = resources.get("busiest")
    cpus = resources["containers"][busiest]["avg_cpus"] if busiest else None
    fullest = resources.get("fullest")
    usage = f"the machine used {_fmt(machine, 0)}% of its CPU on average"
    if busiest:
        usage += f"; the busiest part was `{busiest}` with {_fmt(cpus, 2)} CPUs"
    if fullest:
        usage += (
            f"; `{fullest['name']}` used {_fmt(fullest['cpus'], 2)} of the "
            f"{_cpus_word(fullest['processes'])} its processes can use"
        )
    if machine is not None and machine >= MACHINE_FULL_PCT:
        verdict = "The machine's CPU is close to full: more CPUs would likely raise the limit."
    elif fullest and fullest["share"] >= FULL_PROCESS_SHARE:
        verdict = (
            f"The machine had room, but `{fullest['name']}` was full: it is the likely bottleneck."
        )
        if fullest["name"] == "api":
            verdict += " More API processes (`HEGEMONY_API_WORKERS`) would likely raise the limit."
    elif _one_api_process_may_be_full(resources):
        # The average hides an uneven spread: the kernel hands each connection
        # to one process, so one can be full while the others idle.
        processes = resources["api_processes"]
        verdict = (
            f"No part was clearly full, but the API's {processes} processes together used "
            "90% or more of one CPU, and the kernel spreads connections unevenly: one of them "
            "may have been full. If not, the limit is elsewhere (Temporal's history "
            "shards, a lock, or waiting on the database)."
        )
    else:
        verdict = (
            "Neither the machine nor a Python process was full: the limit is elsewhere "
            "(Temporal's history shards, a lock, or waiting on the database)."
        )
    return f"At that rate {usage}. {verdict}"


def _limit_cause(resources: dict[str, Any]) -> list[str]:
    return [f"- {limit_cause(resources)}"]


def _runs_table(results: dict[str, Any]) -> list[str]:
    runs = results.get("runs") or {}
    if not runs:
        return []
    lines = [
        "### Runs",
        "",
        "| Phase | Runs | Statuses | Most in flight | Start delay p50 / p95 / max (s) "
        "| Overhead p50 / p95 / max (s) | Makespan (s) | Runs/min |",
        "| --- | ---: | --- | ---: | --- | --- | ---: | ---: |",
    ]
    for phase, s in runs.items():
        sd, ov = s["start_delay_s"], s["overhead_s"]
        statuses = ", ".join(f"{k} {v}" for k, v in sorted(s["statuses"].items()))
        lines.append(
            f"| {phase} | {s['count']} | {statuses} | {s.get('peak_in_flight', '–')} "
            f"| {_fmt(sd['p50'])} / {_fmt(sd['p95'])} / {_fmt(sd['max'])} "
            f"| {_fmt(ov['p50'])} / {_fmt(ov['p95'])} / {_fmt(ov['max'])} "
            f"| {_fmt(s['makespan_s'], 1)} | {_fmt(s['throughput_per_min'], 1)} |"
        )
    return lines + [""]


def _ramp_section(results: dict[str, Any]) -> list[str]:
    ramp = results.get("ramp")
    if not ramp or not ramp["steps"]:
        return []
    steps = ramp["steps"]
    lines = [
        "### Ramp: start rate against what the stack managed",
        "",
        "| Started runs/s | Runs | Most in flight | Finished runs/s | Start delay p95 (s) "
        "| Overhead p95 (s) | Run start p95 (ms) | Machine CPU avg (%) | Busiest part (CPUs) "
        "| Fullest process | Kept up? |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for s in steps:
        res = s.get("resources") or {}
        busiest = res.get("busiest")
        busy = f"{busiest} ({_fmt(res['containers'][busiest]['avg_cpus'])})" if busiest else "–"
        verdict = "yes" if not s["reasons"] else "no: " + "; ".join(s["reasons"])
        lines.append(
            f"| {s['rate']:g} | {s['runs']['count']} | {s['runs'].get('peak_in_flight', '–')} "
            f"| {_fmt(s['runs']['finish_rate'])} "
            f"| {_fmt(s['runs']['start_delay_s']['p95'])} | {_fmt(s['runs']['overhead_s']['p95'])} "
            f"| {_fmt(s['create_p95_ms'], 0)} "
            f"| {_fmt((res.get('machine') or {}).get('avg_cpu_pct'), 0)} | {busy} "
            f"| {fullest_cell(res)} | {verdict} |"
        )
    lines.append("")
    cats = [f"{s['rate']:g}" for s in steps]
    lines += xychart(
        "Finished runs/s (bars) against started runs/s (line)",
        "Started runs/s",
        cats,
        "Runs/s",
        bar=[s["runs"]["finish_rate"] for s in steps],
        line=[s["rate"] for s in steps],
    )
    lines += xychart(
        "p95 start delay: time a run waits for a worker",
        "Started runs/s",
        cats,
        "Seconds",
        line=[s["runs"]["start_delay_s"]["p95"] for s in steps],
    )
    lines += xychart(
        "p95 time for the API to accept a run",
        "Started runs/s",
        cats,
        "Milliseconds",
        line=[s["create_p95_ms"] for s in steps],
    )
    lines += xychart(
        "Machine CPU use, average per step",
        "Started runs/s",
        cats,
        "% of all CPUs",
        bar=[(s.get("resources") or {}).get("machine", {}).get("avg_cpu_pct") for s in steps],
        y_max=100,
    )
    return lines


def _bursts_section(results: dict[str, Any]) -> list[str]:
    bursts = (results.get("ramp") or {}).get("bursts") or []
    if not bursts:
        return []
    lines = [
        "### Bursts: many runs started at once",
        "",
        "| Runs at once | Time to clear (s) | Cleared runs/s | Run start p95 (ms) "
        "| Start delay p95 (s) | Machine CPU peak (%) | Cleared? |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for b in bursts:
        res = b.get("resources") or {}
        makespan = b["runs"]["makespan_s"]
        # Runs that finished, not runs started: a burst that timed out with
        # part of it unfinished must not report the whole burst as cleared.
        per_min = b["runs"]["throughput_per_min"]
        verdict = "yes" if not b["reasons"] else "no: " + "; ".join(b["reasons"])
        lines.append(
            f"| {b['size']} | {_fmt(makespan, 1)} "
            f"| {_fmt(per_min / 60 if per_min is not None else None)} "
            f"| {_fmt(b['create_p95_ms'], 0)} | {_fmt(b['runs']['start_delay_s']['p95'])} "
            f"| {_fmt((res.get('machine') or {}).get('peak_cpu_pct'), 0)} | {verdict} |"
        )
    lines.append("")
    lines += xychart(
        "Time to clear a burst",
        "Runs started at once",
        [str(b["size"]) for b in bursts],
        "Seconds",
        bar=[b["runs"]["makespan_s"] for b in bursts],
    )
    return lines


def _resources_section(results: dict[str, Any]) -> list[str]:
    res = results.get("resources")
    if not res:
        return []
    if res.get("note"):
        return ["### CPU and memory", "", res["note"], ""]
    samples = res["samples"]
    if not samples:
        return []
    lines = ["### CPU and memory", ""]
    timeline = _thin([s for s in samples if s["machine_cpu_pct"] is not None], 15)
    lines += xychart(
        "Machine CPU use over the test",
        "Time (m:ss)",
        [_clock(s["t"]) for s in timeline],
        "% of all CPUs",
        line=[s["machine_cpu_pct"] for s in timeline],
        y_max=100,
    )
    by_phase = res["by_phase"]
    lines += [
        "| Phase | Machine CPU avg / peak (%) | Machine memory peak (GiB) | Busiest part (CPUs) "
        "| Fullest process |",
        "| --- | ---: | ---: | --- | --- |",
    ]
    for phase, p in by_phase.items():
        busiest = p.get("busiest")
        busy = f"{busiest} ({_fmt(p['containers'][busiest]['avg_cpus'])})" if busiest else "–"
        lines.append(
            f"| {phase} | {_fmt(p['machine']['avg_cpu_pct'], 0)} / "
            f"{_fmt(p['machine']['peak_cpu_pct'], 0)} | {_fmt(p['machine']['peak_mem_gib'], 1)} "
            f"| {busy} | {fullest_cell(p)} |"
        )
    lines.append("")
    # The phase that worked the machine hardest says what runs out first.
    # Warmup is left out: its load is containers starting cold, not the test.
    heaviest = max(
        (k for k in by_phase if k != "warmup"),
        key=lambda k: by_phase[k]["machine"]["avg_cpu_pct"] or 0.0,
        default=None,
    )
    if heaviest:
        services = {
            n: v for n, v in by_phase[heaviest]["containers"].items() if v["avg_cpus"] is not None
        }
        names = [n for n in sorted(services, key=lambda n: -services[n]["avg_cpus"]) if n]
        names = [n for n in names if not _is_replica(n, services)]
        lines += xychart(
            f"CPUs used per part, average during {heaviest}",
            "Part of the stack",
            names,
            "CPUs",
            bar=[services[n]["avg_cpus"] for n in names],
        )
    overall = res["overall"]["containers"]
    lines += [
        "| Part | CPUs avg (whole test) | CPUs peak | Memory peak (MiB) |",
        "| --- | ---: | ---: | ---: |",
    ]
    for name, v in overall.items():
        lines.append(
            f"| {name} | {_fmt(v['avg_cpus'])} | {_fmt(v['peak_cpus'])} "
            f"| {_fmt(v['peak_mem_mib'], 0)} |"
        )
    return lines + [""]


def _is_replica(name: str, services: dict[str, Any]) -> bool:
    """``worker-1`` when ``worker (all)`` is also listed."""
    base, _, number = name.rpartition("-")
    return number.isdigit() and f"{base} (all)" in services


def _http_section(results: dict[str, Any]) -> list[str]:
    lines = [
        "<details><summary>HTTP requests by route</summary>",
        "",
        "| Route | Requests | Errors | p50 / p95 / p99 / max (ms) |",
        "| --- | ---: | ---: | --- |",
    ]
    for route, h in results["http"].items():
        lines.append(
            f"| {route} | {h['count']} | {h['errors']} | {_fmt(h['p50_ms'], 0)} / "
            f"{_fmt(h['p95_ms'], 0)} / {_fmt(h['p99_ms'], 0)} / {_fmt(h['max_ms'], 0)} |"
        )
    return lines + ["", "</details>", ""]


def _baseline_section(rows: list[dict[str, Any]] | None) -> list[str]:
    if rows is None:
        return []
    lines = [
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
        lines.append(f"| {r['metric']} | {_fmt(r['baseline'])} | {_fmt(r['current'])} | {change} |")
    return lines + [""]


def render_markdown(
    results: dict[str, Any], problems: list[str], rows: list[dict[str, Any]] | None
) -> str:
    """The whole report."""
    meta = results["meta"]
    lines = [
        f"## Load test: `{meta['profile']}` profile",
        "",
        _profile_line(meta),
        "",
        "**Result: " + ("FAILED" if problems else "passed") + "**",
        "",
    ]
    lines += [f"- {p}" for p in problems]
    if problems:
        lines.append("")
    lines += _headline(results)
    lines += _runs_table(results)
    lines += _ramp_section(results)
    lines += _bursts_section(results)
    lines += _resources_section(results)
    lines += _http_section(results)
    lines += _baseline_section(rows)
    return "\n".join(lines) + "\n"
