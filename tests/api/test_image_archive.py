# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""OCI image layout archives: writing one (export) and reading it back (import).

The archives here are built in memory: the shapes ``docker save`` (Docker 25
and later) and ``skopeo copy … oci-archive:`` write, the ones they do not,
and damaged ones. What is checked is the format module's own work: the tar
it writes is a tar every reader takes, its size is known before it is
written, a round trip gives back the same image, and every archive the
import refuses is refused with a message that says why.
"""

from __future__ import annotations

import io
import json
import tarfile

import pytest

from hegemony_registry.services import oci_archive as oa
from hegemony_registry.services.oci_archive import (
    ArchiveEntry,
    ArchiveFormatError,
    BlobDigestMismatch,
    Descriptor,
    ImagePlan,
    ManifestNode,
    archive_size,
    digest_of,
    export_entries,
    read_layout,
    tar_header,
    write_archive,
)

CONFIG_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"
REFERENCE = "registry.hegemony.internal/orgs/acme/tools/net:1.0"


def _blob(data: bytes, media_type: str) -> Descriptor:
    return Descriptor(media_type, digest_of(data), len(data))


def _image(arch: str = "amd64", layers: int = 2) -> tuple[ManifestNode, dict[str, bytes]]:
    """An image manifest with its config and layers, and every blob's bytes by digest."""
    config = json.dumps(
        {"architecture": arch, "os": "linux", "rootfs": {"type": "layers", "diff_ids": []}}
    ).encode()
    contents = [config] + [f"layer {arch} {n} ".encode() * (300 + n) for n in range(layers)]
    blobs = [_blob(config, CONFIG_TYPE)] + [_blob(data, LAYER_TYPE) for data in contents[1:]]
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": oa.OCI_MANIFEST,
            "config": {"mediaType": CONFIG_TYPE, "digest": blobs[0].digest, "size": blobs[0].size},
            "layers": [
                {"mediaType": LAYER_TYPE, "digest": blob.digest, "size": blob.size}
                for blob in blobs[1:]
            ],
        }
    ).encode()
    node = ManifestNode(
        descriptor=Descriptor(
            oa.OCI_MANIFEST,
            digest_of(manifest),
            len(manifest),
            platform={"os": "linux", "architecture": arch},
        ),
        body=manifest,
        blobs=tuple(blobs),
    )
    return node, {blob.digest: data for blob, data in zip(blobs, contents, strict=True)}


def _index(*children: ManifestNode) -> ManifestNode:
    body = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": oa.OCI_INDEX,
            "manifests": [
                {
                    "mediaType": child.descriptor.media_type,
                    "digest": child.descriptor.digest,
                    "size": child.descriptor.size,
                    "platform": child.descriptor.platform,
                    **(
                        {"annotations": child.descriptor.annotations}
                        if child.descriptor.annotations
                        else {}
                    ),
                }
                for child in children
            ],
        }
    ).encode()
    return ManifestNode(
        descriptor=Descriptor(oa.OCI_INDEX, digest_of(body), len(body)),
        body=body,
        children=children,
    )


async def _write(entries: list[ArchiveEntry], blobs: dict[str, bytes]) -> bytes:
    async def open_blob(blob: Descriptor):
        data = blobs[blob.digest]
        for start in range(0, len(data), 1000):
            yield data[start : start + 1000]

    return b"".join([chunk async for chunk in write_archive(entries, open_blob)])


