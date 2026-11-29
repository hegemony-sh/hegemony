# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Hybrid post-quantum TLS.

``scripts/check-pq-tls.py`` makes the real handshakes with Docker: CI's
pq-tls-proxy job against the HTTPS overlay's Caddy, and ci-heavy.yml's weekly
image scan against the Python images' clients. These tests hold the pieces it
relies on in place.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKER = REPO_ROOT / "scripts" / "check-pq-tls.py"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_HEAVY = REPO_ROOT / ".github" / "workflows" / "ci-heavy.yml"


def _checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_pq_tls", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_https_overlay_runs_a_caddy_that_offers_the_hybrid_group() -> None:
    """Caddy 2.10 is the first built with a Go that offers X25519MLKEM768.

    Caddy 2.9 offers only the pre-standard Kyber draft, which browsers no
    longer send, so they fell back to X25519 alone.
    """
    image = _checker().proxy_image()

    match = re.fullmatch(r"caddy:2\.(\d+)(?:\.\d+)?-alpine", image)
    assert match, image
    assert int(match.group(1)) >= 10


def test_the_curl_that_checks_it_is_the_ui_images_nginx_base() -> None:
    image = _checker().curl_image()

    assert image.startswith("nginx:alpine@sha256:")


def test_the_strict_server_accepts_only_the_hybrid_group() -> None:
    caddyfile = _checker().STRICT_CADDYFILE

    [curves] = re.findall(r"^\t\tcurves (.+)$", caddyfile, re.MULTILINE)
    assert curves == "x25519mlkem768"


def test_ci_checks_the_https_overlay() -> None:
    ci = CI.read_text(encoding="utf-8")
    job = re.split(r"\n  [a-z][\w-]*:\n", ci.split("\n  pq-tls-proxy:\n", 1)[1], maxsplit=1)[0]

    assert "run: python3 scripts/check-pq-tls.py --proxy" in job
    assert "needs.changes.outputs.pq_tls == 'true'" in job
    for path in (
        "deploy/compose/docker-compose.https.yml",
        "deploy/compose/https/Caddyfile",
        "deploy/compose/Dockerfile.ui.prod",
        "scripts/check-pq-tls.py",
    ):
        assert (
            f"              - '{path}'"
            in ci.split("            pq_tls:\n", 1)[1].split(":\n", 1)[0]
        )


def test_the_weekly_image_scan_checks_every_python_image_it_builds() -> None:
    heavy = CI_HEAVY.read_text(encoding="utf-8")
    scan = heavy.split("\n  docker-scan:\n", 1)[1]
    built = {
        tag
        for dockerfile, tag in re.findall(
            r"file: deploy/compose/(Dockerfile\.\w+)\n(?:          .*\n)*?          tags: (\S+)",
            scan,
        )
        if dockerfile in {"Dockerfile.api", "Dockerfile.worker", "Dockerfile.scheduler"}
    }

    checked = set(re.findall(r"--client-image (\S+)", scan))
    assert built == {"hegemony-api:test", "hegemony-worker:test", "hegemony-scheduler:test"}
    assert checked == built
