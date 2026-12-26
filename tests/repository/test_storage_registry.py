# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Storage-kind registry: registration invariants and config validation."""

from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel, ConfigDict, Field

from apps.api.services.storage import (
    StorageKindValidationError,
    get_storage_kind,
    is_known_storage_kind,
    known_storage_kind_names,
    list_storage_kinds,
    validate_storage_config,
)
from apps.api.services.storage.registry import (
    _STORAGE_KINDS,
    StorageKindPluginRegistry,
    register_storage_kind,
)
from apps.api.services.storage.s3 import (
    S3RepositoryConfig,
    direct_download_url,
    uses_custom_credentials,
)

VALID_SECRET_REF = "{{ secret('vault://orgs/shared/secrets/objectstore/access-key') }}"
OTHER_SECRET_REF = "{{ secret('vault://orgs/shared/secrets/objectstore/secret-key') }}"


class _DummyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_ref: str | None = Field(None, json_schema_extra={"x_secret_ref": True})


async def _dummy_resolve(db, repo):  # pragma: no cover - registration fixture
    raise NotImplementedError


async def _dummy_test(repo, conn):  # pragma: no cover - registration fixture
    raise NotImplementedError


@pytest.fixture
def scratch_kind():
    """Register a throwaway kind and clean it up afterwards."""

    def _register(kind: str, *, hidden: bool = False) -> None:
        register_storage_kind(
            kind=kind,
            display_name="Scratch",
            description="test-only kind",
            config_model=_DummyConfig,
            resolve_connection=_dummy_resolve,
            test_connection=_dummy_test,
            hidden=hidden,
        )

    registered: list[str] = []

    def _tracked(kind: str, *, hidden: bool = False) -> None:
        _register(kind, hidden=hidden)
        registered.append(kind)

    yield _tracked
    for kind in registered:
        _STORAGE_KINDS.pop(kind, None)


class TestRegistry:
    def test_builtin_s3_is_registered(self):
        assert is_known_storage_kind("s3")
        info = get_storage_kind("s3")
        assert info is not None
        assert info.config_model is S3RepositoryConfig
        assert info.sensitive_fields == frozenset({"access_key_id_ref", "secret_access_key_ref"})
        assert "s3" in known_storage_kind_names()

    def test_sensitive_fields_derived_from_x_secret_ref_marker(self, scratch_kind):
        scratch_kind("scratch-marker")
        info = get_storage_kind("scratch-marker")
        assert info is not None
        assert info.sensitive_fields == frozenset({"token_ref"})
        assert info.config_schema["properties"]["token_ref"]["x_secret_ref"] is True

    def test_duplicate_kind_rejected(self, scratch_kind):
        scratch_kind("scratch-dup")
        with pytest.raises(ValueError, match="already registered"):
            scratch_kind("scratch-dup")

    def test_plugin_facade_registers_like_builtin(self):
        registry = StorageKindPluginRegistry()
        assert registry.api_version == 1
        try:
            registry.register_storage_kind(
                kind="scratch-plugin",
                display_name="Plugin",
                description="from facade",
                config_model=_DummyConfig,
                resolve_connection=_dummy_resolve,
                test_connection=_dummy_test,
            )
            assert is_known_storage_kind("scratch-plugin")
        finally:
            _STORAGE_KINDS.pop("scratch-plugin", None)

    def test_hidden_kinds_filtered_from_listing(self, scratch_kind):
        scratch_kind("scratch-hidden", hidden=True)
        listed = {info.kind for info in list_storage_kinds()}
        assert "scratch-hidden" not in listed
        listed_all = {info.kind for info in list_storage_kinds(include_hidden=True)}
        assert "scratch-hidden" in listed_all
        assert "scratch-hidden" not in known_storage_kind_names()


