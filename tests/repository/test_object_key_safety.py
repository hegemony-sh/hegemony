# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Object keys stay inside their repository prefix, whatever the client names a file.

The bundled store maps keys to POSIX paths and collapses ``.`` and ``..``
components, so an upload named ``..`` would land under another key — another
tenant's prefix included. These tests pin the two guards: the filename
validator (a clear 400) and the key builder (a ``ValueError`` no caller may
swallow), plus the mapping of store-side key refusals to 400.
"""

from __future__ import annotations

import posixpath

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import HTTPException

from apps.api.routers.repositories import (
    MAX_OBJECT_FILENAME_BYTES,
    MAX_OBJECT_KEY_BYTES,
    MAX_OBJECT_KEY_CHARS,
    _build_object_key,
    _object_key_or_400,
    _put_object_or_400,
    _validate_object_filename,
)

SHA = "a" * 64


class TestValidateObjectFilename:
    @pytest.mark.parametrize(
        "filename",
        ["image.bin", "Report 2026 (final).pdf", "ünïcödé.txt", ".hidden", "...", "a..b", "x"],
    )
    def test_accepts_ordinary_names(self, filename: str) -> None:
        assert _validate_object_filename(filename) == filename

    @pytest.mark.parametrize("filename", ["", ".", ".."])
    def test_rejects_empty_and_dot_names(self, filename: str) -> None:
        with pytest.raises(HTTPException) as exc:
            _validate_object_filename(filename)
        assert exc.value.status_code == 400
        assert "'.' or '..'" in exc.value.detail

    @pytest.mark.parametrize(
        "filename",
        ["../../etc/passwd", "a/b.bin", "/abs.bin", "back\\slash.bin", "nul\x00.bin", "..\\..\\x"],
    )
    def test_rejects_path_separators_and_nul(self, filename: str) -> None:
        with pytest.raises(HTTPException) as exc:
            _validate_object_filename(filename)
        assert exc.value.status_code == 400
        assert "'/'" in exc.value.detail

    def test_rejects_names_longer_than_a_posix_filename(self) -> None:
        assert _validate_object_filename("x" * MAX_OBJECT_FILENAME_BYTES)
        with pytest.raises(HTTPException) as exc:
            _validate_object_filename("x" * (MAX_OBJECT_FILENAME_BYTES + 1))
        assert exc.value.status_code == 400
        # Measured in encoded bytes, not characters: 4-byte code points.
        with pytest.raises(HTTPException):
            _validate_object_filename("\U0001f600" * 64)


class TestBuildObjectKey:
    def test_joins_segments_without_double_slashes(self) -> None:
        key = _build_object_key("files/orgs/acme/", "file", SHA, "image.bin")
        assert key == f"files/orgs/acme/file/aa/{SHA}/image.bin"
        assert "//" not in key

    def test_key_normalizes_to_itself(self) -> None:
        key = _build_object_key("files", "file", SHA, "a..b")
        assert posixpath.normpath(key) == key

    @pytest.mark.parametrize("filename", ["..", ".", "../x", "a/b", "a\\b", "nul\x00"])
    def test_rejects_filenames_that_escape_their_segment(self, filename: str) -> None:
        with pytest.raises(ValueError):
            _build_object_key("files/orgs/acme", "file", SHA, filename)

    @pytest.mark.parametrize("prefix", ["files/../other", "files/./x", "./files"])
    def test_rejects_prefixes_with_dot_segments(self, prefix: str) -> None:
        """A prefix is trusted input, but a bad row must fail loudly, not resolve elsewhere."""
        with pytest.raises(ValueError):
            _build_object_key(prefix, "file", SHA, "image.bin")

    @pytest.mark.parametrize("file_type", ["..", "a/b", ""])
    def test_rejects_bad_type_segments(self, file_type: str) -> None:
        if file_type == "":
            # An empty type is dropped rather than refused (no ``//``).
            assert _build_object_key("files", file_type, SHA, "x") == f"files/aa/{SHA}/x"
            return
        with pytest.raises(ValueError):
            _build_object_key("files", file_type, SHA, "x")

    def test_rejects_keys_longer_than_the_store_allows(self) -> None:
        long_prefix = "/".join(["p" * 100] * 9)
        with pytest.raises(ValueError, match="exceeds"):
            _build_object_key(long_prefix, "file", SHA, "x" * 200)
        assert (
            len(_build_object_key("files", "file", SHA, "x" * 200).encode()) < MAX_OBJECT_KEY_BYTES
        )

    def test_rejects_keys_longer_than_the_stored_column(self) -> None:
        """StoredFile.object_key is String(500); a longer key would orphan the object."""
        from apps.api.models import StoredFile

        assert StoredFile.object_key.type.length == MAX_OBJECT_KEY_CHARS
        # A 255-char prefix and a 255-byte filename are both individually legal
        # (their own column limits) and together overshoot the key column.
        prefix = "/".join(["p" * 50] * 5)  # 254 chars
        filename = "f" * 180
        key_len = len(prefix) + len("/file/aa/") + 64 + 1 + len(filename)
        assert MAX_OBJECT_KEY_CHARS < key_len < MAX_OBJECT_KEY_BYTES
        with pytest.raises(ValueError, match="characters"):
            _build_object_key(prefix, "file", SHA, filename)
        # Exactly at the limit is accepted.
        room = MAX_OBJECT_KEY_CHARS - (len(prefix) + len("/file/aa/") + 64 + 1)
        assert len(_build_object_key(prefix, "file", SHA, "f" * room)) == MAX_OBJECT_KEY_CHARS
        with pytest.raises(ValueError, match="characters"):
            _build_object_key(prefix, "file", SHA, "f" * (room + 1))

    def test_traversal_can_never_reach_another_prefix(self) -> None:
        """The property the other tests approximate, stated directly."""
        for filename in ["..", "../..", "../../../orgs/victim/file", ".."]:
            with pytest.raises(ValueError):
                _build_object_key("files/orgs/attacker", "file", SHA, filename)
        key = _build_object_key("files/orgs/attacker", "file", SHA, "safe.bin")
        assert posixpath.normpath(key).startswith("files/orgs/attacker/")


class TestHttpMapping:
    def test_object_key_or_400_maps_value_error(self) -> None:
        with pytest.raises(HTTPException) as exc:
            _object_key_or_400("files", "file", SHA, "..")
        assert exc.value.status_code == 400

    @pytest.mark.parametrize(
        "code",
        [
            "KeyTooLongError",
            "InvalidObjectName",
            "DirectoryObjectContainsData",
            "ExistingObjectIsDirectory",
            "ObjectParentIsFile",
        ],
    )
    async def test_store_key_refusals_become_400(
        self, code: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _put(**_kwargs: object) -> None:
            raise ClientError(
                {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {}}, "PutObject"
            )

        monkeypatch.setattr("apps.api.routers.repositories.put_object_stream", _put)
        with pytest.raises(HTTPException) as exc:
            await _put_object_or_400(bucket="b", key="k", body=None, content_type="x", conn=None)
        assert exc.value.status_code == 400
        assert code in exc.value.detail

    async def test_other_store_errors_still_propagate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _put(**_kwargs: object) -> None:
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "no"}, "ResponseMetadata": {}},
                "PutObject",
            )

        monkeypatch.setattr("apps.api.routers.repositories.put_object_stream", _put)
        with pytest.raises(ClientError):
            await _put_object_or_400(bucket="b", key="k", body=None, content_type="x", conn=None)

    async def test_unreachable_store_becomes_503(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _put(**_kwargs: object) -> None:
            raise EndpointConnectionError(endpoint_url="http://s3:9000/b/k")

        monkeypatch.setattr("apps.api.routers.repositories.put_object_stream", _put)
        with pytest.raises(HTTPException) as exc:
            await _put_object_or_400(bucket="b", key="k", body=None, content_type="x", conn=None)
        assert exc.value.status_code == 503
        assert "unreachable" in exc.value.detail
