# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Whether a caller signed in recently enough for a step-up action.

The RBAC middleware asks this for the routes the registry marks ``step_up``.
Configuration Exchange asks it too, for a bundle that makes the changes those
routes make, so an import cannot do without a fresh sign-in what the page
itself refuses without one.
"""

from __future__ import annotations

import time
from typing import Literal

from packages.core import get_settings

from .principal import Principal

#: Step-up authentication: the OAuth 2.0 error code that tells a client the
#: caller is known but signed in too long ago (RFC 9470), and the ``code`` the
#: response body carries for clients that cannot read the challenge header.
STEP_UP_ERROR = "insufficient_user_authentication"
STEP_UP_CODE = "step_up_required"
#: How far ahead of this clock a sign-in time may lie and still count: the
#: identity provider's clock can run a little fast. Anything later is not a
#: sign-in time at all (milliseconds for seconds, a mis-set mapper), and
#: taking it for "just now" would pass every check.
STEP_UP_CLOCK_SKEW_SECONDS = 60
#: How authenticated callers that cannot sign in again reach the API.
TOKEN_AUTH_METHODS = frozenset({"pat", "run_token"})

#: Why a sign-in is not fresh enough. ``no_principal`` and ``token`` cannot be
#: cured by signing in again (403); the others can (401 with a challenge).
StepUpRefusal = Literal["no_principal", "token", "no_auth_time", "future_auth_time", "stale"]


def step_up_refusal(principal: Principal | None, auth_method: str | None) -> StepUpRefusal | None:
    """Why ``principal`` may not take a step-up action now; None when it may.

    A person must have signed in within ``HEGEMONY_STEP_UP_MAX_AGE_SECONDS``
    (the token's ``auth_time``). A personal access token or a service account
    cannot sign in again, so it may only when ``HEGEMONY_STEP_UP_ALLOW_TOKENS``
    is set. A max age of 0 turns step-up off, and dev mode
    (``HEGEMONY_AUTH_DISABLED``) has no sign-in, so both pass.
    """
    settings = get_settings()
    if settings.step_up_max_age_seconds <= 0 or auth_method == "dev_bypass":
        return None
    if principal is None:
        return "no_principal"
    if auth_method in TOKEN_AUTH_METHODS or principal.is_service_account:
        return None if settings.step_up_allow_tokens else "token"
    if principal.auth_time is None:
        return "no_auth_time"
    age = time.time() - principal.auth_time
    if age < -STEP_UP_CLOCK_SKEW_SECONDS:
        return "future_auth_time"
    if age > settings.step_up_max_age_seconds:
        return "stale"
    return None


def step_up_challenge(max_age: int) -> str:
    """The ``WWW-Authenticate`` value that asks the client to sign in again."""
    return (
        f'Bearer error="{STEP_UP_ERROR}", '
        'error_description="A more recent authentication is required", '
        f'max_age="{max_age}"'
    )
