# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Git operations against user-configured remote repositories.

Everything here runs Git against a URL and credentials an operator supplied, so URLs
are validated and resolved before use and credentials are passed through the
environment rather than the command line. Git's exit codes and stderr are classified
into the typed errors below, so callers distinguish an auth failure from an
unreachable host from a missing branch without matching on Git's wording.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import os
import re
import socket
import stat
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.templates.resolver import TemplateResolver
from packages.core.tenancy import is_default_org

logger = logging.getLogger(__name__)

# Concurrency limit
SEMAPHORE = asyncio.Semaphore(4)


class GitOperationError(Exception):
    """Base class for Git failures this module classifies."""

    pass


class GitAuthError(GitOperationError):
    """The remote rejected the supplied credentials."""

    pass


class GitNetworkError(GitOperationError):
    """The remote could not be reached."""

    pass


class GitBranchNotFoundError(GitOperationError):
    """The requested branch does not exist on the remote."""

    pass


class GitPathNotFoundError(GitOperationError):
    """The requested path does not exist on the branch."""

    pass


class GitFileTooLargeError(GitOperationError):
    """The requested file exceeds the configured read limit."""

    pass


def _classify_git_error(stderr: str) -> GitOperationError:
    """Map git stderr output to the most specific error class."""
    lower = stderr.lower()
    if (
        "permission" in lower
        or "authentication" in lower
        or "access denied" in lower
        or "authorization" in lower
    ):
        return GitAuthError(stderr)
    if (
        "could not resolve host" in lower
        or "connection timed out" in lower
        or "unable to access" in lower
    ):
        return GitNetworkError(stderr)
    if "did not match any file" in lower or "unknown revision" in lower:
        return GitBranchNotFoundError(stderr)
    if "does not exist" in lower or "path '" in lower and "' does not exist" in lower:
        return GitPathNotFoundError(stderr)
    return GitOperationError(stderr)


def _resolve_addresses(hostname: str) -> list:
    """Resolve hostname to addresses (blocking)."""
    return socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)


async def validate_git_url(url: str, *, allow_insecure: bool = False) -> None:
    """Validate git URL for safety (SSRF, format).

    ``allow_insecure`` is a per-repository opt-in (``GitRepository.
    allow_insecure_url``, surfaced in the UI with a warning): ``http://``
    remotes are accepted and the private/loopback address rejection is skipped
    for that repository only. URL shape checks and the embedded-credentials ban
    always apply.
    """

    if not (
        url.startswith("https://")
        or url.startswith("git@")
        or (allow_insecure and url.startswith("http://"))
    ):
        raise GitOperationError("URL must start with https:// or git@")

    if url.startswith(("https://", "http://")):
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            raise GitOperationError("Invalid URL: no hostname")
        if parsed.username or parsed.password:
            raise GitOperationError("URL must not contain embedded credentials")
        if not allow_insecure:
            try:
                addr_info = await asyncio.to_thread(_resolve_addresses, hostname)
                for _family, _, _, _, sockaddr in addr_info:
                    ip = ipaddress.ip_address(sockaddr[0])
                    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                        raise GitOperationError(
                            f"URL resolves to private/internal network ({sockaddr[0]})"
                        )
            except socket.gaierror as e:
                raise GitNetworkError(f"Cannot resolve hostname: {e}") from e

    if url.startswith("git@"):
        try:
            host_part = url.split("@", 1)[1].split(":", 1)[0].strip()
            if not host_part:
                raise GitOperationError("Invalid SSH URL: no hostname")
            if not allow_insecure:
                addr_info = await asyncio.to_thread(_resolve_addresses, host_part)
                for _family, _, _, _, sockaddr in addr_info:
                    ip = ipaddress.ip_address(sockaddr[0])
                    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                        raise GitOperationError(
                            f"SSH URL resolves to private/internal network ({sockaddr[0]})"
                        )
        except (IndexError, ValueError):
            raise GitOperationError("Invalid SSH URL format; expected git@host:path") from None
        except socket.gaierror as e:
            raise GitNetworkError(f"Cannot resolve SSH hostname: {e}") from e


