# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every overlay a Taskfile hands to ``dc.sh`` is one ``dc.sh`` accepts.

``dc.sh`` turns each name in ``SERVICES=`` into a ``-f docker-compose.<name>.yml``
flag through a ``case`` statement and exits on any other name. The Taskfiles
that call it spell their ``SERVICES=`` lists by hand, and nothing tied the two
together: when the ``vault-external`` overlay moved to the demo-data repository
and its case arm went with it, five root tasks kept naming it, and every one of
them died with "Unknown service overlay" the next time someone ran it.

This reads the arms out of the script and holds every hand-written list against
them: the ``SERVICES=`` assignments on ``dc.sh`` command lines in both
Taskfiles, the ``*_SERVICES`` defaults and literal ``SERVICES:`` task variables
that reach the compose Taskfile's own ``_compose`` launcher, the
``VALID_OVERLAYS`` list that launcher checks against, and the comment and
``desc:`` lines that tell an operator what to type.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT_TASKFILE = REPO_ROOT / "Taskfile.yml"
COMPOSE_TASKFILE = REPO_ROOT / "deploy" / "compose" / "Taskfile.yml"
DC_SH = REPO_ROOT / "deploy" / "compose" / "dc.sh"

# "No optional overlays": dc.sh special-cases it before the case statement runs.
# The Docker-in-Docker sandbox is applied outside that gate, so it is not an
# overlay name at all (tests/deploy/test_dind_overlay.py holds both launchers to it).
CORE = "core"

_SERVICES_ASSIGNMENT_RE = re.compile(r"\bSERVICES=([A-Za-z0-9_,.|-]+)")
_CASE_ARM_RE = re.compile(r"^\s*([a-z0-9-]+)\)", re.MULTILINE)
_HEADER_RE = re.compile(r"^# SERVICES \(optional, comma-separated\): (\S+)", re.MULTILINE)


def dc_sh_overlays() -> frozenset[str]:
    """The overlay names dc.sh's case statement maps onto compose files."""
    script = DC_SH.read_text(encoding="utf-8")
    body = script.split('case "$svc" in', 1)[1].split("esac", 1)[0]
    arms = frozenset(_CASE_ARM_RE.findall(body))
    assert arms, "dc.sh no longer dispatches SERVICES through a case statement"
    return arms


def _tasks(taskfile: Path) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(taskfile.read_text(encoding="utf-8"))
    return {
        name: spec for name, spec in (data.get("tasks") or {}).items() if isinstance(spec, dict)
    }


def _commands(spec: dict[str, Any]) -> Iterator[str]:
    for cmd in spec.get("cmds") or []:
        if isinstance(cmd, str):
            yield cmd
        elif isinstance(cmd, dict) and isinstance(cmd.get("cmd"), str):
            yield cmd["cmd"]


def _names(services: str) -> set[str]:
    """The overlay names in a hand-written list, minus the tokens that are not one."""
    return {name for name in re.split(r"[,|]", services) if name not in (CORE, "...", "")}


def dc_sh_service_lists(taskfile: Path, prefix: str) -> list[tuple[str, str]]:
    """``(task, SERVICES value)`` for every command that runs dc.sh with one."""
    found: list[tuple[str, str]] = []
    for name, spec in _tasks(taskfile).items():
        for cmd in _commands(spec):
            if "dc.sh" not in cmd:
                continue
            found.extend(
                (f"{prefix}{name}", match.group(1))
                for match in _SERVICES_ASSIGNMENT_RE.finditer(cmd)
            )
    return found


def _unknown(services: str, accepted: frozenset[str]) -> set[str]:
    return _names(services) - accepted


def test_dc_sh_command_lines_name_accepted_overlays() -> None:
    accepted = dc_sh_overlays()
    lists = [
        *dc_sh_service_lists(ROOT_TASKFILE, ""),
        *dc_sh_service_lists(COMPOSE_TASKFILE, "compose:"),
    ]
    # The db:* tasks run dc.sh directly; if none is left, this test checks nothing.
    assert lists, "no Taskfile command runs dc.sh with a SERVICES= list any more"
    for task, services in lists:
        assert not _unknown(services, accepted), (
            f"task {task}: SERVICES={services} names overlays dc.sh rejects: "
            f"{sorted(_unknown(services, accepted))}"
        )


def test_compose_launcher_lists_name_accepted_overlays() -> None:
    """Defaults and literal task variables reach `_compose`, which checks VALID_OVERLAYS.

    Those go through the Taskfile's own launcher rather than dc.sh, but the two
    accept the same overlays (see the test below), so the same list is the truth.
    """
    accepted = dc_sh_overlays()
    data = yaml.safe_load(COMPOSE_TASKFILE.read_text(encoding="utf-8"))
    defaults = {
        name: value
        for name, value in (data.get("vars") or {}).items()
        if name.endswith("_SERVICES") and isinstance(value, str)
    }
    assert defaults, "deploy/compose/Taskfile.yml no longer declares *_SERVICES defaults"
    for name, value in defaults.items():
        assert not _unknown(value, accepted), f"{name}={value}: {_unknown(value, accepted)}"

    # Today every task passes a templated value (`{{.SERVICES | default ...}}`),
    # which resolves to one of the defaults above; a literal would bypass them.
    for task, spec in _tasks(COMPOSE_TASKFILE).items():
        for cmd in spec.get("cmds") or []:
            if not isinstance(cmd, dict):
                continue
            value = (cmd.get("vars") or {}).get("SERVICES")
            if not isinstance(value, str) or "{{" in value:
                continue
            assert not _unknown(value, accepted), (
                f"compose:{task}: SERVICES={value}: {_unknown(value, accepted)}"
            )


def test_compose_launcher_accepts_exactly_what_dc_sh_does() -> None:
    """One overlay set, two launchers: `VALID_OVERLAYS` is dc.sh's case arms."""
    taskfile = COMPOSE_TASKFILE.read_text(encoding="utf-8")
    valid = re.search(r'VALID_OVERLAYS="([^"]+)"', taskfile)
    assert valid, "deploy/compose/Taskfile.yml no longer declares VALID_OVERLAYS"
    assert set(valid.group(1).split()) == set(dc_sh_overlays())


def test_operator_facing_overlay_lists_are_current() -> None:
    """What the header comment and the `desc:` lines tell an operator to type exists."""
    accepted = dc_sh_overlays()
    header = _HEADER_RE.search(COMPOSE_TASKFILE.read_text(encoding="utf-8"))
    assert header, "deploy/compose/Taskfile.yml no longer documents SERVICES in its header"
    assert not _unknown(header.group(1), accepted), header.group(0)

    described = 0
    for taskfile, prefix in ((ROOT_TASKFILE, ""), (COMPOSE_TASKFILE, "compose:")):
        for task, spec in _tasks(taskfile).items():
            desc = spec.get("desc")
            if not isinstance(desc, str):
                continue
            for match in _SERVICES_ASSIGNMENT_RE.finditer(desc):
                described += 1
                assert not _unknown(match.group(1), accepted), (
                    f"task {prefix}{task}: desc names overlays dc.sh rejects: "
                    f"{sorted(_unknown(match.group(1), accepted))}"
                )
    assert described, "no task desc: documents a SERVICES= choice any more"
