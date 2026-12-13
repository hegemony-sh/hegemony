# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The one-command plugin pin bump (``task release:pins:bump``).

Offline: the tag lookups are a fake, the ``uv`` and generator commands are a
recording fake, and the "remote" a missing sibling is cloned from is a local
repository. The sibling checkouts are the real git repositories the workspace
fixture builds, because moving them is the point.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

from scripts.release import bump as bump_module
from scripts.release.bump import (
    CHECK_COMMANDS,
    DOCS_COMMAND,
    FIXTURE_COMMAND,
    FIXTURE_RELATIVE_PATH,
    INSTALL_COMMAND,
    LICENSES_CHECK_COMMAND,
    LICENSES_COMMAND,
    LICENSES_RELATIVE_PATH,
    CommandResult,
    Tools,
    bump,
    find_baseline,
    handler_test_notes,
    wheel_notes,
)
from scripts.release.floors import LOCK_COMMAND
from scripts.release.manifest import _parse_release_tags
from scripts.release.pins import Pin, read_sibling
from tests.release.conftest import _GIT_IDENTITY, Workspace, _git

REPO_ROOT = Path(__file__).resolve().parents[2]
STEP = "hegemony-step-plugins"
INVENTORY = "hegemony-inventory-plugins"


@dataclass
class FakeTags:
    """``git ls-remote`` answers, from a dict of tag -> commit."""

    tags: dict[str, str]
    asked: list[str] = field(default_factory=list)

    def tag_commit(self, repo_url: str, tag: str) -> str | None:
        self.asked.append(f"tag_commit {tag}")
        return self.tags.get(tag)

    def release_tags(self, repo_url: str) -> list[str]:
        self.asked.append("release_tags")
        return _parse_release_tags(
            "".join(f"{commit}\trefs/tags/{tag}\n" for tag, commit in self.tags.items())
        )


def _step(command: tuple[str, ...]) -> tuple[str, ...]:
    """The pipeline step ``command`` is: the lock, whatever versions it holds."""
    if command[: len(LOCK_COMMAND)] == LOCK_COMMAND and (
        len(command) == len(LOCK_COMMAND) or command[len(LOCK_COMMAND)] == "--upgrade-package"
    ):
        return LOCK_COMMAND
    return command


@dataclass
class FakeRunner:
    """Records every command; can fail one and can act like the fixture generator."""

    fail: tuple[str, ...] | None = None
    on_fixture: Callable[[Path], None] | None = None
    #: What a command answers instead of success, by pipeline step.
    results: dict[tuple[str, ...], CommandResult] = field(default_factory=dict)
    #: What a command does to the working tree, by pipeline step.
    effects: dict[tuple[str, ...], Callable[[Path], None]] = field(default_factory=dict)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    #: Every command exactly as run; ``calls`` records the lock as ``LOCK_COMMAND``.
    raw_calls: list[tuple[str, ...]] = field(default_factory=list)

    def __call__(self, argv: Sequence[str], cwd: Path) -> CommandResult:
        self.raw_calls.append(tuple(argv))
        command = _step(tuple(argv))
        self.calls.append(command)
        if command == self.fail:
            return CommandResult(1, "something went wrong\nlast line of output")
        if command == FIXTURE_COMMAND and self.on_fixture is not None:
            self.on_fixture(cwd)
        if command in self.effects:
            self.effects[command](cwd)
        return self.results.get(command, CommandResult(0, ""))


def _release_in(root: Path, old: str, version: str, **extra: str) -> str:
    """Commit and tag a release in the repository at ``root``: every package moves
    from ``old`` to ``version``, and ``extra`` (location -> distribution) is added.

    Returns the commit.
    """
    for pyproject in root.glob("*/*/pyproject.toml"):
        text = pyproject.read_text(encoding="utf-8")
        pyproject.write_text(text.replace(f'"{old}"', f'"{version}"'), encoding="utf-8")
    for location, dist in extra.items():
        (root / location).mkdir(parents=True)
        (root / location / "pyproject.toml").write_text(
            f'[project]\nname = "{dist}"\nversion = "{version}"\n', encoding="utf-8"
        )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", f"release v{version}")
    _git(root, "tag", f"v{version}")
    return _git(root, "rev-parse", "HEAD")


