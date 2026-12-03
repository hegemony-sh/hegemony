#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz image archive import: :func:`hegemony_registry.services.oci_archive.read_layout`.

Input: an uploaded image archive. Anyone allowed to import an image into the
registry extension uploads a tar file, and the API reads its layout before
any byte reaches the registry. The first input byte picks the mode:

* below ``0x80``: the rest of the input is the archive itself, so tar
  parsing and every early refusal is exercised on raw bytes (the seeds are
  real archives);
* otherwise the bytes drive a builder that writes a well-formed tar holding
  an OCI layout whose manifests carry their true digests, then damages it
  (wrong sizes, missing members, foreign media types, nested and partial
  indexes, odd JSON, truncation), so the checks past the digest
  verification are reached too.

Oracle:

* :class:`ArchiveFormatError` is the only error that may escape: it is what
  the upload route turns into a 400 with its message, so anything else is a
  500 and an unexplained refusal.
* An accepted archive is consistent: every manifest's bytes match its
  descriptor's digest and size, and every blob the plan pushes is a member of
  the archive with the size the manifest gives.
* It finishes within the libFuzzer ``-timeout`` and ``-rss_limit_mb``.
"""

import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path
from typing import Any

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

with atheris.instrument_imports(include=["hegemony_registry.services.oci_archive"]):
    from hegemony_registry.services.oci_archive import (
        ArchiveFormatError,
        matches_digest,
        read_layout,
    )

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar"
MEDIA_TYPES = (
    OCI_INDEX,
    OCI_MANIFEST,
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    OCI_CONFIG,
    "",
    "text/plain",
)
TAGS = ("latest", "3.20", "registry.example/library/alpine:3.20", "")


def _digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


class _Builder:
    """Write an OCI layout archive whose shape the fuzzer chooses."""

    def __init__(self, fdp: atheris.FuzzedDataProvider) -> None:
        self.fdp = fdp
        self.members: dict[str, bytes] = {}

    def blob(self, body: bytes) -> str:
        digest = _digest(body)
        if self.fdp.ConsumeIntInRange(0, 15):  # usually present
            self.members["blobs/sha256/" + digest.split(":", 1)[1]] = body
        return digest

    def descriptor(self, media_type: str, body: bytes) -> dict[str, Any]:
        size = len(body)
        if not self.fdp.ConsumeIntInRange(0, 15):
            size += self.fdp.ConsumeIntInRange(-2, 2)
        entry: dict[str, Any] = {
            "mediaType": media_type,
            "digest": self.blob(body),
            "size": size,
        }
        if self.fdp.ConsumeBool():
            entry["annotations"] = {
                "org.opencontainers.image.ref.name": self.fdp.PickValueInList(list(TAGS)),
            }
        if self.fdp.ConsumeBool():
            entry["platform"] = {
                "os": self.fdp.PickValueInList(["linux", "unknown", "windows"]),
                "architecture": self.fdp.PickValueInList(["amd64", "arm64", "unknown"]),
            }
        return entry

    def manifest(self, depth: int) -> dict[str, Any]:
        """A manifest or an index, its blobs written; returns its descriptor."""
        if depth < 3 and self.fdp.ConsumeIntInRange(0, 3) == 0:
            children = [self.manifest(depth + 1) for _ in range(self.fdp.ConsumeIntInRange(0, 3))]
            document: dict[str, Any] = {"schemaVersion": 2, "manifests": children}
            media_type = OCI_INDEX
        else:
            config = self.descriptor(OCI_CONFIG, self.fdp.ConsumeBytes(8) or b"{}")
            layers = [
                self.descriptor(OCI_LAYER, self.fdp.ConsumeBytes(16))
                for _ in range(self.fdp.ConsumeIntInRange(0, 3))
            ]
            document = {"schemaVersion": 2, "config": config, "layers": layers}
            media_type = OCI_MANIFEST
        if self.fdp.ConsumeIntInRange(0, 7) == 0:
            media_type = self.fdp.PickValueInList(list(MEDIA_TYPES))
        if self.fdp.ConsumeBool():
            document["mediaType"] = media_type
        if self.fdp.ConsumeIntInRange(0, 15) == 0:
            document = self.fdp.PickValueInList([[], None, "text", {"manifests": "x"}])
        body = json.dumps(document).encode()
        return self.descriptor(media_type, body)

    def build(self) -> bytes:
        layout = self.fdp.PickValueInList(
            [
                b'{"imageLayoutVersion": "1.0.0"}',
                b'{"imageLayoutVersion": "1.0.0"}',
                b'{"imageLayoutVersion": "2.0.0"}',
                b"[]",
                None,
            ]
        )
        if layout is None:
            layout = self.fdp.ConsumeBytes(self.fdp.ConsumeIntInRange(0, 64))
        if self.fdp.ConsumeIntInRange(0, 15):
            self.members["oci-layout"] = layout
        images = [self.manifest(0) for _ in range(self.fdp.ConsumeIntInRange(0, 3))]
        index: Any = {"schemaVersion": 2, "manifests": images}
        if self.fdp.ConsumeIntInRange(0, 15) == 0:
            index = {"schemaVersion": 2, "manifests": [self.fdp.ConsumeUnicode(8)]}
        if self.fdp.ConsumeIntInRange(0, 15):
            self.members["index.json"] = json.dumps(index).encode()
        if self.fdp.ConsumeIntInRange(0, 15) == 0:
            self.members["manifest.json"] = b"[]"
        prefix = self.fdp.PickValueInList(["", "./", "/"])
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name, body in self.members.items():
                info = tarfile.TarInfo(prefix + name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        archive = out.getvalue()
        if self.fdp.ConsumeIntInRange(0, 7) == 0:
            archive = archive[: self.fdp.ConsumeIntInRange(0, len(archive))]
        return archive


def _check_consistent(fileobj: io.BytesIO, layout: Any) -> None:
    for node in layout.plan.manifests:
        descriptor = node.descriptor
        assert len(node.body) == descriptor.size, f"{descriptor.digest} has the wrong size"
        assert matches_digest(node.body, descriptor.digest), f"{descriptor.digest} mismatch"
    for blob in layout.plan.blobs:
        member = layout.member(blob)
        assert member.size == blob.size, f"blob {blob.digest} has the wrong size"
        fileobj.seek(member.offset)
        assert len(fileobj.read(member.size)) == member.size, f"blob {blob.digest} is truncated"


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    """Run one input against the oracle in the module docstring."""
    if not data:
        return
    if data[0] < 0x80:
        archive, tag = data[1:], "latest"
    else:
        fdp = atheris.FuzzedDataProvider(data[1:])
        tag = fdp.PickValueInList(list(TAGS))
        archive = _Builder(fdp).build()
    fileobj = io.BytesIO(archive)
    try:
        layout = read_layout(fileobj, tag=tag)
    except ArchiveFormatError:
        return
    _check_consistent(fileobj, layout)


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
