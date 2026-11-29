# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Per-step Docker configuration: the run organization's registry logins.

A container step whose image lives in a registry that needs a login (ghcr.io,
Docker Hub, a company registry) pulls with the credentials its organization
stored as *registry credentials*. The worker, not the flow, supplies them:
before a container-backed step runs, it fetches the organization's rows from
the internal API (secret references only), resolves each reference in the
run's organization namespace, and writes a private ``config.json`` the
container runner points ``DOCKER_CONFIG`` at. Docker picks the entry by image
host, so every host the organization has a login for is written, whichever
image the step ends up pulling.

The directory lives for one step: it is created before the handler runs and
removed when the step ends. Resolved values are registered for redaction in
both the forms they can leak in: the password itself, and the base64
``user:password`` string that ``config.json`` and the Engine API's
``X-Registry-Auth`` header carry.

The same file carries the logins the step's *access* brings. Before a
container step runs, the worker asks the API what the step gets
(``POST /internal/runs/{run_id}/step-access``): every enabled extension that
grants step access (the platform registry's among them) answers with
logins, a registry that keeps copies of the images the step pulls (served to
the runner as its ``ImageCache`` through :func:`current_step_image_cache`),
and, for a step that builds an image, where the image goes. When the step
ends each grant is handed back and revoked. No extension code runs here: the
worker only applies what the API answered.

A step that builds an image (a handler declaring ``builds_images``,
``container.build``) gets the build target a provider granted, with the
network its build gets (:func:`current_step_build_network`, decided from the
step's egress policy), as the runner's ``ImageBuild``. With no provider
granting one the step still builds: the ``ImageBuild`` then names the
organization's namespace with ``push`` off, so the image stays in the sandbox
daemon unless the step names another registry, which the step may push to
only under an open egress policy. When a provider failed, the step gets no
build target and fails saying it cannot push, rather than building somewhere
unplanned.
"""

from __future__ import annotations

import base64
import contextvars
import dataclasses
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from packages.core.settings import get_settings

from ..api_utils import _get_with_transient_retries, get_internal_headers_async
from ..secret_registry import register_step_secrets

logger = logging.getLogger(__name__)

#: The key under which the Docker daemon looks up Docker Hub credentials; the
#: platform stores Docker Hub rows as host ``docker.io``.
DOCKER_HUB_AUTH_KEY = "https://index.docker.io/v1/"

# Channel from the step dispatch (which prepares the directory) to
# WorkerHandlerServices.container_runtime() (which the handler calls with no
# arguments). Empty = no directory, the runner inherits the worker's own
# Docker configuration as before.
_step_docker_config_dir: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hegemony_step_docker_config_dir", default=""
)


def current_step_docker_config_dir() -> str:
    """The Docker configuration directory prepared for the step currently executing."""
    return _step_docker_config_dir.get()


def set_step_docker_config_dir(path: str) -> contextvars.Token:
    """Bind the prepared directory; returns the token to reset."""
    return _step_docker_config_dir.set(path)


def reset_step_docker_config_dir(token: contextvars.Token) -> None:
    """Clear the binding set by :func:`set_step_docker_config_dir`."""
    _step_docker_config_dir.reset(token)


@dataclass(frozen=True, slots=True)
class ImageCacheGrant:
    """A registry that keeps copies of the images the step pulls, as a provider granted it."""

    # Host name image references use, and the base URL the worker reaches the
    # registry's HTTP API at.
    registry: str
    api_url: str
    # The step's own namespace and the read-only ones consulted after it.
    namespace: str
    read_namespaces: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImageBuildGrant:
    """Where an image the step builds goes, as a provider granted it."""

    registry: str
    namespace: str
    # Pushed there, or kept in the sandbox daemon under that name.
    push: bool


@dataclass(frozen=True, slots=True)
class StepGrant:
    """One provider's grant, revoked through its handle when the step ends."""

    provider: str
    handle: str


@dataclass(frozen=True, slots=True)
class StepDockerConfig:
    """What :func:`prepare_step_docker_config` set up for one step."""

    # The ``DOCKER_CONFIG`` directory, or None when nothing had to be written.
    path: str | None
    # What the step's access providers granted, to revoke when it ends.
    grants: tuple[StepGrant, ...] = ()
    # The image cache and build target they granted (the first of each).
    image_cache: ImageCacheGrant | None = None
    image_build: ImageBuildGrant | None = None
    # Whether some access is missing: the step's access could not be fetched,
    # or a provider failed. A building step then gets no build target.
    access_failed: bool = False


_step_access: contextvars.ContextVar[StepDockerConfig | None] = contextvars.ContextVar(
    "hegemony_step_access", default=None
)


def current_step_image_cache() -> ImageCacheGrant | None:
    """The image cache granted to the step currently executing, if any."""
    config = _step_access.get()
    return config.image_cache if config is not None else None


def current_step_image_build() -> ImageBuildGrant | None:
    """The build target granted to the step currently executing, if any."""
    config = _step_access.get()
    return config.image_build if config is not None else None


def current_step_access_failed() -> bool:
    """Whether some access of the step currently executing is missing."""
    config = _step_access.get()
    return config.access_failed if config is not None else False


def set_step_access(config: StepDockerConfig | None) -> contextvars.Token:
    """Bind what the step was granted; returns the token to reset."""
    return _step_access.set(config)


def reset_step_access(token: contextvars.Token) -> None:
    """Clear the binding set by :func:`set_step_access`."""
    _step_access.reset(token)


#: The repository prefix of an organization's images in the platform registry,
#: ``orgs/<slug>``: the registry extension's ``ORG_NAMESPACE_ROOT``, which the
#: registry's build target carries when it runs. Without one the worker names
#: the namespace itself, so a build kept in the sandbox has the name it would
#: have there.
ORG_NAMESPACE_ROOT = "orgs"


def org_image_namespace(slug: str) -> str:
    """The repository prefix of an organization's images (``orgs/acme``)."""
    return f"{ORG_NAMESPACE_ROOT}/{slug}"


# Whether the step currently executing builds an image (its handler declares
# ``builds_images``): such a step gets an ``ImageBuild`` with or without a
# platform registry.
_step_builds_images: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hegemony_step_builds_images", default=False
)


def current_step_builds_images() -> bool:
    """Whether the step currently executing builds an image (False unless bound)."""
    return _step_builds_images.get()


def set_step_builds_images(builds: bool) -> contextvars.Token:
    """Bind whether the step builds an image; returns the token to reset."""
    return _step_builds_images.set(builds)


def reset_step_builds_images(token: contextvars.Token) -> None:
    """Clear the binding set by :func:`set_step_builds_images`."""
    _step_builds_images.reset(token)


#: The network an image build's RUN instructions get (the SDK's
#: ``BUILD_NETWORK_*`` values): ``default`` only when the step's egress
#: policy is open, ``none`` otherwise, and ``none`` when nothing was bound.
BUILD_NETWORK_DEFAULT = "default"
BUILD_NETWORK_NONE = "none"

_step_build_network: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hegemony_step_build_network", default=BUILD_NETWORK_NONE
)


