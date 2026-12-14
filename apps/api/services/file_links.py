# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Download links a running step hands to a target for one file-repository file.

A step that stages a file on a device or a server (a software image, say) asks
for a link the target can fetch by itself: ``<base>/dl/<token>/<filename>``.
The API streams the object behind it, so the target needs to reach the API
only, never the object store, and the address carries no query string and
answers with no redirect (a network device's HTTP client often handles
neither).

The rules, all enforced here:

- Only a step whose step run is running may ask, and only while its run has
  not ended.
- The file must be one its run's organization may read: its own, or one the
  shared organization publishes. Any other file is "not found", so a step
  cannot learn which ids exist elsewhere.
- The token in the link is a run token (:mod:`apps.api.services.run_tokens`)
  with the scope ``file:<file id>``: it opens that one file, expires on its
  own after ``ttl_seconds`` (capped at :data:`MAX_TTL_SECONDS`), is revoked
  when the step is done with it, and stops working soon after its run ends.
  The API accepts run tokens as a bearer credential on the state backend
  only, so the token in a link opens nothing but the link.
- Issuing a link is audited with the run and step as the actor. The token
  itself is never logged or stored: the database keeps its digest.

A repository may name a *direct download URL* (``direct_download_url`` in its
config): a web server in front of its bucket, closer to the targets than the
API, that serves the files without a login. For such a repository ``url`` is
the file's address there (``<direct_download_url>/<object key>``) and the
target never calls the API. The run token is still issued, so a step that
gets one keeps working as before, but it opens nothing the target uses.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType, StepStatus
from packages.core.settings import get_settings

from ..audit import emit_audit_log
from ..models import FileRepository, Run, RunAccessToken, StepRun, StoredFile
from .file_refs import FileRef, FileRefError, file_path, resolve_file_ref
from .run_tokens import (
    RunTokenPrincipal,
    lock_run_for_token,
    mint_run_token,
    run_step_ref,
    run_token_refusal,
    validate_run_token,
)
from .shared_org import resolve_shared_org_id
from .statuses import TERMINAL_RUN_STATUSES
from .storage.s3 import direct_download_url

logger = logging.getLogger(__name__)

#: Scope prefix of a run token that opens one stored file.
FILE_SCOPE_PREFIX = "file:"
#: Path prefix of the public download route.
DOWNLOAD_PATH_PREFIX = "/dl"
#: How long a link works when the step does not say.
DEFAULT_TTL_SECONDS = 600
#: The shortest and the longest a step may ask for. A transfer that started
#: before the link expired runs to its end; the limit is on starting one.
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 3600


