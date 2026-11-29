# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Image import and export through the API, against a fake zot.

The fake registry speaks the distribution API the transfers use (blob
uploads, blob and manifest reads, manifest puts) and checks every request's
bearer token for the action its method needs, as zot does. What is checked
is the API's work: who may import and download where, which names are
refused, that a job pushes what the uploaded archive holds (skipping what the
registry has), that a download is the whole image, the audit entries each
leaves, and that interrupted imports end failed.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import tarfile
import uuid
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.models import AuditLog, PersonalAccessToken
from apps.api.services import api_tokens as pat_svc
from hegemony_registry.models import ImageTransfer
from hegemony_registry.permissions import CONTAINER_IMAGE
from hegemony_registry.routers import images as images_router
from hegemony_registry.services import image_transfers as transfers, oci_archive
from hegemony_registry.services.container_images import RegistryBackendError, ZotClient
from hegemony_registry.services.oci_archive import (
    OCI_INDEX,
    OCI_MANIFEST,
    Descriptor,
    ManifestNode,
    digest_of,
    read_layout,
)
from hegemony_registry.services.registry_tokens import decode_token, signer_for
from packages.core import get_settings
from packages.core.enums import AuditOutcome
from tests.api.registry_extension import (
    assert_page_reads_the_answer,
    enable_registry,
    set_registry_settings,
)
from tests.api.test_image_archive import _image, _index, _layout_files, _tar

BACKEND = "http://zot.test:5000"
TOKEN_KEY = "transfers-test-registry-token-key-0123456789abcdef"
SIGNER = signer_for(TOKEN_KEY)
NET = "orgs/default/tools/net"


class FakeRegistry:
    """zot's distribution API, from dicts, with its bearer token check."""

    def __init__(self) -> None:
        self.blobs: dict[str, dict[str, bytes]] = {}
        self.manifests: dict[str, dict[str, tuple[str, bytes]]] = {}
        self.uploads: dict[str, str] = {}
        self.puts: list[tuple[str, str]] = []
        self.blob_uploads: list[tuple[str, str]] = []
        self.refuse_manifests = False
        self.hold_uploads: asyncio.Event | None = None

    def _access(self, request: httpx.Request) -> dict[str, list[str]]:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme != "Bearer":
            return {}
        claims = decode_token(token, SIGNER.public_key_pem())
        return {entry["name"]: entry["actions"] for entry in claims["access"]}

    def add_image(self, name: str, tag: str, node, blobs: dict[str, bytes]) -> None:
        """Store an image as a push would: blobs, children, then the top manifest."""
        self.blobs.setdefault(name, {}).update(blobs)
        repo = self.manifests.setdefault(name, {})
        stack = [node]
        while stack:
            current = stack.pop()
            stack.extend(current.children)
            repo[current.descriptor.digest] = (current.descriptor.media_type, current.body)
        repo[tag] = (node.descriptor.media_type, node.body)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        needed = "pull" if method in ("GET", "HEAD") else "push"
        upload = re.fullmatch(r"/v2/(.+)/blobs/uploads/([^/]*)", path)
        match = None if upload else re.fullmatch(r"/v2/(.+)/(blobs|manifests)/([^/]+)", path)
        found = upload or match
        if found is None:
            return httpx.Response(404)
        name = found.group(1)
        if needed not in self._access(request).get(name, []):
            return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="x"'})

        if upload is not None:
            if method == "POST":
                session = uuid.uuid4().hex
                self.uploads[session] = name
                return httpx.Response(
                    202, headers={"Location": f"/v2/{name}/blobs/uploads/{session}"}
                )
            if method == "PUT" and self.uploads.pop(upload.group(2), None) == name:
                if self.hold_uploads is not None:
                    await self.hold_uploads.wait()
                body = await request.aread()
                digest = request.url.params.get("digest", "")
                if digest_of(body) != digest:
                    return httpx.Response(400, json={"errors": [{"code": "DIGEST_INVALID"}]})
                self.blobs.setdefault(name, {})[digest] = body
                self.blob_uploads.append((name, digest))
                return httpx.Response(201)
            return httpx.Response(404)

        assert match is not None
        kind, reference = match.group(2), match.group(3)
        if kind == "blobs":
            data = self.blobs.get(name, {}).get(reference)
            if data is None:
                return httpx.Response(404)
            return httpx.Response(200, content=b"" if method == "HEAD" else data)

        if method == "GET":
            found = self.manifests.get(name, {}).get(reference)
            if found is None:
                return httpx.Response(404, json={"errors": [{"code": "MANIFEST_UNKNOWN"}]})
            media_type, body = found
            return httpx.Response(
                200,
                content=body,
                headers={"Content-Type": media_type, "Docker-Content-Digest": digest_of(body)},
            )
        if method == "PUT":
            body = await request.aread()
            if self.refuse_manifests:
                return httpx.Response(
                    400, json={"errors": [{"code": "MANIFEST_INVALID", "message": "no"}]}
                )
            document = json.loads(body)
            # zot refuses a manifest whose blobs, or an index whose children, it lacks.
            referenced = [entry["digest"] for entry in document.get("manifests", [])]
            if any(digest not in self.manifests.get(name, {}) for digest in referenced):
                return httpx.Response(400, json={"errors": [{"code": "MANIFEST_BLOB_UNKNOWN"}]})
            blobs = [document["config"]] + document["layers"] if "config" in document else []
            if any(blob["digest"] not in self.blobs.get(name, {}) for blob in blobs):
                return httpx.Response(400, json={"errors": [{"code": "MANIFEST_BLOB_UNKNOWN"}]})
            content_type = request.headers["content-type"]
            repo = self.manifests.setdefault(name, {})
            repo[reference] = (content_type, body)
            repo[digest_of(body)] = (content_type, body)
            self.puts.append((name, reference))
            return httpx.Response(201, headers={"Docker-Content-Digest": digest_of(body)})
        return httpx.Response(405)


