# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run tokens: the short-lived credential a run step holds for one resource.

A token (``hgm_run_…``) is minted for one step of one run with a ``scope``
naming what it may reach (``tf_state:<name>`` for a managed state,
``registry:step:<org slug>`` for the platform registry). This package owns
the tokens whatever their scope: minting, the stored digest, validation,
revocation, and a run's end (``end_run_access``, which shortens them, then
lets managed state end the run's holds). What a scope grants is decided by the
code that owns the scope.

Import from this package, not from its modules: ``tokens`` holds the token
lifecycle, ``grace`` how a run step is named and when a run's end stops its
tokens, ``run_end`` a run's end.
"""

from __future__ import annotations

from .grace import DEFAULT_GRACE_SECONDS, parse_run_step_ref, run_end_grace_passed, run_step_ref
from .run_end import end_run_access
from .tokens import (
    MAX_TTL_SECONDS,
    MIN_TTL_SECONDS,
    RUN_TOKEN_PREFIX,
    RunTokenPrincipal,
    RunTokenRefusal,
    limit_run_tokens,
    live_token_ids,
    lock_run_for_token,
    mint_run_token,
    revoke_run_token,
    run_token_refusal,
    validate_run_token,
)

__all__ = [
    "DEFAULT_GRACE_SECONDS",
    "MAX_TTL_SECONDS",
    "MIN_TTL_SECONDS",
    "RUN_TOKEN_PREFIX",
    "RunTokenPrincipal",
    "RunTokenRefusal",
    "end_run_access",
    "limit_run_tokens",
    "live_token_ids",
    "lock_run_for_token",
    "mint_run_token",
    "parse_run_step_ref",
    "revoke_run_token",
    "run_end_grace_passed",
    "run_step_ref",
    "run_token_refusal",
    "validate_run_token",
]
