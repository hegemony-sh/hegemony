# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's and the scheduler's own login to the API's internal routes.

Each kind of service has its own confidential Keycloak client
(``hegemony-worker``, ``hegemony-scheduler``). The process gets an access
token with the OAuth 2.0 client credentials grant and sends it as
``Authorization: Bearer``. The API tells the services apart by the client the
token was issued to (``apps/api/auth/service_identity.py``).

The token is cached and renewed at half its lifetime, on a background
thread, so a process asks Keycloak about once every few minutes and a caller
with a usable token never waits for it. If Keycloak cannot be reached when
the token is due for renewal, the current token is used for as long as it
is still valid, and a new login is tried at most every few seconds.

Synchronous on purpose: the callers build their headers in plain functions,
also from async code. Only a caller with no usable token at all (the first
call of a process) waits for the login.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Literal

import httpx

from .retry_after import MAX_RETRY_AFTER_SECONDS, rate_limit_wait
from .settings import get_settings

logger = logging.getLogger(__name__)

ServiceKind = Literal["worker", "scheduler"]

#: Seconds before the real expiry at which a cached token counts as expired.
_EXPIRY_MARGIN_SECONDS = 30
#: Seconds between login attempts after a failed one.
RETRY_SECONDS = 5.0
_TIMEOUT_SECONDS = 10.0

_lock = threading.Lock()


@dataclass(frozen=True)
class _Token:
    value: str
    client_id: str
    refresh_at: float
    expires_at: float


@dataclass
class _State:
    """This process's login state; every change happens under ``_lock``."""

    # None until the process says which service it is (set_service_kind):
    # a new process that imports this module never logs in as a worker by
    # accident.
    kind: ServiceKind | None = None
    cached: _Token | None = None
    # No login before this monotonic time, after a failed one.
    retry_at: float = 0.0
    # Whether the failure behind the current pause can pass (see ServiceLoginError).
    retry_transient: bool = True
    # A background renewal is under way (see _renew).
    renewing: bool = False
    # Bumped whenever the cached token is replaced or dropped: a background
    # renewal stores its token only if nothing changed while it logged in.
    generation: int = 0
    # When a 401 from the API last made this process drop its token and log in
    # again (monotonic time): at most one such login per RETRY_SECONDS.
    last_refusal_login: float = float("-inf")


_state = _State()


class ServiceAuth(httpx.Auth):
    """httpx authentication that puts this process's current token on each request.

    Give it to a client that outlives one token (a shared or step-long
    client): headers set when the client is built would keep a token after
    it expires, while this asks :func:`service_token` again for every
    request, which renews the token as it nears expiry.

    When the API refuses the token (401, for example after the realm's
    signing key was rotated), the token is dropped and the request is sent
    once more with a new one, if its body can be sent again (bytes, not a
    stream; a streamed request gets the 401, and the next request logs in).
    Such a re-login happens at most once per :data:`RETRY_SECONDS` per
    process: if the API keeps refusing new tokens (a client id, audience or
    issuer the API does not accept), a 401 in that window is returned as it
    is, without a login or a second send. A token another request has
    already replaced is retried with the newer one, at no login.

    A write's ``Idempotency-Key``, when its caller set one, goes out on the
    resend too. None is added: a 401 for a refused token comes from the
    API's RBAC layer, before the key is looked at, so the resend needs none.
    """

    def auth_flow(self, request: httpx.Request):  # noqa: D102 - httpx.Auth API
        token = service_token()
        _set_bearer(request, token)
        # Before sending: a streamed body is gone once sent.
        replayable = isinstance(request.stream, httpx.ByteStream)
        response = yield request
        if token is not None and response.status_code == 401:
            if replayable:
                newer = _token_after_refusal(token)
                if newer is not None:
                    _set_bearer(request, newer)
                    yield request
            else:
                # Not sent again, but the next request must not reuse the token.
                discard_refused_token(token)

    async def async_auth_flow(self, request: httpx.Request):  # noqa: D102 - httpx.Auth API
        # Always in a thread: a login is a blocking request, and even a cache
        # read can wait on the token lock while another thread logs in.
        token = await asyncio.to_thread(service_token)
        _set_bearer(request, token)
        # Before sending: a streamed body is gone once sent.
        replayable = isinstance(request.stream, httpx.ByteStream)
        response = yield request
        if token is not None and response.status_code == 401:
            if replayable:
                newer = await asyncio.to_thread(_token_after_refusal, token)
                if newer is not None:
                    _set_bearer(request, newer)
                    yield request
            else:
                # Not sent again, but the next request must not reuse the token.
                await asyncio.to_thread(discard_refused_token, token)