@pytest_asyncio.fixture
async def registry(monkeypatch, tmp_path, db_session) -> FakeRegistry:
    fake = FakeRegistry()
    await enable_registry(db_session)
    monkeypatch.setattr(get_settings(), "registry_host", "registry.hegemony.internal")
    set_registry_settings(
        monkeypatch,
        backend_url=BACKEND,
        token_key=TOKEN_KEY,
        transfer_dir=str(tmp_path / "work"),
    )
    monkeypatch.setattr(
        images_router,
        "backend_client",
        lambda: ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(fake.handler)),
    )
    return fake


@pytest_asyncio.fixture
async def jobs(db_engine, monkeypatch):
    """Jobs get their own sessions, as in production; the test waits for them to end."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(transfers, "_sessions", factory)
    monkeypatch.setattr(transfers, "PROGRESS_INTERVAL_SECONDS", 0.05)
    yield factory
    await transfers.shutdown()


def _archive(arch: str = "amd64"):
    node, blobs = _image(arch)
    return node, blobs, _tar(_layout_files(node, blobs))


async def _upload(api_client, data: bytes, path: str = "tools/net", tag: str = "1.0", **kw):
    """Upload ``data`` as ``path`` within the route's namespace (NET under /images)."""
    params = {"path": path, "tag": tag, "filename": "net.tar"}
    base = kw.pop("base", "/images")
    return await api_client.post(
        f"{base}/transfers/upload",
        params=params,
        content=data,
        headers={"Content-Type": "application/x-tar", **kw.pop("headers", {})},
    )


async def _finished(api_client, transfer_id: str, base: str = "/images") -> dict:
    await transfers.wait_idle()
    answer = await api_client.get(f"{base}/transfers/{transfer_id}")
    assert answer.status_code == 200, answer.text
    return answer.json()


async def _audit(db_session, resource_type=CONTAINER_IMAGE) -> list[AuditLog]:
    rows = await db_session.execute(
        select(AuditLog).where(AuditLog.resource_type == resource_type).order_by(AuditLog.ts)
    )
    return list(rows.scalars())


def _work_files(tmp_path) -> list[str]:
    directory = tmp_path / "work"
    return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