def _base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)  # noqa: TID251 - passes the env on to git, reads no setting
    # Strict git config isolation
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        }
    )
    if extra:
        env.update(extra)
    return env


def _base_git_args() -> list[str]:
    return [
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "credential.helper=",
        "-c",
        "submodule.recurse=false",
        # Check repository symlinks out as plain files holding the link text,
        # so nothing read from or written into a work tree can lead outside it.
        "-c",
        "core.symlinks=false",
        # No background repacking. Auto-gc (and its `maintenance run --auto`
        # sibling) detaches: it forks, setsid()s, and lets its parent exit, so
        # the survivor is an orphan this module never gets to wait() on. It
        # also lands mid-command, which the tight per-call timeouts below have
        # no slack for. The cache dir is size-capped and evicted instead
        # (see sync/transport/git.py), so nothing here needs repacking.
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "-c",
        "user.name=Hegemony",
        "-c",
        "user.email=hegemony@noreply",
    ]


async def _run_git(
    args: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 10,
) -> str:
    cmd = ["git"] + _base_git_args() + args
    start = time.monotonic()
    async with SEMAPHORE:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_base_env(env),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise GitOperationError(f"git {' '.join(args)} timed out after {timeout}s") from None

        duration = int((time.monotonic() - start) * 1000)
        out = (stdout or b"").decode("utf-8", errors="ignore")
        err = (stderr or b"").decode("utf-8", errors="ignore")

        log_payload: dict[str, Any] = {
            "operation": "git_cmd",
            "cmd_args": args,
            "duration_ms": duration,
            "result": f"exit={proc.returncode}",
        }
        if proc.returncode != 0 and err:
            log_payload["stderr"] = err.strip()
        logger.info("git_cmd", extra=log_payload)

        if proc.returncode != 0:
            raise _classify_git_error(err or out)

        return out


async def _run_git_raw(
    args: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 10,
) -> bytes:
    """Like _run_git but returns raw stdout bytes (for binary file content)."""
    cmd = ["git"] + _base_git_args() + args
    async with SEMAPHORE:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_base_env(env),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise GitOperationError(f"git {' '.join(args)} timed out after {timeout}s") from None

        if proc.returncode != 0:
            err = (stderr or b"").decode("utf-8", errors="ignore")
            raise _classify_git_error(err)

        return stdout or b""


async def _build_api_backends(db: AsyncSession) -> dict[str, Any]:
    """Build backend clients for API-side secret resolution.

    Queries enabled secret backends from the DB and builds each via the secret-backend
    registry (factory by ``type``), remapping API-specific AppRole credentials
    (api_role_id / api_secret_id) before construction. Only the query runs on the
    event loop: resolving configs can read another backend's secrets over a blocking
    client, so that and client construction run in a worker thread.

    Returns:
        Dict mapping scheme (e.g. "vault") to backend client instances.
    """
    from ..models import SecretBackend as SecretBackendModel

    result = await db.execute(
        select(SecretBackendModel).where(SecretBackendModel.enabled.is_(True))
    )
    rows = [
        _BackendRow(tag=row.tag, scheme=row.scheme, type=row.type, config=dict(row.config or {}))
        for row in result.scalars().all()
    ]
    if not rows:
        return {}
    return await asyncio.to_thread(_build_backends_from_rows, rows)


@dataclass(frozen=True, slots=True)
class _BackendRow:
    """The columns of a ``SecretBackend`` row the builder needs, detached from the session."""

    tag: str
    scheme: str
    type: str
    config: dict[str, Any]


