# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Config-model coverage for registered step handlers.

Every handler declares a pydantic ``config_model`` that is the single source
for editor rendering (H2) and save/run-time validation. These tests pin the
contract: metadata completeness, defaults acceptance, and example configs
matching what the flow editor produces today (ported from handlerSchemas.ts).
"""

import pytest

import apps.worker.flow_activities  # noqa: F401 - eager-registers all in-tree handlers
from packages.core.frozen import deep_thaw
from packages.core.step_handlers import registry as step_handler_registry

# Editor-shaped example configs per handler (mirrors handlerSchemas.ts fields).
EXAMPLE_CONFIGS: dict[str, dict] = {
    "general.noop": {"delay_seconds": 0},
    "general.sleep": {"duration_seconds": 30, "message": "Waiting for BGP to converge"},
    "netcli.execute": {"commands": ["configure terminal", "shutdown"]},
    "netcli.file_download": {"file_ids": ["0c7f1ee3-d824-4dea-9c07-bd44e5fe188b"]},
    "netcli.collect_evidence": {"commands": ["show version", "show interfaces"]},
    "netcli.wait_for": {
        "command": "show install summary",
        "pattern": r"Install state:\s+COMMITTED",
        "poll_interval_seconds": 15,
        "max_wait_seconds": 900,
    },
    "probe.wait_reachable": {
        "max_wait_seconds": 300,
        "stable_seconds": 30,
        "poll_interval_seconds": 5,
    },
    "evidence.compare": {
        "precheck_step_id": "precheck",
        "postcheck_step_id": "postcheck",
    },
    "evidence.assert": {
        "artifact_step_id": "collect",
        "operator": "contains",
        "target_role": "primary",
        "command": "show version",
        "expected": "17.9",
        "message": "",
    },
    "probe.http": {
        "scheme": "https",
        "port": 8443,
        "path": "/health",
        "method": "GET",
        "expected_status": "200-299,301",
        "body_contains": "ok",
        "verify_tls": False,
        "attempt_timeout_seconds": 10,
        "attempts": 2,
    },
    "probe.dns": {
        "query_name": "device.example.com",
        "record_type": "A",
        "resolver": "192.0.2.53",
        "expected_values": ["192.0.2.10"],
        "attempt_timeout_seconds": 5,
    },
    "probe.tls": {
        "port": 443,
        "sni": "portal.example.com",
        "endpoints": ["192.0.2.10:8443:device.example.com"],
        "min_days_left": 30,
        "check_ocsp": False,
        "attempt_timeout_seconds": 10,
    },
    "probe.wait_unreachable": {
        "max_wait_seconds": 300,
        "stable_seconds": 10,
        "poll_interval_seconds": 5,
    },
    "probe.snmp": {
        "operation": "get",
        "oids": ["1.3.6.1.2.1.1.3.0"],
        "version": "v2c",
        "port": 161,
        "attempt_timeout_seconds": 5,
    },
    "shell.file_download": {
        "file_ids": ["0c7f1ee3-d824-4dea-9c07-bd44e5fe188b"],
        "dest_dir": "/var/tmp",
        "verify_checksum": True,
    },
    "shell.wait_for": {
        "command": "systemctl is-active nginx",
        "pattern": "^active$",
        "match_scope": "lines",
        "max_wait_seconds": 120,
    },
    "shell.execute": {
        "commands": ["uname -a", "df -h /var"],
        "shell": "bash",
        "env": {"APP_ENV": "prod"},
        "fail_fast": True,
        "command_timeout_seconds": 60,
    },
    "probe.connectivity": {
        "check_type": "tcp_connect",
        "port": 22,
        "attempt_timeout_seconds": 10,
        "attempts": 1,
    },
    "monitor.connectivity": {
        "check_type": "http_health",
        "port": 8080,
        "interval_ms": 5000,
        "schedule_mode": "count",
        "count": 10,
        "attempt_timeout_seconds": 10,
        "url_path": "/health",
    },
    "flow.notify": {
        "destination_id": "dest-1",
        "title": "[{{ run.flow_name }}]",
        "message": "Done",
    },
    "flow.approval_watch": {
        "approval_id": "appr-1",
        "provider": "jira",
        "poll_interval_seconds": 60,
        "provider_config": {"issue_key": "HAPPR-12"},
        "approval": {"kind": "approval", "options": []},
    },
    "flow.run": {
        "flow_id": "3fbb61f4-6a3e-4a8b-9a1e-000000000000",
        "version": 3,
        "wait_for_completion": True,
        "field_mappings": {"hostname": {"mode": "literal", "value": "leaf-1"}},
        "target_mappings": {"device": {"mode": "parent_role", "parent_role_id": "core"}},
    },
    "ansible.playbook": {
        "playbook": "ansible/site.yml",
        "check_mode": True,
        "diff": True,
        "secrets": {"db_password": "vault://orgs/default/secrets/db/password"},
        "group_by": ["role", "site"],
    },
    "tf.plan": {
        "engine": "opentofu",
        "source_dir": "terraform",
        "state": "ephemeral",
        "vars": {"service_name": "telemetry"},
    },
    "tf.apply": {"plan_step": "plan"},
    "container.build": {
        "image": "tools/netbox-sync",
        "tags": ["latest"],
        "context_dir": "images/netbox-sync",
        "dockerfile": "Dockerfile",
        "build_args": {"VERSION": "1.2"},
    },
    "http.request": {
        "url": "https://netbox.example.com/api/status/",
        "method": "GET",
        "expected_status": "200",
        "auth_type": "bearer",
        "auth_secret": "vault://orgs/default/secrets/netbox/token",
    },
    "secret.write": {
        "path": "tls/certs/web-current",
        "files": {"key_b64": "/shared/web/key.pem"},
        "encoding": "base64",
    },
    "inventory.sync": {"provider": "netbox:primary", "max_age_seconds": 300},
    "netbox.request": {
        "url": "https://netbox.example.com",
        "token": "vault://orgs/default/secrets/netbox/token",
        "endpoint": "dcim/devices",
        "object_id": "33",
    },
    "netbox.ipam.allocate": {
        "url": "https://netbox.example.com",
        "token": "vault://orgs/default/secrets/netbox/token",
        "pool_id": "12",
        "data": {"description": "web-01"},
    },
    "netbox.ipam.release": {
        "url": "https://netbox.example.com",
        "token": "vault://orgs/default/secrets/netbox/token",
        "object_id": "101",
    },
    "netbox.render_config": {
        "url": "https://netbox.example.com",
        "token": "vault://orgs/default/secrets/netbox/token",
    },
    "jira.issue.create": {
        "url": "https://example.atlassian.net",
        "username": "automation@example.com",
        "api_token": "vault://orgs/default/secrets/jira/token",
        "project_key": "OPS",
        "issue_type": "Task",
        "summary": "Approve the change to edge-01",
        "labels": ["hegemony"],
    },
    "jira.issue.comment": {
        "url": "https://example.atlassian.net",
        "username": "automation@example.com",
        "api_token": "vault://orgs/default/secrets/jira/token",
        "issue_key": "OPS-42",
        "comment": "Change applied.",
    },
    "jira.issue.get": {
        "url": "https://example.atlassian.net",
        "username": "automation@example.com",
        "api_token": "vault://orgs/default/secrets/jira/token",
        "issue_key": "OPS-42",
        "fields": ["status", "summary"],
    },
    "jira.issue.transition": {
        "url": "https://example.atlassian.net",
        "username": "automation@example.com",
        "api_token": "vault://orgs/default/secrets/jira/token",
        "issue_key": "OPS-42",
        "transition": "Done",
    },
    "jira.issue.wait": {
        "url": "https://example.atlassian.net",
        "username": "automation@example.com",
        "api_token": "vault://orgs/default/secrets/jira/token",
        "issue_key": "OPS-42",
        "until_statuses": ["Approved"],
        "fail_statuses": ["Rejected"],
        "poll_interval_seconds": 60,
        "max_wait_seconds": 3600,
    },
    "servicenow.change.create": {
        "url": "https://example.service-now.com",
        "username": "hegemony.integration",
        "password": "vault://orgs/default/secrets/servicenow/password",
        "short_description": "Upgrade edge-01",
        "type": "normal",
        "start_date": "2026-12-20 01:00:00",
        "end_date": "2026-12-20 03:00:00",
    },
    "servicenow.change.comment": {
        "url": "https://example.service-now.com",
        "username": "hegemony.integration",
        "password": "vault://orgs/default/secrets/servicenow/password",
        "change": "CHG0030001",
        "comment": "Change applied.",
    },
    "servicenow.change.get": {
        "url": "https://example.service-now.com",
        "username": "hegemony.integration",
        "password": "vault://orgs/default/secrets/servicenow/password",
        "change": "CHG0030001",
        "fields": ["risk"],
        "require_approval": ["approved"],
    },
    "servicenow.change.update": {
        "url": "https://example.service-now.com",
        "username": "hegemony.integration",
        "password": "vault://orgs/default/secrets/servicenow/password",
        "change": "CHG0030001",
        "state": "-1",
        "fields": {"close_notes": "Done"},
    },
    "servicenow.change.wait": {
        "url": "https://example.service-now.com",
        "username": "hegemony.integration",
        "password": "vault://orgs/default/secrets/servicenow/password",
        "change": "CHG0030001",
        "until_approvals": ["approved"],
        "fail_approvals": ["rejected"],
        "poll_interval_seconds": 60,
        "max_wait_seconds": 3600,
    },
    "glpi.change.create": {
        "url": "https://glpi.example.com",
        "password": "vault://orgs/default/secrets/glpi/user_token",
        "app_token": "vault://orgs/default/secrets/glpi/app_token",
        "name": "Upgrade edge-01",
        "content": "Firmware 17.12",
        "approvers": [7],
    },
    "glpi.change.comment": {
        "url": "https://glpi.example.com",
        "password": "vault://orgs/default/secrets/glpi/user_token",
        "app_token": "vault://orgs/default/secrets/glpi/app_token",
        "change": "42",
        "comment": "Change applied.",
    },
    "glpi.change.update": {
        "url": "https://glpi.example.com",
        "password": "vault://orgs/default/secrets/glpi/user_token",
        "app_token": "vault://orgs/default/secrets/glpi/app_token",
        "change": "42",
        "status": "Accepted",
    },
    "glpi.change.get": {
        "url": "https://glpi.example.com",
        "password": "vault://orgs/default/secrets/glpi/user_token",
        "app_token": "vault://orgs/default/secrets/glpi/app_token",
        "change": "42",
        "require_approval": ["accepted"],
    },
    "glpi.change.wait": {
        "url": "https://glpi.example.com",
        "password": "vault://orgs/default/secrets/glpi/user_token",
        "app_token": "vault://orgs/default/secrets/glpi/app_token",
        "change": "42",
        "until_approvals": ["accepted"],
        "fail_approvals": ["refused"],
        "poll_interval_seconds": 60,
        "max_wait_seconds": 3600,
    },
    "gnmi.get": {
        "paths": ["/interfaces/interface[name=ethernet-1/1]/state"],
    },
    "gnmi.set": {
        "replaces": ['/system/ntp/config = {"enabled": true}'],
        "updates": ['/system/config/hostname = "edge-01"'],
        "commit_mode": "later",
        "confirm_timeout_seconds": 300,
    },
    "gnmi.commit": {"change_step": "set_config"},
    "gnmi.cancel_commit": {"change_step": "set_config"},
    "netconf.get": {
        "source": "running",
        "filter_type": "subtree",
        "filter": '<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native"><hostname/></native>',
    },
    "netconf.edit_config": {
        "config": (
            '<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native">'
            "<hostname>r1</hostname></native>"
        ),
        "commit_mode": "later",
        "confirm_timeout_seconds": 300,
        "save_config": True,
    },
    "netconf.commit": {"change_step": "change", "save_config": True},
    "netconf.cancel_commit": {"change_step": "change"},
    "netconf.rpc": {"rpc": '<save-config xmlns="http://cisco.com/yang/cisco-ia"/>'},
    "napalm.get": {"getters": ["facts", "bgp_neighbors"], "max_parallel_devices": 5},
    "napalm.config": {
        "config": "interface Loopback100\n ip address 192.0.2.1 255.255.255.255",
        "mode": "merge",
        "dry_run": False,
        "revert_in_seconds": 300,
    },
    "napalm.rollback": {},
    "git.commit": {
        "repository_url": "https://git.example.com/network/configs.git",
        "branch": "main",
        "create_branch": True,
        "username": "x-access-token",
        "password": "vault://orgs/default/secrets/git/token",
        "source_step": "collect",
        "path_template": "configs/{device}.cfg",
        "commit_message": "Backup for run {{ run_id }}",
    },
    "container.run": {
        "image": "python:3.12-slim",
        "command": ["python scripts/test.py"],
        "working_dir": "/workspace",
        "timeout_seconds": 300,
        "env": {"MY_VAR": "value"},
        "mounted_artifacts": ["step-1"],
        "network_disabled": False,
    },
}

# Settings saved under an earlier name, which the handler still reads: one row
# per earlier name, as (handler id, stored config, current field, parsed value).
LEGACY_CONFIGS: list[tuple[str, dict, str, object]] = [
    ("general.sleep", {"seconds": 45}, "duration_seconds", 45),
    ("probe.wait_reachable", {"max_wait": 900}, "max_wait_seconds", 900),
    ("probe.wait_reachable", {"poll_interval": 7}, "poll_interval_seconds", 7),
    ("probe.wait_reachable", {"check_interval": 7}, "poll_interval_seconds", 7),
    ("probe.wait_reachable", {"connect_timeout": 3}, "connect_timeout_seconds", 3),
    ("probe.wait_unreachable", {"poll_interval": 7}, "poll_interval_seconds", 7),
    ("probe.wait_unreachable", {"check_interval": 7}, "poll_interval_seconds", 7),
    ("probe.wait_unreachable", {"connect_timeout": 3}, "connect_timeout_seconds", 3),
    ("probe.http", {"timeout_sec": 4}, "attempt_timeout_seconds", 4),
    ("probe.dns", {"timeout_sec": 4}, "attempt_timeout_seconds", 4),
    ("probe.connectivity", {"timeout_sec": 4}, "attempt_timeout_seconds", 4),
    ("shell.execute", {"command_timeout_sec": 90}, "command_timeout_seconds", 90),
    ("monitor.connectivity", {"duration_sec": 120}, "duration_seconds", 120),
    ("monitor.connectivity", {"timeout_sec": 4}, "attempt_timeout_seconds", 4),
]

ALL_HANDLER_IDS = sorted(EXAMPLE_CONFIGS)


def _all_registered():
    return step_handler_registry.list_handler_types()


def test_registry_has_all_expected_handlers():
    registered = {info.handler_id for info in _all_registered()}
    assert registered == set(ALL_HANDLER_IDS)


def test_every_handler_declares_a_config_model():
    for info in _all_registered():
        handler_class = info.handler_class
        assert getattr(handler_class, "config_model", None) is not None, (
            f"{info.handler_id} has no config_model"
        )


def test_every_visible_handler_has_editor_metadata():
    for info in _all_registered():
        if info.hidden:
            continue
        assert info.display_name and info.display_name != info.handler_id, info.handler_id
        assert info.description, info.handler_id
        assert info.category, info.handler_id


def test_hidden_handlers_are_the_internal_ones():
    hidden = {info.handler_id for info in _all_registered() if info.hidden}
    assert hidden == {"general.noop", "flow.approval_watch"}


@pytest.mark.parametrize(
    ("handler_id", "stored", "field", "value"),
    LEGACY_CONFIGS,
    ids=[f"{row[0]}:{next(iter(row[1]))}" for row in LEGACY_CONFIGS],
)
def test_config_model_reads_a_setting_saved_under_its_earlier_name(
    handler_id, stored, field, value
):
    info = step_handler_registry.get_handler_type(handler_id)
    assert info is not None
    model = getattr(info.handler_class, "config_model", None)
    assert model is not None
    parsed = model.model_validate(stored)
    assert getattr(parsed, field) == value


def test_every_earlier_setting_name_is_covered():
    """Each earlier name a handler's schema lists (x_legacy_keys) has a row above."""
    covered = {(row[0], next(iter(row[1]))) for row in LEGACY_CONFIGS}
    declared = set()
    for info in _all_registered():
        properties = deep_thaw(info.config_schema).get("properties", {})
        for prop in properties.values():
            for key in prop.get("x_legacy_keys", []):
                declared.add((info.handler_id, key))
    assert declared == covered


@pytest.mark.parametrize("handler_id", ALL_HANDLER_IDS)
def test_config_model_accepts_example_config(handler_id):
    info = step_handler_registry.get_handler_type(handler_id)
    assert info is not None
    model = getattr(info.handler_class, "config_model", None)
    assert model is not None
    model.model_validate(EXAMPLE_CONFIGS[handler_id])


@pytest.mark.parametrize("handler_id", ALL_HANDLER_IDS)
def test_config_model_accepts_declared_default_config(handler_id):
    """The editor seeds new steps with default_config; the model must accept it.

    Handlers with required fields (image, image_name, …) legitimately fail
    validation on an *empty* config, but the declared default_config combined
    with the example values must always validate.
    """
    info = step_handler_registry.get_handler_type(handler_id)
    assert info is not None
    model = getattr(info.handler_class, "config_model", None)
    assert model is not None
    merged = {**EXAMPLE_CONFIGS[handler_id], **deep_thaw(info.default_config)}
    model.model_validate(merged)


def test_config_schemas_are_json_serializable():
    import json

    for info in _all_registered():
        json.dumps(deep_thaw(info.config_schema))
        json.dumps(deep_thaw(info.default_config))
