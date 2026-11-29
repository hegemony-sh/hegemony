#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Export the FastAPI OpenAPI schema without requiring live backing services."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))


def main() -> None:
    """Print deterministic OpenAPI JSON for checked-in contract artifacts."""
    os.environ["HEGEMONY_DATABASE_URL"] = "postgresql+asyncpg://x:x@localhost/x"
    os.environ["HEGEMONY_TEMPORAL_HOST"] = "localhost:7233"
    os.environ["HEGEMONY_AUTH_DISABLED"] = "true"
    # A placeholder: the committed contract is published as documentation, and
    # a development address would mislead its readers. A running instance
    # serves the URLs of its own Keycloak.
    os.environ["HEGEMONY_KEYCLOAK_PUBLIC_ISSUER"] = "https://keycloak.example.com/realms/hegemony"
    os.environ["OTEL_SDK_DISABLED"] = "true"

    # The platform's own contract: an extension is a package of its own, with
    # routes the platform does not own, so none is loaded here even when one is
    # installed (the registry extension is, in the development environment).
    # See docs/architecture/schema-enforcement.md.
    from packages.core.extensions import registry as extension_registry

    extension_registry._entry_points = lambda: []

    from apps.api.main import app

    print(json.dumps(app.openapi(), indent=4))


if __name__ == "__main__":
    main()