# ---------------------------------------------------------------------------
# Import: an uploaded archive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_uploaded_archive_is_pushed_and_audited(
    api_client, registry, jobs, db_session, tmp_path
) -> None:
    node, blobs, data = _archive()
    started = await _upload(api_client, data)
    assert started.status_code == 202, started.text
    body = started.json()
    assert body["status"] == "queued"
    assert body["repository"] == NET and body["namespace"] == "orgs/default"
    assert body["archive_name"] == "net.tar" and body["archive_bytes"] == len(data)
    assert body["blobs_total"] == 3
    assert body["percent"] == 0

    done = await _finished(api_client, body["id"])
    assert done["status"] == "succeeded", done
    assert done["digest"] == node.descriptor.digest
    assert done["blobs_done"] == 3 and done["blobs_skipped"] == 0
    assert done["bytes_done"] == done["bytes_total"]
    assert done["percent"] == 100
    listed = await api_client.get("/images/transfers")
    assert_page_reads_the_answer("transfers", listed.json(), {})
    assert registry.manifests[NET]["1.0"] == (node.descriptor.media_type, node.body)
    assert set(registry.blobs[NET]) == set(blobs)
    assert _work_files(tmp_path) == []

    attempt, outcome = await _audit(db_session)
    assert (attempt.event_type, attempt.action, attempt.outcome) == (
        "entity.imported",
        "import",
        "attempt",
    )
    assert outcome.outcome == "success"
    assert outcome.resource_id == NET and outcome.resource_name == f"{NET}:1.0"
    assert outcome.details_json["after"]["digest"] == node.descriptor.digest
    assert outcome.org_id == attempt.org_id is not None
    # The job's entry names the person who started it, not the system.
    assert outcome.actor_username == attempt.actor_username

    again = await _upload(api_client, data, tag="1.0-again")
    repeat = await _finished(api_client, again.json()["id"])
    assert repeat["status"] == "succeeded"
    assert repeat["blobs_skipped"] == 3
    assert registry.blob_uploads.count((NET, node.blobs[1].digest)) == 1


@pytest.mark.asyncio
async def test_an_index_is_pushed_after_its_platform_manifests(api_client, registry, jobs) -> None:
    amd64, amd64_blobs = _image("amd64")
    arm64, arm64_blobs = _image("arm64")
    root = _index(amd64, arm64)
    data = _tar(_layout_files(root, {**amd64_blobs, **arm64_blobs}))
    started = await _upload(api_client, data, tag="multi")
    done = await _finished(api_client, started.json()["id"])
    assert done["status"] == "succeeded", done
    assert done["media_type"] == OCI_INDEX
    assert registry.puts == [
        (NET, amd64.descriptor.digest),
        (NET, arm64.descriptor.digest),
        (NET, "multi"),
    ]


@pytest.mark.asyncio
async def test_what_is_not_an_image_archive_is_refused_at_once(
    api_client, registry, jobs, db_session, tmp_path
) -> None:
    answer = await _upload(api_client, b"not a tar at all " * 64)
    assert answer.status_code == 400
    assert "not a tar archive" in answer.json()["detail"]
    legacy = _tar({"manifest.json": b"[]", "repositories": b"{}"})
    answer = await _upload(api_client, legacy)
    assert answer.status_code == 400
    assert "Docker 25" in answer.json()["detail"]
    empty = await _upload(api_client, b"")
    assert empty.status_code == 400
    assert (await db_session.execute(select(ImageTransfer))).scalars().all() == []
    assert await _audit(db_session) == []
    assert _work_files(tmp_path) == []


@pytest.mark.asyncio
async def test_an_upload_over_the_limit_is_refused(
    api_client, registry, jobs, monkeypatch, tmp_path
) -> None:
    _node, _blobs, data = _archive()
    set_registry_settings(monkeypatch, transfer_max_upload_bytes=len(data) - 1)
    answer = await _upload(api_client, data)
    assert answer.status_code == 413
    assert "HEGEMONY_REGISTRY_TRANSFER_MAX_UPLOAD_BYTES" in answer.json()["detail"]
    assert _work_files(tmp_path) == []


@pytest.mark.asyncio
async def test_names_are_refused_in_the_cache_shape_and_stay_in_the_namespace(
    api_client, registry, jobs, db_session
) -> None:
    _node, _blobs, data = _archive()
    cases = {
        "docker.io/library/alpine": (400, "looks like a registry host"),
        "localhost_5000/x": (400, "looks like a registry host"),
        "Tools": (400, "not a repository name"),
        "/": (400, "Give the name"),
        "a" * 250: (400, "not a repository name"),
    }
    for path, (status, message) in cases.items():
        answer = await _upload(api_client, data, path=path)
        assert answer.status_code == status, (path, answer.text)
        assert message in answer.json()["detail"], (path, answer.json())
    # The name is always within the route's namespace: one that starts like
    # another namespace is the organization's own.
    nested = await _upload(api_client, data, path="orgs/other/x")
    assert nested.status_code == 202, nested.text
    assert nested.json()["repository"] == "orgs/default/orgs/other/x"
    platform = await _upload(api_client, data, path="global/x", base="/platform/images")
    assert platform.status_code == 202, platform.text
    assert platform.json()["repository"] == "global/global/x"


