<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Flow End-to-End Tests

The flow end-to-end tests run real flows through the whole stack: they save
and commit a flow through the REST API, start a run, and read back what the
run did. The run goes through the API, PostgreSQL, Temporal and a worker that
has the pinned step plugin wheels installed, as a deployment's would.

Every other flow test fakes a part. The engine tests run the workflow in a
Temporal test environment with stub activities, the API tests stop at the
database, and the plugins' own tests call a handler with a fake context. Only
here does a plugin release, or a change to how the engine routes, records or
resumes a run, show as a run that ends differently.

They cover the step plugins that need no outside system:

| Test (`tests/e2e/test_flows.py`) | Plugins and engine features |
| --- | --- |
| `test_fork_join_and_child_flow` | Set Variables, a fork whose branches run side by side, `general.sleep`, `flow.run` with an input mapped from the parent and an output handed back, an all-join, `evidence.assert` |
| `test_evidence_compare_matches_and_differs` | `evidence.compare` in the "must match" and "must differ" modes, and a mismatch taking its failure edge |
| `test_failed_step_without_failure_edge_fails_the_run` | A failed step with no failure edge fails the run; nothing after it runs |
| `test_failure_edge_recovers_the_run` | A failure edge recovers the run; the next step reads the failed step's output |
| `test_join_failure_policy` | A failed branch at an any-join that ignores failures, and at an all-join that propagates them |
| `test_approval_*` | An approval node that waits for a decision made through the API, approved and rejected |
| `test_connectivity_monitor_count_mode` | `monitor.connectivity` in count mode: the flow goes on while it samples, it takes exactly its samples, one target answers and one does not |

Each test asserts on what the run left behind: the run's status, each step
run's status, output and error, the artifacts, events, approvals, child runs
and monitor samples.

## Run them

Needs Docker with Compose and `uv`. Building the images takes most of the
time; the tests themselves take under a minute.

```bash
task test:e2e:flows                          # build, start, test, remove the stack
task test:e2e:flows -- --keep                # leave the stack running afterwards
task test:e2e:flows -- -- -k approval        # pass arguments to pytest
task test:e2e:flows -- --api-url http://127.0.0.1:18000   # test a running API, start nothing
```

`scripts/e2e/run_flows.py` starts the stack the
[load tests](performance-testing.md#the-test-stack) use (`scripts/perf/stack.sh`)
under its own Compose project, `hegemony-e2e-flows`, with one worker and the
API on a free loopback port, runs `tests/e2e`, and removes the stack and its
volumes whatever the outcome. When a test fails it writes the API's and the
worker's logs to `.e2e-flows/compose-logs.txt`. Set `HEGEMONY_E2E_DIR` to
keep the env file and the logs elsewhere. The stack's own settings apply too:
`HEGEMONY_PERF_IMAGE_TAG` tests a published release instead of building this
checkout, and `HEGEMONY_PERF_EXTRA_FILES` adds compose files. The two stacks
share the default subnet and the shared-workspace volume name, so do not run
the load-test stack and this one on the same machine at the same time.

The stack runs with authentication off, as the load-test stack does, so the
tests need no token; every request acts as the development user, a platform
admin. To test a stack with authentication on, start it yourself and pass its
URL with `--api-url` and a personal access token in `HEGEMONY_E2E_API_TOKEN`
(see [Personal Access Tokens](api-tokens.md)).

Without `HEGEMONY_E2E_API_URL`, which the script sets, every test in
`tests/e2e` is skipped, so `task test` never needs the stack. The tests carry
the `e2e` marker (`pytest -m e2e`). The monitor test also needs
`HEGEMONY_E2E_REACHABLE_IP`, an address the worker can reach (the script uses
the API container's), and is skipped without it.

## In CI

The `flow-e2e` job builds the images from the checkout and runs the script on
a GitHub-hosted runner, never on `CI_RUNNER`:

- `ci-heavy.yml`: on every push to `main`, weekly and on demand;
- `ci.yml`: on a pull request that changes the worker, the API routes the
  engine and the tests call, the plugin pins (`.github/plugin-pins.json`,
  `pyproject.toml`, `uv.lock`), the worker image, the stack, or the tests.

A skipped test fails the job, since it means the stack was not picked up.
When the job fails, the stack's logs are uploaded as `flow-e2e-compose-logs`.

## Known platform bugs

Two tests are marked `xfail(strict=True)`. Each asserts what the
documentation promises and fails on a bug that is not fixed yet. Strict means
the test fails as soon as the bug is fixed, so the fix removes the mark:

- `test_failed_run_names_the_failed_step`: a run that fails because a step
  failed with no failure edge has no `failed_at_step_id`, though the
  [notification templates](../features/notifications.md) document it as the
  step the run failed at.
- `test_approval_rejected_follows_the_rejected_output`: rejecting an approval
  outside a fork marks the run failed at once, and sends the failure
  notification, while the run still follows the Rejected output; the run then
  ends with the status of the terminal it reaches, keeping the rejection as its
  error.

## Adding a test

Add a test to `tests/e2e/test_flows.py`, or a module next to it, with the
`api` fixture from `tests/e2e/conftest.py`: `create_flow` saves and commits a
flow from nodes and edges, `start_run` starts it, `wait_finished` and
`wait_status` poll its status, and `detail` and `events` read it back. Give
every flow a node or step that only the scenario explains, and assert on what
the run recorded, not only on its status. Flow names carry a random prefix,
so the tests can share a stack and run in parallel.

A step plugin that talks to an outside system (a device, NetBox, Jira) is
tested against that system in its own repository, not here.
