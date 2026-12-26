# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The UI's security response headers.

``apps/ui/security-headers.sh`` writes them at container start from the
environment; ``apps/ui/nginx.conf`` includes the file at server level and again
in every location that adds a header of its own; the HTTPS overlay's Caddy adds
the enforced ones for an upstream that sends none. The last test serves the real
``nginx.conf`` with a local nginx when one is installed; CI's ui-image-headers
job checks the built image the same way
(``scripts/check-ui-security-headers.py --image``).
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "apps" / "ui" / "security-headers.sh"
NGINX_CONF = REPO_ROOT / "apps" / "ui" / "nginx.conf"
CHECKER = REPO_ROOT / "scripts" / "check-ui-security-headers.py"
SNIPPET = "/etc/nginx/snippets/security-headers.conf"
ISSUER = "https://keycloak.example.test:5444/realms/hegemony"


def _checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_ui_security_headers", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(tmp_path: Path, **env: str) -> tuple[str, str]:
    """Run the script with only ``env`` set; return the file it wrote and its stderr."""
    out = tmp_path / "snippets" / "security-headers.conf"
    result = subprocess.run(
        ["sh", str(SCRIPT)],
        env={"PATH": os.environ["PATH"], "HEGEMONY_SECURITY_HEADERS_FILE": str(out), **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return out.read_text(encoding="utf-8"), result.stderr


def _headers(snippet: str) -> dict[str, list[str]]:
    headers: dict[str, list[str]] = {}
    for name, value in re.findall(r'^add_header (\S+) "(.*)" always;$', snippet, re.MULTILINE):
        headers.setdefault(name, []).append(value)
    return headers


def test_the_defaults_send_every_header_but_hsts(tmp_path: Path) -> None:
    headers = _headers(_render(tmp_path)[0])

    for name, value in _checker().ENFORCED.items():
        assert headers[name] == [value]
    [report_only] = headers["Content-Security-Policy-Report-Only"]
    assert "connect-src 'self';" in report_only
    assert "frame-src 'self';" in report_only
    assert "Strict-Transport-Security" not in headers


def test_the_report_only_policy_names_the_public_issuer(tmp_path: Path) -> None:
    snippet, _ = _render(
        tmp_path,
        HEGEMONY_KEYCLOAK_PUBLIC_ISSUER=ISSUER + "/",
        HEGEMONY_KEYCLOAK_ISSUER="http://keycloak:8081/realms/hegemony",
    )

    [report_only] = _headers(snippet)["Content-Security-Policy-Report-Only"]
    # A trailing slash makes the realm path a prefix, so its token and
    # discovery URLs match.
    assert f"connect-src 'self' {ISSUER}/;" in report_only
    assert f"frame-src 'self' {ISSUER}/;" in report_only
    assert "keycloak:8081" not in report_only


def test_without_a_public_issuer_the_policy_names_the_api_one(tmp_path: Path) -> None:
    snippet, _ = _render(tmp_path, HEGEMONY_KEYCLOAK_ISSUER=ISSUER)

    [report_only] = _headers(snippet)["Content-Security-Policy-Report-Only"]
    assert f"connect-src 'self' {ISSUER}/;" in report_only


@pytest.mark.parametrize(
    "issuer",
    [
        'https://keycloak.example.test/realms/x" always; add_header X-Evil "1',
        "https://keycloak.example.test/realms/x; script-src *",
        "keycloak.example.test/realms/hegemony",
    ],
)
def test_an_issuer_that_is_not_a_plain_url_is_left_out(tmp_path: Path, issuer: str) -> None:
    snippet, stderr = _render(tmp_path, HEGEMONY_KEYCLOAK_PUBLIC_ISSUER=issuer)

    headers = _headers(snippet)
    [report_only] = headers["Content-Security-Policy-Report-Only"]
    assert "keycloak.example.test" not in snippet
    assert "connect-src 'self';" in report_only
    assert "X-Evil" not in snippet
    assert "left out" in stderr
    assert headers["X-Content-Type-Options"] == ["nosniff"]


def test_warnings_are_json_lines_with_a_level(tmp_path: Path) -> None:
    """The script's warnings reach the container log as the rest of the stack
    writes it (packages/core/logging_setup.py), so the log shipper reads the
    level; an environment value in the message cannot break the line."""
    import json

    issuer = 'https://a"b\\c\nd'
    _, stderr = _render(
        tmp_path, HEGEMONY_KEYCLOAK_PUBLIC_ISSUER=issuer, HEGEMONY_UI_HSTS_MAX_AGE="1y"
    )
    lines = [json.loads(line) for line in stderr.splitlines()]
    assert [line["level"] for line in lines] == ["WARNING", "WARNING"]
    assert {line["logger"] for line in lines} == {"hegemony.ui.security_headers"}
    assert 'https://a"b\\c d' in lines[0]["msg"]
    assert all({"ts", "level", "logger", "msg"} <= set(line) for line in lines)


def test_hsts_is_sent_only_with_a_number_of_seconds(tmp_path: Path) -> None:
    on, _ = _render(tmp_path, HEGEMONY_UI_HSTS_MAX_AGE="31536000")
    off, stderr = _render(tmp_path, HEGEMONY_UI_HSTS_MAX_AGE="1y")

    assert _headers(on)["Strict-Transport-Security"] == ["max-age=31536000"]
    assert "Strict-Transport-Security" not in _headers(off)
    assert "not a number of seconds" in stderr


def test_enforcing_sends_the_full_policy_in_place_of_both(tmp_path: Path) -> None:
    snippet, _ = _render(
        tmp_path, HEGEMONY_UI_CSP_ENFORCE="true", HEGEMONY_KEYCLOAK_PUBLIC_ISSUER=ISSUER
    )

    headers = _headers(snippet)
    [policy] = headers["Content-Security-Policy"]
    assert policy.startswith("default-src 'self';")
    assert f"connect-src 'self' {ISSUER}/;" in policy
    assert "Content-Security-Policy-Report-Only" not in headers


def test_anything_but_true_or_false_keeps_the_full_policy_report_only(tmp_path: Path) -> None:
    snippet, stderr = _render(tmp_path, HEGEMONY_UI_CSP_ENFORCE="yes")

    headers = _headers(snippet)
    assert headers["Content-Security-Policy"] == [_checker().ENFORCED["Content-Security-Policy"]]
    assert len(headers["Content-Security-Policy-Report-Only"]) == 1
    assert "neither true nor false" in stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write a read-only directory")
def test_a_file_it_cannot_write_keeps_the_build_time_headers(tmp_path: Path) -> None:
    """A read-only container keeps the defaults rather than failing to start."""
    built, _ = _render(tmp_path)
    snippets = tmp_path / "snippets"
    (snippets / "security-headers.conf").chmod(0o444)
    snippets.chmod(0o555)
    try:
        kept, stderr = _render(tmp_path, HEGEMONY_UI_CSP_ENFORCE="true")
    finally:
        snippets.chmod(0o755)

    assert kept == built
    assert "cannot write" in stderr


def _location_blocks(config: str) -> list[str]:
    return [block.split("\n    }", 1)[0] for block in config.split("\n    location ")[1:]]


def test_nginx_includes_the_headers_wherever_a_location_adds_its_own() -> None:
    """add_header is inherited into a location only when it sets none itself."""
    config = NGINX_CONF.read_text(encoding="utf-8")
    server_level = config.split("\n    location ", 1)[0]

    assert f"include {SNIPPET};" in server_level
    adding = [block for block in _location_blocks(config) if "add_header" in block]
    assert adding, "the static assets location sets Cache-Control"
    for block in adding:
        assert f"include {SNIPPET};" in block, block.splitlines()[0]


def test_the_https_proxy_fills_in_the_same_headers_and_no_hsts() -> None:
    """The HTTPS overlay's Caddy adds the enforced headers when the UI sends none."""
    caddyfile = (REPO_ROOT / "deploy" / "compose" / "https" / "Caddyfile").read_text(
        encoding="utf-8"
    )
    ui_site = caddyfile.split("\nhttps://", 2)[1]

    [block] = re.findall(r"\n\theader \{\n(.*?)\n\t\}", ui_site, re.DOTALL)
    # "?" sets a header only when the response lacks it.
    assert dict(re.findall(r'^\t\t\?(\S+) "(.*)"$', block, re.MULTILINE)) == _checker().ENFORCED
    config = [line for line in caddyfile.splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in config if "Strict-Transport-Security" in line]


def test_the_image_writes_the_headers_where_nginx_reads_them() -> None:
    dockerfile = (REPO_ROOT / "deploy" / "compose" / "Dockerfile.ui.prod").read_text(
        encoding="utf-8"
    )

    hook = "/docker-entrypoint.d/40-hegemony-security-headers.sh"
    assert f"COPY --chmod=0755 security-headers.sh {hook}" in dockerfile
    assert f"RUN {hook}" in dockerfile
    assert f'out="${{HEGEMONY_SECURITY_HEADERS_FILE:-{SNIPPET}}}"' in SCRIPT.read_text(
        encoding="utf-8"
    )


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx is not installed")
@pytest.mark.parametrize("csp_enforced", [False, True], ids=["report-only", "enforced"])
def test_nginx_serves_the_headers_on_every_kind_of_response(
    tmp_path: Path, csp_enforced: bool
) -> None:
    """The real nginx.conf, served by a local nginx, with the script's output."""
    _render(
        tmp_path,
        HEGEMONY_KEYCLOAK_PUBLIC_ISSUER=ISSUER,
        HEGEMONY_UI_HSTS_MAX_AGE="600",
        HEGEMONY_UI_CSP_ENFORCE=str(csp_enforced).lower(),
    )
    html = tmp_path / "html"
    (html / "brand").mkdir(parents=True)
    (html / "index.html").write_text("<!doctype html><title>ui</title>", encoding="utf-8")
    (html / "brand" / "favicon.ico").write_bytes(b"\0")
    port = _free_port()
    server = (
        NGINX_CONF.read_text(encoding="utf-8")
        .replace("listen 80;", f"listen 127.0.0.1:{port};")
        .replace("/usr/share/nginx/html", str(html))
        .replace(SNIPPET, str(tmp_path / "snippets" / "security-headers.conf"))
    )
    (tmp_path / "default.conf").write_text(server, encoding="utf-8")
    temp_paths = "\n".join(
        f"    {kind}_temp_path {tmp_path / kind};"
        for kind in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
    )
    (tmp_path / "nginx.conf").write_text(
        # One process, as the user running the test: a worker would switch to
        # nobody when that user is root, and could not read tmp_path.
        f"""master_process off;
pid {tmp_path / "nginx.pid"};
error_log {tmp_path / "error.log"};
events {{}}
http {{
    access_log off;
{temp_paths}
    types {{ text/html html; image/x-icon ico; }}
    include {tmp_path / "default.conf"};
}}
""",
        encoding="utf-8",
    )
    nginx = subprocess.Popen(
        [
            "nginx",
            "-p",
            str(tmp_path),
            "-e",
            str(tmp_path / "error.log"),
            "-c",
            str(tmp_path / "nginx.conf"),
            "-g",
            "daemon off;",
        ],
        stderr=subprocess.PIPE,
    )
    checker = _checker()
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                checker._fetch(base_url + "/nginx-health")
                break
            except OSError:
                assert nginx.poll() is None, nginx.stderr.read() if nginx.stderr else ""
                assert time.monotonic() < deadline, "nginx did not start"
                time.sleep(0.1)

        assert (
            checker.check(base_url, issuer=ISSUER, hsts_max_age="600", csp_enforced=csp_enforced)
            == []
        )
    finally:
        nginx.terminate()
        nginx.wait(timeout=10)
