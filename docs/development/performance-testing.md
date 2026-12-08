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

It runs weekly on a GitHub-hosted runner (`.github/workflows/perf.yml`), and
by hand from the Actions tab or on your own machine. A pull request that
changes the load test itself (`scripts/perf/`, the perf overlay or the
workflow) runs the `tiny` profile, so a broken tool is caught before it
merges. That run always uses a GitHub-hosted runner, even when `PERF_RUNNER`
is set, so a pull request's code never reaches a machine that outlives the job.

## What it reports

| Number | Meaning |
| --- | --- |
| HTTP p50 / p95 / p99 / max | Response time per route: start a run (timed apart for the steady and burst phases), list runs, list flows. p95 is the time 95% of requests finished within. |
| HTTP error rate | Share of requests that failed or answered 4xx/5xx. |
| Start delay | `started_at - created_at` of each run: how long it waited for a worker. The first number to grow when workers are short. |
| Overhead | Run duration minus the time it spent sleeping: the platform's own cost per run. |
| Makespan | From the first run created to the last run finished, per phase. For the burst, it is how fast the stack clears a queue. |
| Runs/min | Finished runs per minute over the phase. In the steady phase it equals the arrival rate while the stack keeps up, and falls below it when the stack saturates. |

The phases are:

1. **warmup**: a few runs, waited out, so caches and connection pools are warm;
2. **steady**: runs started at a fixed rate (open loop: a slow answer does not
   slow the arrivals), with readers listing runs and flows;
3. **drain**: wait until every steady run has finished, so the burst starts on
   an idle stack;
4. **burst**: many runs started at once, as a schedule or a webhook storm
   would, then waited out.

## Profiles

| Profile | Steady load | Burst | Readers | Use |
| --- | --- | --- | --- | --- |
| `tiny` | 1 run/s for 10 s | 5 | 1 | Check that the tooling works |
| `smoke` | 2 runs/s for 120 s | 50 | 4 | The weekly check on a hosted runner |
| `stress` | 5 runs/s for 300 s | 200 | 8 | Find where one machine saturates |

Each run is 3 steps of 1 s (1 step in `tiny`). The profiles and their limits
are in `scripts/perf/load.py`. A run fails when a limit breaks: an HTTP error
rate above 1-2%, a run that did not succeed, or a p95 start delay, overhead or
steady-phase run-start latency above the profile's ceiling. The ceilings are wide on
purpose, because a shared runner is noisy.

## Run it on GitHub

Actions → **Perf** → **Run workflow**. The inputs:

- **profile**: `smoke`, `stress` or `tiny`;
- **workers**: 1, 2 or 4 worker replicas;
- **image_tag**: a published release (for example `1.0.3`) to test instead of
  building the branch;
- **max_regression**: a fraction such as `0.5`. With it, the run also fails
  when a tracked number is that much worse than the last run of the same
  profile and worker count on `main`. Empty: the comparison is only reported.

The report is in the run's summary. The results are kept as an artifact
(`perf-<profile>-w<workers>`) for 90 days; the next run uses the newest one
from `main` as its baseline.

### What a hosted runner can tell you

A GitHub-hosted runner is a shared machine with 4 CPUs and 16 GB memory. The
database, Temporal, the API, the workers and the load driver all share it.

- **Use it for** catching a change that makes the platform clearly slower,
  and for comparing two branches or releases run close together.
- **Do not use it for** capacity figures. Identical runs differ by 20-50%,
  and small numbers (a start delay of 0.1 s) can double between two runs on
  the same machine. More worker replicas on the same 4 CPUs do not show what
  another machine would add.

For numbers worth quoting, register a dedicated self-hosted runner and set the
repository variable `PERF_RUNNER` to its label. The workflow then runs there,
unchanged.

## Run it locally

Needs Docker with Compose and `uv`. Each run takes about 5 minutes after the
images are built.

```bash
task perf:up                   # build this checkout, migrate, start (API on 127.0.0.1:18000)
task perf:run                  # smoke profile; PROFILE=tiny or PROFILE=stress for others
task perf:run -- --baseline old-results.json
task perf:down                 # remove the stack and its volumes
```

`scripts/perf/stack.sh` takes these settings from the environment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `HEGEMONY_PERF_IMAGE_TAG` | (empty: build this checkout) | Run a published release instead |
| `HEGEMONY_PERF_WORKERS` | `2` | Worker replicas |
| `HEGEMONY_PERF_API_PORT` | `18000` | Loopback port the API is published on |
| `HEGEMONY_PERF_DIR` | `.perf` | Where the generated env file lives |
| `HEGEMONY_PERF_EXTRA_FILES` | (empty) | More compose files to apply, e.g. `deploy/compose/docker-compose.otel.yml` for traces |

`scripts/perf/stack.sh stats` prints each container's CPU and memory; run it
during a test to see which part is busiest.

### The test stack

The stack is the production compose file, the Docker-in-Docker sandbox and
`deploy/compose/docker-compose.perf.yml`, under its own Compose project
(`hegemony-perf`) with its own env file. It starts only the API and the
workers and what they need; the UI and the scheduler stay down.

The env file is the production example with fresh random secrets, except that
`HEGEMONY_ENVIRONMENT` is `perf` and authentication is off, so the driver
needs no login. The API is published on loopback only. Run it on a disposable
machine, never next to a real deployment: it shares the
`hegemony-prod-shared-workspaces` volume name with a production stack on the
same host.

Because authentication is off, the numbers leave out token checks. With
Keycloak tokens, each request costs a little more.

## Reading the results

- **Start delay grows** while overhead stays flat: runs wait for a worker.
  Add worker replicas, or check Temporal's own CPU.
- **Overhead grows**: each step costs more. Look at the API's internal routes
  (the workers report every step through them) and the database.
- **Run-start latency grows**: the API or the database is the limit. Each API
  replica keeps up to 50 database connections (`HEGEMONY_DB_POOL_SIZE` 20 plus
  `HEGEMONY_DB_MAX_OVERFLOW` 30); compare that with PostgreSQL's
  `max_connections` before adding replicas.
- **Errors**: read the `perf-compose-logs` artifact of the failed run.

For several API replicas, see
[Multi-replica deployments](../deployment/production-hardening.md#multi-replica-deployments):
session tickets need Redis, and webhook rate limits count per replica.
