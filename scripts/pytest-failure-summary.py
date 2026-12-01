#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Report a failed pytest run where people look first, not at the end of the log.

    python3 scripts/pytest-failure-summary.py "$RUNNER_TEMP/pytest-junit.xml"

The Python test job prints some twenty thousand lines; the one that says what
broke sits near the end of them, and the job's annotation says only "Process
completed with exit code 1". This reads the JUnit XML pytest wrote and puts
each failing test, with the first line of its error, in two places:

* an error annotation on the test file, which GitHub shows on the run page and
  in the pull request's changed files;
* a table in the job summary (``$GITHUB_STEP_SUMMARY``), with the error's last
  lines for the first failures.

Stdlib only, so it runs before anything is installed. It always exits 0: the
test step has already failed the job, and this only explains why.
"""

from __future__ import annotations

import os
import re
import sys
import xml.etree.ElementTree as ET  # Our own pytest's output, not untrusted input.
from dataclasses import dataclass
from pathlib import Path

# GitHub shows at most ten error annotations per step; more only adds noise.
MAX_ANNOTATIONS = 10
# The summary repeats the error text for the first few failures only, so a run
# where hundreds fail still yields a page someone can read.
MAX_DETAILS = 5
DETAIL_LINES = 30


@dataclass(frozen=True)
class Failure:
    """One failed or errored test, as the JUnit report records it."""

    test_id: str
    file: str
    line: int | None
    kind: str
    message: str
    detail: str


def _test_file(classname: str, file_attr: str | None) -> str:
    """Path of the test file, from the ``file`` attribute or the dotted classname."""
    if file_attr:
        return file_attr
    parts = classname.split(".")
    # tests.api.test_x.TestClass -> tests/api/test_x.py: drop trailing class
    # names, which start with an upper-case letter by pytest convention.
    while len(parts) > 1 and parts[-1][:1].isupper():
        parts.pop()
    return "/".join(parts) + ".py"


def read_failures(junit: Path) -> list[Failure]:
    """Every failure and error in the report, in report order."""
    failures: list[Failure] = []
    for case in ET.parse(junit).getroot().iter("testcase"):  # noqa: S314
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is None:
                continue
            classname = case.get("classname", "")
            name = case.get("name", "?")
            if classname:
                file = _test_file(classname, case.get("file"))
                # The classname is the module's dotted path plus any test classes.
                module = file.removesuffix(".py").replace("/", ".")
                classes = (
                    classname[len(module) + 1 :].split(".")
                    if classname.startswith(module + ".")
                    else []
                )
                test_id = "::".join([file, *classes, name])
            else:
                # A collection error (the module failed to import) has no
                # classname; its name is the module's dotted path.
                file = case.get("file") or name.replace(".", "/") + ".py"
                test_id = file
            line = case.get("line")
            message = (node.get("message") or "").strip() or (node.text or "").strip()
            failures.append(
                Failure(
                    test_id=test_id,
                    file=file,
                    # xunit1 lines are 0-based; the xunit2 default has none.
                    line=int(line) + 1 if line and line.isdigit() else None,
                    kind=kind,
                    message=message.splitlines()[0] if message else kind,
                    detail=(node.text or "").strip(),
                )
            )
    return failures


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def annotation(failure: Failure) -> str:
    """One ``::error`` workflow command, escaped so test output cannot break out of it."""
    props = [f"file={_escape_property(failure.file)}"]
    if failure.line is not None:
        props.append(f"line={failure.line}")
    props.append(f"title={_escape_property(failure.test_id)}")
    return f"::error {','.join(props)}::{_escape_data(failure.message[:500])}"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")[:300]


def summary(failures: list[Failure]) -> str:
    """The job-summary Markdown: a table of all failures, then the first ones' output."""
    lines = [f"### {len(failures)} Python test(s) failed", "", "| Test | Error |", "| --- | --- |"]
    lines += [f"| `{_cell(f.test_id)}` | {_cell(f.message)} |" for f in failures]
    for failure in failures[:MAX_DETAILS]:
        tail = "\n".join(failure.detail.splitlines()[-DETAIL_LINES:])
        # A fence longer than any run of backticks in the text cannot be closed early.
        fence = "`" * max(3, max(map(len, re.findall(r"`+", tail)), default=0) + 1)
        lines += [
            "",
            f"<details><summary><code>{_cell(failure.test_id)}</code></summary>",
            "",
            fence,
            tail,
            fence,
            "",
            "</details>",
        ]
    if len(failures) > MAX_DETAILS:
        lines += ["", f"The job log has the output of the other {len(failures) - MAX_DETAILS}."]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    """Annotate and summarize the report named on the command line; always 0."""
    if len(argv) != 2:
        print(f"usage: {argv[0]} JUNIT_XML", file=sys.stderr)
        return 0
    junit = Path(argv[1])
    if not junit.is_file():
        print(f"No JUnit report at {junit}: pytest stopped before writing one; read the job log.")
        return 0
    try:
        failures = read_failures(junit)
    except (ET.ParseError, OSError) as error:
        # A run killed mid-write leaves a truncated report.
        print(f"Could not read the JUnit report at {junit} ({error}); read the job log.")
        return 0
    if not failures:
        print(
            "The JUnit report lists no failed test; the step failed for another reason (see the job log)."
        )
        return 0
    for failure in failures[:MAX_ANNOTATIONS]:
        print(annotation(failure))
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    try:
        if step_summary:
            with open(step_summary, "a", encoding="utf-8") as out:
                out.write(summary(failures))
        else:
            print(summary(failures))
    except OSError as error:
        print(
            f"Could not write the job summary ({error}); the annotations above name the failures."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
