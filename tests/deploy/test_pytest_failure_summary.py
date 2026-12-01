# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""scripts/pytest-failure-summary.py names failing tests without letting their output steer CI.

The script echoes test output as GitHub workflow commands, so an unescaped
newline in an assertion message would start a command of the test's choosing.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "pytest-failure-summary.py"

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest">
  <testcase classname="tests.api.test_runs.TestRuns" name="test_cancel" file="tests/api/test_runs.py" line="41">
    <failure message="AssertionError: lists differ">trace line 1
trace line 2</failure>
  </testcase>
  <testcase classname="tests.api.test_runs" name="test_ok" file="tests/api/test_runs.py" line="50"/>
  <testcase classname="tests.worker.test_ssh.TestConnect" name="test_retry[3]">
    <error message="failed on setup with &quot;OSError&quot;">setup trace</error>
  </testcase>
  <testcase classname="" name="tests.core.test_broken">
    <error message="collection failure">ModuleNotFoundError: No module named 'x'</error>
  </testcase>
</testsuite></testsuites>
"""


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pytest_failure_summary", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered first: @dataclass looks its own module up while it is created.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_failures_and_errors_are_named_with_file_class_and_line(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(JUNIT, encoding="utf-8")
    failures = _load().read_failures(junit)
    assert [(f.test_id, f.file, f.line, f.kind) for f in failures] == [
        ("tests/api/test_runs.py::TestRuns::test_cancel", "tests/api/test_runs.py", 42, "failure"),
        # No file or line attribute (the xunit2 default): the path comes from the classname.
        (
            "tests/worker/test_ssh.py::TestConnect::test_retry[3]",
            "tests/worker/test_ssh.py",
            None,
            "error",
        ),
        # A module that failed to import: no classname, its dotted path in name.
        ("tests/core/test_broken.py", "tests/core/test_broken.py", None, "error"),
    ]


def test_a_truncated_report_is_explained_not_raised(tmp_path: Path, capsys) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text("<testsuites><testsuite", encoding="utf-8")
    assert _load().main(["pytest-failure-summary.py", str(junit)]) == 0
    assert "Could not read the JUnit report" in capsys.readouterr().out


def test_annotation_cannot_be_broken_out_of() -> None:
    module = _load()
    failure = module.Failure(
        test_id="tests/api/test_runs.py::TestRuns::test_cancel",
        file="tests/api/test_runs.py",
        line=42,
        kind="failure",
        message="100% off\n::warning::forged",
        detail="",
    )
    line = module.annotation(failure)
    assert "\n" not in line
    assert line.endswith("::100%25 off%0A::warning::forged")
    assert "title=tests/api/test_runs.py%3A%3ATestRuns%3A%3Atest_cancel" in line
