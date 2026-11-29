# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the RunContainerHandler (container.run).

Tests cover:
- Config validation (happy path + failure cases)
- Docker command construction (network_disabled, entrypoint, and shell command behavior)
"""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from apps.worker.handler_registry import handler_registry
from apps.worker.step_handlers.services import WorkerHandlerServices
from tests.conftest import make_handler_context

# Arbitrary sandbox-daemon endpoint every test here runs the handler against;
# the daemon-selection tests assert forwarding of whatever is configured, not
# this value.
SANDBOX_DOCKER_HOST = "tcp://sandbox-dind:2375"


@pytest.fixture(autouse=True)
def _no_step_outputs_by_default(monkeypatch):
    """Keep the best-effort step-outputs snapshot off the network in unit tests.

    Tests that exercise step-output provisioning override this with their own mock.
    """
    monkeypatch.setattr("apps.worker.api_utils.fetch_run_step_outputs", AsyncMock(return_value={}))


@pytest.fixture(autouse=True)
def _sandbox_daemon_configured(monkeypatch, mark_sandbox_attested):
    """Give the real settings a sandbox endpoint, attested, as a started worker has.

    container_runtime() refuses an empty endpoint, and any endpoint this
    process has not attested, so a test running the handler through
    WorkerHandlerServices needs both. Tests that stub get_settings() point
    them at the same endpoint.
    """
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "container_docker_host", SANDBOX_DOCKER_HOST)
    mark_sandbox_attested(SANDBOX_DOCKER_HOST)


def _get_handler():
    """Get the RunContainerHandler instance from the registry."""
    # Import handlers to trigger registration
    import apps.worker.flow_activities  # noqa: F401 - loads wheel + in-tree handlers

    return handler_registry.get_instance("container.run")


def make_mkdtemp_mock(staging_dir: Path):
    """Create a readable tempfile.mkdtemp mock for a fixed staging directory.

    The container handler may create more than one staging directory (one for
    attachments, one for upstream step artifacts, one for step output
    snapshots, and the private parent of the container-root tree). To keep them
    distinct, derived staging directories are created from the requested prefix.
    """

    def mock_mkdtemp(prefix="hegemony-container-"):
        if "generated-artifacts" in prefix:
            generated_artifacts_dir = staging_dir.parent / f"{staging_dir.name}-generated-artifacts"
            generated_artifacts_dir.mkdir(parents=True, exist_ok=True)
            return str(generated_artifacts_dir)
        if "artifacts" in prefix:
            artifacts_dir = staging_dir.parent / f"{staging_dir.name}-artifacts"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            return str(artifacts_dir)
        if "roots" in prefix:
            roots_dir = staging_dir.parent / f"{staging_dir.name}-roots"
            roots_dir.mkdir(parents=True, exist_ok=True)
            return str(roots_dir)
        if "step-outputs" in prefix or "step_outputs" in prefix:
            step_outputs_dir = staging_dir.parent / f"{staging_dir.name}-step-outputs"
            step_outputs_dir.mkdir(parents=True, exist_ok=True)
            return str(step_outputs_dir)
        staging_dir.mkdir(parents=True, exist_ok=True)
        return str(staging_dir)

    return mock_mkdtemp


def make_output_stream(lines: list[bytes]) -> asyncio.StreamReader:
    """A container output stream that holds ``lines`` and then ends.

    A real reader, so the handler can read it in chunks as it does a live
    ``docker start -a`` pipe.
    """
    reader = asyncio.StreamReader()
    reader.feed_data(b"".join(lines))
    reader.feed_eof()
    return reader


class TestRunContainerValidateConfig:
    """Tests for RunContainerHandler.validate_config."""

    def test_valid_minimal_config(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "python:3.12-slim"})
        assert errors == []

    def test_valid_full_config(self) -> None:
        handler = _get_handler()
        config: dict[str, Any] = {
            "image": "registry.example.com/tools:v1",
            "entrypoint": "/bin/sh",
            "command": ["echo hello", "ls -la"],
            "env": {"MY_VAR": "value", "ANOTHER": "123"},
            "memory": "1g",
            "cpus": "2.0",
            "timeout_seconds": 600,
            "working_dir": "/app",
            "network_disabled": False,
        }
        errors = handler.validate_config(config)
        assert errors == []

    def test_missing_image(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({})
        assert any("'image' is required" in e for e in errors)

    def test_empty_image(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": ""})
        assert any("'image' is required" in e for e in errors)

    def test_invalid_image_path_traversal(self) -> None:
        handler = _get_handler()
        for bad_image in ["./local", "/etc/passwd", "file://img", "docker://img"]:
            errors = handler.validate_config({"image": bad_image})
            assert len(errors) > 0, f"Expected error for image: {bad_image}"

    def test_invalid_image_format(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "has spaces"})
        assert any("Invalid image reference format" in e for e in errors)

    def test_env_allows_uri_schemes(self) -> None:
        handler = _get_handler()
        for scheme_val in ["https://example.com/repo.git", "ssh://git@host/repo", "s3://bucket"]:
            errors = handler.validate_config(
                {
                    "image": "python:3.12",
                    "env": {"URL": scheme_val},
                }
            )
            assert errors == [], f"Expected no errors for {scheme_val}, got: {errors}"

    def test_env_allows_normal_values(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "python:3.12",
                "env": {"KEY": "value", "NUM": "42"},
            }
        )
        assert errors == []

    def test_files_field_is_rejected(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "python:3.12",
                "files": [{"path": "scripts/run.sh", "content": "data"}],
            }
        )
        assert any("no longer supported" in e for e in errors)

    def test_env_must_be_dict(self) -> None:
        """env must be a dict, not a list."""
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "python:3.12",
                "env": ["KEY=VALUE"],
            }
        )
        assert any("must be an object" in e for e in errors)

    def test_env_values_must_be_strings(self) -> None:
        """env values must be strings."""
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "python:3.12",
                "env": {"KEY": 123},
            }
        )
        assert any("must be strings" in e for e in errors)

    def test_files_must_not_be_used_even_if_wrong_shape(self) -> None:
        """Legacy files field is rejected regardless of payload shape."""
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "python:3.12",
                "files": {"path": "test.sh", "content": "data"},
            }
        )
        assert any("no longer supported" in e for e in errors)

    def test_entrypoint_string_is_accepted(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "python:3.12", "entrypoint": "/bin/sh"})
        assert errors == []

    def test_entrypoint_list_is_accepted(self) -> None:
        handler = _get_handler()
        for entrypoint in (["/bin/sh"], ["/usr/bin/env", "bash", "-lc"]):
            errors = handler.validate_config({"image": "python:3.12", "entrypoint": entrypoint})
            assert errors == [], f"Expected accept for entrypoint={entrypoint!r}, got {errors}"

    def test_entrypoint_invalid_values_are_rejected(self) -> None:
        handler = _get_handler()
        invalid_values: list[Any] = [
            "",
            "   ",
            "/bin/sh\0-c",
            [],
            ["/bin/sh", ""],
            ["/bin/sh", "-c\0"],
            ["/bin/sh", 123],
            123,
            {"cmd": "/bin/sh"},
        ]
        for entrypoint in invalid_values:
            errors = handler.validate_config({"image": "python:3.12", "entrypoint": entrypoint})
            assert any("entrypoint" in e for e in errors), (
                f"Expected reject for entrypoint={entrypoint!r}"
            )

    def test_network_mode_valid_values_pass(self) -> None:
        handler = _get_handler()
        for mode in ["host", "bridge", "default", "clab-mylab", "container:other"]:
            errors = handler.validate_config({"image": "python:3.12", "network_mode": mode})
            assert errors == [], f"Expected {mode} to validate, got {errors}"

    def test_network_mode_none_string_is_rejected(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "python:3.12", "network_mode": "none"})
        assert any("may not be 'none'" in e for e in errors)

    def test_network_mode_invalid_chars_rejected(self) -> None:
        handler = _get_handler()
        for bad in ["bad mode", "$(whoami)", "../escape"]:
            errors = handler.validate_config({"image": "python:3.12", "network_mode": bad})
            assert len(errors) > 0, f"Expected rejection for network_mode={bad!r}"

    def test_network_mode_empty_is_unset(self) -> None:
        # Empty/whitespace means "docker default" (the field defaults to ""),
        # so it must validate — a bare step leaves it empty.
        handler = _get_handler()
        for empty in ["", "   "]:
            errors = handler.validate_config({"image": "python:3.12", "network_mode": empty})
            assert errors == [], f"Expected accept for network_mode={empty!r}, got {errors}"

    def test_network_mode_conflicts_with_network_disabled_true(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "python:3.12", "network_mode": "host", "network_disabled": True}
        )
        assert any("cannot be combined" in e for e in errors)

    def test_attach_docker_socket_non_bool_rejected(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "python:3.12", "attach_docker_socket": "yes"})
        assert any("attach_docker_socket" in e for e in errors)

    def test_attach_docker_socket_bool_accepted(self) -> None:
        handler = _get_handler()
        for v in (True, False):
            errors = handler.validate_config({"image": "python:3.12", "attach_docker_socket": v})
            assert errors == [], f"Expected accept for {v!r}, got {errors}"

    def test_privileged_non_bool_rejected(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "python:3.12", "privileged": "yes"})
        assert any("privileged" in e for e in errors)

    def test_privileged_bool_accepted(self) -> None:
        handler = _get_handler()
        for v in (True, False):
            errors = handler.validate_config({"image": "python:3.12", "privileged": v})
            assert errors == [], f"Expected accept for {v!r}, got {errors}"

    def test_pid_mode_valid_values_pass(self) -> None:
        handler = _get_handler()
        for mode in ("host", "container:other"):
            errors = handler.validate_config({"image": "python:3.12", "pid_mode": mode})
            assert errors == [], f"Expected accept for pid_mode={mode!r}, got {errors}"

    def test_pid_mode_invalid_value_rejected(self) -> None:
        handler = _get_handler()
        for bad in ("private", "none", "host;rm", "container:bad name"):
            errors = handler.validate_config({"image": "python:3.12", "pid_mode": bad})
            assert any("pid_mode" in e for e in errors), f"Expected reject for {bad!r}"

    def test_extra_mounts_valid_entries_pass(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "python:3.12",
                "extra_mounts": [
                    "/var/run/netns:/var/run/netns:shared",
                    "/host/data:/data:ro",
                    "/host/x:/x",
                ],
            }
        )
        assert errors == [], errors

    def test_extra_mounts_invalid_entries_rejected(self) -> None:
        handler = _get_handler()
        bad_lists = [
            ["relative:/dst"],
            ["/src:/dst:../opts"],
            ["/etc/../etc:/dst"],
            ["/src /with space:/dst"],
            ["not-a-mount"],
            [""],
            [123],
        ]
        for bad in bad_lists:
            errors = handler.validate_config({"image": "python:3.12", "extra_mounts": bad})
            assert any("extra_mounts" in e for e in errors), f"Expected reject for {bad!r}"

    def test_extra_mounts_must_be_list(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "python:3.12", "extra_mounts": "/src:/dst"})
        assert any("extra_mounts" in e for e in errors)


class TestRunContainerDockerCommand:
    """Tests for docker command construction logic.

    Uses the handler's build_docker_args helper to verify that
    --network=none is present/absent based on network_disabled.
    """

    def test_network_disabled_defaults_to_false(self) -> None:
        """When network_disabled is not set, preserve Docker's default networking."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--network=none" not in args

    def test_network_disabled_false_is_honored(self) -> None:
        """When network_disabled is False, --network=none should be absent."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "network_disabled": False},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--network=none" not in args

    def test_network_disabled_true_is_honored(self) -> None:
        """When network_disabled is True, --network=none should be present."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "network_disabled": True},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--network=none" in args

    def test_shared_workspace_not_mounted_by_default(self) -> None:
        """No /shared mount when shared_workspace_path is not supplied."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert not any(a.endswith(":/shared") for a in args)

    def test_shared_workspace_mounted_when_path_supplied(self) -> None:
        """The shared workspace path is bind-mounted at /shared (legacy mode)."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
            shared_workspace_path="/data/shared/run1",
        )
        assert "-v" in args
        assert "/data/shared/run1:/shared" in args

    def test_shared_workspace_mount_path_override_for_bind_mount(self) -> None:
        """shared_path overrides the container-visible mount target for bind mode."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "shared_path": "/mnt/shared"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
            shared_workspace_path="/data/shared/run1",
        )
        assert "-v" in args
        assert "/data/shared/run1:/mnt/shared" in args
        assert "/data/shared/run1:/shared" not in args

    def test_shared_workspace_volume_subpath_when_volume_supplied(self) -> None:
        """A named volume mounts only the run's subpath at /shared."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
            shared_workspace_volume="hegemony-dev-shared-workspaces",
        )
        assert "--mount" in args
        assert (
            "type=volume,source=hegemony-dev-shared-workspaces,target=/shared,volume-subpath=run1"
            in args
        )
        # Volume mode must not also emit a bind mount for /shared.
        assert not any(a.endswith(":/shared") for a in args)

    def test_shared_workspace_mount_path_override_for_volume_subpath(self) -> None:
        """shared_path overrides the container-visible mount target for volume mode."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "shared_path": "/mnt/shared"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
            shared_workspace_volume="hegemony-dev-shared-workspaces",
        )
        assert "--mount" in args
        assert (
            "type=volume,source=hegemony-dev-shared-workspaces,target=/mnt/shared,volume-subpath=run1"
            in args
        )

    def test_shared_workspace_volume_takes_precedence_over_path(self) -> None:
        """When both are supplied, the named volume wins (no bind mount)."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
            shared_workspace_path="/data/shared/run1",
            shared_workspace_volume="hegemony-dev-shared-workspaces",
        )
        assert "--mount" in args
        assert "/data/shared/run1:/shared" not in args

    def test_network_mode_sets_explicit_network(self) -> None:
        """When network_mode is set, --network=<mode> is included."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "network_mode": "clab-mylab"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--network=clab-mylab" in args
        assert "--network=none" not in args

    def test_network_mode_host_supported(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "network_mode": "host"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--network=host" in args

    def test_network_mode_container_namespace(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "network_mode": "container:other"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--network=container:other" in args

    def test_attach_docker_socket_adds_bind_mount(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "attach_docker_socket": True},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "-v" in args
        assert "/var/run/docker.sock:/var/run/docker.sock" in args

    def test_attach_docker_socket_omitted_by_default(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "/var/run/docker.sock:/var/run/docker.sock" not in args

    def test_privileged_adds_flag(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "privileged": True},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--privileged" in args

    def test_privileged_omitted_by_default(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--privileged" not in args

    def test_pid_mode_adds_flag(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "pid_mode": "host"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "--pid=host" in args

    def test_pid_mode_omitted_by_default(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert not any(a.startswith("--pid=") for a in args)

    def test_extra_mounts_adds_bind_mounts(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={
                "image": "python:3.12",
                "extra_mounts": [
                    "/var/run/netns:/var/run/netns:shared",
                    "/host/data:/data:ro",
                ],
            },
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "/var/run/netns:/var/run/netns:shared" in args
        assert "/host/data:/data:ro" in args
        # Each entry preceded by -v
        assert args.count("-v") >= 2

    def test_extra_mounts_omitted_by_default(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert not any(":/var/run/netns" in a for a in args)

    def test_env_vars_exclude_platform_prefixes(self) -> None:
        """Platform-owned environment variables are filtered out."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={
                "image": "python:3.12",
                "env": {
                    "MY_VAR": "value",
                    "HEGEMONY_SECRET": "hidden",
                    "HEGEMONY_INTERNAL_SECRET": "hidden",
                },
            },
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "-e" in args
        assert "MY_VAR=value" in args
        assert "HEGEMONY_SECRET=hidden" not in args
        assert "HEGEMONY_INTERNAL_SECRET=hidden" not in args

    def test_resource_limits_applied(self) -> None:
        """Memory and CPU limits are included in docker args."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "memory": "1g", "cpus": "2.0"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        mem_idx = args.index("--memory")
        assert args[mem_idx + 1] == "1g"
        cpus_idx = args.index("--cpus")
        assert args[cpus_idx + 1] == "2.0"

    def test_labels_included(self) -> None:
        """Handler labels are present in docker args."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "hegemony.handler_id=container.run" in args
        assert "hegemony.run_id=run1" in args
        assert "hegemony.step_run_id=step1" in args

    def test_stack_label_added_when_stack_name_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """HEGEMONY_STACK_NAME stamps the stack discriminator label."""
        handler = _get_handler()
        monkeypatch.setenv("HEGEMONY_STACK_NAME", "hegemony-demo")
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert "hegemony.stack=hegemony-demo" in args

    def test_no_stack_label_without_stack_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        handler = _get_handler()
        monkeypatch.delenv("HEGEMONY_STACK_NAME", raising=False)
        args = handler.build_docker_args(
            config={"image": "python:3.12"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )
        assert not any("hegemony.stack=" in str(a) for a in args)

    def test_no_entrypoint_preserves_existing_shell_command_args(self) -> None:
        """Omitting entrypoint must keep today's docker args unchanged."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "command": ["python scripts/test.py"]},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        assert args == [
            "create",
            "--name",
            "hegemony-test",
            "--memory",
            "512m",
            "--cpus",
            "1.0",
            "-w",
            "/workspace",
            "--label",
            "hegemony.run_id=run1",
            "--label",
            "hegemony.step_run_id=step1",
            "--label",
            "hegemony.handler_id=container.run",
            "-e",
            "PYTHONUNBUFFERED=1",
            "python:3.12",
            "sh",
            "-c",
            "set -e\npython scripts/test.py",
        ]

    def test_entrypoint_string_overrides_image_entrypoint_for_shell_script(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={
                "image": "hashicorp/terraform:1.9",
                "entrypoint": "/bin/sh",
                "command": ["terraform version"],
            },
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        entrypoint_idx = args.index("--entrypoint")
        image_idx = args.index("hashicorp/terraform:1.9")
        assert args[entrypoint_idx + 1] == "/bin/sh"
        assert entrypoint_idx < image_idx
        assert args[image_idx:] == [
            "hashicorp/terraform:1.9",
            "-c",
            "set -e\nterraform version",
        ]

    def test_entrypoint_list_uses_first_item_as_entrypoint_and_rest_as_args(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={
                "image": "alpine:3.20",
                "entrypoint": ["/usr/bin/env", "bash", "-lc"],
                "command": ["echo ${BASH_VERSION}"],
            },
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        entrypoint_idx = args.index("--entrypoint")
        image_idx = args.index("alpine:3.20")
        assert args[entrypoint_idx + 1] == "/usr/bin/env"
        assert entrypoint_idx < image_idx
        assert args[image_idx:] == [
            "alpine:3.20",
            "bash",
            "-lc",
            "set -e\necho ${BASH_VERSION}",
        ]

    def test_entrypoint_list_without_command_passes_remaining_args_only(self) -> None:
        handler = _get_handler()
        args = handler.build_docker_args(
            config={
                "image": "hashicorp/terraform:1.9",
                "entrypoint": ["terraform", "version"],
            },
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        entrypoint_idx = args.index("--entrypoint")
        image_idx = args.index("hashicorp/terraform:1.9")
        assert args[entrypoint_idx + 1] == "terraform"
        assert entrypoint_idx < image_idx
        assert args[image_idx:] == ["hashicorp/terraform:1.9", "version"]

    def test_command_list_uses_shell_form_for_single_line(self) -> None:
        """Single command lines from the UI must run through sh -c with set -e."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "command": ["python scripts/test.py"]},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        assert args[-3:] == ["sh", "-c", "set -e\npython scripts/test.py"]

    def test_command_string_uses_fail_fast_shell(self) -> None:
        """String commands must also run with set -e to avoid masking failures."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "command": "false\necho should-not-run"},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        assert args[-3:] == ["sh", "-c", "set -e\nfalse\necho should-not-run"]

    def test_command_list_joins_multiple_lines_with_newlines(self) -> None:
        """Multiple UI command lines run as sequential statements under set -e."""
        handler = _get_handler()
        args = handler.build_docker_args(
            config={"image": "python:3.12", "command": ["pwd", "python scripts/test.py"]},
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        assert args[-3:] == ["sh", "-c", "set -e\npwd\npython scripts/test.py"]

    def test_command_list_supports_multiline_block_entries(self) -> None:
        """Multi-line block-scalar entries (e.g. for-loops) must not corrupt the
        joined script with stray `&&` after a trailing newline."""
        handler = _get_handler()
        multiline = "for ip in 1 2 3; do\n  echo $ip\ndone\n"
        args = handler.build_docker_args(
            config={
                "image": "alpine",
                "command": ["echo start", multiline, "echo done"],
            },
            container_name="hegemony-test",
            run_id="run1",
            step_run_id="step1",
        )

        shell_cmd = args[-1]
        assert args[-3:-1] == ["sh", "-c"]
        assert shell_cmd.startswith("set -e\n")
        # Entries are stripped of surrounding whitespace then newline-joined,
        # so there is no line that begins with "&&" or other shell metachars.
        for line in shell_cmd.splitlines():
            assert not line.lstrip().startswith("&&")
        assert "for ip in 1 2 3; do" in shell_cmd
        assert "done" in shell_cmd
        assert shell_cmd.endswith("echo done")


class TestRunContainerAttachmentProvisioning:
    """Tests for run_container attachment staging behavior."""

    @pytest.mark.asyncio
    async def test_execute_stages_selected_attachment_at_attachments_root(
        self, monkeypatch, tmp_path
    ):
        """Selected flow attachment should be provisioned under /attachments.

        This supports container commands like: ``python /attachments/scripts/test.py``
        regardless of ``working_dir``.
        """

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))

        # Run attachment payload returned by internal API (snapshot of flow attachments)
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[{"filename": "scripts/test.py", "content": "print('ok')\n"}]),
        )

        # Pin staging dir for assertions
        staging_dir = tmp_path / "staging"
        monkeypatch.setattr(
            "tempfile.mkdtemp",
            make_mkdtemp_mock(staging_dir),
        )

        cp_dests: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            # Validate attachment provisioning at docker cp time.
            if len(cmd) >= 4 and cmd[1] == "cp":
                src = cmd[2]
                dest = cmd[3]
                cp_dests.append(dest)
                assert src.endswith("/.")
                src_dir = src[: -len("/.")]
                if dest.endswith(":/"):
                    assert os.path.isdir(os.path.join(src_dir, "attachments"))
                    assert os.path.isdir(os.path.join(src_dir, "artifacts"))
                    assert os.path.isdir(os.path.join(src_dir, "workspace"))
                elif dest.endswith(":/attachments/"):
                    assert os.path.exists(os.path.join(src_dir, "scripts", "test.py"))
                    # Attachments land under /attachments, not the workspace root, and
                    # the legacy /workspace/flow/<path> duplicate is no longer written.
                    assert not os.path.exists(os.path.join(src_dir, "flow", "scripts", "test.py"))

            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        # Mock asyncio.create_subprocess_exec for the "docker start -a" stage
        mock_stdout = make_output_stream([])
        mock_stderr = make_output_stream([])
        mock_proc = AsyncMock()
        mock_proc.stdout = mock_stdout
        mock_proc.stderr = mock_stderr
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-12345678",
            flow_id="flow-123",
            step_run_id="step-12345678",
            step_id="step-1",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "python:3.12-slim",
                "command": ["python scripts/test.py"],
                "working_dir": "/workspace",
            },
            mounted_files=["scripts/test.py"],
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert "exited with code 0" in result.summary.lower()
        # Attachments were copied to /attachments inside the container.
        assert any(d.endswith(":/attachments/") for d in cp_dests)

        # Cleaned in finally block by handler
        assert not Path(staging_dir).exists()

    @pytest.mark.asyncio
    async def test_execute_honors_attachments_path_override(self, monkeypatch, tmp_path):
        """A custom attachments_path overrides the default /attachments root."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[{"filename": "scripts/test.py", "content": "print('ok')\n"}]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        cp_dests: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp":
                cp_dests.append(cmd[3])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-override",
            flow_id="flow-123",
            step_run_id="step-override",
            step_id="step-1",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "python:3.12-slim",
                "command": ["python /opt/files/scripts/test.py"],
                "attachments_path": "/opt/files",
            },
            mounted_files=["scripts/test.py"],
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert any(d.endswith(":/opt/files/") for d in cp_dests)
        assert not any(d.endswith(":/attachments/") for d in cp_dests)
        assert any(d.endswith(":/") for d in cp_dests)

    @pytest.mark.asyncio
    async def test_execute_stages_completed_step_outputs_under_default_root(
        self, monkeypatch, tmp_path
    ):
        """Completed step outputs are exposed under /step_outputs by default."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_step_outputs",
            AsyncMock(
                return_value={
                    "prep-step": {
                        "success": True,
                        "status": "SUCCESS",
                        "summary": "Prepared inputs",
                        "metrics": {"targets": 2},
                        "metrics_truncated": False,
                        "output": {"stdout": "prep ok"},
                        "error": None,
                        "evidence_count": 1,
                        "finished_at": "2026-06-03T10:15:00Z",
                    }
                }
            ),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        cp_dests: list[str] = []
        seen_paths: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp":
                cp_dests.append(cmd[3])
                src_dir = cmd[2][: -len("/.")]
                for root, _dirs, files in os.walk(src_dir):
                    for file_name in files:
                        seen_paths.append(os.path.relpath(os.path.join(root, file_name), src_dir))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-step-outputs",
            flow_id="flow-123",
            step_run_id="step-step-outputs",
            step_id="container-step",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "command": ["ls -la /step_outputs/prep-step"],
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert any(dest.endswith(":/step_outputs/") for dest in cp_dests)
        assert "prep-step/details.json" in seen_paths
        assert "prep-step/output.json" in seen_paths
        assert "prep-step/metrics.json" in seen_paths
        assert "prep-step/status.txt" in seen_paths
        assert "prep-step/summary.txt" in seen_paths
        assert "prep-step/step_id.txt" in seen_paths

    @pytest.mark.asyncio
    async def test_execute_mounts_only_selected_step_outputs(self, monkeypatch, tmp_path):
        """mounted_step_outputs limits snapshot mounting to the selected upstream steps."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_step_outputs",
            AsyncMock(
                return_value={
                    "prep-step": {
                        "success": True,
                        "status": "SUCCESS",
                        "summary": "Prepared inputs",
                        "metrics": {},
                        "metrics_truncated": False,
                        "output": {"stdout": "prep ok"},
                        "error": None,
                        "evidence_count": 0,
                        "finished_at": None,
                    },
                    "other-step": {
                        "success": True,
                        "status": "SUCCESS",
                        "summary": "Should stay hidden",
                        "metrics": {},
                        "metrics_truncated": False,
                        "output": {"stdout": "other ok"},
                        "error": None,
                        "evidence_count": 0,
                        "finished_at": None,
                    },
                }
            ),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        seen_paths: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp" and cmd[3].endswith(":/step_outputs/"):
                src_dir = cmd[2][: -len("/.")]
                for root, _dirs, files in os.walk(src_dir):
                    for file_name in files:
                        seen_paths.append(os.path.relpath(os.path.join(root, file_name), src_dir))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-selected-step-outputs",
            flow_id="flow-123",
            step_run_id="step-selected-step-outputs",
            step_id="container-step",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "mounted_step_outputs": ["prep-step"],
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert "prep-step/details.json" in seen_paths
        assert not any(path.startswith("other-step/") for path in seen_paths)

    @pytest.mark.asyncio
    async def test_execute_mounts_no_step_outputs_when_explicitly_none(self, monkeypatch, tmp_path):
        """mounted_step_outputs=[] keeps the /step_outputs root but skips snapshot copies."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_step_outputs",
            AsyncMock(
                return_value={
                    "prep-step": {
                        "success": True,
                        "status": "SUCCESS",
                        "summary": "Prepared inputs",
                        "metrics": {},
                        "metrics_truncated": False,
                        "output": {},
                        "error": None,
                        "evidence_count": 0,
                        "finished_at": None,
                    }
                }
            ),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        cp_dests: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp":
                cp_dests.append(cmd[3])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-no-step-outputs",
            flow_id="flow-123",
            step_run_id="step-no-step-outputs",
            step_id="container-step",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "mounted_step_outputs": [],
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert any(dest.endswith(":/") for dest in cp_dests)
        assert not any(dest.endswith(":/step_outputs/") for dest in cp_dests)

    @pytest.mark.asyncio
    async def test_execute_honors_step_outputs_path_override(self, monkeypatch, tmp_path):
        """A custom step_outputs_path overrides the default /step_outputs root."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_step_outputs",
            AsyncMock(
                return_value={
                    "prep-step": {
                        "success": True,
                        "status": "SUCCESS",
                        "summary": "Prepared inputs",
                        "metrics": {},
                        "metrics_truncated": False,
                        "output": {},
                        "error": None,
                        "evidence_count": 0,
                        "finished_at": None,
                    }
                }
            ),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        cp_dests: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp":
                cp_dests.append(cmd[3])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-step-outputs-override",
            flow_id="flow-123",
            step_run_id="step-step-outputs-override",
            step_id="container-step",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "step_outputs_path": "/opt/step-outputs",
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert any(dest.endswith(":/opt/step-outputs/") for dest in cp_dests)
        assert not any(dest.endswith(":/step_outputs/") for dest in cp_dests)

    @pytest.mark.asyncio
    async def test_execute_materializes_container_roots_even_when_attachments_are_empty(
        self, monkeypatch, tmp_path
    ):
        """Container-visible roots should exist even when no attachments are selected."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        cp_sources: list[tuple[str, str]] = []
        saw_root_dirs = False

        def fake_subprocess_run(cmd, *args, **kwargs):
            nonlocal saw_root_dirs
            if len(cmd) >= 4 and cmd[1] == "cp":
                cp_sources.append((cmd[2], cmd[3]))
                if cmd[3].endswith(":/"):
                    src_dir = cmd[2][: -len("/.")]
                    assert os.path.isdir(os.path.join(src_dir, "attachments"))
                    assert os.path.isdir(os.path.join(src_dir, "artifacts"))
                    assert os.path.isdir(os.path.join(src_dir, "artifacts", "new"))
                    assert os.path.isdir(os.path.join(src_dir, "step_outputs"))
                    assert os.path.isdir(os.path.join(src_dir, "workspace"))
                    saw_root_dirs = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-empty-attachments",
            flow_id="flow-123",
            step_run_id="step-empty-attachments",
            step_id="step-1",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "command": ["ls -la /attachments"],
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert saw_root_dirs is True
        assert any(dest.endswith(":/") for _src, dest in cp_sources)
        assert not any(dest.endswith(":/attachments/") for _src, dest in cp_sources)

    @pytest.mark.asyncio
    async def test_execute_collects_new_text_artifacts_from_default_upload_folder(
        self, monkeypatch, tmp_path
    ):
        """Text files created under /artifacts/new are harvested as step artifacts."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(return_value=[]),
        )

        upload_mock = AsyncMock(return_value=True)
        monkeypatch.setattr("apps.worker.api_utils.upload_binary_artifact", upload_mock)

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        harvested_sources: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp" and ":/artifacts/new/." in cmd[2]:
                harvested_sources.append(cmd[2])
                harvest_dir = Path(cmd[3])
                (harvest_dir / "nested").mkdir(parents=True, exist_ok=True)
                (harvest_dir / "report.txt").write_text("hello from container\n")
                (harvest_dir / "nested" / "payload.json").write_text('{"ok": true}\n')
                (harvest_dir / "binary.bin").write_bytes(b"\x00\x01\x02")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b"stdout\n", b""])
        mock_proc.stderr = make_output_stream([b"stderr\n", b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-generated-artifacts",
            flow_id="flow-123",
            step_run_id="step-generated-artifacts",
            step_id="container-step",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "command": ["echo ready"],
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert any(source.endswith(":/artifacts/new/.") for source in harvested_sources)
        assert result.evidence is not None
        assert result.evidence[0]["name"] == "container_output_container-step"
        generated_artifacts = {artifact["name"]: artifact for artifact in result.evidence[1:]}
        assert set(generated_artifacts) == {"report.txt", "nested/payload.json"}
        assert all(artifact["kind"] == "step_result" for artifact in generated_artifacts.values())
        assert generated_artifacts["report.txt"]["content_text"] == "hello from container\n"
        assert generated_artifacts["nested/payload.json"]["content_text"] == '{"ok": true}\n'
        # The binary file is uploaded as a downloadable artifact, not inlined.
        assert upload_mock.await_count == 1
        assert upload_mock.await_args is not None
        upload_kwargs = upload_mock.await_args.kwargs
        assert upload_kwargs["name"] == "binary.bin"
        assert upload_kwargs["kind"] == "downloadable_file"
        assert upload_kwargs["run_id"] == "run-generated-artifacts"

    @pytest.mark.asyncio
    async def test_execute_honors_new_artifacts_path_override(self, monkeypatch, tmp_path):
        """A custom new_artifacts_path overrides the default /artifacts/new folder."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        cp_sources: list[str] = []
        saw_override_root = False

        def fake_subprocess_run(cmd, *args, **kwargs):
            nonlocal saw_override_root
            if len(cmd) >= 4 and cmd[1] == "cp":
                cp_sources.append(cmd[2])
                if cmd[3].endswith(":/"):
                    src_dir = cmd[2][: -len("/.")]
                    assert os.path.isdir(os.path.join(src_dir, "not_artifacts", "not_new"))
                    saw_override_root = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-generated-artifacts-override",
            flow_id="flow-123",
            step_run_id="step-generated-artifacts-override",
            step_id="container-step",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "artifacts_path": "/not_artifacts",
                "new_artifacts_path": "/not_artifacts/not_new",
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert saw_override_root is True
        assert any(source.endswith(":/not_artifacts/not_new/.") for source in cp_sources)

    def test_validate_rejects_relative_attachments_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "alpine:3.20", "attachments_path": "files"})
        assert any("absolute path" in e for e in errors)

    def test_validate_rejects_traversal_attachments_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "attachments_path": "/opt/../etc"}
        )
        assert any("must not contain '..'" in e for e in errors)

    def test_validate_treats_empty_attachments_path_as_unset(self) -> None:
        # Empty/whitespace means "use the documented default" (the field
        # defaults to ""); a bare step leaves it empty and must still validate.
        handler = _get_handler()
        for empty in ("", "  "):
            errors = handler.validate_config({"image": "alpine:3.20", "attachments_path": empty})
            assert errors == [], f"Expected accept for attachments_path={empty!r}, got {errors}"

    def test_validate_accepts_attachments_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "alpine:3.20", "attachments_path": "/opt/files"})
        assert errors == []

    def test_validate_rejects_relative_artifacts_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "alpine:3.20", "artifacts_path": "artifacts"})
        assert any("absolute path" in e for e in errors)

    def test_validate_accepts_artifacts_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "artifacts_path": "/opt/artifacts"}
        )
        assert errors == []

    def test_validate_rejects_relative_new_artifacts_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "new_artifacts_path": "artifacts/new"}
        )
        assert any("absolute path" in e for e in errors)

    def test_validate_accepts_new_artifacts_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "new_artifacts_path": "/opt/artifacts/new"}
        )
        assert errors == []

    def test_validate_rejects_relative_step_outputs_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "step_outputs_path": "step_outputs"}
        )
        assert any("absolute path" in e for e in errors)

    def test_validate_accepts_step_outputs_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "step_outputs_path": "/opt/step-outputs"}
        )
        assert errors == []

    def test_validate_rejects_relative_shared_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "alpine:3.20", "shared_path": "shared"})
        assert any("absolute path" in e for e in errors)

    def test_validate_accepts_shared_path(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config({"image": "alpine:3.20", "shared_path": "/mnt/shared"})
        assert errors == []

    def test_validate_rejects_invalid_mounted_artifacts(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "mounted_artifacts": ["prep", "  "]}
        )
        assert any("mounted_artifacts[1]" in e for e in errors)

    def test_validate_rejects_invalid_mounted_step_outputs(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "mounted_step_outputs": ["prep", "  "]}
        )
        assert any("mounted_step_outputs[1]" in e for e in errors)


class TestRunContainerOutputStreaming:
    """Tests for batched output streaming via emit_progress."""

    @pytest.mark.asyncio
    async def test_emit_progress_called_with_output_milestone(self, monkeypatch, tmp_path):
        """Container stdout/stderr should be streamed via emit_progress with milestone=output."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr(
            "tempfile.mkdtemp",
            make_mkdtemp_mock(staging_dir),
        )
        monkeypatch.setattr(
            "subprocess.run",
            lambda cmd, *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )

        # Build mock streams that return lines then EOF
        stdout_lines = [b"line1\n", b"line2\n", b""]
        stderr_lines = [b"err1\n", b""]
        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream(stdout_lines)
        mock_proc.stderr = make_output_stream(stderr_lines)
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )

        # Track emit_progress calls
        progress_calls: list[tuple[str, dict]] = []

        async def track_emit(message: str, device_id=None, attrs=None):
            progress_calls.append((message, attrs or {}))
            return True

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-stream-test",
            flow_id="flow-123",
            step_run_id="step-stream-test",
            step_id="step-1",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={"image": "python:3.12-slim"},
        )
        ctx._emit_progress = track_emit

        result = await handler.execute(ctx)

        assert result.success is True

        # Check that output milestone events were emitted
        output_events = [(msg, a) for msg, a in progress_calls if a.get("milestone") == "output"]
        assert len(output_events) > 0, "Expected at least one output milestone progress event"

        # Verify stream labels
        streams_seen = {a["stream"] for _, a in output_events}
        assert "stdout" in streams_seen, "Expected stdout stream in output events"
        assert "stderr" in streams_seen, "Expected stderr stream in output events"

        # Verify artifact still contains full output
        assert result.evidence is not None
        container_output = result.evidence[0]
        assert container_output["kind"] == "container_output"
        content = container_output["content_json"]
        assert "line1" in content["stdout"]
        assert "line2" in content["stdout"]
        assert "err1" in content["stderr"]

    @pytest.mark.asyncio
    async def test_emit_progress_failure_does_not_crash_handler(self, monkeypatch, tmp_path):
        """If emit_progress fails, the handler should still complete successfully."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr(
            "tempfile.mkdtemp",
            make_mkdtemp_mock(staging_dir),
        )
        monkeypatch.setattr(
            "subprocess.run",
            lambda cmd, *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )

        stdout_lines = [b"hello\n", b""]
        stderr_lines = [b""]
        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream(stdout_lines)
        mock_proc.stderr = make_output_stream(stderr_lines)
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )

        # emit_progress always raises
        async def failing_emit(message: str, device_id=None, attrs=None):
            raise ConnectionError("API unavailable")

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-fail-emit",
            flow_id="flow-123",
            step_run_id="step-fail-emit",
            step_id="step-1",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={"image": "python:3.12-slim"},
        )
        ctx._emit_progress = failing_emit

        result = await handler.execute(ctx)

        # Handler should succeed despite emit failures
        assert result.success is True
        assert result.evidence is not None


class TestRunContainerMountStepArtifacts:
    """Tests for mounted_artifacts and legacy mount_step_artifacts provisioning."""

    @pytest.mark.asyncio
    async def test_execute_provisions_selected_artifacts_under_artifacts_root(
        self, monkeypatch, tmp_path
    ):
        """mounted_artifacts copies selected upstream artifacts under /artifacts by default."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(
                return_value=[
                    {
                        "id": "a1",
                        "step_id": "prep-step",
                        "name": "inventory.json",
                        "kind": "report",
                        "content_text": '{"ok": true}\n',
                    },
                    {
                        "id": "a2",
                        "step_id": "other-step",
                        "name": "ignored.json",
                        "kind": "report",
                        "content_text": '{"ok": false}\n',
                    },
                ]
            ),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        cp_dests: list[str] = []
        seen_paths: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp":
                cp_dests.append(cmd[3])
                src_dir = cmd[2][: -len("/.")]
                for root, _dirs, files in os.walk(src_dir):
                    for file_name in files:
                        seen_paths.append(os.path.relpath(os.path.join(root, file_name), src_dir))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-artifacts-root",
            flow_id="flow-123",
            step_run_id="step-artifacts-root",
            step_id="container-step",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "mounted_artifacts": ["prep-step"],
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert any(dest.endswith(":/artifacts/") for dest in cp_dests)
        assert "prep-step/inventory.json" in seen_paths
        assert "other-step/ignored.json" not in seen_paths

    def test_validate_requires_step(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "mount_step_artifacts": [{"as": "evidence/"}]}
        )
        assert any("mount_step_artifacts[0].step" in e for e in errors)

    def test_validate_rejects_non_list(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "mount_step_artifacts": {"step": "x"}}
        )
        assert any("must be a list" in e for e in errors)

    def test_validate_rejects_absolute_as(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "alpine:3.20",
                "mount_step_artifacts": [{"step": "s1", "as": "/etc/x"}],
            }
        )
        assert any("relative path" in e for e in errors)

    def test_validate_rejects_traversal_as(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {
                "image": "alpine:3.20",
                "mount_step_artifacts": [{"step": "s1", "as": "../escape/"}],
            }
        )
        assert any("relative path" in e for e in errors)

    def test_validate_accepts_minimal_entry(self) -> None:
        handler = _get_handler()
        errors = handler.validate_config(
            {"image": "alpine:3.20", "mount_step_artifacts": [{"step": "collect"}]}
        )
        assert errors == []

    @pytest.mark.asyncio
    async def test_execute_provisions_step_artifacts_into_subdir(self, monkeypatch, tmp_path):
        """mount_step_artifacts writes upstream-step artifacts into staging subdir."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(
                return_value=[
                    {
                        "id": "a1",
                        "step_id": "collect",
                        "name": "sw1:show running-config",
                        "kind": "cli_output",
                        "content_text": "hostname sw1\n",
                    },
                    {
                        "id": "a2",
                        "step_id": "collect",
                        "name": "sw2:show running-config",
                        "kind": "cli_output",
                        "content_text": "hostname sw2\n",
                    },
                    {
                        "id": "a3",
                        "step_id": "other",
                        "name": "ignored",
                        "kind": "cli_output",
                        "content_text": "no\n",
                    },
                    {
                        "id": "a4",
                        "step_id": "collect",
                        "name": "noise",
                        "kind": "error",
                        "content_text": "skip me\n",
                    },
                ]
            ),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        seen_paths: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp":
                src_dir = cmd[2][: -len("/.")]
                for root, _dirs, files in os.walk(src_dir):
                    for f in files:
                        seen_paths.append(os.path.relpath(os.path.join(root, f), src_dir))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-art-test",
            flow_id="flow-123",
            step_run_id="step-art-test",
            step_id="push",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "mount_step_artifacts": [
                    {"step": "collect", "as": "evidence/", "kind": "cli_output"}
                ],
            },
        )

        result = await handler.execute(ctx)
        assert result.success is True

        evidence_files = [p for p in seen_paths if p.startswith("evidence/")]
        assert len(evidence_files) == 2, f"unexpected provisioning: {seen_paths}"
        joined = "|".join(evidence_files)
        assert "sw1_show_running-config" in joined
        assert "sw2_show_running-config" in joined
        assert not any("ignored" in p for p in seen_paths)
        assert not any("noise" in p for p in seen_paths)

    @pytest.mark.asyncio
    async def test_execute_dedupes_artifact_names_across_mount_entries(self, monkeypatch, tmp_path):
        """Same-named artifacts mounted into the same subdir get unique filenames."""

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_artifacts",
            AsyncMock(
                return_value=[
                    {
                        "id": "a1",
                        "step_id": "collect-a",
                        "name": "output",
                        "kind": "cli_output",
                        "content_text": "first\n",
                    },
                    {
                        "id": "a2",
                        "step_id": "collect-b",
                        "name": "output",
                        "kind": "cli_output",
                        "content_text": "second\n",
                    },
                ]
            ),
        )

        staging_dir = tmp_path / "staging"
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(staging_dir))

        seen_paths: list[str] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp":
                src_dir = cmd[2][: -len("/.")]
                for root, _dirs, files in os.walk(src_dir):
                    for f in files:
                        seen_paths.append(os.path.relpath(os.path.join(root, f), src_dir))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-art-test",
            flow_id="flow-123",
            step_run_id="step-art-test",
            step_id="push",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={
                "image": "alpine:3.20",
                "mount_step_artifacts": [
                    {"step": "collect-a", "as": "evidence/"},
                    {"step": "collect-b", "as": "evidence/"},
                ],
            },
        )

        result = await handler.execute(ctx)

        assert result.success is True
        assert {p for p in seen_paths if p.startswith("evidence/")} == {
            "evidence/output",
            "evidence/output_1",
        }


class TestCollectGeneratedArtifacts:
    """Unit tests for harvesting text + binary files from the staging folder."""

    def test_separates_text_and_binary_files(self, tmp_path):
        """Text files become inline artifacts; binary files are returned for upload."""
        from hegemony_steps_container.run import _collect_generated_text_artifacts

        (tmp_path / "report.txt").write_text("hello\n")
        (tmp_path / "image.bin").write_bytes(b"\x00\x01\x02\x03")

        text_artifacts, binary_files, skipped = _collect_generated_text_artifacts(
            str(tmp_path), max_binary_size=1024
        )

        assert skipped == []
        assert {a["name"] for a in text_artifacts} == {"report.txt"}
        assert text_artifacts[0]["content_text"] == "hello\n"
        assert len(binary_files) == 1
        assert binary_files[0]["name"] == "image.bin"
        assert binary_files[0]["size"] == 4
        assert binary_files[0]["path"].endswith("image.bin")

    def test_skips_binary_files_over_size_cap(self, tmp_path):
        """An over-cap binary is skipped, and reported by name rather than counted."""
        from hegemony_steps_container.run import _collect_generated_text_artifacts

        (tmp_path / "big.bin").write_bytes(b"\x00" * 2048)

        text_artifacts, binary_files, skipped = _collect_generated_text_artifacts(
            str(tmp_path), max_binary_size=1024
        )

        assert text_artifacts == []
        assert binary_files == []
        assert skipped == [{"name": "big.bin", "size": 2048, "reason": "too_large"}]


class TestGeneratedArtifactCapWiring:
    """End-to-end: run_artifact_max_file_size_bytes reaches the harvest.

    Guards the settings -> WorkerHandlerServices.container_runtime() ->
    handler chain the same way the daemon-selection tests guard docker_host.
    A stale step-plugins pin - one whose harvest still swallows the drop -
    fails here, because the cap the host configured has to come back out as
    a report on the step.
    """

    @staticmethod
    def _fake_settings(max_file_size_bytes: int):
        """Settings stub carrying just the fields container_runtime() reads."""
        return SimpleNamespace(
            docker_bin="docker",
            shared_workspaces_enabled=False,
            shared_workspace_root="/data/shared",
            shared_workspace_volume="",
            container_docker_host=SANDBOX_DOCKER_HOST,
            run_artifact_max_file_size_bytes=max_file_size_bytes,
        )

    async def _execute_with_harvest(self, monkeypatch, tmp_path, *, cap: int, payload: bytes):
        """Run the handler offline with ``payload`` waiting in /artifacts/new.

        Returns the handler result and the binary-upload mock, so a caller can
        assert both what the step reported and whether the file was uploaded.
        """

        handler = _get_handler()

        monkeypatch.setattr(handler, "_preflight_cleanup", AsyncMock(return_value=None))
        monkeypatch.setattr(handler, "_force_remove_container", AsyncMock(return_value=None))
        monkeypatch.setattr("packages.core.settings.get_settings", lambda: self._fake_settings(cap))
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments", AsyncMock(return_value=[])
        )
        monkeypatch.setattr("apps.worker.api_utils.fetch_run_artifacts", AsyncMock(return_value=[]))
        upload_mock = AsyncMock(return_value=True)
        monkeypatch.setattr("apps.worker.api_utils.upload_binary_artifact", upload_mock)
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(tmp_path / "staging"))

        def fake_subprocess_run(cmd, *args, **kwargs):
            if len(cmd) >= 4 and cmd[1] == "cp" and ":/artifacts/new/." in cmd[2]:
                Path(cmd[3], "archive.tar").write_bytes(payload)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        mock_proc = AsyncMock()
        mock_proc.stdout = make_output_stream([b""])
        mock_proc.stderr = make_output_stream([b""])
        mock_proc.wait = AsyncMock(return_value=0)
        mock_proc.returncode = 0
        mock_proc.kill = AsyncMock()
        monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc))

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-artifact-cap",
            flow_id="flow-1",
            step_run_id="step-artifact-cap",
            step_id="build",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={"image": "alpine:3.20", "command": ["echo ready"]},
        )

        return await handler.execute(ctx), upload_mock

    @pytest.mark.asyncio
    async def test_over_cap_archive_is_reported_on_the_step(self, monkeypatch, tmp_path):
        """The dropped file is named on the run, not just in the worker log."""
        result, upload_mock = await self._execute_with_harvest(
            monkeypatch, tmp_path, cap=1024, payload=b"\x00" * 2048
        )

        # Best-effort harvesting: a dropped artifact never fails the step.
        assert result.success is True
        assert upload_mock.await_count == 0
        assert result.metrics["skipped_artifacts"] == 1
        assert "1 artifact(s) skipped" in result.summary

        report = next(a for a in result.evidence if a["name"] == "skipped_artifacts_build")
        assert report["kind"] == "step_result"
        assert "archive.tar" in report["content_text"]
        assert report["content_json"]["max_file_size_bytes"] == 1024
        assert report["content_json"]["new_artifacts_path"] == "/artifacts/new"
        assert report["content_json"]["skipped"] == [
            {"name": "archive.tar", "size": 2048, "reason": "too_large"}
        ]

    @pytest.mark.asyncio
    async def test_under_cap_archive_uploads_and_reports_nothing(self, monkeypatch, tmp_path):
        """The same file under a larger cap uploads, with no skip report."""
        result, upload_mock = await self._execute_with_harvest(
            monkeypatch, tmp_path, cap=52_428_800, payload=b"\x00" * 2048
        )

        assert result.success is True
        assert upload_mock.await_count == 1
        assert upload_mock.await_args.kwargs["name"] == "archive.tar"
        assert result.metrics["skipped_artifacts"] == 0
        assert "skipped" not in result.summary
        assert not any(a["name"].startswith("skipped_artifacts") for a in result.evidence)


class TestRunContainerDaemonSelection:
    """End-to-end: the container_docker_host setting reaches docker subprocesses.

    Guards the settings -> WorkerHandlerServices.container_runtime() ->
    handler -> subprocess env chain against the pinned step-plugins wheel, so a
    stale pin (a wheel without docker_host) fails here.
    """

    @staticmethod
    def _fake_settings(container_docker_host: str):
        return SimpleNamespace(
            docker_bin="docker",
            shared_workspaces_enabled=False,
            shared_workspace_root="/data/shared",
            shared_workspace_volume="",
            container_docker_host=container_docker_host,
            run_artifact_max_file_size_bytes=52_428_800,
        )

    async def _run_and_capture(self, monkeypatch, tmp_path, container_docker_host: str):
        """Execute the handler; return the docker calls with their envs.

        The handler result comes back too, or the exception it raised, so a
        caller can assert what happened as well as which daemon it happened on.
        """
        handler = _get_handler()

        monkeypatch.setattr(
            "packages.core.settings.get_settings",
            lambda: self._fake_settings(container_docker_host),
        )
        monkeypatch.setattr(
            "apps.worker.api_utils.fetch_run_attachments", AsyncMock(return_value=[])
        )
        monkeypatch.setattr("tempfile.mkdtemp", make_mkdtemp_mock(tmp_path / "staging"))

        run_envs: list[tuple[list, Any]] = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            run_envs.append((list(cmd), kwargs.get("env")))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        exec_calls: list[tuple[tuple[Any, ...], Any]] = []

        async def fake_exec(*argv, **kwargs):
            exec_calls.append((argv, kwargs.get("env")))
            proc = AsyncMock()
            proc.stdout = make_output_stream([b""])
            proc.stderr = make_output_stream([b""])
            proc.wait = AsyncMock(return_value=0)
            proc.returncode = 0
            proc.kill = AsyncMock()
            return proc

        monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

        ctx = make_handler_context(
            services=WorkerHandlerServices(),
            run_id="run-daemon01",
            flow_id="flow-1",
            step_run_id="step-daemon01",
            step_id="step-1",
            phase="IMPLEMENTATION",
            kind="ACTION",
            config={"image": "alpine:3.20", "command": ["echo hi"]},
        )

        try:
            outcome: Any = await handler.execute(ctx)
        except Exception as exc:
            outcome = exc
        return outcome, run_envs, exec_calls

    @staticmethod
    def _docker_start_envs(exec_calls: list[tuple[tuple[Any, ...], Any]]) -> list[Any]:
        """Envs of the actual `docker start -a` invocations (not just any exec)."""
        return [env for argv, env in exec_calls if tuple(argv[:3]) == ("docker", "start", "-a")]

    @pytest.mark.asyncio
    async def test_docker_host_setting_reaches_every_docker_call(self, monkeypatch, tmp_path):
        result, run_envs, exec_calls = await self._run_and_capture(
            monkeypatch, tmp_path, SANDBOX_DOCKER_HOST
        )

        assert result.success is True
        docker_runs = [(cmd, env) for cmd, env in run_envs if cmd and cmd[0] == "docker"]
        assert docker_runs
        for cmd, env in docker_runs:
            assert env is not None, f"no env passed to {cmd[:3]}"
            assert env["DOCKER_HOST"] == SANDBOX_DOCKER_HOST, cmd[:3]
        start_envs = self._docker_start_envs(exec_calls)
        assert start_envs, "docker start -a was never spawned"
        for env in start_envs:
            assert env is not None
            assert env["DOCKER_HOST"] == SANDBOX_DOCKER_HOST

    @pytest.mark.asyncio
    async def test_no_setting_runs_nothing_anywhere(self, monkeypatch, tmp_path):
        """An empty setting fails the step before a single docker call.

        The refusal happens on this side of the contract, in
        container_runtime(), so the error names the setting. The pinned
        plugin refuses an empty docker_host too, but it is never handed one.
        """
        outcome, run_envs, exec_calls = await self._run_and_capture(monkeypatch, tmp_path, "")

        assert isinstance(outcome, RuntimeError)
        assert "HEGEMONY_CONTAINER_DOCKER_HOST is empty" in str(outcome)
        assert not [cmd for cmd, _ in run_envs if cmd and cmd[0] == "docker"]
        assert exec_calls == []

    @pytest.mark.asyncio
    async def test_unattested_sandbox_runs_nothing_anywhere(self, monkeypatch, tmp_path):
        """A step dispatched before the sandbox is attested makes no docker call.

        After a degraded start the endpoint may already answer while the
        worker has not yet checked its marker; the step must fail rather than
        run on whatever answers there.
        """
        from apps.worker.egress_enforcement import SANDBOX_ATTESTATION

        monkeypatch.setattr(SANDBOX_ATTESTATION, "endpoint", "")

        outcome, run_envs, exec_calls = await self._run_and_capture(
            monkeypatch, tmp_path, SANDBOX_DOCKER_HOST
        )

        assert isinstance(outcome, RuntimeError)
        assert "not attested" in str(outcome)
        assert not [cmd for cmd, _ in run_envs if cmd and cmd[0] == "docker"]
        assert exec_calls == []
