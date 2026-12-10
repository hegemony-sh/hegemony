# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""CPU and memory of the perf stack while a load test runs.

Every few seconds (about 4) it takes one ``docker stats`` snapshot of the stack's
containers and reads the machine's own CPU and memory from ``/proc``. Each
sample carries the phase the driver was in, so the report can say what the
machine was doing at each load level.

``docker stats`` gives CPU as a percentage of one core, so 150% is one and a
half cores. The report shows it as CPUs (1.5), which reads the same way on a
4-CPU runner and a 32-CPU server. The machine's CPU is a percentage of all its
cores.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SIZE_RE = re.compile(r"^\s*([0-9.]+)\s*([KMGT]?i?B)\s*$")
_SIZE_MIB = {
    "B": 1 / 2**20,
    "KB": 1000 / 2**20,
    "KiB": 1 / 1024,
    "MB": 1000**2 / 2**20,
    "MiB": 1.0,
    "GB": 1000**3 / 2**20,
    "GiB": 1024.0,
    "TB": 1000**4 / 2**20,
    "TiB": 1024.0**2,
}


def parse_size_mib(text: str) -> float | None:
    """``103.9MiB`` or ``1.5GiB`` in MiB; None when it does not parse."""
    match = _SIZE_RE.match(text)
    if not match or match.group(2) not in _SIZE_MIB:
        return None
    return float(match.group(1)) * _SIZE_MIB[match.group(2)]


def parse_stats_line(line: str, prefix: str) -> tuple[str, float, float] | None:
    """One ``docker stats --format '{{json .}}'`` line: (service, CPUs, MiB).

    The Compose project prefix is dropped from the name, so
    ``hegemony-perf-worker-1`` reads ``worker-1``.
    """
    try:
        row = json.loads(line)
        cpu = float(row["CPUPerc"].rstrip("%")) / 100
        mem = parse_size_mib(row["MemUsage"].split("/")[0])
    except (ValueError, KeyError, AttributeError):
        return None
    if mem is None:
        return None
    name = row.get("Name", "?")
    return name.removeprefix(prefix), cpu, mem


def _proc_cpu_times() -> tuple[int, int] | None:
    """(busy, total) jiffies of all CPUs together, from /proc/stat."""
    try:
        first = Path("/proc/stat").read_text(encoding="ascii").splitlines()[0]
    except OSError:
        return None
    values = [int(v) for v in first.split()[1:9]]
    idle = values[3] + values[4]  # idle + iowait
    total = sum(values)
    return total - idle, total


def machine_info() -> dict[str, Any]:
    """CPU count, CPU model and memory of the machine the stack runs on.

    Hosted runners of one size differ in speed by up to twice; the model
    tells two runs on different hardware apart.
    """
    mem_total = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                mem_total = int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return {"cpus": os.cpu_count(), "cpu_model": cpu_model(), "memory_gib": mem_total}


def cpu_model(cpuinfo: str | None = None) -> str | None:
    """The CPU's model name from ``/proc/cpuinfo``, or None where it has none."""
    if cpuinfo is None:
        try:
            cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    for line in cpuinfo.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "model name" and value.strip():
            return " ".join(value.split())
    return None


def _proc_mem_used_gib() -> float | None:
    try:
        fields = {
            line.split(":")[0]: int(line.split()[1])
            for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
        }
        return (fields["MemTotal"] - fields["MemAvailable"]) / 1024 / 1024
    except (OSError, KeyError, ValueError, IndexError):
        return None


@dataclass
class ResourceSampler:
    """Samples the stack every ``interval`` seconds until stopped."""

    project: str = "hegemony-perf"
    # docker stats takes about 2 s itself, so a sample lands every 4 s or so.
    interval: float = 2.0
    phase: str = "setup"
    samples: list[dict[str, Any]] = field(default_factory=list)
    note: str | None = None

    async def _docker(self, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        return out.decode()

    async def api_processes(self) -> int | None:
        """How many server processes the stack's API container runs; None when unknown.

        Read from the container rather than taken from the setting: an image
        from before ``HEGEMONY_API_WORKERS`` runs one process whatever it is set to.
        """
        if shutil.which("docker") is None:
            return None
        ids = (
            await self._docker(
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={self.project}",
                "--filter",
                "label=com.docker.compose.service=api",
            )
        ).split()
        if len(ids) != 1:
            return None
        out = await self._docker("top", ids[0], "-eo", "args")
        return count_server_processes(out) if out.strip() else None

    async def run(self, stop: asyncio.Event) -> None:
        """Sample until ``stop`` is set."""
        if shutil.which("docker") is None:
            self.note = "docker not found: no CPU or memory figures"
            return
        began = time.monotonic()
        last_cpu = _proc_cpu_times()
        prefix = f"{self.project}-"
        while not stop.is_set():
            phase = self.phase
            ids = (
                await self._docker(
                    "ps", "-q", "--filter", f"label=com.docker.compose.project={self.project}"
                )
            ).split()
            containers: dict[str, dict[str, float]] = {}
            if ids:
                out = await self._docker("stats", "--no-stream", "--format", "{{json .}}", *ids)
                for line in out.splitlines():
                    parsed = parse_stats_line(line, prefix)
                    if parsed:
                        name, cpu, mem = parsed
                        containers[name] = {"cpus": cpu, "mem_mib": mem}
            now_cpu = _proc_cpu_times()
            machine_cpu = None
            if last_cpu and now_cpu and now_cpu[1] > last_cpu[1]:
                machine_cpu = 100 * (now_cpu[0] - last_cpu[0]) / (now_cpu[1] - last_cpu[1])
            last_cpu = now_cpu
            self.samples.append(
                {
                    "t": round(time.monotonic() - began, 1),
                    "phase": phase,
                    "containers": containers,
                    "machine_cpu_pct": machine_cpu,
                    "machine_mem_gib": _proc_mem_used_gib(),
                }
            )
            if not containers:
                print("resource sampler: no containers of the stack found", file=sys.stderr)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.interval)


