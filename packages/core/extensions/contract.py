# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What an extension declares to the platform.

An extension is an optional part of the platform shipped as its own Python
package: API routes, the permissions that guard them, their audit
decisions, and lifecycle hooks. The platform discovers installed extensions
through the ``hegemony.extensions`` entry-point group (see
:mod:`packages.core.extensions.registry`), mounts their routes, and serves
them only while a platform admin has the extension enabled, which is stored
in the database and switched without a restart.

Entry-point modules must stay light: the platform loads them while it builds
its permission registry, so they must not import ``apps.api`` at module
level. Anything heavier goes inside the callables below, which the platform
calls once it is up.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

#: The contract this platform implements. An extension declares the one it was
#: written for; any other is refused with a reason rather than half-loaded.
EXTENSION_CONTRACT_VERSION = 1

#: Entry-point group extensions register under; the entry-point name is the
#: extension id.
EXTENSION_ENTRY_POINT_GROUP = "hegemony.extensions"

#: An extension id: lowercase letters, digits and single dashes, 2 to 40
#: characters, starting with a letter. It names the extension in the API, the
#: database and its audit entries.
EXTENSION_ID_RE = re.compile(r"^[a-z](?:[a-z0-9]|-(?=[a-z0-9])){1,39}$")


#: An organization-scoped path prefix an extension owns: one or more fixed
#: segments of lowercase letters, digits and single dashes (``/images``).
EXTENSION_ORG_PREFIX_RE = re.compile(r"^(?:/[a-z0-9]+(?:-[a-z0-9]+)*)+$")

#: An audit resource type or event namespace an extension declares: lowercase
#: letters, digits and underscores, starting with a letter, up to 64.
EXTENSION_AUDIT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def extension_name_prefix(extension_id: str) -> str:
    """The extension's id as a name prefix: dashes become underscores (``demo_shop``).

    Its audit event namespaces start with it, and its tables should; its
    migrations' version table is ``alembic_version_<prefix>``.
    """
    return extension_id.replace("-", "_")


@dataclass(frozen=True)
class ExtensionContext:
    """What a hook gets: the extension's id, the platform's and its own settings, a logger."""

    extension_id: str
    # packages.core.settings.Settings; typed loosely so this module stays import-light.
    settings: Any
    logger: logging.Logger
    # The extension's own settings (an instance of its ``settings`` class), or
    # None when it declares none.
    extension_settings: Any = None


#: A lifecycle hook: an async callable taking the :class:`ExtensionContext`.
ExtensionHook = Callable[[ExtensionContext], Awaitable[None]]

# --- Pages ------------------------------------------------------------------
#
# An extension describes its web pages as data; the web app draws them, so an
# extension ships no front-end code. Every API call a page makes names one of
# the extension's own declared routes verbatim (``routes`` below), so a page
# can reach only its extension's API, and the web app can ask the caller's
# capabilities whether to show a button at all. Values fill ``{name}``
# placeholders and query parameters by key: from the row (a table's row
# actions and links), from the loaded object (a detail page), then from the
# page's own URL query parameters. A key may be dotted (``origin.kind``).
#
# A link or a button may be shown only for some rows or objects: ``when``
# lists conditions on the same values, all of which must hold. A condition is
# a value key (``can_manage``: the value is true, a number other than 0, a
# non-empty list, an object, or a text other than empty, ``false`` and ``0``;
# URL parameters are text, so ``?allowed=false`` reads as false), ``!key`` (it
# is not), ``key=text`` (its text is ``text``) or ``key!=text``.

#: Page kinds the web app draws.
EXTENSION_PAGE_KINDS = frozenset({"table", "detail", "form"})

#: How a column or detail field shows its value. ``badge`` draws the text in
#: a badge; ``progress`` draws a number from 0 to 100 as a bar.
EXTENSION_COLUMN_FORMATS = frozenset(
    {"text", "code", "number", "bytes", "datetime", "boolean", "badge", "progress"}
)

#: Input types a form offers. A ``file`` input's file is sent as the request
#: body itself, so a form has at most one, and its other inputs go into the
#: submit call's path or query.
EXTENSION_INPUT_TYPES = frozenset({"text", "textarea", "number", "boolean", "select", "file"})

