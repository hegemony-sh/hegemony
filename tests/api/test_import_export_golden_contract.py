# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Golden contract tests for single-YAML Configuration Exchange.

These tests intentionally pin the current single-YAML contract shape:
- Route mounting under /config-exchange/*
- Export response headers + YAML payload structure
- Import dry-run summary/diff structure and failure behavior
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import yaml
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from apps.api.models import GitRepository, PlatformSyncProfile, Secret, SecretBackend
from apps.api.schemas_config_exchange import CURRENT_SCHEMA_VERSION, ImportRequest
from apps.api.services.flow_serializer import FLOW_DEFAULTS, serialize_flow_definition
from apps.api.services.sync.serialization.adapters.secret import run_secret_backend_syncs
from apps.api.services.sync.serialization.layouts.single_yaml import (
    export_single_yaml,
    import_single_yaml,
)


async def import_yaml(body: ImportRequest, _request: Request, db: AsyncSession):
    post_commit_actions = []
    result = await import_single_yaml(
        body,
        db,
        created_by=None,
        post_commit_actions=post_commit_actions,
    )
    if post_commit_actions:
        await db.commit()
        await run_secret_backend_syncs(db, post_commit_actions)
        await db.commit()
    return result


@pytest.mark.asyncio
async def test_single_yaml_top_level_parse_errors_are_global_warnings(
    db_session: AsyncSession,
) -> None:
    result = await import_single_yaml(
        ImportRequest(yaml_content="- not\n- a\n- mapping\n"),
        db_session,
    )

    assert result.success is False
    assert result.devices.errors == []
    assert result.warnings == ["Invalid YAML: root must be a mapping"]


async def export_yaml(_request: Request, db: AsyncSession) -> Response:
    yaml_content = await export_single_yaml(db)
    return Response(
        content=yaml_content,
        media_type="application/x-yaml",
        headers={"Content-Disposition": "attachment; filename=hegemony-export.yaml"},
    )


def _stub_request() -> Request:
    """Build a minimal ASGI Request usable for direct handler invocation in tests."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [],
        "query_string": b"",
    }
    return Request(scope)


def _golden_seed_yaml() -> str:
    """Build a compact but representative import bundle for export contract pinning."""
    data = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "sites": [
            {"name": "Global"},
            {"name": "EMEA", "parent": "Global"},
            {"name": "Prague", "parent": "Global/EMEA"},
        ],
        "devices": [
            {
                "name": "edge-prg-01",
                "mgmt_host": "192.0.2.10",
                "site": "Global/EMEA/Prague",
                "access_config": {
                    "ssh": {
                        "username_ref": "{{ secret('vault://orgs/default/secrets/refs/OPS_SSH_USER') }}",
                        "password_ref": "{{ secret('vault://orgs/default/secrets/ops/password') }}",
                    }
                },
                "platform": "ios-xe",
                "attributes": {"vendor": "Cisco"},
            }
        ],
        "git_repositories": [
            {
                "name": "net-automation",
                "url": "https://example.com/org/net-automation.git",
                "branch": "main",
                "auth_secret_ref": "{{ secret('vault://orgs/default/secrets/refs/HEGEMONY_GIT_TOKEN') }}",
                "sync_stale_seconds": 300,
            }
        ],
        "flows": [
            {
                "name": "baseline-check",
                "description": "Validate baseline",
                "definition": {"nodes": [], "edges": []},
                "git_repository": "net-automation",
                "git_path": "flows/baseline-check",
                "git_branch": "main",
                "sync_mode": "synced",
                "auto_commit": False,
            }
        ],
        "flow_attachments": [
            {
                "flow": "baseline-check",
                "filename": "templates/base.txt",
                "content": "hello-world\n",
                "git_repository": "net-automation",
                "git_file_path": "flows/baseline-check/templates/base.txt",
            }
        ],
        "variables": [
            {
                "name": "CHECK_TIMEOUT",
                "value": 30,
                "description": "seconds",
            }
        ],
        "notification_destinations": [
            {
                "name": "ops-email",
                "type": "email",
                "enabled": True,
                "config_json": {"to": ["ops@example.com"]},
            }
        ],
        "schedules": [
            {
                "name": "nightly-baseline",
                "flow": "baseline-check",
                "schedule_type": "recurring",
                "cron_expression": "0 2 * * *",
                "timezone": "UTC",
                "enabled": True,
            }
        ],
        "webhooks": [
            {
                "name": "ci-trigger",
                "flow": "baseline-check",
                "auth_mode": "hmac_sha256",
            }
        ],
        "flow_subscriptions": [
            {
                "flow": "baseline-check",
                "destination": "ops-email",
                "event": "run.completed",
            }
        ],
    }
    return yaml.safe_dump(data, sort_keys=False)


async def _noop_validate_git_url(_url: str) -> None:
    """Test helper to avoid any network/DNS behavior in git URL validation."""


class _FakeSecretsBackendClient:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, object]] = {}
        self.write_calls: list[tuple[str, dict[str, object]]] = []

    def read(self, path: str) -> dict[str, object] | None:
        return self.data.get(path)

    def write(self, path: str, values: dict[str, object]) -> None:
        self.write_calls.append((path, dict(values)))
        self.data[path] = dict(values)


def test_config_exchange_routes_are_mounted() -> None:
    """Pin CX-native route mounting under /config-exchange."""
    from apps.api.main import app

    route_methods_by_path: dict[str, set[str]] = {}
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if methods and path:
            route_methods_by_path[path] = set(methods)

    assert "/config-exchange/operations" in route_methods_by_path
    assert "/config-exchange/schema" in route_methods_by_path

    assert "POST" in route_methods_by_path["/config-exchange/operations"]
    assert "GET" in route_methods_by_path["/config-exchange/schema"]


def test_flow_definition_export_strips_internal_schema_version() -> None:
    """Per-flow exports omit internal schema metadata already represented at bundle root."""
    exported = serialize_flow_definition({"schema_version": 2, "nodes": [], "edges": []})

    assert exported == {"edges": [], "nodes": []}


class TestImportExportGoldenContract:
    """Pin exact single-YAML import/export response contracts."""

    async def test_export_contract_pinned(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Export contract is stable: headers + YAML shape + representative sections."""
        monkeypatch.setattr("apps.api.services.git_ops.validate_git_url", _noop_validate_git_url)

        seed_request = ImportRequest(yaml_content=_golden_seed_yaml())
        seed_result = await import_yaml(seed_request, _stub_request(), db_session)
        assert seed_result.success is True

        response = await export_yaml(_stub_request(), db=db_session)
        assert response.media_type == "application/x-yaml"
        assert response.headers["Content-Disposition"] == (
            "attachment; filename=hegemony-export.yaml"
        )

        payload = yaml.safe_load(bytes(response.body).decode())
        payload["exported_at"] = "<normalized-exported-at>"

        expected_payload = {
            # Intentionally pinned to the single-YAML export contract schema version.
            "schema_version": 3,
            "exported_at": "<normalized-exported-at>",
            # Every export carries the platform org directory. `organization`
            # (the active org's slug) is absent here because direct service
            # calls run unscoped.
            "organizations": [
                {
                    "slug": "default",
                    "name": "Default Organization",
                    "is_active": True,
                    "is_shared": False,
                    "members": [],
                    "idp_mappings": [],
                }
            ],
            "sites": [
                {"name": "Global"},
                {"name": "EMEA", "parent": "Global"},
                {"name": "Prague", "parent": "Global/EMEA"},
            ],
            "devices": [
                {
                    "name": "edge-prg-01",
                    "mgmt_ips": [],
                    "mgmt_host": "192.0.2.10",
                    "mgmt_port": 22,
                    "site": "Global/EMEA/Prague",
                    "access_config": {
                        "ssh": {
                            "username_ref": "{{ secret('vault://orgs/default/secrets/refs/OPS_SSH_USER') }}",
                            "password_ref": "{{ secret('vault://orgs/default/secrets/ops/password') }}",
                        }
                    },
                    "platform": "ios-xe",
                    "attributes": {"vendor": "Cisco"},
                }
            ],
            "flows": [
                {
                    "name": "baseline-check",
                    "description": "Validate baseline",
                    "definition": {"edges": [], "nodes": []},
                    "git_repository": "net-automation",
                    "git_path": "flows/baseline-check",
                    "git_branch": "main",
                    "sync_mode": "synced",
                    "auto_commit": False,
                }
            ],
            "notification_destinations": [
                {
                    "name": "ops-email",
                    "type": "email",
                    "enabled": True,
                    "config_json": {"to": ["ops@example.com"]},
                }
            ],
            "flow_subscriptions": [
                {
                    "flow": "baseline-check",
                    "destination": "ops-email",
                    "event": "run.completed",
                    "enabled": True,
                }
            ],
            "variables": [
                {
                    "name": "CHECK_TIMEOUT",
                    "value": 30,
                    "description": "seconds",
                }
            ],
            "schedules": [
                {
                    "name": "nightly-baseline",
                    "flow": "baseline-check",
                    "schedule_type": "recurring",
                    "cron_expression": "0 2 * * *",
                    "timezone": "UTC",
                    "enabled": False,
                }
            ],
            "webhooks": [
                {
                    "name": "ci-trigger",
                    "flow": "baseline-check",
                    "auth_mode": "hmac_sha256",
                    "replay_window_seconds": 300,
                    "rate_limit_per_minute": 60,
                    "enabled": True,
                }
            ],
            "flow_attachments": [
                {
                    "flow": "baseline-check",
                    "filename": "templates/base.txt",
                    "content": "hello-world\n",
                    "git_repository": "net-automation",
                    "git_file_path": "flows/baseline-check/templates/base.txt",
                }
            ],
            "git_repositories": [
                {
                    "name": "net-automation",
                    "url": "https://example.com/org/net-automation.git",
                    "branch": "main",
                    "auth_secret_ref": "{{ secret('vault://orgs/default/secrets/refs/HEGEMONY_GIT_TOKEN') }}",
                    "sync_stale_seconds": 300,
                    "allow_insecure_url": False,
                }
            ],
            "inventory_providers": [],
            "secret_backends": [],
            "secrets": [],
            "file_repositories": [],
            "registry_credentials": [],
            "permission_overrides": [],
            "permission_action_overrides": [],
            "permission_step_up_overrides": [],
            "platform_settings": [],
            "platform_sync_profiles": [],
            "flow_defaults": FLOW_DEFAULTS,
        }

        assert payload == expected_payload

    async def test_export_contract_includes_platform_sync_profiles(
        self,
        db_session: AsyncSession,
    ) -> None:
        """Single-YAML export carries Platform Sync profile config (repo by name,
        no runtime state)."""
        repo = GitRepository(
            id=uuid4(),
            name="platform-sync-repo",
            url="https://example.com/org/platform-sync.git",
            branch="main",
        )
        profile = PlatformSyncProfile(
            id=uuid4(),
            name="platform-backup",
            description="Portable platform backup config",
            git_repo_id=repo.id,
            branch="main",
            base_path="platform/state",
            enabled=True,
            schedule_enabled=False,
            schedule_interval_seconds=None,
            included_families=["variable"],
            excluded_families=[],
            last_export_sha="deadbeef",  # runtime state stays out of the export
        )
        db_session.add_all([repo, profile])
        await db_session.commit()

        response = await export_yaml(_stub_request(), db=db_session)
        payload = yaml.safe_load(bytes(response.body).decode())

        assert payload["platform_sync_profiles"] == [
            {
                "name": "platform-backup",
                "description": "Portable platform backup config",
                "git_repository": "platform-sync-repo",
                "branch": "main",
                "base_path": "platform/state",
                "enabled": True,
                "schedule_enabled": False,
                # schedule_interval_seconds is None here, so the export omits it
                # (the export drops null-valued fields, like ssh_key_secret_ref).
                "included_families": ["variable"],
                "excluded_families": [],
            }
        ]
        # Runtime state never appears.
        serialized = bytes(response.body).decode()
        assert "deadbeef" not in serialized
        assert "last_export_sha" not in serialized

    async def test_import_dry_run_contract_pinned(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Dry-run import contract is stable, including per-section summary/diff payload."""
        monkeypatch.setattr("apps.api.services.git_ops.validate_git_url", _noop_validate_git_url)

        request = ImportRequest(yaml_content=_golden_seed_yaml(), dry_run=True)
        result = await import_yaml(request, _stub_request(), db_session)

        expected = {
            "success": True,
            "dry_run": True,
            "organization": None,
            "organizations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "secrets": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "sites": {
                "created": 3,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {"name": "Global", "action": "create", "fields": [], "field_changes": []},
                    {
                        "name": "Global/EMEA",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    },
                    {
                        "name": "Global/EMEA/Prague",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    },
                ],
            },
            "devices": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "edge-prg-01",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    }
                ],
            },
            "flows": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "baseline-check",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    },
                ],
            },
            "notification_destinations": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "ops-email",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    }
                ],
            },
            "flow_subscriptions": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "baseline-check/ops-email/run.completed",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    }
                ],
            },
            "variables": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "CHECK_TIMEOUT",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    }
                ],
            },
            "schedules": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "nightly-baseline",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    }
                ],
            },
            "webhooks": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "ci-trigger",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    }
                ],
            },
            "flow_attachments": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "baseline-check/templates/base.txt",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    },
                ],
            },
            "git_repositories": {
                "created": 1,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [
                    {
                        "name": "net-automation",
                        "action": "create",
                        "fields": [],
                        "field_changes": [],
                    }
                ],
            },
            "inventory_providers": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "secret_backends": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "file_repositories": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "registry_credentials": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "permission_overrides": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "permission_action_overrides": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "permission_step_up_overrides": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "platform_settings": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "platform_sync_profiles": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "warnings": [
                "Webhook 'ci-trigger': no secret_ref, so its authentication is unconfigured "
                "and deliveries are rejected. Select a secret on the endpoint, or add "
                "'secret_ref: <secret name>' to the bundle. The path token is assigned on import."
            ],
        }

        assert result.model_dump(mode="json") == expected

    async def test_import_malformed_yaml_failure_contract_pinned(
        self,
        db_session: AsyncSession,
    ) -> None:
        """Malformed YAML is reported globally without raising."""
        malformed_yaml = "devices:\n  - name: edge-prg-01\n    mgmt_host: 192.0.2.10\n    bad: [\n"

        result = await import_yaml(
            ImportRequest(yaml_content=malformed_yaml), _stub_request(), db_session
        )

        assert result.success is False
        assert result.dry_run is False
        assert result.devices.errors == []
        assert len(result.warnings) >= 1
        assert any(
            "yaml" in warning.lower() or "parse" in warning.lower() for warning in result.warnings
        )

    async def test_import_failure_contract_pinned(self, db_session: AsyncSession) -> None:
        """Unsupported schema version fails cleanly via summary errors (no exception)."""
        yaml_content = yaml.safe_dump({"schema_version": 99}, sort_keys=False)
        result = await import_yaml(
            ImportRequest(yaml_content=yaml_content), _stub_request(), db_session
        )

        expected = {
            "success": False,
            "dry_run": False,
            "organization": None,
            "organizations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "secrets": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "devices": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "sites": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "flow_attachments": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "flows": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "notification_destinations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "flow_subscriptions": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "variables": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "schedules": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "webhooks": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "git_repositories": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "inventory_providers": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "secret_backends": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "file_repositories": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "registry_credentials": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "permission_overrides": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "permission_action_overrides": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "permission_step_up_overrides": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "platform_settings": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "platform_sync_profiles": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [],
                "warnings": [],
                "diffs": [],
            },
            "warnings": ["Validation error at schema_version: Input should be 2 or 3"],
        }

        assert result.model_dump(mode="json") == expected

    async def test_import_secrets_writes_backend_and_export_excludes_values(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Config Exchange imports secret values via default backend but never exports them."""
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_sync",
            scheme="vault",
            name="Vault Sync",
            type="vault_kv2",
            enabled=True,
            is_default=True,
            config={"address": "http://vault:8200", "kv_mount": "hegemony"},
        )
        db_session.add(backend)
        await db_session.commit()

        fake_client = _FakeSecretsBackendClient()
        from apps.api.services import secret_clients

        monkeypatch.setattr(
            secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client
        )

        secret_yaml = yaml.safe_dump(
            {
                "schema_version": 2,
                "secrets": [
                    {
                        "name": "demo-import-secret",
                        "description": "Imported via Config Exchange",
                        "folder": "orgs/default/secrets/demo/imported",
                        "values": {"username": "demo", "password": "synthetic-password"},
                    }
                ],
            },
            sort_keys=False,
        )

        result = await import_yaml(
            ImportRequest(yaml_content=secret_yaml), _stub_request(), db_session
        )

        assert result.success is True
        assert result.secrets.created == 1
        assert result.secrets.errors == []
        assert fake_client.write_calls == [
            (
                "orgs/default/secrets/demo/imported",
                {"username": "demo", "password": "synthetic-password"},
            )
        ]

        created = (
            await db_session.execute(select(Secret).where(Secret.name == "demo-import-secret"))
        ).scalar_one()
        assert created.backend_id == backend.id
        assert created.folder == "orgs/default/secrets/demo/imported"
        assert created.last_rotated_at is not None
        rotated_at = created.last_rotated_at

        fake_client.write_calls.clear()
        repeat_result = await import_yaml(
            ImportRequest(yaml_content=secret_yaml), _stub_request(), db_session
        )
        await db_session.refresh(created)

        assert repeat_result.success is True
        assert repeat_result.secrets.skipped == 1
        assert fake_client.write_calls == []
        assert created.last_rotated_at == rotated_at

        response = await export_yaml(_stub_request(), db=db_session)
        exported_text = bytes(response.body).decode()
        exported_payload = yaml.safe_load(exported_text)

        # The secret is exported with its location and key names, never values.
        assert exported_payload["secrets"] == [
            {
                "name": "demo-import-secret",
                "description": "Imported via Config Exchange",
                "backend_ref": "vault_sync",
                "folder": "orgs/default/secrets/demo/imported",
                "claimed": False,
                "keys": ["password", "username"],
            }
        ]
        assert "synthetic-password" not in exported_text
        assert "values" not in exported_payload["secrets"][0]

        # The export imports back as is: nothing changes, nothing is written.
        roundtrip_result = await import_yaml(
            ImportRequest(yaml_content=exported_text), _stub_request(), db_session
        )
        assert roundtrip_result.success is True
        assert roundtrip_result.secrets.skipped == 1
        assert roundtrip_result.secrets.errors == []
        assert fake_client.write_calls == []

    async def test_import_secret_requires_resolvable_backend(
        self,
        db_session: AsyncSession,
    ) -> None:
        """Secret values fail cleanly when the selected backend does not exist."""
        secret_yaml = yaml.safe_dump(
            {
                "schema_version": 2,
                "secrets": [
                    {
                        "name": "missing-backend-secret",
                        "backend_ref": "missing_backend",
                        "values": {"token": "synthetic-token"},
                    }
                ],
            },
            sort_keys=False,
        )

        result = await import_yaml(
            ImportRequest(yaml_content=secret_yaml), _stub_request(), db_session
        )

        assert result.success is False
        assert result.secrets.created == 0
        assert result.secrets.errors
        assert "missing_backend" in result.secrets.errors[0]
        assert "does not exist here" in result.secrets.errors[0]
        created = (
            await db_session.execute(select(Secret).where(Secret.name == "missing-backend-secret"))
        ).scalar_one_or_none()
        assert created is None

    async def test_preview_reports_unknown_backend_of_unchanged_secret(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A secret that only differs by an unknown backend_ref is an error in the
        preview too, not "skipped": the import would fail on it."""
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_sync",
            scheme="vault",
            name="Vault Sync",
            type="vault_kv2",
            enabled=True,
            is_default=True,
            config={"address": "http://vault:8200", "kv_mount": "hegemony"},
        )
        db_session.add(backend)
        await db_session.commit()

        fake_client = _FakeSecretsBackendClient()
        from apps.api.services import secret_clients

        monkeypatch.setattr(
            secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client
        )

        def bundle(backend_ref: str) -> str:
            return yaml.safe_dump(
                {
                    "secrets": [
                        {
                            "name": "moved-secret",
                            "backend_ref": backend_ref,
                            "folder": "orgs/default/secrets/moved",
                            "values": {"token": "synthetic-token"},
                        }
                    ],
                },
                sort_keys=False,
            )

        seeded = await import_yaml(
            ImportRequest(yaml_content=bundle("vault_sync")), _stub_request(), db_session
        )
        assert seeded.success is True

        preview = await import_yaml(
            ImportRequest(yaml_content=bundle("no_such_backend"), dry_run=True),
            _stub_request(),
            db_session,
        )

        assert preview.success is False
        assert preview.secrets.skipped == 0
        assert len(preview.secrets.errors) == 1
        assert "no_such_backend" in preview.secrets.errors[0]

    async def test_secret_backend_is_identity_not_a_move(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A bundle never moves a secret to another backend. The same name in
        another backend is an error, in the preview and the import; a new name
        there is created."""
        first = SecretBackend(
            id=uuid4(),
            tag="vault_a",
            scheme="vault",
            name="Vault A",
            type="vault_kv2",
            enabled=True,
            is_default=True,
            config={"address": "http://vault-a:8200", "kv_mount": "hegemony"},
        )
        second = SecretBackend(
            id=uuid4(),
            tag="vault_b",
            scheme="vault_b",
            name="Vault B",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={"address": "http://vault-b:8200", "kv_mount": "hegemony"},
        )
        db_session.add_all([first, second])
        await db_session.commit()

        fake_client = _FakeSecretsBackendClient()
        from apps.api.services import secret_clients

        monkeypatch.setattr(
            secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client
        )

        def bundle(name: str, backend_ref: str) -> str:
            return yaml.safe_dump(
                {
                    "secrets": [
                        {
                            "name": name,
                            "backend_ref": backend_ref,
                            "folder": f"orgs/default/secrets/{name}",
                            "keys": ["token"],
                        }
                    ],
                },
                sort_keys=False,
            )

        seeded = await import_yaml(
            ImportRequest(yaml_content=bundle("shared", "vault_a")), _stub_request(), db_session
        )
        assert seeded.success is True

        for dry_run in (True, False):
            moved = await import_yaml(
                ImportRequest(yaml_content=bundle("shared", "vault_b"), dry_run=dry_run),
                _stub_request(),
                db_session,
            )
            assert moved.success is False
            assert moved.secrets.skipped == 0
            assert moved.secrets.updated == 0
            assert len(moved.secrets.errors) == 1
            assert "already exists in backend 'vault_a'" in moved.secrets.errors[0]

        secret = (
            await db_session.execute(select(Secret).where(Secret.name == "shared"))
        ).scalar_one()
        await db_session.refresh(secret)
        assert secret.backend_id == first.id

        created = await import_yaml(
            ImportRequest(yaml_content=bundle("only-in-b", "vault_b")),
            _stub_request(),
            db_session,
        )
        assert created.success is True
        assert created.secrets.created == 1
        new_secret = (
            await db_session.execute(select(Secret).where(Secret.name == "only-in-b"))
        ).scalar_one()
        assert new_secret.backend_id == second.id

    async def test_review_findings_on_secret_export_and_preview(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Backend key names outside the API's pattern export; a metadata-only
        import keeps the rotation time; a preview accepts a backend the same
        bundle defines."""
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_sync",
            scheme="vault",
            name="Vault Sync",
            type="vault_kv2",
            enabled=True,
            is_default=True,
            config={"address": "http://vault:8200", "kv_mount": "hegemony"},
        )
        db_session.add(backend)
        await db_session.commit()

        fake_client = _FakeSecretsBackendClient()
        fake_client.data["orgs/default/secrets/claimed"] = {"api-key": "x", "client.secret": "y"}
        from apps.api.services import secret_clients

        monkeypatch.setattr(
            secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client
        )

        rotated_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        db_session.add(
            Secret(
                id=uuid4(),
                name="claimed",
                description="old",
                backend_id=backend.id,
                folder="orgs/default/secrets/claimed",
                claimed=True,
                last_rotated_at=rotated_at,
            )
        )
        await db_session.commit()

        # Key names the backend holds export as they are.
        response = await export_yaml(_stub_request(), db=db_session)
        exported = yaml.safe_load(bytes(response.body).decode())
        (claimed,) = exported["secrets"]
        assert claimed["keys"] == ["api-key", "client.secret"]

        # Editing the description of the export keeps the rotation time.
        claimed["description"] = "new"
        result = await import_yaml(
            ImportRequest(yaml_content=yaml.safe_dump({"secrets": [claimed]})),
            _stub_request(),
            db_session,
        )
        assert result.success is True, result
        assert result.secrets.updated == 1
        secret = (
            await db_session.execute(select(Secret).where(Secret.name == "claimed"))
        ).scalar_one()
        await db_session.refresh(secret)
        assert secret.description == "new"
        assert secret.last_rotated_at is not None
        assert secret.last_rotated_at.replace(tzinfo=UTC) == rotated_at

        # A backend the same bundle defines is fine in a preview.
        bundle = yaml.safe_dump(
            {
                "secret_backends": [
                    {
                        "tag": "vault_new",
                        "scheme": "vault_new",
                        "name": "Vault New",
                        "type": "vault_kv2",
                        "config": {"address": "http://vault-new:8200", "kv_mount": "hegemony"},
                    }
                ],
                "secrets": [
                    {
                        "name": "fresh",
                        "backend_ref": "vault_new",
                        "folder": "orgs/default/secrets/fresh",
                    }
                ],
            },
            sort_keys=False,
        )
        preview = await import_yaml(
            ImportRequest(yaml_content=bundle, dry_run=True), _stub_request(), db_session
        )
        assert preview.secrets.errors == []
        assert preview.secrets.created == 1

    async def test_long_secret_folder_exports_and_profile_errors_fail_import(
        self,
        db_session: AsyncSession,
    ) -> None:
        """A stored folder longer than 500 characters exports; a failing platform
        sync profile fails the import."""
        folder = "orgs/default/secrets/" + "a" * 600
        db_session.add(Secret(id=uuid4(), name="long", folder=folder))
        await db_session.commit()

        response = await export_yaml(_stub_request(), db=db_session)
        exported_text = bytes(response.body).decode()
        exported = yaml.safe_load(exported_text)
        assert [s["folder"] for s in exported["secrets"]] == [folder]

        # The export imports back as is, long folder included.
        roundtrip = await import_yaml(
            ImportRequest(yaml_content=exported_text), _stub_request(), db_session
        )
        assert roundtrip.secrets.errors == []
        assert roundtrip.secrets.skipped == 1
        stored = (
            await db_session.execute(select(Secret).where(Secret.name == "long"))
        ).scalar_one()
        assert stored.folder == folder

        result = await import_yaml(
            ImportRequest(
                yaml_content=yaml.safe_dump(
                    {
                        "platform_sync_profiles": [
                            {
                                "name": "orphan",
                                "git_repository": "no-such-repository",
                            }
                        ]
                    }
                )
            ),
            _stub_request(),
            db_session,
        )
        assert result.platform_sync_profiles.errors
        assert result.success is False

    async def test_preview_plans_only_valid_bundle_backends_with_import_defaults(
        self,
        db_session: AsyncSession,
    ) -> None:
        """A preview resolves a secret against a bundle backend the way the import
        would: scheme and name default to the tag, and a backend its checks reject
        does not count."""

        def bundle(backend: dict[str, object], secret: dict[str, object]) -> str:
            return yaml.safe_dump(
                {
                    "secret_backends": [
                        {
                            "type": "vault_kv2",
                            "config": {"address": "http://vault:8200", "kv_mount": "m"},
                            **backend,
                        }
                    ],
                    "secrets": [{"name": "s", "folder": "orgs/default/secrets/s", **secret}],
                },
                sort_keys=False,
            )

        # No scheme or name given: both default to the tag, as on import.
        for selector in ("backend_scheme", "backend_name"):
            preview = await import_yaml(
                ImportRequest(
                    yaml_content=bundle({"tag": "bare"}, {selector: "bare"}), dry_run=True
                ),
                _stub_request(),
                db_session,
            )
            assert preview.secret_backends.errors == []
            assert preview.secrets.errors == [], selector
            assert preview.secrets.created == 1

        # A backend the checks reject (a plaintext token) does not count.
        preview = await import_yaml(
            ImportRequest(
                yaml_content=bundle(
                    {
                        "tag": "leaky",
                        "config": {
                            "address": "http://vault:8200",
                            "kv_mount": "m",
                            "token": "plaintext-token",
                        },
                    },
                    {"backend_ref": "leaky"},
                ),
                dry_run=True,
            ),
            _stub_request(),
            db_session,
        )
        assert preview.secret_backends.errors
        assert preview.secrets.created == 0
        assert len(preview.secrets.errors) == 1
        assert "leaky" in preview.secrets.errors[0]

        # A reserved scheme, given or defaulted from the tag, is refused in the
        # preview as on import, and its secret with it.
        for backend, secret in (
            ({"tag": "reserved", "scheme": "env"}, {"backend_scheme": "env"}),
            ({"tag": "file"}, {"backend_ref": "file"}),
        ):
            preview = await import_yaml(
                ImportRequest(yaml_content=bundle(backend, secret), dry_run=True),
                _stub_request(),
                db_session,
            )
            assert preview.secret_backends.errors, backend
            assert "reserved" in preview.secret_backends.errors[0]
            assert preview.secrets.created == 0
            assert len(preview.secrets.errors) == 1
