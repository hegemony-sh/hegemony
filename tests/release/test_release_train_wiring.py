# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The release train is wired through the files that run it.

Each of these is a place where the train could be unplugged by an unrelated
edit: the gate leaving ``bump-version.sh``, the manifest leaving the release
assets, the dispatch losing its event type, CI dropping the check, or the
Taskfile and CI drifting apart.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.release.manifest import IMAGES, OUTPUT_NAME

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _semantic_release_plugin(name: str) -> dict:
    releaserc = json.loads((REPO_ROOT / ".releaserc.json").read_text(encoding="utf-8"))
    for plugin in releaserc["plugins"]:
        if isinstance(plugin, list) and plugin[0] == name:
            return plugin[1]
        if plugin == name:
            return {}
    raise AssertionError(f"{name} is not configured in .releaserc.json")


def test_the_gate_runs_first_in_the_prepare_step() -> None:
    bump = (REPO_ROOT / "scripts" / "bump-version.sh").read_text(encoding="utf-8")
    gate = bump.index("scripts/release/build-release-manifest.py build")
    assert gate < bump.index("uv lock"), "the gate must run before any file is modified"
    assert gate < bump.index("scripts/generate-sbom.py")
    assert '--version "$VERSION"' in bump[gate : gate + 200]


def test_the_manifest_is_a_release_asset_and_never_committed() -> None:
    github = _semantic_release_plugin("@semantic-release/github")
    assert OUTPUT_NAME in github.get("assets", []), (
        f"{OUTPUT_NAME} must be uploaded by @semantic-release/github; the demo downloads it by name"
    )
    git = _semantic_release_plugin("@semantic-release/git")
    assert OUTPUT_NAME not in git.get("assets", []), (
        f"{OUTPUT_NAME} is a release asset, not a committed file"
    )
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert OUTPUT_NAME in gitignore


def test_release_workflow_feeds_the_gate_and_dispatches_the_demo() -> None:
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)

    notify = workflow["jobs"]["notify-demo"]
    assert notify["needs"] == "release"
    # Releases from main only; tests/release/test_maintenance_releases.py says why.
    assert notify["if"] == (
        "needs.release.outputs.new_release == 'true' && github.ref == 'refs/heads/main'"
    )
    assert notify["env"]["DEMO_DISPATCH_TOKEN"] == "${{ secrets.DEMO_DISPATCH_TOKEN }}"
    assert notify["permissions"] == {}
    dispatch = next(s for s in notify["steps"] if "dispatches" in s.get("run", ""))
    assert dispatch["if"] == "env.DEMO_DISPATCH_TOKEN != ''", "a missing secret must skip, not fail"
    assert '"platform-release"' in dispatch["run"]
    assert "client_payload: {version: $version}" in dispatch["run"]
    assert notify["env"]["DEMO_REPOSITORY"] == "hegemony-sh/hegemony-demo"
    # Secrets cannot be used in `if:` directly; every gate goes through env.
    assert "if: secrets." not in text and "if: ${{ secrets." not in text


def test_release_workflow_nudges_the_website() -> None:
    """A stable release from main asks the website to rebuild its docs from the new tag."""
    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    notify = workflow["jobs"]["notify-website"]
    assert notify["needs"] == "release"
    assert notify["if"] == (
        "needs.release.outputs.new_release == 'true' && github.ref == 'refs/heads/main'"
    )
    assert notify["permissions"] == {}
    # The token must never reach a non-ephemeral runner (CI_RUNNER).
    assert notify["runs-on"] == "ubuntu-latest"
    assert notify["env"]["WEBSITE_DISPATCH_TOKEN"] == "${{ secrets.WEBSITE_DISPATCH_TOKEN }}"
    assert notify["env"]["WEBSITE_REPOSITORY"] == "hegemony-sh/hegemony-sh.github.io"
    dispatch = next(s for s in notify["steps"] if "dispatches" in s.get("run", ""))
    assert dispatch["if"] == "env.WEBSITE_DISPATCH_TOKEN != ''", "a missing secret must skip"
    assert '"platform-release"' in dispatch["run"]
    skip = next(s for s in notify["steps"] if s is not dispatch)
    assert skip["if"] == "env.WEBSITE_DISPATCH_TOKEN == ''"