#: A ``when`` condition: a value key, optionally negated (``!key``) or
#: compared with a text (``key=text``, ``key!=text``).
EXTENSION_CONDITION_RE = re.compile(
    r"^(?:!?[A-Za-z_][A-Za-z0-9_.]*|[A-Za-z_][A-Za-z0-9_.]*!?=[^\s]*)$"
)

#: How often a page may reload its data on its own, in seconds (0 = never).
EXTENSION_MIN_REFRESH_SECONDS = 2
EXTENSION_MAX_REFRESH_SECONDS = 3600

#: Sidebar sections an extension's menu entry can join; ``extensions`` is a
#: section of its own, above Settings.
EXTENSION_MENU_GROUPS = frozenset(
    {"runtime", "build", "resources", "artifacts", "inventory", "extensions"}
)

#: Icons the web app has for extension menu entries.
EXTENSION_MENU_ICONS = frozenset(
    {
        "archive",
        "box",
        "boxes",
        "container",
        "database",
        "file",
        "folder",
        "globe",
        "hard-drive",
        "layers",
        "list",
        "network",
        "package",
        "puzzle",
        "server",
        "shield",
        "tag",
        "wrench",
    }
)

#: A page id: lowercase letters, digits and single dashes, starting with a letter.
EXTENSION_PAGE_ID_RE = re.compile(r"^[a-z](?:[a-z0-9]|-(?=[a-z0-9])){0,39}$")


@dataclass(frozen=True)
class PageColumn:
    """One column of a table, or one field of a detail page."""

    # Key of the value in the row or object; may be dotted (``origin.kind``).
    key: str
    label: str
    # One of EXTENSION_COLUMN_FORMATS.
    format: str = "text"


@dataclass(frozen=True)
class PageInput:
    """One input of a form; its value is sent under ``key`` in the JSON body."""

    key: str
    label: str
    # One of EXTENSION_INPUT_TYPES.
    type: str = "text"
    required: bool = False
    # The choices of a ``select`` input.
    options: Sequence[str] = ()
    help: str = ""
    # A ``file`` input's accepted types, as the browser's ``accept`` takes them
    # (``.tar,application/x-tar``); empty accepts any file. Its value's name is
    # the value key ``<key>.name``.
    accept: str = ""


@dataclass(frozen=True)
class PageLink:
    """A link to another page of the same extension."""

    label: str
    # Id of the target page.
    page: str
    # The target page's URL query parameters: parameter -> value key.
    params: Mapping[str, str] = field(default_factory=dict)
    # Conditions on the row or object, all of which must hold for the link to
    # show (see EXTENSION_CONDITION_RE).
    when: Sequence[str] = ()


@dataclass(frozen=True)
class PageAction:
    """A button that calls one of the extension's routes."""

    label: str
    # POST, PUT, PATCH or DELETE; GET for a download.
    method: str
    # One of the extension's declared routes, verbatim; ``{name}`` is filled
    # from the value key ``name``.
    path: str
    # The API call's query parameters: parameter -> value key.
    query: Mapping[str, str] = field(default_factory=dict)
    # When set, asked before the call. Required for DELETE.
    confirm: str = ""
    destructive: bool = False
    # Id of the page to open after the call succeeds, with this page's URL
    # query parameters plus a form's submitted values; empty reloads this one.
    next_page: str = ""
    # Conditions on the row or object, all of which must hold for the button
    # to show (see EXTENSION_CONDITION_RE).
    when: Sequence[str] = ()
    # A GET that saves what the route answers as a file, named as its
    # Content-Disposition header says.
    download: bool = False


