# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Canonical flow definition serialization / deserialization.

Single source of truth for transforming flow definitions between the compact
YAML export format (settings export + git ``flow.yaml``) and the fully
expanded form stored in ``definition_json``.

Export:  DB definition  →  ``serialize_flow_definition``  →  clean compact YAML
Import:  YAML / git     →  ``deserialize_flow_definition`` →  hydrated definition for DB
"""

from __future__ import annotations

import copy
import difflib
import logging
from typing import Any

import yaml
from pydantic import BaseModel
from pydantic_core import PydanticUndefined

from packages.core.flow_definition import normalize_form_key
from packages.core.step_handlers.registry import is_container_backed_handler
from packages.core.step_tags import (
    StepTagError,
    coerce_tag_value,
    parse_step_tags,
    validate_step_tags,
)

from ..schemas import (
    BranchCase,
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphNode,
    FlowRunLimits,
    InterfaceGraph,
    StepPolicy,
    graph_annotation_errors,
)
from .egress_admission import CONTAINER_ADMISSION_FIELDS
from .sync._shared.yaml_safe import YAML_NO_WRAP

logger = logging.getLogger(__name__)

# ────────────────────────────────────────────────────────────
# Canonical flow defaults — single source of truth
# ────────────────────────────────────────────────────────────
# Every field stripped from nodes / edges on export is explicit here.
# Callers emit ``FLOW_DEFAULTS`` at the export root (not per-flow) so the
# YAML is self-documenting; merged back per-item on import (explicit fields win).

FLOW_DEFAULTS: dict[str, dict[str, Any]] = {
    "node": {
        "type": "step",
        "tags": {},
        "handler": None,
        "policy": None,
        "mounted_files": None,
        "transport": None,
        "trigger_limit": None,
        "join_mode": None,
        "failure_policy": None,
        "cancel_policy": None,
        "branch_mode": None,
        "cases": None,
        "value_expr": None,
        "loop_mode": None,
        "condition": None,
        "count": None,
        "items_expr": None,
        "max_iterations": None,
        "iteration_delay_sec": None,
        "collect": None,
        "on_body_failure": None,
        "max_parallel_iterations": None,
        "parallel_failure_policy": None,
        "loop_ref": None,
        "assignments": None,
        "terminal_status": None,
        "scope_id": None,
        "position_x": 0,
        "position_y": 0,
        "port_anchors": None,
        "target_selectors": [],
        "params": {},
        "config": {},
    },
    "edge": {
        "type": "execution",
        "label": None,
        "label_offset": None,
        "waypoints": None,
    },
    # Form Interface Builder graph (definition_json["form"]).
    # Stripped on export like step-graph nodes/edges; hydrated on import via
    # the InterfaceGraph pydantic model (whose defaults these mirror).
    "interface_node": {
        "parent_id": None,
        "width": None,
        "height": None,
        "position_x": 0,
        "position_y": 0,
    },
    "interface_node_data": {
        "label": None,
        "description": None,
        "field_id": None,
        "field_type": None,
        "required": False,
        "default_value": None,
        "config": {},
        "runtime_layout": None,
        "collapsible": False,
    },
    "interface_edge": {
        "relations": [],
        "label": None,
    },
}


# ────────────────────────────────────────────────────────────
# Internal helpers
# ────────────────────────────────────────────────────────────


# Where a node kept its tags before the map was called ``tags``: for a while
# a map named ``labels``, and before that ``phase`` and ``kind`` as fields of
# their own. This is the export shape from before migration 053 — git-synced
# flow files and saved bundles still carry it — so import upgrades it here,
# the one place that still reads those keys. The API refuses them, runtime
# readers (``node_tags``) look at ``tags`` alone, and migration 053 rewrote
# what was stored.
_RETIRED_TAG_MAP_KEYS: tuple[str, ...] = ("labels",)
_RETIRED_TAG_FIELDS: tuple[str, ...] = ("phase", "kind")


def _upgrade_node_tags(node: dict) -> None:
    """Bring an imported node's tags to the current shape (in-place).

    An explicit ``tags`` map wins, a retired ``labels`` map fills in behind
    it, and the retired ``phase``/``kind`` fields after that; every retired
    key is removed, and ``None`` (what an old bundle's embedded
    ``flow_defaults.node`` hands every node) is no tag. Scalars are rendered
    as text the way the API stores them, so a YAML ``retries: 3`` stores as
    ``"3"``. The map is always written, even when empty, so the hydrated
    form matches an editor-saved node.

    Import is a write like a save, so each map is read the strict way the
    API reads one — a list where a map should be, or YAML keys ``1`` and
    ``"1"`` side by side, are refused rather than quietly emptied or
    collapsed — and the merged result is held to the author's contract. A
    bundle whose step carries a map the editor would refuse is refused
    here, naming the node, rather than stored and then failed at the step's
    first run.
    """
    try:
        tags = parse_step_tags(node.pop("tags", None))
        for key in _RETIRED_TAG_MAP_KEYS:
            for name, value in parse_step_tags(node.pop(key, None)).items():
                tags.setdefault(name, value)
        for field in _RETIRED_TAG_FIELDS:
            value = node.pop(field, None)
            if value is not None:
                tags.setdefault(field, coerce_tag_value(field, value))
        validate_step_tags(tags)
    except StepTagError as exc:
        raise ValueError(f"Invalid tags on node '{node.get('id')}': {exc}") from exc
    node["tags"] = tags


def _foldable_config_keys(node: dict) -> list[str]:
    """The keys of a node's deprecated ``config`` that belong in ``params``.

    None on a container-backed step: it reads ``params`` alone, so a save
    refuses its ``config`` and an import drops it
    (``egress_admission._strip_container_step_config``). Moving it into
    ``params`` would turn settings the engine never read into live ones.
    Container options (:data:`CONTAINER_ADMISSION_FIELDS`) stay where they
    are on every node for the same reason: admission refuses or drops them
    there.

    None when ``params`` is there but is not a mapping: replacing it would
    hide the mistake from the schema check that reports it.
    """
    config = node.get("config")
    if not isinstance(config, dict) or not config:
        return []
    if "params" in node and not isinstance(node["params"], dict):
        return []
    if is_container_backed_handler(node.get("handler")):
        return []
    return [key for key in config if key not in CONTAINER_ADMISSION_FIELDS]


def fold_step_config_into_params(node: dict) -> list[str]:
    """Move a node's deprecated ``config`` keys into ``params`` (in-place).

    ``params`` is the one place for a step's handler settings; the editor
    reads nothing else. A key in both keeps its ``params`` value, the same
    ``{**config, **params}`` the worker computes, so what the step runs does
    not change. ``config`` is left empty, or holding only what
    :func:`_foldable_config_keys` leaves for admission to refuse or drop.
    Returns the keys moved, sorted; empty when nothing moved.
    """
    keys = _foldable_config_keys(node)
    if not keys:
        return []
    # New maps rather than edits in place: a YAML alias (``config: *shared``)
    # can hand several nodes the same dict, and deepcopy keeps that sharing.
    config = node["config"]
    params = node.get("params")
    moved = set(keys)
    merged = {key: config[key] for key in keys}
    if isinstance(params, dict):
        merged.update(params)
    node["params"] = merged
    node["config"] = {key: value for key, value in config.items() if key not in moved}
    return sorted(keys)


def legacy_step_config_warnings(definition: object, *, flow_name: str) -> list[str]:
    """One warning per node of *definition* that keeps settings under ``config``.

    Read from the definition as it arrived (a bundle, the YAML tab): hydrating
    it moves these keys into ``params`` (:func:`deserialize_flow_definition`),
    and the warning tells the author to do the same in the source. Reads only.
    """
    graph = _get_graph(definition) if isinstance(definition, dict) else None
    nodes = graph.get("nodes") if graph is not None else None
    warnings: list[str] = []
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict):
            continue
        keys = sorted(_foldable_config_keys(node))
        if not keys:
            continue
        label = node.get("name") or node.get("id") or "unknown"
        warnings.append(
            f"Flow '{flow_name}': step '{label}' sets {', '.join(keys)} under the deprecated "
            "'config' key; they are stored under 'params' instead (a key in both keeps its "
            "'params' value). Write them under 'params' in the source."
        )
    return warnings


def _clean_flow_settings(definition: dict) -> None:
    """Drop flow-level settings a save writes at their default (in-place).

    Execution affinity and worker, an empty ``outputs`` map, and run limits
    with every limit at its default all mean what their absence means.
    """
    _drop_schema_defaults(
        definition,
        FlowDefinitionCreate,
        skip=frozenset(FlowDefinitionCreate.model_fields)
        - {"execution_affinity", "execution_worker"},
    )
    if definition.get("outputs") == {}:
        del definition["outputs"]
    run_limits = definition.get("run_limits")
    if isinstance(run_limits, dict):
        _drop_schema_defaults(run_limits, FlowRunLimits)
        if not run_limits:
            del definition["run_limits"]


def _schema_default(model: type[BaseModel], field: str) -> tuple[bool, Any]:
    """``(True, default)`` for a field of *model* that has a default, else ``(False, None)``.

    The default is in its stored (JSON) form: an enum default as its value.
    """
    info = model.model_fields.get(field)
    if info is None:
        return False, None
    default = info.get_default(call_default_factory=True)
    if default is PydanticUndefined:
        return False, None
    return True, getattr(default, "value", default)


def _drop_schema_defaults(
    item: dict, model: type[BaseModel], *, skip: frozenset[str] = frozenset()
) -> None:
    """Drop the fields of *item* whose value is *model*'s default (in-place).

    A save stores every field of the model, an import only what the file
    names; the definition means the same either way, because whatever reads it
    treats a missing field as the model default. Dropping them here makes both
    export to the same YAML, so the first save of an imported flow is not a
    Git commit full of nulls and a pull does not read it as a change.
    """
    for field in [key for key in item if key not in skip]:
        has_default, default = _schema_default(model, field)
        if has_default and _matches_default(item[field], default):
            del item[field]


def _whole_numbers_as_int(item: dict, fields: tuple[str, ...]) -> None:
    """Write whole-number canvas coordinates as integers (in-place).

    A save stores them as floats (``3825.0``), a file usually as integers
    (``3825``): the same position, which should export the same way.
    """
    for field in fields:
        value = item.get(field)
        if isinstance(value, float) and value.is_integer():
            item[field] = int(value)


#: Node fields cleaned by :data:`FLOW_DEFAULTS` (or identity), which the
#: schema-default pass leaves to that table: it is written at the export root
#: and merged back on import, so it, not the schema, decides those fields.
_NODE_FIELDS_OUTSIDE_SCHEMA_PASS = frozenset({"id", "type", "name"})


def _clean_node(node: dict) -> None:
    """Strip default-valued fields from a single node (in-place)."""
    # Strip editor-only fields that are never exported
    node.pop("collapsed", None)

    # Strip null canvas dimensions — absent means React Flow auto-sizing,
    # identical to None; non-null values (custom-sized nodes) are kept.
    if node.get("width") is None:
        node.pop("width", None)
    if node.get("height") is None:
        node.pop("height", None)

    # No moved ports is the same as none listed.
    if node.get("port_anchors") == {}:
        del node["port_anchors"]

    # Promote position from legacy ui sub-dict before dropping it
    ui = node.get("ui")
    if isinstance(ui, dict):
        for field in ("position_x", "position_y"):
            if field in ui and field not in node:
                node[field] = ui[field]
    node.pop("ui", None)

    _whole_numbers_as_int(node, ("position_x", "position_y"))

    # Step policy and branch cases: a save writes every field of their models.
    policy = node.get("policy")
    if isinstance(policy, dict):
        _drop_schema_defaults(policy, StepPolicy)
        if not policy:
            # An empty policy reads exactly like none (``policy or {}``).
            del node["policy"]
    cases = node.get("cases")
    if isinstance(cases, list):
        for case in cases:
            if isinstance(case, dict):
                _drop_schema_defaults(case, BranchCase)

    # Node fields the defaults table does not cover (execution affinity and
    # the like): dropped at their schema default.
    _drop_schema_defaults(
        node,
        FlowGraphNode,
        skip=_NODE_FIELDS_OUTSIDE_SCHEMA_PASS | frozenset(FLOW_DEFAULTS["node"]),
    )

    # Null / boolean / zero / empty-container defaults
    for field, default in FLOW_DEFAULTS["node"].items():
        if field not in node:
            continue
        val = node[field]
        # Identity for None/False singletons, equality for numerics (0 vs 0.0)
        if _matches_default(val, default):
            del node[field]


def _clean_annotations(graph: dict) -> None:
    """Drop empty canvas-note data from a graph (in-place).

    An empty note list is the same as none, so a flow without notes exports
    exactly as it did before notes existed; inside each note, unset optional
    fields (``width``, ``height``, ``scope_id``) are dropped.
    """
    annotations = graph.get("annotations")
    if not annotations:
        graph.pop("annotations", None)
        return
    for note in annotations:
        if isinstance(note, dict):
            for key in [key for key, value in note.items() if value is None]:
                del note[key]
            _whole_numbers_as_int(note, ("position_x", "position_y"))


def _clean_edge(edge: dict) -> None:
    """Strip default-valued fields from a single edge (in-place)."""
    for field, default in FLOW_DEFAULTS["edge"].items():
        if field in edge and _matches_default(edge[field], default):
            del edge[field]

    # An empty waypoint list means "no manual routing" — same as absent.
    if edge.get("waypoints") == []:
        del edge["waypoints"]
    for waypoint in edge.get("waypoints") or []:
        if isinstance(waypoint, dict):
            _whole_numbers_as_int(waypoint, ("x", "y"))
    if isinstance(edge.get("label_offset"), dict):
        _whole_numbers_as_int(edge["label_offset"], ("x", "y"))

    # Edges have no identity beyond (source, outcome, target, type); drop the
    # legacy client-minted id so exports stop carrying meaningless churn.
    edge.pop("id", None)

    # Compact notation: merge source + source_outcome → "node_id:outcome"
    source = edge.get("source")
    outcome = edge.pop("source_outcome", None)
    if source and outcome is not None:
        edge["source"] = f"{source}:{outcome}"

    # Strip editor-only ui sub-dict entirely (edges no longer carry ui)
    edge.pop("ui", None)


def _apply_defaults_to_items(items: list[dict], defaults: dict[str, Any]) -> None:
    """Merge defaults into each item — explicit fields win (in-place)."""
    for item in items:
        for field, default_val in defaults.items():
            if field not in item:
                if isinstance(default_val, (dict, list)):
                    item[field] = copy.deepcopy(default_val)
                else:
                    item[field] = default_val


def _matches_default(value: Any, default: Any) -> bool:
    """Return whether ``value`` should be treated as equal to ``default``.

    ``None`` and bool defaults compare by identity so numerics like ``0`` do not
    collapse into ``False`` during canonicalization.
    """
    if default is None or isinstance(default, bool):
        return value is default
    return value == default


def _strip_defaults(item: dict, defaults: dict[str, Any]) -> None:
    """Strip default-valued fields from a dict (in-place).

    Identity for None/False singletons, equality otherwise (so 0 == 0.0 and
    empty containers match).
    """
    for field, default in defaults.items():
        if field not in item:
            continue
        val = item[field]
        if _matches_default(val, default):
            del item[field]


def _clean_interface_graph(definition: dict) -> None:
    """Canonicalize ``form`` for export (in-place).

    Mirrors the step-graph treatment: strip default-valued fields, drop the
    ``.0`` float noise from snapped canvas positions, and impose a stable
    node/edge order so re-exports of the same logical form never churn.
    An empty graph (no nodes) is the absence of a form and is not exported.
    """
    graph = definition.get("form")
    if not isinstance(graph, dict):
        return
    # viewport is editor-only state, never exported; drop any that leaked into
    # an older stored draft so re-exports don't churn on stale pan/zoom values.
    graph.pop("viewport", None)
    nodes = [n for n in graph.get("nodes") or [] if isinstance(n, dict)]
    edges = [e for e in graph.get("edges") or [] if isinstance(e, dict)]
    if not nodes:
        definition.pop("form", None)
        return

    for node in nodes:
        for coord in ("position_x", "position_y"):
            val = node.get(coord)
            if isinstance(val, float) and val.is_integer():
                node[coord] = int(val)
        _strip_defaults(node, FLOW_DEFAULTS["interface_node"])
        data = node.get("data")
        if isinstance(data, dict):
            _strip_defaults(data, FLOW_DEFAULTS["interface_node_data"])
            if data:
                node["data"] = _sort_dict(data)
            else:
                del node["data"]

    for edge in edges:
        _strip_defaults(edge, FLOW_DEFAULTS["interface_edge"])
        for rel in edge.get("relations") or []:
            if isinstance(rel, dict):
                for key in ("operator", "value"):
                    if key in rel and rel[key] is None:
                        del rel[key]

    graph["nodes"] = [_sort_dict(n) for n in sorted(nodes, key=lambda n: n.get("id", ""))]
    graph["edges"] = [
        _sort_dict(e)
        for e in sorted(
            edges, key=lambda e: (e.get("source", ""), e.get("target", ""), e.get("id", ""))
        )
    ]
    definition["form"] = _sort_dict(graph)


def _drop_legacy_definition_keys(definition: dict) -> None:
    """Remove definition-level fields replaced by form."""
    definition.pop("inputs", None)
    definition.pop("target_roles", None)


def _get_graph(definition: dict) -> dict | None:
    """Return the graph sub-dict (nested or flat layout), or None."""
    graph = definition.get("graph")
    if isinstance(graph, dict):
        return graph
    if "nodes" in definition or "edges" in definition:
        return definition
    return None


def _sort_dict(d: dict) -> dict:
    """Return a new dict with keys sorted alphabetically, all the way down.

    Sorting only the top level left ``params`` and ``config`` in whatever order
    the client happened to send, so two logically identical definitions could
    serialize differently — a phantom diff in the audit entry and needless
    churn in an exported ``flow.yaml``. Hashes are unaffected: every hashing
    path already serializes with sorted keys.
    """
    return {key: _sort_value(value) for key, value in sorted(d.items())}


def _sort_value(value: Any) -> Any:
    """``_sort_dict`` applied through nested mappings and lists."""
    if isinstance(value, dict):
        return _sort_dict(value)
    if isinstance(value, list):
        return [_sort_value(item) for item in value]
    return value


def _canonicalize(cleaned: dict) -> dict:
    """Impose a canonical key + list order on a cleaned definition dict.

    Called at the very end of ``serialize_flow_definition`` so every
    consumer (git export, YAML preview, platform export) produces
    identical output for the same logical state, avoiding spurious diffs.

    All dict keys are sorted alphabetically; lists of nodes/edges are
    sorted by identity fields (id, source+target).
    """
    graph = _get_graph(cleaned)
    if graph is not None:
        # Sort nodes by id, sort keys within each node
        nodes = graph.get("nodes", [])
        graph["nodes"] = [_sort_dict(n) for n in sorted(nodes, key=lambda n: n.get("id", ""))]

        # Sort edges by (source, target), sort keys within each edge
        edges = graph.get("edges", [])
        graph["edges"] = [
            _sort_dict(e)
            for e in sorted(edges, key=lambda e: (e.get("source", ""), e.get("target", "")))
        ]

        # Sort canvas notes by id
        if "annotations" in graph:
            graph["annotations"] = sorted(
                graph["annotations"],
                key=lambda note: note.get("id", "") if isinstance(note, dict) else "",
            )

        # Sort graph-level keys
        graph_ordered = _sort_dict(graph)
        if cleaned.get("graph") is graph:
            cleaned["graph"] = graph_ordered
        else:
            # Flat layout: nodes/edges are top-level
            cleaned.pop("nodes", None)
            cleaned.pop("edges", None)
            cleaned.update(graph_ordered)

    return _sort_dict(cleaned)


# ────────────────────────────────────────────────────────────
# Public API
# ────────────────────────────────────────────────────────────


def serialize_flow_definition(
    definition: dict,
    *,
    flow_name: str | None = None,
    flow_description: str | None = None,
) -> dict:
    """Produce the canonical compact form for export (YAML / git).

    1. Deep-copies to avoid mutating the input.
    2. Deduplicates ``name`` / ``description`` when they match wrapper values.
    3. Cleans each node and edge (strips fields at their default values).
    4. Callers emit ``FLOW_DEFAULTS`` at the export root (not per-flow).

    The returned dict is ready for ``yaml.safe_dump()``.
    """
    cleaned = copy.deepcopy(normalize_form_key(definition))

    # ``schema_version`` is an internal DB/API metadata field for flow definitions.
    # Export bundles already carry their own root schema_version, so per-flow
    # definitions must not emit a duplicate noisy value.
    cleaned.pop("schema_version", None)

    # Deduplicate name/description that duplicate the wrapper
    if flow_name and cleaned.get("name") == flow_name:
        cleaned.pop("name", None)
    if flow_description and cleaned.get("description") == flow_description:
        cleaned.pop("description", None)

    _drop_legacy_definition_keys(cleaned)
    _clean_flow_settings(cleaned)

    # Form Interface Builder graph — canonicalized independently of the step
    # graph so a flow with only a form still exports cleanly.
    _clean_interface_graph(cleaned)

    graph = _get_graph(cleaned)
    if graph is None:
        return _canonicalize(cleaned)

    # Per-item cleaning
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])

    for node in nodes:
        # A flow stored before ``config`` was folded on save still holds it:
        # export it under ``params`` too, so a bundle or Git file is canonical
        # and its own round trip does not warn.
        fold_step_config_into_params(node)
        _clean_node(node)
    for edge in edges:
        _clean_edge(edge)
    _clean_annotations(graph)
    # Graph-wide limits a save writes as null.
    _drop_schema_defaults(graph, FlowGraphDefinition, skip=frozenset({"nodes", "edges"}))

    return _canonicalize(cleaned)


def deserialize_flow_definition(
    definition: dict,
    *,
    flow_defaults: dict[str, dict[str, Any]] | None = None,
) -> dict:
    """Hydrate an imported definition into the fully-expanded DB form.

    Accepts legacy ``interface_graph`` as ``form``; exports use only ``form``.
    Upgrades the retired node shapes (``ui`` sub-dict, ``labels``/``phase``/
    ``kind`` tags, client-minted edge ids, settings under ``config``) into
    the current form.

    Args:
        definition: Raw definition dict (will be deep-copied).
        flow_defaults: Root-level defaults passed by the caller.
            Falls back to ``flow_defaults`` embedded in the definition
            or ``FLOW_DEFAULTS`` when *None*.
    """
    hydrated = copy.deepcopy(normalize_form_key(definition))

    # ── Form interface graph hydration ──
    # Re-expand the compact export to the DB form via the pydantic model so
    # the stored shape matches editor-saved graphs (defaults materialized).
    form = hydrated.get("form")
    if isinstance(form, dict):
        try:
            hydrated["form"] = InterfaceGraph.model_validate(form).model_dump(
                mode="json",
                exclude={"viewport"},
            )
        except Exception as exc:  # noqa: BLE001
            raise ValueError("Invalid form in flow definition") from exc
    elif form is not None:
        raise ValueError("Invalid form in flow definition")

    # ── Canvas notes ──
    # Imports store the hydrated definition without validating the graph as a
    # whole, so check the notes here: every canvas renders them.
    note_errors = graph_annotation_errors(_get_graph(hydrated))
    if note_errors:
        raise ValueError("Invalid graph annotations in flow definition: " + "; ".join(note_errors))

    # Collect defaults: caller-supplied → embedded in definition → builtin
    flow_defs = flow_defaults or hydrated.pop("flow_defaults", None) or FLOW_DEFAULTS
    # Also strip embedded flow_defaults if caller supplied separately
    if flow_defaults is not None:
        hydrated.pop("flow_defaults", None)

    # Build node defaults from flow_defaults
    node_defaults: dict[str, Any] = {}
    if isinstance(flow_defs, dict):
        sub = flow_defs.get("node")
        if isinstance(sub, dict):
            node_defaults.update(sub)

    _drop_legacy_definition_keys(hydrated)

    graph = _get_graph(hydrated)
    if graph is None:
        return hydrated

    # Build edge defaults from flow_defaults
    edge_defaults: dict[str, Any] = {}
    if isinstance(flow_defs, dict):
        sub = flow_defs.get("edge")
        if isinstance(sub, dict):
            edge_defaults.update(sub)
    # Bundles exported before waypoints existed embed edge defaults without
    # the field; hydrate it anyway so old bundles stay byte-identical to
    # live state (an explicit override in flow_defaults still wins).
    edge_defaults.setdefault("waypoints", None)
    if node_defaults:
        # Likewise for node defaults from before ports could move, and from
        # before a step could name its transport (1.1).
        node_defaults.setdefault("port_anchors", None)
        node_defaults.setdefault("transport", None)
        _apply_defaults_to_items(graph.get("nodes", []), node_defaults)
    if edge_defaults:
        _apply_defaults_to_items(graph.get("edges", []), edge_defaults)

    # ── Legacy ui sub-dict migration ──
    # Old format stored position_x/position_y/width/height inside node.ui and
    # label inside edge.ui.  Promote them to top-level so the DB form matches
    # the current schema, then drop ui entirely.
    for node in graph.get("nodes", []):
        ui = node.get("ui")
        if isinstance(ui, dict):
            for field in ("position_x", "position_y", "width", "height"):
                if field in ui and field not in node:
                    node[field] = ui.pop(field)
            # Drop ui entirely — collapsed and remaining keys are editor-runtime only
            del node["ui"]
        # collapsed is runtime UI state, not stored in DB
        node.pop("collapsed", None)
        # Flow files written by earlier versions carry ``labels`` (or
        # ``phase``/``kind`` fields) on nodes, and their embedded
        # flow_defaults.node hands every node ``phase: None`` / ``kind: None``
        # / ``labels: {}``. Import is the one place that still reads those
        # shapes: fold them into ``tags`` so the hydrated form matches what
        # the editor saves — the same upgrade the ui sub-dict gets above and
        # legacy edge ids get below.
        _upgrade_node_tags(node)
        # Settings under the deprecated ``config`` key move into ``params``,
        # the one place the editor reads; the worker merges the two the same
        # way, so what the step runs does not change.
        fold_step_config_into_params(node)

    for edge in graph.get("edges", []):
        # Legacy edge ids: edges are identified by (source, outcome, target,
        # type), so shed ids on import just like _clean_edge does on export —
        # otherwise re-importing an old bundle diffs against the id-free live
        # form as a phantom update and bumps the flow version on every apply.
        edge.pop("id", None)

        ui = edge.get("ui")
        if isinstance(ui, dict):
            if "label" in ui and "label" not in edge:
                edge["label"] = ui.pop("label")
            # Drop ui if it's now empty (or only had label)
            if not ui:
                del edge["ui"]

    # ── Compact edge notation expansion ──
    # Export writes "source": "node_id:outcome"; split back to separate fields.
    # Split on the FIRST colon: node ids never contain ':' (schema-enforced),
    # while outcomes can (branch cases are "case:<id>", so "br:case:c1" must
    # parse as node "br" + outcome "case:c1" — rsplit would corrupt it).
    for edge in graph.get("edges", []):
        source = edge.get("source", "")
        if ":" in source and "source_outcome" not in edge:
            node_id, outcome = source.split(":", 1)
            edge["source"] = node_id
            edge["source_outcome"] = outcome

    return hydrated


def normalize_for_comparison(
    definition: dict,
    *,
    flow_name: str | None = None,
    flow_description: str | None = None,
) -> dict:
    """Normalize a definition for semantic comparison.

    Equivalent to a deserialize → serialize round-trip: strips defaults,
    cleans nulls/empties, applies/removes node_defaults and upgrades every
    retired shape (``ui`` sub-dict, ``labels``/``phase``/``kind`` tags, legacy
    edge ids) so two semantically identical definitions compare equal — in
    particular a file written by an older export and the live export of the
    very same flow. ``flow_name`` / ``flow_description`` are forwarded to the
    export step, so pass what the live export was serialized with when the
    result is compared against one.

    Raises whatever :func:`deserialize_flow_definition` raises for a
    definition the importer refuses.
    """
    return serialize_flow_definition(
        deserialize_flow_definition(definition),
        flow_name=flow_name,
        flow_description=flow_description,
    )


# ────────────────────────────────────────────────────────────
# Canonical YAML and the diff between two definitions
# ────────────────────────────────────────────────────────────


class IndentedDumper(yaml.SafeDumper):
    """YAML dumper with indented lists for editor-collapsible output."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        """Indent list items under their key, so a long graph folds in an editor."""
        return super().increase_indent(flow, False)


def _str_representer(dumper: yaml.Dumper, data: str) -> yaml.ScalarNode:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


IndentedDumper.add_representer(str, _str_representer)

#: Lines of unified diff kept for one audit entry. A rewrite that produces more
#: is cut here and marked, so an entry cannot grow without bound.
DEFINITION_DIFF_MAX_LINES = 400


def definition_to_yaml(definition: dict | None) -> str:
    """The canonical YAML of a flow definition — the form authors read and git stores.

    Runs the definition through :func:`serialize_flow_definition` first, so
    fields sitting at their defaults are stripped and keys are ordered
    canonically. Two definitions that differ only in defaults produce identical
    YAML, which is what keeps a diff of this form free of noise.

    Deliberately not redacted. A step parameter holds a ``*_ref`` reference or
    a template placeholder, not a credential — a literal secret typed in here
    is misuse of the secrets backend, not something the audit log defends
    against. Redacting would also collapse the diff of a value edited in
    place, which is the whole point of showing the definition.
    """
    if not definition:
        return ""
    return yaml.dump(
        serialize_flow_definition(definition),
        Dumper=IndentedDumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=YAML_NO_WRAP,
    )


def definition_diff(before: dict | None, after: dict | None) -> dict[str, Any] | None:
    """A unified diff of two flow definitions in canonical YAML, or None if equal.

    The graph is too large to snapshot, so an audit entry stores its digest —
    which says that it changed, never what. This is the what: the same patch
    format git shows, over the same YAML the flow exports as, so a reviewer
    reads one representation everywhere.

    Returns ``{"format": "unified-yaml", "patch": …}`` plus ``truncated`` and
    ``total_lines`` when the patch was cut at
    :data:`DEFINITION_DIFF_MAX_LINES`.
    """
    before_yaml = definition_to_yaml(before)
    after_yaml = definition_to_yaml(after)
    if before_yaml == after_yaml:
        return None

    lines = list(
        difflib.unified_diff(
            before_yaml.splitlines(),
            after_yaml.splitlines(),
            fromfile="before.yaml",
            tofile="after.yaml",
            lineterm="",
        )
    )
    result: dict[str, Any] = {"format": "unified-yaml"}
    if len(lines) > DEFINITION_DIFF_MAX_LINES:
        result["truncated"] = True
        result["total_lines"] = len(lines)
        lines = lines[:DEFINITION_DIFF_MAX_LINES]
    result["patch"] = "\n".join(lines)
    return result


def definition_diff_details(before: dict | None, after: dict | None) -> dict[str, Any]:
    """``{"definition_diff": …}`` when the definition changed, otherwise ``{}``.

    Shaped to spread into an audit entry's ``extra_details``, so an edit that
    left the definition alone — a rename, a description — adds no key.

    A definition the serializer cannot canonicalize yields no diff rather than
    an error: ``definition_json`` is a free-form object, so a graph holding a
    malformed node or edge reaches here, and describing a change must never be
    what stops it being recorded.
    """
    try:
        diff = definition_diff(before, after)
    except (TypeError, ValueError, AttributeError, KeyError):
        # Not silence: an absent key reads as "the definition did not change",
        # which this is not. The snapshots still carry the digests either side.
        logger.warning("Could not diff flow definition for the audit entry", exc_info=True)
        return {"definition_diff_unavailable": True}
    return {"definition_diff": diff} if diff else {}