def test_the_release_commit_is_made_by_the_github_actions_bot() -> None:
    """The release commit carries the github-actions[bot] identity.

    The commit has no sign-off. It is pushed, not merged through a pull
    request; should a pull request ever carry it (one that merges one release
    branch into another), the DCO app skips it only if a GitHub bot account
    made it. The numeric noreply address is
    what ties the commit to that bot account; without these four values
    @semantic-release/git commits as semantic-release-bot, an ordinary account,
    and such a pull request fails DCO.
    """
    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    env = next(s for s in steps if s.get("name") == "Run semantic-release")["env"]
    name = "github-actions[bot]"
    email = "41898282+github-actions[bot]@users.noreply.github.com"
    assert env["GIT_AUTHOR_NAME"] == name
    assert env["GIT_AUTHOR_EMAIL"] == email
    assert env["GIT_COMMITTER_NAME"] == name
    assert env["GIT_COMMITTER_EMAIL"] == email


def test_the_publish_is_dispatched_only_after_a_github_token_tag_push() -> None:
    """docker-publish.yml starts once per release tag.

    A tag pushed with the release App token or RELEASE_TOKEN starts the
    publish through the workflow's own ``push: tags`` trigger; a dispatch on
    top of it ran a second publish of the same tag. Only the GITHUB_TOKEN
    fallback, whose pushes start no workflow, needs the dispatch.
    """
    publish = yaml.safe_load((WORKFLOWS / "docker-publish.yml").read_text(encoding="utf-8"))
    triggers = publish[True]  # PyYAML reads the bare key ``on`` as True
    assert triggers["push"]["tags"] == ["v*"]

    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    release = next(s for s in steps if s.get("name") == "Run semantic-release")
    trigger = next(s for s in steps if s.get("name") == "Trigger Docker Publish")
    pushed_with = trigger["env"]["PUSHED_WITH_RELEASE_CREDENTIAL"]
    assert "steps.app-token.outputs.token != ''" in pushed_with
    assert "secrets.RELEASE_TOKEN != ''" in pushed_with
    # The credential test must cover every credential semantic-release can push with.
    assert release["env"]["GITHUB_TOKEN"] == (
        "${{ steps.app-token.outputs.token || secrets.RELEASE_TOKEN || secrets.GITHUB_TOKEN }}"
    )
    script = trigger["run"]
    skip = script.index('if [ "$PUSHED_WITH_RELEASE_CREDENTIAL" = "true" ]')
    assert "exit 0" in script[skip : script.index("gh workflow run")]


def test_ci_runs_the_same_check_as_the_taskfile_task() -> None:
    taskfile = yaml.safe_load((REPO_ROOT / "Taskfile.yml").read_text(encoding="utf-8"))
    task = taskfile["tasks"]["release:manifest:check"]
    commands = [c for c in task["cmds"] if isinstance(c, str)]
    assert commands == [
        "python3 scripts/release/build-release-manifest.py --check",
        "python3 scripts/release/sync-plugin-floors.py --check",
    ]
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    steps = ci["jobs"]["python-checks"]["steps"]
    step = next(s for s in steps if "release train" in s.get("name", ""))
    assert "if" not in step, "the release-train check is cheap and must run on every PR"
    assert step["run"].split() == " ".join(commands).split()
    # The siblings the check reads are checked out earlier in the same job.
    names = [s.get("name", s.get("uses", "")) for s in steps]
    assert names.index("Checkout pinned sibling repos") < names.index(step["name"])

    sync = taskfile["tasks"]["release:floors:sync"]
    assert sync["cmds"] == ["python3 scripts/release/sync-plugin-floors.py --lock"]
    assert (
        "python3 scripts/release/build-release-manifest.py build"
        in taskfile["tasks"]["release:manifest:build"]["cmds"]
    )


