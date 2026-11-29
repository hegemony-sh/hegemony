# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry extension's web pages and sidebar entry, as data.

The platform's web app draws them; the extension ships no front-end code.
Artifacts → Container Images lists the namespaces the caller sees (the
organization's own, the shared organization's, the global one); a namespace
lists its repositories, a repository its tags. Retention shows the daily
cleanup's rules, which platform admins edit, preview and run. Organization admins delete,
download and import in their organization's namespace, platform admins in
the global one: the buttons show where the answers say ``can_manage``, and
each calls the route of its namespace (``/images`` or ``/platform/images``).
"""

from __future__ import annotations

from dataclasses import replace

from packages.core.extensions import (
    ExtensionMenuItem,
    ExtensionPage,
    PageAction,
    PageColumn,
    PageInput,
    PageLink,
)

#: Conditions: the caller manages the row's namespace, an organization's or the global one.
_ORG = ("can_manage", "namespace!=global")
_GLOBAL = ("can_manage", "namespace=global")

_NAMESPACES = ExtensionPage(
    id="images",
    title="Container Images",
    kind="table",
    description=(
        "The platform registry's images you can see: your organization's own and the "
        "copies its steps keep, the shared organization's, and the global ones."
    ),
    source="/images/namespaces",
    items_key="namespaces",
    item_key="namespace",
    columns=(
        PageColumn("label", "Namespace"),
        PageColumn("namespace", "Path", "code"),
        PageColumn("kind", "Kind", "badge"),
        PageColumn("repository_count", "Repositories", "number"),
        PageColumn("size_bytes", "Stored", "bytes"),
    ),
    row_link=PageLink("Open", "repositories", {"namespace": "namespace"}),
    links=(PageLink("Usage by namespace", "usage"), PageLink("Retention", "retention")),
)

_REPOSITORIES = ExtensionPage(
    id="repositories",
    title="Repositories",
    kind="table",
    description=(
        "A namespace's repositories. A cached copy's name starts with the registry it "
        "was copied from; the daily cleanup deletes it once nobody used it for as long as "
        "Retention says."
    ),
    source="/images/repositories",
    source_query={"namespace": "namespace"},
    item_key="name",
    columns=(
        PageColumn("path", "Repository", "code"),
        PageColumn("origin.kind", "Origin", "badge"),
        PageColumn("origin.upstream", "Copied from", "code"),
        PageColumn("tag_count", "Tags", "number"),
        PageColumn("size_bytes", "Stored", "bytes"),
        PageColumn("last_updated", "Updated", "datetime"),
        PageColumn("pull_count", "Pulls", "number"),
    ),
    row_link=PageLink("Open", "repository", {"name": "name"}),
    links=(
        PageLink("Import image", "import", when=("can_manage", "kind!=global")),
        PageLink("Import image", "import-global", when=("can_manage", "kind=global")),
        PageLink("Imports", "transfers", when=("can_manage", "kind!=global")),
        PageLink("Imports", "transfers-global", when=("can_manage", "kind=global")),
    ),
)

_REPOSITORY = ExtensionPage(
    id="repository",
    title="Repository",
    kind="table",
    description=(
        "A repository's tags. Deleting a tag keeps the image while another tag points "
        "at it; a cached copy keeps its key tag (sha256_…) until that is deleted too."
    ),
    source="/images/repository",
    source_query={"name": "name"},
    items_key="tags",
    item_key="tag",
    columns=(
        PageColumn("tag", "Tag", "code"),
        PageColumn("digest", "Digest", "code"),
        PageColumn("platforms", "Platforms"),
        PageColumn("size_bytes", "Size", "bytes"),
        PageColumn("pushed_at", "Pushed", "datetime"),
        PageColumn("last_pulled_at", "Last pulled", "datetime"),
        PageColumn("pull_count", "Pulls", "number"),
        PageColumn("is_cache_key", "Cache key", "boolean"),
    ),
    row_actions=(
        PageAction(
            "Download",
            "GET",
            "/images/repository/archive",
            query={"name": "repository", "tag": "tag"},
            download=True,
            when=_ORG,
        ),
        PageAction(
            "Download",
            "GET",
            "/platform/images/repository/archive",
            query={"name": "repository", "tag": "tag"},
            download=True,
            when=_GLOBAL,
        ),
        PageAction(
            "Delete tag",
            "DELETE",
            "/images/repository/tag",
            query={"name": "repository", "tag": "tag"},
            confirm="Delete this tag?",
            destructive=True,
            when=_ORG,
        ),
        PageAction(
            "Delete tag",
            "DELETE",
            "/platform/images/repository/tag",
            query={"name": "repository", "tag": "tag"},
            confirm="Delete this tag?",
            destructive=True,
            when=_GLOBAL,
        ),
    ),
    actions=(
        PageAction(
            "Delete repository",
            "DELETE",
            "/images/repository",
            query={"name": "name"},
            confirm="Delete this repository with every tag in it?",
            destructive=True,
            next_page="images",
            when=_ORG,
        ),
        PageAction(
            "Delete repository",
            "DELETE",
            "/platform/images/repository",
            query={"name": "name"},
            confirm="Delete this repository with every tag in it?",
            destructive=True,
            next_page="images",
            when=_GLOBAL,
        ),
    ),
)


def _import_form(page_id: str, title: str, upload: str, next_page: str) -> ExtensionPage:
    return ExtensionPage(
        id=page_id,
        title=title,
        kind="form",
        description=(
            "Upload an OCI image layout archive (docker save on Docker 25 or later, or "
            "skopeo copy … oci-archive:…). It is checked first; the push then runs in "
            "the background, and Imports shows how far it got."
        ),
        inputs=(
            PageInput(
                "path",
                "Name",
                required=True,
                help="Within the namespace, such as tools/netshoot. Its first part may not "
                "look like a registry host (a dot, or localhost).",
            ),
            PageInput("tag", "Tag", required=True, help="Such as 1.0 or latest."),
            PageInput(
                "archive",
                "Archive",
                "file",
                required=True,
                accept=".tar,application/x-tar",
            ),
        ),
        submit=PageAction(
            "Import",
            "POST",
            upload,
            query={"path": "path", "tag": "tag", "filename": "archive.name"},
            next_page=next_page,
        ),
    )


_IMPORT = _import_form(
    "import", "Import an image", "/images/transfers/upload", next_page="transfers"
)
_IMPORT_GLOBAL = _import_form(
    "import-global",
    "Import a global image",
    "/platform/images/transfers/upload",
    next_page="transfers-global",
)

_TRANSFER_COLUMNS = (
    PageColumn("repository", "Repository", "code"),
    PageColumn("tag", "Tag", "code"),
    PageColumn("status", "Status", "badge"),
    PageColumn("percent", "Progress", "progress"),
    PageColumn("archive_name", "Archive"),
    PageColumn("created_by", "By"),
    PageColumn("created_at", "Started", "datetime"),
    PageColumn("error", "Error"),
)


def _transfers(page_id: str, title: str, source: str) -> ExtensionPage:
    return ExtensionPage(
        id=page_id,
        title=title,
        kind="table",
        description=(
            "Image imports, newest first. An import an API restart stopped is shown failed."
        ),
        source=source,
        items_key="",
        item_key="id",
        columns=_TRANSFER_COLUMNS,
        refresh_seconds=3,
    )


_TRANSFERS = _transfers("transfers", "Imports", "/images/transfers")
_TRANSFERS_GLOBAL = _transfers("transfers-global", "Global imports", "/platform/images/transfers")

_USAGE = ExtensionPage(
    id="usage",
    title="Usage by namespace",
    kind="table",
    description="Every namespace's share of the registry's store (platform admins).",
    source="/platform/images/usage",
    items_key="",
    item_key="namespace",
    columns=(
        PageColumn("label", "Namespace"),
        PageColumn("namespace", "Path", "code"),
        PageColumn("kind", "Kind", "badge"),
        PageColumn("repository_count", "Repositories", "number"),
        PageColumn("size_bytes", "Stored", "bytes"),
    ),
)

#: The rules' fields, which the edit form takes and the Retention page passes it.
_RULES = (
    "cache_unused_days",
    "cache_keep_newest",
    "run_tags_max_age_days",
    "run_tags_keep_newest",
)

_RUN_NOW = PageAction(
    "Run now",
    "POST",
    "/platform/images/retention/run",
    confirm=(
        "Run the cleanup now? Within a minute it deletes, in every namespace, what Preview "
        "lists under the saved rules."
    ),
    destructive=True,
    when=("can_manage",),
)

_RETENTION = ExtensionPage(
    id="retention",
    title="Retention",
    kind="detail",
    description=(
        "When the daily cleanup deletes images from the platform registry. The rules apply "
        "to every namespace; platform admins change them. An image a run that has not "
        "finished names (the image a plan waiting for approval recorded, say) is never "
        "deleted, and neither is one pulled within the last day or one the registry has no "
        "push or pull time for. The cleanup deletes tags; an image left without tags goes at "
        "the registry's next garbage collection."
    ),
    source="/images/retention",
    columns=(
        PageColumn("cached_copies", "Cached copies"),
        PageColumn("build_tags", "Build tags"),
        PageColumn("other_images", "Other images"),
        PageColumn("rules_source", "Rules"),
        PageColumn("updated_at", "Saved", "datetime"),
        PageColumn("last_cleanup", "Last cleanup"),
        PageColumn("last_cleanup_finished_at", "Finished", "datetime"),
        PageColumn("last_removed_images", "Images deleted", "number"),
        PageColumn("last_removed_tags", "Tags deleted", "number"),
        PageColumn("last_freed_bytes", "Freed, at most", "bytes"),
        PageColumn("last_failed_deletes", "Deletes refused", "number"),
        PageColumn("last_kept_for_runs", "Kept for unfinished runs", "number"),
        PageColumn("last_kept_recently_pulled", "Kept, pulled within a day", "number"),
        PageColumn("schedule", "Schedule"),
        PageColumn("next_cleanup_at", "Next cleanup", "datetime"),
    ),
    links=(
        PageLink(
            "Edit rules",
            "retention-edit",
            params={key: key for key in _RULES},
            when=("can_manage",),
        ),
        PageLink("Preview", "retention-preview", when=("can_manage",)),
    ),
    actions=(_RUN_NOW,),
    # Run now starts the cleanup at the next maintenance tick; the page follows it.
    refresh_seconds=10,
)

_RETENTION_EDIT = ExtensionPage(
    id="retention-edit",
    title="Edit retention rules",
    kind="form",
    description=(
        "The rules apply to every namespace from the next cleanup on; Preview then shows "
        "what they delete. 0 days means never; a count of 0 keeps none regardless."
    ),
    inputs=(
        PageInput(
            "cache_unused_days",
            "Delete a cached copy nobody used for (days)",
            "number",
            required=True,
            help="A copy's last use is its newest pull or push. 0 keeps copies forever.",
        ),
        PageInput(
            "cache_keep_newest",
            "Always keep the newest copies of each image",
            "number",
            required=True,
            help=(
                "How many of each image's most recently used copies stay however old they "
                "are, so a site that loses its upstream registry still has one."
            ),
        ),
        PageInput(
            "run_tags_max_age_days",
            "Delete run tags older than (days)",
            "number",
            required=True,
            help=(
                "The run-… tag container.build gives every image it pushes. An image goes "
                "with its last tag; one with a tag people set stays. 0 keeps run tags forever."
            ),
        ),
        PageInput(
            "run_tags_keep_newest",
            "Always keep the newest run tags of each image",
            "number",
            required=True,
            help="How many of each image's most recently pushed run tags stay however old.",
        ),
    ),
    submit=PageAction("Save", "PUT", "/platform/images/retention", next_page="retention"),
)

_RETENTION_PREVIEW = ExtensionPage(
    id="retention-preview",
    title="Retention preview",
    kind="table",
    description=(
        "What the cleanup would delete if it ran now under the saved rules, in every "
        "namespace; nothing is deleted here. Images a run that has not finished names, and "
        "images pulled within the last day, are left out, as the cleanup leaves them. At most "
        "1,000 rows are listed."
    ),
    source="/platform/images/retention/preview",
    columns=(
        PageColumn("repository", "Repository", "code"),
        PageColumn("tags", "Tags", "code"),
        PageColumn("deletes", "Deletes", "badge"),
        PageColumn("rule", "Rule", "badge"),
        PageColumn("last_used_at", "Last used", "datetime"),
        PageColumn("frees_bytes", "Frees, at most", "bytes"),
    ),
    links=(PageLink("Retention", "retention"),),
    # Only platform admins open the preview, so the button needs no condition.
    actions=(replace(_RUN_NOW, when=()),),
)

PAGES = (
    _NAMESPACES,
    _REPOSITORIES,
    _REPOSITORY,
    _IMPORT,
    _IMPORT_GLOBAL,
    _TRANSFERS,
    _TRANSFERS_GLOBAL,
    _USAGE,
    _RETENTION,
    _RETENTION_EDIT,
    _RETENTION_PREVIEW,
)

MENU = (ExtensionMenuItem("Container Images", "images", group="artifacts", icon="container"),)
