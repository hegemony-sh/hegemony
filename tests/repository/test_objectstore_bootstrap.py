# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bucket bootstrap for the bundled object store (replaces the mc init container).

Everything runs against a MagicMock boto3 client: the point is the control
flow — which buckets get created, what is skipped, what is tolerated — not
the wire protocol, which tests/integration covers against a real store.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    EndpointConnectionError,
    ProxyConnectionError,
    ReadTimeoutError,
    SSLError,
)

from apps.api.services.storage import bootstrap
from apps.api.services.storage.bootstrap import (
    BOOTSTRAP_CLIENT_CONFIG,
    BucketBootstrapResult,
    bootstrap_buckets,
    configured_buckets,
    ensure_bucket,
    seed_bucket,
    wait_for_endpoint,
)


def _client_error(code: str, status: int = 400) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "HeadBucket",
    )


def _settings(**overrides: Any) -> Any:
    from packages.core.settings import Settings

    values = {
        "database_url": "sqlite+aiosqlite:///:memory:",
        "temporal_host": "temporal:7233",
        "s3_bucket": "hegemony",
        "s3_extra_buckets": "",
        "s3_seed_dir": "",
        "s3_region": "us-east-1",
        "s3_endpoint_url": "http://objectstore:9000",
        "s3_access_key_id": "key",
        "s3_secret_access_key": "secret",
    }
    values.update(overrides)
    return Settings.model_validate(values)


class TestConfiguredBuckets:
    def test_platform_bucket_first_then_extras_deduplicated(self) -> None:
        settings = _settings(s3_extra_buckets=" golden, hegemony ,,archive ")
        assert configured_buckets(settings) == ["hegemony", "golden", "archive"]

    def test_no_extras(self) -> None:
        assert configured_buckets(_settings()) == ["hegemony"]


class TestWaitForEndpoint:
    def test_any_answer_counts_as_reachable(self) -> None:
        client = MagicMock()
        client.list_buckets.side_effect = _client_error("AccessDenied", 403)
        assert wait_for_endpoint(client, timeout_seconds=0, interval_seconds=0) is True

    def test_connection_failure_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = MagicMock()
        client.list_buckets.side_effect = EndpointConnectionError(endpoint_url="http://x:9000")
        monkeypatch.setattr(bootstrap.time, "sleep", lambda _s: None)
        assert wait_for_endpoint(client, timeout_seconds=0.01, interval_seconds=0) is False
        assert client.list_buckets.call_count >= 1

    @pytest.mark.parametrize(
        "exc",
        [
            SSLError(endpoint_url="https://x:9000", error="handshake failure"),
            ProxyConnectionError(proxy_url="http://proxy:3128", error="refused"),
            ReadTimeoutError(endpoint_url="http://x:9000"),
            ConnectionClosedError(endpoint_url="http://x:9000"),
        ],
        ids=["tls", "proxy", "read-timeout", "closed"],
    )
    def test_every_transport_failure_is_retried_not_raised(
        self, exc: Exception, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A store behind TLS or a proxy that is still starting must not abort boot."""
        client = MagicMock()
        client.list_buckets.side_effect = exc
        monkeypatch.setattr(bootstrap.time, "sleep", lambda _s: None)
        assert wait_for_endpoint(client, timeout_seconds=0.01, interval_seconds=0) is False

    def test_transport_failure_that_clears_is_reachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = MagicMock()
        client.list_buckets.side_effect = [
            SSLError(endpoint_url="https://x:9000", error="not yet"),
            {"Buckets": []},
        ]
        monkeypatch.setattr(bootstrap.time, "sleep", lambda _s: None)
        assert wait_for_endpoint(client, timeout_seconds=5, interval_seconds=0) is True
        assert client.list_buckets.call_count == 2

    def test_unexpected_error_propagates(self) -> None:
        client = MagicMock()
        client.list_buckets.side_effect = RuntimeError("bug")
        with pytest.raises(RuntimeError):
            wait_for_endpoint(client, timeout_seconds=0, interval_seconds=0)

    def test_redirecting_endpoint_is_unreachable_not_fatal(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """botocore's S3 redirector raises TypeError on a 301/302/307 to list_buckets."""
        import logging

        caplog.set_level(logging.WARNING, logger="apps.api.services.storage.bootstrap")
        client = MagicMock()
        client.list_buckets.side_effect = TypeError(
            "expected string or bytes-like object, got 'NoneType'"
        )
        assert wait_for_endpoint(client, timeout_seconds=0, interval_seconds=0) is False
        assert any("not as an S3 store" in r.message for r in caplog.records)

    def test_redirecting_endpoint_is_reproduced_with_a_real_client(self) -> None:
        """Not a mock: a live HTTP server answering 302 to every request."""
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from apps.api.services.s3_client import S3Connection, get_s3_client
        from apps.api.services.storage.bootstrap import BOOTSTRAP_CLIENT_CONFIG

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                self.send_response(302)
                self.send_header("Location", "https://example.invalid/")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Redirect)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = S3Connection(
                endpoint_url=f"http://127.0.0.1:{server.server_port}",
                region="us-east-1",
                access_key_id="k",
                secret_access_key="s",
                external_url=None,
                is_platform=True,
            )
            client = get_s3_client(conn, config_overrides=BOOTSTRAP_CLIENT_CONFIG)
            assert wait_for_endpoint(client, timeout_seconds=0, interval_seconds=0) is False
        finally:
            server.shutdown()
            server.server_close()

    def test_other_botocore_errors_from_the_probe_are_unreachable(self) -> None:
        from botocore.exceptions import NoCredentialsError

        client = MagicMock()
        client.list_buckets.side_effect = NoCredentialsError()
        assert wait_for_endpoint(client, timeout_seconds=0, interval_seconds=0) is False


