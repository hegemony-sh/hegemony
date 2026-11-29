# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Discover installed extensions and keep the ones that fit.

Each entry point in the ``hegemony.extensions`` group names an extension
(the entry-point name is its id) and points at ``register(registry)``, which
calls :meth:`ExtensionRegistry.register_extension` once. Discovery runs once
per process, on first use. An extension that does not fit (a bad id, another
contract version, an id taken twice, a ``register`` that raises) is refused
with a reason the platform admin can read, and the others still load: one
broken package never stops the platform from starting. The API refuses more
on top (:func:`refuse_extension`), e.g. permissions that collide with its own.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, get_args

from pydantic_core.core_schema import ErrorType

from ..audit import AUDIT_EVENT_NAMESPACES
from ..enums import AuditResourceType
from .contract import (
    EXTENSION_AUDIT_NAME_RE,
    EXTENSION_COLUMN_FORMATS,
    EXTENSION_CONDITION_RE,
    EXTENSION_CONTRACT_VERSION,
    EXTENSION_ENTRY_POINT_GROUP,
    EXTENSION_ID_RE,
    EXTENSION_INPUT_TYPES,
    EXTENSION_JOB_NAME_RE,
    EXTENSION_MAX_REFRESH_SECONDS,
    EXTENSION_MENU_GROUPS,
    EXTENSION_MENU_ICONS,
    EXTENSION_MIN_JOB_INTERVAL_SECONDS,
    EXTENSION_MIN_REFRESH_SECONDS,
    EXTENSION_ORG_PREFIX_RE,
    EXTENSION_PAGE_ID_RE,
    EXTENSION_PAGE_KINDS,
    Extension,
    ExtensionJob,
    ExtensionMenuItem,
    ExtensionPage,
    PageAction,
    PageColumn,
    PageInput,
    PageLink,
    extension_name_prefix,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InstalledExtension:
    """An extension that registered cleanly, with the package it came from."""

    extension: Extension
    distribution: str | None
    version: str | None
    # The extension's own settings, built from its ``settings`` class, or None.
    settings: Any = None

    @property
    def id(self) -> str:
        """The extension's id."""
        return self.extension.id


@dataclass(frozen=True)
class RefusedExtension:
    """An installed extension the platform will not run, and why."""

    id: str
    distribution: str | None
    version: str | None
    reason: str


class ExtensionRegistry:
    """What one entry point's ``register()`` receives: room for exactly one extension."""

    def __init__(self, entry_point_name: str) -> None:
        self._name = entry_point_name
        self.extension: Extension | None = None

    def register_extension(self, extension: Extension) -> None:
        """Register this package's extension; its id must be the entry-point name."""
        if not isinstance(extension, Extension):
            raise TypeError(
                f"register_extension() takes an Extension, got {type(extension).__name__}"
            )
        if self.extension is not None:
            raise ValueError("an entry point registers one extension")
        if extension.id != self._name:
            raise ValueError(
                f"the extension's id {extension.id!r} differs from its entry-point name "
                f"{self._name!r}"
            )
        self.extension = extension


_HOOKS = ("on_enable", "on_disable", "startup", "shutdown", "step_access", "revoke_step_access")


def _is_text_list(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, str | bytes)


def _shape_problem(extension: Extension) -> str | None:
    """Why the declaration's fields do not have the contract's types, or None.

    Dataclasses do not check their annotations, so a package can register
    anything; this keeps a malformed declaration a refusal rather than a
    crash further on.
    """
    if not isinstance(extension.name, str) or not extension.name.strip():
        return "it has no name"
    if not isinstance(extension.description, str):
        return "its description is not text"
    if extension.routers is not None and not callable(extension.routers):
        return "its routers is not callable"
    for hook in _HOOKS:
        value = getattr(extension, hook)
        if value is not None and not callable(value):
            return f"its {hook} hook is not callable"
    if not isinstance(extension.actions, Mapping) or not all(
        isinstance(key, str)
        and isinstance(value, Mapping)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
        for key, value in extension.actions.items()
    ):
        return "its actions are not a mapping of action keys to text fields"
    if not isinstance(extension.routes, Mapping) or not all(
        isinstance(key, str)
        and _is_text_list(value)
        and all(isinstance(entry, str) for entry in value)
        for key, value in extension.routes.items()
    ):
        return "its routes are not a mapping of action keys to lists of routes"
    if not isinstance(extension.audit_coverage, Mapping) or not all(
        isinstance(key, str)
        and _is_text_list(value)
        and all(isinstance(entry, Mapping) for entry in value)
        for key, value in extension.audit_coverage.items()
    ):
        return "its audit decisions are not a mapping of sections to lists of entries"
    problem = _org_prefixes_problem(extension.org_prefixes)
    if problem is not None:
        return problem
    problem = _audit_vocabulary_problem(extension)
    if problem is not None:
        return problem
    if extension.settings is not None and not isinstance(extension.settings, type):
        return "its settings is not a class"
    if (extension.step_access is None) != (extension.revoke_step_access is None):
        return "it declares only one of step_access and revoke_step_access"
    if extension.migrations is not None:
        if not isinstance(extension.migrations, str | os.PathLike):
            return "its migrations is not a directory path"
        if not os.path.isdir(extension.migrations):
            return f"its migrations directory {os.fspath(extension.migrations)!r} does not exist"
    problem = _jobs_problem(extension.jobs)
    if problem is not None:
        return problem
    return _pages_problem(extension)


def _jobs_problem(jobs: Any) -> str | None:
    """Why the extension's jobs cannot be run, or None."""
    if not (_is_text_list(jobs) and all(isinstance(job, ExtensionJob) for job in jobs)):
        return "its jobs are not a list of ExtensionJob"
    names: set[str] = set()
    for job in jobs:
        if not isinstance(job.name, str) or not EXTENSION_JOB_NAME_RE.fullmatch(job.name):
            return (
                f"its job name {job.name!r} is not 2 to 48 lowercase letters, digits and "
                "underscores starting with a letter"
            )
        if job.name in names:
            return f"it declares the job {job.name!r} twice"
        names.add(job.name)
        if not _is_text(job.description, required=True):
            return f"its job {job.name!r} has no description"
        if not callable(job.run):
            return f"its job {job.name!r} has a run that is not callable"
        interval = job.interval_seconds
        if (
            isinstance(interval, bool)
            or not isinstance(interval, int)
            or interval < EXTENSION_MIN_JOB_INTERVAL_SECONDS
        ):
            return (
                f"its job {job.name!r} runs every {interval!r} seconds; the interval is a whole "
                f"number of at least {EXTENSION_MIN_JOB_INTERVAL_SECONDS}"
            )
    return None


def _audit_vocabulary_problem(extension: Extension) -> str | None:
    """Why the extension's own audit vocabulary does not fit, or None.

    Its resource types and namespaces must be well formed and not the
    platform's, its namespaces start with its name prefix, and its audit
    decisions name only the platform's resource types and its own. A name
    another extension declares too is checked once all are discovered
    (:func:`_audit_vocabulary_clashes`).
    """
    lists = (
        ("audit resource types", extension.audit_resource_types),
        ("audit namespaces", extension.audit_namespaces),
    )
    for label, names in lists:
        if not _is_text_list(names) or not all(isinstance(name, str) for name in names):
            return f"its {label} are not a list of names"
        if len(set(names)) != len(names):
            return f"its {label} name one twice"
    platform_types = {member.value for member in AuditResourceType}
    for name in extension.audit_resource_types:
        if not EXTENSION_AUDIT_NAME_RE.fullmatch(name):
            return (
                f"its audit resource type {name!r} is not 2 to 64 lowercase letters, digits "
                "and underscores starting with a letter"
            )
        if name in platform_types:
            return f"its audit resource type {name!r} is the platform's"
    prefix = extension_name_prefix(extension.id)
    for name in extension.audit_namespaces:
        if not EXTENSION_AUDIT_NAME_RE.fullmatch(name) or not (
            name == prefix or name.startswith(prefix + "_")
        ):
            return f"its audit namespace {name!r} is not {prefix!r} or {prefix + '_…'!r}"
        if name in AUDIT_EVENT_NAMESPACES:
            return f"its audit namespace {name!r} is the platform's"
    allowed = platform_types | set(extension.audit_resource_types)
    for entry in extension.audit_coverage.get("audited", ()):
        also = entry.get("also_records", ())
        named = [entry.get("resource_type"), *(also if _is_text_list(also) else ())]
        for name in named:
            if isinstance(name, str) and name not in allowed:
                return (
                    f"its audit decision for {entry.get('route')!r} names the resource type "
                    f"{name!r}, which is neither the platform's nor its own"
                )
    return None


def _audit_vocabulary_clashes(installed: Mapping[str, InstalledExtension]) -> dict[str, str]:
    """Extensions to refuse because an earlier one, in id order, declared the same audit name."""
    owners: dict[str, dict[str, str]] = {"resource type": {}, "namespace": {}}
    reasons: dict[str, str] = {}
    for extension_id in sorted(installed):
        extension = installed[extension_id].extension
        declared = {
            "resource type": extension.audit_resource_types,
            "namespace": extension.audit_namespaces,
        }
        clash = next(
            (
                (kind, name, owners[kind][name])
                for kind, names in declared.items()
                for name in names
                if name in owners[kind]
            ),
            None,
        )
        if clash is not None:
            kind, name, owner = clash
            reasons[extension_id] = f"its audit {kind} {name!r} is the {owner} extension's too"
            continue
        for kind, names in declared.items():
            owners[kind].update((name, extension_id) for name in names)
    return reasons


def _org_prefixes_problem(prefixes: Any) -> str | None:
    """Why the extension's own organization prefixes are malformed, or None.

    Whether they collide with the platform's routes is checked where the
    permission registry merges the extension.
    """
    if not _is_text_list(prefixes) or not all(isinstance(prefix, str) for prefix in prefixes):
        return "its org_prefixes are not a list of paths"
    for prefix in prefixes:
        if not EXTENSION_ORG_PREFIX_RE.fullmatch(prefix):
            return (
                f"its organization prefix {prefix!r} is not fixed path segments of lowercase "
                "letters, digits and single dashes (/images)"
            )
    for index, prefix in enumerate(prefixes):
        for other in prefixes[index + 1 :]:
            if _path_within(prefix, other) or _path_within(other, prefix):
                return f"its organization prefixes {prefix} and {other} overlap"
    return None


def _path_within(path: str, prefix: str) -> bool:
    """Whether ``path`` is ``prefix`` or lies under it, segment by segment."""
    return path == prefix or path.startswith(prefix + "/")


#: Pydantic's own error types whose message is built from the field's
#: declaration (its bounds, pattern or choices), never from the value given.
#: The others carry text from code that saw the value: a validator's own
#: ``ValueError`` or assertion, an attribute getter, a discriminator's tag.
_QUOTED_ERROR_TYPES = frozenset(get_args(ErrorType)) - {
    "assertion_error",
    "datetime_object_invalid",
    "get_attribute_error",
    "iteration_error",
    "mapping_type",
    "no_such_attribute",
    "timezone_offset",
    "union_tag_invalid",
    "value_error",
}


def _settings_error(exc: Exception) -> str:
    """A settings error, field by field, without the values that were given.

    A pydantic ``ValidationError`` would quote the input, which can be a
    secret, and a validator's own message may quote it too; the reason is
    shown to platform admins. Only pydantic's messages that cannot hold the
    value are quoted.
    """
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            details = errors(include_url=False, include_input=False, include_context=False)
            parts = [
                f"{'.'.join(str(part) for part in item.get('loc', ())) or 'settings'}: "
                + (
                    str(item.get("msg") or "is not valid")
                    if item.get("type") in _QUOTED_ERROR_TYPES
                    else "is not valid (its message is not shown, as it may quote the value)"
                )
                for item in details
            ]
            if parts:
                return "; ".join(parts)
        except Exception:  # noqa: S110 - fall back to the exception's type alone
            pass
    return type(exc).__name__


_ACTION_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_text(value: Any, *, required: bool = False) -> bool:
    return isinstance(value, str) and (not required or bool(value.strip()))


def _is_text_map(value: Any) -> bool:
    return isinstance(value, Mapping) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


def _declared_routes(extension: Extension) -> set[tuple[str, str]]:
    """Every ``(METHOD, path)`` the extension declares in ``routes``."""
    declared: set[tuple[str, str]] = set()
    for entries in extension.routes.values():
        for entry in entries:
            parts = entry.strip().split(maxsplit=1)
            if len(parts) == 2:
                for method in parts[0].split(","):
                    declared.add((method.strip().upper(), parts[1]))
    return declared


def _when_problem(when: Any, what: str) -> str | None:
    """Why a link's or button's ``when`` conditions do not parse, or None."""
    if not _is_text_list(when) or not all(isinstance(item, str) for item in when):
        return f"has {what} whose when is not a list of conditions"
    for condition in when:
        if not EXTENSION_CONDITION_RE.fullmatch(condition):
            return (
                f"has {what} with the condition {condition!r}, which is not key, !key, "
                "key=text or key!=text"
            )
    return None


def _link_problem(link: Any, page_ids: set[str]) -> str | None:
    if not isinstance(link, PageLink):
        return "has a link that is not a PageLink"
    if not _is_text(link.label, required=True) or not _is_text_map(link.params):
        return "has a link without a label or with params that are not text"
    if link.page not in page_ids:
        return f"links to a page it does not declare: {link.page!r}"
    return _when_problem(link.when, f"a link {link.label!r}")


def _action_problem(action: Any, page_ids: set[str], declared: set[tuple[str, str]]) -> str | None:
    if not isinstance(action, PageAction):
        return "has an action that is not a PageAction"
    if not _is_text(action.label, required=True) or not _is_text_map(action.query):
        return "has an action without a label or with a query that is not text"
    if (
        not (_is_text(action.confirm) and _is_text(action.next_page))
        or not isinstance(action.destructive, bool)
        or not isinstance(action.download, bool)
    ):
        return f"has an action {action.label!r} with fields of the wrong type"
    # Upper case only: the web app passes the method on to the capability check.
    if action.download:
        if action.method != "GET":
            return f"has a download {action.label!r} whose method is not GET"
        if action.next_page:
            return f"has a download {action.label!r} that opens another page"
    elif action.method not in _ACTION_METHODS:
        return f"has an action {action.label!r} whose method is not POST, PUT, PATCH or DELETE"
    if (action.method, action.path) not in declared:
        return f"calls {action.method} {action.path}, which is not one of its declared routes"
    if action.next_page and action.next_page not in page_ids:
        return f"opens a page it does not declare: {action.next_page!r}"
    if action.method == "DELETE" and not action.confirm.strip():
        return f"has a DELETE action {action.label!r} that does not ask first (no confirm text)"
    return _when_problem(action.when, f"an action {action.label!r}")


def _column_problem(column: Any) -> str | None:
    if not isinstance(column, PageColumn):
        return "has a column that is not a PageColumn"
    if not (_is_text(column.key, required=True) and _is_text(column.label)):
        return "has a column without a key"
    if column.format not in EXTENSION_COLUMN_FORMATS:
        return f"has a column {column.key!r} with the unknown format {column.format!r}"
    return None


def _input_problem(page_input: Any) -> str | None:
    if not isinstance(page_input, PageInput):
        return "has an input that is not a PageInput"
    if not (_is_text(page_input.key, required=True) and _is_text(page_input.label)):
        return "has an input without a key"
    if page_input.type not in EXTENSION_INPUT_TYPES:
        return f"has an input {page_input.key!r} of the unknown type {page_input.type!r}"
    options = page_input.options
    if (
        not isinstance(page_input.required, bool)
        or not _is_text(page_input.help)
        or not _is_text(page_input.accept)
        or not (_is_text_list(options) and all(isinstance(o, str) for o in options))
    ):
        return f"has an input {page_input.key!r} with fields of the wrong type"
    if page_input.type == "select" and not options:
        return f"has a select input {page_input.key!r} without options"
    # The web app's select cannot hold an empty value: it means "nothing chosen".
    if any(not option.strip() for option in options):
        return f"has an input {page_input.key!r} with an empty option"
    return None


def _page_problem(
    page: ExtensionPage, page_ids: set[str], declared: set[tuple[str, str]]
) -> str | None:
    """Why one page cannot be drawn, or None."""
    if not _is_text(page.title, required=True) or not _is_text(page.description):
        return "has no title"
    if page.kind not in EXTENSION_PAGE_KINDS:
        return f"is of the unknown kind {page.kind!r}"
    if not (
        _is_text(page.source)
        and _is_text(page.items_key)
        and _is_text(page.item_key)
        and _is_text_map(page.source_query)
    ):
        return "has a source of the wrong type"
    if page.item_key and page.kind != "table":
        return "has an item_key but is not a table"
    if page.kind in {"table", "detail"}:
        if ("GET", page.source) not in declared:
            return f"loads GET {page.source or '(none)'}, which is not one of its declared routes"
        if not page.columns:
            return "has no columns"
    if page.kind == "form" and (page.submit is None or not page.inputs):
        return "is a form without inputs or a submit action"
    refresh = page.refresh_seconds
    if isinstance(refresh, bool) or not isinstance(refresh, int):
        return "has a refresh_seconds that is not a whole number"
    if refresh and (
        page.kind == "form"
        or not EXTENSION_MIN_REFRESH_SECONDS <= refresh <= EXTENSION_MAX_REFRESH_SECONDS
    ):
        return (
            f"reloads every {refresh} seconds; a table or detail page may reload every "
            f"{EXTENSION_MIN_REFRESH_SECONDS} to {EXTENSION_MAX_REFRESH_SECONDS} seconds"
        )
    # A reload can reorder the rows; without an identity a row's buttons would
    # then belong to another item.
    if refresh and page.kind == "table" and page.row_actions and not page.item_key.strip():
        return "reloads and has row actions, so it needs an item_key that identifies each item"
    groups: list[tuple[Any, Callable[[Any], str | None]]] = [
        (page.columns, _column_problem),
        (page.inputs, _input_problem),
        (page.links, lambda link: _link_problem(link, page_ids)),
        (page.row_actions, lambda action: _action_problem(action, page_ids, declared)),
        (page.actions, lambda action: _action_problem(action, page_ids, declared)),
    ]
    for items, check in groups:
        if not _is_text_list(items):
            return "has a list field that is not a list"
        for item in items:
            problem = check(item)
            if problem is not None:
                return problem
    if page.row_link is not None:
        problem = _link_problem(page.row_link, page_ids)
        if problem is not None:
            return problem
    if page.submit is not None:
        problem = _action_problem(page.submit, page_ids, declared)
        if problem is not None:
            return problem
        return _file_form_problem(page)
    return None


def _file_form_problem(page: ExtensionPage) -> str | None:
    """Why a form with a file input cannot send it, or None.

    The file is the request body itself, so the form has one at most, its
    submit is a POST or PUT, and every other input must reach the call
    through its path or query (it has no body to go in).
    """
    files = [page_input for page_input in page.inputs if page_input.type == "file"]
    if not files:
        return None
    if len(files) > 1:
        return "is a form with more than one file input"
    submit = page.submit
    assert submit is not None  # checked by the caller
    if submit.method not in {"POST", "PUT"} or submit.download:
        return "sends a file but its submit is not a POST or PUT"
    # ``<file>.name`` is the chosen file's name; an input of that key would
    # make it say two things.
    file_name = f"{files[0].key}.name"
    for page_input in page.inputs:
        if page_input.key == file_name:
            return f"has an input {file_name!r}, the key that holds its file input's name"
    # An input's value is a scalar, so only its exact key reaches the call;
    # ``<file>.name`` names the file input, which is not checked here.
    used = set(submit.query.values())
    used |= {match.split(":", 1)[0] for match in re.findall(r"{([^}]+)}", submit.path)}
    for page_input in page.inputs:
        if page_input.type != "file" and page_input.key not in used:
            return (
                f"sends a file, so its input {page_input.key!r} must be used by its submit's "
                "path or query"
            )
    return None


def _pages_problem(extension: Extension) -> str | None:
    """Why the extension's pages or menu cannot be drawn, or None."""
    pages, menu = extension.pages, extension.menu
    if not (_is_text_list(pages) and all(isinstance(page, ExtensionPage) for page in pages)):
        return "its pages are not a list of ExtensionPage"
    if not (_is_text_list(menu) and all(isinstance(item, ExtensionMenuItem) for item in menu)):
        return "its menu is not a list of ExtensionMenuItem"
    page_ids: set[str] = set()
    for page in pages:
        if not isinstance(page.id, str) or not EXTENSION_PAGE_ID_RE.fullmatch(page.id):
            return f"its page id {page.id!r} is not lowercase letters, digits and single dashes"
        if page.id in page_ids:
            return f"it declares the page {page.id!r} twice"
        page_ids.add(page.id)
    declared = _declared_routes(extension)
    for page in pages:
        problem = _page_problem(page, page_ids, declared)
        if problem is not None:
            return f"its page {page.id!r} {problem}"
    for item in menu:
        if not _is_text(item.label, required=True):
            return "its menu has an entry without a label"
        if item.page not in page_ids:
            return f"its menu opens a page it does not declare: {item.page!r}"
        if item.group not in EXTENSION_MENU_GROUPS:
            return f"its menu entry {item.label!r} names the unknown group {item.group!r}"
        if item.icon not in EXTENSION_MENU_ICONS:
            return f"its menu entry {item.label!r} names the unknown icon {item.icon!r}"
    return None


def _problem(extension: Extension) -> str | None:
    """Why a registered extension cannot run on this platform, or None."""
    if not isinstance(extension.id, str) or not EXTENSION_ID_RE.fullmatch(extension.id):
        return (
            f"its id {extension.id!r} is not 2 to 40 lowercase letters, digits and single "
            "dashes starting with a letter"
        )
    if (
        isinstance(extension.contract, bool)
        or not isinstance(extension.contract, int)
        or extension.contract != EXTENSION_CONTRACT_VERSION
    ):
        return (
            f"it was written for extension contract {extension.contract!r}; this platform "
            f"implements contract {EXTENSION_CONTRACT_VERSION}"
        )
    return _shape_problem(extension)


def _entry_points() -> Iterable[Any]:
    """The installed entry points of the extensions group (a test seam)."""
    from importlib.metadata import entry_points

    return entry_points(group=EXTENSION_ENTRY_POINT_GROUP)


_lock = threading.Lock()
_installed: dict[str, InstalledExtension] | None = None
_refused: dict[str, RefusedExtension] = {}


def _discover() -> None:
    global _installed
    installed: dict[str, InstalledExtension] = {}
    refused: dict[str, RefusedExtension] = {}
    try:
        entry_points = list(_entry_points())
    except Exception:
        logger.exception("Could not list installed extensions; running without any")
        entry_points = []
    seen: dict[str, int] = {}
    for ep in entry_points:
        seen[ep.name] = seen.get(ep.name, 0) + 1
    for ep in entry_points:
        dist = getattr(ep, "dist", None)
        distribution = getattr(dist, "name", None)
        version = getattr(dist, "version", None)
        reason: str | None = None
        extension: Extension | None = None
        if seen[ep.name] > 1:
            reason = f"{seen[ep.name]} installed packages claim the id {ep.name!r}"
        else:
            registry = ExtensionRegistry(ep.name)
            try:
                ep.load()(registry)
            except Exception as exc:
                logger.exception("Extension %s failed to register", ep.name)
                reason = f"its register() failed: {type(exc).__name__}: {exc}"
            else:
                extension = registry.extension
                if extension is None:
                    reason = "its register() registered no extension"
                else:
                    try:
                        reason = _problem(extension)
                    except Exception as exc:
                        reason = f"its declaration could not be checked: {type(exc).__name__}"
        own_settings: Any = None
        if reason is None and extension is not None and extension.settings is not None:
            try:
                own_settings = extension.settings()
            except Exception as exc:
                logger.error("Extension %s: its settings do not validate", ep.name)
                reason = f"its settings do not validate: {_settings_error(exc)}"
        if reason is not None or extension is None:
            reason = reason or "it registered nothing usable"
            logger.error("Extension %s refused: %s", ep.name, reason)
            refused[ep.name] = RefusedExtension(ep.name, distribution, version, reason)
            continue
        installed[ep.name] = InstalledExtension(extension, distribution, version, own_settings)
        logger.info("Loaded extension %s (%s %s)", ep.name, distribution, version)
    for extension_id, reason in _audit_vocabulary_clashes(installed).items():
        found = installed.pop(extension_id)
        logger.error("Extension %s refused: %s", extension_id, reason)
        refused[extension_id] = RefusedExtension(
            extension_id, found.distribution, found.version, reason
        )
    _refused.clear()
    _refused.update(refused)
    _installed = installed


def _ensure_discovered() -> dict[str, InstalledExtension]:
    if _installed is None:
        with _lock:
            if _installed is None:
                _discover()
    assert _installed is not None
    return _installed


def installed_extensions() -> list[InstalledExtension]:
    """The extensions this process runs, sorted by id (refused ones excluded)."""
    installed = _ensure_discovered()
    return [installed[key] for key in sorted(installed)]


def get_extension(extension_id: str) -> InstalledExtension | None:
    """An installed, not refused extension by id."""
    return _ensure_discovered().get(extension_id)


def refused_extensions() -> list[RefusedExtension]:
    """Installed extensions this process refused, sorted by id, with the reason."""
    _ensure_discovered()
    return [_refused[key] for key in sorted(_refused)]


def extension_audit_vocabulary() -> tuple[frozenset[str], frozenset[str]]:
    """The audit resource types and event namespaces the installed (not refused) extensions declare."""
    running = installed_extensions()
    return (
        frozenset(name for item in running for name in item.extension.audit_resource_types),
        frozenset(name for item in running for name in item.extension.audit_namespaces),
    )


def refuse_extension(extension_id: str, reason: str) -> None:
    """Take an installed extension out of service in this process, with a reason.

    For the platform's own checks after discovery (permissions that collide
    with its own, audit decisions that do not parse). A no-op for an id that
    is not installed.
    """
    installed = _ensure_discovered()
    with _lock:
        found = installed.pop(extension_id, None)
        if found is None:
            return
        logger.error("Extension %s refused: %s", extension_id, reason)
        _refused[extension_id] = RefusedExtension(
            extension_id, found.distribution, found.version, reason
        )


def reset_extensions_for_tests() -> None:
    """Forget what was discovered, so the next call discovers again."""
    global _installed
    with _lock:
        _installed = None
        _refused.clear()


__all__ = [
    "ExtensionRegistry",
    "InstalledExtension",
    "RefusedExtension",
    "extension_audit_vocabulary",
    "get_extension",
    "installed_extensions",
    "refuse_extension",
    "refused_extensions",
    "reset_extensions_for_tests",
]