class TestValidateStorageConfig:
    def test_unknown_kind(self):
        with pytest.raises(StorageKindValidationError, match="Unknown file repository kind"):
            validate_storage_config("carrier-pigeon", {})

    def test_empty_config_is_platform_mode(self):
        model = validate_storage_config("s3", {})
        assert isinstance(model, S3RepositoryConfig)
        assert not uses_custom_credentials({})

    def test_both_refs_accepted_with_templates(self):
        config = {
            "access_key_id_ref": VALID_SECRET_REF,
            "secret_access_key_ref": OTHER_SECRET_REF,
        }
        validate_storage_config("s3", config)
        assert uses_custom_credentials(config)

    @pytest.mark.parametrize(
        "ref",
        [
            '{{ secret("vault://orgs/shared/secrets/objectstore/access-key") }}',  # double quotes
            VALID_SECRET_REF,
        ],
    )
    def test_placeholder_quote_styles_accepted(self, ref):
        validate_storage_config(
            "s3", {"access_key_id_ref": ref, "secret_access_key_ref": OTHER_SECRET_REF}
        )

    @pytest.mark.parametrize(
        "ref",
        [
            "{{ env('OBJECTSTORE_ACCESS_KEY') }}",
            '{{ env("OBJECTSTORE_ACCESS_KEY") }}',
            "{{ file('objectstore-access-key') }}",
        ],
    )
    def test_platform_only_helpers_rejected(self, ref):
        """File repositories are org content: env()/file() would read the API's own secrets."""
        with pytest.raises(StorageKindValidationError, match="must be a secret reference"):
            validate_storage_config(
                "s3", {"access_key_id_ref": ref, "secret_access_key_ref": OTHER_SECRET_REF}
            )

    @pytest.mark.parametrize("plaintext", ["AKIAIOSFODNN7EXAMPLE", "rootrootroot", "{{ bad }}"])
    def test_plaintext_sensitive_field_rejected(self, plaintext):
        with pytest.raises(StorageKindValidationError, match="must be a secret reference"):
            validate_storage_config(
                "s3",
                {"access_key_id_ref": plaintext, "secret_access_key_ref": OTHER_SECRET_REF},
            )

    def test_one_of_two_refs_rejected(self):
        with pytest.raises(StorageKindValidationError, match="must be set together"):
            validate_storage_config("s3", {"access_key_id_ref": OTHER_SECRET_REF})

    def test_unknown_config_key_rejected(self):
        with pytest.raises(StorageKindValidationError, match="Invalid 's3' repository config"):
            validate_storage_config("s3", {"endpoint": "http://x"})

    @pytest.mark.parametrize("url", ["not-a-url", "ftp://files.example.com", "//host"])
    def test_external_url_shape_rejected(self, url):
        with pytest.raises(StorageKindValidationError, match="absolute http\\(s\\) URL"):
            validate_storage_config("s3", {"external_url": url})

    def test_external_url_trailing_slash_normalized(self):
        model = validate_storage_config("s3", {"external_url": "https://files.example.com/"})
        assert isinstance(model, S3RepositoryConfig)
        assert model.external_url == "https://files.example.com"

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("not-a-url", "absolute http\\(s\\) URL"),
            ("ftp://dl.example.com/files", "absolute http\\(s\\) URL"),
            ("http://dl.example.com/files?x=1", "query string or fragment"),
            ("http://dl.example.com/files#top", "query string or fragment"),
            ("http://user:pass@dl.example.com/files", "user name or password"),
        ],
    )
    def test_direct_download_url_shape_rejected(self, url, message):
        with pytest.raises(StorageKindValidationError, match=message):
            validate_storage_config("s3", {"direct_download_url": url})

    def test_direct_download_url_works_in_platform_credential_mode(self):
        model = validate_storage_config(
            "s3", {"direct_download_url": " http://10.1.2.3:8080/hegemony/ "}
        )
        assert isinstance(model, S3RepositoryConfig)
        assert model.direct_download_url == "http://10.1.2.3:8080/hegemony"
        assert not uses_custom_credentials({"direct_download_url": model.direct_download_url})

    def test_direct_download_url_is_not_a_sensitive_field(self):
        info = get_storage_kind("s3")
        assert info is not None
        assert "direct_download_url" not in info.sensitive_fields


class TestDirectDownloadUrl:
    def test_unset_gives_none(self):
        assert direct_download_url(None, "files/file/ab/x/a.bin") is None
        assert direct_download_url({}, "files/file/ab/x/a.bin") is None

    def test_object_key_is_appended_and_escaped(self):
        url = direct_download_url(
            {"direct_download_url": "http://dl.example:8080/bucket/"},
            "files/file/ab/abcd/golden config #2.txt",
        )
        assert url == "http://dl.example:8080/bucket/files/file/ab/abcd/golden%20config%20%232.txt"


class TestUsesCustomCredentials:
    def test_none_and_empty(self):
        assert not uses_custom_credentials(None)
        assert not uses_custom_credentials({})

    def test_single_ref_is_not_custom_mode(self):
        assert not uses_custom_credentials({"access_key_id_ref": OTHER_SECRET_REF})

    def test_both_refs_is_custom_mode(self):
        assert uses_custom_credentials(
            {"access_key_id_ref": OTHER_SECRET_REF, "secret_access_key_ref": OTHER_SECRET_REF}
        )


