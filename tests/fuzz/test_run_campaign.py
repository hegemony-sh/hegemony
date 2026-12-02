# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The fuzz campaign (``fuzz/run_campaign.py``) keeps a corpus it cannot replace safely.

The nightly workflow saves the corpus as a shared cache, so a run that crashed
or failed to merge must leave it as it was, and any failure must make the
exit status nonzero. libFuzzer and the replay are a recording fake: no
Atheris, no fuzzing.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

FUZZ_DIR = Path(__file__).resolve().parents[2] / "fuzz"


@pytest.fixture
def campaign(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    # The script imports its sibling seed_corpus as a top-level module.
    monkeypatch.syspath_prepend(str(FUZZ_DIR))
    spec = importlib.util.spec_from_file_location("run_campaign", FUZZ_DIR / "run_campaign.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class FakeFuzzer:
    """Answers the campaign's subprocesses with the exit status each stage is given.

    The merge writes one input into the directory it minimizes into, as
    libFuzzer does, unless ``merge_keeps_nothing``.
    """

    fuzz: int = 0
    merge: int = 0
    replay: int = 0
    merge_keeps_nothing: bool = False
    stages: list[str] = field(default_factory=list)

    def __call__(self, args: Sequence[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "-merge=1" in args:
            stage, status = "merge", self.merge
            if not self.merge_keeps_nothing:
                minimized = Path(args[args.index("-merge=1") + 1])
                (minimized / "kept").write_text("kept", encoding="utf-8")
        elif any(arg.endswith("replay_corpus.py") for arg in args):
            stage, status = "replay", self.replay
        else:
            stage, status = "fuzz", self.fuzz
        self.stages.append(stage)
        return subprocess.CompletedProcess(list(args), status)


def _corpus(tmp_path: Path) -> Path:
    corpus = tmp_path / "corpus" / "egress_rule_fuzzer"
    corpus.mkdir(parents=True)
    (corpus / "seed-a").write_text("a", encoding="utf-8")
    (corpus / "seed-b").write_text("b", encoding="utf-8")
    return corpus


def _fuzz(campaign: ModuleType, corpus: Path, tmp_path: Path) -> bool:
    harness = campaign.FUZZ_DIR / "egress_rule_fuzzer.py"
    return campaign._fuzz(harness, corpus, tmp_path / "crashes", 1)


def test_a_successful_run_replaces_the_corpus_with_the_minimized_one(
    campaign: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeFuzzer()
    monkeypatch.setattr(campaign.subprocess, "run", fake)
    corpus = _corpus(tmp_path)

    assert _fuzz(campaign, corpus, tmp_path) is True

    assert fake.stages == ["fuzz", "merge"]
    assert sorted(path.name for path in corpus.iterdir()) == ["kept"]
    assert sorted(path.name for path in corpus.parent.iterdir()) == [corpus.name]


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param({"fuzz": 1}, id="fuzzing crashed"),
        pytest.param({"merge": 1}, id="merge failed"),
        pytest.param({"merge_keeps_nothing": True}, id="merge kept nothing"),
    ],
)
def test_a_failed_run_keeps_the_corpus(
    campaign: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: dict[str, Any]
) -> None:
    monkeypatch.setattr(campaign.subprocess, "run", FakeFuzzer(**outcome))
    corpus = _corpus(tmp_path)

    assert _fuzz(campaign, corpus, tmp_path) is False

    assert sorted(path.name for path in corpus.iterdir()) == ["seed-a", "seed-b"]
    # The half-built minimized corpus is gone, so the next run starts clean.
    assert sorted(path.name for path in corpus.parent.iterdir()) == [corpus.name]


@pytest.mark.parametrize(
    ("outcome", "seconds", "failure"),
    [
        pytest.param({}, "0", None, id="replay passes"),
        pytest.param({"replay": 1}, "0", "(replay)", id="replay fails"),
        pytest.param({"fuzz": 1}, "1", "(fuzzing)", id="fuzzing crashes"),
    ],
)
def test_the_exit_status_reports_any_failure(
    campaign: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: dict[str, Any],
    seconds: str,
    failure: str | None,
) -> None:
    fake = FakeFuzzer(**outcome)
    monkeypatch.setattr(campaign.subprocess, "run", fake)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_campaign.py",
            "--target",
            "egress_rule_fuzzer",
            "--seconds",
            seconds,
            "--no-coverage",
        ],
    )

    status = campaign.main()

    assert fake.stages[-1] == "replay"  # a fuzzing failure still replays the seeds
    err = capsys.readouterr().err
    if failure is None:
        assert status == 0
        assert "FAILED" not in err
    else:
        assert status == 1
        assert f"FAILED: egress_rule_fuzzer {failure}" in err