#: The header that names one internal write (apps/api/internal_idempotency.py).
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"


def _set_bearer(request: httpx.Request, token: str | None) -> None:
    if token:
        request.headers["Authorization"] = f"Bearer {token}"


def discard_refused_token(refused: str) -> bool:
    """Forget ``refused``, a token the API would not take; whether to send again.

    True when the request may be sent once more with :func:`service_token`:

    - another request already replaced the token: the newer one is used, at
      no login and outside the limit below;
    - the token was dropped, so the next call logs in. At most once per
      :data:`RETRY_SECONDS` per process, logged as a warning.

    False when such a re-login happened less than :data:`RETRY_SECONDS` ago:
    the API keeps refusing new tokens, so the 401 is the caller's answer and
    the token stays, without a login or a second send.
    """
    with _lock:
        cached = _state.cached
        if cached is None or cached.value != refused:
            # Replaced, or dropped by a request that is logging in now: the
            # login happens under the lock, so this one waits and shares it.
            return True
        now = time.monotonic()
        if now - _state.last_refusal_login < RETRY_SECONDS:
            return False
        _state.last_refusal_login = now
        _state.cached = None
        _state.generation += 1
        client_id = cached.client_id
    logger.warning(
        "The API refused this %s's login (Keycloak client %s); logging in again",
        _state.kind,
        client_id,
        extra={"action": "service_token_refused", "service": _state.kind},
    )
    return True


def _token_after_refusal(refused: str) -> str | None:
    """A token to send again in place of ``refused``, or None to return the 401 as it is."""
    if not discard_refused_token(refused):
        return None
    return service_token()


class ServiceLoginError(httpx.TransportError):
    """The service could not get a token. The message never holds the secret.

    An ``httpx.TransportError``, because the request it was for could not be
    made: code that treats a failed API call as best effort (``except
    httpx.HTTPError``) treats a failed login the same way.

    ``transient`` is True when trying again later can succeed (Keycloak
    unreachable or failing, the back-off after such a failure) and False when
    it cannot without a change of configuration (no secret, a refused client).
    Code that retries checks it before treating the error as transient.
    ``retry_after`` is how many seconds to wait before a new login can succeed,
    as far as known (0 when not), and at most ``MAX_RETRY_AFTER_SECONDS``.
    """

    def __init__(
        self, message: str, *, transient: bool = True, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.transient = transient
        self.retry_after = min(retry_after or 0.0, MAX_RETRY_AFTER_SECONDS)


def set_service_kind(kind: ServiceKind) -> None:
    """Name the kind of service this process is; required before the first login."""
    with _lock:
        if kind != _state.kind:
            _state.kind = kind
            _state.cached = None
            _state.generation += 1


def reset_service_token() -> None:
    """Forget the cached token (tests, and after a credential change)."""
    with _lock:
        _state.cached = None
        _state.generation += 1
        _state.last_refusal_login = float("-inf")
        _state.retry_at = 0.0
        _state.retry_transient = True
        _state.renewing = False


def _credentials() -> tuple[str, str, str]:
    """(client id, client secret, the secret's environment variable)."""
    settings = get_settings()
    if _state.kind == "scheduler":
        return (
            settings.scheduler_client_id,
            settings.scheduler_client_secret,
            "HEGEMONY_SCHEDULER_CLIENT_SECRET",
        )
    if _state.kind == "worker":
        return (
            settings.worker_client_id,
            settings.worker_client_secret,
            "HEGEMONY_WORKER_CLIENT_SECRET",
        )
    raise ServiceLoginError(
        "This process has not said which service it is (set_service_kind), "
        "so it cannot log in to call the API",
        transient=False,
    )


def token_endpoint() -> str:
    """The realm's token endpoint, at the internal issuer address."""
    return f"{get_settings().keycloak_issuer.rstrip('/')}/protocol/openid-connect/token"


def _login(client_id: str, secret: str) -> tuple[str, float]:
    """(access token, lifetime in seconds) from Keycloak's token endpoint."""
    try:
        # In the form body (client_secret_post), not in a Basic header:
        # Keycloak URL-decodes Basic credentials (RFC 6749, 2.3.1), so a "+"
        # from `openssl rand -base64` would arrive as a space.
        response = httpx.post(
            token_endpoint(),
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": secret,
            },
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise ServiceLoginError(f"Keycloak cannot be reached: {type(exc).__name__}") from exc
    if response.status_code != 200:
        error = ""
        try:
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("error"), str):
                error = f" ({body['error']})"
        except ValueError:
            # Not JSON (a proxy's error page, say): report the status alone.
            error = ""
        raise ServiceLoginError(
            f"Keycloak refused the login of client '{client_id}': "
            f"HTTP {response.status_code}{error}",
            # A 4xx is the credential (unknown client, wrong secret); a 5xx or a
            # rate limit is Keycloak's state, which can pass.
            transient=response.status_code >= 500 or response.status_code == 429,
            retry_after=rate_limit_wait(response),
        )
    try:
        body = response.json()
        token = body["access_token"]
        lifetime = float(body.get("expires_in", 300))
    except (ValueError, KeyError, TypeError) as exc:
        raise ServiceLoginError("Keycloak sent a token response without a token") from exc
    if not isinstance(token, str) or not token:
        raise ServiceLoginError("Keycloak sent a token response without a token")
    return token, lifetime