def test_the_manifest_images_are_the_published_ones() -> None:
    """The five images in the manifest are the five docker-publish builds."""
    publish = yaml.safe_load((WORKFLOWS / "docker-publish.yml").read_text(encoding="utf-8"))
    matrices: list[list[str]] = [
        [str(entry["image"]) for entry in job["strategy"]["matrix"]["include"]]
        for job in publish["jobs"].values()
        if "strategy" in job and "include" in job["strategy"].get("matrix", {})
    ]
    published: list[str] = []
    for matrix in matrices:
        if len(matrix) > len(published):
            published = matrix
    assert set(published) == set(IMAGES)
    docs = (REPO_ROOT / "docs" / "development" / "release-process.md").read_text(encoding="utf-8")
    for image in IMAGES:
        assert f"ghcr.io/hegemony-sh/hegemony/{image}" in docs


def test_renovate_proposes_pins_from_the_plugin_tags() -> None:
    renovate = json.loads((REPO_ROOT / ".github" / "renovate.json").read_text(encoding="utf-8"))
    assert "custom.regex" in renovate["enabledManagers"]
    [manager] = [m for m in renovate["customManagers"] if m["customType"] == "regex"]
    assert manager["datasourceTemplate"] == "github-tags"
    assert manager["versioningTemplate"] == "semver-coerced"
    assert manager["packageNameTemplate"] == "hegemony-sh/{{depName}}"
    assert any(re.search(r"plugin-pins", p) for p in manager["managerFilePatterns"])
    # JS regex syntax; check the named groups Renovate needs are all there.
    [pattern] = manager["matchStrings"]
    for group in ("depName", "currentValue", "currentDigest"):
        assert f"(?<{group}>" in pattern
    group_rule = next(r for r in renovate["packageRules"] if r.get("groupName") == "plugin pins")
    assert group_rule["matchDatasources"] == ["github-tags"]
    # Only exact release tags may be proposed: github-tags never lists branches,
    # and this filter keeps prereleases and stray tags out as well.
    allowed = group_rule["allowedVersions"]
    assert allowed.startswith("/") and allowed.endswith("/")
    tag_filter = re.compile(allowed[1:-1])
    assert tag_filter.search("v0.4.0")
    for candidate in ("0.4.0", "v0.4.0-rc.1", "v0.4", "main", "dependabot/uv/anyio-4.14.2"):
        assert not tag_filter.search(candidate), candidate


def test_the_docs_describe_the_train() -> None:
    docs = (REPO_ROOT / "docs" / "development" / "release-process.md").read_text(encoding="utf-8")
    for needle in (
        OUTPUT_NAME,
        '"ref"',
        '"commit"',
        "platform-release",
        "DEMO_DISPATCH_TOKEN",
        "WEBSITE_DISPATCH_TOKEN",
        "task release:manifest:check",
        "task release:floors:sync",
        "github-tags",
    ):
        assert needle in docs, f"docs/development/release-process.md does not mention {needle}"


def test_release_notes_come_from_the_repository_preset() -> None:
    """The generator loads scripts/release/changelog-preset.mjs, relative to the cwd."""
    notes = _semantic_release_plugin("@semantic-release/release-notes-generator")
    config = notes.get("config", "")
    assert config.startswith("./scripts/release/"), config
    preset = REPO_ROOT / config
    assert preset.is_file(), f"{config} is named in .releaserc.json but missing"
    text = preset.read_text(encoding="utf-8")
    # Two of the corrections the preset exists for: `#` alone as an issue prefix
    # (the generator's own GitHub default adds `gh-`, which linked `gh-aw` as
    # issue `aw`), and trailers cut from breaking-change notes.
    assert 'issuePrefixes: ["#"]' in text
    assert "return out ? cleanCommit(out) : out" in text, "the writer must apply cleanCommit"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the preset")
