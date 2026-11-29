# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The exploded on-disk layout: one file per record, in a directory tree.

This is the layout that makes a Git-synced bundle reviewable - a changed schedule
shows up as a diff in that schedule's file rather than as a hunk in one enormous
document.
"""

from __future__ import annotations

import base64
import logging
import os
import stat
from collections.abc import Mapping
from pathlib import Path

import yaml
from pydantic import BaseModel

from .....schemas_config_exchange import FlowAttachmentBundle, FlowBundle
from ..._shared.yaml_safe import YAML_NO_WRAP, load_bounded

logger = logging.getLogger(__name__)

# Limits on what a pull reads from a checkout. flow.yaml holds the graph and
# metadata only; attachments are read one regular file at a time.
MAX_FLOW_YAML_BYTES = 4 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 50 * 1024 * 1024


class ExplodedManifest(BaseModel):
    """The manifest at a bundle root, naming the layout and its schema version."""

    schema_version: int = 2
    layout: str = "exploded"


def _manifest_path(root: Path) -> Path:
    return root.joinpath("hegemony.yaml")


def _validate_attachment_filename(filename: str) -> None:
    path = Path(filename)
    if (
        not filename
        or "\x00" in filename
        or "\\" in filename
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError(f"Invalid attachment filename: {filename!r}")


def _open_regular_binary_no_follow(path: Path, *, flow_name: str):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise FileNotFoundError(f"flow.yaml not found or rejected for flow '{flow_name}'") from exc

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FileNotFoundError(f"flow.yaml is not a regular file for flow '{flow_name}'")
        return os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise


def _ensure_no_symlink_component(path: Path, *, root: Path, label: str) -> None:
    root_resolved = root.resolve()
    try:
        relative_parts = path.relative_to(root_resolved).parts
    except ValueError as exc:
        raise ValueError(f"Path traversal detected in exploded file path: {label}") from exc

    current = root_resolved
    for part in relative_parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Refusing to use symlink in exploded file path: {label}")


def _ensure_real_directory_or_missing(path: Path, *, root: Path, label: str) -> bool:
    """Check ``path`` is a real directory below ``root``, reached through no symlink.

    Returns False when it does not exist yet. ``path`` is taken as is, not
    resolved, so a symlinked component is seen rather than followed.
    """
    _ensure_no_symlink_component(path, root=root, label=label)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Refusing to use non-directory in exploded file path: {label}")
    return True


def _iter_tree_no_follow(top: Path, *, root: Path):
    """Yield ``(path, lstat)`` for every non-directory entry below ``top``.

    Symlinked directories are listed as entries rather than descended into, and
    every directory walked is checked to lie inside ``root``.
    """
    root_resolved = root.resolve()
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        current = Path(dirpath)
        if not current.resolve().is_relative_to(root_resolved):
            raise ValueError(f"Path traversal detected in exploded file path: {current}")
        descend: list[str] = []
        for name in dirnames:
            entry = current / name
            entry_stat = entry.lstat()
            if stat.S_ISLNK(entry_stat.st_mode):
                yield entry, entry_stat
            else:
                descend.append(name)
        dirnames[:] = descend
        for name in filenames:
            entry = current / name
            yield entry, entry.lstat()


def _read_regular_bytes_no_follow(path: Path, *, max_bytes: int) -> bytes | None:
    """Read ``path`` without following a symlink; None when it is not a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            return None
        if file_stat.st_size > max_bytes:
            raise ValueError(f"Attachment is larger than {max_bytes} bytes: {path.name}")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Attachment is larger than {max_bytes} bytes: {path.name}")
        return data
    finally:
        os.close(fd)