def _build_backends_from_rows(rows: list[_BackendRow]) -> dict[str, Any]:
    """Resolve each backend's config and build its client; blocking, so run in a thread."""
    from packages.core import get_settings
    from packages.core.secret_backends.registry import (
        apply_component_overrides,
        build_backend,
        is_known_backend_type,
    )
    from packages.core.templates import find_secret_ref_schemes

    settings = get_settings()
    backends: dict[str, Any] = {}

    def _build_one(backend: _BackendRow, resolver: TemplateResolver) -> None:
        try:
            resolved_config: dict[str, Any] = resolver.resolve_value(backend.config)
        except Exception as e:
            logger.warning("Failed to resolve config for backend '%s': %s", backend.tag, e)
            return

        cfg = apply_component_overrides(backend.type, resolved_config, component="api")

        try:
            backends[backend.scheme] = build_backend(backend.type, cfg)
            # Semgrep FP: logs backend scheme/type, secret name, or error text — never secret values.
            logger.debug(  # nosemgrep
                "Initialized API-side secret backend: %s (type=%s)", backend.scheme, backend.type
            )
        except Exception as e:
            logger.error("Failed to initialize backend '%s' for git auth: %s", backend.tag, e)

    # Two passes: tier-0 configs (env/file placeholders only) build first, then configs
    # embedding {{ secret('scheme://...') }} refs resolve against those tier-0 clients.
    # Backend configs are platform-admin managed, so env()/file() stay allowed.
    builtin_resolver = TemplateResolver(
        backends={}, secrets_dir=settings.secrets_dir, allow_env_and_file=True
    )
    deferred: list[_BackendRow] = []
    for backend in rows:
        if not is_known_backend_type(backend.type):
            continue
        if find_secret_ref_schemes(backend.config):
            deferred.append(backend)
            continue
        _build_one(backend, builtin_resolver)

    if deferred:
        tier0_resolver = TemplateResolver(
            backends=backends, secrets_dir=settings.secrets_dir, allow_env_and_file=True
        )
        for backend in deferred:
            _build_one(backend, tier0_resolver)

    return backends


def _normalize_ssh_key(key: str | bytes) -> bytes:
    """Normalize an SSH private key value into valid PEM bytes.

    Handles common storage formats:
    - Literal escaped newlines (``\\n`` stored as two chars)
    - Newlines replaced by spaces (common in KV v2 single-line storage)
    - Windows ``\\r\\n`` line endings
    - Base64-encoded PEM blobs (KV v2 backends often wrap binary values)
    - Already-valid PEM strings
    """
    raw = key if isinstance(key, bytes) else key.replace("\\n", "\n").encode()

    # Strip carriage returns — \r\n (Windows) line endings cause
    # OpenSSL's PEM parser to fail with "error in libcrypto".
    raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

    # If it looks like PEM, re-wrap to ensure proper format
    if raw.strip().startswith(b"-----"):
        return _rewrap_pem(raw)

    # Attempt base64 decode (KV v2 backends often base64-encode binary values)
    try:
        decoded = base64.b64decode(raw.strip(), validate=True)
        decoded = decoded.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if decoded.strip().startswith(b"-----"):
            return _rewrap_pem(decoded)
    except Exception:
        pass

    # Return as-is and let ssh report the error with a clearer context
    return raw.strip() + b"\n"


def _rewrap_pem(data: bytes) -> bytes:
    """Re-wrap a PEM blob into proper format.

    Handles PEM data where newlines were replaced by spaces (common in
    KV v2 single-line storage), or where line lengths are inconsistent.
    """
    text = data.strip().decode("utf-8", errors="ignore")

    # Extract header, body, and footer using regex
    m = re.match(
        r"(-----BEGIN [A-Z0-9 ]+-----)"  # header
        r"[\s]+"  # separator (space or newline)
        r"(.+?)"  # body (greedy-minimal)
        r"[\s]+"  # separator
        r"(-----END [A-Z0-9 ]+-----)",  # footer
        text,
        re.DOTALL,
    )
    if not m:
        # Can't parse PEM structure, return cleaned as-is
        return data.strip() + b"\n"

    header, body, footer = m.group(1), m.group(2), m.group(3)

    # Strip all whitespace from body, then re-wrap at 70 chars
    body_clean = re.sub(r"\s+", "", body)
    lines = [body_clean[i : i + 70] for i in range(0, len(body_clean), 70)]

    return (header + "\n" + "\n".join(lines) + "\n" + footer + "\n").encode()