def _release(workspace: Workspace, repo: str, version: str, **extra: str) -> str:
    """A new release in the sibling checkout of ``repo``; its HEAD moves onto it."""
    root = workspace.root.parent / repo
    return _release_in(root, workspace.siblings[repo].version, version, **extra)


def _back_to(workspace: Workspace, repo: str) -> None:
    """Put the sibling back at the commit the pins name (the fixture's first commit)."""
    _git(workspace.root.parent / repo, "checkout", "-q", "--detach", workspace.commits[repo])


def _tools(tags: dict[str, str], runner: FakeRunner | None = None, **kwargs) -> Tools:
    return Tools(tags=FakeTags(tags), run=runner or FakeRunner(), **kwargs)


def _pins(workspace: Workspace) -> dict:
    return json.loads(workspace.pins_path.read_text(encoding="utf-8"))


def _write_fixture(root: Path, ids: list[str]) -> None:
    path = root / FIXTURE_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"items": [{"handler_id": handler_id} for handler_id in ids]}
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


ALL_COMMANDS = [
    LOCK_COMMAND,
    LICENSES_COMMAND,
    INSTALL_COMMAND,
    FIXTURE_COMMAND,
    DOCS_COMMAND,
    *CHECK_COMMANDS,
]


# --- the tag list --------------------------------------------------------------------


def test_release_tags_are_plain_vxyz_tags_sorted_by_version() -> None:
    output = (
        f"{'a' * 40}\trefs/tags/v0.10.0\n"
        f"{'b' * 40}\trefs/tags/v0.9.1\n"
        f"{'c' * 40}\trefs/tags/v0.9.1^{{}}\n"
        f"{'d' * 40}\trefs/tags/v0.11.0-rc1\n"
        f"{'e' * 40}\trefs/tags/v0.2.0\n"
        "garbage\n"
    )
    assert _parse_release_tags(output) == ["v0.2.0", "v0.9.1", "v0.10.0"]


# --- the happy path --------------------------------------------------------------------


def test_bump_moves_the_pin_the_checkout_and_the_floors_then_runs_every_step(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    runner = FakeRunner()

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit}, runner)) == 0

    assert _pins(workspace)[STEP] == {"ref": "v0.4.0", "commit": commit}
    assert _git(workspace.root.parent / STEP, "rev-parse", "HEAD") == commit
    pyproject = workspace.pyproject.read_text(encoding="utf-8")
    assert '"hegemony-step-sdk>=0.4.0,<0.5.0"' in pyproject
    assert '"hegemony-steps-general>=0.4.0,<0.5.0"' in pyproject
    # The other repository's floors are not touched.
    assert '"hegemony-inventory-sdk>=0.4.0,<0.5.0"' in pyproject
    assert runner.calls == ALL_COMMANDS
    out = capsys.readouterr().out
    assert "v0.3.1" in out and "v0.4.0" in out
    assert "version floors: 5 moved" in out
    assert "Nothing was committed or pushed." in out


def test_the_latest_release_tag_is_the_default(workspace: Workspace) -> None:
    commit = _release(workspace, STEP, "0.10.0")
    _back_to(workspace, STEP)
    tags = {"v0.9.0": "9" * 40, "v0.10.0": commit, "v0.3.1": workspace.commits[STEP]}

    assert bump(workspace.root, STEP, None, _tools(tags)) == 0
    assert _pins(workspace)[STEP]["ref"] == "v0.10.0"


