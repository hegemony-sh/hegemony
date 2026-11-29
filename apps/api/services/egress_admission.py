# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Egress admission over flow definitions, shared by routers and imports.

The admission rules for a flow's container egress policy exist in two shapes.
An API caller has a principal, so admission can *refuse*: grammar and
host-access conflicts are a 400 for everyone, widening beyond the flow policy
a 403 for non-admins (``_ensure_run_container_egress_authorized`` in
``routers/flows/lifecycle.py``). An import has no principal — the sync adapter
and git pull write ``definition_json`` on behalf of whatever is in the
repository — so admission must instead *transform*: treat the content as
non-admin-authored, clamp what a non-admin could not have saved, and report
every dropped rule (:func:`clamp_container_egress_for_import`).

The node-walking and rule-checking helpers live here rather than in the
router because the sync layer must not import from routers, and duplicating
the walk is exactly the kind of copy that drifts — a change to node discovery
would have to be made twice, and missing the second copy would silently stop
admitting policies while still enforcing them. The other checks both shapes
share live here for the same reason: a step handler this process does not
know, a container option or a target the step's handler does not take.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Iterable, Mapping
from typing import Any, cast

from pydantic import ValidationError

from packages.core.egress import (
    EGRESS_MODE_RANK,
    MAX_EGRESS_RULES,
    egress_rule_error,
    rule_covered_by,
)
from packages.core.enums import FlowGraphNodeType
from packages.core.step_handlers.registry import get_handler_type, is_container_backed_handler

from ..schemas import FlowEgressPolicy, FlowNetworkPolicy

logger = logging.getLogger(__name__)

RUN_CONTAINER_HANDLER = "container.run"

RUN_CONTAINER_HOST_ACCESS_FIELDS = {
    "network_mode",
    "attach_docker_socket",
    "privileged",
    "pid_mode",
    "extra_mounts",
}

STEP_EGRESS_FIELDS = ("egress_mode", "egress_allow", "egress_deny")

#: Options that mean something only to a step that launches a container. They
#: are admitted by field name on every node, whatever its handler: admission
#: cannot trust the handler id alone, because this process answers "not
#: container backed" for a handler whose wheel it lacks or failed to import,
#: while a worker that does load it would enforce whatever was stored.
CONTAINER_ADMISSION_FIELDS = frozenset({*STEP_EGRESS_FIELDS, *RUN_CONTAINER_HOST_ACCESS_FIELDS})

#: Step-node handlers the engine runs itself, without the handler registry.
ENGINE_STEP_HANDLERS = frozenset(
    {"control.approval", "control.decision", "control.pause", "control.wait_window"}
)


class EgressImportError(ValueError):
    """An imported definition fails egress admission outright.

    Raised for the conditions the API gate rejects *for everyone* — invalid
    grammar, an invalid flow policy, an egress policy combined with
    host-access options. There is no principal an import could hold that
    would make these acceptable, so the import item fails closed rather than
    being repaired into something the author never wrote.
    """


class HostAccessImportError(EgressImportError):
    """An import would add container host-access options its requester may not set.

    Saving those options is admin-only (``_ensure_run_container_host_access_authorized``
    in ``routers/flows/lifecycle.py``). A git pull is started by an operator, or
    by a run of a stale flow, and a platform sync or Configuration Exchange
    import by a non-admin or by the scheduler with no one behind it, so each
    may keep options an admin already stored on a step but not add or change
    them.
    """


def is_enabled_host_access_value(field: str, value: object) -> bool:
    """Return true when a run_container option grants extra host/container access."""
    if field in {"attach_docker_socket", "privileged"}:
        return value is True
    if field in {"network_mode", "pid_mode"}:
        return isinstance(value, str) and bool(value.strip())
    if field == "extra_mounts":
        return isinstance(value, list) and any(
            isinstance(item, str) and bool(item.strip()) for item in value
        )
    return False


def has_active_network_policy(policy: FlowNetworkPolicy) -> bool:
    """True when the policy actually restricts something.

    The schema default (``mode: open`` with no rules) is inert, so a payload
    carrying nothing but defaults is not persisted and the flow's definition
    stays byte-identical to before.
    """
    return policy.egress.mode != "open" or bool(policy.egress.deny)


def _graph_nodes(definition_json: dict[str, Any]) -> list[Any]:
    graph = definition_json.get("graph")
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    return nodes if isinstance(nodes, list) else []