def count_server_processes(top_output: str) -> int:
    """Server processes in an API container, from ``docker top ... -eo args``.

    With more than one, uvicorn starts each as a child through
    ``multiprocessing.spawn``; with one, it serves from its own process and
    starts no child.
    """
    children = sum(1 for line in top_output.splitlines() if "spawn_main" in line)
    return max(children, 1)


def _avg(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def summarize_samples(samples: list[dict[str, Any]], api_processes: int = 1) -> dict[str, Any]:
    """Average and peak CPU and memory, per service and for the machine.

    A service with one container is named without its replica number
    (``api``). A service with several keeps a row per replica and gets an
    ``(all)`` row adding them up, so one row says what all the workers cost.
    The busiest service is picked from the single services and the ``(all)``
    rows, so it names a part of the platform, not one replica. The fullest
    process (:func:`fullest_process`) is picked from the containers, as each
    worker replica is a process of its own.
    """
    cpus: dict[str, list[float]] = defaultdict(list)
    mems: dict[str, list[float]] = defaultdict(list)
    components: set[str] = set()
    for sample in samples:
        groups: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
        for name, value in sample["containers"].items():
            base = re.sub(r"-\d+$", "", name)
            groups[base].append((name, value["cpus"], value["mem_mib"]))
        for base, members in groups.items():
            if len(members) == 1:
                _, cpu, mem = members[0]
                cpus[base].append(cpu)
                mems[base].append(mem)
                components.add(base)
                continue
            for name, cpu, mem in members:
                cpus[name].append(cpu)
                mems[name].append(mem)
            total = f"{base} (all)"
            cpus[total].append(sum(m[1] for m in members))
            mems[total].append(sum(m[2] for m in members))
            components.add(total)
    machine_cpu = [s["machine_cpu_pct"] for s in samples if s["machine_cpu_pct"] is not None]
    machine_mem = [s["machine_mem_gib"] for s in samples if s["machine_mem_gib"] is not None]
    containers = {
        name: {
            "avg_cpus": _avg(cpus[name]),
            "peak_cpus": max(cpus[name]),
            "peak_mem_mib": max(mems[name]),
        }
        for name in sorted(cpus)
    }
    busiest = max(components, key=lambda n: containers[n]["avg_cpus"] or 0.0, default=None)
    return {
        "samples": len(samples),
        "machine": {
            "avg_cpu_pct": _avg(machine_cpu),
            "peak_cpu_pct": max(machine_cpu) if machine_cpu else None,
            "peak_mem_gib": max(machine_mem) if machine_mem else None,
        },
        "containers": containers,
        "busiest": busiest,
        "fullest": fullest_process(containers, api_processes),
        "api_processes": max(api_processes, 1),
    }


def summarize_by_phase(
    samples: list[dict[str, Any]], api_processes: int = 1
) -> dict[str, dict[str, Any]]:
    """:func:`summarize_samples` for each phase, in the order the phases ran."""
    phases: dict[str, list[dict[str, Any]]] = {}
    for sample in samples:
        phases.setdefault(sample["phase"], []).append(sample)
    return {phase: summarize_samples(items, api_processes) for phase, items in phases.items()}


# Parts that run as Python processes. One such process uses at most one CPU,
# however many the machine has, so it can be full while the machine is idle.
# The API runs as HEGEMONY_API_WORKERS processes in one container; every
# other container here is one process. Temporal and PostgreSQL use many
# threads or processes and have no such ceiling.
SINGLE_PROCESS_PARTS = ("api", "worker", "scheduler")


def fullest_process(
    containers: dict[str, dict[str, Any]], api_processes: int = 1
) -> dict[str, Any] | None:
    """The Python container closest to the CPUs its processes can use.

    ``share`` is its average CPUs over the number of processes it runs: 1.0
    means each process was busy all the time. With several API processes the
    share is their average; the kernel spreads connections, not requests, so
    one of them may be fuller.
    """
    best: dict[str, Any] | None = None
    for name, figures in containers.items():
        base = re.sub(r"-\d+$", "", name)
        if base not in SINGLE_PROCESS_PARTS or figures.get("avg_cpus") is None:
            continue
        processes = max(api_processes, 1) if base == "api" else 1
        share = figures["avg_cpus"] / processes
        if best is None or share > best["share"]:
            best = {
                "name": name,
                "cpus": figures["avg_cpus"],
                "processes": processes,
                "share": share,
            }
    return best