def test_rerunning_at_the_pinned_tag_changes_nothing(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    pins_before = workspace.pins_path.read_bytes()
    pyproject_before = workspace.pyproject.read_bytes()
    # The fixture's floors start below the pinned version; move them first.
    assert bump(workspace.root, STEP, "v0.3.1", _tools({"v0.3.1": workspace.commits[STEP]})) == 0
    synced = workspace.pyproject.read_bytes()
    assert synced != pyproject_before
    capsys.readouterr()

    runner = FakeRunner()
    tools = _tools({"v0.3.1": workspace.commits[STEP]}, runner)
    assert bump(workspace.root, STEP, None, tools) == 0
    assert workspace.pins_path.read_bytes() == pins_before
    assert workspace.pyproject.read_bytes() == synced
    assert runner.calls == ALL_COMMANDS
    out = capsys.readouterr().out
    assert "already pinned at v0.3.1" in out
    assert "version floors: already matched" in out


def test_dry_run_resolves_and_checks_but_changes_nothing(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    runner = FakeRunner()
    pins_before = workspace.pins_path.read_bytes()

    assert bump(workspace.root, STEP, None, _tools({"v0.4.0": commit}, runner), dry_run=True) == 0

    assert workspace.pins_path.read_bytes() == pins_before
    assert _git(workspace.root.parent / STEP, "rev-parse", "HEAD") == workspace.commits[STEP]
    assert runner.calls == []
    out = capsys.readouterr().out
    assert f"v0.3.1 ({workspace.commits[STEP][:12]}) -> v0.4.0 ({commit[:12]})" in out
    assert "dry run: nothing was changed" in out


# --- refusals before anything changes -----------------------------------------------------


def _assert_untouched(workspace: Workspace, runner: FakeRunner, pins_before: bytes) -> None:
    assert workspace.pins_path.read_bytes() == pins_before
    assert runner.calls == []


def test_a_dirty_sibling_that_would_move_is_refused(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    (workspace.root.parent / STEP / "scratch.txt").write_text("work in progress\n")
    runner = FakeRunner()
    pins_before = workspace.pins_path.read_bytes()

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit}, runner)) == 1

    _assert_untouched(workspace, runner, pins_before)
    assert _git(workspace.root.parent / STEP, "rev-parse", "HEAD") == workspace.commits[STEP]
    err = capsys.readouterr().err
    assert "step 1 (nothing was changed)" in err
    assert "uncommitted changes" in err and "scratch.txt" in err


def test_a_dirty_sibling_that_stays_put_is_fine(workspace: Workspace) -> None:
    # Nothing would move it, so its local changes are none of the bump's business.
    (workspace.root.parent / STEP / "scratch.txt").write_text("work in progress\n")
    assert bump(workspace.root, STEP, "v0.3.1", _tools({"v0.3.1": workspace.commits[STEP]})) == 0


def test_another_clean_sibling_off_its_pin_is_moved_to_it(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    # A Renovate branch moves several pins at once; the bump puts every sibling
    # where the pins say, since uv lock and the checks read all of them.
    other = "hegemony-inventory-plugins"
    _release(workspace, other, "0.5.0")  # leaves that checkout on the new commit
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit})) == 0

    assert _git(workspace.root.parent / other, "rev-parse", "HEAD") == workspace.commits[other]
    assert f"move {other} to its pinned v0.4.0" in capsys.readouterr().out


def test_another_dirty_sibling_off_its_pin_is_refused(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "hegemony-inventory-plugins"
    other_commit = _release(workspace, other, "0.5.0")
    (workspace.root.parent / other / "scratch.txt").write_text("work in progress\n")
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    runner = FakeRunner()
    pins_before = workspace.pins_path.read_bytes()

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit}, runner)) == 1

    _assert_untouched(workspace, runner, pins_before)
    assert _git(workspace.root.parent / other, "rev-parse", "HEAD") == other_commit
    assert _git(workspace.root.parent / STEP, "rev-parse", "HEAD") == workspace.commits[STEP]
    assert "uncommitted changes" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("repo", "tag", "tags", "message"),
    [
        ("hegemony-unknown-plugins", "v1.0.0", {}, "is not in .github/plugin-pins.json"),
        (STEP, "v9.9.9", {}, "has no tag v9.9.9"),
        (STEP, "main", {}, "is not a release tag"),
        (STEP, None, {}, "has no release tag"),
    ],
)
def test_what_cannot_be_resolved_is_refused(
    workspace: Workspace,
    capsys: pytest.CaptureFixture[str],
    repo: str,
    tag: str | None,
    tags: dict[str, str],
    message: str,
) -> None:
    runner = FakeRunner()
    pins_before = workspace.pins_path.read_bytes()
    assert bump(workspace.root, repo, tag, _tools(tags, runner)) == 1
    _assert_untouched(workspace, runner, pins_before)
    assert message in capsys.readouterr().err


def test_the_cli_rejects_a_tag_that_is_not_a_version() -> None:
    with pytest.raises(SystemExit):
        bump_module.main(["hegemony-step-plugins", "latest"])


