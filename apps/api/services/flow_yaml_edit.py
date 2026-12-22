# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read a flow back from text edited in the editor's YAML tab.

The YAML tab shows the flow as a one-flow export bundle (see
:mod:`.flow_yaml_preview`). This module turns an edited copy of that text back
into the request a draft save takes, and reports each problem with the line it
is on, so the editor can underline it.

Only the flow itself can change here: its definition, name, description and
tags. The rest of the file (notification subscriptions, attached files, Git
settings, the bundle's own keys) is shown for reference. Changing it is an
error that says where that part is edited instead, so an edit is never
silently dropped.
"""

from __future__ import annotations

import copy
import math
import re
import types
import typing
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError
from yaml.constructor import ConstructorError
from yaml.reader import Reader, ReaderError

from ..schemas import (
    FlowAnnotation,
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    InterfaceGraph,
)
from ..schemas_config_exchange import FlowBundle
from .flow_serializer import deserialize_flow_definition, legacy_step_config_warnings
from .sync._shared.yaml_safe import CheckedSafeLoader

#: Values a text may stand for once its aliases (``*name``) are expanded. An
#: alias repeats what its anchor (``&name``) holds, so a short text can stand
#: for billions of values; everything after parsing would expand them.
MAX_FLOW_YAML_VALUES = 200_000

#: How far an edited text may grow past the stored preview before it is
#: refused unparsed. The preview inlines attached files, which have no total
#: cap, so the limit follows the preview instead of being one fixed size; a
#: flow definition alone is far smaller than this.
MAX_FLOW_YAML_GROWTH_BYTES = 5 * 1024 * 1024

# Fields of the flow entry this tab can change.
_EDITABLE_FLOW_FIELDS = frozenset({"name", "description", "tags", "definition"})

# Where to change what the tab only shows.
_GIT_HINT = "Change Git settings in the Git tab."
_READ_ONLY_FLOW_FIELDS: dict[str, str] = {
    "pinned": "Pin or unpin the flow from the flow list.",
    "manual_runs_enabled": "Change it in the flow's settings.",
    "git_repository": _GIT_HINT,
    "git_path": _GIT_HINT,
    "git_branch": _GIT_HINT,
    "sync_mode": _GIT_HINT,
    "auto_commit": _GIT_HINT,
    "notifications": "Change notification subscriptions in the Settings tab.",
}
_READ_ONLY_ROOT_KEYS: dict[str, str] = {
    "schema_version": "It describes the file format.",
    "flow_defaults": "They describe the file format.",
    "flow_subscriptions": "Change notification subscriptions in the Settings tab.",
    "flow_attachments": "Change attached files in the Files tab.",
}

# Keys a stored definition may carry that are not part of a save request:
# metadata, legacy fields the import drops, and name/description, which the
# export writes inside the definition only for flows stored that way. The flow
# entry's name and description are the ones that count.
_IGNORED_DEFINITION_KEYS = frozenset(
    {"schema_version", "name", "description", "inputs", "target_roles", "flow_defaults"}
)
_DEFINITION_KEYS = frozenset(FlowDefinitionCreate.model_fields) - {"name", "description", "tags"}

# Fields of the graph's items, which the models would otherwise ignore when
# misspelt, so a typo would silently fall back to a default. The retired shapes
# a bundle import still upgrades (a ``ui`` sub-dict, ``collapsed``,
# ``labels``/``phase``/``kind``, edge ids) are refused too: the export never
# writes them, and the import drops or rewrites them, so an edit to one would
# not be saved as written. Open mappings (step params, config) are not checked.
_GRAPH_KEYS = frozenset(FlowGraphDefinition.model_fields)
_NODE_KEYS = frozenset(FlowGraphNode.model_fields)
_EDGE_KEYS = frozenset(FlowGraphEdge.model_fields)
_ANNOTATION_KEYS = frozenset(FlowAnnotation.model_fields)

_DEFINITION_PATH: tuple[str | int, ...] = ("flows", 0, "definition")
_NODE_ID_RE = re.compile(r"\b[Nn]ode '([^']+)'")


@dataclass(frozen=True)
class YamlIssue:
    """A problem with the edited text, at a 1-based line and column when known."""

    message: str
    line: int | None = None
    column: int | None = None


class FlowYamlError(Exception):
    """The text cannot be saved; *issues* says why."""

    def __init__(self, issues: Sequence[YamlIssue]):
        super().__init__("; ".join(issue.message for issue in issues))
        self.issues = list(issues)


@dataclass
class ParsedFlowYaml:
    """The save request an edited text stands for, and where things are in it."""

    request: FlowDefinitionCreate
    root: yaml.Node
    locate: _Locator = field(repr=False)
    #: Steps whose settings were under the deprecated ``config`` key and are
    #: saved under ``params`` (see ``legacy_step_config_warnings``).
    config_warnings: list[str] = field(default_factory=list)


# ── Positions ────────────────────────────────────────────────


class _Locator:
    """Finds the line of a data path (``("flows", 0, "name")``) in the parsed text."""

    def __init__(self, root: yaml.Node):
        self._root = root

    def node_at(self, path: Iterable[str | int]) -> yaml.Node:
        """Where the deepest part of *path* the text has is written.

        For a mapping entry that is its key, so the mark lands on the line that
        names it. Parts the text does not have are skipped: validation paths can
        carry a union member's tag or a field the import filled in, and
        skipping them still lands on the closest thing the user wrote.
        """
        node = self._root
        mark = self._root
        for part in path:
            found = _child(node, part)
            if found is not None:
                mark, node = found
        return mark

    def _value_at(self, path: Iterable[str | int]) -> yaml.Node | None:
        node = self._root
        for part in path:
            found = _child(node, part)
            if found is None:
                return None
            node = found[1]
        return node

    def issue(self, message: str, path: Iterable[str | int] = ()) -> YamlIssue:
        node = self.node_at(path)
        return YamlIssue(message, node.start_mark.line + 1, node.start_mark.column + 1)

    def issue_for_message(self, message: str) -> YamlIssue:
        """An issue for a message from a check that names no path.

        Messages that name a node (``Node 'check': ...``) point at that node;
        the rest point at the definition.
        """
        match = _NODE_ID_RE.search(message)
        if match:
            nodes = self._value_at((*_DEFINITION_PATH, "graph", "nodes"))
            if isinstance(nodes, yaml.SequenceNode):
                for item in nodes.value:
                    found = _child(item, "id")
                    id_node = found[1] if found else None
                    if isinstance(id_node, yaml.ScalarNode) and id_node.value == match.group(1):
                        return YamlIssue(
                            message, item.start_mark.line + 1, item.start_mark.column + 1
                        )
        return self.issue(message, _DEFINITION_PATH)


def _child(node: yaml.Node, part: str | int) -> tuple[yaml.Node, yaml.Node] | None:
    """``(mark, child)`` for *part* of *node*: where it is written, and its value."""
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value == str(part):
                return key, value
        return None
    if (
        isinstance(node, yaml.SequenceNode)
        and isinstance(part, int)
        and 0 <= part < len(node.value)
    ):
        return node.value[part], node.value[part]
    return None


# ── Parsing ──────────────────────────────────────────────────


class _JsonLoader(CheckedSafeLoader):
    """A safe loader that leaves dates as text.

    A flow is stored as JSON. YAML would read an unquoted ``2026-11-12`` as a
    date, which JSON cannot hold, and refuse an impossible one
    (``2026-02-30``). The export always quotes text that looks like a date, so
    nothing it writes changes meaning.
    """


_JsonLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _refuse_timestamp(loader: yaml.SafeLoader, node: yaml.Node) -> None:
    """An explicit ``!!timestamp`` is refused on its line.

    A date, possible or not, is a value JSON cannot store.
    """
    raise ConstructorError(None, None, "dates can't be stored; quote the value", node.start_mark)


_JsonLoader.add_constructor("tag:yaml.org,2002:timestamp", _refuse_timestamp)


def _json_issues(value: Any, path: tuple[str | int, ...], locate: _Locator) -> list[YamlIssue]:
    """Values JSON cannot store (``!!binary``, ``!!set``, an explicit
    ``!!timestamp``, a key that is not text), each on its line."""
    if isinstance(value, dict):
        issues = []
        for key, item in value.items():
            if not isinstance(key, str):
                issues.append(locate.issue(f"Key {key!r} must be text.", path))
            issues.extend(_json_issues(item, (*path, str(key)), locate))
        return issues
    if isinstance(value, list):
        return [
            issue
            for index, item in enumerate(value)
            for issue in _json_issues(item, (*path, index), locate)
        ]
    if isinstance(value, float) and not math.isfinite(value):
        # YAML's .nan and .inf: JSON has no such numbers, and PostgreSQL's
        # JSON columns refuse them.
        return [locate.issue(f"The number {value} can't be stored.", path)]
    if value is None or isinstance(value, (str, bool, int, float)):
        return []
    return [locate.issue(f"A {type(value).__name__} value can't be stored. Quote it.", path)]


def _load(text: str) -> tuple[Any, yaml.Node]:
    try:
        loader = _JsonLoader(text)
    except ReaderError as exc:
        # The reader refuses a character YAML does not allow (a control
        # character) before parsing, so the error gives an offset, not a mark.
        # A reader over the text before it counts lines as YAML does: at LF,
        # CR, CRLF (once), NEL, LS and PS. The text before the first refused
        # character holds none, so this reader accepts it.
        before = Reader(text[: exc.position])
        before.forward(exc.position)
        line, column = before.line + 1, before.column + 1
        raise FlowYamlError(
            [
                YamlIssue(
                    f"YAML syntax error: the character #x{exc.character:04x} is not allowed",
                    line,
                    column,
                )
            ]
        ) from exc
    try:
        node = loader.get_single_node()
        if node is None:
            raise FlowYamlError([YamlIssue("The text is empty.", 1, 1)])
        _check_duplicate_keys(node)
        return loader.construct_document(node), node
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        problem = exc.problem or exc.context or "invalid YAML"
        raise FlowYamlError(
            [
                YamlIssue(
                    f"YAML syntax error: {problem}",
                    mark.line + 1 if mark else None,
                    mark.column + 1 if mark else None,
                )
            ]
        ) from exc
    except yaml.YAMLError as exc:
        raise FlowYamlError([YamlIssue(f"YAML syntax error: {exc}")]) from exc
    except RecursionError as exc:
        # The parser nests one call per level; thousands of levels run out of
        # stack before any other limit applies.
        raise FlowYamlError([YamlIssue("The YAML is nested too deeply.")]) from exc
    finally:
        loader.dispose()


def _check_duplicate_keys(root: yaml.Node) -> None:
    """Refuse a key written twice in one mapping, and a text that expands too far.

    YAML loaders keep the last copy of a key silently, so the first copy's
    edits would vanish without a word. The walk visits an aliased node once
    per alias, so it also counts what the text expands to.
    """
    issues: list[YamlIssue] = []
    stack = [root]
    # Counted as nodes are queued, not as they are visited: a list that
    # holds thousands of aliases to itself would otherwise fill memory with
    # queued nodes before the count caught up. It also ends a node that
    # contains itself, whose expansion never ends.
    queued = 1

    def _queue(children: list[yaml.Node]) -> None:
        nonlocal queued
        queued += len(children)
        if queued > MAX_FLOW_YAML_VALUES:
            raise FlowYamlError(
                [
                    YamlIssue(
                        f"The YAML stands for more than {MAX_FLOW_YAML_VALUES:,} values. "
                        "Aliases (*name) that repeat large parts are not supported."
                    )
                ]
            )
        stack.extend(children)

    while stack:
        node = stack.pop()
        if isinstance(node, yaml.MappingNode):
            seen: set[str] = set()
            for key, _value in node.value:
                if isinstance(key, yaml.ScalarNode):
                    if key.value in seen:
                        issues.append(
                            YamlIssue(
                                f"Key '{key.value}' appears more than once here.",
                                key.start_mark.line + 1,
                                key.start_mark.column + 1,
                            )
                        )
                    seen.add(key.value)
            _queue([value for _key, value in node.value])
        elif isinstance(node, yaml.SequenceNode):
            _queue(node.value)
    if issues:
        raise FlowYamlError(sorted(issues, key=lambda i: (i.line or 0, i.column or 0)))


def _without_flow_names(value: Any, names: frozenset[str]) -> Any:
    """*value* with each entry's ``flow`` field dropped when it names this flow.

    Subscription and attachment entries name their flow; renaming the flow
    (in *names*: its stored name and the edited one) would otherwise read as
    editing them. An entry pointed at any other flow still reads as changed.
    """
    if not isinstance(value, list):
        return value
    return [
        {k: v for k, v in item.items() if not (k == "flow" and isinstance(v, str) and v in names)}
        if isinstance(item, dict)
        else item
        for item in value
    ]


def _read_only_issues(data: dict, current: dict, locate: _Locator) -> list[YamlIssue]:
    issues: list[YamlIssue] = []
    for key in data:
        if key != "flows" and key not in _READ_ONLY_ROOT_KEYS:
            issues.append(locate.issue(f"Unknown key '{key}'.", (key,)))
    flow = data["flows"][0]
    current_flow = (current.get("flows") or [{}])[0]
    names = frozenset(
        name for name in (flow.get("name"), current_flow.get("name")) if isinstance(name, str)
    )
    for key, hint in _READ_ONLY_ROOT_KEYS.items():
        if _without_flow_names(data.get(key), names) != _without_flow_names(
            current.get(key), names
        ):
            issues.append(locate.issue(f"'{key}' can't be changed here. {hint}", (key,)))

    for key in flow:
        if key not in _EDITABLE_FLOW_FIELDS and key not in FlowBundle.model_fields:
            issues.append(locate.issue(f"Unknown key '{key}'.", ("flows", 0, key)))
    for key, hint in _READ_ONLY_FLOW_FIELDS.items():
        if flow.get(key) != current_flow.get(key):
            issues.append(locate.issue(f"'{key}' can't be changed here. {hint}", ("flows", 0, key)))
    return issues


def _validation_issues(exc: ValidationError, locate: _Locator) -> list[YamlIssue]:
    issues = []
    for error in exc.errors():
        loc = tuple(error.get("loc", ()))
        if loc[:1] in {("name",), ("description",), ("tags",)}:
            path: tuple[str | int, ...] = ("flows", 0, *loc)
        else:
            path = (*_DEFINITION_PATH, *loc)
        where = ".".join(str(part) for part in loc)
        message = error.get("msg", "Invalid value")
        message = message.removeprefix("Value error, ")
        issues.append(locate.issue(f"{where}: {message}" if where else message, path))
    return issues


def _model_keys(model: type[BaseModel]) -> frozenset[str]:
    """The keys a model takes: its field names and their aliases."""
    keys: set[str] = set()
    for name, info in model.model_fields.items():
        keys.add(name)
        if isinstance(info.alias, str):
            keys.add(info.alias)
        if isinstance(info.validation_alias, str):
            keys.add(info.validation_alias)
    return frozenset(keys)


def _unknown_nested_keys(
    value: Any, annotation: Any, path: tuple[str | int, ...]
) -> Iterable[tuple[str | int, ...]]:
    """Paths of keys in *value* that its schema type *annotation* does not have.

    Follows models, lists, dicts and optionals all the way down; free-form
    mappings (``dict[str, Any]``: step params, config, tags) are not checked,
    and neither is a model that takes extra fields. For a union of models a
    key is accepted when any member has it, and only a single matching member
    is followed further.
    """
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is typing.Annotated:
        yield from _unknown_nested_keys(value, args[0], path)
        return
    if origin in (typing.Union, types.UnionType):
        members = [arg for arg in args if arg is not type(None)]
        if len(members) == 1:
            yield from _unknown_nested_keys(value, members[0], path)
            return
        models = [m for m in members if isinstance(m, type) and issubclass(m, BaseModel)]
        if not models or not isinstance(value, dict):
            return
        if any(m.model_config.get("extra") == "allow" for m in models):
            return
        known = frozenset().union(*(_model_keys(m) for m in models))
        yield from ((*path, key) for key in value if key not in known)
        fitting = [m for m in models if set(value) <= _model_keys(m)]
        if len(fitting) == 1:
            yield from _unknown_nested_keys(value, fitting[0], path)
        return
    if origin in (list, Sequence, tuple, set, frozenset) and isinstance(value, list) and args:
        for index, item in enumerate(value):
            yield from _unknown_nested_keys(item, args[0], (*path, index))
        return
    if origin is dict and isinstance(value, dict) and len(args) == 2:
        for key, item in value.items():
            yield from _unknown_nested_keys(item, args[1], (*path, key))
        return
    if (
        isinstance(annotation, type)
        and issubclass(annotation, BaseModel)
        and isinstance(value, dict)
        and annotation.model_config.get("extra") != "allow"
    ):
        known = _model_keys(annotation)
        for key, item in value.items():
            if key not in known:
                yield (*path, key)
                continue
            info = annotation.model_fields.get(key) or next(
                (
                    f
                    for f in annotation.model_fields.values()
                    if key in (f.alias, f.validation_alias)
                ),
                None,
            )
            if info is not None:
                yield from _unknown_nested_keys(item, info.annotation, (*path, key))


def nested_definition_unknown_keys(definition: dict) -> list[tuple[str | int, ...]]:
    """Paths (within the definition) of misspelt keys below its top level.

    The definition's own keys and the graph's node, edge and note keys are
    checked by the caller; this follows each known field into the typed
    objects it holds (a node's retry ``policy``, its target selectors, run
    limits, outputs, the form) so a misspelt key there is not silently
    dropped either.
    """
    found: list[tuple[str | int, ...]] = []
    for key, value in definition.items():
        if key == "graph" and isinstance(value, dict):
            for section, model in (
                ("nodes", FlowGraphNode),
                ("edges", FlowGraphEdge),
                ("annotations", FlowAnnotation),
            ):
                items = value.get(section)
                if not isinstance(items, list):
                    continue
                for index, item in enumerate(items):
                    if not isinstance(item, dict):
                        continue
                    for field, field_value in item.items():
                        info = model.model_fields.get(field)
                        if info is not None:
                            found.extend(
                                _unknown_nested_keys(
                                    field_value,
                                    info.annotation,
                                    ("graph", section, index, field),
                                )
                            )
        elif key == "form":
            found.extend(_unknown_nested_keys(value, InterfaceGraph, ("form",)))
        elif key in FlowDefinitionCreate.model_fields and key not in (
            "name",
            "description",
            "tags",
        ):
            found.extend(
                _unknown_nested_keys(
                    value, FlowDefinitionCreate.model_fields[key].annotation, (key,)
                )
            )
    return found


def _graph_issues(definition: dict, locate: _Locator) -> list[YamlIssue]:
    """Shape and unknown-key problems in the definition's graph.

    Checked before the import hydrates the graph, which expects lists of
    mappings and would fail on anything else.
    """
    graph = definition.get("graph")
    graph_path = (*_DEFINITION_PATH, "graph")
    if graph is None:
        return []
    if not isinstance(graph, dict):
        return [locate.issue("'graph' must be a mapping.", graph_path)]
    issues = [
        locate.issue(f"Unknown key '{key}'.", (*graph_path, key))
        for key in graph
        if key not in _GRAPH_KEYS
    ]
    for section, known in (
        ("nodes", _NODE_KEYS),
        ("edges", _EDGE_KEYS),
        ("annotations", _ANNOTATION_KEYS),
    ):
        items = graph.get(section)
        if items is None and section == "annotations":
            continue
        if not isinstance(items, list):
            issues.append(locate.issue(f"'{section}' must be a list.", (*graph_path, section)))
            continue
        for index, item in enumerate(items):
            path = (*graph_path, section, index)
            if not isinstance(item, dict):
                issues.append(locate.issue(f"Each entry in '{section}' must be a mapping.", path))
                continue
            issues.extend(
                locate.issue(f"Unknown key '{key}'.", (*path, key))
                for key in item
                if key not in known
            )
    return issues


def parse_flow_yaml(text: str, current_text: str) -> ParsedFlowYaml:
    """Turn *text*, an edited copy of *current_text*, into a draft save request.

    *current_text* is the flow's YAML preview as stored now; the parts this tab
    cannot change are compared with it. Raises :class:`FlowYamlError` listing
    every problem found at the stage that failed.
    """
    if len(text.encode()) > len(current_text.encode()) + MAX_FLOW_YAML_GROWTH_BYTES:
        growth = MAX_FLOW_YAML_GROWTH_BYTES // (1024 * 1024)
        raise FlowYamlError(
            [
                YamlIssue(
                    f"The text grew by more than {growth} MiB; edit attached files in the Files tab."
                )
            ]
        )
    data, root = _load(text)
    locate = _Locator(root)
    current, _ = _load(current_text)
    json_issues = _json_issues(data, (), locate)
    if json_issues:
        raise FlowYamlError(json_issues)

    if not isinstance(data, dict):
        raise FlowYamlError([locate.issue("The file must be a mapping with a 'flows' list.")])
    flows = data.get("flows")
    if not isinstance(flows, list) or len(flows) != 1 or not isinstance(flows[0], dict):
        raise FlowYamlError(
            [locate.issue("'flows' must list exactly one flow: this one.", ("flows",))]
        )

    issues = _read_only_issues(data, current, locate)
    flow = flows[0]
    definition = flow.get("definition")
    if not isinstance(definition, dict):
        issues.append(locate.issue("'definition' must be a mapping.", ("flows", 0, "definition")))
        raise FlowYamlError(issues)
    current_definition = ((current.get("flows") or [{}])[0] or {}).get("definition") or {}
    for key in definition:
        if key not in _DEFINITION_KEYS and key not in _IGNORED_DEFINITION_KEYS:
            issues.append(locate.issue(f"Unknown key '{key}'.", (*_DEFINITION_PATH, key)))
    for key in _IGNORED_DEFINITION_KEYS:
        # Shown when the stored definition carries them, but not saved from
        # here: changing one would be dropped without a word.
        # Presence counts too: adding `name: null` is a change the save drops.
        if (key in definition, definition.get(key)) != (
            key in current_definition,
            current_definition.get(key),
        ):
            hint = (
                f" Set it on the flow, at flows[0].{key}." if key in ("name", "description") else ""
            )
            issues.append(
                locate.issue(
                    f"'{key}' inside the definition can't be changed here.{hint}",
                    (*_DEFINITION_PATH, key),
                )
            )
    issues.extend(_graph_issues(definition, locate))
    issues.extend(
        locate.issue(f"Unknown key '{path[-1]}'.", (*_DEFINITION_PATH, *path))
        for path in nested_definition_unknown_keys(definition)
    )
    if issues:
        raise FlowYamlError(issues)

    try:
        hydrated = deserialize_flow_definition(
            copy.deepcopy(definition),
            flow_defaults=data.get("flow_defaults")
            if isinstance(data.get("flow_defaults"), dict)
            else None,
        )
    except ValueError as exc:
        raise FlowYamlError([locate.issue_for_message(str(exc))]) from exc
    except (TypeError, AttributeError, KeyError) as exc:
        # A shape the checks above do not cover reached the import, which
        # assumes well-formed values; report it rather than fail the request.
        raise FlowYamlError(
            [locate.issue("The definition has a value of the wrong type.", _DEFINITION_PATH)]
        ) from exc

    payload = {k: v for k, v in hydrated.items() if k not in _IGNORED_DEFINITION_KEYS}
    # The export leaves out an empty form and empty outputs, so leaving them
    # out (or writing null) means "none" rather than "keep what is stored",
    # which is what the save makes of a missing value.
    if payload.get("form") is None:
        payload["form"] = {"nodes": [], "edges": []}
    if payload.get("outputs") is None:
        payload["outputs"] = {}
    payload["name"] = flow.get("name")
    payload["description"] = flow.get("description")
    payload["tags"] = flow.get("tags") if flow.get("tags") is not None else {}
    try:
        request = FlowDefinitionCreate.model_validate(payload)
    except ValidationError as exc:
        raise FlowYamlError(_validation_issues(exc, locate)) from exc
    config_warnings = legacy_step_config_warnings(definition, flow_name=str(flow.get("name") or ""))
    return ParsedFlowYaml(
        request=request, root=root, locate=locate, config_warnings=config_warnings
    )