def _store(client_id: str, value: str, lifetime: float, now: float) -> None:
    """Cache a new token. Call with the lock held."""
    _state.retry_at = 0.0
    _state.retry_transient = True
    _state.generation += 1
    _state.cached = _Token(
        value=value,
        client_id=client_id,
        refresh_at=now + lifetime / 2,
        expires_at=now + max(lifetime - _EXPIRY_MARGIN_SECONDS, lifetime / 2),
    )


def _back_off(exc: ServiceLoginError) -> None:
    """Start the pause after a failed login. Call with the lock held.

    Measured from the end of the attempt, so a slow failure still leaves the
    whole pause, and remembering whether the failure can pass. A rate limit's
    ``Retry-After`` lengthens the pause, up to a cap: every call to the API
    fails while it lasts.
    """
    _state.retry_at = time.monotonic() + max(RETRY_SECONDS, exc.retry_after)
    _state.retry_transient = exc.transient


def _renew(client_id: str, secret: str, generation: int) -> None:
    """Get a new token while the current one is still valid (a background thread)."""
    try:
        value, lifetime = _login(client_id, secret)
    except ServiceLoginError as exc:
        with _lock:
            _back_off(exc)
            _state.renewing = False
        logger.warning(
            "Keycloak login renewal failed, keeping the current login: %s",
            exc,
            extra={"action": "service_token_renewal_failed", "service": _state.kind},
        )
        return
    with _lock:
        # A token stored or dropped while this login ran (a foreground login
        # after the API refused the old one) is newer: keep it.
        if _state.generation == generation:
            _store(client_id, value, lifetime, time.monotonic())
        _state.renewing = False


def _start_renewal(client_id: str, secret: str, generation: int) -> None:
    """Run :func:`_renew` off the caller's thread (tests run it in place)."""
    threading.Thread(
        target=_renew,
        args=(client_id, secret, generation),
        name="service-token-renewal",
        daemon=True,
    ).start()


def service_token() -> str | None:
    """This process's access token, or None when authentication is off.

    A token that is still valid is returned at once: past half its lifetime
    it is renewed on a background thread, so an async caller never waits
    on Keycloak while it has a usable token. Only without one (the first
    call, or after Keycloak was unreachable until the token expired) does
    the caller wait for the login.

    Raises :class:`ServiceLoginError` when no valid token can be had.
    """
    settings = get_settings()
    if settings.auth_disabled:
        return None
    client_id, secret, secret_env = _credentials()
    if not secret:
        raise ServiceLoginError(
            f"{secret_env} is not set: this {_state.kind} cannot log in to call the API",
            transient=False,
        )

    renew = False
    generation = 0
    with _lock:
        now = time.monotonic()
        cached = (
            _state.cached
            if _state.cached is not None and _state.cached.client_id == client_id
            else None
        )
        if cached is not None and now < cached.expires_at:
            if now >= cached.refresh_at and not _state.renewing and now >= _state.retry_at:
                _state.renewing = renew = True
                generation = _state.generation
            value = cached.value
        elif now < _state.retry_at:
            # The same kind as the failure that started the pause: a refused
            # credential stays final while the pause lasts.
            raise ServiceLoginError(
                "The last Keycloak login failed; retrying shortly",
                transient=_state.retry_transient,
                retry_after=_state.retry_at - now,
            )
        else:
            # No usable token: this caller waits for the login.
            try:
                login_value, lifetime = _login(client_id, secret)
            except ServiceLoginError as exc:
                _back_off(exc)
                raise
            _store(client_id, login_value, lifetime, time.monotonic())
            return login_value
    if renew:
        _start_renewal(client_id, secret, generation)
    return value
