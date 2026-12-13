<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Performance Testing

A load test starts the whole stack on one machine, starts flow runs at it and
lists runs and flows as an open UI would, then reports how long things took.
It measures the platform, not the network: every run is a flow of
`general.sleep` steps, which the engine waits out on a durable Temporal timer,
so a run goes through the API, the database, Temporal and the workers and
needs no device.

It runs weekly on a GitHub-hosted runner (`.github/workflows/perf.yml`), by
hand from the Actions tab, on pull requests (below), or on your own machine.

## On a pull request

- **Add the `perf:ramp` label** to find the load limit of a pull request's
  code before it merges. The `ramp` profile runs (20-40 minutes), and again on
  each push while the label stays. Removing the label stops it running on
  later pushes; to stop a ramp already running, cancel its run in the Actions
  tab. Only people with write access can add labels, so only they can start
  one. Compare its limit with the last ramp on `main`.
- **A pull request that changes the load test itself** (`scripts/perf/`, the
  perf overlay or the workflow) runs the `tiny` profile, so a broken tool is
  caught before it merges.
- Any other pull request runs nothing beyond a few seconds of deciding so.

Pull request runs always use the standard GitHub-hosted runner, even when
`PERF_RUNNER` is set, so a pull request's code never reaches a machine that
outlives the job, and never a larger runner, which is billed. Adding another label does not start or cancel a run.

## What it reports

| Number | Meaning |
| --- | --- |
| HTTP p50 / p95 / p99 / max | Response time per route: start a run (timed apart for the steady and burst phases), list runs, list flows. p95 is the time 95% of requests finished within. |
| HTTP error rate | Share of requests that failed or answered 4xx/5xx. |
| Start delay | `started_at - created_at` of each run: how long it waited for a worker. The first number to grow when workers are short. |
| Overhead | Run duration minus the time it spent sleeping: the platform's own cost per run. |
| Most in flight | The most runs of a phase created but not yet finished at one moment. A run lasts 30 s, so at 3 runs/s about 90 are in flight: the open workflows, timers and database rows the stack holds at once. |
| Makespan | From the first run created to the last run finished, per phase. For a burst, it is how fast the stack clears a queue. |
| Runs/min | Finished runs per minute over the phase's makespan, so an average that includes the wait for the last runs: with 30 s runs, a healthy 1.5 runs/s steady phase of 120 s shows about 72, not 90. Compare it between runs of one profile; the ramp's finished runs/s is the saturation measure. |
| Cleared runs/s | In the bursts table, the burst's finished runs per second over its makespan: runs/min divided by 60. A burst that timed out counts only the runs that finished. |
| Finished runs/s | In a ramp step, runs finished per second between the first and last finish. It matches the start rate while the stack keeps up; when it falls behind, it is what the stack can actually finish. |
| CPU and memory | Sampled about every 4 s throughout: each part of the stack (`docker stats`, in CPUs, so 1.5 is one and a half cores) and the whole machine (`/proc`, in % of all CPUs). Worker replicas are also added up as `worker (all)`. |

The phases, each run when the profile sizes it:

1. **warmup**: a few runs, waited out, so caches and connection pools are warm;
2. **steady**: runs started at a fixed rate (open loop: a slow answer does not
   slow the arrivals), with readers listing runs and flows, then waited out so
   the next phase starts on an idle stack;
3. **burst**: many runs started at once, as a schedule or a webhook storm
   would, then waited out;
4. **ramp**: rising start rates, 90 s each, each waited out, stopping at
   the first rate the stack cannot keep up with;
5. **burst ladder**: bursts of rising size, stopping at the first that does
   not clear. If the last ramp step left runs unfinished, the ladder first
   waits up to 10 more minutes for them, and is skipped only if more than 5
   are still unfinished then.

## Profiles

| Profile | Load | Readers | Use |
| --- | --- | --- | --- |
| `tiny` | 1 run/s for 10 s, a burst of 5, a ramp of 1 and 2 runs/s | 1 | Check that the tooling works; runs on pull requests that change it |
| `smoke` | 1.5 runs/s for 120 s, then a burst of 50 | 4 | The weekly check on a hosted runner |
| `stress` | 5 runs/s for 300 s, then a burst of 200 | 8 | Hold a heavy load for five minutes |
| `ramp` | 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 16, 20 runs/s, then bursts of 25 to 800 | 4 | Find the highest load the machine keeps up with |