@dataclass(frozen=True)
class ExtensionPage:
    """One page of an extension, drawn by the web app at ``/x/<extension>/<page>``.

    ``table`` lists the items a GET route returns, ``detail`` shows the one
    object a GET route returns, ``form`` sends its inputs to a route.
    """

    id: str
    title: str
    # One of EXTENSION_PAGE_KINDS.
    kind: str
    description: str = ""
    # table, detail: the GET route that loads the page, verbatim, and its
    # query parameters (parameter -> value key, from the page's URL).
    source: str = ""
    source_query: Mapping[str, str] = field(default_factory=dict)
    # table: the list inside the response object; empty when the response is
    # the list itself.
    items_key: str = "items"
    # table: the field that identifies each item (``id``, say), so a row
    # keeps its place across reloads. Required when the page reloads and has
    # row actions.
    item_key: str = ""
    # table: the columns; detail: the fields.
    columns: Sequence[PageColumn] = ()
    # table: where a row leads, and the buttons on each row.
    row_link: PageLink | None = None
    row_actions: Sequence[PageAction] = ()
    # Links in the page header (a "New item" form, say).
    links: Sequence[PageLink] = ()
    # table, detail: buttons in the page header, acting on the loaded object
    # (a table's whole response).
    actions: Sequence[PageAction] = ()
    # form: the inputs and the call that sends them.
    inputs: Sequence[PageInput] = ()
    submit: PageAction | None = None
    # table, detail: reload the data this often, in seconds, while the page
    # is open (a transfer's progress, say); 0 never does.
    refresh_seconds: int = 0


@dataclass(frozen=True)
class ExtensionMenuItem:
    """A sidebar entry that opens one of the extension's pages."""

    label: str
    # Id of the page it opens.
    page: str
    # One of EXTENSION_MENU_GROUPS.
    group: str = "extensions"
    # One of EXTENSION_MENU_ICONS.
    icon: str = "puzzle"


# --- Step access ------------------------------------------------------------
#
# A container step (its handler runs containers: container.run,
# ansible.playbook, tf.plan, ...) can get access an extension provides: a
# login to a container registry, a registry that keeps copies of the images
# the step pulls, and where an image the step builds goes. Before such a step
# runs, the worker asks the API once; the API asks every enabled extension
# that declares ``step_access``, in id order, and hands the worker what they
# grant. When the step ends, the worker hands each grant's ``handle`` back and
# the API calls the extension's ``revoke_step_access``. No extension code runs
# in the worker.


@dataclass(frozen=True)
class StepAccessRequest:
    """The container step that asks, as the API knows it."""

    run_id: str
    step_id: str
    # The run's organization.
    org_id: str
    org_slug: str
    # How long what is granted should last at most: the step's own timeout
    # plus a margin, clamped by the platform to 1 minute .. 24 hours.
    ttl_seconds: int
    # Whether the step builds an image (its handler declares builds_images).
    builds_images: bool


@dataclass(frozen=True)
class RegistryLogin:
    """A login the step's Docker configuration gets for one registry host."""

    registry: str
    username: str
    password: str


@dataclass(frozen=True)
class ImageCacheAccess:
    """A registry that keeps copies of the images the step pulls (the step SDK's ``ImageCache``)."""

    # Host name image references use.
    registry: str
    # Base URL of the registry's HTTP API, as the worker reaches it.
    api_url: str
    # Repository prefix the step reads first and writes its copies under.
    namespace: str
    # Read-only prefixes consulted after ``namespace``, in order.
    read_namespaces: Sequence[str] = ()


@dataclass(frozen=True)
class ImageBuildAccess:
    """Where an image the step builds goes (the step SDK's ``ImageBuild``)."""

    registry: str
    namespace: str
    # Whether the build is pushed there; otherwise it stays in the sandbox
    # daemon under that name.
    push: bool = True


@dataclass(frozen=True)
class StepAccess:
    """What an extension grants one container step."""

    # Handed back to ``revoke_step_access`` when the step ends: 1 to 200
    # characters, no "/".
    handle: str
    logins: Sequence[RegistryLogin] = ()
    image_cache: ImageCacheAccess | None = None
    # For a step that builds an image only.
    image_build: ImageBuildAccess | None = None


class StepAccessRefused(Exception):
    """Raised by a step-access hook that refuses on purpose; the step's log quotes the message.

    Any other exception is reported by its type alone, since its message may
    carry what the hook was given.
    """