class TestS3OutcomeMapping:
    """Botocore failures map onto the test-connection error taxonomy."""

    @staticmethod
    def _client_error(code: str | None = None, status: int | None = None):
        from botocore.exceptions import ClientError

        response = {"Error": {}, "ResponseMetadata": {}}
        if code is not None:
            response["Error"]["Code"] = code
        if status is not None:
            response["ResponseMetadata"]["HTTPStatusCode"] = status
        return ClientError(response, "HeadBucket")

    @pytest.mark.parametrize(
        "code", ["InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied", "403"]
    )
    def test_auth_codes(self, code):
        from apps.api.services.storage.s3 import _outcome_from_exception

        outcome = _outcome_from_exception(self._client_error(code=code))
        assert outcome.ok is False
        assert outcome.error_kind == "auth"

    def test_http_403_without_code(self):
        from apps.api.services.storage.s3 import _outcome_from_exception

        outcome = _outcome_from_exception(self._client_error(status=403))
        assert outcome.error_kind == "auth"

    @pytest.mark.parametrize("code", ["NoSuchBucket", "404"])
    def test_bucket_not_found(self, code):
        from apps.api.services.storage.s3 import _outcome_from_exception

        outcome = _outcome_from_exception(self._client_error(code=code))
        assert outcome.error_kind == "bucket_not_found"

    def test_endpoint_connection_error_is_network(self):
        from botocore.exceptions import EndpointConnectionError

        from apps.api.services.storage.s3 import _outcome_from_exception

        outcome = _outcome_from_exception(
            EndpointConnectionError(endpoint_url="http://unreachable:9000")
        )
        assert outcome.error_kind == "network"

    def test_malformed_endpoint_is_endpoint_invalid(self):
        from apps.api.services.storage.s3 import _outcome_from_exception

        outcome = _outcome_from_exception(ValueError("Invalid endpoint: not-a-url"))
        assert outcome.error_kind == "endpoint_invalid"

    def test_unexpected_error_is_unknown_with_class_name_only(self):
        from apps.api.services.storage.s3 import _outcome_from_exception

        outcome = _outcome_from_exception(RuntimeError("boom with AKIA secrets"))
        assert outcome.error_kind == "unknown"
        assert "RuntimeError" in (outcome.message or "")

    @pytest.mark.asyncio
    async def test_test_s3_connection_maps_probe_failure(self, monkeypatch):
        """The async probe wires client failures through the mapper."""
        from types import SimpleNamespace
        from typing import Any, cast

        from apps.api.services.storage.s3 import test_s3_connection

        client = MagicMock()
        client.head_bucket.side_effect = self._client_error(code="AccessDenied")
        monkeypatch.setattr("apps.api.services.s3_client.get_s3_client", lambda conn, **_: client)

        repo = cast(Any, SimpleNamespace(bucket="hegemony", prefix="files"))
        outcome = await test_s3_connection(repo, conn=cast(Any, object()))
        assert outcome.ok is False
        assert outcome.error_kind == "auth"

    @pytest.mark.asyncio
    async def test_test_s3_connection_success(self, monkeypatch):
        from types import SimpleNamespace
        from typing import Any, cast

        from apps.api.services.storage.s3 import test_s3_connection

        client = MagicMock()
        monkeypatch.setattr("apps.api.services.s3_client.get_s3_client", lambda conn, **_: client)

        repo = cast(Any, SimpleNamespace(bucket="hegemony", prefix="files"))
        outcome = await test_s3_connection(repo, conn=cast(Any, object()))
        assert outcome.ok is True
        client.head_bucket.assert_called_once_with(Bucket="hegemony")
        client.list_objects_v2.assert_called_once_with(Bucket="hegemony", Prefix="files", MaxKeys=1)


class TestPluginFacadeStaging:
    """Entry-point facades stage registrations and commit atomically."""

    def test_staged_registrations_commit_only_on_success(self):
        registry = StorageKindPluginRegistry(commit_immediately=False)
        registry.register_storage_kind(
            kind="scratch-staged",
            display_name="Staged",
            description="staged kind",
            config_model=_DummyConfig,
            resolve_connection=_dummy_resolve,
            test_connection=_dummy_test,
        )
        # Staged, not live: a plugin failure after this point must leave
        # nothing behind in the shared registry.
        assert not is_known_storage_kind("scratch-staged")

        with pytest.raises(ValueError, match="already registered"):
            registry.register_storage_kind(
                kind="s3",
                display_name="Duplicate",
                description="collides with the built-in",
                config_model=_DummyConfig,
                resolve_connection=_dummy_resolve,
                test_connection=_dummy_test,
            )
        assert not is_known_storage_kind("scratch-staged")

        try:
            registry._commit()
            assert is_known_storage_kind("scratch-staged")
        finally:
            _STORAGE_KINDS.pop("scratch-staged", None)

    def test_commit_rechecks_shared_registry_duplicates(self):
        registry = StorageKindPluginRegistry(commit_immediately=False)
        registry.register_storage_kind(
            kind="scratch-race",
            display_name="Race",
            description="committed by someone else meanwhile",
            config_model=_DummyConfig,
            resolve_connection=_dummy_resolve,
            test_connection=_dummy_test,
        )
        register_storage_kind(
            kind="scratch-race",
            display_name="Winner",
            description="already live",
            config_model=_DummyConfig,
            resolve_connection=_dummy_resolve,
            test_connection=_dummy_test,
        )
        try:
            with pytest.raises(ValueError, match="already registered"):
                registry._commit()
        finally:
            _STORAGE_KINDS.pop("scratch-race", None)