Each run is 5 steps of 6 s, 30 s in all (1 step of 1 s in `tiny`), so many
runs are in flight at once, as on a busy installation. The profiles and their
limits are in `scripts/perf/load.py`. The fixed-load profiles fail when a limit
breaks: an HTTP error rate above 1-2% overall or among one phase's run
starts, fewer runs than the API accepted, a run that did not succeed, or a p95
start delay, overhead or steady-phase run-start latency above the profile's
ceiling. The ceilings are wide on purpose, because a shared runner is noisy.

### Finding the limit: the ramp

A ramp step counts as more than the stack can take when any of these holds
(`saturation_reasons` in `scripts/perf/stats.py`):

- fewer than 85% of the started runs per second finish per second;
- the p95 start delay is above 10 s;
- the p95 overhead is above 20 s: runs started on time but finished late,
  which a burst of late finishes can hide from the finish rate;
- more than 2% of run starts fail;
- a run fails, or runs the API accepted are still unfinished 3 minutes after
  the step. A refused start counts as a failed start, not as a run to wait for.

The ramp stops at the first such step, and the report leads with the highest
rate it kept up with, why the next rate failed, how busy the machine was at
that rate, which part of the stack used the most CPU, and how full the
fullest Python process was. A Python process (the API's, a worker's) uses at
most one CPU however many the machine has, so it can be full while the
machine is idle; Temporal and PostgreSQL spread over many cores and have no
such ceiling. The report names, in order: a nearly full machine (75% or
more), else a Python part at 90% or more of the CPUs its processes can use,
else neither, which points at Temporal's history shards, a lock or database
waits. With several API processes the report only sees their total, and the
kernel hands each connection to one of them, unevenly. So when they used at
least one CPU together, it says that one of them may have been full. A ramp fails only if even its first rate is too much: the limit it
finds is the result.

The bursts work the same way. A burst never counts as falling behind for a
long start delay, because a queue is the point of a burst; it fails when its
runs do not all finish within 3 minutes, or one second per run if that is
longer. The runs of a burst advance together, so they finish late and close
together: on a 4-CPU runner none of an 800-run burst finishes in its first 3
minutes.

## Reading the report

The report is Markdown: tables, and Mermaid charts that GitHub draws in the
run summary (a terminal shows them as text). Every chart has a table with the
same numbers next to it. It has these sections, each when the profile ran the
phase behind it:

- **Limits found** (ramp): the headline above;
- **Runs**: the warmup, steady and burst phases;
- **Ramp**: a row per rate, and charts of finished against started runs per
  second, p95 start delay, p95 time to accept a run, and machine CPU, each by
  start rate;
- **Bursts**: a row per size and a chart of the time to clear each;
- **CPU and memory**: machine CPU over the whole test, a row per phase, CPUs
  per part during the busiest phase, and a row per part over the whole test;
- **HTTP requests by route**, folded;
- **Against the baseline**, when there is one.

## Run it on GitHub

Actions → **Perf** → **Run workflow**. The inputs:

- **profile**: `smoke`, `ramp`, `stress` or `tiny`;
- **workers**: 1, 2, 4 or 8 worker replicas;
- **api_workers**: 1, 2 or 4 API server processes (`HEGEMONY_API_WORKERS`);
- **runner**: `standard` (the free 4-CPU hosted runner), `8-core` or
  `16-core` (larger hosted runners, see below);
- **image_tag**: a published release (for example `1.0.3`) to test instead of
  building the branch;
- **max_regression**: a fraction such as `0.5`. With it, the run also fails
  when a tracked number is that much worse than the last run of the same
  profile, worker count and runner on `main`. Empty: the comparison is only
  reported.

The report is in the run's summary. The results, with every CPU and memory
sample, are kept as an artifact (`perf-<profile>-w<workers>`, `results.json`;
`-8core` or `-16core` is added for a larger runner, `-api<n>` for more API
processes) for 90 days; the next run
with the same inputs uses the newest one from this repository's `main` (not a
fork's) as its baseline, so each machine size is compared only with itself.
Manual runs with different inputs run side by side, so the same ramp can run
on both larger runners at once.

### What a hosted runner can tell you

A GitHub-hosted runner is a shared machine with 4 CPUs and 16 GB memory. The
database, Temporal, the API, the workers and the load driver all share it.

- **Use it for** catching a change that makes the platform clearly slower,
  and for comparing two branches or releases run close together.
- **Do not use it for** capacity figures. Identical runs differ by 20-50%,
  and small numbers (a start delay of 0.1 s) can double between two runs on
  the same machine. More worker replicas on the same 4 CPUs do not show what
  another machine would add.

### Larger runners

To see how the stack scales with the machine, run the workflow by hand with
**runner** `8-core` or `16-core`. These are GitHub-hosted larger runners: a
fresh machine for each job, as with the standard runner, but with more CPUs
and memory.