class FileLinkError(Exception):
    """A refused call, with the HTTP status the internal API answers.

    404 unknown run, step run or file; 409 the run or the step has ended.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class FileLink:
    """A link issued to a step: where the file is served and for how long."""

    token_id: UUID
    #: Path of the download route, token and file name included.
    path: str
    #: Where the target downloads the file: the repository's direct download
    #: address when it names one, else ``path`` on the address targets reach
    #: the API at, or None when the deployment names none
    #: (``HEGEMONY_API_EXTERNAL_URL``).
    url: str | None
    file_id: UUID
    filename: str
    size_bytes: int
    sha256: str
    md5: str | None
    expires_at: datetime
    #: Where the file is: its repository (name and id), its folder ("" for
    #: the root), and the path a file reference uses for it.
    repository: str = ""
    repository_id: UUID | None = None
    folder: str = ""
    file_path: str = ""
    content_type: str | None = None
    sha512: str | None = None
    #: The file's attributes, under the name they had before tags and
    #: attributes; workers up to this release read only this field.
    metadata: dict | None = None
    #: The file's key=value tags and its attributes.
    tags: dict | None = None
    attributes: dict | None = None
    #: True when ``url`` is the repository's direct download address (no
    #: login, served without the API) rather than the API's link.
    direct: bool = False


#: Separates a file's id from the SHA-256 it had when its link was issued.
FILE_SCOPE_SHA_SEPARATOR = "@"


def file_scope(file_id: UUID, sha256: str = "") -> str:
    """The run-token scope that opens ``file_id``, while its content is ``sha256``.

    A file keeps its id when its content is replaced in place (a Git sync of
    its repository does that), so a link also names the content it was issued
    for, and stops working once the file no longer has it.
    """
    scope = f"{FILE_SCOPE_PREFIX}{file_id}"
    return f"{scope}{FILE_SCOPE_SHA_SEPARATOR}{sha256}" if sha256 else scope


async def runs_with_live_links(db: AsyncSession, file_id: UUID) -> list[UUID]:
    """Runs holding a download link to ``file_id`` that still works.

    A link names the file (``/dl/<token>/<filename>``) and opens it only under
    that name, so a rename would break a transfer a step has started: the
    rename is refused while this is not empty.
    """
    scope = file_scope(file_id)
    rows = await db.execute(
        select(RunAccessToken, Run.status, Run.finished_at)
        .join(Run, Run.id == RunAccessToken.run_id)
        .where(
            or_(
                RunAccessToken.scope == scope,
                RunAccessToken.scope.startswith(
                    f"{scope}{FILE_SCOPE_SHA_SEPARATOR}", autoescape=True
                ),
            ),
            RunAccessToken.revoked_at.is_(None),
        )
    )
    grace = get_settings().run_token_end_grace_seconds
    runs: set[UUID] = {
        token.run_id
        for token, status, finished_at in rows.all()
        if run_token_refusal(token, status, finished_at, grace) is None
    }
    return sorted(runs)


def _parse_file_scope(scope: str) -> tuple[UUID, str] | None:
    """``(file id, sha256)`` of a file scope; sha256 is "" for a link issued without one."""
    file_part, _, sha256 = scope[len(FILE_SCOPE_PREFIX) :].partition(FILE_SCOPE_SHA_SEPARATOR)
    try:
        return UUID(file_part), sha256
    except ValueError:
        return None


def download_path(token: str, filename: str) -> str:
    """Path of the download route for ``token`` and ``filename`` (percent-encoded)."""
    return f"{DOWNLOAD_PATH_PREFIX}/{token}/{quote(filename, safe='')}"


def external_base_url() -> str | None:
    """The address targets reach the API at, without a trailing slash; None when unset."""
    base = (get_settings().api_external_url or "").strip().rstrip("/")
    return base or None


async def _readable_file(db: AsyncSession, org_id: UUID, file_id: UUID) -> StoredFile | None:
    """The live file ``file_id`` if ``org_id`` may read it (its own or the shared org's)."""
    stored = (
        await db.execute(
            select(StoredFile).where(StoredFile.id == file_id, StoredFile.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if stored is None:
        return None
    if stored.org_id == org_id:
        return stored
    shared_org_id = await resolve_shared_org_id(db, exclude_org_id=org_id)
    if shared_org_id is not None and stored.org_id == shared_org_id:
        return stored
    return None


async def _path_leads_back(
    db: AsyncSession, org_id: UUID, repository: FileRepository, stored: StoredFile
) -> bool:
    """Whether ``stored``'s repository name and path name ``stored`` for ``org_id``."""
    try:
        found, _ = await resolve_file_ref(
            db, org_id, FileRef(repository=repository.name, path=file_path(stored))
        )
    except FileRefError:
        return False
    return found.id == stored.id


async def open_link(
    db: AsyncSession,
    run_id: UUID,
    step_run_id: UUID,
    file_id: UUID | None = None,
    *,
    ref: FileRef | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> FileLink:
    """Issue a download link to a running step of ``run_id``.

    The file is named by its id (``file_id``) or by a reference (``ref``:
    repository and path); exactly one of the two.
    """
    if (file_id is None) == (ref is None):
        raise FileLinkError(400, "Name the file by its id or by repository and path, not both")
    run = await lock_run_for_token(db, run_id)
    if run is None:
        raise FileLinkError(404, "Run not found")
    if run.status in TERMINAL_RUN_STATUSES:
        raise FileLinkError(409, "The run has ended")
    step_run = (
        await db.execute(select(StepRun).where(StepRun.id == step_run_id, StepRun.run_id == run_id))
    ).scalar_one_or_none()
    if step_run is None:
        raise FileLinkError(404, "Step run not found in this run")
    if step_run.status != StepStatus.RUNNING:
        raise FileLinkError(409, "The step is not running")
    repository: FileRepository | None = None
    if ref is not None:
        try:
            stored, repository = await resolve_file_ref(db, run.org_id, ref)
        except FileRefError as exc:
            # "file" in the detail: the worker reads a 404 about a file as LookupError.
            raise FileLinkError(404, f"No single file for {ref}: {exc}") from exc
    else:
        assert file_id is not None
        found = await _readable_file(db, run.org_id, file_id)
        if found is None:
            raise FileLinkError(
                404, f"No file {file_id} in the run's organization's file repositories"
            )
        stored = found
        repository = await db.get(FileRepository, stored.file_repository_id)
    # A later step may take repository and path as a reference to this file,
    # so the path is given only when it leads back here. A file named by id
    # may not be what its path finds: the shared organization's file when the
    # run's organization has a repository of the same name.
    reusable_path = (
        file_path(stored)
        if ref is not None
        or (repository is not None and await _path_leads_back(db, run.org_id, repository, stored))
        else ""
    )

    ttl = max(MIN_TTL_SECONDS, min(MAX_TTL_SECONDS, ttl_seconds))
    token, row = await mint_run_token(
        db,
        run,
        step_id=step_run.step_id,
        scope=file_scope(stored.id, stored.sha256 or ""),
        ttl_seconds=ttl,
    )
    path = download_path(token, stored.filename)
    base = external_base_url()
    direct_url = (
        direct_download_url(repository.config, stored.object_key)
        if repository is not None
        else None
    )
    await emit_audit_log(
        db,
        event_type="entity.read",
        action=AuditAction.ACCESS,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.STORED_FILE,
        resource_id=str(stored.id),
        resource_name=stored.filename,
        actor_sub=f"run:{run.id}",
        actor_username=run_step_ref(run.id, step_run.step_id),
        org_id=run.org_id,
        extra_details={
            "operation": "download_link_issued",
            "run_id": str(run.id),
            "step_id": step_run.step_id,
            "step_run_id": str(step_run.id),
            "handler": step_run.handler,
            "token_id": str(row.id),
            "expires_at": row.expires_at.isoformat(),
            "file_org_id": str(stored.org_id),
            "repository": repository.name if repository is not None else None,
            "file_path": file_path(stored),
            "requested_by": "reference" if ref is not None else "id",
            "sha256": stored.sha256,
            "size_bytes": stored.size_bytes,
            "direct_download": direct_url is not None,
        },
    )
    await db.commit()
    # Semgrep FP: logs the token's row id, never the token.
    logger.info(  # nosemgrep: python-logger-credential-disclosure
        "File %s (%s): download link %s issued to step %s of run %s, expiring %s",
        stored.id,
        stored.filename,
        row.id,
        step_run.step_id,
        run.id,
        row.expires_at.isoformat(),
        extra={
            "file_id": str(stored.id),
            "token_id": str(row.id),
            "run_id": str(run.id),
            "step_id": step_run.step_id,
            "expires_at": row.expires_at.isoformat(),
        },
    )
    return FileLink(
        token_id=row.id,
        path=path,
        url=direct_url or (f"{base}{path}" if base else None),
        file_id=stored.id,
        filename=stored.filename,
        size_bytes=stored.size_bytes,
        sha256=stored.sha256,
        md5=stored.md5,
        expires_at=row.expires_at,
        repository=repository.name if repository is not None else "",
        repository_id=stored.file_repository_id,
        folder=stored.folder_path or "",
        file_path=reusable_path,
        content_type=stored.content_type,
        sha512=stored.sha512,
        metadata=dict(stored.attributes or {}),
        tags=dict(stored.tags or {}),
        attributes=dict(stored.attributes or {}),
        direct=direct_url is not None,
    )


async def close_link(db: AsyncSession, run_id: UUID, token_id: UUID) -> bool:
    """Revoke one download link of a run; False when the run has no such link.

    Only a link's token is revoked here: a run token of another scope (a
    managed state's, say) is left alone, as that scope's owner ends it.
    """
    token = (
        await db.execute(
            select(RunAccessToken).where(
                RunAccessToken.id == token_id,
                RunAccessToken.run_id == run_id,
                RunAccessToken.scope.startswith(FILE_SCOPE_PREFIX, autoescape=True),
            )
        )
    ).scalar_one_or_none()
    if token is None:
        return False
    if token.revoked_at is None:
        token.revoked_at = datetime.now(UTC)
    await db.commit()
    return True


async def resolve_download(db: AsyncSession, token: str, filename: str) -> StoredFile | None:
    """The file a download link opens, or None when the link does not work.

    None for every failure alike (an unknown, expired or revoked token, one of
    another scope, a file name that is not the file's, a file deleted or moved
    out of the organization's reach since), so the public route answers one
    "not found" and tells a caller nothing about why.
    """
    result = await validate_run_token(
        db, token, run_end_grace_seconds=get_settings().run_token_end_grace_seconds
    )
    if not isinstance(result, RunTokenPrincipal):
        # Semgrep FP: logs a fixed refusal code and the token's row id, never the token.
        logger.warning(  # nosemgrep: python-logger-credential-disclosure
            "Download link refused: %s",
            result.reason,
            extra={
                "reason": result.reason,
                "token_id": str(result.token_id) if result.token_id else None,
                "run_id": str(result.run_id) if result.run_id else None,
                "step_id": result.step_id,
            },
        )
        return None
    if not result.scope.startswith(FILE_SCOPE_PREFIX):
        # Semgrep FP: logs the token's row id and its scope, never the token.
        logger.warning(  # nosemgrep: python-logger-credential-disclosure
            "Download link refused: run token %s has scope %s",
            result.token_id,
            result.scope,
        )
        return None
    parsed = _parse_file_scope(result.scope)
    if parsed is None:
        return None
    file_id, issued_sha256 = parsed
    stored = await _readable_file(db, result.org_id, file_id)
    if stored is None or stored.filename != filename:
        return None
    if issued_sha256 and stored.sha256 != issued_sha256:
        # The file was replaced in place since the link was issued: the link
        # opens the content it was issued for, or nothing.
        logger.warning(
            "Download link refused: file %s changed since link %s was issued",
            file_id,
            result.token_id,
            extra={"run_id": str(result.run_id), "step_id": result.step_id},
        )
        return None
    logger.info(
        "File %s (%s) downloaded through link %s of step %s of run %s",
        stored.id,
        stored.filename,
        result.token_id,
        result.step_id,
        result.run_id,
        extra={
            "action": "file_link_download",
            "file_id": str(stored.id),
            "token_id": str(result.token_id),
            "run_id": str(result.run_id),
            "step_id": result.step_id,
        },
    )
    return stored
