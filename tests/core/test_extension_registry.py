# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Discovering extensions: the ones that fit load, the others are refused with a reason."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from packages.core.extensions import (
    EXTENSION_CONTRACT_VERSION,
    Extension,
    ExtensionJob,
    ExtensionJobResult,
    ExtensionMenuItem,
    ExtensionPage,
    ExtensionRegistry,
    PageAction,
    PageColumn,
    PageInput,
    PageLink,
    extension_audit_vocabulary,
    extension_job_name,
    get_extension,
    installed_extensions,
    refuse_extension,
    refused_extensions,
    registry as registry_module,
    reset_extensions_for_tests,
)


@dataclass
class _Dist:
    name: str
    version: str


@dataclass
class _EntryPoint:
    name: str
    register: Callable[[ExtensionRegistry], None]
    dist: _Dist | None = None

    def load(self) -> Callable[[ExtensionRegistry], None]:
        return self.register


def _registering(extension: Extension) -> Callable[[ExtensionRegistry], None]:
    def register(registry: ExtensionRegistry) -> None:
        registry.register_extension(extension)

    return register


def _ep(extension_id: str, register: Callable[[ExtensionRegistry], None] | None = None) -> Any:
    return _EntryPoint(
        extension_id,
        register
        or _registering(Extension(id=extension_id, name=extension_id.title(), description="")),
        _Dist(f"hegemony-{extension_id}", "1.2.3"),
    )


@pytest.fixture
def entry_points(monkeypatch) -> Iterator[list[Any]]:
    points: list[Any] = []
    monkeypatch.setattr(registry_module, "_entry_points", lambda: points)
    reset_extensions_for_tests()
    yield points
    reset_extensions_for_tests()


def test_nothing_installed_means_no_extensions(entry_points) -> None:
    assert installed_extensions() == []
    assert refused_extensions() == []
    assert get_extension("registry") is None


def test_an_extension_loads_with_its_package(entry_points) -> None:
    entry_points.extend([_ep("zeta"), _ep("registry")])
    installed = installed_extensions()
    assert [item.id for item in installed] == ["registry", "zeta"]
    registry = get_extension("registry")
    assert registry is not None
    assert (registry.distribution, registry.version) == ("hegemony-registry", "1.2.3")
    assert registry.extension.contract == EXTENSION_CONTRACT_VERSION


async def _async_noop(*args: Any) -> None:
    return None


def _raises(registry: ExtensionRegistry) -> None:
    raise RuntimeError("boom")


def _registers_nothing(registry: ExtensionRegistry) -> None:
    return None


def _registers_twice(registry: ExtensionRegistry) -> None:
    registry.register_extension(Extension(id="twice", name="Twice", description=""))
    registry.register_extension(Extension(id="twice", name="Twice", description=""))


