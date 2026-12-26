# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A client for the flow end-to-end tests: the public REST API of a live stack.

The tests run against a whole stack (API, PostgreSQL, Temporal and a worker
with the pinned step plugins), which ``scripts/e2e/run_flows.py`` starts and
names in ``HEGEMONY_E2E_API_URL``. Without it every test here is skipped, so
``task test`` never needs the stack.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

API_URL = os.environ.get("HEGEMONY_E2E_API_URL", "")
# Sent as a bearer token when set. The stack the runner starts has
# authentication off (as the load-test stack does), so it needs none.
API_TOKEN = os.environ.get("HEGEMONY_E2E_API_TOKEN", "")

TERMINAL_RUN_STATUSES = frozenset({"SUCCESS", "FAILED", "CANCELLED"})


class KnownPlatformBug(AssertionError):
    """The exact symptom of a known platform bug.

    A test marks itself ``xfail(raises=KnownPlatformBug, strict=True)`` and raises
    this only on that symptom, so any other failure still fails the test, and a
    fix makes it pass, which strict mode reports.
    """


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark every test here ``e2e``, and skip them all when no stack is named."""
    here = os.path.dirname(__file__)
    skip = pytest.mark.skip(reason="HEGEMONY_E2E_API_URL is not set; no live stack to test")
    for item in items:
        if str(item.fspath).startswith(here):
            item.add_marker(pytest.mark.e2e)
            if not API_URL:
                item.add_marker(skip)


def step(node_id: str, handler: str, config: dict[str, Any] | None = None, **extra: Any) -> dict:
    """A step node."""
    return {
        "id": node_id,
        "type": "step",
        "name": node_id,
        "handler": handler,
        "config": config or {},
        **extra,
    }


def edge(source: str, outcome: str, target: str) -> dict:
    """An edge from ``source``'s ``outcome`` to ``target``."""
    return {
        "id": f"{source}-{outcome}-{target}",
        "source": source,
        "source_outcome": outcome,
        "target": target,
    }


START = {"id": "start", "type": "start", "name": "Start"}


def terminal(node_id: str, status: str = "success") -> dict:
    """A terminal node ending the run with ``status``."""
    return {"id": node_id, "type": "terminal", "name": node_id, "terminal_status": status}


class FlowApi:
    """Create flows, start runs and read them back through the REST API."""

    def __init__(self, client: httpx.Client, prefix: str) -> None:
        self.client = client
        self.prefix = prefix

    def request(self, method: str, url: str, **kw: Any) -> Any:
        response = self.client.request(method, url, **kw)
        assert response.status_code < 400, (
            f"{method} {url}: HTTP {response.status_code}: {response.text[:2000]}"
        )
        return response.json() if response.content else None

    def create_flow(
        self,
        name: str,
        nodes: list[dict],
        edges: list[dict],
        **fields: Any,
    ) -> tuple[str, str]:
        """Create and commit a flow; return its id and full name."""
        full_name = f"{self.prefix}-{name}"
        flow = self.request(
            "POST",
            "/flows",
            json={"name": full_name, "graph": {"nodes": nodes, "edges": edges}, **fields},
        )
        self.request("POST", f"/flows/{flow['id']}/commit", json={"message": "e2e"})
        return flow["id"], full_name

    def start_run(self, flow_id: str, params: dict[str, Any] | None = None) -> str:
        body: dict[str, Any] = {"flow_id": flow_id}
        if params:
            body["params"] = params
        return self.request("POST", "/runs", json=body)["run_id"]

    def detail(self, run_id: str) -> dict[str, Any]:
        return self.request("GET", f"/runs/{run_id}")

    def wait_status(
        self, run_id: str, statuses: frozenset[str] | set[str], timeout: float = 180
    ) -> dict[str, Any]:
        """Poll the run until its status is one of ``statuses``; return its detail."""
        deadline = time.monotonic() + timeout
        while True:
            detail = self.detail(run_id)
            status = detail["run"]["status"]
            if status in statuses:
                return detail
            if status in TERMINAL_RUN_STATUSES or time.monotonic() > deadline:
                pytest.fail(
                    f"run {run_id} is {status}, expected one of {sorted(statuses)}: "
                    f"error={detail['run'].get('error_message')!r}, steps="
                    f"{[(s['step_id'], s['status'], s['error']) for s in detail['step_runs']]}"
                )
            time.sleep(1)

    def wait_finished(self, run_id: str, timeout: float = 180) -> dict[str, Any]:
        return self.wait_status(run_id, TERMINAL_RUN_STATUSES, timeout)

    def wait_until(
        self,
        run_id: str,
        done: Callable[[dict[str, Any]], bool],
        what: str,
        timeout: float = 180,
    ) -> dict[str, Any]:
        """Poll the run until ``done(detail)``, whatever its status; return its detail."""
        deadline = time.monotonic() + timeout
        while True:
            detail = self.detail(run_id)
            if done(detail):
                return detail
            if time.monotonic() > deadline:
                pytest.fail(
                    f"run {run_id} never got to {what}: status={detail['run']['status']}, "
                    f"steps={[(s['step_id'], s['status']) for s in detail['step_runs']]}"
                )
            time.sleep(1)

    def events(self, run_id: str) -> list[dict[str, Any]]:
        """Every event of a run, all pages."""
        events: list[dict[str, Any]] = []
        after: int | None = None
        while True:
            params = {"limit": 200} | ({"after_seq": after} if after is not None else {})
            page = self.request("GET", f"/runs/{run_id}/events", params=params)
            events += page["events"]
            if not page.get("has_more"):
                return events
            after = page["next_seq"]


def steps_by_id(detail: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """A run's step runs, grouped by node id, in the order they ran."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for step_run in sorted(detail["step_runs"], key=lambda s: s["sequence"]):
        grouped.setdefault(step_run["step_id"], []).append(step_run)
    return grouped


def only_step(detail: dict[str, Any], node_id: str) -> dict[str, Any]:
    """The one step run of ``node_id``."""
    runs = steps_by_id(detail).get(node_id, [])
    assert len(runs) == 1, f"{node_id}: expected one step run, got {runs}"
    return runs[0]


def output(step_run: dict[str, Any]) -> dict[str, Any]:
    """A step run's output, as later steps read it."""
    return (step_run.get("result_json") or {}).get("output") or {}


@pytest.fixture(scope="session")
def api() -> Iterator[FlowApi]:
    headers = {"Authorization": f"Bearer {API_TOKEN}"} if API_TOKEN else {}
    with httpx.Client(base_url=API_URL, headers=headers, timeout=30) as client:
        yield FlowApi(client, f"e2e-{uuid.uuid4().hex[:8]}")