@pytest.mark.asyncio
async def test_a_damaged_blob_fails_the_import_before_any_manifest(
    api_client, registry, jobs, db_session
) -> None:
    node, blobs = _image()
    layer = node.blobs[1]
    files = _layout_files(node, blobs)
    files[layer.blob_path] = b"x" * layer.size  # right size, wrong bytes
    started = await _upload(api_client, _tar(files))
    assert started.status_code == 202, started.text
    done = await _finished(api_client, started.json()["id"])
    assert done["status"] == "failed"
    assert f"Blob {layer.digest} in the archive does not match its digest" in done["error"]
    assert NET not in registry.manifests
    outcome = (await _audit(db_session))[-1]
    assert outcome.outcome == "failure"
    assert "does not match" in outcome.details_json["after"]["error"]


@pytest.mark.asyncio
async def test_a_registry_refusal_fails_the_import_with_its_reason(
    api_client, registry, jobs
) -> None:
    registry.refuse_manifests = True
    _node, _blobs, data = _archive()
    started = await _upload(api_client, data)
    done = await _finished(api_client, started.json()["id"])
    assert done["status"] == "failed"
    assert "refused the transfer" in done["error"] and "MANIFEST_INVALID" in done["error"]


@pytest.mark.asyncio
async def test_a_damaged_blob_fails_the_import_even_when_the_registry_holds_it(
    api_client, registry, jobs
) -> None:
    node, blobs = _image()
    layer = node.blobs[1]
    # The registry already has the real layer, so the import does not upload it...
    registry.blobs[NET] = {layer.digest: blobs[layer.digest]}
    files = _layout_files(node, blobs)
    files[layer.blob_path] = b"x" * layer.size  # right size, wrong bytes
    started = await _upload(api_client, _tar(files))
    done = await _finished(api_client, started.json()["id"])
    # ...but still reads the archive's copy, and refuses it.
    assert done["status"] == "failed", done
    assert f"Blob {layer.digest} in the archive does not match its digest" in done["error"]
    assert (NET, layer.digest) not in registry.blob_uploads
    assert NET not in registry.manifests


@pytest.mark.asyncio
async def test_an_index_of_a_reduced_index_is_pushed_with_its_new_digest(
    api_client, registry, jobs
) -> None:
    amd64, amd64_blobs = _image("amd64")
    arm64, _arm64_blobs = _image("arm64")
    inner = _index(amd64, arm64)
    files = _layout_files(_index(inner), amd64_blobs)
    del files[arm64.descriptor.blob_path]
    started = await _upload(api_client, _tar(files), tag="nested")
    done = await _finished(api_client, started.json()["id"])
    # The fake registry, as zot, refuses an index whose children it lacks.
    assert done["status"] == "succeeded", done
    _media_type, top = registry.manifests[NET]["nested"]
    (entry,) = json.loads(top)["manifests"]
    assert entry["digest"] != inner.descriptor.digest
    _media_type, pushed = registry.manifests[NET][entry["digest"]]
    assert [item["digest"] for item in json.loads(pushed)["manifests"]] == [amd64.descriptor.digest]


