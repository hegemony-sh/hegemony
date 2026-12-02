# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""OCI image layout archives: the format of image import and export.

An archive is a tar file holding an OCI image layout: ``oci-layout``,
``index.json`` naming the image, and every manifest, configuration and layer
under ``blobs/<algorithm>/<hex>``. It is what ``docker save`` writes on
Docker 25 and later and what ``skopeo copy … oci-archive:<file>`` reads and
writes; ``docker load`` reads it back. An export also writes Docker's own
``manifest.json`` for a single-platform image, so older daemons load it too.

This module knows the format and nothing about where bytes come from or go:

* Reading (import): :func:`read_layout` takes a seekable binary file (a
  spooled upload), lists the tar's
  members without reading their contents, checks that it is an OCI layout,
  picks the image, verifies every manifest against its digest and every
  blob's size, and returns an :class:`ImagePlan` with the member offsets the
  push reads the blobs from. Anything else is an :class:`ArchiveFormatError`
  whose message says what the archive is and which formats are accepted.
* Writing (export): :func:`export_entries` lays out the archive for an image
  plan (the manifests' exact bytes in memory, every other blob streamed),
  :func:`archive_size` gives its exact size before a byte is written, and
  :func:`write_archive` yields it chunk by chunk, writing the tar headers
  itself and checking each streamed blob's digest on the way. Nothing is
  ever held whole in memory but the manifests.

Index manifests whose children are not all in an archive (``docker save``
with the containerd image store keeps the registry's multi-platform index
but only the platforms pulled) are reduced to the children present, and the
plan says so in its notes; an index that lists a reduced one is rewritten
to list it by its new digest.

Either way, an image's manifests are held to :data:`MAX_MANIFESTS` and
:data:`MAX_MANIFEST_TOTAL_BYTES` (:class:`ManifestBudget`), as all of them
stay in memory while the image moves.
"""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, BinaryIO

OCI_LAYOUT_FILE = "oci-layout"
INDEX_FILE = "index.json"
DOCKER_MANIFEST_FILE = "manifest.json"
OCI_LAYOUT_VERSION = "1.0.0"

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX_TYPES = frozenset({OCI_INDEX, DOCKER_MANIFEST_LIST})
IMAGE_MANIFEST_TYPES = frozenset({OCI_MANIFEST, DOCKER_MANIFEST})
MANIFEST_TYPES = INDEX_TYPES | IMAGE_MANIFEST_TYPES
#: Configuration media types of runnable images, the ones ``docker load`` reads.
IMAGE_CONFIG_TYPES = frozenset(
    {
        "application/vnd.oci.image.config.v1+json",
        "application/vnd.docker.container.image.v1+json",
    }
)

#: The tag an OCI layout names an image by (``3.20``), and the full reference
#: containerd and Docker name it by (``registry.example/library/alpine:3.20``).
REF_NAME_ANNOTATION = "org.opencontainers.image.ref.name"
CONTAINERD_NAME_ANNOTATION = "io.containerd.image.name"
#: How buildx marks an index's attestation manifests (not a platform image).
DOCKER_REFERENCE_TYPE_ANNOTATION = "vnd.docker.reference.type"

#: The largest manifest, index or layout file read into memory. The OCI
#: distribution spec suggests registries accept manifests up to 4 MiB.
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
#: Manifests and indexes one image may have, and their bytes together. Every
#: one stays in memory while the image moves, and an index may list the same
#: manifest many times: without these, a small crafted index could make the
#: API hold gigabytes. Real images have a few dozen manifests of a few KiB.
MAX_MANIFESTS = 1000
MAX_MANIFEST_TOTAL_BYTES = 16 * 1024 * 1024
#: Indexes nested in indexes, at most (an image index of indexes is legal and rare).
MAX_INDEX_DEPTH = 4
#: Members a tar may have before it is refused as not an image archive (an
#: image archive has a few per blob; tarfile keeps every header in memory).
MAX_MEMBERS = 10_000

ACCEPTED_FORMATS = (
    "an OCI image layout archive (a .tar file), as `docker save` writes it on Docker 25 "
    "or later, or `skopeo copy docker://<image> oci-archive:<file>`"
)

_BLOCK = tarfile.BLOCKSIZE
_DIGEST_RE = re.compile(r"^(sha256:[a-f0-9]{64}|sha512:[a-f0-9]{128})$")
_GZIP_MAGIC = b"\x1f\x8b"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


class ArchiveFormatError(ValueError):
    """The archive is not an image archive the import takes; the message says why."""


def digest_of(data: bytes, algorithm: str = "sha256") -> str:
    """The OCI digest of some bytes."""
    return f"{algorithm}:{hashlib.new(algorithm, data).hexdigest()}"


def is_digest(value: str) -> bool:
    """Whether a value is a digest this module reads (``sha256:…`` or ``sha512:…``)."""
    return bool(_DIGEST_RE.match(value))


def matches_digest(data: bytes, digest: str) -> bool:
    """Whether bytes hash to a digest, with the algorithm the digest names."""
    return is_digest(digest) and digest_of(data, digest.split(":", 1)[0]) == digest


def new_hasher(digest: str) -> Any:
    """A hash object for the algorithm a digest names."""
    return hashlib.new(digest.split(":", 1)[0])


# ---------------------------------------------------------------------------
# Descriptors and manifests
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Descriptor:
    """What a manifest says about one piece of content: its type, digest and size."""

    media_type: str
    digest: str
    size: int
    annotations: dict[str, str] = field(default_factory=dict, compare=False, hash=False)
    platform: dict[str, Any] | None = field(default=None, compare=False, hash=False)

    @property
    def blob_path(self) -> str:
        """Where an OCI layout keeps the content."""
        algorithm, hex_digest = self.digest.split(":", 1)
        return f"blobs/{algorithm}/{hex_digest}"

    @property
    def platform_label(self) -> str:
        """``linux/arm64/v8``, ``attestation`` or ``unknown``, for messages and notes."""
        if self.annotations.get(DOCKER_REFERENCE_TYPE_ANNOTATION) == "attestation-manifest":
            return "attestation"
        platform = self.platform or {}
        parts = [str(platform.get(key)) for key in ("os", "architecture", "variant")]
        label = "/".join(part for part in parts if part and part != "None")
        return label or "unknown"

    @property
    def is_attestation(self) -> bool:
        """Whether an index entry is an attestation manifest rather than a platform image."""
        if self.annotations.get(DOCKER_REFERENCE_TYPE_ANNOTATION) == "attestation-manifest":
            return True
        platform = self.platform or {}
        return platform.get("os") == "unknown" and platform.get("architecture") == "unknown"

    @classmethod
    def parse(cls, value: Any, where: str) -> Descriptor:
        """A descriptor from its JSON form, refusing anything malformed."""
        if not isinstance(value, dict):
            raise ArchiveFormatError(f"{where} has an entry that is not a descriptor")
        media_type = value.get("mediaType")
        digest = value.get("digest")
        size = value.get("size")
        if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
            raise ArchiveFormatError(f"{where} names a blob by an unsupported digest: {digest!r}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ArchiveFormatError(f"{where} gives {digest} no valid size")
        annotations = value.get("annotations")
        platform = value.get("platform")
        return cls(
            media_type=media_type if isinstance(media_type, str) else "",
            digest=digest,
            size=size,
            annotations=(
                {str(k): str(v) for k, v in annotations.items()}
                if isinstance(annotations, dict)
                else {}
            ),
            platform=platform if isinstance(platform, dict) else None,
        )


def parse_manifest(body: bytes, media_type_hint: str, where: str) -> tuple[str, dict[str, Any]]:
    """The media type and JSON of a manifest or an index.

    The document's own ``mediaType`` wins over the one its descriptor (or the
    registry's Content-Type) gave; a document with neither is recognised by
    its shape, as OCI manifests may leave the field out.
    """
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError, UnicodeDecodeError for bytes that are not UTF-8,
        # the ValueError for an integer too long to convert, and the
        # RecursionError for arrays or objects nested too deeply to decode.
        raise ArchiveFormatError(f"{where} is not a JSON manifest") from exc
    if not isinstance(data, dict):
        raise ArchiveFormatError(f"{where} is not a JSON manifest")
    declared = data.get("mediaType")
    media_type = declared if isinstance(declared, str) and declared else media_type_hint
    if not media_type:
        if isinstance(data.get("manifests"), list):
            media_type = OCI_INDEX
        elif "config" in data and isinstance(data.get("layers"), list):
            media_type = OCI_MANIFEST
    if media_type not in MANIFEST_TYPES:
        raise ArchiveFormatError(
            f"{where} has the media type {media_type or 'none'!r}, which is not an image "
            "manifest or index"
        )
    return media_type, data


def index_children(data: dict[str, Any], where: str) -> list[Descriptor]:
    """The manifests an index lists."""
    entries = data.get("manifests")
    if not isinstance(entries, list):
        raise ArchiveFormatError(f"{where} lists no manifests")
    return [Descriptor.parse(entry, where) for entry in entries]


def manifest_blobs(data: dict[str, Any], where: str) -> list[Descriptor]:
    """An image manifest's configuration and layers, in that order."""
    layers = data.get("layers")
    if not isinstance(layers, list):
        raise ArchiveFormatError(f"{where} lists no layers")
    return [Descriptor.parse(data.get("config"), where)] + [
        Descriptor.parse(layer, where) for layer in layers
    ]


@dataclass(frozen=True, slots=True)
class ManifestNode:
    """A manifest or index with its exact bytes, and what it refers to."""

    descriptor: Descriptor
    body: bytes
    children: tuple[ManifestNode, ...] = ()
    blobs: tuple[Descriptor, ...] = ()

    @property
    def is_index(self) -> bool:
        """Whether this is an index (its children are manifests) rather than one image."""
        return self.descriptor.media_type in INDEX_TYPES

    def post_order(self) -> list[ManifestNode]:
        """Every manifest of the graph, children before the index listing them (push order)."""
        found: list[ManifestNode] = []
        for child in self.children:
            found.extend(child.post_order())
        found.append(self)
        return found


@dataclass(frozen=True, slots=True)
class ImagePlan:
    """One image: its manifest graph and the blobs the graph refers to."""

    root: ManifestNode
    notes: tuple[str, ...] = ()

    @property
    def manifests(self) -> list[ManifestNode]:
        """Every manifest and index, each once, children first."""
        seen: set[str] = set()
        unique: list[ManifestNode] = []
        for node in self.root.post_order():
            if node.descriptor.digest not in seen:
                seen.add(node.descriptor.digest)
                unique.append(node)
        return unique

    @property
    def blobs(self) -> list[Descriptor]:
        """Every configuration and layer the manifests refer to, each once, in push order."""
        seen: set[str] = set()
        unique: list[Descriptor] = []
        for node in self.manifests:
            for blob in node.blobs:
                if blob.digest not in seen:
                    seen.add(blob.digest)
                    unique.append(blob)
        return unique

    @property
    def total_bytes(self) -> int:
        """The image's bytes: its blobs and its manifests."""
        return sum(blob.size for blob in self.blobs) + sum(
            node.descriptor.size for node in self.manifests
        )

    def single_image(self) -> ManifestNode | None:
        """The one runnable image this plan holds, if it holds exactly one platform."""
        if not self.root.is_index:
            return self.root
        images = [
            child
            for child in self.root.children
            if not child.is_index and not child.descriptor.is_attestation
        ]
        return images[0] if len(images) == 1 else None


def verify_manifest(descriptor: Descriptor, body: bytes, where: str) -> None:
    """Refuse manifest bytes that are not what their descriptor says."""
    if len(body) != descriptor.size or not matches_digest(body, descriptor.digest):
        raise ArchiveFormatError(f"{where} does not match its digest {descriptor.digest}")


class ManifestBudget:
    """What one image's manifest graph may hold in all, counted while it is walked.

    Every manifest read counts, and one listed twice counts twice: each
    listing is a node of the plan, with its own bytes.
    """

    def __init__(self) -> None:
        self.count = 0
        self.total_bytes = 0

    def take(self, size: int, where: str) -> None:
        """Count one more manifest of ``size`` bytes, refusing it beyond the limits."""
        self.count += 1
        self.total_bytes += size
        if self.count > MAX_MANIFESTS:
            raise ArchiveFormatError(
                f"The image has more than {MAX_MANIFESTS} manifests and indexes (at {where}); "
                "an image may have that many at most."
            )
        if self.total_bytes > MAX_MANIFEST_TOTAL_BYTES:
            raise ArchiveFormatError(
                "The image's manifests and indexes are more than "
                f"{MAX_MANIFEST_TOTAL_BYTES / 1024 / 1024:g} MiB together (at {where}); an "
                "image may have that much at most."
            )


def reduce_index(
    descriptor: Descriptor,
    data: dict[str, Any],
    present: set[str],
    replaced: dict[str, Descriptor] | None = None,
) -> tuple[Descriptor, bytes]:
    """An index of only the listed manifests that are ``present``, as new bytes.

    An entry in ``replaced`` (a nested index that was reduced itself) is
    pointed at its new digest and size, so the index lists what is pushed.
    """
    entries: list[dict[str, Any]] = []
    for entry in data.get("manifests", []):
        if not isinstance(entry, dict) or entry.get("digest") not in present:
            continue
        new = (replaced or {}).get(entry["digest"])
        entries.append(entry if new is None else {**entry, "digest": new.digest, "size": new.size})
    reduced = dict(data)
    reduced["manifests"] = entries
    body = json.dumps(reduced, separators=(",", ":")).encode()
    return (
        Descriptor(
            descriptor.media_type,
            digest_of(body),
            len(body),
            descriptor.annotations,
            descriptor.platform,
        ),
        body,
    )


# ---------------------------------------------------------------------------
# Reading an archive (import)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Member:
    """A regular file in the tar: where its contents start and how long they are."""

    name: str
    offset: int
    size: int


@dataclass(frozen=True, slots=True)
class LayoutArchive:
    """An archive read for import: the image to push and where each blob is in the tar."""

    plan: ImagePlan
    members: dict[str, Member]

    def member(self, descriptor: Descriptor) -> Member:
        """The tar member holding a blob (present: :func:`read_layout` checked them all)."""
        return self.members[descriptor.blob_path]


def _member_name(name: str) -> str:
    while name.startswith("./"):
        name = name[2:]
    return name.lstrip("/")


def list_members(fileobj: BinaryIO) -> dict[str, Member]:
    """The tar's regular files by name, without reading their contents.

    Sniffs the first bytes first, so a compressed archive or another kind of
    file is told apart from a damaged one.
    """
    head = fileobj.read(_BLOCK)
    fileobj.seek(0)
    if not head:
        raise ArchiveFormatError(f"The archive is empty. The import takes {ACCEPTED_FORMATS}.")
    if head.startswith(_GZIP_MAGIC):
        raise ArchiveFormatError(
            "The archive is compressed with gzip; decompress it first (gunzip). "
            f"The import takes {ACCEPTED_FORMATS}."
        )
    if head.startswith(_ZSTD_MAGIC):
        raise ArchiveFormatError(
            "The archive is compressed with zstd; decompress it first (zstd -d). "
            f"The import takes {ACCEPTED_FORMATS}."
        )
    members: dict[str, Member] = {}
    try:
        with tarfile.open(fileobj=fileobj, mode="r:") as tar:
            count = 0
            while (info := tar.next()) is not None:
                count += 1
                if count > MAX_MEMBERS:
                    raise ArchiveFormatError(
                        f"The archive has more than {MAX_MEMBERS} files; it is not an image archive."
                    )
                if info.isreg():
                    name = _member_name(info.name)
                    members[name] = Member(name=name, offset=info.offset_data, size=info.size)
    except tarfile.ReadError as exc:
        raise ArchiveFormatError(
            f"The file is not a tar archive, or it is damaged ({exc}). "
            f"The import takes {ACCEPTED_FORMATS}."
        ) from exc
    except tarfile.TarError as exc:
        raise ArchiveFormatError(f"The archive could not be read: {exc}") from exc
    return members


def read_member(fileobj: BinaryIO, member: Member, *, limit: int = MAX_MANIFEST_BYTES) -> bytes:
    """A small member's contents (a manifest, a layout file), refusing large ones."""
    if member.size > limit:
        raise ArchiveFormatError(
            f"{member.name} is {member.size} bytes, more than a manifest may have ({limit})"
        )
    fileobj.seek(member.offset)
    data = fileobj.read(member.size)
    if len(data) != member.size:
        raise ArchiveFormatError(f"The archive ends inside {member.name}; it is truncated.")
    return data


def _ref_names(descriptor: Descriptor) -> list[str]:
    return [
        value
        for value in (
            descriptor.annotations.get(REF_NAME_ANNOTATION),
            descriptor.annotations.get(CONTAINERD_NAME_ANNOTATION),
        )
        if value
    ]


def _matches_tag(descriptor: Descriptor, tag: str) -> bool:
    for name in _ref_names(descriptor):
        if name == tag:
            return True
        # A full reference (registry/repository:tag) carries the tag after the
        # last colon that follows the last slash.
        last = name.rsplit("/", 1)[-1]
        if ":" in last and last.rsplit(":", 1)[1] == tag:
            return True
    return False


def select_image(entries: list[Descriptor], tag: str) -> Descriptor:
    """The image an import takes from ``index.json``: the only one, or the one tagged ``tag``."""
    if not entries:
        raise ArchiveFormatError("The archive's index.json lists no image.")
    if len(entries) == 1:
        return entries[0]
    matching = [entry for entry in entries if _matches_tag(entry, tag)]
    if len(matching) == 1:
        return matching[0]
    names = sorted(
        {_ref_names(entry)[0] if _ref_names(entry) else entry.digest for entry in entries}
    )
    raise ArchiveFormatError(
        f"The archive holds {len(entries)} images ({', '.join(names[:10])}) and "
        f"{'none' if not matching else 'more than one'} is named by the tag {tag!r}. Import "
        "with the tag of the one you want, or save one image per archive."
    )


def _reduced_note(listed: list[Descriptor], present: list[Descriptor]) -> str:
    """Say which platforms an archive left out of an index (``docker save`` of one platform)."""

    def platforms(entries: list[Descriptor]) -> list[str]:
        return list(
            dict.fromkeys(entry.platform_label for entry in entries if not entry.is_attestation)
        )

    kept = platforms(present)
    missing = [label for label in platforms(listed) if label not in kept]
    if not missing:
        return (
            "The archive holds the image's platforms but not all of its attestations; the "
            "tag points at an index without the missing ones."
        )
    return (
        f"The archive holds {len(kept)} of the {len(kept) + len(missing)} platforms its index "
        f"lists ({', '.join(kept) or 'none'}); the tag points at an index of those. Not in "
        f"the archive: {', '.join(missing)}."
    )


def read_layout(fileobj: BinaryIO, *, tag: str) -> LayoutArchive:
    """Read an archive for import: check the layout, pick the image, verify what is cheap.

    Every manifest is read and checked against its digest; every blob must
    be in the archive with the size its descriptor gives (its digest is
    checked while it is pushed). An index whose listed manifests are not
    all in the archive is reduced to those that are, and an index listing
    a reduced one is rewritten to list it by its new digest. The graph is
    held to :data:`MAX_MANIFESTS` and :data:`MAX_MANIFEST_TOTAL_BYTES`.
    """
    members = list_members(fileobj)
    if INDEX_FILE not in members or OCI_LAYOUT_FILE not in members:
        if DOCKER_MANIFEST_FILE in members:
            raise ArchiveFormatError(
                "This is a `docker save` archive from Docker before version 25 (it has a "
                "manifest.json but no OCI index.json). Save the image with Docker 25 or later, "
                "or convert the archive: skopeo copy docker-archive:<file> "
                f"oci-archive:<new file>. The import takes {ACCEPTED_FORMATS}."
            )
        raise ArchiveFormatError(
            "The archive is not an OCI image layout: it has no oci-layout and index.json at "
            f"its top. The import takes {ACCEPTED_FORMATS}."
        )
    # Read outside the try: read_member's own refusals (too large, truncated)
    # are ArchiveFormatErrors, which are ValueErrors too, and say more.
    layout_body = read_member(fileobj, members[OCI_LAYOUT_FILE], limit=4096)
    try:
        layout = json.loads(layout_body)
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError, UnicodeDecodeError for bytes that are not UTF-8,
        # and the RecursionError Python 3.11 raises for arrays nested more
        # deeply than its recursion limit, which 4096 bytes can reach.
        raise ArchiveFormatError("The archive's oci-layout file is not JSON.") from exc
    version = layout.get("imageLayoutVersion") if isinstance(layout, dict) else None
    if version != OCI_LAYOUT_VERSION:
        raise ArchiveFormatError(
            f"The archive is an OCI image layout of version {version!r}; the import reads "
            f"version {OCI_LAYOUT_VERSION}."
        )
    _media_type, index = parse_manifest(
        read_member(fileobj, members[INDEX_FILE]), OCI_INDEX, "The archive's index.json"
    )
    top = select_image(index_children(index, "The archive's index.json"), tag)
    notes: list[str] = []
    budget = ManifestBudget()

    def load(descriptor: Descriptor, depth: int) -> ManifestNode:
        where = f"Manifest {descriptor.digest}"
        member = members.get(descriptor.blob_path)
        if member is None:
            raise ArchiveFormatError(f"The archive lacks {where}, which its index names.")
        budget.take(member.size, where)
        body = read_member(fileobj, member)
        verify_manifest(descriptor, body, where)
        media_type, data = parse_manifest(body, descriptor.media_type, where)
        typed = Descriptor(
            media_type,
            descriptor.digest,
            descriptor.size,
            descriptor.annotations,
            descriptor.platform,
        )
        if media_type in INDEX_TYPES:
            if depth >= MAX_INDEX_DEPTH:
                raise ArchiveFormatError(f"{where} nests indexes deeper than {MAX_INDEX_DEPTH}.")
            listed = index_children(data, where)
            present = [child for child in listed if child.blob_path in members]
            if not present:
                raise ArchiveFormatError(
                    f"{where} lists {len(listed)} images and the archive holds none of them."
                )
            children = tuple(load(child, depth + 1) for child in present)
            # A child index that was reduced has a new digest: this index must
            # list that one, or the registry refuses it for a child it lacks.
            replaced = {
                entry.digest: node.descriptor
                for entry, node in zip(present, children, strict=True)
                if node.descriptor.digest != entry.digest
            }
            if len(present) < len(listed) or replaced:
                typed, body = reduce_index(
                    typed, data, {child.digest for child in present}, replaced
                )
            if len(present) < len(listed):
                notes.append(_reduced_note(listed, present))
            return ManifestNode(descriptor=typed, body=body, children=children)
        blobs = tuple(manifest_blobs(data, where))
        for blob in blobs:
            blob_member = members.get(blob.blob_path)
            if blob_member is None:
                raise ArchiveFormatError(
                    f"The archive lacks blob {blob.digest}, which {where} refers to."
                )
            if blob_member.size != blob.size:
                raise ArchiveFormatError(
                    f"Blob {blob.digest} is {blob_member.size} bytes in the archive; {where} "
                    f"says {blob.size}."
                )
        return ManifestNode(descriptor=typed, body=body, blobs=blobs)

    root = load(top, 0)
    return LayoutArchive(plan=ImagePlan(root=root, notes=tuple(notes)), members=members)


# ---------------------------------------------------------------------------
# Writing an archive (export)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArchiveEntry:
    """One member of an archive being written."""

    name: str
    size: int
    #: The contents, for what is held in memory (layout files, manifests).
    data: bytes | None = None
    #: The blob to stream, for everything else.
    blob: Descriptor | None = None
    directory: bool = False


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _held(name: str, data: bytes) -> ArchiveEntry:
    return ArchiveEntry(name, len(data), data=data)


def export_entries(plan: ImagePlan, *, reference: str, tag: str) -> list[ArchiveEntry]:
    """The members of an export archive, in the order they are written.

    ``reference`` is the image's full name with its tag
    (``registry.hegemony.internal/orgs/acme/tools/net:1.0``): ``docker load``
    names the image after it. The layout files and manifests come first, so
    a reader that stops early has the whole graph; layers come last.
    """
    root = plan.root.descriptor
    index_entry: dict[str, Any] = {
        "mediaType": root.media_type,
        "digest": root.digest,
        "size": root.size,
        "annotations": {CONTAINERD_NAME_ANNOTATION: reference, REF_NAME_ANNOTATION: tag},
    }
    index = _json({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [index_entry]})
    entries = [
        _held(OCI_LAYOUT_FILE, _json({"imageLayoutVersion": OCI_LAYOUT_VERSION})),
        _held(INDEX_FILE, index),
    ]
    image = plan.single_image()
    if image is not None and image.blobs and image.blobs[0].media_type in IMAGE_CONFIG_TYPES:
        # Docker's own manifest.json, which a daemon before version 25 loads.
        legacy = [
            {
                "Config": image.blobs[0].blob_path,
                "RepoTags": [reference],
                "Layers": [layer.blob_path for layer in image.blobs[1:]],
            }
        ]
        entries.append(_held(DOCKER_MANIFEST_FILE, _json(legacy)))
    algorithms = sorted(
        {node.descriptor.digest.split(":")[0] for node in plan.manifests}
        | {blob.digest.split(":")[0] for blob in plan.blobs}
    )
    entries.append(ArchiveEntry("blobs", 0, directory=True))
    entries.extend(
        ArchiveEntry(f"blobs/{algorithm}", 0, directory=True) for algorithm in algorithms
    )
    written: set[str] = set()
    for node in plan.manifests:
        written.add(node.descriptor.digest)
        entries.append(_held(node.descriptor.blob_path, node.body))
    # Configurations before layers: small first, as for the manifests.
    configs = [node.blobs[0] for node in plan.manifests if node.blobs]
    for blob in [*configs, *plan.blobs]:
        if blob.digest not in written:
            written.add(blob.digest)
            entries.append(ArchiveEntry(blob.blob_path, blob.size, blob=blob))
    return entries


def tar_header(entry: ArchiveEntry) -> bytes:
    """The tar header of one member; a PAX header ahead of it for a member over 8 GiB."""
    info = tarfile.TarInfo(entry.name)
    info.type = tarfile.DIRTYPE if entry.directory else tarfile.REGTYPE
    info.size = 0 if entry.directory else entry.size
    info.mode = 0o755 if entry.directory else 0o644
    # A fixed time and owner: the same image always makes the same archive.
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info.tobuf(format=tarfile.PAX_FORMAT, encoding="utf-8", errors="strict")


def _padding(size: int) -> int:
    return -size % _BLOCK


def archive_size(entries: list[ArchiveEntry]) -> int:
    """The archive's exact size in bytes, the two zero blocks that end it included."""
    return sum(len(tar_header(entry)) + entry.size + _padding(entry.size) for entry in entries) + (
        2 * _BLOCK
    )


class BlobDigestMismatch(Exception):
    """A streamed blob was not what its digest says (the registry served other bytes)."""


async def write_archive(
    entries: list[ArchiveEntry], open_blob: Callable[[Descriptor], AsyncIterable[bytes]]
) -> AsyncIterator[bytes]:
    """The archive, chunk by chunk: headers written here, blobs streamed through ``open_blob``.

    Each streamed blob is hashed on the way; one that does not match its
    digest or size raises :class:`BlobDigestMismatch` before its last chunk
    is yielded, so the archive is never completed with wrong contents.
    """
    for entry in entries:
        yield tar_header(entry)
        if entry.data is not None:
            yield entry.data
        elif entry.blob is not None:
            blob = entry.blob
            hasher = new_hasher(blob.digest)
            received = 0
            pending: bytes | None = None
            async for chunk in open_blob(blob):
                if not chunk:
                    continue
                if pending is not None:
                    yield pending
                hasher.update(chunk)
                received += len(chunk)
                if received > blob.size:
                    raise BlobDigestMismatch(
                        f"The registry served more than the {blob.size} bytes of {blob.digest}"
                    )
                pending = chunk
            actual = f"{blob.digest.split(':')[0]}:{hasher.hexdigest()}"
            if received != blob.size or actual != blob.digest:
                raise BlobDigestMismatch(
                    f"The registry served {received} bytes for {blob.digest} that hash to {actual}"
                )
            if pending is not None:
                yield pending
        padding = _padding(entry.size)
        if padding:
            yield b"\0" * padding
    yield b"\0" * (2 * _BLOCK)
