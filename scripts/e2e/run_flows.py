# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run the flow end-to-end tests (tests/e2e) against a throwaway stack.

Starts the stack the load tests use (scripts/perf/stack.sh: the prod compose
file built from this checkout, the sandbox, the API on loopback, auth off)
under a Compose project of its own, runs ``tests/e2e`` against its API, and
removes the stack and its volumes, whatever the outcome. CI
(``ci-heavy.yml``, and ``ci.yml`` on pull requests that change the engine or
the plugin pins) and ``task test:e2e:flows`` both call this script.

    uv run python scripts/e2e/run_flows.py
    uv run python scripts/e2e/run_flows.py --keep          # leave the stack up
    uv run python scripts/e2e/run_flows.py --api-url http://127.0.0.1:18000
    uv run python scripts/e2e/run_flows.py -- -k approval  # arguments for pytest

``--api-url`` skips the stack and tests an API that is already running (the
monitor test then needs ``HEGEMONY_E2E_REACHABLE_IP``, an address the worker
reaches, and is skipped without it).

The stack.sh variables apply: ``HEGEMONY_PERF_IMAGE_TAG`` tests published
images of a release instead of building this checkout, and
``HEGEMONY_PERF_EXTRA_FILES`` adds compose files. The env file and, when a
test fails, the stack's logs are kept in ``HEGEMONY_E2E_DIR`` (default
``.e2e-flows``).
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
STACK = ROOT / "scripts" / "perf" / "stack.sh"
PROJECT = "hegemony-e2e-flows"
# The API's port inside the stack network, which the monitor test probes.
API_CONTAINER_PORT = "8000"


def free_port() -> int:
    """A loopback port nothing listens on right now."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stack(env: dict[str, str], *args: str, capture: bool = False) -> str:
    """Run stack.sh; return its output when ``capture`` is set."""
    result = subprocess.run(
        [str(STACK), *args],
        env=env,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return result.stdout or ""


def api_address(env: dict[str, str]) -> str:
    """The API container's address on the stack network."""
    container = stack(env, "compose", "ps", "-q", "api", capture=True).strip()
    address = subprocess.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
            container,
        ],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    ).stdout.split()
    if not address:
        raise SystemExit(f"the API container {container} has no address")
    return address[0]


def run_tests(test_env: dict[str, str], pytest_args: list[str]) -> int:
    """Run tests/e2e with ``test_env``; return pytest's exit status."""
    command = [sys.executable, "-m", "pytest", "tests/e2e", "-v", "-n", "4", *pytest_args]
    return subprocess.run(command, cwd=ROOT, env=test_env).returncode


def save_logs(env: dict[str, str], work_dir: Path) -> None:
    """Best effort: the API and worker logs of a failed run, beside the stack."""
    logs = work_dir / "compose-logs.txt"
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        with logs.open("w") as out:
            subprocess.run(
                [str(STACK), "logs", "--tail=500", "api", "worker"],
                env=env,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
    except OSError as exc:
        print(f"could not save the stack logs: {exc}", file=sys.stderr)
        return
    print(f"stack logs: {logs}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Start the stack (unless --api-url), run the tests, remove the stack."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-url", help="test this running API instead of starting a stack")
    parser.add_argument("--keep", action="store_true", help="leave the stack running")
    parser.add_argument("pytest_args", nargs="*", help="arguments for pytest, after --")
    args = parser.parse_args(argv)

    test_env = dict(os.environ)
    if args.api_url:
        test_env["HEGEMONY_E2E_API_URL"] = args.api_url
        return run_tests(test_env, args.pytest_args)

    work_dir = Path(os.environ.get("HEGEMONY_E2E_DIR", ROOT / ".e2e-flows")).resolve()
    port = free_port()
    env = dict(os.environ)
    env.update(
        {
            "HEGEMONY_PERF_PROJECT": PROJECT,
            "HEGEMONY_PERF_DIR": str(work_dir),
            "HEGEMONY_PERF_API_PORT": str(port),
            # One worker: every step and monitor runs where the tests expect.
            "HEGEMONY_PERF_WORKERS": "1",
        }
    )
    status = 1
    try:
        stack(env, "up")
        test_env.update(
            {
                "HEGEMONY_E2E_API_URL": f"http://127.0.0.1:{port}",
                "HEGEMONY_E2E_REACHABLE_IP": api_address(env),
                "HEGEMONY_E2E_REACHABLE_PORT": API_CONTAINER_PORT,
            }
        )
        status = run_tests(test_env, args.pytest_args)
    finally:
        try:
            if status != 0:
                save_logs(env, work_dir)
        finally:
            if args.keep:
                print(f"stack left running: API at http://127.0.0.1:{port}", file=sys.stderr)
            elif subprocess.run([str(STACK), "down"], env=env).returncode != 0:
                print("::error::could not remove the e2e stack", file=sys.stderr)
                status = status or 1
    return status


if __name__ == "__main__":
    sys.exit(main())