def test_the_preset_cleans_a_commit_the_way_the_writer_will() -> None:
    """cleanCommit, the step the writer transform applies after the angular one.

    Driven directly, with a commit shaped as the angular transform leaves it:
    the release tooling is not installed here, and the wrapper around it is
    one line the wiring test above pins. A wide gap after a trailer's colon is
    still a trailer; a one-word ``Note:`` line is prose. A subject used as the
    note stays, even when it looks like a trailer.
    """
    preset = (REPO_ROOT / "scripts" / "release" / "changelog-preset.mjs").as_uri()
    script = f"""
import {{ cleanCommit }} from {json.dumps(preset)};
const note = [
  "the note ends here.",
  "Note: one-word tokens are prose and stay.",
  "",
  "Co-Authored-By:   Someone <someone@example.com>",
  "Claude-Session: https://example.com/session",
  "Docs-Not-Needed: covered elsewhere",
].join("\\n");
const subject = "X-Frame-Options: require SAMEORIGIN";
const commit = cleanCommit({{
  notes: [
    {{ title: "BREAKING CHANGES", text: note }},
    {{ title: "BREAKING CHANGES", text: subject }},
  ],
  references: [
    {{ prefix: "#", issue: "123" }},
    {{ prefix: "#", issue: "aw" }},
    {{ prefix: "gh-", issue: "45" }},
  ],
}});
process.stdout.write(JSON.stringify(commit));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert json.loads(result.stdout) == {
        "notes": [
            {
                "title": "BREAKING CHANGES",
                "text": "the note ends here.\nNote: one-word tokens are prose and stay.",
            },
            {
                "title": "BREAKING CHANGES",
                "text": "X-Frame-Options: require SAMEORIGIN",
            },
        ],
        "references": [{"prefix": "#", "issue": "123"}, {"prefix": "gh-", "issue": "45"}],
    }


def test_the_version_and_the_notes_read_commits_with_the_same_preset() -> None:
    """A preset only one of them loads lets a breaking change ship unannounced."""
    analyzer = _semantic_release_plugin("@semantic-release/commit-analyzer")
    notes = _semantic_release_plugin("@semantic-release/release-notes-generator")
    assert analyzer["config"] == notes["config"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the preset")
@pytest.mark.parametrize(
    ("header", "parsed", "breaking"),
    [
        ("feat(api)!: drop a route", ["feat", "api", "drop a route"], True),
        ("fix!: drop a route", ["fix", None, "drop a route"], True),
        ("feat(api): add a route", ["feat", "api", "add a route"], False),
        (
            "fix(parser): handle feat(api)!: headers",
            ["fix", "parser", "handle feat(api)!: headers"],
            False,
        ),
        ("fix(ui): stop! wait: retry", ["fix", "ui", "stop! wait: retry"], False),
    ],
)
def test_the_preset_reads_the_breaking_change_marker(
    header: str, parsed: list[str | None], breaking: bool
) -> None:
    """``!`` marks a breaking change; the angular pattern read no type from it."""
    preset = (REPO_ROOT / "scripts" / "release" / "changelog-preset.mjs").as_uri()
    script = f"""