class TestEnsureBucket:
    def test_present_bucket_is_left_alone(self) -> None:
        client = MagicMock()
        assert ensure_bucket(client, "hegemony", region="us-east-1") == "present"
        client.create_bucket.assert_not_called()

    def test_missing_bucket_is_created_without_location_in_us_east_1(self) -> None:
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        assert ensure_bucket(client, "hegemony", region="us-east-1") == "created"
        client.create_bucket.assert_called_once_with(Bucket="hegemony")

    def test_other_regions_send_a_location_constraint(self) -> None:
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("NoSuchBucket", 404)
        assert ensure_bucket(client, "hegemony", region="eu-central-1") == "created"
        client.create_bucket.assert_called_once_with(
            Bucket="hegemony",
            CreateBucketConfiguration={"LocationConstraint": "eu-central-1"},
        )

    def test_lost_creation_race_is_present(self) -> None:
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        client.create_bucket.side_effect = _client_error("BucketAlreadyOwnedByYou", 409)
        assert ensure_bucket(client, "hegemony", region="us-east-1") == "present"

    def test_refused_creation_is_reported_not_raised(self) -> None:
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        client.create_bucket.side_effect = _client_error("AccessDenied", 403)
        assert ensure_bucket(client, "hegemony", region="us-east-1") == "refused"

    @pytest.mark.parametrize(
        ("code", "status"),
        [("403", 403), ("AccessDenied", 403), ("Forbidden", 403), ("PermanentRedirect", 301)],
    )
    def test_forbidden_or_redirected_head_means_exists(self, code: str, status: int) -> None:
        """A bucket this identity cannot inspect is not ours to create."""
        client = MagicMock()
        client.head_bucket.side_effect = _client_error(code, status)
        assert ensure_bucket(client, "hegemony", region="us-east-1") == "present"
        client.create_bucket.assert_not_called()

    @pytest.mark.parametrize(
        ("code", "status"),
        [("InvalidBucketName", 400), ("400", 400), ("InternalError", 500), ("SlowDown", 503)],
    )
    def test_unexplained_head_error_is_refused_not_present(
        self, code: str, status: int, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An invalid name or a 5xx must surface, not pass as an existing bucket."""
        import logging

        caplog.set_level(logging.WARNING, logger="apps.api.services.storage.bootstrap")
        client = MagicMock()
        client.head_bucket.side_effect = _client_error(code, status)
        assert ensure_bucket(client, "Bad_Name", region="us-east-1") == "refused"
        client.create_bucket.assert_not_called()
        assert any("unexpected error" in r.message for r in caplog.records)


class TestSeedBucket:
    def test_uploads_new_files_with_guessed_content_type(self, tmp_path: Path) -> None:
        (tmp_path / "firmware").mkdir()
        (tmp_path / "firmware" / "image.bin").write_bytes(b"\x00" * 10)
        (tmp_path / "notes.txt").write_text("hello")
        client = MagicMock()
        client.head_object.side_effect = _client_error("404", 404)

        assert seed_bucket(client, "golden", tmp_path) == (2, 0, 0)

        calls = {c.kwargs["Key"]: c.kwargs for c in client.put_object.call_args_list}
        assert set(calls) == {"firmware/image.bin", "notes.txt"}
        assert calls["firmware/image.bin"]["Bucket"] == "golden"
        assert calls["firmware/image.bin"]["ContentType"] == "application/octet-stream"
        assert calls["notes.txt"]["ContentType"].startswith("text/plain")

    def test_existing_object_of_same_size_is_skipped(self, tmp_path: Path) -> None:
        (tmp_path / "same.bin").write_bytes(b"12345")
        (tmp_path / "changed.bin").write_bytes(b"12345")
        client = MagicMock()
        client.head_object.side_effect = [
            {"ContentLength": 3},  # changed.bin (sorted first): size differs -> upload
            {"ContentLength": 5},  # same.bin: identical -> skip
        ]

        assert seed_bucket(client, "golden", tmp_path) == (1, 1, 0)
        assert client.put_object.call_args.kwargs["Key"] == "changed.bin"

    def test_same_size_but_different_content_is_reuploaded(self, tmp_path: Path) -> None:
        """A single-part ETag is the MD5; a mismatch means the seed file changed."""
        import hashlib

        (tmp_path / "config.txt").write_bytes(b"version 2")
        stale = hashlib.md5(b"version 1", usedforsecurity=False).hexdigest()
        client = MagicMock()
        client.head_object.return_value = {"ContentLength": 9, "ETag": f'"{stale}"'}

        assert seed_bucket(client, "golden", tmp_path) == (1, 0, 0)
        assert client.put_object.call_args.kwargs["Key"] == "config.txt"

    def test_matching_etag_is_skipped(self, tmp_path: Path) -> None:
        import hashlib

        (tmp_path / "config.txt").write_bytes(b"version 2")
        current = hashlib.md5(b"version 2", usedforsecurity=False).hexdigest()
        client = MagicMock()
        client.head_object.return_value = {"ContentLength": 9, "ETag": f'"{current.upper()}"'}

        assert seed_bucket(client, "golden", tmp_path) == (0, 1, 0)
        client.put_object.assert_not_called()

    def test_multipart_etag_falls_back_to_size(self, tmp_path: Path) -> None:
        (tmp_path / "big.bin").write_bytes(b"x" * 64)
        client = MagicMock()
        client.head_object.return_value = {"ContentLength": 64, "ETag": '"abc123-3"'}

        assert seed_bucket(client, "golden", tmp_path) == (0, 1, 0)
        client.put_object.assert_not_called()

    def test_head_errors_other_than_missing_count_as_failed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        caplog.set_level(logging.WARNING, logger="apps.api.services.storage.bootstrap")
        (tmp_path / "x.bin").write_bytes(b"1")
        client = MagicMock()
        client.head_object.side_effect = _client_error("AccessDenied", 403)

        assert seed_bucket(client, "golden", tmp_path) == (0, 0, 1)
        client.put_object.assert_not_called()
        assert any("Seeding object failed" in r.message for r in caplog.records)

    def test_rejected_put_is_counted_and_the_rest_still_seeds(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One bad object must not abort the bootstrap (and with it API startup)."""
        import logging

        caplog.set_level(logging.WARNING, logger="apps.api.services.storage.bootstrap")
        (tmp_path / "a.bin").write_bytes(b"a")
        (tmp_path / "b.bin").write_bytes(b"b")
        (tmp_path / "c.bin").write_bytes(b"c")
        client = MagicMock()
        client.head_object.side_effect = _client_error("404", 404)
        client.put_object.side_effect = [None, _client_error("EntityTooLarge", 400), None]

        assert seed_bucket(client, "golden", tmp_path) == (2, 0, 1)
        assert [c.kwargs["Key"] for c in client.put_object.call_args_list] == [
            "a.bin",
            "b.bin",
            "c.bin",
        ]
        failed = [r for r in caplog.records if r.message.startswith("Seeding object failed")]
        assert len(failed) == 1
        assert failed[0].key == "b.bin"  # type: ignore[attr-defined]
        assert failed[0].error_code == "EntityTooLarge"  # type: ignore[attr-defined]

    def test_unreadable_file_is_counted_as_failed(self, tmp_path: Path) -> None:
        (tmp_path / "ok.bin").write_bytes(b"ok")
        (tmp_path / "locked.bin").write_bytes(b"secret")
        client = MagicMock()
        client.head_object.side_effect = _client_error("404", 404)
        real_open = Path.open

        def _open(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self.name == "locked.bin":
                raise PermissionError(13, "Permission denied", str(self))
            return real_open(self, *args, **kwargs)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Path, "open", _open)
            assert seed_bucket(client, "golden", tmp_path) == (1, 0, 1)
        assert client.put_object.call_args.kwargs["Key"] == "ok.bin"

    def test_transport_failure_interrupts_the_pass_with_its_counts(self, tmp_path: Path) -> None:
        from apps.api.services.storage.bootstrap import SeedInterrupted

        for name in ("a.bin", "b.bin", "c.bin"):
            (tmp_path / name).write_bytes(name.encode())
        client = MagicMock()
        client.head_object.side_effect = _client_error("404", 404)
        client.put_object.side_effect = [
            None,
            EndpointConnectionError(endpoint_url="http://x:9000"),
        ]

        with pytest.raises(SeedInterrupted) as exc:
            seed_bucket(client, "golden", tmp_path)

        assert exc.value.counts == (1, 0, 0)
        assert isinstance(exc.value.__cause__, EndpointConnectionError)
        assert client.put_object.call_count == 2  # c.bin was never attempted

    def test_symlinks_are_never_followed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A link in a bind-mounted seed dir could point anywhere in the container."""
        import logging

        caplog.set_level(logging.WARNING, logger="apps.api.services.storage.bootstrap")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "etc-passwd").write_text("root:x:0:0")
        seed = tmp_path / "seed"
        (seed / "real").mkdir(parents=True)
        (seed / "real" / "a.bin").write_bytes(b"a")
        (seed / "link.txt").symlink_to(outside / "etc-passwd")
        (seed / "linked-dir").symlink_to(outside, target_is_directory=True)
        client = MagicMock()
        client.head_object.side_effect = _client_error("404", 404)

        assert seed_bucket(client, "golden", seed) == (1, 0, 0)
        assert [c.kwargs["Key"] for c in client.put_object.call_args_list] == ["real/a.bin"]
        ignored = [r for r in caplog.records if r.message == "Ignoring symlink in seed directory"]
        assert len(ignored) == 2


class TestBootstrapBuckets:
    def test_creates_configured_buckets_and_seeds_directory(self, tmp_path: Path) -> None:
        seed = tmp_path / "seed"
        (seed / "golden").mkdir(parents=True)
        (seed / "golden" / "a.bin").write_bytes(b"a")
        (seed / "stray-file").write_text("ignored: not a bucket directory")
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        client.head_object.side_effect = _client_error("404", 404)
        settings = _settings(s3_extra_buckets="archive", s3_seed_dir=str(seed))

        result = bootstrap_buckets(settings=settings, wait_seconds=0, client=client)

        assert result == BucketBootstrapResult(
            reachable=True,
            buckets_created=("hegemony", "archive", "golden"),
            objects_seeded=1,
        )
        created = [c.kwargs["Bucket"] for c in client.create_bucket.call_args_list]
        assert created == ["hegemony", "archive", "golden"]
        assert client.put_object.call_args.kwargs["Key"] == "a.bin"

    def test_a_narrowed_pass_makes_only_those_buckets_and_seeds_nothing(
        self, tmp_path: Path
    ) -> None:
        """An extension's own bucket alone (the registry's), whoever owns the other buckets."""
        seed = tmp_path / "seed"
        (seed / "golden").mkdir(parents=True)
        (seed / "golden" / "a.bin").write_bytes(b"a")
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        settings = _settings(s3_extra_buckets="archive", s3_seed_dir=str(seed))

        result = bootstrap_buckets(
            settings=settings, wait_seconds=0, client=client, buckets=["hegemony-registry"]
        )

        assert result == BucketBootstrapResult(
            reachable=True, buckets_created=("hegemony-registry",)
        )
        assert [c.kwargs["Bucket"] for c in client.create_bucket.call_args_list] == [
            "hegemony-registry"
        ]
        client.put_object.assert_not_called()

    def test_unreachable_store_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = MagicMock()
        client.list_buckets.side_effect = EndpointConnectionError(endpoint_url="http://x:9000")
        monkeypatch.setattr(bootstrap.time, "sleep", lambda _s: None)

        result = bootstrap_buckets(settings=_settings(), wait_seconds=0, client=client)

        assert result == BucketBootstrapResult(reachable=False)
        client.create_bucket.assert_not_called()

    def test_missing_credentials_skip_quietly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = _settings(s3_access_key_id="", s3_secret_access_key="")
        monkeypatch.setattr(bootstrap, "get_settings", lambda: settings)

        result = bootstrap_buckets(settings=settings, wait_seconds=0)

        assert result == BucketBootstrapResult(reachable=False)

    def test_own_client_is_built_without_botocore_retries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The wait loop paces retries; botocore's backoff must not stack on top."""
        from apps.api.services import s3_client as s3_client_module

        settings = _settings()
        monkeypatch.setattr(bootstrap, "get_settings", lambda: settings)
        monkeypatch.setattr(s3_client_module, "get_settings", lambda: settings)
        client = MagicMock()
        captured: dict[str, Any] = {}

        def _fake_get_client(conn: Any, *, config_overrides: Any = None) -> Any:
            captured["conn"] = conn
            captured["config_overrides"] = config_overrides
            return client

        monkeypatch.setattr(s3_client_module, "get_s3_client", _fake_get_client)

        result = bootstrap_buckets(settings=settings, wait_seconds=0)

        assert result.reachable is True
        assert captured["config_overrides"] == BOOTSTRAP_CLIENT_CONFIG
        assert BOOTSTRAP_CLIENT_CONFIG["retries"]["total_max_attempts"] == 1
        assert captured["conn"].endpoint_url == "http://objectstore:9000"

    def test_bootstrap_client_config_is_valid_botocore_config(self) -> None:
        from botocore.config import Config

        from apps.api.services.s3_client import S3Connection, get_s3_client

        Config(**BOOTSTRAP_CLIENT_CONFIG)  # raises on an unknown option
        conn = S3Connection(
            endpoint_url="http://objectstore:9000",
            region="us-east-1",
            access_key_id="k",
            secret_access_key="s",
            external_url=None,
            is_platform=True,
        )
        client = get_s3_client(conn, config_overrides=BOOTSTRAP_CLIENT_CONFIG)
        assert client.meta.config.retries == {"total_max_attempts": 1, "mode": "standard"}
        assert client.meta.config.connect_timeout == 5
        assert client.meta.config.s3["addressing_style"] == "path"

    def test_refused_bucket_is_not_seeded(self, tmp_path: Path) -> None:
        seed = tmp_path / "seed"
        (seed / "hegemony").mkdir(parents=True)
        (seed / "hegemony" / "a.bin").write_bytes(b"a")
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        client.create_bucket.side_effect = _client_error("AccessDenied", 403)

        result = bootstrap_buckets(
            settings=_settings(s3_seed_dir=str(seed)), wait_seconds=0, client=client
        )

        assert result.buckets_refused == ("hegemony",)
        assert result.objects_seeded == 0
        client.put_object.assert_not_called()

    def test_store_vanishing_mid_seed_is_reported_unreachable_with_partial_counts(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A transport failure after the probe is the unreachable case, not a startup abort.

        Every later file would fail the same way (each after a connect timeout),
        so the pass stops and reports what it did; the backfill job retries.
        """
        import logging

        caplog.set_level(logging.WARNING, logger="apps.api.services.storage.bootstrap")
        seed = tmp_path / "seed"
        (seed / "hegemony").mkdir(parents=True)
        for name in ("a.bin", "b.bin", "c.bin"):
            (seed / "hegemony" / name).write_bytes(name.encode())
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        client.head_object.side_effect = _client_error("404", 404)
        client.put_object.side_effect = [None, ReadTimeoutError(endpoint_url="http://x:9000")]

        result = bootstrap_buckets(
            settings=_settings(s3_seed_dir=str(seed)), wait_seconds=0, client=client
        )

        assert result == BucketBootstrapResult(
            reachable=False, buckets_created=("hegemony",), objects_seeded=1
        )
        assert client.put_object.call_count == 2  # c.bin was never attempted
        assert any("stopped answering" in r.message for r in caplog.records)

    def test_store_vanishing_during_bucket_ensure_is_reported_unreachable(self) -> None:
        from botocore.exceptions import ConnectTimeoutError

        client = MagicMock()
        client.head_bucket.side_effect = ConnectTimeoutError(endpoint_url="http://x:9000")

        result = bootstrap_buckets(settings=_settings(), wait_seconds=0, client=client)

        assert result == BucketBootstrapResult(reachable=False)
        client.create_bucket.assert_not_called()

    def test_non_transport_botocore_errors_still_abort(self, tmp_path: Path) -> None:
        """A misuse of the client is a bug and must keep failing startup loudly."""
        from botocore.exceptions import ParamValidationError

        client = MagicMock()
        client.head_bucket.side_effect = ParamValidationError(report="bad bucket name")
        with pytest.raises(ParamValidationError):
            bootstrap_buckets(settings=_settings(), wait_seconds=0, client=client)

    def test_linked_bucket_directory_in_the_seed_root_is_ignored(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Path.is_dir() follows links; a linked top-level dir must not become a bucket."""
        import logging

        caplog.set_level(logging.WARNING, logger="apps.api.services.storage.bootstrap")
        outside = tmp_path / "outside"
        (outside / "sub").mkdir(parents=True)
        (outside / "secret.txt").write_text("root:x:0:0")
        (outside / "sub" / "deep.txt").write_text("deep")
        seed = tmp_path / "seed"
        (seed / "hegemony").mkdir(parents=True)
        (seed / "hegemony" / "a.bin").write_bytes(b"a")
        (seed / "etc").symlink_to(outside, target_is_directory=True)
        (seed / "hegemony" / "inner").symlink_to(outside, target_is_directory=True)
        client = MagicMock()
        client.head_bucket.side_effect = _client_error("404", 404)
        client.head_object.side_effect = _client_error("404", 404)

        result = bootstrap_buckets(
            settings=_settings(s3_seed_dir=str(seed)), wait_seconds=0, client=client
        )

        assert result.buckets_created == ("hegemony",)
        assert [c.kwargs["Bucket"] for c in client.create_bucket.call_args_list] == ["hegemony"]
        assert [c.kwargs["Key"] for c in client.put_object.call_args_list] == ["a.bin"]
        ignored = [r for r in caplog.records if r.message == "Ignoring symlink in seed directory"]
        assert {r.path for r in ignored} == {str(seed / "etc"), str(seed / "hegemony" / "inner")}  # type: ignore[attr-defined]

    def test_seed_files_refuses_a_linked_root(self, tmp_path: Path) -> None:
        from apps.api.services.storage.bootstrap import _seed_files

        real = tmp_path / "real"
        real.mkdir()
        (real / "x.bin").write_bytes(b"x")
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        assert _seed_files(real) == [real / "x.bin"]
        assert _seed_files(link) == []

    def test_failed_objects_are_reported_in_the_result(self, tmp_path: Path) -> None:
        seed = tmp_path / "seed"
        (seed / "hegemony").mkdir(parents=True)
        (seed / "hegemony" / "a.bin").write_bytes(b"a")
        (seed / "hegemony" / "b.bin").write_bytes(b"b")
        client = MagicMock()
        client.head_object.side_effect = _client_error("404", 404)
        client.put_object.side_effect = [_client_error("AccessDenied", 403), None]

        result = bootstrap_buckets(
            settings=_settings(s3_seed_dir=str(seed)), wait_seconds=0, client=client
        )

        assert result.objects_seeded == 1
        assert result.objects_failed == 1
        assert result.as_notes()["objects_failed"] == 1

    def test_absent_seed_dir_is_a_no_op(self, tmp_path: Path) -> None:
        client = MagicMock()
        settings = _settings(s3_seed_dir=str(tmp_path / "nope"))

        result = bootstrap_buckets(settings=settings, wait_seconds=0, client=client)

        assert result.buckets_present == ("hegemony",)
        assert result.objects_seeded == 0
        client.put_object.assert_not_called()
