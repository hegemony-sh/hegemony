#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Check the security response headers the UI's nginx sends.

Two ways in:

    python3 scripts/check-ui-security-headers.py --url http://127.0.0.1:8080
    python3 scripts/check-ui-security-headers.py --image hegemony/ui:test

``--url`` checks a running server, by default as a container started with no
Keycloak issuer, no HSTS max-age and the full policy report-only; the options
below say otherwise. ``--image`` starts the image three times with Docker: with
none of them, with an issuer and HSTS, and with the full policy enforced, so the
check covers what ``apps/ui/security-headers.sh`` writes from the container's
environment.

Every path below goes through a different nginx location: the SPA fallback,
the static assets (which set a header of their own and must include the
security headers again), the health check, and a 404 nginx answers itself.

Stdlib only, so CI runs it without installing the project.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
import urllib.error
import urllib.request
from email.message import Message

#: Headers every response carries by default, with their exact values.
ENFORCED: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), hid=(), midi=()"
    ),
    "Content-Security-Policy": "frame-ancestors 'self'; base-uri 'self'; object-src 'none'",
}

#: Directives the full policy must carry, whatever the environment.
FULL_POLICY_DIRECTIVES = (
    "default-src 'self'",
    "script-src 'self'",
    "object-src 'none'",
    "frame-ancestors 'self'",
)

#: Paths to request, with the status nginx answers them with.
PATHS: dict[str, int] = {
    "/": 200,
    "/runs/some-run": 200,
    "/brand/favicon.ico": 200,
    "/nginx-health": 200,
    "/api/registry/token": 404,
}

#: What the second and third containers of an ``--image`` run are given.
SAMPLE_ISSUER = "https://keycloak.example.test:5444/realms/hegemony"
SAMPLE_HSTS_MAX_AGE = "31536000"


def _fetch(url: str) -> tuple[int, Message]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 - local URL
            return response.status, response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.headers


def check(
    base_url: str,
    *,
    issuer: str | None = None,
    hsts_max_age: str | None = None,
    csp_enforced: bool = False,
) -> list[str]:
    """Return what is wrong with the headers ``base_url`` sends; empty when nothing is."""
    # Enforcing, the full policy takes the limited one's header and no
    # report-only header is sent.
    full_name = "Content-Security-Policy" if csp_enforced else "Content-Security-Policy-Report-Only"
    problems: list[str] = []
    for path, expected_status in PATHS.items():
        status, headers = _fetch(base_url.rstrip("/") + path)
        if status != expected_status:
            problems.append(f"{path}: status {status}, expected {expected_status}")
        for name, value in ENFORCED.items():
            if name == full_name:
                continue
            sent = headers.get_all(name) or []
            if sent != [value]:
                problems.append(f"{path}: {name} is {sent!r}, expected [{value!r}]")
        if csp_enforced and headers.get_all("Content-Security-Policy-Report-Only"):
            problems.append(
                f"{path}: Content-Security-Policy-Report-Only sent beside the enforced policy"
            )
        policies = headers.get_all(full_name) or []
        if len(policies) != 1:
            problems.append(f"{path}: {len(policies)} {full_name} headers, expected 1")
        else:
            policy = policies[0]
            for directive in FULL_POLICY_DIRECTIVES:
                if directive not in policy:
                    problems.append(f"{path}: {full_name} lacks {directive!r}")
            keycloak = f"{issuer.rstrip('/')}/" if issuer else None
            for directive in ("connect-src", "frame-src"):
                expected = f"{directive} 'self' {keycloak};" if keycloak else f"{directive} 'self';"
                if expected not in policy:
                    problems.append(f"{path}: {full_name} lacks {expected!r}")
        hsts = headers.get_all("Strict-Transport-Security") or []
        expected_hsts = [f"max-age={hsts_max_age}"] if hsts_max_age else []
        if hsts != expected_hsts:
            problems.append(
                f"{path}: Strict-Transport-Security is {hsts!r}, expected {expected_hsts!r}"
            )
    return problems


def _wait_until_serving(base_url: str, deadline: float) -> None:
    while True:
        try:
            _fetch(base_url + "/nginx-health")
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def _check_image(
    image: str, *, issuer: str | None, hsts_max_age: str | None, csp_enforced: bool
) -> list[str]:
    env: list[str] = []
    if issuer:
        env += ["-e", f"HEGEMONY_KEYCLOAK_PUBLIC_ISSUER={issuer}"]
    if hsts_max_age:
        env += ["-e", f"HEGEMONY_UI_HSTS_MAX_AGE={hsts_max_age}"]
    if csp_enforced:
        env += ["-e", "HEGEMONY_UI_CSP_ENFORCE=true"]
    container = subprocess.run(
        ["docker", "run", "-d", "--rm", "-p", "127.0.0.1::80", *env, image],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    try:
        port = (
            subprocess.run(
                ["docker", "port", container, "80/tcp"],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.split()[0]
            .rsplit(":", 1)[1]
        )
        base_url = f"http://127.0.0.1:{port}"
        _wait_until_serving(base_url, time.monotonic() + 30)
        return check(base_url, issuer=issuer, hsts_max_age=hsts_max_age, csp_enforced=csp_enforced)
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=False, capture_output=True)


def main() -> int:
    """Check a running server or an image; return the exit status."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--url", help="base URL of a running UI server")
    target.add_argument("--image", help="UI image to start with Docker (three times)")
    parser.add_argument("--issuer", help="with --url: the Keycloak issuer the server was given")
    parser.add_argument("--hsts-max-age", help="with --url: the HSTS max-age the server was given")
    parser.add_argument(
        "--csp-enforced",
        action="store_true",
        help="with --url: the server was given HEGEMONY_UI_CSP_ENFORCE=true",
    )
    args = parser.parse_args()

    if args.url:
        runs = {
            args.url: check(
                args.url,
                issuer=args.issuer,
                hsts_max_age=args.hsts_max_age,
                csp_enforced=args.csp_enforced,
            )
        }
    else:
        runs = {
            f"{args.image} (defaults)": _check_image(
                args.image, issuer=None, hsts_max_age=None, csp_enforced=False
            ),
            f"{args.image} (issuer and HSTS)": _check_image(
                args.image,
                issuer=SAMPLE_ISSUER,
                hsts_max_age=SAMPLE_HSTS_MAX_AGE,
                csp_enforced=False,
            ),
            f"{args.image} (full policy enforced)": _check_image(
                args.image, issuer=SAMPLE_ISSUER, hsts_max_age=None, csp_enforced=True
            ),
        }

    failed = False
    for name, problems in runs.items():
        if problems:
            failed = True
            print(f"✗ {name}:")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print(f"✓ {name}: every response carries the security headers")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