import {{ BREAKING_HEADER, HEADER }} from {json.dumps(preset)};
const header = {json.dumps(header)};
process.stdout.write(JSON.stringify({{
  parsed: [...(header.match(HEADER) ?? [])].slice(1).map((part) => part ?? null),
  breaking: BREAKING_HEADER.test(header),
}}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert json.loads(result.stdout) == {"parsed": parsed, "breaking": breaking}


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the preset")
@pytest.mark.parametrize(
    ("line", "note"),
    [
        ("BREAKING CHANGE: the old field is gone", "the old field is gone"),
        ("BREAKING-CHANGE: the old field is gone", "the old field is gone"),
        ("BREAKING CHANGE:", ""),
        ("breaking change and would have made a major version.", None),
        ("breaking change: in lower case, this is prose", None),
        ("BREAKING CHANGE could ship unnoticed", None),
    ],
)
def test_only_a_real_footer_marks_a_breaking_change(line: str, note: str | None) -> None:
    """Prose that wrapped before "breaking change" once released 2.0.0-rc.1."""
    preset = (REPO_ROOT / "scripts" / "release" / "changelog-preset.mjs").as_uri()
    script = f"""
import {{ notesPattern }} from {json.dumps(preset)};
const match = {json.dumps(line)}.match(notesPattern("BREAKING CHANGE|BREAKING-CHANGE"));
console.log(JSON.stringify(match ? match[2] : null));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == note
    # The parser uses the pattern only if preset() passes it on.
    text = (REPO_ROOT / "scripts" / "release" / "changelog-preset.mjs").read_text(encoding="utf-8")
    assert re.search(r"^ +notesPattern,$", text, re.MULTILINE)


def test_the_release_page_tells_a_prerelease_from_a_stable_release() -> None:
    """The GitHub Release body: the notes, then one footer for the reader.

    Only the release page gets it (CHANGELOG.md keeps the plain notes). A
    prerelease says it is for testing and that the installer skips it; a
    stable release points at the compatibility policy, the manifest and the
    support policy.
    """
    template = _semantic_release_plugin("@semantic-release/github")["releaseBodyTemplate"]
    assert template.startswith("<%= nextRelease.notes %>\n")
    prerelease, _, stable = template.partition("<% } else { %>")
    assert "nextRelease.version.includes('-')" in prerelease
    assert "prerelease, for testing only" in prerelease
    assert "https://hegemony.sh/docs/releases" in prerelease
    assert "docs/operations/compatibility-policy.md" in stable
    assert (REPO_ROOT / "docs" / "operations" / "compatibility-policy.md").is_file()
    assert "https://hegemony.sh/docs/compatibility" in stable
    assert "SECURITY.md#supported-versions" in stable
    assert "## Supported versions" in (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")


LODASH = REPO_ROOT / ".github" / "release-tools" / "node_modules" / "lodash-es" / "lodash.js"


@pytest.mark.skipif(
    shutil.which("node") is None or not LODASH.is_file(),
    reason="needs node and the release tooling (npm ci --prefix .github/release-tools)",
)
def test_the_release_body_renders_with_the_plugins_template_engine() -> None:
    template = _semantic_release_plugin("@semantic-release/github")["releaseBodyTemplate"]
    script = f"""
import {{ template }} from {json.dumps(LODASH.as_uri())};
const render = template({json.dumps(template)});
const out = {{}};
for (const version of ["1.2.0", "1.2.0-rc.1"]) {{
  out[version] = render({{ nextRelease: {{ version, notes: "## Notes" }} }});
}}
process.stdout.write(JSON.stringify(out));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    rendered = json.loads(result.stdout)
    assert rendered["1.2.0"].startswith("## Notes\n\n---\n\n**Before you upgrade**")
    assert "/blob/v1.2.0/docs/operations/compatibility-policy.md" in rendered["1.2.0"]
    assert "prerelease" not in rendered["1.2.0"]
    assert rendered["1.2.0-rc.1"].startswith("## Notes\n\n---\n\n**This is a prerelease")
    assert "Before you upgrade" not in rendered["1.2.0-rc.1"]


def test_merged_pull_requests_are_not_labelled_released() -> None:
    """The `released` label is a `labeled` event, and ci.yml listens for those."""
    github = _semantic_release_plugin("@semantic-release/github")
    assert github.get("releasedLabels") is False


def test_ci_ignores_pull_request_events_on_closed_pull_requests() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    assert "github.event.pull_request.state == 'open'" in ci["jobs"]["changes"]["if"]
    for job in ("static-checks", "python-checks"):
        # These two run without the gate on a push; on a pull request they
        # must follow it, or a closed PR's label event would still run them.
        # "Not skipped" rather than "succeeded": the gate fails safe by
        # reporting every area changed, and these must still run then.
        assert "needs.changes.result != 'skipped'" in ci["jobs"][job]["if"], job
    semgrep = yaml.safe_load((WORKFLOWS / "semgrep.yml").read_text(encoding="utf-8"))
    assert "github.event.pull_request.state == 'open'" in semgrep["jobs"]["semgrep"]["if"]


SIGN_ASSETS = REPO_ROOT / "scripts" / "release" / "sign-assets.sh"


def test_every_release_asset_is_uploaded_with_its_signature() -> None:
    """Each file the release carries has its Sigstore bundle beside it.

    sign-assets.sh writes ``<file>.sigstore.json`` for every asset in the
    prepare step; @semantic-release/github must upload each bundle, under the
    asset's own name plus the suffix, or the release ships an unsigned file
    (and Scorecard's Signed-Releases check sees none).
    """
    assets = _semantic_release_plugin("@semantic-release/github")["assets"]
    entries = [{"path": a} if isinstance(a, str) else a for a in assets]
    by_path = {entry["path"]: entry for entry in entries}
    signed = [path for path in by_path if not path.endswith(".sigstore.json")]
    assert signed, by_path
    for path in signed:
        bundle = by_path.get(f"{path}.sigstore.json")
        assert bundle is not None, f"{path} is uploaded without its signature"
        if "name" in by_path[path]:
            assert bundle.get("name") == f"{by_path[path]['name']}.sigstore.json", bundle


def test_the_release_signs_its_assets_before_anything_is_committed() -> None:
    """Signing runs in prepare, before @semantic-release/git commits and tags.

    The exec plugin sits before the git plugin, so a signing failure stops
    the release with nothing committed, tagged or published. The job needs
    an OIDC token for keyless signing and cosign before semantic-release.
    """
    releaserc = json.loads((REPO_ROOT / ".releaserc.json").read_text(encoding="utf-8"))
    names = [p[0] if isinstance(p, list) else p for p in releaserc["plugins"]]
    assert names.index("@semantic-release/exec") < names.index("@semantic-release/git")
    prepare = _semantic_release_plugin("@semantic-release/exec")["prepareCmd"]
    assert prepare.endswith("&& bash scripts/release/sign-assets.sh"), prepare

    job = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))["jobs"]["release"]
    assert job["permissions"]["id-token"] == "write"
    steps = [step.get("name") for step in job["steps"]]
    assert steps.index("Install cosign") < steps.index("Run semantic-release")