def _tar(files: dict[str, bytes], *, directories: tuple[str, ...] = ()) -> bytes:
    """A tar as other tools write it (``./`` prefixes, directories, links)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name in directories:
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _layout_files(root: ManifestNode, blobs: dict[str, bytes], *, ref: str = "1.0") -> dict:
    files = {
        "oci-layout": b'{"imageLayoutVersion": "1.0.0"}',
        "index.json": json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [
                    {
                        "mediaType": root.descriptor.media_type,
                        "digest": root.descriptor.digest,
                        "size": root.descriptor.size,
                        "annotations": {oa.REF_NAME_ANNOTATION: ref},
                    }
                ],
            }
        ).encode(),
    }
    for node in ImagePlan(root=root).manifests:
        files[node.descriptor.blob_path] = node.body
    for digest, data in blobs.items():
        files[Descriptor("", digest, len(data)).blob_path] = data
    return files


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_export_is_a_tar_of_the_oci_layout_with_dockers_manifest() -> None:
    node, blobs = _image()
    plan = ImagePlan(root=node)
    entries = export_entries(plan, reference=REFERENCE, tag="1.0")
    data = await _write(entries, blobs)

    assert len(data) == archive_size(entries)
    assert len(data) % 512 == 0
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        names = tar.getnames()
        files = {
            info.name: tar.extractfile(info).read()  # type: ignore[union-attr]
            for info in tar.getmembers()
            if info.isreg()
        }
    assert names[:3] == ["oci-layout", "index.json", "manifest.json"]
    assert "blobs" in names and "blobs/sha256" in names
    assert json.loads(files["oci-layout"]) == {"imageLayoutVersion": "1.0.0"}
    index = json.loads(files["index.json"])
    assert index["mediaType"] == oa.OCI_INDEX
    (entry,) = index["manifests"]
    assert entry["digest"] == node.descriptor.digest
    assert entry["annotations"] == {
        oa.CONTAINERD_NAME_ANNOTATION: REFERENCE,
        oa.REF_NAME_ANNOTATION: "1.0",
    }
    (legacy,) = json.loads(files["manifest.json"])
    assert legacy["RepoTags"] == [REFERENCE]
    assert legacy["Config"] == node.blobs[0].blob_path
    assert legacy["Layers"] == [blob.blob_path for blob in node.blobs[1:]]
    assert files[node.descriptor.blob_path] == node.body
    for digest, content in blobs.items():
        assert files[f"blobs/sha256/{digest.split(':')[1]}"] == content


@pytest.mark.asyncio
async def test_the_same_image_always_makes_the_same_archive() -> None:
    node, blobs = _image()
    entries = export_entries(ImagePlan(root=node), reference=REFERENCE, tag="1.0")
    assert await _write(entries, blobs) == await _write(entries, blobs)


@pytest.mark.asyncio
async def test_a_round_trip_gives_back_the_same_image() -> None:
    amd64, amd64_blobs = _image("amd64")
    arm64, arm64_blobs = _image("arm64", layers=3)
    root = _index(amd64, arm64)
    plan = ImagePlan(root=root)
    entries = export_entries(plan, reference=REFERENCE, tag="1.0")
    data = await _write(entries, {**amd64_blobs, **arm64_blobs})
    # Two platforms: no Docker manifest.json, which describes one image.
    assert "manifest.json" not in [entry.name for entry in entries]

    archive = read_layout(io.BytesIO(data), tag="1.0")
    assert archive.plan.root.descriptor == root.descriptor
    assert archive.plan.root.body == root.body
    assert [n.descriptor.digest for n in archive.plan.manifests] == [
        n.descriptor.digest for n in plan.manifests
    ]
    assert archive.plan.blobs == plan.blobs
    assert archive.plan.total_bytes == plan.total_bytes
    assert archive.plan.notes == ()
    for blob in archive.plan.blobs:
        member = archive.member(blob)
        assert (
            data[member.offset : member.offset + member.size]
            == {
                **amd64_blobs,
                **arm64_blobs,
            }[blob.digest]
        )


@pytest.mark.asyncio
async def test_a_blob_the_registry_serves_wrongly_stops_the_archive() -> None:
    node, blobs = _image()
    entries = export_entries(ImagePlan(root=node), reference=REFERENCE, tag="1.0")
    layer = node.blobs[1]
    tampered = {**blobs, layer.digest: b"x" * layer.size}
    with pytest.raises(BlobDigestMismatch, match=layer.digest):
        await _write(entries, tampered)
    longer = {**blobs, layer.digest: blobs[layer.digest] + b"!"}
    with pytest.raises(BlobDigestMismatch, match="more than"):
        await _write(entries, longer)


def test_a_member_over_8_gib_gets_a_pax_header_and_is_counted() -> None:
    small = ArchiveEntry(
        "blobs/sha256/" + "a" * 64, 10, blob=Descriptor("x", "sha256:" + "a" * 64, 10)
    )
    huge_size = 9 * 1024**3
    huge = ArchiveEntry(
        "blobs/sha256/" + "b" * 64, huge_size, blob=Descriptor("x", "sha256:" + "b" * 64, huge_size)
    )
    assert len(tar_header(small)) == 512
    header = tar_header(huge)
    assert len(header) > 512
    info = tarfile.TarInfo.frombuf(header[-512:], "utf-8", "strict")
    assert info.name.endswith("b" * 64)
    assert f"size={huge_size}".encode() in header
    assert archive_size([huge]) == len(header) + huge_size + (-huge_size % 512) + 1024


# ---------------------------------------------------------------------------
# Reading what other tools write
# ---------------------------------------------------------------------------


def test_a_skopeo_style_archive_with_dot_slash_names_and_directories_is_read() -> None:
    node, blobs = _image()
    files = {f"./{name}": data for name, data in _layout_files(node, blobs).items()}
    data = _tar(files, directories=("./", "./blobs", "./blobs/sha256"))
    archive = read_layout(io.BytesIO(data), tag="anything")
    assert archive.plan.root.descriptor.digest == node.descriptor.digest
    assert [blob.digest for blob in archive.plan.blobs] == [blob.digest for blob in node.blobs]


def test_a_docker_save_index_of_platforms_not_all_saved_is_reduced() -> None:
    """Docker's containerd image store keeps the registry's index but saves one platform."""
    amd64, amd64_blobs = _image("amd64")
    arm64, _arm64_blobs = _image("arm64")
    attestation, attestation_blobs = _image("unknown")
    attestation = ManifestNode(
        descriptor=Descriptor(
            attestation.descriptor.media_type,
            attestation.descriptor.digest,
            attestation.descriptor.size,
            {oa.DOCKER_REFERENCE_TYPE_ANNOTATION: "attestation-manifest"},
            {"os": "unknown", "architecture": "unknown"},
        ),
        body=attestation.body,
        blobs=attestation.blobs,
    )
    root = _index(amd64, arm64, attestation)
    files = _layout_files(root, {**amd64_blobs, **attestation_blobs})
    del files[arm64.descriptor.blob_path]

    archive = read_layout(io.BytesIO(_tar(files)), tag="1.0")
    reduced = archive.plan.root
    assert reduced.descriptor.media_type == oa.OCI_INDEX
    assert reduced.descriptor.digest != root.descriptor.digest
    assert reduced.descriptor.digest == digest_of(reduced.body)
    listed = [entry["digest"] for entry in json.loads(reduced.body)["manifests"]]
    assert listed == [amd64.descriptor.digest, attestation.descriptor.digest]
    (note,) = archive.plan.notes
    assert "1 of the 2 platforms" in note and "(linux/amd64)" in note
    assert note.endswith("Not in the archive: linux/arm64.")
    # The one platform image left is a single image: an export would write manifest.json.
    assert archive.plan.single_image() is not None
    assert archive.plan.single_image().descriptor.digest == amd64.descriptor.digest  # type: ignore[union-attr]


def test_the_image_is_picked_by_its_tag_when_an_archive_holds_several() -> None:
    first, first_blobs = _image("amd64")
    second, second_blobs = _image("arm64")
    files = _layout_files(first, {**first_blobs, **second_blobs})
    files.update(_layout_files(second, second_blobs))
    files["index.json"] = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": first.descriptor.media_type,
                    "digest": first.descriptor.digest,
                    "size": first.descriptor.size,
                    "annotations": {oa.CONTAINERD_NAME_ANNOTATION: "docker.io/library/a:1.0"},
                },
                {
                    "mediaType": second.descriptor.media_type,
                    "digest": second.descriptor.digest,
                    "size": second.descriptor.size,
                    "annotations": {oa.REF_NAME_ANNOTATION: "2.0"},
                },
            ],
        }
    ).encode()
    data = _tar(files)
    assert read_layout(io.BytesIO(data), tag="1.0").plan.root.descriptor == first.descriptor
    assert read_layout(io.BytesIO(data), tag="2.0").plan.root.descriptor == second.descriptor
    with pytest.raises(
        ArchiveFormatError, match=r"holds 2 images .* none is named by the tag '3.0'"
    ):
        read_layout(io.BytesIO(data), tag="3.0")


# ---------------------------------------------------------------------------
# Refusals, each with a message that says why
# ---------------------------------------------------------------------------


def _refusal(data: bytes) -> str:
    with pytest.raises(ArchiveFormatError) as caught:
        read_layout(io.BytesIO(data), tag="1.0")
    return str(caught.value)


def test_a_compressed_archive_is_refused_with_the_way_out() -> None:
    node, blobs = _image()
    tarball = _tar(_layout_files(node, blobs))
    import gzip

    message = _refusal(gzip.compress(tarball))
    assert "compressed with gzip" in message and "docker save" in message
    assert "zstd" in _refusal(b"\x28\xb5\x2f\xfd" + b"\0" * 600)


def test_an_old_docker_save_archive_is_refused_with_the_conversion() -> None:
    data = _tar(
        {
            "manifest.json": b'[{"Config":"abc.json","RepoTags":["a:1"],"Layers":["x/layer.tar"]}]',
            "abc.json": b"{}",
            "x/layer.tar": b"",
            "repositories": b"{}",
        }
    )
    message = _refusal(data)
    assert "before version 25" in message
    assert "skopeo copy docker-archive:" in message


def test_other_files_are_refused_as_not_image_archives() -> None:
    assert "not a tar archive" in _refusal(b"just some text, " * 100)
    assert "empty" in _refusal(b"")
    assert "not an OCI image layout" in _refusal(_tar({"hello.txt": b"hi"}))
    node, blobs = _image()
    files = _layout_files(node, blobs)
    files["oci-layout"] = b'{"imageLayoutVersion": "2.0.0"}'
    assert "version '2.0.0'" in _refusal(_tar(files))


def test_layout_files_that_are_not_json_text_are_refused() -> None:
    node, blobs = _image()
    files = _layout_files(node, blobs)

    not_utf8 = dict(files)
    not_utf8["oci-layout"] = b'{"imageLayoutVersion": "\xff"}'
    assert "oci-layout file is not JSON" in _refusal(_tar(not_utf8))

    # Python refuses to convert an integer this long, which json reports as
    # a ValueError of its own rather than as a JSONDecodeError.
    long_number = dict(files)
    long_number["index.json"] = b'{"schemaVersion": ' + b"9" * 5000 + b"}"
    assert "index.json is not a JSON manifest" in _refusal(_tar(long_number))

    too_deep = dict(files)
    too_deep["index.json"] = b"[" * 100_000 + b"]" * 100_000
    assert "index.json is not a JSON manifest" in _refusal(_tar(too_deep))


def test_an_oci_layout_nested_too_deeply_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2048 levels fit the oci-layout's 4096 bytes. Python 3.11's decoder gives
    # up on them with a RecursionError, later ones decode them; the stand-in
    # decoder gives up the way 3.11's does, so every version checks the refusal.
    def decoder_out_of_stack(_body: bytes) -> object:
        raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

    node, blobs = _image()
    files = _layout_files(node, blobs)
    files["oci-layout"] = b"[" * 2048 + b"]" * 2048
    monkeypatch.setattr(oa.json, "loads", decoder_out_of_stack)
    assert "oci-layout file is not JSON" in _refusal(_tar(files))


def test_an_oversized_oci_layout_is_refused_for_its_size() -> None:
    node, blobs = _image()
    files = _layout_files(node, blobs)
    files["oci-layout"] = b'{"imageLayoutVersion": "1.0.0"' + b" " * 5000 + b"}"
    message = _refusal(_tar(files))
    assert "oci-layout is 5031 bytes" in message
    assert "not JSON" not in message


def test_a_damaged_archive_is_refused() -> None:
    node, blobs = _image()
    files = _layout_files(node, blobs)
    layer = node.blobs[1]

    missing = dict(files)
    del missing[layer.blob_path]
    assert f"lacks blob {layer.digest}" in _refusal(_tar(missing))

    resized = dict(files)
    resized[layer.blob_path] = files[layer.blob_path] + b"extra"
    assert f"{layer.size + 5} bytes in the archive" in _refusal(_tar(resized))

    edited = dict(files)
    edited[node.descriptor.blob_path] = node.body.replace(b"schemaVersion", b"schemaversion")
    assert "does not match its digest" in _refusal(_tar(edited))

    no_manifest = dict(files)
    del no_manifest[node.descriptor.blob_path]
    assert "lacks Manifest" in _refusal(_tar(no_manifest))

    whole = _tar(files)
    truncated = whole[: len(whole) // 2]
    message = _refusal(truncated)
    assert "damaged" in message or "truncated" in message


def test_an_index_with_no_platform_in_the_archive_is_refused() -> None:
    amd64, _blobs = _image("amd64")
    root = _index(amd64)
    files = _layout_files(root, {})
    del files[amd64.descriptor.blob_path]
    assert "holds none of them" in _refusal(_tar(files))


def test_an_index_of_indexes_lists_a_reduced_index_by_its_new_digest() -> None:
    """Reducing a nested index changes its digest; the index above must list the new one."""
    amd64, amd64_blobs = _image("amd64")
    arm64, arm64_blobs = _image("arm64")
    inner = _index(amd64, arm64)
    outer = _index(inner)

    whole = read_layout(
        io.BytesIO(_tar(_layout_files(outer, {**amd64_blobs, **arm64_blobs}))), tag="1.0"
    )
    assert whole.plan.root.body == outer.body, "nothing reduced, nothing rewritten"

    files = _layout_files(outer, amd64_blobs)
    del files[arm64.descriptor.blob_path]
    plan = read_layout(io.BytesIO(_tar(files)), tag="1.0").plan
    (reduced,) = plan.root.children
    assert reduced.descriptor.digest != inner.descriptor.digest
    (entry,) = json.loads(plan.root.body)["manifests"]
    assert (entry["digest"], entry["size"]) == (reduced.descriptor.digest, reduced.descriptor.size)
    assert plan.root.descriptor.digest == digest_of(plan.root.body) != outer.descriptor.digest
    assert plan.root.descriptor.size == len(plan.root.body)
    # Every index lists exactly the manifests pushed with it, so a registry takes it.
    for node in plan.manifests:
        if node.is_index:
            listed = [item["digest"] for item in json.loads(node.body)["manifests"]]
            assert listed == [child.descriptor.digest for child in node.children]
    (note,) = plan.notes
    assert note.endswith("Not in the archive: linux/arm64.")


def _padded(node: ManifestNode, pad: int) -> ManifestNode:
    """The same image manifest made ``pad`` bytes larger with an annotation."""
    document = json.loads(node.body)
    document["annotations"] = {"pad": "x" * pad}
    body = json.dumps(document).encode()
    return ManifestNode(
        descriptor=Descriptor(
            oa.OCI_MANIFEST, digest_of(body), len(body), platform=node.descriptor.platform
        ),
        body=body,
        blobs=node.blobs,
    )


def test_an_image_with_too_many_or_too_large_manifests_is_refused() -> None:
    """Each manifest stays in memory, so an image's graph is bounded, repeats included."""
    node, blobs = _image()
    # One small manifest listed over and over: each listing is a node of the plan.
    repeated = _index(*[node] * oa.MAX_MANIFESTS)
    message = _refusal(_tar(_layout_files(repeated, blobs)))
    assert f"more than {oa.MAX_MANIFESTS} manifests" in message

    big = _padded(node, 1024 * 1024)
    count = oa.MAX_MANIFEST_TOTAL_BYTES // big.descriptor.size + 1
    assert big.descriptor.size < oa.MAX_MANIFEST_BYTES and count < oa.MAX_MANIFESTS
    message = _refusal(_tar(_layout_files(_index(*[big] * count), blobs)))
    assert "more than 16 MiB together" in message

    within = _index(*[node] * 10)
    assert (
        len(
            read_layout(
                io.BytesIO(_tar(_layout_files(within, blobs))), tag="1.0"
            ).plan.root.children
        )
        == 10
    )