@pytest.mark.asyncio
async def test_an_import_whose_end_cannot_be_recorded_fails_at_once(
    api_client, registry, jobs, db_session, monkeypatch
) -> None:
    emit = transfers.emit_audit_log

    async def broken(**kwargs):
        if kwargs["outcome"] == AuditOutcome.SUCCESS:
            raise RuntimeError("the audit entry could not be written")
        await emit(**kwargs)

    monkeypatch.setattr(transfers, "emit_audit_log", broken)
    _node, _blobs, data = _archive()
    started = await _upload(api_client, data)
    assert started.status_code == 202, started.text
    done = await _finished(api_client, started.json()["id"])
    # Failed now, not left running until its lease runs out.
    assert done["status"] == "failed", done
    assert done["error"] == (
        "The transfer's end could not be recorded: RuntimeError: the audit entry could not be written"
    )
    assert done["finished_at"] is not None
    outcome = (await _audit(db_session))[-1]
    assert outcome.outcome == "failure"


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_download_streams_the_archive_and_is_audited(
    api_client, registry, db_session
) -> None:
    cache = "orgs/default/docker.io/library/alpine"
    node, blobs = _image()
    registry.add_image(cache, "3.20", node, blobs)
    answer = await api_client.get(
        "/images/repository/archive", params={"name": cache, "tag": "3.20"}
    )
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"] == "application/x-tar"
    assert int(answer.headers["content-length"]) == len(answer.content)
    assert answer.headers["content-disposition"] == (
        'attachment; filename="docker.io_library_alpine_3.20.tar"'
    )
    with tarfile.open(fileobj=io.BytesIO(answer.content)) as tar:
        manifest = json.loads(tar.extractfile("manifest.json").read())  # type: ignore[union-attr]
    assert manifest[0]["RepoTags"] == [f"registry.hegemony.internal/{cache}:3.20"]
    plan = read_layout(io.BytesIO(answer.content), tag="3.20").plan
    assert plan.root.descriptor.digest == node.descriptor.digest
    (entry,) = await _audit(db_session)
    assert (entry.event_type, entry.action, entry.outcome) == (
        "entity.exported",
        "export",
        "success",
    )
    assert entry.details_json["after"]["digest"] == node.descriptor.digest

    assert (
        await api_client.get("/images/repository/archive", params={"name": cache, "tag": "x"})
    ).status_code == 404
    other = await api_client.get(
        "/images/repository/archive", params={"name": "global/tools/net", "tag": "1"}
    )
    assert other.status_code == 403


@pytest.mark.asyncio
async def test_a_downloaded_image_uploads_back_to_the_same_image(
    api_client, registry, jobs
) -> None:
    amd64, amd64_blobs = _image("amd64")
    arm64, arm64_blobs = _image("arm64")
    root = _index(amd64, arm64)
    registry.add_image(NET, "1.0", root, {**amd64_blobs, **arm64_blobs})
    download = await api_client.get(
        "/images/repository/archive", params={"name": NET, "tag": "1.0"}
    )
    assert download.status_code == 200, download.text

    copy = "orgs/default/copy/net"
    started = await _upload(api_client, download.content, path="copy/net")
    assert started.status_code == 202, started.text
    done = await _finished(api_client, started.json()["id"])
    assert done["status"] == "succeeded", done
    assert done["digest"] == root.descriptor.digest
    assert registry.manifests[copy]["1.0"][1] == root.body
    assert set(registry.blobs[copy]) == set(amd64_blobs) | set(arm64_blobs)


@pytest.mark.asyncio
async def test_manifests_are_checked_by_the_digest_algorithm_they_name() -> None:
    node, _blobs = _image()
    body = node.body
    sha512 = digest_of(body, "sha512")
    other = digest_of(b"other bytes", "sha512")

    def handler(request: httpx.Request) -> httpx.Response:
        reference = request.url.path.rsplit("/", 1)[1]
        headers = {"Content-Type": OCI_MANIFEST}
        if reference == "1.0":
            headers["Docker-Content-Digest"] = sha512
        if reference == "bad":
            headers["Docker-Content-Digest"] = digest_of(b"other bytes")
        return httpx.Response(200, content=body, headers=headers)

    client = ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(handler))
    by_tag = await client.get_manifest(NET, "1.0")
    assert by_tag is not None and by_tag.digest == sha512
    by_digest = await client.get_manifest(NET, sha512)
    assert by_digest is not None and by_digest.digest == sha512
    plain = await client.get_manifest(NET, "plain")
    assert plain is not None and plain.digest == digest_of(body)
    with pytest.raises(RegistryBackendError, match="other bytes"):
        await client.get_manifest(NET, other)
    with pytest.raises(RegistryBackendError, match="do not hash to that"):
        await client.get_manifest(NET, "bad")