#: An extension's step-access hook: the context, an open database session
#: (SQLAlchemy ``AsyncSession``; the API commits what the hook did once it
#: answers, and rolls it back when it raises) and the request. Returns what it
#: grants, or None for nothing.
StepAccessHook = Callable[
    [ExtensionContext, Any, StepAccessRequest], Awaitable["StepAccess | None"]
]
#: Revokes what a step was granted once it ends: the context, a session, the
#: run id and the grant's handle. Safe to call for a grant already revoked.
StepRevokeHook = Callable[[ExtensionContext, Any, str, str], Awaitable[None]]

# --- Jobs -------------------------------------------------------------------
#
# Background work the platform's maintenance runner does for an extension
# (a cleanup, say): the scheduler's maintenance tick runs a due job in one
# API process at a time, under the same lease as the platform's own jobs,
# and only while the extension is enabled. A job runs in whichever API
# process the tick reaches, so it must not rely on what the extension's
# startup hook set up in that process. Its state is listed with the
# platform's jobs under the name ``<extension id>:<job name>``.

#: A job name: lowercase letters, digits and underscores, starting with a letter.
EXTENSION_JOB_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")

#: The shortest interval a job may declare, in seconds.
EXTENSION_MIN_JOB_INTERVAL_SECONDS = 60


@dataclass(frozen=True)
class ExtensionJobResult:
    """What one run of a job did: counts and notes the platform keeps with the job's state."""

    scanned: int = 0
    affected: int = 0
    # JSON-serializable values only.
    notes: Mapping[str, Any] = field(default_factory=dict)


#: A job's work: the context, an open database session (SQLAlchemy
#: ``AsyncSession``; the job commits what it writes) and the time the run
#: started. An exception marks the run failed, with its message.
ExtensionJobHandler = Callable[[ExtensionContext, Any, datetime], Awaitable[ExtensionJobResult]]


@dataclass(frozen=True)
class ExtensionJob:
    """A job the platform runs for the extension every ``interval_seconds``.

    It runs once the interval has passed since its last run finished, or at
    the next maintenance tick after ``request_job_run``
    (``apps.api.services.maintenance``) asked for it, a "Run now" button's
    route, say.
    """

    # See EXTENSION_JOB_NAME_RE; unique within the extension.
    name: str
    # One line for the platform's list of maintenance jobs.
    description: str
    run: ExtensionJobHandler
    # At least EXTENSION_MIN_JOB_INTERVAL_SECONDS.
    interval_seconds: int = 86400


def extension_job_name(extension_id: str, job_name: str) -> str:
    """The name the platform lists an extension's job under: ``<extension id>:<job name>``.

    The colon keeps it apart from the platform's own job names.
    """
    return f"{extension_id}:{job_name}"


