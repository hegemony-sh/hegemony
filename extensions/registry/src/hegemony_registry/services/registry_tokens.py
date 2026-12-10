# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bearer tokens for the platform registry, signed by the API.

zot, the platform registry (the ``registry`` compose overlay), runs with
bearer authentication from the Docker token specification: a client that
asks for a repository without a token gets a 401 whose ``WWW-Authenticate``
header names the token endpoint (``GET /registry/token`` on this API), the
service name and the scope the request needs; the client fetches a token
there with its own credential and repeats the request with it. zot checks
the token's signature against the public key the API writes for it at
startup, and the token's ``access`` claim against the repository and action
of every request. Nothing sits between the client and zot.

This module is the token side of that: the signing key (derived from
``HEGEMONY_REGISTRY_TOKEN_KEY``, or that setting's own PEM key), the public
key file zot reads, the token itself, and the grant policy that says which
of the actions a step asks for it gets. The policy is the whole access
control of the registry, so it lives here, next to the token, and the route
and the CI round trip's stub both call it.

A step's credential is its run token (``hgm_run_…``, scope
``registry:step:<org slug>``, minted when the worker asks for a container
step's access, ``POST /internal/runs/{run_id}/step-access``). It may pull from its
organization's namespace (``orgs/<slug>/…``), from the shared organization's
and from ``global/…``, and push only into its organization's image cache,
``orgs/<slug>/<upstream host>/…``; nothing else, and never a delete. A step
that builds an image (``container.build``) gets the build scope,
``registry:build:<org slug>``: all of the above, plus push on the
organization's own image names, ``orgs/<slug>/<name>`` whose first segment
does not look like a host. The API's own Container Images pages sign
themselves tokens here too, for what they read and delete.

Run as a module (``python -m hegemony_registry.services.registry_tokens``) it prints
one short-lived token for an operator, the break-glass way to talk to zot by
hand; see docs/features/container-registries.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

logger = logging.getLogger(__name__)

#: The ``service`` zot is configured with, the token's audience, and the
#: value a client must ask the token endpoint for.
REGISTRY_SERVICE = "hegemony-registry"
#: The token's issuer claim (informational; zot checks the signature, not the name).
TOKEN_ISSUER = "hegemony-api"
#: How long a token lasts. The Docker daemon fetches a new one per scope when
#: this runs out; a long pull keeps working, the check is per request.
TOKEN_TTL_SECONDS = 300
#: The realm clients get in the Basic challenge of the token endpoint.
REGISTRY_REALM = "hegemony-registry"
#: Fewest characters a derivation secret may have (``openssl rand -hex 32`` gives 64).
MIN_KEY_SECRET_LENGTH = 32

STEP_SCOPE_PREFIX = "registry:step:"
#: The scope of a step that builds an image and pushes it under the
#: organization's own image names; a superset of the step scope.
BUILD_SCOPE_PREFIX = "registry:build:"
#: Every run-token scope the token endpoint takes as a registry credential.
REGISTRY_SCOPE_PREFIXES = (STEP_SCOPE_PREFIX, BUILD_SCOPE_PREFIX)
#: Repository namespaces: organizations live under ``orgs/<slug>``, the
#: platform's own images under ``global``.
ORG_NAMESPACE_ROOT = "orgs"
GLOBAL_NAMESPACE = "global"
#: The actions the token specification knows for a repository.
REPOSITORY_ACTIONS = ("pull", "push", "delete")

#: An OCI repository name: lowercase components separated by slashes.
_NAME_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_NAME_RE = re.compile(rf"^{_NAME_COMPONENT}(?:/{_NAME_COMPONENT})*$")

_HKDF_SALT = b"hegemony-registry"
_HKDF_INFO = b"registry token signing key"


# ---------------------------------------------------------------------------
# Names and the grant policy
# ---------------------------------------------------------------------------


def step_scope(slug: str) -> str:
    """The run-token scope of an organization's container steps."""
    return f"{STEP_SCOPE_PREFIX}{slug}"


def build_scope(slug: str) -> str:
    """The run-token scope of an organization's image-building steps."""
    return f"{BUILD_SCOPE_PREFIX}{slug}"


def is_registry_scope(scope: str) -> bool:
    """Whether a run token's scope makes it a registry credential (step or build)."""
    return scope.startswith(REGISTRY_SCOPE_PREFIXES)


def org_namespace(slug: str) -> str:
    """The repository prefix of an organization's images."""
    return f"{ORG_NAMESPACE_ROOT}/{slug}"


def looks_like_host(segment: str) -> bool:
    """Whether a path component is the host segment of a cache path.

    Copies live at ``orgs/<slug>/<host>/<repository>``. The host segment
    carries a dot (``docker.io``, ``registry.example.com_5000`` with its port
    after an underscore) or is ``localhost``, with or without such a port.
    Nothing else is one: a registry whose name has no dot and is not
    localhost is pulled from but never cached, so an underscore alone
    (``foo_bar``) does not make a cache path. The rule is what reserves the
    shape: an organization's or the global namespace's own image names never
    start with such a segment, and the import and build paths refuse them.
    """
    return "." in segment or segment == "localhost" or segment.startswith("localhost_")


@dataclass(frozen=True, slots=True)
class Access:
    """One entry of a token's ``access`` claim: a repository and actions on it.

    An empty ``name`` is what zot asks for on the paths outside the
    repository API (the catalog, its search extension): a token carrying
    it reads those. No step is ever granted it.
    """

    name: str
    actions: tuple[str, ...]
    type: str = "repository"

    def claim(self) -> dict[str, Any]:
        """The entry as it goes into the token's ``access`` claim."""
        return {"type": self.type, "name": self.name, "actions": list(self.actions)}


def parse_scope(value: str) -> Access | None:
    """``repository:<name>:<action>[,<action>]`` as a client asks for it, or None.

    Anything that is not a repository scope with a well-formed name (or the
    empty name of the catalog paths) and known actions is None: the client
    gets a token without it and zot refuses the request, which is the
    specification's answer to a scope the token server does not understand.
    """
    kind, separator, rest = value.strip().partition(":")
    if not separator or kind != "repository":
        return None
    name, separator, actions_part = rest.rpartition(":")
    if not separator:
        return None
    if name and not _NAME_RE.match(name):
        return None
    actions = tuple(dict.fromkeys(a for a in actions_part.split(",") if a))
    if not actions or any(action not in REPOSITORY_ACTIONS for action in actions):
        return None
    return Access(name=name, actions=actions)


def grant(scope: str, requested: Access, *, shared_slug: str | None) -> Access | None:
    """The part of ``requested`` a run token with ``scope`` gets, or None for nothing.

    Pulls are granted on the organization's own namespace, the shared
    organization's and the global one; pushes only under the organization's
    cache paths (``orgs/<slug>/<host>/…``), and for the build scope also on
    the organization's own image names (``orgs/<slug>/<name>``, a first
    segment that does not look like a host). A delete is an operator's job
    through the Container Images pages, never a step's, and no step writes to
    another organization or to ``global``. The catalog and extension paths
    (an empty name) are nobody's but the API's own.
    """
    if requested.type != "repository" or not requested.name:
        return None
    if scope.startswith(STEP_SCOPE_PREFIX):
        slug, builds = scope[len(STEP_SCOPE_PREFIX) :], False
    elif scope.startswith(BUILD_SCOPE_PREFIX):
        slug, builds = scope[len(BUILD_SCOPE_PREFIX) :], True
    else:
        return None
    if not slug:
        return None
    readable_roots = [f"{org_namespace(slug)}/", f"{GLOBAL_NAMESPACE}/"]
    if shared_slug and shared_slug != slug:
        readable_roots.append(f"{org_namespace(shared_slug)}/")
    readable = any(requested.name.startswith(root) for root in readable_roots)

    own = f"{org_namespace(slug)}/"
    writable = False
    if requested.name.startswith(own):
        first, separator, _rest = requested.name[len(own) :].partition("/")
        # A cache path: a host segment, then the upstream repository.
        writable = bool(separator) and looks_like_host(first)
        # A built image: the organization's own name, never the cache's shape.
        writable = writable or (builds and bool(first) and not looks_like_host(first))

    granted = tuple(
        action
        for action in requested.actions
        if (action == "pull" and readable) or (action == "push" and writable)
    )
    if not granted:
        return None
    return Access(name=requested.name, actions=granted)


# ---------------------------------------------------------------------------
# The signing key
# ---------------------------------------------------------------------------


class RegistryTokenKeyError(ValueError):
    """``HEGEMONY_REGISTRY_TOKEN_KEY`` is missing or unusable."""


def load_signing_key(secret: str) -> Ed25519PrivateKey:
    """The Ed25519 key behind ``HEGEMONY_REGISTRY_TOKEN_KEY``.

    The setting is either a PEM-encoded Ed25519 private key, or a secret
    string (``openssl rand -hex 32``) the key is derived from with HKDF, so
    an operator manages one random value as for every other shared secret
    and never handles key files. The derivation is fixed: the same secret
    gives the same key on every API instance and after every restart, which
    is what lets zot keep one public key.
    """
    value = secret.strip()
    if not value:
        raise RegistryTokenKeyError(
            "HEGEMONY_REGISTRY_TOKEN_KEY is required to turn the registry extension on: the "
            "API signs the registry's bearer tokens with it. Generate one with: "
            "openssl rand -hex 32. The worker does not need it."
        )
    if value.startswith("-----BEGIN"):
        try:
            key = serialization.load_pem_private_key(value.encode(), password=None)
        except (ValueError, TypeError) as exc:
            raise RegistryTokenKeyError(
                f"HEGEMONY_REGISTRY_TOKEN_KEY is not a readable PEM private key: {exc}"
            ) from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise RegistryTokenKeyError(
                "HEGEMONY_REGISTRY_TOKEN_KEY must be an Ed25519 private key when given as PEM "
                "(openssl genpkey -algorithm ed25519)."
            )
        return key
    if len(value) < MIN_KEY_SECRET_LENGTH:
        raise RegistryTokenKeyError(
            f"HEGEMONY_REGISTRY_TOKEN_KEY must be at least {MIN_KEY_SECRET_LENGTH} characters "
            "(openssl rand -hex 32), or a PEM-encoded Ed25519 private key."
        )
    seed = HKDF(algorithm=hashes.SHA256(), length=32, salt=_HKDF_SALT, info=_HKDF_INFO).derive(
        value.encode()
    )
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_key_pem(key: Ed25519PrivateKey) -> bytes:
    """The public half as PEM (SubjectPublicKeyInfo), which zot's ``cert`` setting reads."""
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def key_id(key: Ed25519PrivateKey) -> str:
    """A short fingerprint of the public key, for logs and the token header."""
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return hashlib.sha256(raw).hexdigest()[:16]


def write_public_key(key: Ed25519PrivateKey, path: str | Path) -> Path:
    """Write the public key where zot reads it, replacing the file atomically.

    The API does this at every startup, so a rotated secret reaches zot at
    its next restart (zot reads the file once, when it starts).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_bytes(public_key_pem(key))
    temporary.chmod(0o644)
    temporary.replace(target)
    return target


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


class TokenSigner:
    """Signs registry tokens with one key; the API holds one per key setting."""

    def __init__(self, key: Ed25519PrivateKey) -> None:
        self._key = key
        self.key_id = key_id(key)

    @property
    def key(self) -> Ed25519PrivateKey:
        """The private key, for writing its public half."""
        return self._key

    def public_key_pem(self) -> bytes:
        """The public half as PEM, what zot verifies with."""
        return public_key_pem(self._key)

    def issue(
        self,
        *,
        subject: str,
        access: list[Access] | tuple[Access, ...],
        ttl_seconds: int = TOKEN_TTL_SECONDS,
        now: datetime | None = None,
    ) -> tuple[str, datetime, datetime]:
        """A signed token; returns it with its issue and expiry times."""
        issued = (now or datetime.now(UTC)).replace(microsecond=0)
        expires = issued + timedelta(seconds=max(1, ttl_seconds))
        claims = {
            "iss": TOKEN_ISSUER,
            "sub": subject,
            "aud": REGISTRY_SERVICE,
            "iat": int(issued.timestamp()),
            # A little clock skew between the API and zot must not void a fresh token.
            "nbf": int(issued.timestamp()) - 30,
            "exp": int(expires.timestamp()),
            "jti": uuid.uuid4().hex,
            "access": [entry.claim() for entry in access],
        }
        token = jwt.encode(claims, self._key, algorithm="EdDSA", headers={"kid": self.key_id})
        return token, issued, expires

    def token_response(
        self, *, subject: str, access: list[Access] | tuple[Access, ...]
    ) -> dict[str, Any]:
        """The token endpoint's answer, as the token specification lays it out."""
        token, issued, expires = self.issue(subject=subject, access=access)
        return {
            "token": token,
            "access_token": token,
            "expires_in": int((expires - issued).total_seconds()),
            "issued_at": issued.isoformat().replace("+00:00", "Z"),
        }


def decode_token(token: str, public_pem: bytes) -> dict[str, Any]:
    """The claims of a token this API issued, verified; a test and operator aid."""
    return jwt.decode(
        token,
        public_pem,
        algorithms=["EdDSA"],
        audience=REGISTRY_SERVICE,
        options={"require": ["exp", "iat", "sub"]},
    )


_SIGNERS: dict[str, TokenSigner] = {}


def signer_for(secret: str) -> TokenSigner:
    """The signer for a key setting, built once per value."""
    signer = _SIGNERS.get(secret)
    if signer is None:
        signer = TokenSigner(load_signing_key(secret))
        _SIGNERS.clear()
        _SIGNERS[secret] = signer
    return signer


#: What the API's own pages sign themselves: the catalog and search paths
#: (an empty name), and a repository's manifests for deleting. zot derives
#: the action from the method on those paths too, and its search extension
#: is a POST, so the empty name carries push next to pull. The search answers
#: only for repositories the token also grants pull on by exact name, so a
#: search token adds those (``ZotClient._search_auth``).
API_SUBJECT = "hegemony-api"
CATALOG_ACCESS = Access(name="", actions=("pull", "push"))


def repository_access(name: str, *actions: str) -> Access:
    """An access entry for one repository."""
    return Access(name=name, actions=tuple(actions))


# ---------------------------------------------------------------------------
# Break-glass: one token from the command line
# ---------------------------------------------------------------------------


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hegemony_registry.services.registry_tokens",
        description=(
            "Print one short-lived bearer token for the platform registry, signed with "
            "HEGEMONY_REGISTRY_TOKEN_KEY from the environment. For an operator at the "
            "registry by hand (curl -H 'Authorization: Bearer …'); steps and the pages "
            "never need this."
        ),
    )
    parser.add_argument(
        "--scope",
        action="append",
        default=[],
        metavar="repository:<name>:<actions>",
        help=(
            "an access entry, repeatable; 'repository::pull' reads the catalog, "
            "'repository::push' the search extension (a POST), "
            "'repository:orgs/acme/x:pull,delete' a repository"
        ),
    )
    parser.add_argument(
        "--ttl", type=int, default=TOKEN_TTL_SECONDS, help="seconds the token lasts"
    )
    parser.add_argument("--subject", default="operator", help="the token's subject claim")
    parser.add_argument(
        "--public-key", action="store_true", help="print the public key PEM instead"
    )
    args = parser.parse_args(argv)
    try:
        signer = signer_for(os.environ.get("HEGEMONY_REGISTRY_TOKEN_KEY", ""))  # noqa: TID251 - operator CLI, same variable as the token_key setting
    except RegistryTokenKeyError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.public_key:
        sys.stdout.write(signer.public_key_pem().decode())
        return 0
    access: list[Access] = []
    for raw in args.scope:
        parsed = parse_scope(raw)
        if parsed is None:
            print(f"not a repository scope: {raw!r}", file=sys.stderr)
            return 2
        access.append(parsed)
    token, _issued, expires = signer.issue(
        subject=args.subject, access=access, ttl_seconds=args.ttl
    )
    print(token)
    print(
        json.dumps({"expires_at": expires.isoformat(), "access": [a.claim() for a in access]}),
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - a command, exercised by hand
    sys.exit(_main())