async def _resolve_owning_org_scope(db: AsyncSession, org_id: Any) -> tuple[str | None, str | None]:
    """Return ``(owning_slug, shared_slug)`` confining API-side secret resolution.

    Mirrors ``storage.connections.build_owning_org_resolver``: the scope is the
    resource's OWNING organization, never the request's org context, and the
    shared org's namespace is admitted on top only when the owner *is* the shared
    org or under the legacy ``HEGEMONY_SHARED_ORG_SECRET_SCOPE=always`` —
    otherwise a tenant could point a per-repository credential ref at
    ``orgs/<shared-slug>/…`` and run the shared org's keys. With no ``org_id``
    the owning slug is ``None`` and the resolver denies every ``orgs/`` path.
    Paths outside ``orgs/`` belong to the default organization; callers pass
    ``is_default_org(org_id)`` to the resolver beside these slugs.
    """
    from packages.core import get_settings

    from ..models import Organization
    from .shared_org import SHARED_SECRET_SCOPE_ALWAYS, resolve_shared_org

    owning_slug: str | None = None
    if org_id is not None:
        owning_slug = await db.scalar(select(Organization.slug).where(Organization.id == org_id))
    shared_slug: str | None = None
    shared = await resolve_shared_org(db)
    if shared is not None:
        shared_id, slug = shared
        if (org_id is not None and org_id == shared_id) or (
            get_settings().shared_org_secret_scope == SHARED_SECRET_SCOPE_ALWAYS
        ):
            shared_slug = slug
    return owning_slug, shared_slug


