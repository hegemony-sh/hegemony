# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""zot's own S3 key: made on the bundled gateway, checked on any object store.

On the bundled store the API makes the key an account of the gateway's user
store with the role that reaches only its own buckets, and makes it the
owner of the registry's bucket, signing the gateway's admin API with the
platform's root key. On any store it then checks that the key reaches the
bucket and says why not, and warns when the key reaches the platform's
bucket too. The gateway and the S3 client are stand-ins here;
tests/integration/test_objectstore_roundtrip.py runs the same code against
the real gateway.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from botocore.exceptions import ClientError

from apps.api.services.s3_client import S3Connection
from hegemony_registry.services.zot_s3_key import ensure_zot_s3_key
from hegemony_registry.settings import RegistrySettings
from packages.core import get_settings

PLATFORM = S3Connection(
    endpoint_url="http://objectstore:9000",
    region="us-east-1",
    access_key_id="platform-root",
    secret_access_key="platform-root-secret",
    external_url="http://files.example",
    is_platform=True,
)
SECRET = "zot-store-secret-0123456789abcdef"


class _Gateway:
    """The bundled gateway's admin API: records each call, answers as told."""

    def __init__(self, **answers: tuple[int, str]) -> None:
        self.answers = answers
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        action = request.url.path.strip("/")
        self.calls.append(
            {
                "method": request.method,
                "action": action,
                "query": {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()},
                "body": request.content.decode(),
                "authorization": request.headers.get("authorization", ""),
            }
        )
        status, code = self.answers.get(action.replace("-", "_"), (200, ""))
        body = f"<Error><Code>{code}</Code></Error>" if code else ""
        return httpx.Response(status, text=body)

    @property
    def actions(self) -> list[str]:
        return [call["action"] for call in self.calls]


class _Store:
    """The S3 API as each key sees it: bucket -> error code, or listed."""

    def __init__(self, refused: dict[str, str] | None = None) -> None:
        self.refused = refused or {}
        self.keys: list[str] = []

    def client(self, conn: S3Connection) -> Any:
        self.keys.append(conn.access_key_id)
        store = self

        class _Client:
            def list_objects_v2(self, *, Bucket: str, **_: Any) -> dict[str, Any]:
                code = store.refused.get(Bucket)
                if code:
                    raise ClientError({"Error": {"Code": code}}, "ListObjectsV2")
                return {"KeyCount": 0}

        return _Client()


def _registry(**values: str) -> RegistrySettings:
    return RegistrySettings.model_validate(
        {"zot_s3_access_key_id": "hegemony-registry", "zot_s3_secret_access_key": SECRET} | values
    )


def _settings(internal: bool = True):
    return get_settings().model_copy(
        update={"s3_internal_enabled": internal, "s3_bucket": "hegemony"}
    )


def _ensure(registry: RegistrySettings, gateway: _Gateway, store: _Store, *, internal: bool = True):
    return ensure_zot_s3_key(
        registry,
        _settings(internal),
        platform=PLATFORM,
        transport=httpx.MockTransport(gateway),
        client_factory=store.client,
    )


def test_nothing_happens_without_a_key() -> None:
    gateway, store = _Gateway(), _Store()
    registry = RegistrySettings(zot_s3_access_key_id="", zot_s3_secret_access_key="")
    assert _ensure(registry, gateway, store) is None
    assert gateway.calls == [] and store.keys == []


def test_the_bundled_store_gets_an_account_that_owns_the_bucket() -> None:
    gateway, store = _Gateway(create_user=(201, "")), _Store({"hegemony": "AccessDenied"})
    assert _ensure(_registry(bucket="images"), gateway, store) is None

    assert gateway.actions == ["create-user", "change-bucket-owner"]
    create, owner = gateway.calls
    assert create["method"] == "PATCH"
    assert create["body"] == (
        f"<Account><Access>hegemony-registry</Access><Secret>{SECRET}</Secret>"
        "<Role>user</Role></Account>"
    )
    assert owner["query"] == {"bucket": "images", "owner": "hegemony-registry"}
    # Signed with the platform's root key, which administers the gateway.
    for call in gateway.calls:
        assert call["authorization"].startswith("AWS4-HMAC-SHA256 Credential=platform-root/"), call
    # Then checked under zot's own key: its bucket, and the platform's.
    assert store.keys == ["hegemony-registry"]


