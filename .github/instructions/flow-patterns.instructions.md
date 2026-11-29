---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

description: "Use when working on flow definitions, graph nodes/edges, fork/join patterns, Temporal workflows, or execution engine logic."
applyTo: "apps/worker/flow_workflow.py,apps/worker/flow_graph_runtime.py,apps/api/schemas.py"
---
# Flow & Workflow Patterns

## Flow Graph Model

Flows use a graph-based model with `nodes` and `edges` (see `FlowGraphDefinition`).
Node types: `start`, `step`, `fork`, `join`, `approval`, `terminal`.

See `docs/features/connectivity-monitor.md` for monitor-specific patterns.

## Handler Registration

All step logic via **registered handlers** — never ad-hoc scripts:

```python
@register_handler
class MyHandler(BaseHandler):
    handler_id = "namespace.action"
    supported_kinds = [StepKind.CHECK]
    async def execute(self, ctx: HandlerContext) -> HandlerResult:
        # ctx.get_target_devices() for targets
        # Return HandlerResult(success=True, summary="...", evidence=[...])
```

## Token-Based Graph Scheduler

- `FlowExecutionWorkflow` → `GraphRuntime` manages execution tokens
- Tokens pass between nodes; multiple active tokens = parallel branches
- `StepRun` objects created dynamically via `create_step_run` activity

## Fork/Join

- Fork: spawns tokens to all child branches simultaneously
- Join modes: `all` (AND), `any` (OR — first success proceeds, rest cancelled)

## Failure Policies

- `FAIL_FAST`: stop on first failure
- `CONTINUE_ON_ERROR`: mark failed, continue remaining

## Trigger Limit

- `1` (default): first-arrival-wins
- `0`: unlimited (every token triggers execution)
- *N* (≥ 2): count-bounded

## Target Resolution

- `target_selectors: [{type: role, role: "upgraded_device"}]` — from flow context
- `targets: [{type: ip, addresses: ["8.8.8.8"]}]` — direct IP
