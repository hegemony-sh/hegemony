# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Template and secret reference resolution for Hegemony.

This module provides utilities for resolving secret references, global
variables, and Jinja template expressions used in flow configurations and
step parameters.  Secret values are never stored in the database — only
references are persisted.

**Only Jinja template syntax is supported:**

- ``{{ secret('scheme://path/key') }}`` — dynamic backends (e.g. OpenBao)
- ``{{ vars.NAME }}`` — global variables
- ``{{ env('VAR_NAME') }}`` — environment variables (platform configuration only)
- ``{{ file('filename') }}`` — Docker secrets files (platform configuration only)

The resolver (``TemplateResolver``) is used by both API (for validation)
and Worker (for just-in-time resolution).
"""

from .filters import CUSTOM_FILTERS
from .parser import (
    RESERVED_SCHEMES,
    SecretLookupError,
    contains_jinja,
    env_file_refs_error,
    find_env_file_refs,
    find_secret_ref_schemes,
    is_jinja_expression,
    iter_jinja_blocks,
    jinja_expression_source,
    parse_secret_uri,
    uses_env_or_file,
)
from .resolver import (
    ENV_AND_FILE_REFUSED_MESSAGE,
    AttrNamespace,
    StepTemplateContext,
    TemplateResolver,
    build_loops_namespace,
    build_run_namespace,
    create_jinja_env,
    redact_secrets_in_dict,
    resolve_variables,
    secret_observer_suppressed,
    set_secret_observer,
    validate_org_secret_path,
    wrap_loops_namespace,
)
from .resolvers import (
    BaseResolver,
    EnvResolver,
    FileResolver,
)

__all__ = [
    # Jinja detection & secret URI parsing
    "RESERVED_SCHEMES",
    "is_jinja_expression",
    "jinja_expression_source",
    "iter_jinja_blocks",
    "contains_jinja",
    "find_secret_ref_schemes",
    "parse_secret_uri",
    "SecretLookupError",
    # env()/file() confinement
    "ENV_AND_FILE_REFUSED_MESSAGE",
    "env_file_refs_error",
    "find_env_file_refs",
    "uses_env_or_file",
    "CUSTOM_FILTERS",
    # Resolution
    "StepTemplateContext",
    "TemplateResolver",
    "AttrNamespace",
    "build_run_namespace",
    "build_loops_namespace",
    "resolve_variables",
    "wrap_loops_namespace",
    "create_jinja_env",
    "redact_secrets_in_dict",
    "secret_observer_suppressed",
    "set_secret_observer",
    "validate_org_secret_path",
    # Modular resolvers
    "BaseResolver",
    "EnvResolver",
    "FileResolver",
]