@pytest.mark.parametrize(
    ("entry_point", "reason"),
    [
        (_ep("broken", _raises), "its register() failed: RuntimeError: boom"),
        (_ep("empty", _registers_nothing), "registered no extension"),
        (_ep("twice", _registers_twice), "registers one extension"),
        (
            _ep("named", _registering(Extension(id="other", name="Other", description=""))),
            "differs from its entry-point name",
        ),
        (
            _ep("old", _registering(Extension(id="old", name="Old", description="", contract=0))),
            "written for extension contract 0",
        ),
        (
            _ep("Bad_Id", _registering(Extension(id="Bad_Id", name="Bad", description=""))),
            "is not 2 to 40 lowercase letters",
        ),
        (
            # The whole id must match: a trailing newline is not ignored.
            _ep("demo\n", _registering(Extension(id="demo\n", name="Demo", description=""))),
            "is not 2 to 40 lowercase letters",
        ),
        (
            _ep("nameless", _registering(Extension(id="nameless", name=" ", description=""))),
            "has no name",
        ),
    ],
)
def test_a_misfit_is_refused_and_the_others_still_load(entry_points, entry_point, reason) -> None:
    entry_points.extend([_ep("good"), entry_point])
    assert [item.id for item in installed_extensions()] == ["good"]
    [refused] = refused_extensions()
    assert refused.id == entry_point.name
    assert reason in refused.reason
    assert refused.distribution == f"hegemony-{entry_point.name}"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"name": None}, "has no name"),
        ({"description": 3}, "description is not text"),
        ({"contract": "1"}, "written for extension contract '1'"),
        ({"contract": True}, "written for extension contract True"),
        ({"routers": "not callable"}, "routers is not callable"),
        ({"on_enable": "not callable"}, "on_enable hook is not callable"),
        ({"actions": ["demo:view"]}, "actions are not a mapping"),
        ({"actions": {"demo:view": {"policy": None}}}, "actions are not a mapping"),
        ({"routes": {"demo:view": "GET /demo"}}, "routes are not a mapping"),
        ({"routes": {"demo:view": [1]}}, "routes are not a mapping"),
        ({"audit_coverage": {"exempt": ["POST /demo"]}}, "audit decisions are not a mapping"),
        ({"org_prefixes": "/demo"}, "org_prefixes are not a list of paths"),
        ({"org_prefixes": ["demo"]}, "organization prefix 'demo' is not fixed path segments"),
        ({"org_prefixes": ["/Demo"]}, "organization prefix '/Demo' is not fixed path segments"),
        ({"org_prefixes": ["/demo/{id}"]}, "is not fixed path segments"),
        ({"org_prefixes": ["/demo/"]}, "is not fixed path segments"),
        # The whole prefix must match: a trailing newline is not ignored.
        ({"org_prefixes": ["/demo\n"]}, "is not fixed path segments"),
        (
            {"org_prefixes": ["/demo", "/demo/items"]},
            "organization prefixes /demo and /demo/items overlap",
        ),
        ({"settings": "HEGEMONY_DEMO_"}, "its settings is not a class"),
        ({"step_access": "not callable"}, "step_access hook is not callable"),
        ({"step_access": _async_noop}, "only one of step_access and revoke_step_access"),
        ({"revoke_step_access": _async_noop}, "only one of step_access and revoke_step_access"),
    ],
)
def test_a_declaration_with_the_wrong_types_is_refused(entry_points, fields, reason) -> None:
    # Deliberately ill-typed: dataclasses do not check their annotations.
    declaration: dict[str, Any] = {"id": "typed", "name": "Typed", "description": "", **fields}
    extension = Extension(**declaration)
    entry_points.extend([_ep("good"), _ep("typed", _registering(extension))])
    assert [item.id for item in installed_extensions()] == ["good"]
    [refused] = refused_extensions()
    assert refused.id == "typed"
    assert reason in refused.reason


def test_two_packages_claiming_one_id_are_both_refused(entry_points) -> None:
    entry_points.extend([_ep("registry"), _ep("registry"), _ep("good")])
    assert [item.id for item in installed_extensions()] == ["good"]
    [refused] = refused_extensions()
    assert refused.reason == "2 installed packages claim the id 'registry'"


def test_register_extension_takes_only_an_extension() -> None:
    with pytest.raises(TypeError, match="takes an Extension"):
        ExtensionRegistry("x").register_extension({"id": "x"})  # type: ignore[arg-type]


def test_listing_entry_points_failing_means_none(monkeypatch) -> None:
    def _fail() -> list[Any]:
        raise OSError("metadata unreadable")

    monkeypatch.setattr(registry_module, "_entry_points", _fail)
    reset_extensions_for_tests()
    try:
        assert installed_extensions() == []
    finally:
        reset_extensions_for_tests()


def test_the_platform_can_refuse_an_installed_extension(entry_points) -> None:
    entry_points.extend([_ep("registry"), _ep("good")])
    refuse_extension("registry", "its permissions do not fit: taken")
    refuse_extension("not-installed", "ignored")
    assert [item.id for item in installed_extensions()] == ["good"]
    assert get_extension("registry") is None
    [refused] = refused_extensions()
    assert (refused.id, refused.reason, refused.version) == (
        "registry",
        "its permissions do not fit: taken",
        "1.2.3",
    )


def test_discovery_runs_once(entry_points) -> None:
    calls: list[str] = []

    def register(registry: ExtensionRegistry) -> None:
        calls.append(registry._name)
        registry.register_extension(Extension(id="once", name="Once", description=""))

    entry_points.append(_ep("once", register))
    installed_extensions()
    get_extension("once")
    refused_extensions()
    assert calls == ["once"]


# ---------------------------------------------------------------------------
# Pages and menu
# ---------------------------------------------------------------------------

_PAGE_ROUTES = {
    "paged:view": ["GET /paged/items", "GET /paged/item"],
    "paged:manage": ["POST /paged/items", "DELETE /paged/items/{name}"],
}