# --- failures part way through -----------------------------------------------------


def test_the_first_failing_command_stops_the_bump(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    runner = FakeRunner(fail=LOCK_COMMAND)

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit}, runner)) == 1

    assert runner.calls == [LOCK_COMMAND]
    captured = capsys.readouterr()
    assert "`uv lock --upgrade-package " in captured.err
    assert "` failed (exit status 1)" in captured.err
    assert "last line of output" in captured.err
    assert "What was done before the failure" in captured.out
    assert "run the same command again" in captured.out


def test_a_tag_whose_packages_carry_another_version_is_refused(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    runner = FakeRunner()

    assert bump(workspace.root, STEP, "v0.5.0", _tools({"v0.5.0": commit}, runner)) == 1

    assert runner.calls == []
    assert "the highest package version is 0.4.0" in capsys.readouterr().err


# --- the licence map ------------------------------------------------------------------


def _licence_bump(
    workspace: Workspace, runner: FakeRunner, capsys: pytest.CaptureFixture[str]
) -> str:
    """Bump STEP to 0.4.0 with ``runner``; expect success and return stdout."""
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit}, runner)) == 0
    return capsys.readouterr().out


def test_the_licence_map_is_refreshed_after_the_lock_and_checked(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    """The map is keyed by name==version, so a bump that skips it fails CI's verify."""
    _commit_platform(workspace)

    def regenerate(cwd: Path) -> None:
        (cwd / LICENSES_RELATIVE_PATH).write_text('{"packages": {}}\n', encoding="utf-8")

    runner = FakeRunner(effects={LICENSES_COMMAND: regenerate})
    out = _licence_bump(workspace, runner, capsys)

    assert runner.calls.index(LICENSES_COMMAND) == runner.calls.index(LOCK_COMMAND) + 1
    assert LICENSES_CHECK_COMMAND in runner.calls
    assert "Needs a human: nothing was detected." in out
    # The changed map trips the docs freshness check; the hint says how to answer it.
    assert "software-bill-of-materials" in out
    assert "Docs-Not-Needed:" in out


def test_no_docs_hint_when_the_licence_map_did_not_change(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit_platform(workspace)
    assert "Docs-Not-Needed:" not in _licence_bump(workspace, FakeRunner(), capsys)


def test_a_failed_licence_refresh_is_left_for_a_human(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner(results={LICENSES_COMMAND: CommandResult(1, "Traceback\nboom")})
    out = _licence_bump(workspace, runner, capsys)

    # The steps after it still run: the map feeds none of them.
    assert runner.calls == ALL_COMMANDS
    assert "Needs a human:" in out
    assert f"{LICENSES_RELATIVE_PATH} was not refreshed" in out
    assert "`task licenses:python`" in out
    assert "boom" in out


def test_packages_pypi_did_not_answer_for_are_left_for_a_human(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    output = "warning: hegemony-steps-general==0.4.0: URLError: <urlopen error timed out>\n"
    runner = FakeRunner(results={LICENSES_COMMAND: CommandResult(0, output)})
    out = _licence_bump(workspace, runner, capsys)

    assert "PyPI could not be read for hegemony-steps-general==0.4.0" in out
    assert "run `task licenses:python` again" in out


def test_a_failed_licence_check_is_left_for_a_human(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = "reviewed override no longer matches uv.lock: hegemony-steps-general==0.3.1"
    runner = FakeRunner(results={LICENSES_CHECK_COMMAND: CommandResult(1, gate)})
    out = _licence_bump(workspace, runner, capsys)

    assert runner.calls == ALL_COMMANDS
    assert "Needs a human:" in out
    assert "licenses:python:verify" in out
    assert gate in out


# --- the sibling checkout ------------------------------------------------------------------


def test_a_missing_sibling_is_cloned_from_the_remote(workspace: Workspace, tmp_path: Path) -> None:
    commit = _release(workspace, STEP, "0.4.0")
    remote = tmp_path / "remote" / STEP
    remote.parent.mkdir()
    (workspace.root.parent / STEP).rename(remote)

    tools = _tools({"v0.4.0": commit}, repo_url=lambda owner, repo: str(tmp_path / "remote" / repo))
    assert bump(workspace.root, STEP, "v0.4.0", tools) == 0

    assert _git(workspace.root.parent / STEP, "rev-parse", "HEAD") == commit


# --- what is left for a human ---------------------------------------------------------------


def test_a_new_wheel_is_listed_with_the_wiring_it_lacks(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _release(
        workspace, STEP, "0.4.0", **{"plugins/steps_netconf": "hegemony-steps-netconf"}
    )
    _back_to(workspace, STEP)

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit})) == 0

    out = capsys.readouterr().out
    assert "Needs a human:" in out
    assert "new wheel hegemony-steps-netconf 0.4.0" in out
    assert "add its requirement to pyproject.toml" in out
    assert "`task licenses:python`" in out
    # The images install from PyPI now: there is no path source or COPY line to ask for.
    assert "[tool.uv.sources]" not in out
    assert "COPY" not in out


def test_a_wired_new_wheel_is_only_information(workspace: Workspace, tmp_path: Path) -> None:
    sibling_root = workspace.root.parent / STEP
    before = {"packages/step_sdk", "plugins/steps_general"}
    pin = Pin(STEP, "v0.3.1", workspace.commits[STEP])
    manual, info = wheel_notes(workspace.root, read_sibling(pin, sibling_root), before)

    # conftest declares both new packages in pyproject.toml, so neither needs a human.
    assert sorted(info) == [
        "new wheel hegemony-probe-net 0.3.1 is already declared in pyproject.toml",
        "new wheel hegemony-transport-netmiko 0.3.1 is already declared in pyproject.toml",
    ]
    assert manual == []


def test_the_lock_holds_every_pinned_release_to_its_version(workspace: Workspace) -> None:
    """Exact versions for every package of every pinned sibling, locked or not yet.

    A Renovate branch moves several pins at once and the floor sync refreshes
    every pin's floors, so naming only the bumped repository would let uv move
    another one past its pin. A wheel the release just added is not in the old
    lock, and must be held to its version all the same.
    """
    siblings = [
        read_sibling(Pin(repo, "", workspace.commits[repo]), workspace.root.parent / repo)
        for repo in (INVENTORY, STEP)
    ]
    command = bump_module.lock_command(siblings)
    assert command[: len(LOCK_COMMAND)] == LOCK_COMMAND
    held = {command[i + 1] for i, arg in enumerate(command) if arg == "--upgrade-package"}
    assert held == {
        "hegemony-inventory-sdk==0.4.0",
        "hegemony-inventory-netbox==0.4.0",
        "hegemony-step-sdk==0.3.1",
        "hegemony-steps-general==0.3.1",
        "hegemony-transport-netmiko==0.3.1",
        "hegemony-probe-net==0.3.1",
    }


def test_the_bump_locks_with_the_exact_versions(workspace: Workspace) -> None:
    """The lock the bump runs is the one :func:`lock_command` builds, not a bare ``uv lock``."""
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    runner = FakeRunner()

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit}, runner)) == 0

    locks = [call for call in runner.raw_calls if _step(call) == LOCK_COMMAND]
    assert len(locks) == 1
    assert "hegemony-steps-general==0.4.0" in locks[0]
    assert "hegemony-inventory-sdk==0.4.0" in locks[0]


