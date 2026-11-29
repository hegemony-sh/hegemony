# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from pathlib import Path

import pytest
import yaml

from apps.api.services.sync.serialization.layouts import exploded


def test_exploded_roundtrip(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()

    flow_name = "my-flow"
    definition = {"nodes": [], "edges": []}
    attachments = {
        "script.sh": b"echo hi\n",
        "configs/nested.conf": b"name=value\n",
    }
    git_settings = {
        "repository": "infra-repo",
        "path": "flows/my-flow",
        "branch": "main",
        "sync_mode": "synced",
        "auto_commit": True,
    }
    notification_subscriptions = [
        {"destination": "email-team", "event": "run.completed"},
        {"destination": "slack-alerts", "event": "run.failed", "enabled": False},
    ]

    written = exploded.write_flow_exploded(
        root,
        flow_name=flow_name,
        flow_definition=definition,
        attachments=attachments,
        git_settings=git_settings,
        notification_subscriptions=notification_subscriptions,
    )
    assert any(p.endswith("flow.yaml") for p in written)
    assert any(p.endswith("hegemony.yaml") for p in written)

    # Read back
    bundle, atts = exploded.read_flow_exploded(root, flow_dir=flow_name)
    assert bundle.name == flow_name
    assert bundle.definition == definition

    # Git settings round-trip
    assert bundle.git_repository == "infra-repo"
    assert bundle.git_path == "flows/my-flow"
    assert bundle.git_branch == "main"
    assert bundle.sync_mode == "synced"
    assert bundle.auto_commit is True

    # Notification subscriptions round-trip
    assert bundle.notifications is not None
    assert len(bundle.notifications) == 2
    assert bundle.notifications[0].destination == "email-team"
    assert bundle.notifications[0].event == "run.completed"
    assert bundle.notifications[0].enabled is True
    assert bundle.notifications[1].destination == "slack-alerts"
    assert bundle.notifications[1].enabled is False

    # attachments preserved — filenames and content
    names = {a.filename for a in atts}
    assert "script.sh" in names
    assert "configs/nested.conf" in names
    att_by_name = {a.filename: a for a in atts}
    assert att_by_name["script.sh"].content == attachments["script.sh"].decode("utf-8")
    assert att_by_name["configs/nested.conf"].content == attachments["configs/nested.conf"].decode(
        "utf-8"
    )


def test_read_flow_exploded_missing_flow_yaml(tmp_path: Path):
    """read_flow_exploded raises FileNotFoundError when flow.yaml is absent."""
    root = tmp_path / "repo"
    root.mkdir()
    flow_dir = root / "flows" / "missing-flow"
    flow_dir.mkdir(parents=True)

    with pytest.raises(FileNotFoundError, match="flow.yaml not found"):
        exploded.read_flow_exploded(root, flow_dir="missing-flow")


@pytest.mark.parametrize(
    "git_path",
    ["", "   ", ".", "/flows/root", "../flows/bad", "flows/../bad", "flows\\bad", "bad\x00path"],
)
def test_read_flow_at_git_path_rejects_unsafe_paths(tmp_path: Path, git_path: str):
    root = tmp_path / "repo"
    root.mkdir()

    with pytest.raises(ValueError, match="Invalid git_path"):
        exploded.read_flow_at_git_path(root, git_path=git_path)


def test_exploded_roundtrip_no_git_or_notifications(tmp_path: Path):
    """Backward compat: export without git settings or notifications."""
    root = tmp_path / "repo"
    root.mkdir()

    flow_name = "simple-flow"
    definition = {"nodes": [], "edges": []}

    exploded.write_flow_exploded(
        root, flow_name=flow_name, flow_definition=definition, attachments={}
    )

    bundle, _ = exploded.read_flow_exploded(root, flow_dir=flow_name)
    assert bundle.name == flow_name
    assert bundle.git_repository is None
    assert bundle.notifications is None


def test_flow_yaml_has_name_and_metadata(tmp_path: Path):
    """Verify the written flow.yaml contains name, git, and notifications."""
    root = tmp_path / "repo"
    root.mkdir()

    exploded.write_flow_exploded(
        root,
        flow_name="check-yaml",
        flow_description="A test flow",
        flow_definition={"nodes": [], "edges": []},
        attachments={},
        git_settings={"repository": "my-repo", "branch": "develop"},
        notification_subscriptions=[{"destination": "slack", "event": "run.failed"}],
    )

    flow_yaml = root / "flows" / "check-yaml" / "flow.yaml"
    raw = yaml.safe_load(flow_yaml.read_text())

    assert raw["name"] == "check-yaml"
    assert raw["description"] == "A test flow"
    assert raw["git"]["repository"] == "my-repo"
    assert raw["git"]["branch"] == "develop"
    assert len(raw["notifications"]) == 1
    assert raw["notifications"][0]["destination"] == "slack"


def test_write_flow_exploded_rejects_preexisting_symlink_destination(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    flow_dir = root / "flows" / "symlink-flow"
    flow_dir.mkdir(parents=True)
    outside_target = tmp_path / "outside.yaml"
    outside_target.write_text("do-not-overwrite: true\n", encoding="utf-8")
    (flow_dir / "flow.yaml").symlink_to(outside_target)

    with pytest.raises(ValueError, match="symlink"):
        exploded.write_flow_exploded(
            root,
            flow_name="symlink-flow",
            flow_definition={"nodes": [], "edges": []},
            attachments={},
        )

    assert outside_target.read_text(encoding="utf-8") == "do-not-overwrite: true\n"


# ── Attachments folder and flow.yaml read from a checkout ────────────────────


def _outside_tree(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (outside / "nested" / "deep.txt").write_text("secret", encoding="utf-8")
    return outside


@pytest.mark.parametrize("attachments", [{}, {"a.txt": b"new"}])
def test_write_refuses_a_symlinked_attachments_folder(tmp_path: Path, attachments):
    root = tmp_path / "repo"
    flow_dir = root / "flows" / "f"
    flow_dir.mkdir(parents=True)
    outside = _outside_tree(tmp_path)
    (flow_dir / "attachments").symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        exploded.write_flow_exploded(
            root, flow_name="f", flow_definition={"nodes": []}, attachments=attachments
        )

    assert (outside / "secret.txt").exists()
    assert (outside / "nested" / "deep.txt").exists()
    assert not (flow_dir / "flow.yaml").exists()


def test_write_refuses_a_symlinked_flow_directory(tmp_path: Path):
    """Refused even when the link stays inside the checkout."""
    root = tmp_path / "repo"
    (root / "flows").mkdir(parents=True)
    other = root / "other"
    (other / "attachments").mkdir(parents=True)
    (other / "attachments" / "keep.txt").write_text("keep", encoding="utf-8")
    (root / "flows" / "f").symlink_to(other)

    with pytest.raises(ValueError, match="symlink"):
        exploded.write_flow_exploded(
            root, flow_name="f", flow_definition={"nodes": []}, attachments={}
        )

    assert (other / "attachments" / "keep.txt").exists()
    assert not (other / "flow.yaml").exists()


def test_write_refuses_an_attachments_file(tmp_path: Path):
    root = tmp_path / "repo"
    flow_dir = root / "flows" / "f"
    flow_dir.mkdir(parents=True)
    (flow_dir / "attachments").write_text("not a folder", encoding="utf-8")

    with pytest.raises(ValueError, match="non-directory"):
        exploded.write_flow_exploded(
            root, flow_name="f", flow_definition={"nodes": []}, attachments={}
        )


def test_write_removes_stale_attachments_and_inner_links_only(tmp_path: Path):
    root = tmp_path / "repo"
    attachments_dir = root / "flows" / "f" / "attachments"
    (attachments_dir / "sub").mkdir(parents=True)
    (attachments_dir / "old.txt").write_text("old", encoding="utf-8")
    (attachments_dir / "sub" / "old2.txt").write_text("old", encoding="utf-8")
    outside = _outside_tree(tmp_path)
    (attachments_dir / "dirlink").symlink_to(outside)
    (attachments_dir / "filelink").symlink_to(outside / "secret.txt")

    exploded.write_flow_exploded(
        root, flow_name="f", flow_definition={"nodes": []}, attachments={"new.txt": b"new"}
    )

    remaining = sorted(
        p.relative_to(attachments_dir).as_posix()
        for p in attachments_dir.rglob("*")
        if not p.is_dir()
    )
    assert remaining == ["new.txt"]
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"
    assert (outside / "nested" / "deep.txt").exists()


def _write_flow_yaml(root: Path) -> Path:
    flow_dir = root / "flows" / "f"
    flow_dir.mkdir(parents=True)
    (flow_dir / "flow.yaml").write_text("name: f\nnodes: []\n", encoding="utf-8")
    return flow_dir


@pytest.mark.parametrize("relative", [False, True])
def test_read_refuses_a_symlinked_attachments_folder(tmp_path: Path, relative: bool):
    root = tmp_path / "repo"
    flow_dir = _write_flow_yaml(root)
    outside = _outside_tree(tmp_path)
    target = Path("../../../outside") if relative else outside
    (flow_dir / "attachments").symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        exploded.read_flow_at_git_path(root, git_path="flows/f")


def test_read_refuses_a_symlinked_flow_path_component(tmp_path: Path):
    root = tmp_path / "repo"
    real = _write_flow_yaml(root / "elsewhere")
    (root / "linked").symlink_to(real.parent.parent)

    with pytest.raises(ValueError, match="symlink"):
        exploded.read_flow_at_git_path(root, git_path="linked/flows/f")


def test_read_skips_symlinks_inside_attachments(tmp_path: Path):
    root = tmp_path / "repo"
    flow_dir = _write_flow_yaml(root)
    attachments_dir = flow_dir / "attachments"
    attachments_dir.mkdir()
    (attachments_dir / "ok.txt").write_text("line\r\n", encoding="utf-8")
    outside = _outside_tree(tmp_path)
    (attachments_dir / "sub").symlink_to(outside)
    (attachments_dir / "file").symlink_to(outside / "secret.txt")

    _, attachments = exploded.read_flow_at_git_path(root, git_path="flows/f")

    assert [(a.filename, a.content) for a in attachments] == [("ok.txt", "line\n")]


def test_read_caps_attachment_size(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    flow_dir = _write_flow_yaml(root)
    (flow_dir / "attachments").mkdir()
    (flow_dir / "attachments" / "big.bin").write_bytes(b"x" * 11)
    monkeypatch.setattr(exploded, "MAX_ATTACHMENT_BYTES", 10)

    with pytest.raises(ValueError, match="larger than"):
        exploded.read_flow_at_git_path(root, git_path="flows/f")


def test_read_refuses_alias_expansion_in_flow_yaml(tmp_path: Path):
    root = tmp_path / "repo"
    flow_dir = root / "flows" / "f"
    flow_dir.mkdir(parents=True)
    lines = ["name: f", "a0: &a0 {k: v}"]
    lines += [f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}" for i in range(1, 31)]
    (flow_dir / "flow.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="aliases"):
        exploded.read_flow_at_git_path(root, git_path="flows/f")


def test_read_accepts_a_small_anchor(tmp_path: Path):
    root = tmp_path / "repo"
    flow_dir = root / "flows" / "f"
    flow_dir.mkdir(parents=True)
    (flow_dir / "flow.yaml").write_text(
        "name: f\nbase: &b {x: 1}\nother:\n  <<: *b\n  y: 2\n", encoding="utf-8"
    )

    bundle, _ = exploded.read_flow_at_git_path(root, git_path="flows/f")

    assert bundle.definition["other"] == {"x": 1, "y": 2}


def test_read_caps_flow_yaml_size(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    _write_flow_yaml(root)
    monkeypatch.setattr(exploded, "MAX_FLOW_YAML_BYTES", 8)

    with pytest.raises(ValueError, match="larger than"):
        exploded.read_flow_at_git_path(root, git_path="flows/f")


def test_flow_yaml_cap_counts_bytes_on_disk(tmp_path: Path, monkeypatch):
    """CRLF line ends count as two bytes against the cap, not one character."""
    root = tmp_path / "repo"
    flow_dir = root / "flows" / "f"
    flow_dir.mkdir(parents=True)
    body = b"name: f\r\n" + b"# c\r\n" * 10
    (flow_dir / "flow.yaml").write_bytes(body)
    monkeypatch.setattr(exploded, "MAX_FLOW_YAML_BYTES", len(body) - 5)

    with pytest.raises(ValueError, match="larger than"):
        exploded.read_flow_at_git_path(root, git_path="flows/f")

    monkeypatch.setattr(exploded, "MAX_FLOW_YAML_BYTES", len(body))
    bundle, _ = exploded.read_flow_at_git_path(root, git_path="flows/f")
    assert bundle.name == "f"
