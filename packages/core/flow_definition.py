# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Normalize and bound flow-definition fields at input boundaries."""

from typing import Any


def normalize_form_key(definition: dict[str, Any]) -> dict[str, Any]:
    """Accept the legacy form key and return canonical keys without mutating input.

    Equal aliases are harmless, but conflicting values must be resolved by
    the caller instead of silently discarding one of the forms. Execution
    ``graph`` and all other definition fields are preserved.
    """
    normalized = dict(definition)
    if "interface_graph" not in normalized:
        return normalized
    legacy = normalized.pop("interface_graph")
    if "form" in normalized and normalized["form"] != legacy:
        raise ValueError("Conflicting 'form' and legacy 'interface_graph' values")
    normalized["form"] = legacy
    return normalized


# Size limits for an execution graph. Every entry point that stores or compiles
# a graph (API create/update, import, Git sync, validate and commit) checks them.
MAX_GRAPH_NODES = 2000
MAX_GRAPH_EDGES = 5000


def graph_size_error(graph: Any) -> str | None:
    """Return a message when ``graph`` has more nodes or edges than allowed, else ``None``."""
    if not isinstance(graph, dict):
        return None
    nodes = graph.get("nodes")
    edges = graph.get("edges")
    if isinstance(nodes, list) and len(nodes) > MAX_GRAPH_NODES:
        return f"Flow graph has {len(nodes)} nodes; the limit is {MAX_GRAPH_NODES}"
    if isinstance(edges, list) and len(edges) > MAX_GRAPH_EDGES:
        return f"Flow graph has {len(edges)} edges; the limit is {MAX_GRAPH_EDGES}"
    return None