def _fake_cosign(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cosign = bin_dir / "cosign"
    cosign.write_text(
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = --bundle ] && echo "{}" > "$2"; shift; done\n',
        encoding="utf-8",
    )
    cosign.chmod(0o755)
    return {"PATH": f"{bin_dir}:/usr/bin:/bin"}


def _release_tree(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "scripts" / "release").mkdir(parents=True)
    shutil.copy(SIGN_ASSETS, root / "scripts" / "release" / "sign-assets.sh")
    (root / "sbom").mkdir()
    for name in ("hegemony-release.json", "sbom/hegemony-api.cdx.json", "sbom/README.md"):
        (root / name).write_text("{}\n", encoding="utf-8")
    (root / "sbom" / "hegemony-cryptography.cbom.json").write_text("{}\n", encoding="utf-8")
    return root


def test_sign_assets_writes_a_bundle_for_every_asset(tmp_path: Path) -> None:
    root = _release_tree(tmp_path)
    subprocess.run(
        ["bash", "scripts/release/sign-assets.sh"],
        cwd=root,
        env=_fake_cosign(tmp_path),
        check=True,
        capture_output=True,
    )
    for name in (
        "hegemony-release.json",
        "sbom/hegemony-api.cdx.json",
        "sbom/hegemony-cryptography.cbom.json",
        "sbom/README.md",
    ):
        assert (root / f"{name}.sigstore.json").is_file(), name


