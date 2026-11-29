# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow Interface Builder — graph compiler.

Converts an :class:`InterfaceGraph` (React Flow authoring model) into a
deterministic :class:`CompiledInterfaceContract` (runtime truth) and a list
of :class:`ValidationProblem` items.

The compiler is a **pure function**: same graph + registry → same contract.
It has no database access and no side effects.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from packages.core.enums import (
    InterfaceEdgeSemanticType,
    InterfaceNodeKind,
    InterfaceProblemSeverity,
)

from ...schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledNote,
    CompiledOptionSource,
    CompiledRow,
    CompiledSection,
    ConditionExpression,
    EdgeRelation,
    InterfaceEdge,
    InterfaceGraph,
    InterfaceNode,
    OptionFilter,
    ValidationProblem,
)
from ..file_refs import REPOSITORY_FILE_FIELD_TYPE
from .base import NULL_FILTER_VALUE
from .target_queries import is_query_value, parse_target_query
from .validation import condition_regex_problem, parse_extensions


def _edge_relations(edge: InterfaceEdge) -> list[EdgeRelation]:
    """Return all semantic relations carried by an edge."""
    return edge.relations


def _node_field_id(node: InterfaceNode) -> str | None:
    """Effective field id for a node.

    Device-target fields identify themselves by their target role, so a separate
    variable name is optional: when ``field_id`` is empty we fall back to
    ``config.role``. This lets authors create a device selector by naming only
    the role.
    """
    fid = node.data.field_id
    if fid:
        return fid
    if node.data.field_type == "inventory.device":
        cfg = node.data.config if isinstance(node.data.config, dict) else {}
        role = cfg.get("role")
        if isinstance(role, str) and role.strip():
            return role.strip()
    return None


if TYPE_CHECKING:
    from .registry import FlowInterfaceRegistry

# Vertical distance (canvas px) within which nodes are treated as the same row.
# Snap-to-grid in the builder keeps sibling nodes on aligned ``position_y``
# values, so a generous tolerance forgives imprecise vertical placement while
# still treating anything clearly "below" as the next row.
_ROW_TOLERANCE = 60.0


def _cluster_rows(nodes: list[InterfaceNode], tolerance: float) -> list[list[InterfaceNode]]:
    """Group nodes into rows by vertical proximity, ordered top-to-bottom.

    Nodes are first sorted by ``position_y``; a new row starts whenever a node's
    ``position_y`` exceeds the current row's anchor by more than ``tolerance``.
    Within each row nodes are ordered left-to-right by ``position_x``.
    """
    if not nodes:
        return []
    by_y = sorted(nodes, key=lambda n: (n.position_y, n.position_x))
    rows: list[list[InterfaceNode]] = []
    current: list[InterfaceNode] = [by_y[0]]
    anchor_y = by_y[0].position_y
    for node in by_y[1:]:
        if node.position_y - anchor_y > tolerance:
            rows.append(sorted(current, key=lambda n: n.position_x))
            current = [node]
            anchor_y = node.position_y
        else:
            current.append(node)
    rows.append(sorted(current, key=lambda n: n.position_x))
    return rows


def _keyed_section_rows(
    field_nodes: list[InterfaceNode], note_nodes: list[InterfaceNode]
) -> list[tuple[float, CompiledRow]]:
    """Group a section's field and note nodes into ordered rows by canvas position.

    Fields sharing a horizontal band (similar ``position_y``) form one row and
    are ordered left-to-right; rows read top-to-bottom. Fields on the same row
    split the available width equally at render time — there are no pixel
    widths or column spans; "how many share the row" is the only signal.

    Notes are banded the same way but always get rows of their own, never
    shared with fields. Note rows and field rows are then merged by their top
    edge, a note row first on a tie, so the field rows of a section without
    notes come out exactly as before notes existed. Each row comes with its
    top edge, so loose rows can be placed among the sections.
    """
    keyed: list[tuple[float, int, CompiledRow]] = []
    for row_nodes in _cluster_rows(note_nodes, _ROW_TOLERANCE):
        top = min(n.position_y for n in row_nodes)
        keyed.append((top, 0, CompiledRow(note_ids=[n.id for n in row_nodes])))
    placeable = [n for n in field_nodes if _node_field_id(n)]
    for row_nodes in _cluster_rows(placeable, _ROW_TOLERANCE):
        ids = [fid for n in row_nodes if (fid := _node_field_id(n))]
        if ids:
            top = min(n.position_y for n in row_nodes)
            keyed.append((top, 1, CompiledRow(field_ids=ids)))
    keyed.sort(key=lambda item: (item[0], item[1]))
    return [(top, row) for top, _, row in keyed]