def carries_container_admission_fields(values: object) -> bool:
    """Whether a node's ``params`` or ``config`` holds any container option."""
    return isinstance(values, dict) and any(field in values for field in CONTAINER_ADMISSION_FIELDS)


def is_container_admission_node(node: dict[str, Any]) -> bool:
    """Whether container admission applies to this node's ``params``.

    It does for ``container.run`` and every handler whose wheel declares
    ``container_backed``, and for any node whose params carry a container
    option at all, known handler or not (see
    :data:`CONTAINER_ADMISSION_FIELDS`).
    """
    return is_container_backed_handler(node.get("handler")) or carries_container_admission_fields(
        node.get("params")
    )


def iter_run_container_nodes(
    definition_json: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """Yield (node label, params) for every node under container admission.

    ``container.run`` and every handler whose wheel declares
    ``container_backed`` (the tool handlers built on its runner): each launches
    a container on the sandbox, so each is under the same egress admission.
    So is any node whose params carry a container option, whatever its
    handler (:func:`is_container_admission_node`).
    """
    result: list[tuple[str, dict[str, Any]]] = []
    for node in _graph_nodes(definition_json):
        if not isinstance(node, dict) or not is_container_admission_node(node):
            continue
        params = node.get("params")
        if not isinstance(params, dict):
            continue
        label = str(node.get("name") or node.get("id") or "unknown")
        result.append((label, params))
    return result


def iter_run_container_egress_params(
    definition_json: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """The subset of container.run nodes that declare egress fields.

    Derived from :func:`iter_run_container_nodes` rather than repeating its
    traversal: the two differ only by this filter, and a duplicated walk is
    exactly the kind that drifts — a change to node discovery (nested graphs,
    a renamed handler constant) would otherwise have to be made twice, and
    missing the second copy would silently stop *admitting* policies while
    still enforcing them.
    """
    return [
        (label, params)
        for label, params in iter_run_container_nodes(definition_json)
        if any(params.get(field) for field in STEP_EGRESS_FIELDS)
    ]


def node_config_violations(definition_json: dict[str, Any]) -> list[str]:
    """Labels of nodes whose ``node.config`` admission cannot accept.

    Container-backed steps read their options from ``params`` alone, so any
    ``node.config`` on them is refused. On every other node the engine merges
    ``node.config`` under ``params``, so a container option there would reach
    the step without admission reading it; those keys are refused too,
    whatever the handler.
    """
    violations: list[str] = []
    for node in _graph_nodes(definition_json):
        if not isinstance(node, dict):
            continue
        config = node.get("config")
        if config in (None, {}):
            continue
        if is_container_backed_handler(node.get("handler")) or (
            carries_container_admission_fields(config)
        ):
            violations.append(str(node.get("name") or node.get("id") or "unknown"))
    return violations


def unknown_step_handlers(definition_json: dict[str, Any]) -> list[str]:
    """``label: handler`` for every step node whose handler this process lacks.

    Admission decides from the local handler registry whether a step launches
    a container. For a handler this process does not know (its wheel is not
    installed here, or failed to import) the answer would be "no" while a
    worker that does load it runs a container, so authoring paths refuse the
    node instead of guessing. Stored flows stay readable.
    """
    unknown: list[str] = []
    for node in _graph_nodes(definition_json):
        if not isinstance(node, dict) or node.get("type") != FlowGraphNodeType.STEP.value:
            continue
        handler = node.get("handler")
        if not isinstance(handler, str) or not handler or handler in ENGINE_STEP_HANDLERS:
            continue
        if get_handler_type(handler) is None:
            label = node.get("name") or node.get("id") or "unknown"
            unknown.append(f"{label}: {handler}")
    return unknown


def undeclared_container_options(definition_json: dict[str, Any]) -> list[str]:
    """``label: handler: fields`` for container options a node's handler lacks.

    A known handler whose config schema does not declare an egress or
    host-access option ignores it (the tool handlers built on container.run's
    runner pass only their own fields to the container). Stored anyway, such
    a key would still trip the admin gate and the worker's host-access check,
    which fails the step at dispatch for an option that does nothing, and be
    silently ignored under an open policy. Unknown handlers are left to
    :func:`unknown_step_handlers`.
    """
    undeclared: list[str] = []
    for node in _graph_nodes(definition_json):
        if not isinstance(node, dict):
            continue
        params = node.get("params")
        handler = node.get("handler")
        if not carries_container_admission_fields(params) or not isinstance(handler, str):
            continue
        info = get_handler_type(handler) if handler else None
        if info is None:
            continue
        properties = info.config_schema.get("properties")
        declared = set(properties) if isinstance(properties, Mapping) else set()
        fields = sorted(
            field
            for field in cast(dict[str, Any], params)
            if field in CONTAINER_ADMISSION_FIELDS and field not in declared
        )
        if fields:
            label = node.get("name") or node.get("id") or "unknown"
            undeclared.append(f"{label}: {handler} has no option {', '.join(fields)}")
    return undeclared


def _step_targeting(node: object) -> tuple[str, Mapping[str, bool], list[dict[str, Any]]] | None:
    """``(handler, targeting, selectors)`` for a step node that has targets.

    None for any other node, a step without target selectors, or a handler
    this process does not know (:func:`unknown_step_handlers` reports those).
    """
    if not isinstance(node, dict):
        return None
    step = cast(dict[str, Any], node)
    handler = step.get("handler")
    selectors = step.get("target_selectors")
    if (
        step.get("type") != FlowGraphNodeType.STEP.value
        or not isinstance(handler, str)
        or not handler
        or not isinstance(selectors, list)
    ):
        return None
    info = get_handler_type(handler)
    if info is None:
        return None
    selectors = [cast(dict[str, Any], s) for s in selectors if isinstance(s, dict)]
    return (handler, info.targeting, selectors) if selectors else None


def _target_roles(selectors: list[dict[str, Any]]) -> list[str]:
    """The distinct role names a step's selectors name, in order."""
    roles = (selector.get("role") for selector in selectors if selector.get("type") == "role")
    return list(dict.fromkeys(role for role in roles if isinstance(role, str) and role))


def step_target_errors(node: object) -> list[str]:
    """Targets a step node carries that its handler says it does not take.

    A handler declares which targets its steps take (the SDK's ``targeting``)
    and the editor offers only those, but a definition can also come from the
    API, a git pull or an import. Two cases are refused. IP targets reach a
    handler only as ``ctx.step_target_ips``, which one that declares it takes
    none is not built to read. A handler that takes one target role is not
    built for several. Role targets on a handler that takes no roles are only
    warned about (:func:`step_target_warnings`).
    """
    targeting = _step_targeting(node)
    if targeting is None:
        return []
    handler, declared, selectors = targeting
    errors: list[str] = []
    if not declared.get("ips", True) and any(s.get("type") == "ip" for s in selectors):
        errors.append(f"{handler} takes no IP targets")
    roles = _target_roles(selectors)
    if not declared.get("multi_role", True) and len(roles) > 1:
        errors.append(f"{handler} takes one target role, not {len(roles)} ({', '.join(roles)})")
    return errors


def step_target_warnings(node: object) -> list[str]:
    """Role targets on a step whose handler says it takes none.

    Not refused: the step still gets those roles' devices as ``{{ device }}``
    and ``{{ devices }}`` in its settings, which flows use on purpose (a
    container step told which devices to work on).
    """
    targeting = _step_targeting(node)
    if targeting is None:
        return []
    handler, declared, selectors = targeting
    if declared.get("roles", True) or not _target_roles(selectors):
        return []
    return [
        f"{handler} takes no target roles; the step's roles still fill "
        "{{ device }} and {{ devices }} in its settings"
    ]


def unsupported_step_targets(definition_json: dict[str, Any]) -> list[str]:
    """``label: reason`` for every target a step's handler does not take.

    See :func:`step_target_errors`. Authoring paths and imports refuse these.
    """
    unsupported: list[str] = []
    for node in _graph_nodes(definition_json):
        for error in step_target_errors(node):
            label = node.get("name") or node.get("id") or "unknown"
            unsupported.append(f"{label}: {error}")
    return unsupported


def step_egress_rule_errors(label: str, params: dict[str, Any]) -> list[str]:
    """Grammar errors for one node's egress rule lists (empty when clean)."""
    errors: list[str] = []
    for field in ("egress_allow", "egress_deny"):
        rules = params.get(field)
        if rules is None:
            continue
        if not isinstance(rules, list):
            errors.append(f"{label}: '{field}' must be a list of rule strings")
            continue
        # Same cap FlowEgressPolicy applies, from the same constant. Step
        # params are free-form definition JSON with no model behind them, so
        # without this a saved flow could carry thousands of rules — each one
        # or two iptables specs in the chain build_firewall_script emits.
        if len(rules) > MAX_EGRESS_RULES:
            errors.append(
                f"{label}: '{field}' has {len(rules)} rules; the limit is {MAX_EGRESS_RULES}"
            )
            continue
        for index, rule in enumerate(rules):
            error = egress_rule_error(rule) if isinstance(rule, str) else "must be a string"
            if error:
                errors.append(f"{label}: '{field}[{index}]' {error}")
    mode = params.get("egress_mode")
    # Definition JSON is caller-supplied: a list or dict here is unhashable, so
    # the membership test below would raise TypeError and turn a bad request
    # into a 500. Reject the type first, then the value.
    if mode and (not isinstance(mode, str) or mode not in EGRESS_MODE_RANK):
        errors.append(
            f"{label}: 'egress_mode' must be one of {', '.join(sorted(EGRESS_MODE_RANK))}"
        )
        return errors

    # Coherence, mirroring FlowEgressPolicy._validate_coherence and the
    # container wheel's validate_config. Without these, incoherent shapes save
    # cleanly and are then silently discarded at dispatch — a step declaring
    # deny rules with no mode reads as "these are blocked" while
    # resolve_effective_egress returns the flow policy verbatim and drops
    # them, so the destination stays reachable and nothing reports it.
    allow = params.get("egress_allow") or []
    deny = params.get("egress_deny") or []
    has_rules = bool(allow) or bool(deny)
    if not mode:
        if has_rules:
            errors.append(
                f"{label}: 'egress_allow'/'egress_deny' require an explicit 'egress_mode' "
                "(they are ignored without one)"
            )
    elif mode == "deny-all" and has_rules:
        errors.append(f"{label}: 'deny-all' does not take allow/deny rules")
    elif mode == "allow-listed" and not allow:
        errors.append(
            f"{label}: 'allow-listed' requires at least one allow rule "
            "(use 'deny-all' to block all)"
        )
    elif mode == "open" and allow:
        errors.append(
            f"{label}: 'open' does not take allow rules (everything not denied is already allowed)"
        )
    return errors


def step_egress_widenings(
    label: str, params: dict[str, Any], flow_egress: FlowEgressPolicy
) -> list[str]:
    """Ways this node's egress params grant more than the flow policy allows.

    Steps may only narrow the flow policy: raising the mode rank (e.g. flow
    ``allow-listed`` → step ``open``) or allow-listing a destination no
    flow-level allow rule covers is a widening. Deny rules are unioned with
    the flow's, so step-level deny never widens.
    """
    widenings: list[str] = []
    mode = params.get("egress_mode")
    if not mode:
        # Unset means the step inherits the flow policy unchanged.
        return []
    if EGRESS_MODE_RANK[mode] > EGRESS_MODE_RANK[flow_egress.mode]:
        widenings.append(
            f"{label}: 'egress_mode: {mode}' is wider than the flow policy's '{flow_egress.mode}'"
        )
    elif mode == "allow-listed" and flow_egress.mode == "allow-listed":
        for rule in params.get("egress_allow") or []:
            if not rule_covered_by(rule, flow_egress.allow):
                widenings.append(
                    f"{label}: 'egress_allow' rule {rule!r} is not covered by "
                    "any flow-level allow rule"
                )
    return widenings


def _validated_flow_policy(definition_json: dict[str, Any]) -> FlowNetworkPolicy | None:
    raw = definition_json.get("network_policy")
    if not isinstance(raw, dict):
        return None
    try:
        return FlowNetworkPolicy.model_validate(raw)
    except ValidationError as exc:
        raise EgressImportError(f"flow network_policy is invalid: {exc}") from exc


def _host_access_conflicts(nodes: list[tuple[str, dict[str, Any]]]) -> list[str]:
    conflicts: list[str] = []
    for label, params in nodes:
        fields = sorted(
            field
            for field in RUN_CONTAINER_HOST_ACCESS_FIELDS
            if is_enabled_host_access_value(field, params.get(field))
        )
        if params.get("network_disabled") is True:
            fields.append("network_disabled")
        if fields:
            conflicts.append(f"{label}: {', '.join(fields)}")
    return conflicts


def _enabled_host_access_by_node(
    definition_json: dict[str, Any],
) -> dict[str, tuple[str, dict[str, Any]]]:
    """``{node id: (label, {field: value})}`` for each step granting host access."""
    result: dict[str, tuple[str, dict[str, Any]]] = {}
    for node in _graph_nodes(definition_json):
        if not isinstance(node, dict) or not is_container_admission_node(node):
            continue
        params = node.get("params")
        if not isinstance(params, dict):
            continue
        enabled = {
            field: params[field]
            for field in RUN_CONTAINER_HOST_ACCESS_FIELDS
            if field in params and is_enabled_host_access_value(field, params[field])
        }
        if enabled:
            label = str(node.get("name") or node.get("id") or "unknown")
            result[str(node.get("id") or label)] = (label, enabled)
    return result


def _set_values(values: Any) -> dict[str, Any]:
    """``values`` without its unset entries (None, empty): an export leaves them out."""
    if not isinstance(values, dict):
        return {}
    return {key: value for key, value in values.items() if value not in (None, {}, [], "")}


def _runs(node: Any) -> dict[str, Any] | None:
    """What a step runs: its handler, settings and files (None: no such step).

    Its place, name, tags, targets and policy only shape the values a run
    passes in, not the program; they are left out, and so are unset values,
    since a flow file and the stored flow spell those differently.
    """
    if not isinstance(node, dict):
        return None
    return {
        "handler": node.get("handler"),
        "params": _set_values(node.get("params")),
        "config": _set_values(node.get("config")),
        "mounted_files": node.get("mounted_files") or None,
    }


def _nodes_by_id(definition_json: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(node["id"]): node
        for node in _graph_nodes(definition_json)
        if isinstance(node, dict) and node.get("id") is not None
    }


def _steps_before(definition_json: dict[str, Any], node_id: str) -> set[str]:
    """Every step with a path to ``node_id``, as the engine mounts them by default.

    Termination edges carry no data and are not followed (as in
    ``GraphExecutionEngine._get_predecessor_step_ids``).
    """
    nodes = _nodes_by_id(definition_json)
    graph = definition_json.get("graph")
    edges = graph.get("edges") if isinstance(graph, dict) else None
    sources_of: dict[str, list[str]] = {}
    for edge in edges if isinstance(edges, list) else []:
        if not isinstance(edge, dict):
            continue
        if "termination" in str(edge.get("type") or edge.get("edge_type") or "").lower():
            continue
        source, target = edge.get("source"), edge.get("target")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        if source not in nodes:
            # A flow file writes the source as "<node>:<outcome>".
            source = source.split(":", 1)[0]
        sources_of.setdefault(target, []).append(source)
    before: set[str] = set()
    stack = list(sources_of.get(node_id, []))
    while stack:
        current = stack.pop()
        if current not in before:
            before.add(current)
            stack.extend(sources_of.get(current, []))
    # A flow file leaves out ``type: step``, the default.
    return {
        step_id
        for step_id in before
        if step_id in nodes
        and nodes[step_id].get("type", FlowGraphNodeType.STEP.value) == FlowGraphNodeType.STEP.value
    }


def _mounts_other_steps(node: dict[str, Any]) -> bool:
    """Whether the step mounts the artifacts or outputs of other steps.

    ``container.run`` mounts every step before it unless it names its own
    (``mounted_artifacts``/``mount_step_artifacts``, ``mounted_step_outputs``),
    as the engine does; other handlers mount only what they name.
    """
    raw = node.get("params")
    params = raw if isinstance(raw, dict) else {}
    defaults = node.get("handler") == "container.run"
    named_artifacts = "mounted_artifacts" in params or "mount_step_artifacts" in params
    if params.get("mounted_artifacts") or params.get("mount_step_artifacts"):
        return True
    if params.get("mounted_step_outputs"):
        return True
    return defaults and (not named_artifacts or "mounted_step_outputs" not in params)


def _changed_inputs(
    node_id: str, definition_json: dict[str, Any], baseline_json: dict[str, Any]
) -> str | None:
    """What a host-access step runs that differs from the baseline, or None.

    The step itself (anything but its place and name), and, when it mounts
    other steps' artifacts or outputs, every step before it: what those
    produce is what lands in the container.
    """
    nodes, baseline_nodes = _nodes_by_id(definition_json), _nodes_by_id(baseline_json)
    node, stored = nodes[node_id], baseline_nodes.get(node_id)
    ours, theirs = _runs(node), _runs(stored)
    if ours != theirs:
        if theirs is None or ours is None:
            return "the step itself"
        params, stored_params = ours["params"], theirs["params"]
        changed = {
            key for key in ("handler", "config", "mounted_files") if ours[key] != theirs[key]
        }
        changed |= {
            key
            for key in params.keys() | stored_params.keys()
            if params.get(key) != stored_params.get(key)
        }
        return ", ".join(sorted(changed))
    if not _mounts_other_steps(node):
        return None
    before = _steps_before(definition_json, node_id)
    if before != _steps_before(baseline_json, node_id):
        return "the steps before it, whose artifacts and outputs it mounts"
    changed_steps = sorted(
        str(nodes[step_id].get("name") or step_id)
        for step_id in before
        if _runs(nodes.get(step_id)) != _runs(baseline_nodes.get(step_id))
    )
    if changed_steps:
        return "steps whose artifacts and outputs it mounts (" + ", ".join(changed_steps) + ")"
    return None


def host_access_additions(
    definition_json: dict[str, Any], baseline_json: dict[str, Any] | None
) -> list[str]:
    """What an import changes that only an admin may change on host-access steps.

    One line per container step with an enabled host-access option:

    - ``"<step>: <field>, ..."`` for the options the same step (matched by
      node id) in the baseline lacks or sets to another value;
    - ``"<step>: <what> changed while it keeps <fields>"`` when the options
      are as stored but what the step runs is not: an unchanged option does
      not let anyone swap the image, command or files it runs with (see
      :func:`_changed_inputs`).
    """
    baseline_json = baseline_json or {}
    baseline = {
        node_id: enabled
        for node_id, (_label, enabled) in _enabled_host_access_by_node(baseline_json).items()
    }
    additions: list[str] = []
    for node_id, (label, enabled) in _enabled_host_access_by_node(definition_json).items():
        kept = baseline.get(node_id, {})
        fields = sorted(field for field, value in enabled.items() if kept.get(field) != value)
        if fields:
            additions.append(f"{label}: {', '.join(fields)}")
            continue
        changed = _changed_inputs(node_id, definition_json, baseline_json)
        if changed:
            additions.append(
                f"{label}: {changed} changed while it keeps {', '.join(sorted(enabled))}"
            )
    return additions


def _attachment_mounted(selectors: object, filename: str) -> bool:
    """Whether a step's ``mounted_files`` selection copies ``filename`` in.

    No selection (``None``) copies every attachment and an empty list copies
    none, as the worker reads it; a selector ending in ``/`` covers that folder
    recursively. Anything that is not a list counts as no selection.
    """
    if not isinstance(selectors, list):
        return True
    if not selectors:
        return False
    for selector in selectors:
        if not isinstance(selector, str):
            continue
        if selector.endswith("/") and filename.startswith(selector):
            return True
        if selector == filename:
            return True
    return False


def host_access_attachment_steps(
    definition_json: dict[str, Any] | None, filenames: Iterable[str]
) -> list[str]:
    """Host-access steps of ``definition_json`` that mount any of ``filenames``.

    One line per container step with an enabled host-access option whose
    attachment selection covers a changed, added or removed file, or, when
    the step mounts other steps' artifacts or outputs (see
    :func:`_mounts_other_steps`), whose steps before it mount one: what
    those produce lands in its container, as :func:`_changed_inputs` treats
    them. Changing those files changes what the step runs, so it takes the
    same admin authority as changing the step's host-access options.
    """
    names = sorted({name for name in filenames if name})
    if not names or not definition_json:
        return []
    nodes = _nodes_by_id(definition_json)

    def mounted_by(node: dict[str, Any]) -> list[str]:
        return [name for name in names if _attachment_mounted(node.get("mounted_files"), name)]

    def listed(files: list[str]) -> str:
        return ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")

    steps: list[str] = []
    for node_id, (label, enabled) in _enabled_host_access_by_node(definition_json).items():
        node = nodes.get(node_id, {})
        options = ", ".join(sorted(enabled))
        mounted = mounted_by(node)
        if mounted:
            steps.append(f"{label} ({options}) mounts {listed(mounted)}")
            continue
        if not _mounts_other_steps(node):
            continue
        feeding = {
            str(nodes[step_id].get("name") or step_id): files
            for step_id in _steps_before(definition_json, node_id)
            if (files := mounted_by(nodes[step_id]))
        }
        if feeding:
            fed = sorted({name for files in feeding.values() for name in files})
            steps.append(
                f"{label} ({options}) mounts the artifacts and outputs of "
                f"{', '.join(sorted(feeding))}, which mount {listed(fed)}"
            )
    return steps


def host_access_attachment_error(steps: list[str]) -> str:
    """Message for a refused attachment change (see :func:`host_access_attachment_steps`)."""
    return (
        "attachments mounted by a step with container host-access options can only "
        "be changed by an admin: " + "; ".join(steps)
    )


def refuse_host_access_attachment_changes_for_import(
    definition_json: dict[str, Any] | None, filenames: Iterable[str]
) -> None:
    """Raise :class:`HostAccessImportError` when an import changes mounted attachments.

    For an import whose requester is not an admin, as
    :func:`refuse_host_access_additions_for_import` is for the definition.
    """
    steps = host_access_attachment_steps(definition_json, filenames)
    if steps:
        raise HostAccessImportError(
            host_access_attachment_error(steps)
            + ". An admin can make the change in Hegemony, or run the pull or import."
        )


def refuse_host_access_additions_for_import(
    definition_json: dict[str, Any], baseline_json: dict[str, Any] | None
) -> None:
    """Raise :class:`HostAccessImportError` when an import changes what only admins may.

    For an import whose requester is not an admin: a step's host-access
    options may come back as stored only with the step itself, and the steps
    it mounts, unchanged (see :func:`host_access_additions`). Anything else
    is refused rather than dropped, since the step would not work without it
    and nothing would say why.
    """
    additions = host_access_additions(definition_json, baseline_json)
    if additions:
        raise HostAccessImportError(
            "container host-access options are restricted to admins, and this "
            "import would add or change them, or change what a step holding them "
            "runs: "
            + "; ".join(additions)
            + ". An admin can save them in Hegemony, or run the pull or import."
        )


def _strip_container_step_config(
    definition_json: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Drop what the API refuses in ``node.config`` from an imported definition.

    The API refuses ``node.config`` on every container-backed step, because
    admission reads their options from ``params`` alone. ``container.run`` is
    safe even if an import carries one — the engine never reads it — but the
    engine merges ``node.config`` under ``params`` for every other handler
    (it runs in the workflow sandbox and cannot ask the plugin registry which
    handlers are container backed). An egress rule hidden there would reach
    the tool step's container without admission ever seeing it, so imports
    drop the block, as a non-admin save could never have stored it. On any
    other node only the container options are dropped from ``node.config``
    (:data:`CONTAINER_ADMISSION_FIELDS`): the API refuses them there too.

    Returns the input unchanged (same object) when there is nothing to drop.
    """

    def _offends(node: object) -> bool:
        if not isinstance(node, dict):
            return False
        step = cast(dict[str, Any], node)
        handler = step.get("handler")
        if handler == RUN_CONTAINER_HANDLER:
            return False
        if is_container_backed_handler(handler):
            return step.get("config") not in (None, {})
        return carries_container_admission_fields(step.get("config"))

    if not any(_offends(node) for node in _graph_nodes(definition_json)):
        return definition_json, []

    stripped = copy.deepcopy(definition_json)
    reports: list[str] = []
    for node in stripped["graph"]["nodes"]:
        if not _offends(node):
            continue
        label = str(node.get("name") or node.get("id") or "unknown")
        if is_container_backed_handler(node.get("handler")):
            config = node.pop("config")
            keys = sorted(config) if isinstance(config, dict) else []
            reports.append(
                f"{label}: dropped node.config {keys} — container-backed steps take their "
                "options from params only"
            )
            continue
        config = node["config"]
        keys = sorted(field for field in config if field in CONTAINER_ADMISSION_FIELDS)
        for field in keys:
            del config[field]
        reports.append(
            f"{label}: dropped node.config {keys} — container options are admitted from params only"
        )
    return stripped, reports


def clamp_container_egress_for_import(
    definition_json: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Admit an imported definition as if a non-admin had authored it.

    Returns ``(definition, reports)``. When nothing needed clamping the input
    dict is returned unchanged (same object — callers diffing on identity or
    hash see a no-op); otherwise a deep copy with the widening step params
    narrowed, plus one human-readable report line per dropped field or rule.

    The transform mirrors :func:`step_egress_widenings` exactly, as a
    narrowing instead of a refusal:

    * a step whose ``egress_mode`` out-ranks the flow policy loses its whole
      egress block — the runtime clamps the mode anyway, and stored state
      should say what will actually be enforced rather than something wider;
    * an ``egress_allow`` rule no flow-level allow rule covers is removed;
      if that empties the list, the whole block goes (``allow-listed`` with
      no allow rules is incoherent), including the step's denies — which is
      why the report names everything that fell.

    Grammar errors, an invalid flow policy, egress combined with host-access
    options, a step whose handler this process does not know, a container
    option the step's handler does not declare, and a target the step's
    handler does not take (:func:`step_target_errors`) raise
    :class:`EgressImportError` instead: the API gate rejects those for
    *every* principal, so there is nothing an import could legitimately mean
    by them and repairing them would invent content the author never wrote.

    Every dropped rule is reported, never silently discarded. Silence here is
    not neutral: a dropped rule changes the resolved policy's digest, which
    changes the policy network, and the step simply loses connectivity with
    nothing anywhere saying why.
    """
    unknown = unknown_step_handlers(definition_json)
    if unknown:
        raise EgressImportError(
            "steps use handlers this API does not have installed: " + "; ".join(unknown)
        )
    undeclared = undeclared_container_options(definition_json)
    if undeclared:
        raise EgressImportError(
            "steps carry container options their handler does not take: " + "; ".join(undeclared)
        )
    unsupported = unsupported_step_targets(definition_json)
    if unsupported:
        raise EgressImportError(
            "steps carry targets their handler does not take: " + "; ".join(unsupported)
        )
    definition_json, config_reports = _strip_container_step_config(definition_json)
    egress_nodes = iter_run_container_egress_params(definition_json)
    flow_policy = _validated_flow_policy(definition_json)
    flow_policy_restricts = flow_policy is not None and has_active_network_policy(flow_policy)
    host_access_nodes = (
        iter_run_container_nodes(definition_json) if flow_policy_restricts else egress_nodes
    )
    if not egress_nodes and not host_access_nodes:
        return definition_json, config_reports

    grammar_errors: list[str] = []
    for label, params in egress_nodes:
        grammar_errors.extend(step_egress_rule_errors(label, params))
    if grammar_errors:
        raise EgressImportError(
            "container.run egress rules are invalid: " + "; ".join(grammar_errors)
        )

    conflicts = _host_access_conflicts(host_access_nodes)
    if conflicts:
        raise EgressImportError(
            "container.run egress policies cannot be combined with host-access "
            "options or network_disabled: " + "; ".join(conflicts)
        )

    flow_egress = flow_policy.egress if flow_policy is not None else FlowEgressPolicy()

    # Decide before copying: the common import carries no widening and must
    # come back as the very same object.
    if not any(step_egress_widenings(label, params, flow_egress) for label, params in egress_nodes):
        return definition_json, config_reports

    clamped = copy.deepcopy(definition_json)
    reports: list[str] = list(config_reports)
    for label, params in iter_run_container_egress_params(clamped):
        mode = params.get("egress_mode")
        if not mode:
            continue
        if EGRESS_MODE_RANK[mode] > EGRESS_MODE_RANK[flow_egress.mode]:
            dropped = {
                field: params.pop(field)
                for field in ("egress_mode", "egress_allow", "egress_deny")
                if field in params
            }
            reports.append(
                f"{label}: dropped step egress params {sorted(dropped)} — "
                f"'egress_mode: {mode}' is wider than the flow policy's "
                f"'{flow_egress.mode}' and imports are admitted as non-admin"
            )
            continue
        if mode == "allow-listed" and flow_egress.mode == "allow-listed":
            allow = params.get("egress_allow") or []
            kept = [rule for rule in allow if rule_covered_by(rule, flow_egress.allow)]
            uncovered = [rule for rule in allow if rule not in kept]
            if not uncovered:
                continue
            if kept:
                params["egress_allow"] = kept
                for rule in uncovered:
                    reports.append(
                        f"{label}: dropped 'egress_allow' rule {rule!r} — not covered "
                        "by any flow-level allow rule and imports are admitted as non-admin"
                    )
            else:
                # allow-listed with an empty allow list is incoherent, so the
                # whole block goes — the denies with it, which the report
                # names rather than letting them vanish.
                dropped = {
                    field: params.pop(field)
                    for field in ("egress_mode", "egress_allow", "egress_deny")
                    if field in params
                }
                reports.append(
                    f"{label}: dropped step egress params {sorted(dropped)} — no "
                    "'egress_allow' rule is covered by the flow-level allow list "
                    "and imports are admitted as non-admin"
                )
    return clamped, reports