@pytest.mark.parametrize("missing", ["hegemony-release.json", "sbom/README.md"])
def test_sign_assets_fails_when_an_asset_is_missing(tmp_path: Path, missing: str) -> None:
    root = _release_tree(tmp_path)
    (root / missing).unlink()
    result = subprocess.run(
        ["bash", "scripts/release/sign-assets.sh"],
        cwd=root,
        env=_fake_cosign(tmp_path),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert missing in result.stderr


def test_sign_assets_fails_without_cosign(tmp_path: Path) -> None:
    root = _release_tree(tmp_path)
    # A PATH that holds only what the script runs besides cosign, so a cosign
    # installed on this machine cannot stand in for the missing one.
    bash, dirname = shutil.which("bash"), shutil.which("dirname")
    assert bash and dirname
    bin_dir = tmp_path / "bin-without-cosign"
    bin_dir.mkdir()
    (bin_dir / "dirname").symlink_to(dirname)
    result = subprocess.run(
        [bash, "scripts/release/sign-assets.sh"],
        cwd=root,
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "cosign" in result.stderr


def _documented_signing_identities() -> set[str]:
    pattern = re.compile(r"--certificate-identity-regexp '([^']+)'")
    return {
        found
        for path in ("docs/development/release-process.md", "scripts/release/sign-assets.sh")
        for found in pattern.findall((REPO_ROOT / path).read_text(encoding="utf-8"))
    }


@pytest.mark.parametrize(
    ("ref", "accepted"),
    [
        ("refs/heads/main", True),
        ("refs/heads/next", True),
        ("refs/heads/2.x", True),
        ("refs/heads/12.x", True),
        ("refs/heads/feature/login", False),
        ("refs/heads/mainline", False),
        ("refs/heads/next-gen", False),
        ("refs/heads/2.4.x", False),
        ("refs/tags/v1.0.1", False),
    ],
)
def test_the_documented_signature_check_accepts_only_release_branches(
    ref: str, accepted: bool
) -> None:
    identities = _documented_signing_identities()
    assert len(identities) == 1, identities
    identity = f"https://github.com/hegemony-sh/hegemony/.github/workflows/release.yml@{ref}"
    assert bool(re.search(identities.pop(), identity)) is accepted


def test_the_preset_reaches_the_angular_preset_through_the_release_tools() -> None:
    """The preset's one dependency resolves where release.yml installs it.

    The release tooling lives in .github/release-tools/node_modules (`npm ci
    --prefix`). A bare import in scripts/release/changelog-preset.mjs resolves
    from scripts/release/ upwards and never reaches it, so release-note
    generation failed with ERR_MODULE_NOT_FOUND; the preset imports a module
    inside .github/release-tools instead, whose bare import does resolve there,
    and the lockfile installs the package at that top level.
    """
    tools = REPO_ROOT / ".github" / "release-tools"
    preset = (REPO_ROOT / "scripts" / "release" / "changelog-preset.mjs").read_text(
        encoding="utf-8"
    )
    assert '"../../.github/release-tools/angular-preset.mjs"' in preset
    assert 'import("conventional-changelog-angular")' not in preset
    reexport = (tools / "angular-preset.mjs").read_text(encoding="utf-8")
    assert 'export { default } from "conventional-changelog-angular";' in reexport
    locked = json.loads((tools / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    assert "node_modules/conventional-changelog-angular" in locked


def test_the_plugin_wheel_check_runs_in_ci_and_the_release_gate() -> None:
    """The Taskfile task, CI and the release gate run one wheel check, after the siblings."""
    taskfile = yaml.safe_load((REPO_ROOT / "Taskfile.yml").read_text(encoding="utf-8"))
    (command,) = taskfile["tasks"]["release:plugins:wheels"]["cmds"]
    assert command == "python3 scripts/release/check-plugin-wheels.py"
    name = "Check the pinned plugins have wheels for the images' Python"
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    release = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    for steps, before in [
        (ci["jobs"]["license-compliance"]["steps"], None),
        (release["jobs"]["release"]["steps"], "Run semantic-release"),
    ]:
        names = [s.get("name", s.get("uses", "")) for s in steps]
        step = steps[names.index(name)]
        assert step["run"] == command
        assert names.index("Checkout pinned sibling repos") < names.index(name)
        assert names.index("Install uv") < names.index(name)
        if before:
            assert names.index(name) < names.index(before), (
                "the gate runs before anything is tagged"
            )