def test_an_existing_account_gets_its_secret_and_role_again() -> None:
    gateway = _Gateway(create_user=(409, "XAdminUserExists"))
    assert _ensure(_registry(), gateway, _Store({"hegemony": "AccessDenied"})) is None
    assert gateway.actions == ["create-user", "update-user", "change-bucket-owner"]
    update = gateway.calls[1]
    assert update["query"] == {"access": "hegemony-registry"}
    assert update["body"] == (
        f"<MutableProps><Secret>{SECRET}</Secret><Role>user</Role></MutableProps>"
    )


def test_the_secret_is_escaped_in_the_gateways_xml() -> None:
    gateway = _Gateway()
    secret = "a<b>&c-0123456789abcdef"
    _ensure(
        _registry(zot_s3_secret_access_key=secret), gateway, _Store({"hegemony": "AccessDenied"})
    )
    assert "<Secret>a&lt;b&gt;&amp;c-0123456789abcdef</Secret>" in gateway.calls[0]["body"]


def test_an_operators_object_store_is_only_checked() -> None:
    gateway, store = _Gateway(), _Store({"hegemony": "AccessDenied"})
    assert _ensure(_registry(), gateway, store, internal=False) is None
    assert gateway.calls == []
    assert store.keys == ["hegemony-registry"]


def test_a_key_its_operator_made_works_without_the_gateway() -> None:
    """A store flagged internal that is not the Versity gateway answers its admin API with 404."""
    gateway = _Gateway(create_user=(404, "NoSuchBucket"))
    assert _ensure(_registry(), gateway, _Store({"hegemony": "AccessDenied"})) is None


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("InvalidAccessKeyId", "the object store does not know the key hegemony-registry"),
        ("SignatureDoesNotMatch", "refuses the secret of the key hegemony-registry"),
        ("AccessDenied", "the key hegemony-registry may not use the bucket hegemony-registry"),
        ("NoSuchBucket", "the bucket hegemony-registry does not exist"),
        ("SlowDown", "the object store answered SlowDown"),
    ],
)
def test_a_key_that_does_not_reach_the_bucket_says_why(code: str, message: str) -> None:
    problem = _ensure(_registry(), _Gateway(), _Store({"hegemony-registry": code}), internal=False)
    assert problem is not None and message in problem


def test_the_gateways_refusal_comes_with_the_keys() -> None:
    gateway = _Gateway(change_bucket_owner=(403, "AccessDenied"))
    problem = _ensure(_registry(), gateway, _Store({"hegemony-registry": "AccessDenied"}))
    assert problem == (
        "the key hegemony-registry may not use the bucket hegemony-registry (the gateway did not "
        "make hegemony-registry the owner of the bucket hegemony-registry: AccessDenied (HTTP 403))"
    )


def test_a_gateway_that_does_not_answer_is_named() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    problem = ensure_zot_s3_key(
        _registry(),
        _settings(),
        platform=PLATFORM,
        transport=httpx.MockTransport(refuse),
        client_factory=_Store({"hegemony-registry": "InvalidAccessKeyId"}).client,
    )
    assert problem is not None
    assert "the gateway's admin API did not answer: connection refused" in problem


def test_the_platforms_own_key_is_refused() -> None:
    gateway, store = _Gateway(), _Store()
    problem = _ensure(_registry(zot_s3_access_key_id="platform-root"), gateway, store)
    assert problem is not None and "the platform's own key" in problem
    assert gateway.calls == [] and store.keys == []


def test_a_key_that_reaches_the_platforms_bucket_too_is_warned_about(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="hegemony_registry.services.zot_s3_key"):
        assert _ensure(_registry(), _Gateway(), _Store(), internal=False) is None
    assert "reaches the platform's bucket hegemony too" in caplog.text