@pytest.mark.asyncio
async def test_an_index_listing_a_platform_by_sha512_exports_whole(api_client, registry) -> None:
    amd64, blobs = _image("amd64")
    child = ManifestNode(
        descriptor=Descriptor(
            OCI_MANIFEST,
            digest_of(amd64.body, "sha512"),
            amd64.descriptor.size,
            platform=amd64.descriptor.platform,
        ),
        body=amd64.body,
        blobs=amd64.blobs,
    )
    root = _index(child)
    registry.add_image(NET, "1.0", root, blobs)
    answer = await api_client.get("/images/repository/archive", params={"name": NET, "tag": "1.0"})
    assert answer.status_code == 200, answer.text
    plan = read_layout(io.BytesIO(answer.content), tag="1.0").plan
    assert [n.descriptor.digest for n in plan.manifests] == [
        child.descriptor.digest,
        root.descriptor.digest,
    ]


@pytest.mark.asyncio
async def test_an_export_refuses_an_index_of_too_many_manifests(
    api_client, registry, monkeypatch
) -> None:
    node, blobs = _image()
    # An index that lists one manifest over and over, as a crafted one would.
    registry.add_image(NET, "1.0", _index(*[node] * 3), blobs)
    monkeypatch.setattr(oci_archive, "MAX_MANIFESTS", 3)
    answer = await api_client.get("/images/repository/archive", params={"name": NET, "tag": "1.0"})
    assert answer.status_code == 502
    assert "more than 3 manifests" in answer.json()["detail"]
    monkeypatch.setattr(oci_archive, "MAX_MANIFESTS", 4)
    answer = await api_client.get("/images/repository/archive", params={"name": NET, "tag": "1.0"})
    assert answer.status_code == 200


@pytest.mark.asyncio
async def test_global_images_move_through_the_platform_routes(
    api_client, registry, jobs, db_session
) -> None:
    _node, _blobs, data = _archive()
    started = await _upload(api_client, data, base="/platform/images")
    assert started.status_code == 202, started.text
    done = await _finished(api_client, started.json()["id"], base="/platform/images")
    assert done["status"] == "succeeded", done
    assert done["namespace"] == "global"
    download = await api_client.get(
        "/platform/images/repository/archive", params={"name": "global/tools/net", "tag": "1.0"}
    )
    assert download.status_code == 200
    # Each list shows its own namespace's transfers only.
    org_list = await api_client.get("/images/transfers")
    assert org_list.json() == []
    platform_list = await api_client.get("/platform/images/transfers")
    assert [row["id"] for row in platform_list.json()] == [done["id"]]
    hidden = await api_client.get(f"/images/transfers/{done['id']}")
    assert hidden.status_code == 404
    rows = await _audit(db_session)
    assert all(row.org_id is None for row in rows)


@pytest.mark.asyncio
async def test_the_routes_do_not_exist_while_the_extension_is_off(api_client) -> None:
    answer = await _upload(api_client, b"x")
    assert answer.status_code == 404
    download = await api_client.get(
        "/images/repository/archive", params={"name": NET, "tag": "1.0"}
    )
    assert download.status_code == 404


# ---------------------------------------------------------------------------
# Interrupted transfers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_fails_interrupted_transfers_and_removes_their_files(
    api_client, registry, jobs, db_session, tmp_path
) -> None:
    now = datetime.now(UTC)
    common = {
        "org_id": None,
        "namespace": "global",
        "repository": "global/tools/net",
        "tag": "1",
        "notes": [],
    }
    dead = ImageTransfer(
        id=uuid4(), status="running", lease_expires_at=now - timedelta(seconds=5), **common
    )
    never = ImageTransfer(id=uuid4(), status="queued", **common)
    alive = ImageTransfer(
        id=uuid4(), status="running", lease_expires_at=now + timedelta(minutes=1), **common
    )
    db_session.add_all([dead, never, alive])
    await db_session.commit()
    work = transfers.work_dir()
    for transfer in (dead, alive):
        (work / f"{transfers.WORK_FILE_PREFIX}{transfer.id}.tar").write_bytes(b"x")
    (work / "unrelated.txt").write_text("keep")

    # Before the restart, a dead transfer already reads as failed.
    shown = await api_client.get(f"/platform/images/transfers/{dead.id}")
    assert shown.json()["status"] == "failed"
    assert shown.json()["error"] == transfers.INTERRUPTED
    assert (await api_client.get(f"/platform/images/transfers/{alive.id}")).json()[
        "status"
    ] == "running"

    assert await transfers.recover_interrupted_transfers() == 2
    for transfer, status in ((dead, "failed"), (never, "failed"), (alive, "running")):
        stored = await db_session.scalar(
            select(ImageTransfer.status).where(ImageTransfer.id == transfer.id)
        )
        assert stored == status, transfer.id
    assert _work_files(tmp_path) == sorted(
        [f"{transfers.WORK_FILE_PREFIX}{alive.id}.tar", "unrelated.txt"]
    )
    entries = await _audit(db_session)
    assert len(entries) == 2
    assert all(entry.outcome == "failure" for entry in entries)
    assert all(entry.actor_sub == "system:image_transfer" for entry in entries)