def render_flow_exploded_files(
    *,
    flow_name: str,
    flow_description: str | None,
    flow_tags: dict | None = None,
    flow_pinned: bool | None = None,
    flow_manual_runs_enabled: bool | None = None,
    flow_definition: dict,
    attachments: dict[str, bytes],
    git_settings: dict | None,
    notification_subscriptions: list[dict] | None,
    flow_defaults: dict | None,
) -> dict[str, bytes]:
    """Render exploded flow files into an in-memory map (relative path -> bytes)."""

    flow_data: dict = {"name": flow_name}
    if flow_description is not None:
        flow_data["description"] = flow_description
    if flow_defaults:
        flow_data["flow_defaults"] = flow_defaults
    flow_data.update(flow_definition)
    # `tags`, `pinned` and `manual_runs_enabled` are envelope metadata, and the
    # envelope owns them in both directions. `FlowBundle.definition` is an open
    # dict, so an imported bundle can carry any of them as a top-level key;
    # dropping them after the merge is what makes the writer agree with the
    # reader, which pops the same keys back out. Writing them only when set is
    # not enough on its own: with no tags and an unpinned flow, a definition's
    # own key would survive the merge and be read back as the flow's own
    # metadata.
    #
    # Dropped rather than rejected: the reader already discards these keys, so
    # raising here would fail an export of a bundle that imports fine today,
    # and they are meaningless as graph content either way.
    for reserved in ("tags", "pinned", "manual_runs_enabled"):
        flow_data.pop(reserved, None)
    # Only written when set, so an untagged, unpinned flow's file stays exactly
    # as it was before flows had either and no repository sees churn.
    if flow_tags:
        flow_data["tags"] = dict(flow_tags)
    if flow_pinned:
        flow_data["pinned"] = True
    # Inverted, because manual runs are the default: only a flow that refuses
    # them writes the key, so every other flow's file is unchanged.
    if flow_manual_runs_enabled is False:
        flow_data["manual_runs_enabled"] = False
    if git_settings:
        flow_data["git"] = git_settings
    if notification_subscriptions:
        flow_data["notifications"] = notification_subscriptions

    rendered: dict[str, bytes] = {
        "flow.yaml": yaml.safe_dump(
            flow_data,
            default_flow_style=False,
            sort_keys=True,
            width=YAML_NO_WRAP,
        ).encode("utf-8")
    }

    for filename, data in attachments.items():
        _validate_attachment_filename(filename)
        rendered[f"attachments/{filename}"] = data

    return rendered


def _write_rendered_flow_files(
    *,
    root: Path,
    flow_dir: Path,
    files: Mapping[str, bytes],
) -> list[str]:
    written: list[str] = []

    # Everything is checked before anything is created or removed: a checkout
    # is repository content, so the flow directory or its attachments folder
    # may arrive as a symlink or a plain file.
    root_resolved = root.resolve()
    attachments_dir = flow_dir.joinpath("attachments")
    _ensure_real_directory_or_missing(flow_dir, root=root_resolved, label=str(flow_dir))
    _ensure_real_directory_or_missing(attachments_dir, root=root_resolved, label="attachments")
    flow_dir.mkdir(parents=True, exist_ok=True)
    attachments_dir.mkdir(parents=True, exist_ok=True)

    # Remove stale attachments: regular files, and symlinks themselves (never
    # what they point at).
    for existing, existing_stat in list(_iter_tree_no_follow(attachments_dir, root=flow_dir)):
        if not (stat.S_ISREG(existing_stat.st_mode) or stat.S_ISLNK(existing_stat.st_mode)):
            continue
        try:
            existing.unlink()
        except OSError:
            logger.warning("Failed to remove stale attachment file: %s", existing, exc_info=True)

    flow_root = flow_dir.resolve()
    attachments_root = attachments_dir.resolve()
    for rel_path, content in files.items():
        destination = flow_dir.joinpath(rel_path)
        _ensure_no_symlink_component(destination, root=flow_root, label=rel_path)
        destination_resolved = destination.resolve()
        if not destination_resolved.is_relative_to(flow_root):
            raise ValueError(f"Path traversal detected in exploded file path: {rel_path}")

        if rel_path.startswith("attachments/") and not destination_resolved.is_relative_to(
            attachments_root
        ):
            raise ValueError(
                f"Path traversal detected in attachment filename: {rel_path.removeprefix('attachments/')}"
            )

        destination.parent.mkdir(parents=True, exist_ok=True)
        with open(destination, "wb") as f:
            f.write(content)
        written.append(destination.relative_to(root_resolved).as_posix())

    return written