@dataclass(frozen=True)
class Extension:
    """One extension, as it registers itself.

    Every field but the identity is optional: an extension declares only what
    it brings.
    """

    # The extension's id; must equal its entry-point name (see EXTENSION_ID_RE).
    id: str
    # Name and one-line description, shown to platform admins.
    name: str
    description: str
    # The contract version the extension was written against.
    contract: int = EXTENSION_CONTRACT_VERSION
    # Returns the extension's API routers (FastAPI ``APIRouter`` objects).
    # Called once, after the platform's own routers are mounted. Every route
    # answers 404 while the extension is disabled.
    routers: Callable[[], Sequence[Any]] | None = None
    # Permission actions, in the shape of ``apps/api/auth/actions.yaml``:
    # ``{"resource:verb": {"policy": ..., "description": ...}}``. Keys must
    # not collide with the platform's or another extension's.
    actions: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # Route policies, in the shape of ``apps/api/auth/routes.yaml``:
    # ``{"resource:verb": ["GET /path", ...]}``, naming this extension's own
    # actions only.
    routes: Mapping[str, Sequence[str]] = field(default_factory=dict)
    # Audit decisions for the extension's mutating routes, in the shape of
    # ``apps/api/audit_coverage.yaml``: ``{"audited": [...], "exempt": [...]}``.
    audit_coverage: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    # Audit vocabulary of its own (see EXTENSION_AUDIT_NAME_RE): the resource
    # types its entries are about (``demo_item``), and the namespaces of its
    # own event types (``demo``, for ``demo.item_published``), which start
    # with extension_name_prefix(id). Neither may be the platform's or another
    # extension's. Its audit decisions and entries may use these besides the
    # platform's.
    audit_resource_types: Sequence[str] = ()
    audit_namespaces: Sequence[str] = ()
    # Tables of its own: a directory of Alembic revisions (one head), applied
    # by the platform's migrate command after its own, with the version kept
    # in ``alembic_version_<prefix>``. Name the tables ``<prefix>_...``. An
    # extension whose tables are behind is refused at API start.
    migrations: str | os.PathLike[str] | None = None
    # Called in the API process that enables the extension, before it is
    # marked enabled: one-time setup (a bucket, a key). An exception keeps the
    # extension disabled and is reported to the admin.
    on_enable: ExtensionHook | None = None
    # Called in the API process that disables it, before it is marked
    # disabled. An exception keeps it enabled.
    on_disable: ExtensionHook | None = None
    # Called in every API process: at startup while the extension is enabled,
    # and right after it is enabled in that process. Per-process setup only;
    # another API replica runs it at its next start, so state it needs must be
    # created lazily too.
    startup: ExtensionHook | None = None
    # Called in every API process at shutdown while the extension is started.
    shutdown: ExtensionHook | None = None
    # Web pages, described as data (see ExtensionPage), and the sidebar
    # entries that open them. Served to the web app while the extension is
    # enabled.
    pages: Sequence[ExtensionPage] = ()
    menu: Sequence[ExtensionMenuItem] = ()
    # Organization-scoped path prefixes the extension owns (``/images``; see
    # EXTENSION_ORG_PREFIX_RE). A route under one needs an active
    # organization, and its role policies are the caller's membership roles in
    # it, as on the platform's ``/devices`` or ``/secrets``; every other route
    # of the extension is platform-scoped. No route the platform or another
    # extension declares may fall under one.
    org_prefixes: Sequence[str] = ()
    # The extension's own settings: a class, typically a pydantic-settings
    # ``BaseSettings`` with its own env prefix (``HEGEMONY_REGISTRY_``). The
    # platform builds it once when it discovers the extension and hands the
    # instance to every hook as ``context.extension_settings``. Settings that
    # do not validate refuse the extension.
    settings: type[Any] | None = None
    # Access for container steps (see StepAccessRequest); declare both or
    # neither.
    step_access: StepAccessHook | None = None
    revoke_step_access: StepRevokeHook | None = None
    # Background jobs the platform runs while the extension is enabled (see
    # ExtensionJob).
    jobs: Sequence[ExtensionJob] = ()


__all__ = [
    "EXTENSION_AUDIT_NAME_RE",
    "EXTENSION_COLUMN_FORMATS",
    "EXTENSION_CONDITION_RE",
    "EXTENSION_CONTRACT_VERSION",
    "EXTENSION_ENTRY_POINT_GROUP",
    "EXTENSION_ID_RE",
    "EXTENSION_INPUT_TYPES",
    "EXTENSION_JOB_NAME_RE",
    "EXTENSION_MAX_REFRESH_SECONDS",
    "EXTENSION_MENU_GROUPS",
    "EXTENSION_MENU_ICONS",
    "EXTENSION_MIN_JOB_INTERVAL_SECONDS",
    "EXTENSION_MIN_REFRESH_SECONDS",
    "EXTENSION_ORG_PREFIX_RE",
    "EXTENSION_PAGE_ID_RE",
    "EXTENSION_PAGE_KINDS",
    "Extension",
    "ExtensionContext",
    "ExtensionHook",
    "ExtensionJob",
    "ExtensionJobHandler",
    "ExtensionJobResult",
    "ExtensionMenuItem",
    "ExtensionPage",
    "ImageBuildAccess",
    "ImageCacheAccess",
    "PageAction",
    "PageColumn",
    "PageInput",
    "PageLink",
    "RegistryLogin",
    "StepAccess",
    "StepAccessHook",
    "StepAccessRefused",
    "StepAccessRequest",
    "StepRevokeHook",
    "extension_job_name",
    "extension_name_prefix",
]
