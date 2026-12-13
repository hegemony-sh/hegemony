# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Live round trip through the platform registry: zot, the token endpoint, S3.

Every other registry test mocks something. This is the one place the real
pieces meet: zot with bearer authentication storing in an S3 bucket, a token
endpoint signing with the key zot verifies against (the API's route in a
deployment, ``registry_token_stub`` in CI), and a client that behaves like
the sandbox daemon: it follows zot's challenge to the token endpoint with its
Basic credential, then repeats the request with the bearer token. It runs
against a live stack and skips itself unless one is configured::

    HEGEMONY_TEST_REGISTRY_URL=http://127.0.0.1:32768 \\
    HEGEMONY_TEST_REGISTRY_TOKEN_ACME=acme-token \\
    HEGEMONY_TEST_REGISTRY_TOKEN_OTHER=other-token \\
    HEGEMONY_TEST_REGISTRY_TOKEN_ACME_BUILD=acme-build-token \\
    HEGEMONY_TEST_REGISTRY_PUBLIC_KEY_PATH=/tmp/registry-token-public.pem \\
    HEGEMONY_TEST_REGISTRY_TOKEN_KEY=<the stub's signing secret> \\
    HEGEMONY_TEST_REGISTRY_STATE_FILE=/tmp/registry-state.json \\
    uv run pytest tests/integration/test_registry_roundtrip.py

The CI job runs it twice: once to push, then again after zot was restarted
without its local metadata (``-k after_restart``), to prove the copy lives in
the bucket. The state file carries the pushed digest across the two runs.
With the public key at hand, the tests also read the tokens they were given
and check what each one granted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from hegemony_registry.services.container_images import ZotClient
from hegemony_registry.services.image_transfers import (
    LocalArchive,
    Progress,
    layout_export,
    push_archive,
    read_archive,
    stream_export,
)
from hegemony_registry.services.oci_archive import (
    DOCKER_MANIFEST_LIST,
    OCI_INDEX,
    OCI_LAYOUT_VERSION,
    digest_of,
)
from hegemony_registry.services.registry_tokens import REGISTRY_SERVICE, decode_token, signer_for

ENDPOINT = os.environ.get("HEGEMONY_TEST_REGISTRY_URL", "").rstrip("/")
TOKEN_ACME = os.environ.get("HEGEMONY_TEST_REGISTRY_TOKEN_ACME", "acme-token")
TOKEN_OTHER = os.environ.get("HEGEMONY_TEST_REGISTRY_TOKEN_OTHER", "other-token")
# A step that builds an image: the build scope (registry:build:acme).
TOKEN_ACME_BUILD = os.environ.get("HEGEMONY_TEST_REGISTRY_TOKEN_ACME_BUILD", "acme-build-token")
PUBLIC_KEY_PATH = os.environ.get("HEGEMONY_TEST_REGISTRY_PUBLIC_KEY_PATH", "")
# The signing key, for the API's own client: the Container Images pages sign
# themselves tokens for the paths no step is granted.
TOKEN_KEY = os.environ.get("HEGEMONY_TEST_REGISTRY_TOKEN_KEY", "")
STATE_FILE = os.environ.get("HEGEMONY_TEST_REGISTRY_STATE_FILE", "")

pytestmark = pytest.mark.skipif(
    not ENDPOINT, reason="HEGEMONY_TEST_REGISTRY_URL is not set; no live registry to test"
)

REPO = "orgs/acme/docker.io/library/alpine"
TAG = "3.20"
MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
# What the sandbox daemon pushes: Docker 28's default image store converts to
# Docker's own manifest format on push, which zot takes only in compat mode.
DOCKER_MANIFEST_TYPE = "application/vnd.docker.distribution.manifest.v2+json"

_CHALLENGE_PARAM = re.compile(r'(\w+)="([^"]*)"')


def _basic(token: str) -> str:
    return "Basic " + base64.b64encode(f"hegemony-run:{token}".encode()).decode()


def parse_bearer_challenge(header: str) -> dict[str, str] | None:
    """``Bearer realm="…",service="…",scope="…"`` as a dict, or None for another scheme."""
    scheme, _, rest = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return dict(_CHALLENGE_PARAM.findall(rest))


