# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the plugin documentation reader (the Pillar 8 consumer half).

Three layers: the strict bundle loader (mirroring the producer-side contract
in hegemony-step-plugins), the server-side sanitizer, and the lenient
handler-to-page assembly that must degrade to "no docs" - never raise - when
a wheel ships a bad bundle.
"""

from __future__ import annotations

import importlib
import shutil
import sys
from types import SimpleNamespace

import pytest

from packages.core import plugin_docs
from packages.core.plugin_docs import (
    MAX_BUNDLE_BYTES,
    MAX_PAGE_BYTES,
    PluginDocsError,
    _load_bundle,
    sanitize_markdown,
)


@pytest.fixture
def synthetic_package(tmp_path, monkeypatch):
    """An importable throwaway package whose docs/ the test controls."""
    pkg = tmp_path / "fake_docs_plugin"
    (pkg / "docs").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    yield pkg
    sys.modules.pop("fake_docs_plugin", None)


def test_valid_bundle_loads(synthetic_package):
    (synthetic_package / "docs" / "fake.one.md").write_text("# One\n", encoding="utf-8")
    assert _load_bundle("fake_docs_plugin") == {"fake.one": "# One\n"}


def test_missing_docs_dir_is_an_empty_bundle(synthetic_package):
    shutil.rmtree(synthetic_package / "docs")
    assert _load_bundle("fake_docs_plugin") == {}


@pytest.mark.parametrize(
    ("setup", "fragment"),
    [
        (lambda d: (d / "sub").mkdir(), "bundles are flat"),
        (lambda d: (d / "notes.txt").write_text("x", encoding="utf-8"), "not a Markdown page"),
        (lambda d: (d / "Bad_Id.md").write_text("x", encoding="utf-8"), "invalid doc id"),
        (lambda d: (d / "fake.big.md").write_bytes(b"x" * (MAX_PAGE_BYTES + 1)), "cap"),
        (
            lambda d: [
                (d / f"fake.part{i}.md").write_bytes(b"x" * MAX_PAGE_BYTES)
                for i in range(MAX_BUNDLE_BYTES // MAX_PAGE_BYTES + 1)
            ],
            "bundle exceeds",
        ),
        (lambda d: (d / "fake.bin.md").write_bytes(b"\xff\xfe"), "not valid UTF-8"),
        (lambda d: (d / "fake.nul.md").write_bytes(b"# x\x00"), "NUL byte"),
        (
            lambda d: (shutil.rmtree(d), d.write_text("x", encoding="utf-8")),
            "not a directory",
        ),
    ],
    ids=["subdir", "non-md", "bad-id", "page-cap", "bundle-cap", "bad-utf8", "nul", "docs-file"],
)
def test_contract_violations_raise(synthetic_package, setup, fragment):
    setup(synthetic_package / "docs")
    with pytest.raises(PluginDocsError, match=fragment):
        _load_bundle("fake_docs_plugin")


def test_sanitize_strips_comments_html_and_images():
    page = (
        "<!--\nSPDX-FileCopyrightText: 2026 Someone\n-->\n\n"
        "# Thing\n\n"
        'Before <a href="https://evil.example" onclick="x">link</a> after.\n\n'
        "![diagram of the thing](img/thing.png) and ![](bare.png)\n"
    )
    cleaned = sanitize_markdown(page)
    assert "SPDX" not in cleaned
    assert "<a" not in cleaned and "</a>" not in cleaned
    assert "img/thing.png" not in cleaned and "bare.png" not in cleaned
    assert "*diagram of the thing*" in cleaned
    assert "# Thing" in cleaned


def test_sanitize_keeps_code_verbatim_and_replaces_mermaid():
    page = (
        "# Thing\n\n"
        "Inline `<b>` stays; so do fences:\n\n"
        "```html\n<img src=x>\n```\n\n"
        "~~~text\n<!-- kept -->\n~~~\n\n"
        "```mermaid\ngraph TD; a-->b\n```\n"
    )
    cleaned = sanitize_markdown(page)
    assert "`<b>`" in cleaned
    assert "<img src=x>" in cleaned
    assert "<!-- kept -->" in cleaned
    assert "graph TD" not in cleaned
    assert "Diagram omitted" in cleaned


def _fake_info(handler_id: str, package: str) -> SimpleNamespace:
    handler_class = type("FakeHandler", (), {"__module__": package})
    return SimpleNamespace(handler_id=handler_id, handler_class=handler_class)


@pytest.fixture
def _fresh_cache():
    plugin_docs.clear_cache()
    yield
    plugin_docs.clear_cache()


def test_pages_assemble_per_registered_handler(synthetic_package, monkeypatch, _fresh_cache):
    (synthetic_package / "docs" / "fake.one.md").write_text(
        "<!-- SPDX -->\n# One\n\nDoes things.\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "packages.core.step_handlers.registry.list_handler_types",
        lambda: [
            _fake_info("fake.one", "fake_docs_plugin"),
            _fake_info("fake.two", "fake_docs_plugin"),
        ],
    )

    assert plugin_docs.handler_ids_with_docs() == frozenset({"fake.one"})
    page = plugin_docs.get_handler_doc("fake.one")
    assert page is not None
    assert page.source_package == "fake_docs_plugin"
    assert "SPDX" not in page.markdown and "# One" in page.markdown
    # A handler without a page, and an unknown id, both answer None.
    assert plugin_docs.get_handler_doc("fake.two") is None
    assert plugin_docs.get_handler_doc("no.such") is None


@pytest.fixture
def two_documented_packages(tmp_path, monkeypatch):
    """Two importable packages, each documenting its one registered handler."""
    for name, handler_id in (("fake_docs_a", "fake.a"), ("fake_docs_b", "fake.b")):
        (tmp_path / name / "docs").mkdir(parents=True)
        (tmp_path / name / "__init__.py").write_text("", encoding="utf-8")
        (tmp_path / name / "docs" / f"{handler_id}.md").write_text(
            f"# {handler_id}\n", encoding="utf-8"
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    monkeypatch.setattr(
        "packages.core.step_handlers.registry.list_handler_types",
        lambda: [_fake_info("fake.a", "fake_docs_a"), _fake_info("fake.b", "fake_docs_b")],
    )
    yield
    sys.modules.pop("fake_docs_a", None)
    sys.modules.pop("fake_docs_b", None)


@pytest.mark.usefixtures("two_documented_packages")
def test_distributions_are_scanned_once_per_build(monkeypatch, _fresh_cache):
    calls = 0

    def scan():
        nonlocal calls
        calls += 1
        return {"fake_docs_a": ["fake-docs-a"], "fake_docs_b": ["fake-docs-b"]}

    monkeypatch.setattr(plugin_docs, "packages_distributions", scan)
    monkeypatch.setattr(plugin_docs, "version", lambda distribution: "1.0.0")

    assert plugin_docs.handler_ids_with_docs() == frozenset({"fake.a", "fake.b"})
    assert calls == 1
    calls_after_build = calls
    page_a = plugin_docs.get_handler_doc("fake.a")
    page_b = plugin_docs.get_handler_doc("fake.b")
    assert page_a is not None and page_a.distribution == "fake-docs-a"
    assert page_b is not None and page_b.distribution == "fake-docs-b"
    # Page lookups read the cached build and do not scan again.
    assert calls == calls_after_build


@pytest.mark.usefixtures("two_documented_packages")
def test_failed_distribution_scan_keeps_every_page(monkeypatch, _fresh_cache):
    def scan():
        raise RuntimeError("broken metadata")

    monkeypatch.setattr(plugin_docs, "packages_distributions", scan)

    # Attribution is best-effort: both pages stay, just without a distribution.
    assert plugin_docs.handler_ids_with_docs() == frozenset({"fake.a", "fake.b"})
    for handler_id in ("fake.a", "fake.b"):
        page = plugin_docs.get_handler_doc(handler_id)
        assert page is not None
        assert page.distribution is None and page.version is None


def test_bad_bundle_degrades_to_no_docs(synthetic_package, monkeypatch, _fresh_cache):
    (synthetic_package / "docs" / "Bad_Id.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        "packages.core.step_handlers.registry.list_handler_types",
        lambda: [_fake_info("fake.one", "fake_docs_plugin")],
    )

    # Must not raise - a bad bundle can never break the catalog.
    assert plugin_docs.handler_ids_with_docs() == frozenset()


def test_real_instance_docs_are_a_subset_of_registered_handlers(_fresh_cache):
    """Against the actually installed plugin wheels, whatever their pin ships."""
    from packages.core.step_handlers.registry import list_handler_types

    registered = {info.handler_id for info in list_handler_types()}
    documented = plugin_docs.handler_ids_with_docs()
    assert documented <= registered