def _pages(**overrides: Any) -> dict[str, Any]:
    """A valid table, detail and form, with a menu entry; overrides replace fields."""
    table = ExtensionPage(
        id="items",
        title="Items",
        kind="table",
        source="/paged/items",
        columns=(PageColumn("name", "Name"), PageColumn("size", "Size", "bytes")),
        row_link=PageLink("Open", "item", {"name": "name"}),
        row_actions=(
            PageAction(
                "Delete", "DELETE", "/paged/items/{name}", confirm="Delete?", destructive=True
            ),
        ),
        links=(PageLink("New item", "new-item"),),
    )
    detail = ExtensionPage(
        id="item",
        title="Item",
        kind="detail",
        source="/paged/item",
        source_query={"name": "name"},
        columns=(PageColumn("name", "Name"), PageColumn("created", "Created", "datetime")),
        actions=(
            PageAction(
                "Delete", "DELETE", "/paged/items/{name}", confirm="Delete?", next_page="items"
            ),
        ),
    )
    form = ExtensionPage(
        id="new-item",
        title="New item",
        kind="form",
        inputs=(
            PageInput("name", "Name", required=True),
            PageInput("kind", "Kind", "select", options=("a", "b")),
        ),
        submit=PageAction("Create", "POST", "/paged/items", next_page="items"),
    )
    fields: dict[str, Any] = {
        "routes": _PAGE_ROUTES,
        "pages": (table, detail, form),
        "menu": (ExtensionMenuItem("Items", "items", "artifacts", "box"),),
    }
    fields.update(overrides)
    return fields


def test_pages_and_a_menu_that_fit_are_accepted(entry_points) -> None:
    extension = Extension(id="paged", name="Paged", description="", **_pages())
    entry_points.append(_ep("paged", _registering(extension)))
    assert [item.id for item in installed_extensions()] == ["paged"]
    assert refused_extensions() == []


def _table(**fields: Any) -> ExtensionPage:
    base: dict[str, Any] = {
        "id": "items",
        "title": "Items",
        "kind": "table",
        "source": "/paged/items",
        "columns": (PageColumn("name", "Name"),),
    }
    base.update(fields)
    return ExtensionPage(**base)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"pages": (_table(id="Items"),), "menu": ()}, "page id 'Items' is not lowercase"),
        ({"pages": (_table(), _table()), "menu": ()}, "declares the page 'items' twice"),
        (
            {"pages": (_table(source="/paged/other"),), "menu": ()},
            "loads GET /paged/other, which is not one of its declared routes",
        ),
        (
            {"pages": (_table(source="/api-tokens"),), "menu": ()},
            "loads GET /api-tokens, which is not one of its declared routes",
        ),
        ({"pages": (_table(columns=()),), "menu": ()}, "has no columns"),
        (
            {"pages": (_table(columns=(PageColumn("x", "X", "html"),)),), "menu": ()},
            "unknown format 'html'",
        ),
        (
            {
                "pages": (_table(row_actions=(PageAction("Purge", "DELETE", "/paged/all"),)),),
                "menu": (),
            },
            "calls DELETE /paged/all, which is not one of its declared routes",
        ),
        (
            {
                "pages": (_table(row_actions=(PageAction("Read", "GET", "/paged/items"),)),),
                "menu": (),
            },
            "method is not POST, PUT, PATCH or DELETE",
        ),
        (
            {
                "pages": (
                    _table(row_actions=(PageAction("Purge", "delete", "/paged/items/{name}"),)),
                ),
                "menu": (),
            },
            "method is not POST, PUT, PATCH or DELETE",
        ),
        (
            {
                "pages": (
                    _table(
                        row_actions=(
                            PageAction("Purge", "DELETE", "/paged/items/{name}", next_page="gone"),
                        )
                    ),
                ),
                "menu": (),
            },
            "opens a page it does not declare: 'gone'",
        ),
        (
            {
                "pages": (
                    _table(row_actions=(PageAction("Purge", "DELETE", "/paged/items/{name}"),)),
                ),
                "menu": (),
            },
            "has a DELETE action 'Purge' that does not ask first",
        ),
        (
            {
                "pages": (
                    ExtensionPage(
                        id="new",
                        title="New",
                        kind="form",
                        inputs=(PageInput("kind", "Kind", "select", options=("a", "")),),
                        submit=PageAction("Create", "POST", "/paged/items"),
                    ),
                ),
                "menu": (),
            },
            "has an input 'kind' with an empty option",
        ),
        (
            {"pages": (_table(row_link=PageLink("Open", "missing")),), "menu": ()},
            "links to a page it does not declare: 'missing'",
        ),
        (
            {"pages": (ExtensionPage(id="new", title="New", kind="form"),), "menu": ()},
            "is a form without inputs or a submit action",
        ),
        (
            {
                "pages": (
                    ExtensionPage(
                        id="new",
                        title="New",
                        kind="form",
                        inputs=(PageInput("kind", "Kind", "select"),),
                        submit=PageAction("Create", "POST", "/paged/items"),
                    ),
                ),
                "menu": (),
            },
            "select input 'kind' without options",
        ),
        ({"pages": (_table(kind="chart"),), "menu": ()}, "unknown kind 'chart'"),
        ({"pages": ("items",), "menu": ()}, "pages are not a list of ExtensionPage"),
        (
            {"menu": (ExtensionMenuItem("Gone", "missing"),)},
            "menu opens a page it does not declare: 'missing'",
        ),
        (
            {"menu": (ExtensionMenuItem("Items", "items", group="settings"),)},
            "unknown group 'settings'",
        ),
        (
            {"menu": (ExtensionMenuItem("Items", "items", icon="rocket"),)},
            "unknown icon 'rocket'",
        ),
    ],
)
def test_pages_or_a_menu_that_do_not_fit_are_refused(entry_points, overrides, reason) -> None:
    extension = Extension(id="paged", name="Paged", description="", **_pages(**overrides))
    entry_points.extend([_ep("good"), _ep("paged", _registering(extension))])
    assert [item.id for item in installed_extensions()] == ["good"]
    [refused] = refused_extensions()
    assert reason in refused.reason