def current_step_build_network() -> str:
    """The network the build of the step currently executing gets (``none`` unless bound)."""
    return _step_build_network.get()


def set_step_build_network(network: str) -> contextvars.Token:
    """Bind the step's build network; returns the token to reset."""
    return _step_build_network.set(network)


def reset_step_build_network(token: contextvars.Token) -> None:
    """Clear the binding set by :func:`set_step_build_network`."""
    _step_build_network.reset(token)


def image_build_settings(
    *,
    builds: bool,
    granted: ImageBuildGrant | None,
    access_failed: bool,
    network: str,
    registry_host: str,
    org_slug: str | None,
) -> dict[str, Any] | None:
    """What a building step's ``ImageBuild`` says, as keyword arguments, or None for none.

    The build target a provider granted (the platform registry's push target
    under the organization's namespace). When some access is missing, none,
    even with a target granted: the provider that failed may be the one whose
    target counts, so the step fails saying it cannot push rather than
    building somewhere unplanned. With no provider granting one, the
    organization's namespace under the registry's host name with ``push`` off,
    so an image named without a registry stays in the sandbox daemon under the
    name it would have in the registry. Either way the step may push to
    another registry only when its egress policy is open (``external_push``):
    the sandbox daemon pushes outside the policy the step's containers are
    held to, as it gives the build's RUN instructions the network only then.
    """
    if not builds or access_failed:
        return None
    external_push = network == BUILD_NETWORK_DEFAULT
    if granted is not None:
        return {
            "registry": granted.registry,
            "namespace": granted.namespace,
            "network": network,
            "push": granted.push,
            "external_push": external_push,
        }
    host = registry_host.strip()
    if not org_slug or not host:
        return None
    return {
        "registry": host,
        "namespace": org_image_namespace(org_slug),
        "network": network,
        "push": False,
        "external_push": external_push,
    }