def write_flow_exploded(
    root: Path,
    *,
    flow_name: str,
    flow_description: str | None = None,
    flow_tags: dict | None = None,
    flow_pinned: bool | None = None,
    flow_manual_runs_enabled: bool | None = None,
    flow_definition: dict,
    attachments: dict[str, bytes],
    git_path: str | None = None,
    git_settings: dict | None = None,
    notification_subscriptions: list[dict] | None = None,
    flow_defaults: dict | None = None,
) -> list[str]:
    """Write a single flow into the exploded layout under ``root``.

    If *git_path* is provided, it is used as the repo-relative directory
    (e.g. ``"flows/my_flow"`` or ``"prefix/flows/my_flow"``).  Otherwise
    the flow is written under ``root/flows/<flow_name>``.

    Returns list of relative paths written (POSIX-style) suitable for git add.
    """
    root_resolved = root.resolve()
    if git_path is not None:
        # Use the full repo-relative path directly
        if not git_path or "\\" in git_path or ".." in git_path or "\x00" in git_path:
            raise ValueError(f"Invalid git_path for export: {git_path!r}")
        flow_dir = root_resolved.joinpath(git_path)
    else:
        # Default behaviour: write under root/flows/<flow_name>
        if not flow_name or "\\" in flow_name or ".." in flow_name or "\x00" in flow_name:
            raise ValueError(f"Invalid flow name for export: {flow_name!r}")
        flow_dir = root_resolved.joinpath("flows").joinpath(flow_name)

    # Verify the resolved path stays within root. `flow_dir` itself stays
    # unresolved so the writer sees, and refuses, any symlinked component.
    if not flow_dir.resolve().is_relative_to(root_resolved):
        raise ValueError(f"Invalid path for export: {git_path or flow_name!r}")

    for filename in attachments:
        _validate_attachment_filename(filename)

    rendered_files = render_flow_exploded_files(
        flow_name=flow_name,
        flow_description=flow_description,
        flow_tags=flow_tags,
        flow_pinned=flow_pinned,
        flow_manual_runs_enabled=flow_manual_runs_enabled,
        flow_definition=flow_definition,
        attachments=attachments,
        git_settings=git_settings,
        notification_subscriptions=notification_subscriptions,
        flow_defaults=flow_defaults,
    )
    written = _write_rendered_flow_files(root=root, flow_dir=flow_dir, files=rendered_files)

    # Ensure manifest exists
    manifest = _manifest_path(root)
    if not manifest.exists():
        manifest.write_text(
            yaml.safe_dump(
                ExplodedManifest().model_dump(),
                default_flow_style=False,
                width=YAML_NO_WRAP,
            )
        )
        written.append(str(manifest.relative_to(root)).replace("\\", "/"))

    return written


def read_flow_exploded(
    root: Path, *, flow_dir: str
) -> tuple[FlowBundle, list[FlowAttachmentBundle]]:
    """Read a flow from exploded layout and return FlowBundle + attachments list.

    flow_dir is the directory name under flows/, e.g. "my-flow".
    """
    if "/" in flow_dir or "\\" in flow_dir or ".." in flow_dir or "\x00" in flow_dir:
        raise ValueError(f"Invalid flow_dir: {flow_dir!r}")
    root_resolved = root.resolve()
    base = root_resolved.joinpath("flows").joinpath(flow_dir)
    flows_root = root_resolved.joinpath("flows").resolve()
    if not base.resolve().is_relative_to(flows_root):
        raise ValueError(f"Path traversal detected in flow_dir: {flow_dir!r}")
    return _read_flow_at_path(base, root=root_resolved, flow_name=flow_dir)


def read_flow_at_git_path(
    root: Path, *, git_path: str
) -> tuple[FlowBundle, list[FlowAttachmentBundle]]:
    """Read a flow from an arbitrary repo-relative path.

    git_path is a repo-relative directory containing flow.yaml,
    e.g. "flows/ios-upgrade" or "iac/flows/ios-upgrade".
    The flow name is derived from the last path component.
    """
    normalized_git_path = git_path.strip()
    if (
        not normalized_git_path
        or normalized_git_path == "."
        or normalized_git_path.startswith("/")
        or "\\" in normalized_git_path
        or "\x00" in normalized_git_path
        or ".." in normalized_git_path.split("/")
    ):
        raise ValueError(f"Invalid git_path: {git_path!r}")
    root_resolved = root.resolve()
    base = root_resolved.joinpath(normalized_git_path)
    if not base.resolve().is_relative_to(root_resolved):
        raise ValueError(f"Path traversal detected in git_path: {git_path!r}")
    flow_name = Path(normalized_git_path).name
    return _read_flow_at_path(base, root=root_resolved, flow_name=flow_name)