@pytest.mark.asyncio
async def test_stopping_the_api_fails_a_running_transfer(
    api_client, registry, jobs, db_session, tmp_path
) -> None:
    registry.hold_uploads = asyncio.Event()
    _node, _blobs, data = _archive()
    started = await _upload(api_client, data)
    transfer_id = started.json()["id"]
    for _ in range(200):
        if registry.uploads:
            break
        await asyncio.sleep(0.01)
    await transfers.shutdown()
    row = await api_client.get(f"/images/transfers/{transfer_id}")
    assert row.json()["status"] == "failed"
    assert row.json()["error"] == transfers.INTERRUPTED
    assert _work_files(tmp_path) == []


@pytest.mark.asyncio
async def test_a_heartbeat_stops_when_a_failed_close_hides_its_cancellation(monkeypatch) -> None:
    """A heartbeat cancelled mid-write stops even when its session then fails to close.

    A job cancels its heartbeat when it ends and waits for it, and the API's
    shutdown waits for the job. A connection the pool drops mid-query fails
    to close, and that error, not the cancellation, leaves the session; a
    heartbeat that took it for a missed beat and went on held the shutdown
    for good.
    """
    writing = asyncio.Event()
    writes = 0

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, kind, _value, _traceback):
            if kind is asyncio.CancelledError:
                raise OperationalError("ROLLBACK", None, Exception("no active connection"))

        async def execute(self, _statement):
            nonlocal writes
            writes += 1
            if writes == 1:
                writing.set()
                await asyncio.Event().wait()

        async def commit(self):
            pass

    monkeypatch.setattr(transfers, "_sessions", Session)
    monkeypatch.setattr(transfers, "PROGRESS_INTERVAL_SECONDS", 0.01)
    heartbeat = asyncio.create_task(transfers._heartbeat(uuid4(), transfers.Progress()))
    await writing.wait()

    heartbeat.cancel()
    try:
        done, _ = await asyncio.wait([heartbeat], timeout=2)
    finally:
        # A heartbeat that swallowed the first cancellation stops at the
        # second, in its sleep, so the test fails rather than hangs.
        heartbeat.cancel()
    assert done == {heartbeat}, "the heartbeat went on after it was cancelled"
    assert heartbeat.cancelled()


# ---------------------------------------------------------------------------
# Roles, with authentication on
# ---------------------------------------------------------------------------


async def _pat(db_session, *, scopes: list[str], org_id) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username="bot",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
    )
    await db_session.commit()
    return plaintext


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Org-Id": "default"}


@pytest.mark.asyncio
async def test_organization_admins_transfer_their_images_and_platform_admins_global_ones(
    api_client, registry, jobs, db_session, default_org, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    platform_admin = await _pat(db_session, scopes=["admin"], org_id=None)
    _node, _blobs, data = _archive()

    refused = await _upload(api_client, data, headers=_as(viewer))
    assert refused.status_code == 403
    listed = await api_client.get("/images/transfers", headers=_as(viewer))
    assert listed.status_code == 403
    download = await api_client.get(
        "/images/repository/archive", params={"name": NET, "tag": "1"}, headers=_as(viewer)
    )
    assert download.status_code == 403

    allowed = await _upload(api_client, data, headers=_as(admin))
    assert allowed.status_code == 202, allowed.text
    await transfers.wait_idle()
    not_global = await _upload(api_client, data, base="/platform/images", headers=_as(admin))
    assert not_global.status_code == 403

    global_import = await _upload(
        api_client, data, base="/platform/images", headers=_as(platform_admin)
    )
    assert global_import.status_code == 202, global_import.text
    await transfers.wait_idle()
    listed = await api_client.get("/platform/images/transfers", headers=_as(platform_admin))
    assert [row["status"] for row in listed.json()] == ["succeeded"]