def auth_key_for_host(host: str) -> str:
    """The ``auths`` key Docker matches ``host`` against."""
    return DOCKER_HUB_AUTH_KEY if host == "docker.io" else host


def basic_auth_token(username: str, password: str) -> str:
    """The base64 ``user:password`` form Docker stores and sends."""
    return base64.b64encode(f"{username}:{password}".encode()).decode("ascii")


def render_docker_config(entries: list[tuple[str, str]]) -> dict[str, Any]:
    """Build a ``config.json`` document from ``(auths key, base64 token)`` pairs.

    Standard-base64 ``auth`` entries only: the runner's Engine API path
    decodes exactly that, and the ``docker`` CLI fallback reads it too. No
    ``credsStore``/``credHelpers`` — a helper binary is not installed, and the
    header builder treats such entries as anonymous.
    """
    return {"auths": {key: {"auth": token} for key, token in entries}}


async def fetch_run_registry_credentials(run_id: str) -> list[dict[str, Any]]:
    """Fetch the run organization's registry credentials (references, never values)."""
    if not run_id or not run_id.strip():
        return []
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}/registry-credentials",
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    return data if isinstance(data, list) else []


async def open_step_access(
    run_id: str, step_id: str, ttl_seconds: int, *, builds_images: bool = False
) -> dict[str, Any]:
    """Ask the internal API what a container step gets: ``{"grants": [...], "problems": [...]}``."""
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    body: dict[str, Any] = {
        "step_id": step_id,
        "ttl_seconds": ttl_seconds,
        "builds_images": builds_images,
    }
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await client.post(
            f"/internal/runs/{run_id}/step-access",
            json=body,
            headers=await get_internal_headers_async(),
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("step access answer is not an object")
    return data


async def close_step_access(run_id: str, grant: StepGrant) -> None:
    """Revoke one grant of the step; never raises (the run's end revokes the registry's too)."""
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    extra = {"run_id": run_id, "provider": grant.provider}
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            resp = await client.delete(
                f"/internal/runs/{run_id}/step-access/{quote(grant.provider, safe='')}",
                params={"handle": grant.handle},
                headers=await get_internal_headers_async(),
                timeout=15,
            )
        if not resp.is_success:
            logger.warning(
                "Could not revoke the step's access early",
                extra={**extra, "status": resp.status_code},
            )
    except Exception as exc:
        logger.warning(
            "Could not revoke the step's access early",
            extra={**extra, "error": type(exc).__name__},
        )


def _access_consequence(builds_images: bool) -> str:
    return (
        "this step cannot push the image it builds"
        if builds_images
        else "this step runs without it (images are pulled from their own registries "
        "without caching)"
    )


def _write_private_config(entries: list[tuple[str, str]]) -> str:
    """Write the configuration into a fresh directory only this process can read.

    A directory that was created but could not be filled is removed before
    the error propagates, so a failure never leaves a half-written
    credential file behind.
    """
    path = tempfile.mkdtemp(prefix="hegemony-docker-config-")
    try:
        # Semgrep FP: 0o700 on a directory is owner-only, the strictest useful mode.
        os.chmod(path, 0o700)  # nosemgrep: insecure-file-permissions
        document = json.dumps(render_docker_config(entries), indent=2)
        fd = os.open(os.path.join(path, "config.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(document)
    except Exception:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return path


async def prepare_step_docker_config(
    run_id: str,
    *,
    step_id: str = "",
    ttl_seconds: int = 3600,
    emit: Callable[..., Awaitable[Any]] | None = None,
    build: bool = False,
) -> StepDockerConfig | None:
    """Prepare the step's ``DOCKER_CONFIG`` directory; ``None`` when there is nothing to write.

    Two kinds of login go in: the organization's registry credentials, and,
    when ``step_id`` is given, the logins of the step's access (the platform
    registry's token, an extension's grants; ``ttl_seconds`` long at most, and
    revoked when the step ends). With ``build`` the access is asked for a step
    that builds an image, which gets a build target only if a provider grants
    one. Never fails the step: a credential whose reference does not resolve
    is skipped with a warning event naming the host (the pull then fails only
    if it needed that login), an API error leaves every pull anonymous, and
    access that cannot be fetched, or that a provider cannot grant, leaves the
    step without it: pulling from the images' own registries without caching,
    and, for a building step, failing because it cannot push. Callers end the
    result with :func:`end_step_docker_config` when the step ends.
    """
    rows: list[dict[str, Any]] = []
    try:
        rows = await fetch_run_registry_credentials(run_id)
    except Exception as exc:
        logger.warning(
            "Registry credentials unavailable for this step; image pulls run anonymously",
            extra={"run_id": run_id, "error": type(exc).__name__},
        )
        if emit is not None:
            await emit(
                "Registry credentials could not be fetched "
                f"({type(exc).__name__}); image pulls run without a login"
            )

    from ..template_resolver import resolve_template_ref

    entries: list[tuple[str, str]] = []
    for row in rows:
        host = str(row.get("host") or "").strip().lower()
        username = str(row.get("username") or "")
        ref = str(row.get("password_ref") or "")
        if not host or not username or not ref:
            continue
        try:
            value = await resolve_template_ref(ref, source=f"registry_credential:{host}")
        except Exception as exc:
            value = None
            logger.warning(
                "Registry credential reference did not resolve; that host pulls anonymously",
                extra={"run_id": run_id, "host": host, "error": type(exc).__name__},
            )
        if not value:
            if emit is not None:
                await emit(
                    f"Registry credential for {host} could not be resolved; "
                    "pulls from it run without a login"
                )
            continue
        token = basic_auth_token(username, value)
        register_step_secrets(value, token)
        entries.append((auth_key_for_host(host), token))

    grants: list[StepGrant] = []
    image_cache: ImageCacheGrant | None = None
    image_build: ImageBuildGrant | None = None
    access_failed = False
    # Which provider speaks for each registry host: the first, in the order
    # the API answers (extension id order), whose grant names it. A later
    # grant naming the same host is left out for that host, its login and
    # its cache or build target alike, so a target is never paired with
    # another provider's credentials.
    host_owners: dict[str, str] = {}
    if step_id:
        try:
            answer = await open_step_access(run_id, step_id, ttl_seconds, builds_images=build)
        except Exception as exc:
            answer = {"grants": [], "problems": []}
            access_failed = True
            logger.warning(
                "The step's access could not be fetched; it runs without it",
                extra={"run_id": run_id, "step_id": step_id, "error": type(exc).__name__},
            )
            if emit is not None:
                await emit(
                    f"The step's access could not be fetched ({type(exc).__name__}); "
                    + _access_consequence(build)
                )
        for problem in answer.get("problems") or []:
            access_failed = True
            message = str(problem.get("message") or "A provider could not grant access")
            logger.warning(
                "A provider could not grant the step access",
                extra={"run_id": run_id, "step_id": step_id, "provider": problem.get("provider")},
            )
            if emit is not None:
                await emit(f"{message}; {_access_consequence(build)}")
        for item in answer.get("grants") or []:
            try:
                grant = StepGrant(provider=str(item["provider"]), handle=str(item["handle"]))
                logins = [
                    (str(login["registry"]), str(login["username"]), str(login["password"]))
                    for login in item.get("logins") or []
                ]
                cache = item.get("image_cache")
                cache_grant = (
                    ImageCacheGrant(
                        registry=str(cache["registry"]),
                        api_url=str(cache["api_url"]).rstrip("/"),
                        namespace=str(cache["namespace"]),
                        read_namespaces=tuple(str(n) for n in cache.get("read_namespaces") or []),
                    )
                    if cache
                    else None
                )
                target = item.get("image_build")
                build_grant = (
                    ImageBuildGrant(
                        registry=str(target["registry"]),
                        namespace=str(target["namespace"]),
                        push=target.get("push") is True,
                    )
                    if target
                    else None
                )
            except (KeyError, TypeError, AttributeError) as exc:
                access_failed = True
                logger.warning(
                    "A step access grant could not be read; the step runs without it",
                    extra={"run_id": run_id, "step_id": step_id, "error": type(exc).__name__},
                )
                if emit is not None:
                    await emit(
                        f"A grant of the step's access could not be read ({type(exc).__name__}); "
                        + _access_consequence(build)
                    )
                continue
            grants.append(grant)
            named = [auth_key_for_host(registry.strip().lower()) for registry, _, _ in logins]
            if cache_grant is not None:
                named.append(auth_key_for_host(cache_grant.registry.strip().lower()))
            if build_grant is not None and build:
                named.append(auth_key_for_host(build_grant.registry.strip().lower()))
            for key in dict.fromkeys(named):
                owner = host_owners.setdefault(key, grant.provider)
                if owner == grant.provider:
                    continue
                logger.warning(
                    "Two providers grant access to one registry host; the first one's is used",
                    extra={
                        "run_id": run_id,
                        "host": key,
                        "used": owner,
                        "left_out": grant.provider,
                    },
                )
                if emit is not None:
                    await emit(
                        f"{grant.provider} also grants access to {key}, which {owner} already "
                        f"does; the step uses {owner}'s access there"
                    )

            def owned(registry: str, provider: str = grant.provider) -> bool:
                return host_owners[auth_key_for_host(registry.strip().lower())] == provider

            for registry, username, password in logins:
                # The plaintext goes into the step's config.json like the
                # organization's registry logins above: Docker reads credentials
                # from that file and nothing else, so the file is the step's,
                # mode 0600 in a 0700 directory, removed when the step ends, and
                # the grant is revoked then. It is registered for redaction
                # first, a login left out for its host included.
                token = basic_auth_token(username, password)
                register_step_secrets(password, token)
                if not owned(registry):
                    continue
                entries.append((auth_key_for_host(registry.strip().lower()), token))
            if cache_grant is not None and image_cache is None and owned(cache_grant.registry):
                image_cache = cache_grant
            # Only for a step that builds: a target the API sent anyway is ignored.
            if build_grant is not None and build and image_build is None:
                if owned(build_grant.registry):
                    image_build = build_grant
                else:
                    # Its target is another provider's host: building there
                    # with neither login would fail at the push, so the step
                    # is told its access is missing instead.
                    access_failed = True

    result = StepDockerConfig(
        path=None,
        grants=tuple(grants),
        image_cache=image_cache,
        image_build=image_build,
        access_failed=access_failed,
    )
    if not entries:
        return result if grants or access_failed else None
    try:
        path = _write_private_config(entries)
    except OSError as exc:
        # A full or read-only temp filesystem must not fail the step: the
        # pulls run anonymously, as they would without credentials.
        logger.warning(
            "Could not write the step's Docker configuration; image pulls run anonymously",
            extra={"run_id": run_id, "error": type(exc).__name__},
        )
        if emit is not None:
            await emit(
                "Registry credentials could not be written for this step "
                f"({type(exc).__name__}); image pulls run without a login"
            )
        # Without the file the grants' logins are useless: hand them back,
        # and say the access is missing.
        for item in grants:
            await close_step_access(run_id, item)
        if grants or access_failed:
            return StepDockerConfig(path=None, access_failed=True)
        return None
    logger.info(
        "Prepared the step's Docker configuration",
        extra={
            "run_id": run_id,
            "registry_hosts": len(entries),
            "access_providers": [item.provider for item in grants],
        },
    )
    return dataclasses.replace(result, path=path)


def remove_step_docker_config(path: str | None) -> None:
    """Delete a ``DOCKER_CONFIG`` directory this module wrote; never raises."""
    if not path:
        return
    shutil.rmtree(path, ignore_errors=True)


async def end_step_docker_config(config: StepDockerConfig | None, *, run_id: str = "") -> None:
    """Undo :func:`prepare_step_docker_config` when the step ends: revoke the grants, remove the directory.

    Never raises: a revoke that fails is logged (the run's end revokes the
    registry's token anyway), and the directory is removed regardless.
    """
    if config is None:
        return
    if run_id:
        for grant in config.grants:
            await close_step_access(run_id, grant)
    remove_step_docker_config(config.path)