class DaemonLikeClient:
    """A registry client that does what the sandbox daemon does with a Basic login.

    A request goes out with the bearer token already held for its scope, or
    with none; a 401 whose challenge names a bearer realm sends the client to
    that realm with the Basic credential, the service and the scopes (the
    challenge's, plus any the caller adds, as the daemon adds a blob mount's
    source), and the request is repeated with the token. The final answer is
    returned as it is: a second 401 means the token did not cover the request.
    """

    def __init__(self, http: httpx.Client, credential: str) -> None:
        self._http = http
        self._credential = credential
        self._tokens: dict[str, str] = {}
        self.last_token: str | None = None
        self.token_requests: list[httpx.Response] = []

    def request(
        self, method: str, url: str, *, extra_scopes: tuple[str, ...] = (), **kw: Any
    ) -> httpx.Response:
        headers = dict(kw.pop("headers", {}) or {})
        key = self._key(method, url, extra_scopes)
        cached = self._tokens.get(key)
        if cached:
            headers["Authorization"] = f"Bearer {cached}"
        answer = self._http.request(method, url, headers=headers, **kw)
        if answer.status_code != 401 or cached:
            if answer.status_code == 401:
                # The held token was not enough (or expired): one more round.
                self._tokens.pop(key, None)
                headers.pop("Authorization", None)
                answer = self._http.request(method, url, headers=headers, **kw)
                if answer.status_code != 401:
                    return answer
            else:
                return answer
        challenge = parse_bearer_challenge(answer.headers.get("www-authenticate", ""))
        if challenge is None:
            return answer
        token = self._fetch_token(challenge, extra_scopes)
        if token is None:
            return answer
        self._tokens[key] = token
        headers["Authorization"] = f"Bearer {token}"
        return self._http.request(method, url, headers=headers, **kw)

    def _key(self, method: str, url: str, extra_scopes: tuple[str, ...]) -> str:
        # A token is held per path, method and the extra scopes asked with it:
        # a mount from another source needs its own token, not the last one.
        return f"{method} {url.split('?', 1)[0]} {' '.join(extra_scopes)}"

    def _fetch_token(self, challenge: dict[str, str], extra_scopes: tuple[str, ...]) -> str | None:
        params: list[tuple[str, str]] = [("service", challenge.get("service", ""))]
        for scope in (challenge.get("scope", ""), *extra_scopes):
            if scope:
                params.append(("scope", scope))
        answer = httpx.get(
            challenge["realm"],
            params=tuple(params),
            headers={"Authorization": _basic(self._credential)},
            timeout=30,
            trust_env=False,
        )
        self.token_requests.append(answer)
        if answer.status_code != 200:
            return None
        token = answer.json()["token"]
        self.last_token = token
        return token

    def get(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("GET", url, **kw)

    def head(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("HEAD", url, **kw)

    def post(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("POST", url, **kw)

    def put(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("PUT", url, **kw)

    def delete(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("DELETE", url, **kw)

    def last_access(self) -> dict[str, list[str]] | None:
        """What the last token granted, when the public key is at hand."""
        if not PUBLIC_KEY_PATH or self.last_token is None:
            return None
        claims = decode_token(self.last_token, Path(PUBLIC_KEY_PATH).read_bytes())
        return {entry["name"]: entry["actions"] for entry in claims["access"]}


@pytest.fixture
def http():
    with httpx.Client(base_url=ENDPOINT, timeout=30, trust_env=False) as session:
        yield session


@pytest.fixture
def acme(http: httpx.Client) -> DaemonLikeClient:
    return DaemonLikeClient(http, TOKEN_ACME)


@pytest.fixture
def other(http: httpx.Client) -> DaemonLikeClient:
    return DaemonLikeClient(http, TOKEN_OTHER)


@pytest.fixture
def acme_build(http: httpx.Client) -> DaemonLikeClient:
    return DaemonLikeClient(http, TOKEN_ACME_BUILD)


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _upload_blob(client: DaemonLikeClient, repo: str, data: bytes) -> str:
    start = client.post(f"/v2/{repo}/blobs/uploads/")
    assert start.status_code == 202, (start.status_code, start.text)
    digest = _digest(data)
    done = client.put(
        start.headers["location"],
        params={"digest": digest},
        content=data,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert done.status_code == 201, (done.status_code, done.text)
    return digest


def _push_image(
    client: DaemonLikeClient, repo: str, tags: list[str], *, docker_format: bool = False
) -> str:
    if docker_format:
        manifest_type = DOCKER_MANIFEST_TYPE
        config_type = "application/vnd.docker.container.image.v1+json"
        layer_type = "application/vnd.docker.image.rootfs.diff.tar.gzip"
    else:
        manifest_type = MANIFEST_TYPE
        config_type = "application/vnd.oci.image.config.v1+json"
        layer_type = "application/vnd.oci.image.layer.v1.tar+gzip"
    config = json.dumps(
        {
            "architecture": "amd64",
            "os": "linux",
            "config": {},
            "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "0" * 64]},
        }
    ).encode()
    layer = os.urandom(2048)
    config_digest = _upload_blob(client, repo, config)
    layer_digest = _upload_blob(client, repo, layer)
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": manifest_type,
            "config": {"mediaType": config_type, "digest": config_digest, "size": len(config)},
            "layers": [{"mediaType": layer_type, "digest": layer_digest, "size": len(layer)}],
        }
    ).encode()
    for tag in tags:
        put = client.put(
            f"/v2/{repo}/manifests/{tag}",
            content=manifest,
            headers={"Content-Type": manifest_type},
        )
        assert put.status_code == 201, (tag, put.status_code, put.text)
    return _digest(manifest)


def _state() -> dict:
    if not STATE_FILE or not Path(STATE_FILE).exists():
        return {}
    return json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))


def test_anonymous_clients_are_sent_to_the_token_endpoint(http: httpx.Client) -> None:
    """What the sandbox daemon sees first: a 401 naming the realm, the service and the scope."""
    answer = http.get("/v2/")
    assert answer.status_code == 401
    challenge = parse_bearer_challenge(answer.headers.get("www-authenticate", ""))
    assert challenge is not None, answer.headers.get("www-authenticate")
    assert challenge["service"] == REGISTRY_SERVICE
    assert challenge["realm"].endswith("/registry/token")
    assert challenge["scope"] == ""

    scoped = http.get(f"/v2/{REPO}/manifests/{TAG}")
    assert scoped.status_code == 401
    challenge = parse_bearer_challenge(scoped.headers.get("www-authenticate", ""))
    assert challenge is not None
    assert challenge["scope"] == f"repository:{REPO}:pull"

    # The token endpoint itself wants the Basic credential.
    realm = httpx.get(challenge["realm"], params={"service": REGISTRY_SERVICE}, trust_env=False)
    assert realm.status_code == 401
    assert realm.headers.get("www-authenticate") == 'Basic realm="hegemony-registry"'


def test_a_step_token_passes_the_version_check(acme: DaemonLikeClient) -> None:
    answer = acme.get("/v2/")
    assert answer.status_code == 200, (answer.status_code, answer.text)
    assert acme.last_token is not None, "the version check went through the token endpoint"
    assert acme.last_access() in (None, {})


def test_a_step_caches_an_image_under_its_organization(acme: DaemonLikeClient) -> None:
    """The copy's two tags: the human one and the key named after the upstream digest."""
    upstream_digest = _digest(b"what upstream served")
    key_tag = "sha256_" + upstream_digest.split(":", 1)[1]
    digest = _push_image(acme, REPO, [key_tag, TAG])
    # zot's challenge for a push names push alone (the Docker daemon asks for
    # pull,push; this client follows the challenge), so that is what the
    # token carries.
    assert acme.last_access() in (None, {REPO: ["push"]})

    for reference in (TAG, key_tag, digest):
        got = acme.get(f"/v2/{REPO}/manifests/{reference}", headers={"Accept": MANIFEST_TYPE})
        assert got.status_code == 200, (reference, got.status_code, got.text)
        assert got.headers.get("docker-content-digest") == digest
        head = acme.head(f"/v2/{REPO}/manifests/{reference}", headers={"Accept": MANIFEST_TYPE})
        assert head.status_code == 200

    tags = acme.get(f"/v2/{REPO}/tags/list")
    assert tags.status_code == 200
    assert {TAG, key_tag} <= set(tags.json()["tags"])

    if STATE_FILE:
        Path(STATE_FILE).write_text(
            json.dumps({"repo": REPO, "tag": TAG, "key_tag": key_tag, "digest": digest}),
            encoding="utf-8",
        )


def test_a_docker_format_copy_is_stored_as_the_sandbox_daemon_pushes_it(
    acme: DaemonLikeClient,
) -> None:
    """The copies steps store arrive as Docker-format manifests, not OCI ones."""
    repo = "orgs/acme/docker.io/library/busybox"
    digest = _push_image(acme, repo, ["1.36"], docker_format=True)

    for reference in ("1.36", digest):
        got = acme.get(
            f"/v2/{repo}/manifests/{reference}", headers={"Accept": DOCKER_MANIFEST_TYPE}
        )
        assert got.status_code == 200, (reference, got.status_code, got.text)
        assert got.headers.get("docker-content-digest") == digest
        assert json.loads(got.content)["mediaType"] == DOCKER_MANIFEST_TYPE


def test_another_organization_cannot_read_or_write_the_copy(other: DaemonLikeClient) -> None:
    """The token endpoint grants the other organization nothing on this path, and
    zot refuses the request with a fresh challenge: 401 is the registry's "no"."""
    read = other.get(f"/v2/{REPO}/manifests/{TAG}")
    assert read.status_code == 401, (read.status_code, read.text)
    assert other.last_access() in (None, {})
    listed = other.get(f"/v2/{REPO}/tags/list")
    assert listed.status_code == 401
    write = other.post(f"/v2/{REPO}/blobs/uploads/")
    assert write.status_code == 401
    overwrite = other.put(
        f"/v2/{REPO}/manifests/{TAG}", content=b"{}", headers={"Content-Type": MANIFEST_TYPE}
    )
    assert overwrite.status_code == 401
    assert all(answer.status_code == 200 for answer in other.token_requests), (
        "the token endpoint answers a live credential with a token, however empty"
    )


def test_the_decision_is_the_token_endpoints_not_zots(acme: DaemonLikeClient) -> None:
    """What the token leaves out, zot refuses; what it grants, zot answers for real."""
    catalog = acme.get("/v2/_catalog")
    assert catalog.status_code == 401, (catalog.status_code, catalog.text)
    assert acme.last_access() in (None, {})
    missing = acme.get(
        "/v2/global/docker.io/library/alpine/manifests/3.20", headers={"Accept": MANIFEST_TYPE}
    )
    assert missing.status_code == 404, (missing.status_code, missing.text)
    assert acme.last_access() in (None, {"global/docker.io/library/alpine": ["pull"]})
    # Pushing outside the cache paths, even in the own namespace, is refused.
    own_image = acme.post("/v2/orgs/acme/tools/net/blobs/uploads/")
    assert own_image.status_code == 401
    assert acme.last_access() in (None, {})
    # Deleting a copy is not a step's job.
    delete = acme.delete(f"/v2/{REPO}/manifests/{TAG}")
    assert delete.status_code == 401
    assert acme.last_access() in (None, {})


def test_a_build_step_pushes_under_its_organizations_own_names(
    acme_build: DaemonLikeClient, other: DaemonLikeClient
) -> None:
    """The build scope: the image lands at orgs/acme/<name>, as the sandbox daemon
    pushes a built image (Docker format), and stays the organization's alone."""
    repo = "orgs/acme/tools/netbox-sync"
    digest = _push_image(acme_build, repo, ["run-1a2b3c4d", "latest"], docker_format=True)
    assert acme_build.last_access() in (None, {repo: ["push"]})
    for reference in ("run-1a2b3c4d", "latest", digest):
        got = acme_build.get(
            f"/v2/{repo}/manifests/{reference}", headers={"Accept": DOCKER_MANIFEST_TYPE}
        )
        assert got.status_code == 200, (reference, got.status_code, got.text)
        assert got.headers.get("docker-content-digest") == digest

    # Another organization neither reads nor overwrites it. Each request runs
    # before its assert, so it is made even where asserts are stripped.
    other_read = other.get(f"/v2/{repo}/manifests/latest")
    other_write = other.post(f"/v2/{repo}/blobs/uploads/")
    assert other_read.status_code == 401
    assert other_write.status_code == 401
    # The build scope reaches no further: not another organization, not global,
    # never a delete, never the catalog.
    foreign_push = acme_build.post("/v2/orgs/other/tools/x/blobs/uploads/")
    global_push = acme_build.post("/v2/global/base/blobs/uploads/")
    delete_latest = acme_build.delete(f"/v2/{repo}/manifests/latest")
    catalog = acme_build.get("/v2/_catalog")
    assert foreign_push.status_code == 401
    assert global_push.status_code == 401
    assert delete_latest.status_code == 401
    assert catalog.status_code == 401


def test_a_blob_mount_never_copies_from_a_repository_the_step_may_not_read(
    acme: DaemonLikeClient,
) -> None:
    """The daemon asks for pull on the mount's source next to push on the target;
    the token endpoint leaves a foreign source out, and zot mounts only from a
    repository the token reads. Either way the answer is an upload session (202),
    never a mounted blob (201), and the request itself was allowed."""
    digest = _digest(b"some layer")
    foreign = acme.post(
        f"/v2/{REPO}/blobs/uploads/",
        params={"mount": digest, "from": "orgs/other/docker.io/library/alpine"},
        extra_scopes=("repository:orgs/other/docker.io/library/alpine:pull",),
    )
    assert foreign.status_code == 202, (foreign.status_code, foreign.text)
    assert acme.last_access() in (None, {REPO: ["push"]})
    readable = acme.post(
        f"/v2/{REPO}/blobs/uploads/",
        params={"mount": digest, "from": "global/docker.io/library/alpine"},
        extra_scopes=("repository:global/docker.io/library/alpine:pull",),
    )
    # zot has no such blob to mount, so it starts a plain upload instead: the
    # request got through with both grants.
    assert readable.status_code in (201, 202), (readable.status_code, readable.text)
    assert acme.last_access() in (
        None,
        {REPO: ["push"], "global/docker.io/library/alpine": ["pull"]},
    )


@pytest.mark.skipif(not TOKEN_KEY, reason="HEGEMONY_TEST_REGISTRY_TOKEN_KEY is not set")
async def test_the_api_reads_and_deletes_with_its_own_tokens(acme: DaemonLikeClient) -> None:
    """The Container Images pages' client against the pinned zot: the search
    extension (a POST, so the empty-name scope must carry push, and it answers
    only for the repositories the token names, which the client takes from the
    catalog) and a delete, the two things no step token ever gets."""
    client = ZotClient(ENDPOINT, signer=signer_for(TOKEN_KEY))
    names = {repo.name for repo in await client.list_repositories()}
    assert REPO in names, names
    detail = await client.repository(REPO)
    assert detail is not None
    assert TAG in {tag.tag for tag in detail.tags}

    busybox = "orgs/acme/docker.io/library/busybox"
    assert busybox in names
    assert await client.delete_reference(busybox, "1.36") is True
    gone = acme.get(f"/v2/{busybox}/manifests/1.36", headers={"Accept": DOCKER_MANIFEST_TYPE})
    assert gone.status_code == 404, (gone.status_code, gone.text)
    assert await client.delete_reference(busybox, "1.36") is False


async def _export_bytes(client: ZotClient, name: str, tag: str) -> tuple[bytes, str]:
    export = await layout_export(client, name, tag)
    assert export is not None, f"{name}:{tag} is not in the registry"
    data = b"".join([chunk async for chunk in stream_export(client, name, export)])
    assert len(data) == export.size
    return data, export.plan.root.descriptor.digest


async def _import_bytes(client: ZotClient, path: Path, data: bytes, name: str, tag: str) -> str:
    path.write_bytes(data)
    source = LocalArchive(path=path, size=len(data))
    progress = Progress()
    await push_archive(client, name, tag, source, read_archive(source, tag), progress)
    assert progress.blobs_done == progress.blobs_total
    assert progress.digest is not None
    return progress.digest


@pytest.mark.skipif(not TOKEN_KEY, reason="HEGEMONY_TEST_REGISTRY_TOKEN_KEY is not set")
async def test_an_exported_image_imports_under_another_name(
    acme: DaemonLikeClient, tmp_path: Path
) -> None:
    """Image export and import with the API's own client against the pinned zot: the
    cached copy streams out as an OCI layout archive and goes back in, blob by blob
    with monolithic uploads, under a name of the organization's own; the step's
    token then pulls the same manifest from there."""
    client = ZotClient(ENDPOINT, signer=signer_for(TOKEN_KEY))
    data, digest = await _export_bytes(client, REPO, TAG)

    target = "orgs/acme/imported/alpine"
    assert await _import_bytes(client, tmp_path / "alpine.tar", data, target, TAG) == digest
    got = acme.get(f"/v2/{target}/manifests/{TAG}", headers={"Accept": MANIFEST_TYPE})
    assert got.status_code == 200, (got.status_code, got.text)
    assert got.headers.get("docker-content-digest") == digest
    # The same archive again: every blob is already there, nothing is uploaded twice.
    assert await _import_bytes(client, tmp_path / "again.tar", data, target, "again") == digest


def _layout_tar(root_type: str, manifest_type: str, config_type: str, layer_type: str) -> bytes:
    """An archive of a two-platform index, as `docker save` or skopeo would write one."""
    import io
    import tarfile

    blobs: dict[str, bytes] = {}
    entries = []
    for arch in ("amd64", "arm64"):
        config = json.dumps(
            {"architecture": arch, "os": "linux", "rootfs": {"type": "layers", "diff_ids": []}}
        ).encode()
        layer = os.urandom(1024)
        manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": manifest_type,
                "config": {
                    "mediaType": config_type,
                    "digest": digest_of(config),
                    "size": len(config),
                },
                "layers": [
                    {"mediaType": layer_type, "digest": digest_of(layer), "size": len(layer)}
                ],
            }
        ).encode()
        for blob in (config, layer, manifest):
            blobs[digest_of(blob)] = blob
        entries.append(
            {
                "mediaType": manifest_type,
                "digest": digest_of(manifest),
                "size": len(manifest),
                "platform": {"os": "linux", "architecture": arch},
            }
        )
    index = json.dumps({"schemaVersion": 2, "mediaType": root_type, "manifests": entries}).encode()
    blobs[digest_of(index)] = index
    files = {
        "oci-layout": json.dumps({"imageLayoutVersion": OCI_LAYOUT_VERSION}).encode(),
        "index.json": json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [
                    {"mediaType": root_type, "digest": digest_of(index), "size": len(index)}
                ],
            }
        ).encode(),
        **{f"blobs/sha256/{digest.split(':')[1]}": blob for digest, blob in blobs.items()},
    }
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return out.getvalue()