def _section_rows(
    field_nodes: list[InterfaceNode], note_nodes: list[InterfaceNode]
) -> list[CompiledRow]:
    """Ordered rows of a section's fields and notes (see :func:`_keyed_section_rows`)."""
    return [row for _, row in _keyed_section_rows(field_nodes, note_nodes)]


def _loose_section_id(index: int, taken: set[str]) -> str:
    """Id of the ``index``-th implicit section that holds loose fields and notes.

    The first is ``_default``, as before loose content could sit between
    sections; the rest get a numeric suffix. An id already in ``taken`` gets
    a further suffix.
    """
    base = "_default" if index == 0 else f"_default_{index + 1}"
    candidate = base
    suffix = 1
    while candidate in taken:
        suffix += 1
        candidate = f"{base}_{suffix}"
    return candidate


# Valid field-id shape (kept in sync with the client's IDENTIFIER_PATTERN in
# apps/ui/src/lib/validation.ts). Enforced as a warning, not an error, so that
# legacy/hand-built graphs keep loading and running.
_FIELD_ID_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")

# Condition edge types that map directly onto CompiledField boolean logic
#: The condition kinds a field's ``condition_logic`` config may name.
_CONDITION_LOGIC_KINDS = frozenset({"visible_when", "enabled_when", "required_when"})

_CONDITION_EDGE_TYPES = frozenset(
    {
        InterfaceEdgeSemanticType.VISIBLE_WHEN,
        InterfaceEdgeSemanticType.ENABLED_WHEN,
        InterfaceEdgeSemanticType.REQUIRED_WHEN,
    }
)


