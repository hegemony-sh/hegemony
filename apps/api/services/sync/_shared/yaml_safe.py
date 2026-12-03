# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bounded YAML loading for files read from a repository or an import bundle.

``yaml.safe_load`` builds only plain types, but it still lets a short document
grow without limit: aliases and ``<<`` merge keys can each repeat a node many
times over. The loader here caps the input size and refuses a document whose
aliases would add more than :data:`ALIAS_EXPANSION_BUDGET` nodes when expanded,
or that refers to itself. Documents without aliases, which is everything the
platform writes, are unaffected by the second check.
"""

from __future__ import annotations

from typing import Any

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode, Node, SequenceNode

# ``width`` for every YAML the platform writes. PyYAML folds a quoted string
# longer than its default 80 columns onto the next line at a space; the value
# reads back the same, but a ``{{ secret('...') }}`` split in two is hard to
# read, grep and diff. Long lines are cheaper than broken ones.
YAML_NO_WRAP = float("inf")

# Nodes that aliases may add on top of the document's own. Generous for
# hand-written anchors, far below anything that takes noticeable time to build.
ALIAS_EXPANSION_BUDGET = 100_000
# Expanded sizes stop counting here, far past any size the budget allows, so
# the bookkeeping stays small numbers however fast aliases multiply.
_EXPANSION_CEILING = 1 << 62


class YamlLimitError(ValueError):
    """Raised when a YAML document is too large or expands beyond the limits."""


def _children(node: Node) -> list[Node]:
    if isinstance(node, SequenceNode):
        return list(node.value)
    if isinstance(node, MappingNode):
        return [child for pair in node.value for child in pair]
    return []


def _check_expansion(root: Node) -> None:
    """Refuse a node graph whose expanded size exceeds its own by the alias budget.

    Each distinct node is visited once and its expanded size computed from its
    children's, capped at a ceiling, so the check is linear in the document no
    matter how far the aliases would multiply it.
    """
    expanded: dict[int, int] = {}
    in_progress: set[int] = set()
    stack: list[tuple[Node, bool]] = [(root, False)]
    while stack:
        node, done = stack.pop()
        key = id(node)
        if done:
            in_progress.discard(key)
            size = 1 + sum(expanded[id(child)] for child in _children(node))
            expanded[key] = min(size, _EXPANSION_CEILING)
            continue
        if key in expanded:
            continue
        if key in in_progress:
            raise YamlLimitError("YAML document refers to itself")
        in_progress.add(key)
        stack.append((node, True))
        stack.extend((child, False) for child in _children(node) if id(child) not in expanded)

    if expanded[id(root)] - len(expanded) > ALIAS_EXPANSION_BUDGET:
        raise YamlLimitError("YAML aliases expand the document beyond the allowed size")


class CheckedSafeLoader(yaml.SafeLoader):
    """A safe loader that reports a scalar it cannot convert as a YAML error.

    PyYAML converts integers, floats, booleans and dates with Python's own
    conversions, which raise ``ValueError`` (an impossible date such as
    ``2026-02-30``, an integer longer than Python converts, ``!!int abc``),
    ``KeyError`` (``!!bool abc``), ``IndexError`` (``!!float ''``) or
    ``AttributeError`` (``!!timestamp abc``, which matches no date pattern)
    rather than a YAML error. Here each is a :class:`yaml.constructor.ConstructorError`
    on the value's line.
    """


_SCALAR_KINDS = {
    "tag:yaml.org,2002:int": "an integer",
    "tag:yaml.org,2002:float": "a number",
    "tag:yaml.org,2002:bool": "a boolean",
    "tag:yaml.org,2002:timestamp": "a date",
}


def _checked_scalar(tag: str, kind: str) -> Any:
    construct = yaml.SafeLoader.yaml_constructors[tag]

    def checked(loader: yaml.SafeLoader, node: Node) -> Any:
        try:
            return construct(loader, node)
        except (ValueError, KeyError, IndexError, AttributeError) as exc:
            raise ConstructorError(
                None, None, f"this value can't be read as {kind}", node.start_mark
            ) from exc

    return checked


for _tag, _kind in _SCALAR_KINDS.items():
    CheckedSafeLoader.add_constructor(_tag, _checked_scalar(_tag, _kind))


class _BoundedSafeLoader(CheckedSafeLoader):
    def compose_document(self):
        node = super().compose_document()
        if node is not None:
            _check_expansion(node)
        return node


def load_bounded(content: str | bytes, *, max_bytes: int) -> Any:
    """Parse one YAML document like ``yaml.safe_load``, within size limits.

    Raises:
        YamlLimitError: the input is larger than ``max_bytes``, nests too deeply,
            or its aliases expand beyond :data:`ALIAS_EXPANSION_BUDGET`.
        yaml.YAMLError: the input is not valid YAML, or holds a value that
            cannot be converted (see :class:`CheckedSafeLoader`).
    """
    size = len(content) if isinstance(content, bytes) else len(content.encode("utf-8"))
    if size > max_bytes:
        raise YamlLimitError(f"YAML document is larger than {max_bytes} bytes")
    # Drive the SafeLoader subclass directly (what yaml.load does internally),
    # so only safe constructors are ever reachable.
    loader = _BoundedSafeLoader(content)
    try:
        return loader.get_single_data()
    except RecursionError as exc:
        raise YamlLimitError("YAML document is nested too deeply") from exc
    finally:
        loader.dispose()
