# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Temporal workflow-sandbox import regression tests.

The flow workflow (and everything it reaches at run time, like the engine's
step-handler registry lookup) must resolve through
``workflow.unsafe.imports_passed_through()`` at module import time. A deferred
``import`` executed while a workflow runs is re-imported INSIDE the sandbox,
where module-level side effects like ``threading.RLock()`` raise
``RestrictedWorkflowAccessError`` — this took down live flow runs once
(engine ``_get_handler_default_timeout`` used a function-level registry
import). These tests drive temporalio's actual sandbox importer; they use
private ``temporalio.worker.workflow_sandbox`` APIs on purpose and should be
updated alongside temporalio bumps.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

import pytest
from temporalio.worker.workflow_sandbox._importer import Importer
from temporalio.worker.workflow_sandbox._restrictions import (
    RestrictedWorkflowAccessError,
    RestrictionContext,
    SandboxRestrictions,
)

_PREFIXES = ("packages.core.step_handlers", "apps.worker")


@contextmanager
def _modules_restored(*prefixes: str) -> Iterator[None]:
    """Snapshot matching ``sys.modules`` entries and restore them afterwards.

    These tests force re-imports through the sandbox importer; without the
    restore, later tests would silently work against different module objects
    (fresh registries, lost registrations).
    """
    saved = {name: mod for name, mod in sys.modules.items() if name.startswith(prefixes)}
    try:
        yield
    finally:
        for name in [n for n in sys.modules if n.startswith(prefixes)]:
            del sys.modules[name]
        sys.modules.update(saved)


def _drop_cached(*prefixes: str) -> None:
    for name in [n for n in sys.modules if n.startswith(prefixes)]:
        del sys.modules[name]


def test_registry_import_at_workflow_runtime_is_restricted() -> None:
    """Pins the failure mode: a deferred registry import inside a running
    workflow hits the sandbox wall (this is why engine.py must import it at
    module scope)."""
    ctx = RestrictionContext()
    importer = Importer(SandboxRestrictions.default, ctx)
    with _modules_restored("packages.core.step_handlers"):
        with pytest.raises(RestrictedWorkflowAccessError), importer.applied():
            _drop_cached("packages.core.step_handlers")
            ctx.is_runtime = True
            try:
                importlib.import_module("packages.core.step_handlers.registry")
            finally:
                ctx.is_runtime = False


def test_flow_workflow_timeout_helpers_run_under_the_sandbox() -> None:
    """A FRESH sandbox import of the workflow module (cached copies dropped, so
    the passthrough is genuinely exercised) shares the outside registry state,
    and the engine's timeout helpers execute at workflow runtime."""
    from packages.core.step_handlers import registry as step_handler_registry

    # Registered OUTSIDE the sandbox (as worker boot does); only visible inside
    # if module-scope passthrough shares the registry instead of re-importing.
    class MetadataOnlyHandler:
        handler_id = "acme.sandboxprobe"
        supported_kinds = ("ACTION",)
        default_timeout_seconds = 1234  # heuristic would say 300
        run_timeout_field = "timeout_seconds"

    step_handler_registry.register_handler_class(MetadataOnlyHandler)
    ctx = RestrictionContext()
    importer = Importer(SandboxRestrictions.default, ctx)
    try:
        with _modules_restored(*_PREFIXES), importer.applied():
            _drop_cached("apps.worker")
            wf = importlib.import_module("apps.worker.flow_workflow")
            ctx.is_runtime = True
            try:
                engine_cls = wf.GraphExecutionEngine
                # Metadata wins over the id heuristic — proves the sandbox sees
                # the boot-time registration through the passthrough.
                assert engine_cls._get_handler_default_timeout("acme.sandboxprobe") == 1234
                assert engine_cls._get_handler_default_timeout("acme.upgrade.thing") == 7200
                assert engine_cls._get_handler_default_timeout("netcli.execute") == 300
                assert engine_cls._get_activity_heartbeat_timeout("flow.run", 7200) == timedelta(
                    seconds=600
                )
                assert engine_cls._get_activity_heartbeat_timeout("netcli.execute", 300) is None
                assert engine_cls._get_activity_heartbeat_timeout(
                    "container.run", 3600
                ) == timedelta(seconds=120)
                engine = engine_cls(
                    wf=object(),  # type: ignore[arg-type]
                    runtime=object(),  # type: ignore[arg-type]
                    flow_input=wf.FlowInput(
                        run_id="run-1",
                        flow_name="Sandbox",
                        target_devices_by_role={},
                        params={},
                        graph={},
                    ),
                )
                # The step's own time limit raises the step timeout.
                assert (
                    engine._resolve_step_timeout_seconds(
                        {"policy": {"timeout_sec": 330}},
                        "acme.sandboxprobe",
                        {"timeout_seconds": 1800},
                    )
                    == 1860
                )
            finally:
                ctx.is_runtime = False
    finally:
        step_handler_registry._HANDLER_TYPES.pop("acme.sandboxprobe", None)
