# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the generic entry-point plugin loader."""

from unittest.mock import patch

from packages.core.plugin_loader import (
    LoadedPluginInfo,
    PluginLoadFailure,
    get_plugin_load_failure,
    get_type_owners,
    list_entry_point_plugins,
    load_entry_point_plugins,
)


class _FakeDist:
    def __init__(self, name: str, version: str) -> None:
        self.name = name
        self.version = version


class _FakeEntryPoint:
    def __init__(self, name, register_fn, dist=None) -> None:
        self.name = name
        self._register_fn = register_fn
        self.dist = dist

    def load(self):
        return self._register_fn


def test_load_invokes_each_register_with_registry():
    seen: list[object] = []
    registry = object()
    eps = [
        _FakeEntryPoint("alpha", lambda reg: seen.append(("alpha", reg))),
        _FakeEntryPoint("beta", lambda reg: seen.append(("beta", reg))),
    ]
    with patch("importlib.metadata.entry_points", return_value=eps):
        load_entry_point_plugins("hegemony.test_group", registry, kind="test")

    assert seen == [("alpha", registry), ("beta", registry)]


def test_load_skips_failing_plugin_and_continues():
    seen: list[str] = []

    def boom(_reg):
        raise RuntimeError("plugin is broken")

    eps = [
        _FakeEntryPoint("bad", boom),
        _FakeEntryPoint("good", lambda _reg: seen.append("good")),
    ]
    with patch("importlib.metadata.entry_points", return_value=eps):
        # Must not raise — a broken plugin is logged and skipped.
        load_entry_point_plugins("hegemony.test_group", object(), kind="test")

    assert seen == ["good"]


def test_load_records_failures_and_the_plugin_behind_each_type():
    group = "hegemony.test_owners"
    registry: dict[str, object] = {"built_in": object()}

    def register_two(reg):
        reg.update(one=object(), two=object())

    def register_then_fail(reg):
        reg["partial"] = object()
        raise RuntimeError("plugin is broken")

    eps = [
        _FakeEntryPoint("good", register_two, dist=_FakeDist("hegemony-good", "1.0.0")),
        _FakeEntryPoint("bad", register_then_fail, dist=_FakeDist("hegemony-bad", "2.0.0")),
    ]
    with patch("importlib.metadata.entry_points", return_value=eps):
        load_entry_point_plugins(group, registry, registered_types=registry)

    # What a plugin registered before failing stays live, so it is attributed too.
    assert get_type_owners(group) == {"one": "good", "two": "good", "partial": "bad"}
    assert get_plugin_load_failure(group, "good", "hegemony-good") is None
    assert get_plugin_load_failure(group, "bad", "hegemony-bad") == PluginLoadFailure(
        version="2.0.0", error="RuntimeError: plugin is broken"
    )


def test_type_belongs_to_the_plugin_that_replaced_it():
    group = "hegemony.test_replaced_types"
    registry: dict[str, object] = {}
    eps = [
        _FakeEntryPoint("first", lambda reg: reg.update(kept=object(), shared=object())),
        _FakeEntryPoint("second", lambda reg: reg.update(shared=object())),
    ]
    with patch("importlib.metadata.entry_points", return_value=eps):
        load_entry_point_plugins(group, registry, registered_types=registry)

    assert get_type_owners(group) == {"kept": "first", "shared": "second"}


def test_load_raises_if_discovery_fails():
    with patch("importlib.metadata.entry_points", side_effect=RuntimeError("boom")):
        try:
            load_entry_point_plugins("hegemony.test_group", object(), kind="test")
        except RuntimeError as exc:
            assert str(exc) == "boom"
        else:  # pragma: no cover - defensive
            raise AssertionError("expected discovery failure to propagate")


def test_list_entry_point_plugins_reports_distribution_metadata():
    eps = [
        _FakeEntryPoint("zeta", lambda _r: None, dist=_FakeDist("hegemony-z", "1.2.3")),
        _FakeEntryPoint("alpha", lambda _r: None, dist=_FakeDist("hegemony-a", "0.1.0")),
    ]
    with patch("importlib.metadata.entry_points", return_value=eps):
        plugins = list_entry_point_plugins("hegemony.test_group")

    # Sorted by entry-point name.
    assert plugins == [
        LoadedPluginInfo(name="alpha", distribution="hegemony-a", version="0.1.0"),
        LoadedPluginInfo(name="zeta", distribution="hegemony-z", version="1.2.3"),
    ]


def test_list_entry_point_plugins_raises_if_discovery_fails():
    with patch("importlib.metadata.entry_points", side_effect=RuntimeError("boom")):
        try:
            list_entry_point_plugins("hegemony.test_group")
        except RuntimeError as exc:
            assert str(exc) == "boom"
        else:  # pragma: no cover - defensive
            raise AssertionError("expected discovery failure to propagate")
