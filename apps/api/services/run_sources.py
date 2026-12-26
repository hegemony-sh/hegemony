# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run sources: files a run's steps take from a repository, pinned when the run starts.

A step names its sources in its configuration, under ``sources`` (a step type
whose own schema gives that name to something else keeps it, see
:func:`_takes_run_sources`)::

    {"sources": [{"kind": "git", "repository": "network-automation",
                  "ref": "main", "path": "ansible"},
                 {"kind": "file", "repository": "images",
                  "path": "ios-xe/c9300.bin", "delivery": "link"}]}

A Git source (``kind`` "git"):

- ``repository`` is the name of a Git repository registered in the run's
  organization;
- ``ref`` is a branch, a tag or a full commit SHA, and defaults to the
  repository's own branch;
- ``path`` is a folder of the repository, and defaults to its root.

A file-repository source (``kind`` "file"):

- ``repository`` is the name of a file repository the run's organization may
  read (its own, else the shared organization's);
- ``path`` is one file (``folder/name``) or a folder, with its subfolders,
  and defaults to the repository's root;
- ``delivery`` is ``copy`` (the default: the step's container gets the files)
  or ``link`` (it gets one short-lived download link per file, and fetches
  what it needs itself).

When a run starts, :func:`resolve_run_sources` pins every source: a Git ref to
one commit, whose folder it writes as a tar archive to the platform object
store; a file-repository source to its files, each by id and SHA-256, and,
when a step copies them, a tar archive of them read from the repository's own
store. It returns one :class:`~apps.api.models.RunSource` row per distinct
kind, repository, ref and folder. Every step names the same commit for the
same repository and ref, even steps that ask for different folders. The
worker lists them through ``GET /internal/runs/{run_id}/sources`` and
downloads an archive through
``GET /internal/runs/{run_id}/sources/{source_id}/archive``, so a step and its
retries read the same files even after the branch moves or a file is uploaded
again, and neither the worker nor the step sees a repository's credentials. A
step that takes files by link asks for each link by the pinned file's id, and
the worker checks the link's SHA-256 against the pinned one.

A Git archive holds regular files and folders only: symbolic links and Git
submodules are left out, as flow Git sync leaves them out.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import tarfile
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings
from packages.core.step_handlers.registry import get_handler_type

from ..models import FileRepository, FileRepositoryFolder, GitRepository, RunSource, StoredFile
from ..schemas import RunSourceFile, RunSourceInfo
from . import git_ops

logger = logging.getLogger(__name__)

SOURCES_KEY = "sources"
#: The ``x_widget`` a step type's config schema gives its ``sources`` setting
#: when that holds run sources; the flow editor picks its field by it too.
SOURCES_WIDGET = "git-sources"
GIT_SOURCE_KIND = "git"
FILE_SOURCE_KIND = "file"

#: How a step takes a file-repository source: its container gets the files
#: (``copy``), or one download link per file (``link``).
DELIVERY_COPY = "copy"
DELIVERY_LINK = "link"
_DELIVERIES = (DELIVERY_COPY, DELIVERY_LINK)

_FETCH_TIMEOUT_SECONDS = 120
_TEMPLATE_MARKERS = ("{{", "{%", "{#")


class RunSourceError(Exception):
    """A run source could not be resolved; ``status_code`` says why.

    400: the flow names a source wrongly (unknown repository, bad ref, folder
    or file); 413: the source is larger than ``HEGEMONY_RUN_SOURCE_MAX_BYTES``
    or holds more files than ``HEGEMONY_RUN_SOURCE_MAX_FILES`` (or
    ``HEGEMONY_RUN_SOURCE_MAX_LINKS`` by link); 502: the Git server or a file
    repository's store could not be read; 503: the object store is not
    configured or not reachable.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class GitSourceSpec:
    """One Git source as a step names it: repository name, ref ("" = default) and folder."""

    repository: str
    ref: str
    path: str


@dataclass(frozen=True)
class FileSourceSpec:
    """One file-repository source: repository name, file or folder, and how steps take it.

    ``copy`` when a step copies its files (the run stores an archive), ``link``
    when a step takes them by download link; both when steps differ.
    """

    repository: str
    path: str
    copy: bool
    link: bool


def _graph_nodes(definition: Any) -> list[dict[str, Any]]:
    graph = definition.get("graph") if isinstance(definition, dict) else None
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    return [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []


# The run_sources columns these values are stored in.
_MAX_NAME_LENGTH = 255
_MAX_PATH_LENGTH = 1024


def _normalize_path(node_id: str, raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise RunSourceError(400, f"Step '{node_id}': a source's path must be text")
    if "\\" in raw or "\x00" in raw:
        raise RunSourceError(400, f"Step '{node_id}': invalid source path {raw!r}")
    parts = [p for p in PurePosixPath(raw.strip("/")).parts if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise RunSourceError(400, f"Step '{node_id}': a source path may not contain '..'")
    path = "/".join(parts)
    if len(path) > _MAX_PATH_LENGTH:
        raise RunSourceError(
            400, f"Step '{node_id}': a source path may be at most {_MAX_PATH_LENGTH} characters"
        )
    return path


def _parse_git_source(node_id: str, entry: dict[str, Any]) -> GitSourceSpec:
    repository = entry.get("repository")
    ref = entry.get("ref") or ""
    if not isinstance(repository, str) or not repository.strip():
        raise RunSourceError(400, f"Step '{node_id}': a Git source needs a repository name")
    if not isinstance(ref, str):
        raise RunSourceError(400, f"Step '{node_id}': a source's ref must be text")
    for value in (repository, ref, entry.get("path") or ""):
        if isinstance(value, str) and any(m in value for m in _TEMPLATE_MARKERS):
            raise RunSourceError(
                400,
                f"Step '{node_id}': a source's repository, ref and path cannot use templates",
            )
    ref = ref.strip()
    if len(repository.strip()) > _MAX_NAME_LENGTH or len(ref) > _MAX_NAME_LENGTH:
        raise RunSourceError(
            400, f"Step '{node_id}': a source's repository and ref may be at most 255 characters"
        )
    if ref and not git_ops.is_fetchable_ref(ref):
        raise RunSourceError(400, f"Step '{node_id}': invalid ref {ref!r}")
    return GitSourceSpec(
        repository=repository.strip(),
        ref=ref,
        path=_normalize_path(node_id, entry.get("path")),
    )


def _takes_run_sources(handler: Any) -> bool:
    """Whether the ``sources`` setting of a ``handler`` step names run sources.

    A plugin's step type may use that name for a setting of its own, as it could
    before run sources existed, so only a schema that marks the setting with
    :data:`SOURCES_WIDGET` makes it one. A step type this API does not know is
    taken to: it cannot say otherwise, and no flow with one can be saved.
    """
    info = get_handler_type(handler) if isinstance(handler, str) else None
    if info is None:
        return True
    properties = info.config_schema.get("properties")
    setting = properties.get(SOURCES_KEY) if isinstance(properties, Mapping) else None
    return isinstance(setting, Mapping) and setting.get("x_widget") == SOURCES_WIDGET


def _source_entries(definition: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every ``sources`` entry of ``definition``'s steps, with its step's id.

    Reads ``sources`` from each node's ``config`` and ``params`` (the worker
    gives a step both), unless its step type keeps that name for itself.
    Raises :class:`RunSourceError` (400) for a setting that is not a list of
    objects.
    """
    for node in _graph_nodes(definition):
        if not _takes_run_sources(node.get("handler")):
            continue
        node_id = str(node.get("id") or "?")
        for container in (node.get("config"), node.get("params")):
            entries = container.get(SOURCES_KEY) if isinstance(container, dict) else None
            if entries is None:
                continue
            if not isinstance(entries, list):
                raise RunSourceError(400, f"Step '{node_id}': 'sources' must be a list")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise RunSourceError(400, f"Step '{node_id}': each source must be an object")
                yield node_id, entry


def iter_git_source_specs(definition: Any) -> list[GitSourceSpec]:
    """The distinct Git sources the steps of ``definition`` name, in the order they appear.

    Entries of other kinds are left to their own code. Raises
    :class:`RunSourceError` (400) for an entry it cannot read.
    """
    specs: list[GitSourceSpec] = []
    for node_id, entry in _source_entries(definition):
        if entry.get("kind") != GIT_SOURCE_KIND:
            continue
        spec = _parse_git_source(node_id, entry)
        if spec not in specs:
            specs.append(spec)
    return specs


def _parse_file_source(node_id: str, entry: dict[str, Any]) -> tuple[str, str, str]:
    """``(repository, path, delivery)`` of a file-repository entry."""
    repository = entry.get("repository")
    if not isinstance(repository, str) or not repository.strip():
        raise RunSourceError(400, f"Step '{node_id}': a file source needs a repository name")
    delivery = entry.get("delivery") or DELIVERY_COPY
    if delivery not in _DELIVERIES:
        raise RunSourceError(
            400,
            f"Step '{node_id}': a file source's delivery must be one of "
            + ", ".join(repr(d) for d in _DELIVERIES),
        )
    for value in (repository, entry.get("path") or ""):
        if isinstance(value, str) and any(m in value for m in _TEMPLATE_MARKERS):
            raise RunSourceError(
                400, f"Step '{node_id}': a source's repository and path cannot use templates"
            )
    if len(repository.strip()) > _MAX_NAME_LENGTH:
        raise RunSourceError(
            400, f"Step '{node_id}': a source's repository may be at most 255 characters"
        )
    return repository.strip(), _normalize_path(node_id, entry.get("path")), delivery


def iter_file_source_specs(definition: Any) -> list[FileSourceSpec]:
    """The distinct file-repository sources the steps of ``definition`` name, in order.

    Steps that name the same repository and path share one source; it is
    copied when any of them copies it and linked when any of them links it.
    Raises :class:`RunSourceError` (400) for an entry it cannot read.
    """
    found: dict[tuple[str, str], tuple[bool, bool]] = {}
    for node_id, entry in _source_entries(definition):
        if entry.get("kind") != FILE_SOURCE_KIND:
            continue
        repository, path, delivery = _parse_file_source(node_id, entry)
        copy, link = found.get((repository, path), (False, False))
        found[(repository, path)] = (
            copy or delivery == DELIVERY_COPY,
            link or delivery == DELIVERY_LINK,
        )
    return [
        FileSourceSpec(repository=repository, path=path, copy=copy, link=link)
        for (repository, path), (copy, link) in found.items()
    ]


def _object_key(run_id: UUID, source_id: UUID) -> str:
    return f"{get_settings().s3_prefix}/run-sources/{run_id}/{source_id}.tar"


def _regular_members(archive: tarfile.TarFile) -> Iterator[tarfile.TarInfo]:
    for member in archive:
        if member.isfile() or member.isdir():
            yield member


def _filter_archive(raw: Path, out: Path, max_bytes: int) -> tuple[int, int, str]:
    """Copy regular files and folders of ``raw`` into ``out``; return size, file count, sha256.

    Symbolic links, hard links and other special entries are left out.
    Raises :class:`RunSourceError` (413) once the files exceed ``max_bytes``.
    """
    total = 0
    files = 0
    with tarfile.open(raw, "r|") as src, tarfile.open(out, "w|", format=tarfile.PAX_FORMAT) as dst:
        for member in _regular_members(src):
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts:
                continue
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            if member.isdir():
                dst.addfile(member)
                continue
            total += member.size
            if total > max_bytes:
                raise RunSourceError(
                    413,
                    f"The source is larger than HEGEMONY_RUN_SOURCE_MAX_BYTES ({max_bytes} bytes)",
                )
            dst.addfile(member, src.extractfile(member))
            files += 1
    digest = hashlib.sha256()
    with out.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return out.stat().st_size, files, digest.hexdigest()


def _git_error(repository: str, ref: str, exc: git_ops.GitOperationError) -> RunSourceError:
    text = str(exc).strip().splitlines()[-1] if str(exc).strip() else type(exc).__name__
    lower = str(exc).lower()
    if isinstance(exc, git_ops.GitPathNotFoundError):
        return RunSourceError(400, f"Git source '{repository}': {text}")
    if "couldn't find remote ref" in lower or "not our ref" in lower or "invalid ref" in lower:
        return RunSourceError(400, f"Git source '{repository}': ref {ref!r} not found")
    return RunSourceError(502, f"Git source '{repository}': {text}")


async def _load_repositories(
    db: AsyncSession, org_ids: list[UUID], names: set[str]
) -> dict[str, GitRepository]:
    """Repositories by name, from the first of ``org_ids`` that has one of that name."""
    found: dict[str, GitRepository] = {}
    for org_id in org_ids:
        wanted = names - found.keys()
        if not wanted:
            break
        rows = (
            await db.execute(
                select(GitRepository).where(
                    GitRepository.org_id == org_id,
                    GitRepository.name.in_(wanted),
                    GitRepository.deleted_at.is_(None),
                )
            )
        ).scalars()
        for repo in rows:
            found[repo.name] = repo
    return found


def _require_object_store() -> tuple[str, Any]:
    settings = get_settings()
    if not settings.s3_access_key_id or not settings.s3_secret_access_key:
        raise RunSourceError(
            503,
            "Object storage is not configured; a flow whose steps take Git sources, "
            "or copy file-repository sources, needs it",
        )
    return settings.s3_bucket, settings


@dataclass(frozen=True)
class _PinnedFile:
    """A file of a file-repository source: the stored row and its path in the source."""

    stored: StoredFile
    path: str


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _relative_path(folder: str, stored: StoredFile) -> str:
    """``stored``'s path below the source's ``folder`` (its name for a file in it)."""
    file_folder = stored.folder_path or ""
    below = file_folder[len(folder) :].strip("/") if folder else file_folder
    return f"{below}/{stored.filename}" if below else stored.filename


async def _pin_file_source(
    db: AsyncSession, org_id: UUID, spec: FileSourceSpec, settings: Any
) -> tuple[FileRepository, list[_PinnedFile]]:
    """The repository ``spec`` names and the live files it holds, in path order.

    ``spec.path`` names one file when a file has that folder and name, else a
    folder with its subfolders ("" for the whole repository). Raises
    :class:`RunSourceError`: 400 for an unknown repository, a path that is
    neither a file nor a folder, or two files that would land on one path;
    413 past the file-count or size limits.
    """
    from .file_refs import readable_repository

    where = f"File source '{spec.repository}'" + (f" at {spec.path}" if spec.path else "")
    repository = await readable_repository(db, org_id, spec.repository)
    if repository is None:
        raise RunSourceError(
            400,
            f"File source names a file repository this organization cannot read: "
            f"{spec.repository!r}",
        )
    live = (
        StoredFile.file_repository_id == repository.id,
        StoredFile.org_id == repository.org_id,
        StoredFile.deleted_at.is_(None),
    )
    folder = spec.path
    single: list[StoredFile] = []
    if spec.path:
        parent, _, name = spec.path.rpartition("/")
        single = list(
            (
                await db.execute(
                    select(StoredFile).where(
                        *live, StoredFile.folder_path == parent, StoredFile.filename == name
                    )
                )
            ).scalars()
        )
        if len(single) > 1:
            raise RunSourceError(400, f"{where}: more than one file has that name")
    if single:
        folder = single[0].folder_path or ""
        stored_files = single
    else:
        query = select(StoredFile).where(*live)
        if folder:
            query = query.where(
                or_(
                    StoredFile.folder_path == folder,
                    StoredFile.folder_path.like(f"{_escape_like(folder)}/%", escape="\\"),
                )
            )
        # One past the limit is enough to refuse it: a huge folder is not loaded whole.
        query = query.order_by(StoredFile.folder_path, StoredFile.filename).limit(
            settings.run_source_max_files + 1
        )
        stored_files = list((await db.execute(query)).scalars())
        if not stored_files and folder:
            known_folder = await db.scalar(
                select(FileRepositoryFolder.id).where(
                    FileRepositoryFolder.file_repository_id == repository.id,
                    FileRepositoryFolder.path == folder,
                )
            )
            if known_folder is None:
                raise RunSourceError(400, f"{where}: no such file or folder")

    if len(stored_files) > settings.run_source_max_files:
        raise RunSourceError(
            413,
            f"{where} holds more than {settings.run_source_max_files} files, the limit "
            "(HEGEMONY_RUN_SOURCE_MAX_FILES)",
        )
    if spec.link and len(stored_files) > settings.run_source_max_links:
        raise RunSourceError(
            413,
            f"{where} holds {len(stored_files)} files, too many to take by link; the limit "
            f"is {settings.run_source_max_links} (HEGEMONY_RUN_SOURCE_MAX_LINKS). Copy it "
            "instead, or name a smaller folder",
        )
    total = sum(f.size_bytes for f in stored_files)
    if spec.copy and total > settings.run_source_max_bytes:
        raise RunSourceError(
            413,
            f"{where} holds {total} bytes; the limit is {settings.run_source_max_bytes} "
            "(HEGEMONY_RUN_SOURCE_MAX_BYTES). Take large files by link instead",
        )

    pinned: list[_PinnedFile] = []
    seen: set[str] = set()
    for stored in stored_files:
        path = _relative_path(folder, stored)
        if ".." in PurePosixPath(path).parts or path in seen:
            raise RunSourceError(400, f"{where}: more than one file would be placed at {path!r}")
        seen.add(path)
        pinned.append(_PinnedFile(stored=stored, path=path))
    for path in seen:
        parts = PurePosixPath(path).parts
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent in seen:
                raise RunSourceError(
                    400,
                    f"{where}: {parent!r} is both a file and the folder of {path!r}; "
                    "a copy or a container cannot hold both",
                )
    return repository, pinned


def _write_file_archive(
    conn: Any, bucket: str, files: list[_PinnedFile], out: Path
) -> tuple[int, str]:
    """Write ``files`` as a tar to ``out``, each checked against its SHA-256; size and sha256.

    Raises :class:`RunSourceError` (502) for a file the store cannot serve or
    whose bytes do not match the SHA-256 the repository recorded.
    """
    from .s3_client import stream_object

    folders: set[str] = set()
    with tarfile.open(out, "w", format=tarfile.PAX_FORMAT) as archive:
        for pinned in files:
            parts = PurePosixPath(pinned.path).parts
            for depth in range(1, len(parts)):
                folder = "/".join(parts[:depth])
                if folder not in folders:
                    folders.add(folder)
                    info = tarfile.TarInfo(folder)
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    archive.addfile(info)
            body = out.with_suffix(".part")
            digest = hashlib.sha256()
            size = 0
            try:
                with body.open("wb") as fh:
                    for chunk in stream_object(bucket, pinned.stored.object_key, conn=conn):
                        size += len(chunk)
                        if size > pinned.stored.size_bytes:
                            # Stop at the recorded size: a replaced, larger object must not
                            # fill the API's disk before the checksum catches it.
                            raise RunSourceError(
                                502,
                                f"File {pinned.path!r} in the store is larger than its "
                                "recorded size",
                            )
                        digest.update(chunk)
                        fh.write(chunk)
            except ValueError as exc:
                raise RunSourceError(
                    502, f"File {pinned.path!r} could not be read from its repository's store"
                ) from exc
            if digest.hexdigest() != pinned.stored.sha256:
                body.unlink(missing_ok=True)
                raise RunSourceError(
                    502, f"File {pinned.path!r} in the store does not match its recorded SHA-256"
                )
            info = tarfile.TarInfo(pinned.path)
            info.size = size
            info.mode = 0o644
            with body.open("rb") as fh:
                archive.addfile(info, fh)
            body.unlink(missing_ok=True)
    digest = hashlib.sha256()
    with out.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return out.stat().st_size, digest.hexdigest()


async def _prepare_file_source(
    db: AsyncSession,
    *,
    run_id: UUID,
    spec: FileSourceSpec,
    repository: FileRepository,
    files: list[_PinnedFile],
    bucket: str,
    workroot: Path,
) -> tuple[RunSource, Path | None]:
    """The row for a pinned file-repository source, and its archive when a step copies it."""
    source_id = uuid4()
    manifest = [
        {
            "id": str(f.stored.id),
            "path": f.path,
            "size_bytes": f.stored.size_bytes,
            "sha256": f.stored.sha256,
        }
        for f in files
    ]
    archive: Path | None = None
    object_key = ""
    size = sum(f.stored.size_bytes for f in files)
    digest = ""
    if spec.copy:
        from .storage.connections import StorageConnectionError, resolve_repository_connection

        try:
            conn = await resolve_repository_connection(db, repository)
        except StorageConnectionError as exc:
            raise RunSourceError(502, f"File source '{spec.repository}': {exc}") from exc
        archive = workroot / f"{source_id}.tar"
        size, digest = await asyncio.to_thread(
            _write_file_archive, conn, repository.bucket, files, archive
        )
        object_key = _object_key(run_id, source_id)
    row = RunSource(
        id=source_id,
        run_id=run_id,
        kind=FILE_SOURCE_KIND,
        file_repository_id=repository.id,
        repository_name=spec.repository,
        ref="",
        path=spec.path,
        resolved_ref="",
        commit_sha="",
        files=manifest,
        object_bucket=bucket if archive is not None else "",
        object_key=object_key,
        size_bytes=size,
        sha256=digest,
        file_count=len(files),
    )
    return row, archive


async def resolve_run_sources(
    db: AsyncSession,
    *,
    run_id: UUID,
    org_id: UUID,
    definition: Any,
    flow_org_id: UUID | None = None,
) -> list[RunSource]:
    """Pin the sources ``definition``'s steps name and store their archives.

    A repository is looked up by name in the run's organization ``org_id``
    and then, for a flow another organization owns (a shared organization's
    flow), in the flow's organization ``flow_org_id``. A file repository is
    looked up in the run's organization and then the shared organization, as
    file references are.

    Returns unsaved rows for the caller to add with the run. When this raises,
    nothing it stored is left behind; when the caller fails after it returns,
    the caller removes the objects with :func:`delete_source_objects`.
    """
    specs = iter_git_source_specs(definition)
    file_specs = iter_file_source_specs(definition)
    if not specs and not file_specs:
        return []
    settings = get_settings()
    bucket = ""
    if specs or any(f.copy for f in file_specs):
        bucket, settings = _require_object_store()
    org_ids = [org_id] + ([flow_org_id] if flow_org_id and flow_org_id != org_id else [])
    repositories = await _load_repositories(db, org_ids, {s.repository for s in specs})
    missing = sorted({s.repository for s in specs} - repositories.keys())
    if missing:
        raise RunSourceError(
            400,
            "Git source names a repository this organization does not have: "
            + ", ".join(repr(m) for m in missing),
        )
    # Every file source is looked up before anything is fetched or stored, so
    # a misnamed one fails the run start cheaply.
    pinned_files = [await _pin_file_source(db, org_id, spec, settings) for spec in file_specs]

    from .s3_client import STORE_UNREACHABLE_ERRORS, put_object_stream

    rows: list[RunSource] = []
    workroot = Path(tempfile.mkdtemp(prefix="hegemony-run-sources-"))
    try:
        for spec, (repository, files) in zip(file_specs, pinned_files, strict=True):
            row, archive = await _prepare_file_source(
                db,
                run_id=run_id,
                spec=spec,
                repository=repository,
                files=files,
                bucket=bucket,
                workroot=workroot,
            )
            # Listed before the upload starts, as for a Git source below.
            rows.append(row)
            if archive is not None:
                await _upload(
                    put_object_stream, STORE_UNREACHABLE_ERRORS, bucket, row.object_key, archive
                )
            logger.info(
                "run_source_pinned",
                extra={
                    "run_id": str(run_id),
                    "source_id": str(row.id),
                    "kind": FILE_SOURCE_KIND,
                    "repository": spec.repository,
                    "path": spec.path,
                    "file_count": row.file_count,
                    "size_bytes": row.size_bytes,
                    "archived": archive is not None,
                },
            )
        commits: dict[tuple[str, str], tuple[str, Path]] = {}
        for spec in specs:
            repo = repositories[spec.repository]
            resolved_ref = spec.ref or repo.branch
            key = (spec.repository, resolved_ref)
            if key not in commits:
                checkout = workroot / f"repo-{len(commits)}"
                try:
                    auth_env, cleanup = await git_ops.resolve_auth_env(repo, db=db)
                except git_ops.GitOperationError as exc:
                    # The backend's message can name secret paths: keep it in the log.
                    logger.warning(
                        "run_source_credentials_unresolved",
                        extra={"run_id": str(run_id), "repository": spec.repository},
                        exc_info=True,
                    )
                    raise RunSourceError(
                        502,
                        f"Git source '{spec.repository}': the repository's credentials "
                        "could not be resolved",
                    ) from exc
                try:
                    sha = await git_ops.fetch_ref(
                        repo.url,
                        resolved_ref,
                        checkout,
                        auth_env=auth_env,
                        allow_insecure=repo.allow_insecure_url,
                        timeout=_FETCH_TIMEOUT_SECONDS,
                    )
                except git_ops.GitOperationError as exc:
                    raise _git_error(spec.repository, resolved_ref, exc) from exc
                finally:
                    cleanup()
                commits[key] = (sha, checkout)
            sha, checkout = commits[key]

            source_id = uuid4()
            raw = workroot / f"{source_id}.raw.tar"
            out = workroot / f"{source_id}.tar"
            try:
                # Refuse before writing anything: an archive is about as large
                # as the files in it, and the API's temporary disk is shared.
                tree_bytes = await git_ops.tree_size(checkout, sha, spec.path)
                if tree_bytes > settings.run_source_max_bytes:
                    raise RunSourceError(
                        413,
                        f"Git source '{spec.repository}' at {spec.path or '/'} holds "
                        f"{tree_bytes} bytes; the limit is {settings.run_source_max_bytes}",
                    )
                await git_ops.archive_tree(checkout, sha, spec.path, raw)
            except git_ops.GitOperationError as exc:
                raise _git_error(spec.repository, resolved_ref, exc) from exc
            size, files, digest = await asyncio.to_thread(
                _filter_archive, raw, out, settings.run_source_max_bytes
            )
            raw.unlink(missing_ok=True)

            object_key = _object_key(run_id, source_id)
            row = RunSource(
                id=source_id,
                run_id=run_id,
                kind=GIT_SOURCE_KIND,
                git_repository_id=repo.id,
                repository_name=spec.repository,
                ref=spec.ref,
                path=spec.path,
                resolved_ref=resolved_ref,
                commit_sha=sha,
                object_bucket=bucket,
                object_key=object_key,
                size_bytes=size,
                sha256=digest,
                file_count=files,
            )
            # Listed before the upload starts, so a failure or cancellation
            # during it still removes whatever reached the store.
            rows.append(row)
            await _upload(put_object_stream, STORE_UNREACHABLE_ERRORS, bucket, object_key, out)
            logger.info(
                "run_source_pinned",
                extra={
                    "run_id": str(run_id),
                    "source_id": str(source_id),
                    "repository": spec.repository,
                    "ref": resolved_ref,
                    "path": spec.path,
                    "commit_sha": sha,
                    "size_bytes": size,
                },
            )
    except BaseException:
        await delete_source_objects(rows)
        raise
    finally:
        await asyncio.to_thread(shutil.rmtree, workroot, True)
    return rows


async def _upload(
    put: Any, unreachable: tuple[type[Exception], ...], bucket: str, key: str, path: Path
) -> None:
    """Upload ``path``; on cancellation, wait for the upload thread to finish first.

    A thread cannot be stopped, so a cancelled upload may still complete after
    the caller gave up. Waiting for it means the cleanup that follows deletes
    the object after it exists, not before.
    """

    def _put() -> None:
        with path.open("rb") as body:
            put(bucket, key, body, "application/x-tar")

    task = asyncio.ensure_future(asyncio.to_thread(_put))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(BaseException):
            await task
        raise
    except (*unreachable, ValueError) as exc:
        raise RunSourceError(503, "Object storage is not reachable") from exc


async def delete_source_objects(sources: list[RunSource]) -> None:
    """Remove the archives of ``sources`` from the object store, best effort."""
    await delete_objects(source_objects(sources))


def source_objects(sources: list[RunSource]) -> list[tuple[str, str]]:
    """The (bucket, key) of each source's archive, read while the rows are loaded."""
    return [(s.object_bucket, s.object_key) for s in sources if s.object_key]


async def delete_objects(objects: list[tuple[str, str]]) -> None:
    """Remove archives by (bucket, key), best effort."""
    if not objects:
        return
    from .s3_client import delete_object

    for bucket, key in objects:
        with suppress(Exception):
            await asyncio.to_thread(delete_object, bucket, key)


def describe_sources(sources: list[RunSource]) -> str:
    """One line for the run's event log.

    For example ``network-automation@main (3f2a9c1e4b7d), file images:ios-xe (3 files)``.
    """
    parts = []
    for s in sources:
        if s.kind == FILE_SOURCE_KIND:
            where = f"file {s.repository_name}" + (f":{s.path}" if s.path else "")
            noun = "file" if s.file_count == 1 else "files"
            parts.append(f"{where} ({s.file_count} {noun})")
            continue
        where = f"{s.repository_name}@{s.resolved_ref}"
        if s.path:
            where += f":{s.path}"
        parts.append(f"{where} ({s.commit_sha[:12]})")
    return "Pinned run sources: " + ", ".join(parts)


async def list_run_source_infos(
    db: AsyncSession, run_id: UUID, *, include_files: bool = True
) -> list[RunSourceInfo]:
    """The sources a run pinned when it started, oldest first.

    ``include_files`` lists a file-repository source's pinned files (for the
    worker); the run page leaves them out.
    """
    rows = (
        await db.execute(
            select(RunSource).where(RunSource.run_id == run_id).order_by(RunSource.created_at)
        )
    ).scalars()
    return [
        RunSourceInfo(
            id=r.id,
            kind=r.kind,
            repository=r.repository_name,
            ref=r.ref,
            path=r.path,
            resolved_ref=r.resolved_ref,
            commit_sha=r.commit_sha,
            size_bytes=r.size_bytes,
            sha256=r.sha256,
            file_count=r.file_count,
            archived=bool(r.object_key),
            files=[RunSourceFile.model_validate(f) for f in r.files or []] if include_files else [],
        )
        for r in rows
    ]