_FEATURE_ROUTES = {
    "paged:view": ["GET /paged/items", "GET /paged/item", "GET /paged/archive"],
    "paged:manage": ["POST /paged/items", "DELETE /paged/items/{name}", "POST /paged/upload"],
}

_DOWNLOAD = PageAction("Download", "GET", "/paged/archive", query={"name": "name"}, download=True)
_UPLOAD = PageAction(
    "Upload",
    "POST",
    "/paged/upload",
    query={"name": "name", "filename": "archive.name"},
    next_page="items",
)
_UPLOAD_FORM = ExtensionPage(
    id="upload",
    title="Upload",
    kind="form",
    inputs=(
        PageInput("name", "Name", required=True),
        PageInput("archive", "Archive", "file", required=True, accept=".tar"),
    ),
    submit=_UPLOAD,
)


def _with_features(*pages: ExtensionPage) -> dict[str, Any]:
    return {"routes": _FEATURE_ROUTES, "pages": pages, "menu": ()}


def test_conditions_downloads_uploads_and_refreshing_tables_are_accepted(entry_points) -> None:
    table = _table(
        columns=(
            PageColumn("name", "Name"),
            PageColumn("status", "Status", "badge"),
            PageColumn("percent", "Progress", "progress"),
        ),
        row_link=PageLink("Open", "item", {"name": "name"}, when=("name",)),
        row_actions=(
            PageAction(
                "Delete",
                "DELETE",
                "/paged/items/{name}",
                confirm="Delete?",
                when=("can_manage", "kind!=global", "!locked"),
            ),
            _DOWNLOAD,
        ),
        links=(PageLink("Upload", "upload", when=("can_manage",)),),
        # A table's header buttons act on its whole response.
        actions=(_DOWNLOAD,),
        refresh_seconds=2,
        # It reloads and has row actions: each row is named by its item.
        item_key="name",
    )
    detail = ExtensionPage(
        id="item",
        title="Item",
        kind="detail",
        source="/paged/item",
        source_query={"name": "name"},
        columns=(PageColumn("name", "Name"),),
        refresh_seconds=3600,
    )
    extension = Extension(
        id="paged", name="Paged", description="", **_with_features(table, detail, _UPLOAD_FORM)
    )
    entry_points.append(_ep("paged", _registering(extension)))
    assert refused_extensions() == []


def _upload_form(**fields: Any) -> ExtensionPage:
    base: dict[str, Any] = {
        "id": _UPLOAD_FORM.id,
        "title": _UPLOAD_FORM.title,
        "kind": "form",
        "inputs": _UPLOAD_FORM.inputs,
        "submit": _UPLOAD_FORM.submit,
    }
    base.update(fields)
    return ExtensionPage(**base)


