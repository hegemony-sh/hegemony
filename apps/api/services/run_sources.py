# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run sources: files a run's steps take from a Git repository, pinned when the run starts.

A step names its sources in its configuration, under ``sources``::

    {"sources": [{"kind": "git", "repository": "network-automation",
                  "ref": "main", "path": "ansible"}]}

- ``repository`` is the name of a Git repository registered in the run's
  organization;
- ``ref`` is a branch, a tag or a full commit SHA, and defaults to the
  repository's own branch;
- ``path`` is a folder of the repository, and defaults to its root.

When a run starts, :func:`resolve_run_sources` fetches the one commit each
ref names, writes that commit's folder as a tar archive to the platform
object store, and returns one :class:`~apps.api.models.RunSource` row per
distinct repository, ref and folder. Every step names the same commit for
the same repository and ref, even steps that ask for different folders.
The worker lists them through ``GET /internal/runs/{run_id}/sources`` and
downloads one through ``GET /internal/runs/{run_id}/sources/{source_id}/archive``,
so a step and its retries read the same files even after the branch moves,
and neither the worker nor the step sees the repository's credentials.

The archive holds regular files and folders only: symbolic links and Git
submodules are left out, as flow Git sync leaves them out.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ..models import GitRepository, RunSource
from ..schemas import RunSourceInfo
from . import git_ops

logger = logging.getLogger(__name__)

SOURCES_KEY = "sources"
GIT_SOURCE_KIND = "git"

_FETCH_TIMEOUT_SECONDS = 120
_TEMPLATE_MARKERS = ("{{", "{%", "{#")


class RunSourceError(Exception):
    """A run source could not be resolved; ``status_code`` says why.

    400: the flow names a source wrongly (unknown repository, bad ref or
    folder); 413: the source is larger than ``HEGEMONY_RUN_SOURCE_MAX_BYTES``;
    502: the Git server could not be reached or refused us; 503: the object
    store is not configured or not reachable.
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


def iter_git_source_specs(definition: Any) -> list[GitSourceSpec]:
    """The distinct Git sources the steps of ``definition`` name, in the order they appear.

    Reads ``sources`` from each node's ``config`` and ``params`` (the worker
    gives a step both). Entries of other kinds are left to their own code.
    Raises :class:`RunSourceError` (400) for an entry it cannot read.
    """
    specs: list[GitSourceSpec] = []
    for node in _graph_nodes(definition):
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
                if entry.get("kind") != GIT_SOURCE_KIND:
                    continue
                spec = _parse_git_source(node_id, entry)
                if spec not in specs:
                    specs.append(spec)
    return specs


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
            503, "Object storage is not configured; a flow whose steps take Git sources needs it"
        )
    return settings.s3_bucket, settings


async def resolve_run_sources(
    db: AsyncSession,
    *,
    run_id: UUID,
    org_id: UUID,
    definition: Any,
    flow_org_id: UUID | None = None,
) -> list[RunSource]:
    """Pin the Git sources ``definition``'s steps name and store their archives.

    A repository is looked up by name in the run's organization ``org_id``
    and then, for a flow another organization owns (a shared organization's
    flow), in the flow's organization ``flow_org_id``.

    Returns unsaved rows for the caller to add with the run. When this raises,
    nothing it stored is left behind; when the caller fails after it returns,
    the caller removes the objects with :func:`delete_source_objects`.
    """
    specs = iter_git_source_specs(definition)
    if not specs:
        return []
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

    from .s3_client import STORE_UNREACHABLE_ERRORS, put_object_stream

    rows: list[RunSource] = []
    workroot = Path(tempfile.mkdtemp(prefix="hegemony-run-sources-"))
    try:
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
    return [(source.object_bucket, source.object_key) for source in sources]


async def delete_objects(objects: list[tuple[str, str]]) -> None:
    """Remove archives by (bucket, key), best effort."""
    if not objects:
        return
    from .s3_client import delete_object

    for bucket, key in objects:
        with suppress(Exception):
            await asyncio.to_thread(delete_object, bucket, key)


def describe_sources(sources: list[RunSource]) -> str:
    """One line for the run's event log, e.g. ``network-automation@main (3f2a9c1e4b7d)``."""
    parts = []
    for s in sources:
        where = f"{s.repository_name}@{s.resolved_ref}"
        if s.path:
            where += f":{s.path}"
        parts.append(f"{where} ({s.commit_sha[:12]})")
    return "Pinned run sources: " + ", ".join(parts)


async def list_run_source_infos(db: AsyncSession, run_id: UUID) -> list[RunSourceInfo]:
    """The Git sources a run pinned when it started, oldest first."""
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
        )
        for r in rows
    ]