def compile_interface_graph(
    graph: InterfaceGraph,
    registry: FlowInterfaceRegistry,
) -> tuple[CompiledInterfaceContract, list[ValidationProblem]]:
    """Compile an :class:`InterfaceGraph` to a :class:`CompiledInterfaceContract`.

    Returns ``(contract, problems)``.  ``problems`` may be non-empty even when
    the contract is valid (warnings/info); callers should check for ERROR-severity
    items to decide whether to persist the contract.
    """
    problems: list[ValidationProblem] = []

    # ── 1. Index nodes ──────────────────────────────────────────────────────
    nodes_by_id: dict[str, InterfaceNode] = {}
    for node in graph.nodes:
        if node.id in nodes_by_id:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.ERROR,
                    code="DUPLICATE_NODE_ID",
                    message=f"Duplicate node id '{node.id}'",
                    node_id=node.id,
                )
            )
        nodes_by_id[node.id] = node

    field_nodes = [n for n in graph.nodes if n.kind == InterfaceNodeKind.FIELD]
    section_nodes = [n for n in graph.nodes if n.kind == InterfaceNodeKind.SECTION]
    note_nodes = [n for n in graph.nodes if n.kind == InterfaceNodeKind.NOTE]

    # ── 2. Validate field IDs ───────────────────────────────────────────────
    field_id_to_node: dict[str, InterfaceNode] = {}
    for node in field_nodes:
        fid = _node_field_id(node)
        if not fid:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.ERROR,
                    code="MISSING_FIELD_ID",
                    message=f"Field node '{node.id}' has no field_id",
                    node_id=node.id,
                )
            )
            continue
        if fid in field_id_to_node:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.ERROR,
                    code="DUPLICATE_FIELD_ID",
                    message=f"Duplicate field_id '{fid}' (nodes: '{field_id_to_node[fid].id}', '{node.id}')",
                    node_id=node.id,
                )
            )
            continue
        if not _FIELD_ID_PATTERN.match(fid):
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="INVALID_FIELD_ID_FORMAT",
                    message=(
                        f"Field id '{fid}' is not a valid identifier (letters, digits, "
                        f"'_' or '-', starting with a letter); it may not resolve as "
                        f"'{{{{ inputs.{fid} }}}}'"
                    ),
                    node_id=node.id,
                )
            )
        field_id_to_node[fid] = node

    # ── 3. Check missing field-type plugins ─────────────────────────────────
    for node in field_nodes:
        ftype = node.data.field_type
        if not ftype:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="MISSING_FIELD_TYPE",
                    message=f"Field node '{node.id}' has no field_type set",
                    node_id=node.id,
                )
            )
        elif not registry.has_field_type(ftype):
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.ERROR,
                    code="UNKNOWN_FIELD_TYPE",
                    message=f"Unknown field type '{ftype}' on node '{node.id}'",
                    node_id=node.id,
                )
            )

    # ── 4. Validate edges ───────────────────────────────────────────────────
    for edge in graph.edges:
        if edge.source not in nodes_by_id:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.ERROR,
                    code="INVALID_EDGE_SOURCE",
                    message=f"Edge '{edge.id}' references unknown source node '{edge.source}'",
                    edge_id=edge.id,
                )
            )
        if edge.target not in nodes_by_id:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.ERROR,
                    code="INVALID_EDGE_TARGET",
                    message=f"Edge '{edge.id}' references unknown target node '{edge.target}'",
                    edge_id=edge.id,
                )
            )

    # ── 4b. Notes: display-only text blocks ─────────────────────────────────
    note_ids = {node.id for node in note_nodes}
    compiled_notes: dict[str, CompiledNote] = {}
    for node in note_nodes:
        title = (node.data.label or "").strip()
        text = node.data.description or ""
        if not title and not text.strip():
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="EMPTY_NOTE",
                    message=f"Note '{node.id}' has no text",
                    node_id=node.id,
                )
            )
        compiled_notes[node.id] = CompiledNote(title=title, text=text)
    for edge in graph.edges:
        if edge.source in note_ids or edge.target in note_ids:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="NOTE_EDGE_IGNORED",
                    message=f"Edge '{edge.id}' connects a note; notes take no conditions",
                    edge_id=edge.id,
                )
            )

    # ── 5. Detect circular option-filter dependencies ───────────────────────
    options_deps: dict[str, set[str]] = {}
    for edge in graph.edges:
        for rel in _edge_relations(edge):
            if rel.semantic_type != InterfaceEdgeSemanticType.OPTIONS_FILTER:
                continue
            src = nodes_by_id.get(edge.source)
            tgt = nodes_by_id.get(edge.target)
            if src and tgt:
                src_fid = _node_field_id(src)
                tgt_fid = _node_field_id(tgt)
                if src_fid and tgt_fid:
                    options_deps.setdefault(tgt_fid, set()).add(src_fid)

    cycle = _detect_cycle(options_deps)
    if cycle:
        problems.append(
            ValidationProblem(
                severity=InterfaceProblemSeverity.ERROR,
                code="CIRCULAR_OPTIONS_DEPENDENCY",
                message=f"Circular option dependency: {' → '.join(cycle)}",
            )
        )

    # ── 6. Build edge lookup maps ────────────────────────────────────────────
    # Each (edge, relation) pair is stored so the target node can reference
    # the source field and the relation details when building conditions.
    # Relations with retired/unknown semantic types (plain strings that did
    # not coerce to InterfaceEdgeSemanticType) are skipped with a warning.
    condition_edges_by_target: dict[str, list[tuple[InterfaceEdge, EdgeRelation]]] = {}
    options_filter_edges_by_target: dict[str, list[tuple[InterfaceEdge, EdgeRelation]]] = {}

    for edge in graph.edges:
        for rel in _edge_relations(edge):
            if not isinstance(rel.semantic_type, InterfaceEdgeSemanticType):
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.WARNING,
                        code="UNSUPPORTED_EDGE_RELATION",
                        message=(
                            f"Edge '{edge.id}' carries unsupported relation type "
                            f"'{rel.semantic_type}'; it has no runtime effect and is ignored"
                        ),
                        edge_id=edge.id,
                    )
                )
                continue
            if rel.semantic_type in _CONDITION_EDGE_TYPES:
                condition_edges_by_target.setdefault(edge.target, []).append((edge, rel))
            elif rel.semantic_type == InterfaceEdgeSemanticType.OPTIONS_FILTER:
                options_filter_edges_by_target.setdefault(edge.target, []).append((edge, rel))

    # Detect circular condition dependencies (visible/enabled/required). Unlike
    # option-filter cycles these don't loop at runtime (resolution is single
    # pass), but a field whose visibility depends on itself is almost certainly
    # an authoring mistake, so surface it as a warning.
    condition_deps: dict[str, set[str]] = {}
    for target_node_id, rels in condition_edges_by_target.items():
        tgt = nodes_by_id.get(target_node_id)
        tgt_fid = _node_field_id(tgt) if tgt else None
        if not tgt_fid:
            continue
        for cond_edge, _rel in rels:
            src = nodes_by_id.get(cond_edge.source)
            src_fid = _node_field_id(src) if src else None
            if src_fid:
                condition_deps.setdefault(tgt_fid, set()).add(src_fid)
    condition_cycle = _detect_cycle(condition_deps)
    if condition_cycle:
        problems.append(
            ValidationProblem(
                severity=InterfaceProblemSeverity.WARNING,
                code="CIRCULAR_CONDITION_DEPENDENCY",
                message=f"Circular condition dependency: {' → '.join(condition_cycle)}",
            )
        )

    # ── 7. Build compiled fields ─────────────────────────────────────────────
    compiled_fields: dict[str, CompiledField] = {}
    for node in field_nodes:
        fid = _node_field_id(node)
        if not fid or fid not in field_id_to_node:
            continue

        # Field-type definition validation (e.g. validation-rule shape).
        ft = registry.get_field_type(node.data.field_type or "core.text")
        if ft is not None:
            for msg in ft.validate_definition(node.data.config):
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.ERROR,
                        code="INVALID_FIELD_DEFINITION",
                        message=f"Field '{fid}': {msg}",
                        node_id=node.id,
                    )
                )

        # Routing destination (inputs vs related_targets) is driven by the field
        # type's manifest; device-target fields route to related_targets.
        manifest = ft.manifest() if ft is not None else None
        caps = manifest.capabilities if manifest is not None else None
        routes_to = caps.routes_to if caps is not None else "inputs"
        is_target_role = caps.is_target_role if caps is not None else False
        cfg = node.data.config if isinstance(node.data.config, dict) else {}
        if is_target_role and is_query_value(node.data.default_value):
            # A query default is checked now, not first at the run it refuses.
            try:
                if cfg.get("allow_query") is not True:
                    raise ValueError("a device query default needs allow_query: true")
                parse_target_query(node.data.default_value)
            except ValueError as exc:
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.ERROR,
                        code="INVALID_FIELD_DEFINITION",
                        message=f"Field '{fid}': {exc}",
                        node_id=node.id,
                    )
                )
        # A type whose manifest gives a default for ``multiple`` (a repository
        # file field is one file unless asked) keeps it; otherwise a type that
        # supports several values takes several.
        type_default_multiple = (
            manifest.default_config.get("multiple") if manifest is not None else None
        )
        if not isinstance(type_default_multiple, bool):
            type_default_multiple = caps.supports_multiple if caps else False
        field_multiple = bool(cfg.get("multiple", type_default_multiple))
        field_role: str | None = None
        if is_target_role:
            role_value = cfg.get("role")
            field_role = (
                role_value.strip() if isinstance(role_value, str) and role_value.strip() else fid
            )

        # Condition expressions. Several edges of one kind into a field are
        # joined: all must hold (AND, the default) or any (OR), as the
        # field's ``condition_logic`` config says per kind.
        conditions_by_kind: dict[InterfaceEdgeSemanticType, list[ConditionExpression]] = {}
        for edge, rel in condition_edges_by_target.get(node.id, []):
            src_node = nodes_by_id.get(edge.source)
            if not src_node or src_node.kind != InterfaceNodeKind.FIELD:
                continue
            src_fid = _node_field_id(src_node)
            if not src_fid:
                continue
            expr = ConditionExpression(
                field_id=src_fid,
                operator=rel.operator or "truthy",
                value=rel.value,
            )
            condition_problem = _file_condition_problem(expr)
            if condition_problem:
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.ERROR,
                        code="INVALID_CONDITION",
                        message=(
                            f"Field '{fid}': the condition on '{src_fid}' {condition_problem}"
                        ),
                        edge_id=edge.id,
                        node_id=node.id,
                    )
                )
            # condition_edges_by_target is pre-filtered to InterfaceEdgeSemanticType values.
            assert isinstance(rel.semantic_type, InterfaceEdgeSemanticType)
            conditions_by_kind.setdefault(rel.semantic_type, []).append(expr)

        condition_logic = cfg.get("condition_logic")
        if condition_logic is not None and not (
            isinstance(condition_logic, dict)
            and all(
                key in _CONDITION_LOGIC_KINDS and value in ("AND", "OR")
                for key, value in condition_logic.items()
            )
        ):
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.ERROR,
                    code="INVALID_FIELD_DEFINITION",
                    message=(
                        f"Field '{fid}': condition_logic maps visible_when, enabled_when "
                        f"or required_when to AND or OR"
                    ),
                    node_id=node.id,
                )
            )
            condition_logic = None

        visible_when, enabled_when, required_when = (
            _join_conditions(
                conditions_by_kind.get(kind, []), (condition_logic or {}).get(kind.value)
            )
            for kind in (
                InterfaceEdgeSemanticType.VISIBLE_WHEN,
                InterfaceEdgeSemanticType.ENABLED_WHEN,
                InterfaceEdgeSemanticType.REQUIRED_WHEN,
            )
        )

        # Option source configuration
        option_source: CompiledOptionSource | None = None
        os_config_raw = cfg.get("option_source")
        os_config: dict[str, Any] | None = (
            os_config_raw if isinstance(os_config_raw, dict) else None
        )
        if os_config:
            kind = os_config.get("kind", "core.static")

            # Validate that the option source kind is known
            if not registry.has_option_source(kind):
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.ERROR,
                        code="UNKNOWN_OPTION_SOURCE",
                        message=f"Unknown option source kind '{kind}' on field '{fid}'",
                        node_id=node.id,
                    )
                )

            # Author-declared static filters (option_source.filters in the
            # field config) — always-on values like a fixed provider_type.
            # ``static_value: null`` compiles to the explicit null sentinel
            # (e.g. parent_id → root sites only).
            filters: dict[str, OptionFilter] = {}
            static_filters = os_config.get("filters")
            if isinstance(static_filters, dict):
                for raw_key, filter_cfg in static_filters.items():
                    filter_key = str(raw_key).strip()
                    if not filter_key or filter_key.startswith("__"):
                        problems.append(
                            ValidationProblem(
                                severity=InterfaceProblemSeverity.WARNING,
                                code="RESERVED_FILTER_KEY",
                                message=(
                                    f"Ignoring reserved or empty option filter key "
                                    f"{raw_key!r} on field '{fid}'"
                                ),
                                node_id=node.id,
                            )
                        )
                        continue
                    if not isinstance(filter_cfg, dict) or "static_value" not in filter_cfg:
                        continue
                    static_value = filter_cfg["static_value"]
                    filters[filter_key] = OptionFilter(
                        static_value=NULL_FILTER_VALUE if static_value is None else static_value
                    )

            # Cascading filters from options_filter edges pointing at this
            # field. On a key clash an edge-derived filter wins over a static
            # one (the cascade refines the default).
            for edge, rel in options_filter_edges_by_target.get(node.id, []):
                src_node = nodes_by_id.get(edge.source)
                src_fid = _node_field_id(src_node) if src_node else None
                if not src_fid:
                    continue
                raw_value = rel.value if isinstance(rel.value, str) else None
                filter_key = (raw_value or "").strip() or src_fid
                if filter_key.startswith("__"):
                    # Reserved prefix: the endpoint injects __static_options /
                    # __source_config after filter resolution, but authored
                    # aliases must never masquerade as those keys.
                    problems.append(
                        ValidationProblem(
                            severity=InterfaceProblemSeverity.WARNING,
                            code="RESERVED_FILTER_KEY",
                            message=(
                                f"Ignoring reserved option filter key {filter_key!r} "
                                f"on field '{fid}'"
                            ),
                            node_id=node.id,
                        )
                    )
                    continue
                if filter_key in filters and filters[filter_key].from_field is not None:
                    problems.append(
                        ValidationProblem(
                            severity=InterfaceProblemSeverity.WARNING,
                            code="DUPLICATE_FILTER_KEY",
                            message=(
                                f"Multiple options_filter edges feed filter key "
                                f"'{filter_key}' on field '{fid}'; the last one wins"
                            ),
                            node_id=node.id,
                        )
                    )
                filters[filter_key] = OptionFilter(from_field=src_fid)

            os_source_config = os_config.get("config")
            option_source = CompiledOptionSource(
                kind=kind,
                static_options=os_config.get("static_options"),
                filters=filters if filters else None,
                config=os_source_config if isinstance(os_source_config, dict) else None,
                sort_by=os_config.get("sort_by"),
                allow_clear=os_config.get("allow_clear", True),
            )

            # Pure per-source config validation (e.g. attachment.csv without a
            # filename). DB-dependent checks live in the validate endpoint.
            os_impl = registry.get_option_source(kind)
            if os_impl is not None:
                for message in os_impl.validate_config(option_source.config):
                    problems.append(
                        ValidationProblem(
                            severity=InterfaceProblemSeverity.WARNING,
                            code="OPTION_SOURCE_CONFIG",
                            message=f"Field '{fid}': {message}",
                            node_id=node.id,
                        )
                    )

        # A default the run would refuse is reported now, not at that run.
        if ft is not None and node.data.default_value is not None:
            for message in ft.validate_default(node.data.default_value, cfg):
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.WARNING,
                        code="INVALID_FIELD_DEFAULT",
                        message=f"Field '{fid}': {message}",
                        node_id=node.id,
                    )
                )

        # A "Filter options" edge into a repository file field sets its folder
        # (or repository) from the source field's value.
        compiled_config = node.data.config
        if node.data.field_type == REPOSITORY_FILE_FIELD_TYPE:
            compiled_config = _link_file_field(
                fid,
                node,
                cfg,
                options_filter_edges_by_target.get(node.id, []),
                nodes_by_id,
                problems,
            )

        # Warn if field has no label
        if not node.data.label:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="MISSING_FIELD_LABEL",
                    message=f"Field '{fid}' has no label",
                    node_id=node.id,
                )
            )

        compiled_fields[fid] = CompiledField(
            type=node.data.field_type or "core.text",
            label=node.data.label or fid,
            description=node.data.description,
            required=node.data.required,
            default_value=node.data.default_value,
            option_source=option_source,
            visible_when=visible_when,
            enabled_when=enabled_when,
            required_when=required_when,
            config=compiled_config,
            routes_to=routes_to,
            multiple=field_multiple,
            role=field_role,
        )

    # ── 8. Build compiled sections ───────────────────────────────────────────
    # Cluster sections into rows by canvas position. Sections sharing a row band
    # split the page width equally; rows read top-to-bottom, left-to-right.
    section_rows = _cluster_rows(section_nodes, _ROW_TOLERANCE)
    compiled_sections: list[CompiledSection] = []
    section_ids = {section.id for section in section_nodes}

    for node in field_nodes:
        if node.parent_id and node.parent_id not in section_ids:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="INVALID_FIELD_PARENT",
                    message=(
                        f"Field '{_node_field_id(node) or node.id}' references "
                        f"unknown section '{node.parent_id}'"
                    ),
                    node_id=node.id,
                )
            )

    for node in note_nodes:
        if node.parent_id and node.parent_id not in section_ids:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="INVALID_NOTE_PARENT",
                    message=f"Note '{node.id}' references unknown section '{node.parent_id}'",
                    node_id=node.id,
                )
            )

    # Fields and notes outside every section (no parent, or a missing one) are
    # placed where they sit on the canvas: each run of loose rows between two
    # section rows becomes an untitled section of its own at that spot. A
    # loose row whose top edge is level with a section row goes after it, so
    # a form with no loose content above its sections compiles as before.
    orphan_field_nodes = [
        n for n in field_nodes if not n.parent_id or n.parent_id not in section_ids
    ]
    orphan_note_nodes = [n for n in note_nodes if not n.parent_id or n.parent_id not in section_ids]
    section_tops = [min(n.position_y for n in row) for row in section_rows]
    loose_bands: dict[int, list[CompiledRow]] = {}
    for top, row in _keyed_section_rows(orphan_field_nodes, orphan_note_nodes):
        slot = next((i for i, st in enumerate(section_tops) if top < st), len(section_rows))
        loose_bands.setdefault(slot, []).append(row)

    row_index = 0
    loose_count = 0
    taken_ids = set(section_ids)
    for slot in range(len(section_rows) + 1):
        if band := loose_bands.get(slot):
            loose_id = _loose_section_id(loose_count, taken_ids)
            taken_ids.add(loose_id)
            compiled_sections.append(
                CompiledSection(
                    id=loose_id,
                    title="",
                    runtime_layout="card",
                    row_index=row_index,
                    rows=band,
                )
            )
            loose_count += 1
            row_index += 1
        if slot == len(section_rows):
            break
        for section in section_rows[slot]:
            child_field_nodes = [n for n in field_nodes if n.parent_id == section.id]
            child_note_nodes = [n for n in note_nodes if n.parent_id == section.id]
            compiled_sections.append(
                CompiledSection(
                    id=section.id,
                    title=section.data.label or section.id,
                    description=section.data.description,
                    runtime_layout=section.data.runtime_layout or "card",
                    collapsible=section.data.collapsible,
                    row_index=row_index,
                    rows=_section_rows(child_field_nodes, child_note_nodes),
                )
            )
        row_index += 1

    contract = CompiledInterfaceContract(
        version=1,
        sections=compiled_sections,
        fields=compiled_fields,
        notes=compiled_notes,
    )
    return contract, problems