@pytest.mark.parametrize(
    ("pages", "reason"),
    [
        (
            (_table(row_actions=(PageAction("Read", "GET", "/paged/item", download=False),)),),
            "whose method is not POST, PUT, PATCH or DELETE",
        ),
        (
            (_table(row_actions=(PageAction("Save", "POST", "/paged/items", download=True),)),),
            "has a download 'Save' whose method is not GET",
        ),
        (
            (_table(actions=(PageAction("Save", "GET", "/paged/other", download=True),)),),
            "calls GET /paged/other, which is not one of its declared routes",
        ),
        (
            (
                _table(
                    actions=(
                        PageAction(
                            "Save", "GET", "/paged/archive", download=True, next_page="items"
                        ),
                    )
                ),
            ),
            "has a download 'Save' that opens another page",
        ),
        (
            (_table(links=(PageLink("Upload", "items", when=("a b",)),)),),
            "a link 'Upload' with the condition 'a b'",
        ),
        (
            # The whole condition must parse: a trailing newline is not ignored.
            (_table(links=(PageLink("Upload", "items", when=("can_manage\n",)),)),),
            "a link 'Upload' with the condition 'can_manage\\n'",
        ),
        (
            (_table(row_actions=(dataclasses.replace(_DOWNLOAD, when="can_manage"),)),),
            "an action 'Download' whose when is not a list of conditions",
        ),
        ((_table(refresh_seconds=1),), "reloads every 1 seconds"),
        ((_table(refresh_seconds=3601),), "reloads every 3601 seconds"),
        ((_table(refresh_seconds=True),), "refresh_seconds that is not a whole number"),
        ((_table(), _upload_form(refresh_seconds=5)), "reloads every 5 seconds"),
        (
            # A reload could reorder the rows under their buttons.
            (_table(refresh_seconds=5, row_actions=(_DOWNLOAD,)),),
            "reloads and has row actions, so it needs an item_key",
        ),
        ((_table(), _upload_form(item_key="name")), "has an item_key but is not a table"),
        ((_table(item_key=3),), "has a source of the wrong type"),
        (
            (
                _table(),
                _upload_form(
                    inputs=(*_UPLOAD_FORM.inputs, PageInput("other", "Other", "file")),
                ),
            ),
            "is a form with more than one file input",
        ),
        (
            # "archive.name" already stands for the chosen file's name.
            (
                _table(),
                _upload_form(
                    inputs=(*_UPLOAD_FORM.inputs, PageInput("archive.name", "File name")),
                ),
            ),
            "has an input 'archive.name', the key that holds its file input's name",
        ),
        (
            (
                _table(),
                _upload_form(
                    submit=dataclasses.replace(
                        _UPLOAD,
                        method="DELETE",
                        path="/paged/items/{name}",
                        confirm="Delete it?",
                    )
                ),
            ),
            "sends a file but its submit is not a POST or PUT",
        ),
        (
            (
                _table(),
                _upload_form(
                    submit=dataclasses.replace(_UPLOAD, query={"filename": "archive.name"})
                ),
            ),
            "its input 'name' must be used by its submit's path or query",
        ),
        (
            (
                _table(),
                _upload_form(
                    # A scalar input has no ".suffix": this does not use "name".
                    submit=dataclasses.replace(
                        _UPLOAD, query={"name": "name.suffix", "filename": "archive.name"}
                    )
                ),
            ),
            "its input 'name' must be used by its submit's path or query",
        ),
        (
            (
                _table(),
                _upload_form(
                    inputs=(PageInput("archive", "Archive", "file", accept=3),)  # type: ignore[arg-type]
                ),
            ),
            "has an input 'archive' with fields of the wrong type",
        ),
    ],
)
def test_page_features_that_do_not_fit_are_refused(entry_points, pages, reason) -> None:
    extension = Extension(id="paged", name="Paged", description="", **_with_features(*pages))
    entry_points.extend([_ep("good"), _ep("paged", _registering(extension))])
    assert [item.id for item in installed_extensions()] == ["good"]
    [refused] = refused_extensions()
    assert reason in refused.reason, refused.reason


class _DemoSettings(BaseSettings):
    """A demo extension's own settings, from ``HEGEMONY_DEMO_*``."""

    model_config = SettingsConfigDict(env_prefix="HEGEMONY_DEMO_")

    api_key: str = Field(min_length=12)
    retries: int = 3