async def resolve_auth_env(
    repo_model, db: AsyncSession | None = None
) -> tuple[dict[str, str], Callable[[], None]]:
    """Resolve auth refs into environment variables usable by git.

    Returns (env_dict, cleanup_fn). Callers must execute cleanup_fn in a finally block.

    Args:
        repo_model: Git repository model with auth_secret_ref / ssh_key_secret_ref fields.
        db: Optional async DB session. Required when secret refs use dynamic backends
            (e.g. ``{{ secret('vault://...') }}``). Without it, no backend is reachable.

    Git repositories are organization content, so ``env()``/``file()`` are refused
    here: a token resolved from the API's environment or secrets directory would be
    sent to a URL the organization chose.
    """
    backends: dict[str, Any] = {}
    owning_slug: str | None = None
    shared_slug: str | None = None
    owning_org_id = getattr(repo_model, "org_id", None)
    if db is not None:
        try:
            backends = await _build_api_backends(db)
        except Exception as e:
            logger.warning(
                "Failed to load git auth backends",
                extra={"error_type": type(e).__name__},
            )
        # Confine ``secret()`` refs to the repository's owning organization,
        # exactly as file-repository credentials are (storage/connections.py):
        # backends are platform-global, so this resolver is the tenancy
        # boundary for git auth. A failed lookup leaves the scope unset, which
        # denies every ``orgs/`` path — fail closed, never open.
        try:
            owning_slug, shared_slug = await _resolve_owning_org_scope(db, owning_org_id)
        except Exception as e:
            logger.warning(
                "Failed to resolve the git repository's organization scope",
                extra={"error_type": type(e).__name__},
            )

    if backends:
        logger.debug("Git auth resolver loaded %d backend(s)", len(backends))

    from packages.core import get_settings

    secrets_dir = get_settings().secrets_dir
    if db is not None:
        resolver = TemplateResolver(
            backends=backends,
            secrets_dir=secrets_dir,
            secret_org_scope=owning_slug,
            secret_shared_org_scope=shared_slug,
            enforce_org_scope=True,
            allow_unscoped_secret_paths=is_default_org(owning_org_id),
        )
    else:
        # No backend to reach, nothing to confine; env()/file() stay refused.
        resolver = TemplateResolver(backends=backends, secrets_dir=secrets_dir)
    env: dict[str, str] = {}
    cleanup_fns: list[Callable[[], None]] = []

    # HTTPS token via http.extraHeader using GIT_CONFIG_* env vars
    auth_ref = getattr(repo_model, "auth_secret_ref", None)
    if auth_ref:
        try:
            token = resolver.resolve_string(auth_ref)
        except Exception as e:
            raise GitAuthError(f"Failed to resolve auth_secret_ref: {e}") from e
        # GitHub/GitLab/Bitbucket all accept PATs via Basic auth with
        # "x-access-token" as the username.  Encode as Base64 for the
        # Authorization header.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic}"

    # SSH key
    ssh_ref = getattr(repo_model, "ssh_key_secret_ref", None)
    if ssh_ref:
        try:
            key = resolver.resolve_string(ssh_ref)
        except Exception as e:
            raise GitAuthError(f"Failed to resolve ssh_key_secret_ref: {e}") from e

        key_bytes = _normalize_ssh_key(key)
        logger.debug("SSH key normalized: %d bytes", len(key_bytes))

        # write key to temp file (mode 0o600)
        fd, path = tempfile.mkstemp(prefix="hegemony_ssh_key_")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(key_bytes)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)

        # Validate the key can be loaded (catches passphrase-protected & corrupt keys)
        try:
            vproc = await asyncio.create_subprocess_exec(
                "ssh-keygen",
                "-y",
                "-P",
                "",
                "-f",
                path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, verr = await asyncio.wait_for(vproc.communicate(), timeout=5)
            if vproc.returncode != 0:
                detail = (verr or b"").decode("utf-8", errors="ignore").strip()
                os.unlink(path)
                raise GitAuthError(
                    f"SSH key is invalid or passphrase-protected (not supported). "
                    f"ssh-keygen: {detail}"
                )
        except TimeoutError:
            logger.warning("ssh-keygen validation timed out")
        except GitAuthError:
            raise
        except Exception as exc:
            logger.warning("ssh-keygen validation failed: %s", exc)

        env["GIT_SSH_COMMAND"] = (
            f"ssh -i {path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
        )
        cleanup_fns.append(lambda p=path: os.unlink(p) if os.path.exists(p) else None)

    def cleanup() -> None:
        for fn in cleanup_fns:
            with suppress(Exception):
                fn()

    return env, cleanup


async def shallow_clone(
    url: str,
    branch: str,
    dest: Path,
    *,
    auth_env: dict[str, str] | None = None,
    allow_insecure: bool = False,
) -> str:
    """Validate ``url`` (see :func:`validate_git_url`), then shallow-clone into ``dest``.

    Clones ``branch`` only, at depth 1, and returns the checked-out HEAD SHA.
    """
    await validate_git_url(url, allow_insecure=allow_insecure)
    dest.mkdir(parents=True, exist_ok=True)
    args = ["clone", "--depth", "1", "--single-branch", "--branch", branch, url, str(dest)]
    await _run_git(args, cwd=None, env=auth_env, timeout=30)
    # get HEAD sha
    out = await _run_git(["rev-parse", "HEAD"], cwd=dest, env=auth_env, timeout=5)
    return out.strip()


async def fetch_and_reset(
    workdir: Path,
    branch: str,
    *,
    url: str,
    auth_env: dict[str, str] | None = None,
) -> str:
    """Refresh an existing clone: shallow-fetch ``branch`` and hard-reset to FETCH_HEAD.

    ``url`` is the repository's configured URL. The clone's ``origin`` must still
    be that URL, so a refresh never fetches from, or sends ``auth_env`` to, a
    remote the repository no longer names. Returns the new HEAD SHA.
    """
    origin = await _run_git(
        ["config", "--get", "remote.origin.url"], cwd=workdir, env=None, timeout=5
    )
    if origin.strip() != url:
        raise GitOperationError("Cached clone does not match the repository URL")
    # fetch shallow and reset working tree
    await _run_git(
        ["fetch", "--depth", "1", "origin", branch], cwd=workdir, env=auth_env, timeout=10
    )
    await _run_git(["reset", "--hard", "FETCH_HEAD"], cwd=workdir, env=auth_env, timeout=5)
    out = await _run_git(["rev-parse", "HEAD"], cwd=workdir, env=auth_env, timeout=5)
    return out.strip()


# A ref a run source may name: a branch, a tag or a commit SHA. No leading
# dash (git would read it as an option), no spaces, and none of the characters
# git refuses in a ref name or that select something other than one ref.
_FETCH_REF_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!.*@\{)[^\s~^:?*\[\\\x00-\x1f\x7f]{1,255}$")


def is_fetchable_ref(ref: str) -> bool:
    """Whether ``ref`` may be passed to :func:`fetch_ref` (a branch, tag or SHA)."""
    return bool(_FETCH_REF_RE.match(ref)) and not ref.endswith((".", "/", ".lock"))


async def fetch_ref(
    url: str,
    ref: str,
    dest: Path,
    *,
    auth_env: dict[str, str] | None = None,
    allow_insecure: bool = False,
    timeout: int = 120,
) -> str:
    """Fetch the one commit ``ref`` names into a new repository at ``dest``.

    ``ref`` is a branch, a tag or a full commit SHA. Only that commit is
    fetched (depth 1, no tags). A SHA that no branch points at any more is
    fetched over Git protocol version 2, which GitHub, GitLab and Git servers
    from 2.18 on serve. Returns the commit's SHA.
    """
    if not is_fetchable_ref(ref):
        raise GitOperationError(f"Invalid ref: {ref!r}")
    await validate_git_url(url, allow_insecure=allow_insecure)
    dest.mkdir(parents=True, exist_ok=True)
    await _run_git(["init", "--quiet", str(dest)], cwd=None, env=None, timeout=10)
    await _run_git(
        ["-c", "protocol.version=2", "fetch", "--quiet", "--depth", "1", "--no-tags", url, ref],
        cwd=dest,
        env=auth_env,
        timeout=timeout,
    )
    out = await _run_git(["rev-parse", "FETCH_HEAD^{commit}"], cwd=dest, env=None, timeout=10)
    return out.strip()


async def tree_size(workdir: Path, commit_sha: str, path: str, *, timeout: int = 60) -> int:
    """Bytes in the regular files under ``path`` ("" for the root) of ``commit_sha``.

    Read from the tree objects, without writing any file. Symlinks and
    submodules are not counted; a ``path`` that is not a folder counts as 0
    (:func:`archive_tree` then reports it).
    """
    tree = f"{commit_sha}:{path}" if path else commit_sha
    try:
        out = await _run_git(
            ["ls-tree", "-r", "-l", "-z", tree], cwd=workdir, env=None, timeout=timeout
        )
    except GitOperationError:
        return 0
    total = 0
    for entry in out.split("\0"):
        meta, _, _name = entry.partition("\t")
        fields = meta.split()
        if len(fields) == 4 and fields[0] in ("100644", "100755") and fields[3].isdigit():
            total += int(fields[3])
    return total


async def archive_tree(
    workdir: Path,
    commit_sha: str,
    path: str,
    output: Path,
    *,
    timeout: int = 120,
) -> None:
    """Write the tree of ``commit_sha`` at ``path`` ("" for the root) as a tar to ``output``.

    Paths in the archive are relative to ``path``. Raises
    :class:`GitPathNotFoundError` when ``path`` is not a folder of that commit.
    """
    tree = f"{commit_sha}:{path}" if path else commit_sha
    try:
        kind = await _run_git(["cat-file", "-t", tree], cwd=workdir, env=None, timeout=10)
    except GitOperationError:
        kind = ""
    if path and kind.strip() != "tree":
        raise GitPathNotFoundError(f"Folder not found at {commit_sha[:12]}: {path}")
    await _run_git(
        ["archive", "--format=tar", "-o", str(output), tree],
        cwd=workdir,
        env=None,
        timeout=timeout,
    )


async def ls_remote_head(
    url: str,
    branch: str,
    *,
    auth_env: dict[str, str] | None = None,
    allow_insecure: bool = False,
) -> str | None:
    """Return the remote HEAD SHA for the given branch, or None if not found."""
    await validate_git_url(url, allow_insecure=allow_insecure)
    try:
        out = await _run_git(
            ["ls-remote", "--heads", url, f"refs/heads/{branch}"],
            cwd=None,
            env=auth_env,
            timeout=15,
        )
    except GitBranchNotFoundError:
        return None
    for line in out.strip().splitlines():
        parts = line.split()
        if len(parts) >= 1:
            return parts[0]
    return None


async def list_tree(workdir: Path, path: str = "", *, rev: str = "HEAD") -> list[dict]:
    """List one directory level of the tree at ``rev`` (the contents of ``path``, or the root).

    Returns one dict per entry with ``name``, repo-relative ``path``, ``type``
    (``"dir"`` or ``"file"``), and ``size_bytes`` (``None`` for directories).
    """
    args = ["ls-tree", "-z", "-l", rev]
    if path:
        # Append trailing slash so git lists directory *contents*, not the dir entry itself
        args.append(f"{path}/" if not path.endswith("/") else path)
    out = await _run_git(args, cwd=workdir, timeout=5)
    if not out:
        return []
    entries = []
    # format per entry (NUL-separated): "<mode> <type> <sha> <size>\t<name>"
    parts = out.split("\0")
    for part in parts:
        if not part.strip():
            continue
        # Split on the single TAB that separates metadata from filename
        if "\t" not in part:
            continue
        meta, name = part.split("\t", 1)
        # meta is: "<mode> <type> <sha> <size>"
        meta_parts = meta.split()
        if len(meta_parts) < 4:
            continue
        type_str = meta_parts[1]
        size_str = meta_parts[3]

        size = None
        try:
            size = int(size_str) if size_str != "-" else None
        except ValueError:
            size = None

        entry_type = "dir" if type_str == "tree" else "file"
        # ls-tree with a path arg returns just the leaf name; build the full repo-relative path.
        basename = name.rsplit("/", 1)[-1] if "/" in name else name
        entry_path = f"{path}/{basename}".lstrip("/") if path else name

        entries.append(
            {
                "name": basename,
                "path": entry_path,
                "type": entry_type,
                "size_bytes": size,
            }
        )

    return entries


async def read_file_content(
    workdir: Path, path: str, *, max_bytes: int = 1_048_576, rev: str = "HEAD"
) -> dict:
    """Read one file at ``rev``, base64-encoding binary content.

    The blob size is pre-checked via ``ls-tree`` so a file over ``max_bytes``
    raises :class:`GitFileTooLargeError` before its bytes are loaded.

    Returns:
        Dict with ``content``, ``encoding`` (``"utf-8"`` or ``"base64"``),
        ``size_bytes``, and ``is_binary`` (NUL byte in the first 8 KiB).
    """
    # Pre-check blob size via ls-tree to avoid OOM on huge files
    ls_out = await _run_git(["ls-tree", "-l", rev, "--", path], cwd=workdir, timeout=5)
    if ls_out.strip():
        # format: "<mode> <type> <sha> <size>\t<name>"
        meta = ls_out.split("\t", 1)[0]
        parts = meta.split()
        if len(parts) >= 4:
            try:
                blob_size = int(parts[3])
                if blob_size > max_bytes:
                    raise GitFileTooLargeError("File too large")
            except ValueError:
                pass  # '-' for directories; fall through to read

    raw = await _run_git_raw(["show", f"{rev}:{path}"], cwd=workdir, timeout=5)
    size = len(raw)
    if size > max_bytes:
        raise GitFileTooLargeError("File too large")
    is_binary = b"\x00" in raw[:8192]
    if is_binary:
        content = base64.b64encode(raw).decode("ascii")
        encoding = "base64"
    else:
        content = raw.decode("utf-8", errors="replace")
        encoding = "utf-8"

    return {"content": content, "encoding": encoding, "size_bytes": size, "is_binary": is_binary}


async def restage_as_regular_files(
    workdir: Path, paths: list[str], *, auth_env: dict[str, str] | None = None
) -> None:
    """Stage written ``paths`` whose index entry is a symlink as regular files.

    With ``core.symlinks=false`` a symlink checks out as a plain file, and
    ``git add`` keeps the entry's symlink mode when that file is overwritten,
    so content written over it would be committed as a link. Removing those
    entries from the index and adding them again records them as files.
    """
    if not paths:
        return
    out = await _run_git(
        ["ls-files", "-s", "-z", "--"] + [f":(literal){path}" for path in paths],
        cwd=workdir,
        env=auth_env,
        timeout=5,
    )
    links = [
        record.split("\t", 1)[1]
        for record in out.split("\0")
        if record.startswith("120000 ") and "\t" in record
    ]
    if not links:
        return
    specs = [f":(literal){path}" for path in links]
    await _run_git(["rm", "--cached", "-q", "--"] + specs, cwd=workdir, env=auth_env, timeout=5)
    await _run_git(["add", "--"] + specs, cwd=workdir, env=auth_env, timeout=5)


async def write_files_and_push(
    workdir: Path,
    files: dict[str, bytes],
    message: str,
    branch: str,
    *,
    auth_env: dict[str, str] | None = None,
    delete_paths: list[str] | None = None,
) -> str:
    """Write and/or delete files in ``workdir``, commit, and push to ``origin``/``branch``.

    Rejects paths that are absolute, escape the workdir, name a directory to
    delete, or appear in both ``files`` and ``delete_paths``. A commit with
    nothing to commit is logged and skipped, but the push still runs. Returns
    the resulting HEAD SHA.
    """
    workdir_resolved = workdir.resolve()
    delete_set = set(delete_paths or [])
    overlap = delete_set.intersection(files.keys())
    if overlap:
        raise GitOperationError(
            "Paths cannot be both written and deleted in one operation: "
            + ", ".join(sorted(overlap))
        )

    # write files
    for rel, data in files.items():
        if Path(rel).is_absolute():
            raise GitOperationError(f"Refusing absolute path in file map: {rel}")
        p = workdir.joinpath(rel)
        if not p.resolve().is_relative_to(workdir_resolved):
            raise GitOperationError(f"Path traversal detected: {rel}")
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    deletes_to_stage: list[str] = []
    for rel in delete_paths or []:
        if Path(rel).is_absolute():
            raise GitOperationError(f"Refusing absolute path in delete map: {rel}")
        p = workdir.joinpath(rel)
        if not p.resolve().is_relative_to(workdir_resolved):
            raise GitOperationError(f"Path traversal detected: {rel}")
        if p.exists() or p.is_symlink():
            if p.is_dir() and not p.is_symlink():
                raise GitOperationError(f"Refusing to delete directory through file push: {rel}")
            p.unlink()
            deletes_to_stage.append(rel)

    # git add
    paths = [f":(literal){path}" for path in list(files.keys()) + deletes_to_stage]
    if paths:
        await _run_git(["add", "--"] + paths, cwd=workdir, env=auth_env, timeout=5)
    await restage_as_regular_files(workdir, list(files.keys()), auth_env=auth_env)
    # commit
    try:
        await _run_git(
            ["commit", "-m", message, "--author", "Hegemony <hegemony@noreply>"],
            cwd=workdir,
            env=auth_env,
            timeout=10,
        )
    except GitOperationError as e:
        # nothing to commit is not fatal
        if "nothing to commit" in str(e).lower():
            logger.info(
                "nothing_to_commit",
                extra={
                    "workdir": str(workdir),
                    "commit_message": message,
                    "error": str(e),
                },
            )
        else:
            raise

    # push
    await _run_git(["push", "origin", f"HEAD:{branch}"], cwd=workdir, env=auth_env, timeout=60)
    out = await _run_git(["rev-parse", "HEAD"], cwd=workdir, env=auth_env, timeout=5)
    return out.strip()