def _read_flow_at_path(
    base: Path, *, root: Path, flow_name: str
) -> tuple[FlowBundle, list[FlowAttachmentBundle]]:
    # `base` is unresolved below the checkout root: a symlinked component
    # anywhere on the way down is refused rather than followed.
    _ensure_no_symlink_component(base, root=root, label=flow_name)
    flow_yaml = base.joinpath("flow.yaml")
    # Bytes, not text: the cap is on what is read from disk, which newline
    # translation and multi-byte characters would otherwise let exceed it.
    with _open_regular_binary_no_follow(flow_yaml, flow_name=flow_name) as f:
        content = f.read(MAX_FLOW_YAML_BYTES + 1)
    raw = load_bounded(content, max_bytes=MAX_FLOW_YAML_BYTES) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"flow.yaml for flow '{flow_name}' must contain a mapping")

    # Extract metadata envelope written by write_flow_exploded
    name = raw.pop("name", flow_name)
    description = raw.pop("description", None)
    # Popped with the rest of the envelope: anything left in `raw` becomes the
    # definition, so a tags map left behind would be imported as flow graph.
    tags = raw.pop("tags", None)
    if tags is not None and not isinstance(tags, dict):
        raise ValueError(f"flow.yaml for flow '{flow_name}' has invalid 'tags' metadata")
    pinned = raw.pop("pinned", None)
    if pinned is not None and not isinstance(pinned, bool):
        raise ValueError(f"flow.yaml for flow '{flow_name}' has invalid 'pinned' metadata")
    manual_runs_enabled = raw.pop("manual_runs_enabled", None)
    if manual_runs_enabled is not None and not isinstance(manual_runs_enabled, bool):
        raise ValueError(
            f"flow.yaml for flow '{flow_name}' has invalid 'manual_runs_enabled' metadata"
        )
    git_data = raw.pop("git", None)
    if git_data is not None and not isinstance(git_data, dict):
        raise ValueError(f"flow.yaml for flow '{flow_name}' has invalid 'git' metadata")
    notifications_raw = raw.pop("notifications", None)

    # Remaining keys (nodes, edges, …) are the definition
    definition = raw

    flow_bundle = FlowBundle(
        name=name,
        description=description,
        tags=tags,
        pinned=pinned,
        manual_runs_enabled=manual_runs_enabled,
        definition=definition,
        git_repository=git_data.get("repository") if git_data else None,
        git_path=git_data.get("path") if git_data else None,
        git_branch=git_data.get("branch") if git_data else None,
        sync_mode=git_data.get("sync_mode") if git_data else None,
        auto_commit=git_data.get("auto_commit") if git_data else None,
        notifications=notifications_raw,
    )

    attachments_list: list[FlowAttachmentBundle] = []
    attachments_root = base.joinpath("attachments")
    if _ensure_real_directory_or_missing(attachments_root, root=root, label="attachments"):
        total = 0
        for p, entry_stat in _iter_tree_no_follow(attachments_root, root=attachments_root):
            if stat.S_ISLNK(entry_stat.st_mode):
                logger.warning("Skipping symlink in attachments: %s", p)
                continue
            if not stat.S_ISREG(entry_stat.st_mode):
                continue
            data = _read_regular_bytes_no_follow(p, max_bytes=MAX_ATTACHMENT_BYTES)
            if data is None:
                logger.warning("Skipping non-regular file in attachments: %s", p)
                continue
            total += len(data)
            if total > MAX_TOTAL_ATTACHMENT_BYTES:
                raise ValueError(
                    f"Attachments of flow '{flow_name}' are larger than "
                    f"{MAX_TOTAL_ATTACHMENT_BYTES} bytes in total"
                )
            rel = p.relative_to(attachments_root).as_posix()
            try:
                # Newlines are translated as text-mode reading does.
                content = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeDecodeError:
                content = "base64:" + base64.b64encode(data).decode("ascii")
            attachments_list.append(
                FlowAttachmentBundle(flow=flow_name, filename=rel, content=content)
            )

    return flow_bundle, attachments_list