def _with_settings(settings: Any) -> Any:
    return _ep(
        "demo",
        _registering(Extension(id="demo", name="Demo", description="", settings=settings)),
    )


def test_an_extensions_own_settings_are_built_once_at_discovery(entry_points, monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_DEMO_API_KEY", "a-long-enough-key")
    monkeypatch.setenv("HEGEMONY_DEMO_RETRIES", "5")
    entry_points.append(_with_settings(_DemoSettings))
    installed = get_extension("demo")
    assert installed is not None
    assert isinstance(installed.settings, _DemoSettings)
    assert (installed.settings.api_key, installed.settings.retries) == ("a-long-enough-key", 5)


def test_settings_that_do_not_validate_refuse_without_the_values(entry_points, monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_DEMO_API_KEY", "s3cret")
    monkeypatch.setenv("HEGEMONY_DEMO_RETRIES", "many")
    entry_points.extend([_ep("good"), _with_settings(_DemoSettings)])
    assert [item.id for item in installed_extensions()] == ["good"]
    [refused] = refused_extensions()
    assert refused.reason.startswith("its settings do not validate: ")
    assert "api_key: String should have at least 12 characters" in refused.reason
    assert "retries: Input should be a valid integer" in refused.reason
    # The reason reaches platform admins: what was given stays out of it.
    assert "s3cret" not in refused.reason and "many" not in refused.reason


class _ValidatedSettings(BaseSettings):
    """Settings whose own validators quote the value, as careless ones do."""

    model_config = SettingsConfigDict(env_prefix="HEGEMONY_DEMO_")

    api_key: str
    endpoint: str

    @field_validator("api_key")
    @classmethod
    def _key(cls, value: str) -> str:
        raise ValueError(f"invalid key {value}")

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, value: str) -> str:
        assert value.startswith("https://"), f"{value} is not https"
        return value


def test_a_validators_own_message_stays_out_of_the_reason(entry_points, monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_DEMO_API_KEY", "s3cret")
    monkeypatch.setenv("HEGEMONY_DEMO_ENDPOINT", "http://user:hunter2@mirror")
    entry_points.append(_with_settings(_ValidatedSettings))
    [refused] = refused_extensions()
    assert "api_key: is not valid" in refused.reason
    assert "endpoint: is not valid" in refused.reason
    assert "s3cret" not in refused.reason and "hunter2" not in refused.reason


def test_a_settings_class_that_raises_otherwise_refuses_with_the_error_type(entry_points) -> None:
    class Broken:
        def __init__(self) -> None:
            raise RuntimeError("the secret is hunter2")

    entry_points.append(_with_settings(Broken))
    [refused] = refused_extensions()
    assert refused.reason == "its settings do not validate: RuntimeError"


def test_an_extension_without_settings_has_none(entry_points) -> None:
    entry_points.append(_ep("plain"))
    installed = get_extension("plain")
    assert installed is not None and installed.settings is None


# ── Audit vocabulary of an extension's own ───────────────────────────────────


def _with_vocabulary(extension_id: str = "demo-shop", **fields: Any) -> Any:
    base: dict[str, Any] = {
        "id": extension_id,
        "name": "Demo Shop",
        "description": "",
        "audit_resource_types": ("demo_shop_item",),
        "audit_namespaces": ("demo_shop",),
        "audit_coverage": {
            "audited": [
                {
                    "route": "POST /demo-shop/items",
                    "resource_type": "demo_shop_item",
                    "actions": ["create"],
                    "snapshot": "after",
                }
            ]
        },
    }
    base.update(fields)
    return _ep(extension_id, _registering(Extension(**base)))


def test_an_extension_declares_audit_vocabulary_of_its_own(entry_points) -> None:
    entry_points.append(_with_vocabulary())
    assert [item.id for item in installed_extensions()] == ["demo-shop"]
    assert extension_audit_vocabulary() == (
        frozenset({"demo_shop_item"}),
        frozenset({"demo_shop"}),
    )


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        (
            {"audit_resource_types": ("device",)},
            "its audit resource type 'device' is the platform's",
        ),
        (
            {"audit_resource_types": ("Demo",)},
            "its audit resource type 'Demo' is not 2 to 64 lowercase letters",
        ),
        (
            {"audit_resource_types": ("demo_shop_item", "demo_shop_item")},
            "its audit resource types name one twice",
        ),
        ({"audit_resource_types": "demo_shop_item"}, "its audit resource types are not a list"),
        # A namespace starts with the extension's name prefix.
        ({"audit_namespaces": ("shop",)}, "its audit namespace 'shop' is not 'demo_shop'"),
        ({"audit_namespaces": ("demo_shopper",)}, "its audit namespace 'demo_shopper' is not"),
        (
            {"audit_namespaces": ("entity",)},
            "its audit namespace 'entity' is not 'demo_shop'",
        ),
        # Its audit decisions name the platform's resource types or its own.
        (
            {"audit_resource_types": ()},
            "its audit decision for 'POST /demo-shop/items' names the resource type "
            "'demo_shop_item', which is neither the platform's nor its own",
        ),
    ],
)
def test_audit_vocabulary_that_does_not_fit_refuses(entry_points, fields, reason) -> None:
    entry_points.append(_with_vocabulary(**fields))
    [refused] = refused_extensions()
    assert reason in refused.reason
    assert extension_audit_vocabulary() == (frozenset(), frozenset())