def test_a_removed_package_is_listed(workspace: Workspace) -> None:
    sibling_root = workspace.root.parent / STEP
    pin = Pin(STEP, "v0.3.1", workspace.commits[STEP])
    before = {"packages/step_sdk", "plugins/steps_general", "plugins/steps_gone"} | {
        "transports/transport_netmiko",
        "probes/probe_net",
    }
    manual, info = wheel_notes(workspace.root, read_sibling(pin, sibling_root), before)
    assert info == []
    assert manual == [
        "hegemony-step-plugins/plugins/steps_gone is gone in v0.3.1: remove its requirement lines"
    ]


def test_handler_list_tests_that_miss_a_new_handler_are_named(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    root = workspace.root
    _write_fixture(root, ["general.sleep"])
    for test in bump_module.HANDLER_LIST_TESTS:
        (root / test.path).parent.mkdir(parents=True, exist_ok=True)
        (root / test.path).write_text('IDS = {"general.sleep", "general.old"}\n', encoding="utf-8")
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    runner = FakeRunner(on_fixture=lambda cwd: _write_fixture(cwd, ["general.sleep", "net.new"]))

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit}, runner)) == 0

    out = capsys.readouterr().out
    assert "handlers added: net.new" in out
    assert "tests/worker/handlers/test_config_models.py (EXAMPLE_CONFIGS" in out
    assert "add net.new" in out
    assert "tests/core/test_step_sdk_contract.py" in out
    assert "check it against the new net.new" in out