# ── Conditions ───────────────────────────────────────────────────────────────


def _join_conditions(
    conditions: list[ConditionExpression], combinator: str | None
) -> ConditionExpression | None:
    """One condition as it is; several as a group (AND unless ``combinator`` is OR)."""
    if len(conditions) <= 1:
        return conditions[0] if conditions else None
    return ConditionExpression(
        combinator="OR" if combinator == "OR" else "AND", conditions=conditions
    )


# ── File name conditions ─────────────────────────────────────────────────────


def _file_condition_problem(expr: ConditionExpression) -> str | None:
    """Why a ``name_matches`` / ``ext_in`` condition can never hold, or None."""
    if expr.operator == "name_matches":
        return condition_regex_problem(expr.value)
    if expr.operator == "ext_in" and not parse_extensions(expr.value):
        return "needs at least one extension, e.g. bin, pkg"
    return None


# ── Repository file links ────────────────────────────────────────────────────

#: The settings of a repository file field a "Filter options" edge can fill,
#: by the edge's filter key (a blank key means the folder).
_FILE_LINK_KEYS = {"folder": "folder_from", "repository": "repository_from"}


def _link_file_field(
    fid: str,
    node: InterfaceNode,
    cfg: dict[str, Any],
    edges: list[tuple[InterfaceEdge, EdgeRelation]],
    nodes_by_id: dict[str, InterfaceNode],
    problems: list[ValidationProblem],
) -> dict[str, Any]:
    """The file field's compiled config with ``folder_from`` / ``repository_from`` set.

    The links come only from edges: ones written into the config by hand are
    dropped.
    """
    linked = {key: value for key, value in cfg.items() if key not in _FILE_LINK_KEYS.values()}
    for edge, rel in edges:
        src_node = nodes_by_id.get(edge.source)
        src_fid = _node_field_id(src_node) if src_node else None
        if not src_node or not src_fid:
            continue
        key = (rel.value.strip() if isinstance(rel.value, str) else "") or "folder"
        setting = _FILE_LINK_KEYS.get(key)
        if setting is None:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="FILE_LINK_UNKNOWN_KEY",
                    message=(
                        f"Field '{fid}': a filter edge into a file field sets 'folder' or "
                        f"'repository', not {key!r}; it is ignored"
                    ),
                    edge_id=edge.id,
                    node_id=node.id,
                )
            )
            continue
        if src_node.data.field_type in ("core.multi_enum", REPOSITORY_FILE_FIELD_TYPE) or (
            isinstance(src_node.data.config, dict) and src_node.data.config.get("multiple") is True
        ):
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="FILE_LINK_MULTIPLE_SOURCE",
                    message=(
                        f"Field '{fid}': its {key} comes from '{src_fid}', which can hold "
                        f"several values; a run with more than one is refused"
                    ),
                    edge_id=edge.id,
                    node_id=node.id,
                )
            )
        if setting in linked:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="DUPLICATE_FILTER_KEY",
                    message=(
                        f"Field '{fid}': several filter edges set its {key}; "
                        f"the one from '{src_fid}' wins"
                    ),
                    edge_id=edge.id,
                    node_id=node.id,
                )
            )
        linked[setting] = src_fid
    return linked