def test_a_namespace_that_is_exactly_a_platform_one_is_refused(entry_points) -> None:
    # An extension whose prefix is a platform namespace cannot take it.
    entry_points.append(_with_vocabulary("org", audit_namespaces=("org",), audit_coverage={}))
    [refused] = refused_extensions()
    assert refused.reason == "its audit namespace 'org' is the platform's"


def test_audit_vocabulary_two_extensions_declare_goes_to_the_first(entry_points) -> None:
    entry_points.extend(
        [
            _with_vocabulary("demo-shop"),
            _with_vocabulary(
                "a-rival",
                audit_resource_types=("demo_shop_item",),
                audit_namespaces=(),
            ),
        ]
    )
    # In id order, a-rival comes first and keeps the name.
    assert [item.id for item in installed_extensions()] == ["a-rival"]
    [refused] = refused_extensions()
    assert refused.id == "demo-shop"
    assert refused.reason == (
        "its audit resource type 'demo_shop_item' is the a-rival extension's too"
    )


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


async def _job_run(*args: Any) -> ExtensionJobResult:
    return ExtensionJobResult()


def _job(**fields: Any) -> ExtensionJob:
    declaration: dict[str, Any] = {
        "name": "cleanup",
        "description": "Cleans up.",
        "run": _job_run,
        **fields,
    }
    return ExtensionJob(**declaration)


def test_an_extension_declares_jobs(entry_points) -> None:
    jobs = (_job(), _job(name="daily_report", interval_seconds=60))
    extension = Extension(id="demo-shop", name="Demo", description="", jobs=jobs)
    entry_points.append(_ep("demo-shop", _registering(extension)))
    installed = get_extension("demo-shop")
    assert installed is not None
    assert [job.name for job in installed.extension.jobs] == ["cleanup", "daily_report"]
    assert installed.extension.jobs[0].interval_seconds == 86400
    # Listed apart from the platform's own job names, which never hold a colon.
    assert extension_job_name("demo-shop", "cleanup") == "demo-shop:cleanup"


@pytest.mark.parametrize(
    ("jobs", "reason"),
    [
        ("cleanup", "its jobs are not a list of ExtensionJob"),
        ([{"name": "cleanup"}], "its jobs are not a list of ExtensionJob"),
        ([_job(name="Clean-up")], "its job name 'Clean-up' is not 2 to 48 lowercase letters"),
        ([_job(name="x")], "its job name 'x' is not 2 to 48"),
        ([_job(name="a" * 49)], "is not 2 to 48"),
        ([_job(), _job()], "it declares the job 'cleanup' twice"),
        ([_job(description=" ")], "its job 'cleanup' has no description"),
        ([_job(run="cleanup")], "its job 'cleanup' has a run that is not callable"),
        ([_job(interval_seconds=59)], "its job 'cleanup' runs every 59 seconds"),
        ([_job(interval_seconds=True)], "runs every True seconds"),
        ([_job(interval_seconds=3600.0)], "runs every 3600.0 seconds"),
    ],
)
def test_jobs_that_do_not_fit_are_refused(entry_points, jobs, reason) -> None:
    extension = Extension(id="demo-shop", name="Demo", description="", jobs=jobs)
    entry_points.extend([_ep("good"), _ep("demo-shop", _registering(extension))])
    assert [item.id for item in installed_extensions()] == ["good"]
    [refused] = refused_extensions()
    assert refused.id == "demo-shop"
    assert reason in refused.reason