- An organization owner creates them once, under the organization's
  **Settings → Actions → Runners → New runner → New GitHub-hosted runner**:
  Ubuntu, x64, named `perf-8core` (8 cores) and `perf-16core` (16 cores), in a
  runner group this repository may use. The workflow asks for them by these
  names; without them, a run that picks one waits in the queue.
- They need a GitHub Team or Enterprise Cloud plan, and they are billed per
  minute even for a public repository; the free minutes of a plan do not
  apply. A ramp takes up to an hour, so one ramp costs roughly what an hour of
  that runner size costs. Check GitHub's current prices.
- Only a manual run uses them. Pull requests stay on the free runner; the
  weekly run uses `PERF_RUNNER` when it is set, and the free runner otherwise.
- With 16 CPUs, try more API processes and worker replicas too: on 8 and 16
  cores the limit stayed where the free runner's was, with the machine mostly
  idle and the API's one process full.

For a machine you run yourself, register a dedicated self-hosted runner and
set the repository variable `PERF_RUNNER` to its label. Manual runs with
**runner** `standard` and the weekly run then run there, unchanged.

## Run it locally

Needs Docker with Compose and `uv`. After the images are built, `smoke` takes
about 5 minutes and `ramp` up to an hour, depending on how far it gets.

```bash
task perf:up                   # build this checkout, migrate, start (API on 127.0.0.1:18000)
task perf:run                  # smoke profile; PROFILE=tiny, stress or ramp for others
task perf:run -- --baseline old-results.json
task perf:down                 # remove the stack and its volumes
```

`scripts/perf/stack.sh` takes these settings from the environment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `HEGEMONY_PERF_IMAGE_TAG` | (empty: build this checkout) | Run a published release instead |
| `HEGEMONY_PERF_WORKERS` | `2` | Worker replicas |
| `HEGEMONY_PERF_API_WORKERS` | `1` | API server processes (`HEGEMONY_API_WORKERS`); PostgreSQL's `max_connections` is raised to fit their pools |
| `HEGEMONY_PERF_API_PORT` | `18000` | Loopback port the API is published on |
| `HEGEMONY_PERF_DIR` | `.perf` | Where the generated env file lives |
| `HEGEMONY_PERF_EXTRA_FILES` | (empty) | More compose files to apply, e.g. `deploy/compose/docker-compose.otel.yml` for traces |
| `HEGEMONY_PERF_PROJECT` | `hegemony-perf` | Compose project name; the [flow end-to-end tests](flow-e2e-tests.md) run the same stack as `hegemony-e2e-flows` |

`scripts/perf/stack.sh stats` prints each container's CPU and memory; run it
during a test to see which part is busiest.

### The test stack

The stack is the production compose file, the Docker-in-Docker sandbox and
`deploy/compose/docker-compose.perf.yml`, under its own Compose project
(`hegemony-perf`) with its own env file. It starts only the API and the
workers and what they need; the UI and the scheduler stay down.

The env file is the production example with fresh random secrets, except that
`HEGEMONY_ENVIRONMENT` is `perf`, authentication is off, so the driver
needs no login, and trace export is off (`OTEL_EXPORTER_OTLP_ENDPOINT` is
empty), because the stack runs no OpenTelemetry collector. The API is published on loopback only. Run it on a disposable
machine, never next to a real deployment: it shares the
`hegemony-prod-shared-workspaces` volume name with a production stack on the
same host.

Because authentication and tracing are off, the numbers leave out token
checks and span export. With Keycloak tokens and a collector, each request
costs a little more.

## Reading the results

- **Start delay grows** while overhead stays flat: runs wait for a worker.
  Add worker replicas, or check Temporal's own CPU.
- **Overhead grows**: each step costs more. Look at the API's internal routes
  (the workers report every step through them) and the database.
- **Run-start latency grows**: the API or the database is the limit. If the
  fullest process is `api` near 100%, raise `HEGEMONY_API_WORKERS`. Each API
  process keeps up to 51 database connections (`HEGEMONY_DB_POOL_SIZE` 20,
  `HEGEMONY_DB_MAX_OVERFLOW` 30 and one extension listener); compare that with PostgreSQL's
  `max_connections` before adding processes or replicas.
- **Errors**: read the `perf-compose-logs` artifact of the failed run.

With a published release (`image_tag`) older than `HEGEMONY_API_WORKERS`, the
API runs one process whatever **api_workers** says. The load test counts the
processes in the API container and judges by that count; the report's first
line names both when they differ.

For several API processes or replicas, see
[Multi-replica deployments](../deployment/production-hardening.md#multi-replica-deployments):
session tickets need Valkey, and webhook rate limits count per replica.