def test_handler_list_notes_name_a_removed_handler_still_listed(tmp_path: Path) -> None:
    _write_fixture(tmp_path, ["general.sleep"])
    test = bump_module.HANDLER_LIST_TESTS[0]
    (tmp_path / test.path).parent.mkdir(parents=True)
    (tmp_path / test.path).write_text('{"general.sleep", "general.old"}\n', encoding="utf-8")

    notes = handler_test_notes(tmp_path, set(), {"general.old"})

    assert notes == [f"{test.path} ({test.what}): remove general.old"]


def test_the_handler_list_tests_named_exist() -> None:
    for test in bump_module.HANDLER_LIST_TESTS:
        assert (REPO_ROOT / test.path).is_file(), test.path


# --- wiring ---------------------------------------------------------------------------------


def test_the_task_runs_the_script_and_the_checks_match_ci() -> None:
    taskfile = yaml.safe_load((REPO_ROOT / "Taskfile.yml").read_text(encoding="utf-8"))
    task = taskfile["tasks"]["release:pins:bump"]
    assert task["cmds"] == ["python3 scripts/release/bump-plugin-pin.py {{.CLI_ARGS}}"]
    # The checks the bump runs are the ones the gate tasks run.
    checks = [" ".join(command[1:]) for command in CHECK_COMMANDS]
    manifest_check = taskfile["tasks"]["release:manifest:check"]["cmds"]
    assert [c.removeprefix("python3 ") for c in manifest_check] == checks[:2]
    assert taskfile["tasks"]["release:lock:check"]["cmds"] == ["uv lock --check"]
    fixture_check = taskfile["tasks"]["docs:verify-fixtures"]["cmds"][0]
    assert fixture_check.endswith(" ".join(CHECK_COMMANDS[3][-2:]))
    docs_check = taskfile["tasks"]["docs:verify-sync"]["cmds"][0]
    assert docs_check.endswith(" ".join(CHECK_COMMANDS[4][-2:]))
    # The licence map: the refresh is `task licenses:python`, its gate CI's verify.
    licenses = taskfile["tasks"]["licenses:python"]["cmds"]
    assert [c.removeprefix("python3 ") for c in licenses] == [" ".join(LICENSES_COMMAND[1:])]
    verify = taskfile["tasks"]["licenses:python:verify"]["cmds"]
    assert [c.removeprefix("python3 ") for c in verify] == [" ".join(LICENSES_CHECK_COMMAND[1:])]
    assert LICENSES_CHECK_COMMAND in CHECK_COMMANDS


def test_the_bump_is_documented() -> None:
    doc = (REPO_ROOT / "docs" / "development" / "release-process.md").read_text(encoding="utf-8")
    assert "task release:pins:bump" in doc


# --- the baseline new wheels are counted from ----------------------------------------------


def _commit_platform(workspace: Workspace) -> None:
    """Make the platform checkout a git repository with its files committed."""
    root = workspace.root
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "platform")


def _unwired_wheel_release(workspace: Workspace) -> str:
    return _release(workspace, STEP, "0.4.0", **{"plugins/steps_netconf": "hegemony-steps-netconf"})