@pytest.mark.skipif(not TOKEN_KEY, reason="HEGEMONY_TEST_REGISTRY_TOKEN_KEY is not set")
@pytest.mark.parametrize(
    ("root_type", "manifest_type", "config_type", "layer_type"),
    [
        (
            OCI_INDEX,
            MANIFEST_TYPE,
            "application/vnd.oci.image.config.v1+json",
            "application/vnd.oci.image.layer.v1.tar+gzip",
        ),
        (
            DOCKER_MANIFEST_LIST,
            DOCKER_MANIFEST_TYPE,
            "application/vnd.docker.container.image.v1+json",
            "application/vnd.docker.image.rootfs.diff.tar.gzip",
        ),
    ],
    ids=["oci-index", "docker-manifest-list"],
)
async def test_a_multi_platform_image_imports_and_exports_whole(
    tmp_path: Path, root_type: str, manifest_type: str, config_type: str, layer_type: str
) -> None:
    """An index's platform manifests go in before the index, in the OCI and the Docker
    format (zot takes the latter in docker2s2 compat), and the export gives back the
    same index with both platforms."""
    client = ZotClient(ENDPOINT, signer=signer_for(TOKEN_KEY))
    name = f"global/tools/multi-{'oci' if root_type == OCI_INDEX else 'docker'}"
    data = _layout_tar(root_type, manifest_type, config_type, layer_type)
    digest = await _import_bytes(client, tmp_path / "multi.tar", data, name, "1")
    served = await client.get_manifest(name, "1")
    assert served is not None and served.digest == digest
    exported, exported_digest = await _export_bytes(client, name, "1")
    assert exported_digest == digest
    again = await _import_bytes(client, tmp_path / "back.tar", exported, f"{name}-copy", "1")
    assert again == digest


def test_after_restart_the_copy_is_still_served(acme: DaemonLikeClient) -> None:
    """zot's local metadata is a cache; the bucket is the store."""
    state = _state()
    if not state:
        pytest.fail("no state file from the first pass; run the push tests before this one")
    got = acme.get(
        f"/v2/{state['repo']}/manifests/{state['tag']}", headers={"Accept": MANIFEST_TYPE}
    )
    assert got.status_code == 200, (got.status_code, got.text)
    assert got.headers.get("docker-content-digest") == state["digest"]
    tags = acme.get(f"/v2/{state['repo']}/tags/list")
    assert tags.status_code == 200
    assert {state["tag"], state["key_tag"]} <= set(tags.json()["tags"])
