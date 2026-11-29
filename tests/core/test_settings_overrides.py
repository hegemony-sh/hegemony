# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Values stored in the UI are validated with the environment and applied in place."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from packages.core.settings import Settings, get_settings
from packages.core.settings_catalog import editable_setting_names
from packages.core.settings_overrides import (
    SettingsOverrideError,
    add_change_listener,
    applied_overrides,
    apply_overrides,
    build_settings,
    overrides_fingerprint,
    reset_applied_for_tests,
)


@pytest.fixture(autouse=True)
def _restore_settings() -> Iterator[None]:
    settings = get_settings()
    saved = {name: getattr(settings, name) for name in Settings.model_fields}
    reset_applied_for_tests()
    yield
    for name, value in saved.items():
        setattr(settings, name, value)
    reset_applied_for_tests()


def test_a_stored_value_wins_over_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_AUDIT_DENIAL_THROTTLE_SECONDS", "11")

    assert build_settings({}).audit_denial_throttle_seconds == 11
    assert build_settings({"audit_denial_throttle_seconds": 99}).audit_denial_throttle_seconds == 99


def test_apply_changes_the_settings_object_in_place() -> None:
    settings = get_settings()
    held = settings  # what a module holding the object sees

    changed = apply_overrides({"maintenance_run_event_retention_days": 3})

    assert "maintenance_run_event_retention_days" in changed
    assert held.maintenance_run_event_retention_days == 3
    assert applied_overrides() == {"maintenance_run_event_retention_days": 3}


def test_removing_a_stored_value_returns_to_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_MAINTENANCE_RUN_EVENT_RETENTION_DAYS", "45")
    apply_overrides({"maintenance_run_event_retention_days": 3})

    changed = apply_overrides({})

    assert "maintenance_run_event_retention_days" in changed
    assert get_settings().maintenance_run_event_retention_days == 45


def test_an_environment_only_setting_is_never_applied() -> None:
    with pytest.raises(SettingsOverrideError) as exc:
        apply_overrides({"database_url": "postgresql+asyncpg://x:y@evil/db"})

    assert "database_url" in exc.value.problems
    assert get_settings().database_url != "postgresql+asyncpg://x:y@evil/db"


def test_a_per_process_value_is_kept() -> None:
    settings = get_settings()
    settings.worker_id = "worker-a"

    apply_overrides({"maintenance_run_event_retention_days": 3})

    assert settings.worker_id == "worker-a"


def test_an_invalid_value_applies_nothing() -> None:
    before = get_settings().maintenance_run_event_retention_days

    with pytest.raises(SettingsOverrideError) as exc:
        apply_overrides(
            {"maintenance_run_event_retention_days": 3, "worker_heartbeat_interval_seconds": 0}
        )

    assert "worker_heartbeat_interval_seconds" in exc.value.problems
    assert get_settings().maintenance_run_event_retention_days == before
    assert applied_overrides() == {}


def test_a_value_is_coerced_like_an_environment_variable() -> None:
    assert build_settings({"pat_max_lifetime_days": "30"}).pat_max_lifetime_days == 30


def test_a_setting_read_through_an_alias_can_be_stored() -> None:
    assert build_settings({"run_token_end_grace_seconds": 77}).run_token_end_grace_seconds == 77


def test_listeners_hear_what_changed() -> None:
    heard: list[list[str]] = []
    add_change_listener(heard.append)

    apply_overrides({"maintenance_run_event_retention_days": 3})
    apply_overrides({"maintenance_run_event_retention_days": 3})

    assert heard == [["maintenance_run_event_retention_days"]]


def test_the_fingerprint_ignores_order() -> None:
    assert overrides_fingerprint({"a": 1, "b": 2}) == overrides_fingerprint({"b": 2, "a": 1})
    assert overrides_fingerprint({"a": 1}) != overrides_fingerprint({"a": 2})


def test_no_secret_is_editable() -> None:
    from packages.core.settings_catalog import setting_meta

    assert not any(setting_meta(name).secret for name in editable_setting_names())


def test_a_restart_only_setting_keeps_its_running_value_until_startup() -> None:
    settings = get_settings()
    running = settings.container_sweep_interval_seconds

    changed = apply_overrides({"container_sweep_interval_seconds": running + 7})

    assert "container_sweep_interval_seconds" not in changed
    assert settings.container_sweep_interval_seconds == running

    changed = apply_overrides({"container_sweep_interval_seconds": running + 7}, at_startup=True)

    assert "container_sweep_interval_seconds" in changed
    assert settings.container_sweep_interval_seconds == running + 7


def test_an_unknown_log_level_is_refused() -> None:
    with pytest.raises(SettingsOverrideError) as exc:
        build_settings({"log_level": "DEBIG"})

    assert "log_level" in exc.value.problems
    assert build_settings({"log_level": "debug"}).log_level == "DEBUG"