def test_a_renovate_branch_counts_wheels_from_where_the_checkout_was(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    # Renovate has already moved the pin; the local checkout is still on the old one.
    commit = _unwired_wheel_release(workspace)
    _back_to(workspace, STEP)
    workspace.pin(STEP, ref="v0.4.0", commit=commit)
    _commit_platform(workspace)

    assert bump(workspace.root, STEP, "v0.4.0", _tools({"v0.4.0": commit})) == 0

    out = capsys.readouterr().out
    assert f"compared with {workspace.commits[STEP][:12]} (the commit ../{STEP} was at)" in out
    assert "new wheel hegemony-steps-netconf 0.4.0" in out


def test_a_rerun_after_a_failure_still_counts_wheels_from_the_committed_pin(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = _unwired_wheel_release(workspace)
    _back_to(workspace, STEP)
    _commit_platform(workspace)
    tags = {"v0.4.0": commit}

    # The first run writes the pin and moves the checkout, then fails.
    assert bump(workspace.root, STEP, "v0.4.0", _tools(tags, FakeRunner(fail=LOCK_COMMAND))) == 1
    assert _pins(workspace)[STEP]["commit"] == commit
    capsys.readouterr()

    assert bump(workspace.root, STEP, "v0.4.0", _tools(tags)) == 0

    out = capsys.readouterr().out
    assert "at HEAD)" in out
    assert "new wheel hegemony-steps-netconf 0.4.0" in out


def test_a_pin_the_default_branch_already_has_reports_no_wheels(
    workspace: Workspace, tmp_path: Path
) -> None:
    _commit_platform(workspace)
    origin = tmp_path / "platform-origin"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(workspace.root), str(origin)],
        check=True,
        capture_output=True,
    )
    _git(workspace.root, "remote", "add", "origin", str(origin))
    _git(workspace.root, "fetch", "-q", "origin")
    branch = _git(workspace.root, "rev-parse", "--abbrev-ref", "HEAD")
    _git(workspace.root, "update-ref", "refs/remotes/origin/main", f"refs/remotes/origin/{branch}")
    pin = Pin(STEP, "v0.3.1", workspace.commits[STEP])

    assert find_baseline(workspace.root, pin, pin, pin.commit) == (
        pin.commit,
        "the default branch",
    )


def test_no_readable_earlier_pin_is_said_plainly(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    # Not a git checkout, already at the target: nothing to compare with.
    assert bump(workspace.root, STEP, "v0.3.1", _tools({"v0.3.1": workspace.commits[STEP]})) == 0
    out = capsys.readouterr().out
    assert "no earlier revision of the pin found to compare with" in out
    assert "new or removed wheels could not be detected" in out


def test_a_missing_commit_is_fetched_from_the_resolved_url_not_origin(
    workspace: Workspace, tmp_path: Path
) -> None:
    sibling = workspace.root.parent / STEP
    fork = tmp_path / "fork"
    upstream = tmp_path / "upstream"
    for clone in (fork, upstream):
        subprocess.run(
            ["git", *_GIT_IDENTITY, "clone", "-q", str(sibling), str(clone)],
            check=True,
            capture_output=True,
        )
    _git(sibling, "remote", "add", "origin", str(fork))  # an older fork, without the release
    commit = _release_in(upstream, "0.3.1", "0.4.0")

    tools = _tools({"v0.4.0": commit}, repo_url=lambda owner, repo: str(upstream))
    assert bump(workspace.root, STEP, "v0.4.0", tools) == 0

    assert _git(sibling, "rev-parse", "HEAD") == commit
    assert _git(sibling, "tag", "--list", "v0.4.0") == "v0.4.0"


def test_a_rerun_after_a_late_failure_still_reports_the_handler_changes(
    workspace: Workspace, capsys: pytest.CaptureFixture[str]
) -> None:
    root = workspace.root
    _write_fixture(root, ["general.sleep", "general.old"])
    for test in bump_module.HANDLER_LIST_TESTS:
        (root / test.path).parent.mkdir(parents=True, exist_ok=True)
        (root / test.path).write_text('IDS = {"general.sleep", "general.old"}\n', encoding="utf-8")
    _commit_platform(workspace)
    commit = _release(workspace, STEP, "0.4.0")
    _back_to(workspace, STEP)
    regenerate = lambda cwd: _write_fixture(cwd, ["general.sleep", "net.new"])  # noqa: E731
    tags = {"v0.4.0": commit}

    # The fixture is regenerated, then the docs step fails.
    failing = FakeRunner(fail=DOCS_COMMAND, on_fixture=regenerate)
    assert bump(root, STEP, "v0.4.0", _tools(tags, failing)) == 1
    capsys.readouterr()

    assert bump(root, STEP, "v0.4.0", _tools(tags, FakeRunner(on_fixture=regenerate))) == 0

    out = capsys.readouterr().out
    assert "handlers added: net.new" in out
    assert "handlers removed: general.old" in out
    assert "remove general.old" in out