# ── Utility: cycle detection ─────────────────────────────────────────────────


def _detect_cycle(deps: dict[str, set[str]]) -> list[str] | None:
    """Return a cycle path from a dependency graph, or None if acyclic.

    ``deps`` maps node → set of nodes it depends on.
    Uses iterative DFS with three-colour marking to avoid recursion limits.
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {}
    parent: dict[str, str | None] = {}

    all_nodes = set(deps.keys())
    for dep_set in deps.values():
        all_nodes |= dep_set

    for node in all_nodes:
        color[node] = WHITE
        parent[node] = None

    for start in all_nodes:
        if color[start] != WHITE:
            continue

        stack = [start]
        while stack:
            node = stack[-1]
            if color[node] == WHITE:
                color[node] = GRAY
            added_child = False
            for neighbor in deps.get(node, set()):
                if color[neighbor] == GRAY:
                    # Reconstruct the cycle path
                    cycle = [neighbor, node]
                    cur = node
                    while parent[cur] and parent[cur] != neighbor:
                        cur = parent[cur]
                        cycle.append(cur)
                    cycle.append(neighbor)
                    cycle.reverse()
                    return cycle
                if color[neighbor] == WHITE:
                    parent[neighbor] = node
                    stack.append(neighbor)
                    added_child = True
                    break
            if not added_child:
                color[node] = BLACK
                stack.pop()

    return None
