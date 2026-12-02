# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz the harnesses for a bounded time, minimize their corpora, and replay them.

For each target (every ``fuzz/*_fuzzer.py``, or those named with
``--target``): write the seeds into ``build/fuzz-corpus/<target>``, fuzz for
``--seconds`` (crash reproducers land in ``build/fuzz-crashes/<target>``),
merge the corpus down to the inputs that add coverage, then replay the
corpus and the seeds once more, under ``coverage`` when fuzzing, with the
report in ``build/fuzz-coverage``.

``--seconds 0`` skips fuzzing and only replays: the seed corpus as a
regression suite, which is what pull requests run (``task fuzz:replay``).
Exits nonzero when any target crashed or any corpus input failed; a failed
target's corpus is left as it was, so a shared cache is only ever saved from
a successful run.
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from seed_corpus import seed_corpus

FUZZ_DIR = Path(__file__).resolve().parent
CORPUS_ROOT = Path("build/fuzz-corpus")
CRASH_ROOT = Path("build/fuzz-crashes")
REPORTS = Path("build/fuzz-coverage")
#: libFuzzer options of every run: input size, a hang, and a memory blow-up.
OPTIONS = ["-max_len=16384", "-timeout=10", "-rss_limit_mb=2048"]
#: The code each target is about, for its coverage report.
COVERAGE_SOURCES = {
    "egress_rule_fuzzer": ["packages.core.egress"],
    "flow_yaml_fuzzer": ["apps.api.services.flow_yaml_edit"],
    "oci_archive_fuzzer": ["hegemony_registry.services.oci_archive"],
    "path_safety_fuzzer": ["apps.api.services.sync._shared.path_safety"],
    "regex_safety_fuzzer": ["apps.api.services.flow_interface.validation"],
    "sandbox_template_fuzzer": [
        "packages.core.templates.sandbox",
        "packages.core.templates.filters",
    ],
    "yaml_bounded_fuzzer": ["apps.api.services.sync._shared.yaml_safe"],
}


def _fuzz(harness: Path, corpus: Path, crashes: Path, seconds: int) -> bool:
    """Fuzz, then keep only the inputs that add coverage. True when both succeed."""
    command = [sys.executable, str(harness)]
    options = [*OPTIONS, f"-artifact_prefix={crashes}/"]
    result = subprocess.run(
        [*command, str(corpus), *options, f"-max_total_time={seconds}", "-print_final_stats=1"],
        check=False,
    )
    ok = result.returncode == 0
    minimized = corpus.with_name(corpus.name + ".minimized")
    shutil.rmtree(minimized, ignore_errors=True)
    minimized.mkdir()
    result = subprocess.run([*command, "-merge=1", str(minimized), str(corpus), *options])
    if ok and result.returncode == 0 and any(minimized.iterdir()):
        shutil.rmtree(corpus)
        minimized.rename(corpus)
        return True
    shutil.rmtree(minimized)
    return False


def _replay(harness: Path, corpus: Path, coverage: bool) -> bool:
    replay = [str(FUZZ_DIR / "replay_corpus.py"), str(harness), str(corpus)]
    if not coverage:
        return subprocess.run([sys.executable, *replay], check=False).returncode == 0
    sources = ",".join(COVERAGE_SOURCES.get(harness.stem, []))
    command = [sys.executable, "-m", "coverage", "run", "--branch", f"--source={sources}"]
    env = {**os.environ, "COVERAGE_FILE": str(REPORTS / f".coverage.{harness.stem}")}
    return subprocess.run([*command, *replay], env=env, check=False).returncode == 0


def _report() -> None:
    env = {**os.environ, "COVERAGE_FILE": str(REPORTS / ".coverage")}
    for arguments in (
        ["combine", "--keep", str(REPORTS)],
        # The test suite's fail_under (pyproject.toml) is not a fuzzing target.
        ["report", "--show-missing", "--fail-under=0"],
        ["html", "-d", str(REPORTS / "html"), "--fail-under=0"],
        ["json", "-o", str(REPORTS / "coverage.json"), "--fail-under=0"],
    ):
        subprocess.run([sys.executable, "-m", "coverage", *arguments], env=env, check=True)


def main() -> int:
    """Run the campaign; the exit status is nonzero when any target failed."""
    targets = sorted(path.stem for path in FUZZ_DIR.glob("*_fuzzer.py"))
    parser = argparse.ArgumentParser(description="Fuzz the harnesses, then replay their corpora.")
    parser.add_argument("--target", action="append", choices=targets, help="default: all")
    parser.add_argument("--seconds", type=int, default=600, help="per target; 0 only replays")
    parser.add_argument(
        "--coverage",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="replay under coverage (default: when fuzzing)",
    )
    args = parser.parse_args()
    if args.seconds < 0:
        parser.error("--seconds must be nonnegative")
    coverage = args.seconds > 0 if args.coverage is None else args.coverage
    if coverage:
        shutil.rmtree(REPORTS, ignore_errors=True)
        REPORTS.mkdir(parents=True)
    failed: list[str] = []
    for target in args.target or targets:
        harness = FUZZ_DIR / f"{target}.py"
        corpus = CORPUS_ROOT / target
        crashes = CRASH_ROOT / target
        crashes.mkdir(parents=True, exist_ok=True)
        seed_corpus(CORPUS_ROOT)
        if args.seconds and not _fuzz(harness, corpus, crashes, args.seconds):
            failed.append(f"{target} (fuzzing)")
        # Minimizing keeps coverage, not every case worth keeping: put the
        # seeds back so each replay still runs all of them.
        seed_corpus(CORPUS_ROOT)
        if not _replay(harness, corpus, coverage):
            failed.append(f"{target} (replay)")
    if coverage:
        _report()
    for failure in failed:
        print(f"FAILED: {failure}", file=sys.stderr)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
