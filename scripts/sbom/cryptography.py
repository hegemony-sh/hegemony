# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The cryptography inventory: every algorithm, key and protocol Hegemony uses.

One source, two outputs, so they cannot disagree:

* ``sbom/hegemony-cryptography.cbom.json``, a CycloneDX 1.6 cryptography bill
  of materials (CBOM), written beside the other bills by
  ``scripts/generate-sbom.py``;
* ``docs/reference/cryptography.md``, written by ``scripts/generate-docs.py``.

It is written by hand, from reading the code and checking the running
products: no scanner finds a key's origin or a use's purpose. Each use names
the files that show it, and ``tests/deploy/test_cbom.py`` fails when one of
them no longer exists. Files in the plugin repositories carry the repository's
name.

What a component does by default (Keycloak's signing key, Caddy's certificate,
a library's TLS groups) is recorded as checked against that version; changing
the version means checking again.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from scripts.sbom import cyclonedx

OUTPUT_NAME = "hegemony-cryptography.cbom.json"
SLUG = "cryptography"

# How each algorithm stands against a large quantum computer.
HYBRID = "hybrid"
VULNERABLE = "vulnerable"
RESISTANT = "resistant"
NOT_SECURITY = "not-security"

QUANTUM_LABELS = {
    HYBRID: "Hybrid post-quantum",
    VULNERABLE: "Quantum-vulnerable",
    RESISTANT: "Quantum-resistant",
    NOT_SECURITY: "Not for security",
}


@dataclass(frozen=True)
class Algorithm:
    """One algorithm, at the parameters Hegemony uses it with."""

    ref: str
    name: str
    #: CycloneDX ``algorithmProperties.primitive``.
    primitive: str
    functions: tuple[str, ...]
    quantum: str
    #: Bits of security against a classical computer.
    classical_bits: int | None = None
    #: NIST post-quantum security category (0 when a quantum computer breaks it).
    nist_category: int | None = None
    parameter_set: str | None = None
    curve: str | None = None
    mode: str | None = None


@dataclass(frozen=True)
class Use:
    """One thing Hegemony protects with cryptography, or relies on for it."""

    ref: str
    area: str
    name: str
    purpose: str
    #: ``protocol``, or a CycloneDX related-crypto-material type.
    kind: str
    algorithms: tuple[str, ...]
    implementation: str
    locations: tuple[str, ...]
    key: str = ""
    #: For a protocol: the CycloneDX protocol type and versions.
    protocol: str | None = None
    version: str | None = None
    notes: tuple[str, ...] = field(default=())


ALGORITHMS: tuple[Algorithm, ...] = (
    Algorithm(
        "x25519mlkem768",
        "X25519MLKEM768",
        "kem",
        ("keygen", "encapsulate", "decapsulate"),
        HYBRID,
        classical_bits=128,
        nist_category=3,
        parameter_set="768",
        curve="x25519",
    ),
    Algorithm(
        "mlkem768x25519-sha256",
        "mlkem768x25519-sha256 (SSH)",
        "kem",
        ("keygen", "encapsulate", "decapsulate"),
        HYBRID,
        classical_bits=128,
        nist_category=3,
        parameter_set="768",
        curve="x25519",
    ),
    Algorithm(
        "x25519",
        "X25519",
        "key-agree",
        ("keygen", "keyderive"),
        VULNERABLE,
        classical_bits=128,
        nist_category=0,
        curve="x25519",
    ),
    Algorithm(
        "ecdh-nist",
        "ECDH over NIST P-256, P-384 and P-521",
        "key-agree",
        ("keygen", "keyderive"),
        VULNERABLE,
        nist_category=0,
        curve="secp256r1, secp384r1, secp521r1",
    ),
    Algorithm(
        "ffdh",
        "Finite-field Diffie-Hellman (groups 14 and 16)",
        "key-agree",
        ("keygen", "keyderive"),
        VULNERABLE,
        nist_category=0,
    ),
    Algorithm(
        "rsa-2048-sha256",
        "RSA 2048 with SHA-256 (RS256)",
        "signature",
        ("sign", "verify"),
        VULNERABLE,
        classical_bits=112,
        nist_category=0,
        parameter_set="2048",
    ),
    Algorithm(
        "rsa-sha256",
        "RSA with SHA-256 or SHA-512",
        "signature",
        ("sign", "verify"),
        VULNERABLE,
        nist_category=0,
    ),
    Algorithm(
        "ecdsa-p256-sha256",
        "ECDSA P-256 with SHA-256",
        "signature",
        ("sign", "verify"),
        VULNERABLE,
        classical_bits=128,
        nist_category=0,
        curve="secp256r1",
    ),
    Algorithm(
        "ecdsa-nist",
        "ECDSA over NIST P-256, P-384 and P-521",
        "signature",
        ("sign", "verify"),
        VULNERABLE,
        nist_category=0,
        curve="secp256r1, secp384r1, secp521r1",
    ),
    Algorithm(
        "ed25519",
        "Ed25519",
        "signature",
        ("sign", "verify"),
        VULNERABLE,
        classical_bits=128,
        nist_category=0,
        curve="Ed25519",
    ),
    Algorithm(
        "aes-256-gcm",
        "AES-256-GCM",
        "ae",
        ("encrypt", "decrypt"),
        RESISTANT,
        classical_bits=256,
        nist_category=5,
        parameter_set="256",
        mode="gcm",
    ),
    Algorithm(
        "aes-128-gcm",
        "AES-128-GCM",
        "ae",
        ("encrypt", "decrypt"),
        RESISTANT,
        classical_bits=128,
        nist_category=1,
        parameter_set="128",
        mode="gcm",
    ),
    Algorithm(
        "aes-ctr",
        "AES-128 and AES-256 in counter mode",
        "block-cipher",
        ("encrypt", "decrypt"),
        RESISTANT,
        mode="ctr",
    ),
    Algorithm(
        "chacha20-poly1305",
        "ChaCha20-Poly1305",
        "ae",
        ("encrypt", "decrypt"),
        RESISTANT,
        classical_bits=256,
        parameter_set="256",
    ),
    Algorithm(
        "hmac-sha256",
        "HMAC-SHA256",
        "mac",
        ("tag", "verify"),
        RESISTANT,
        classical_bits=256,
    ),
    Algorithm(
        "hmac-sha512",
        "HMAC-SHA512",
        "mac",
        ("tag", "verify"),
        RESISTANT,
        classical_bits=256,
    ),
    Algorithm(
        "hmac-sha1",
        "HMAC-SHA1",
        "mac",
        ("tag", "verify"),
        RESISTANT,
    ),
    Algorithm(
        "hkdf-sha256",
        "HKDF-SHA256",
        "kdf",
        ("keyderive",),
        RESISTANT,
        classical_bits=256,
    ),
    Algorithm(
        "argon2id",
        "Argon2id",
        "kdf",
        ("digest",),
        RESISTANT,
    ),
    Algorithm(
        "sha256",
        "SHA-256",
        "hash",
        ("digest",),
        RESISTANT,
        classical_bits=128,
        nist_category=2,
        parameter_set="256",
    ),
    Algorithm(
        "sha512",
        "SHA-512",
        "hash",
        ("digest",),
        RESISTANT,
        classical_bits=256,
        parameter_set="512",
    ),
    Algorithm(
        "md5",
        "MD5",
        "hash",
        ("digest",),
        NOT_SECURITY,
    ),
    Algorithm(
        "sha1",
        "SHA-1",
        "hash",
        ("digest",),
        NOT_SECURITY,
    ),
)

SIGN_IN = "Sign-in and access"
WEBHOOKS = "Webhooks"
AT_REST = "Data at rest"
NETWORK = "Network"
INTEGRITY = "Integrity and identifiers"
AREAS = (SIGN_IN, WEBHOOKS, AT_REST, NETWORK, INTEGRITY)

USES: tuple[Use, ...] = (
    # --- Sign-in and access -------------------------------------------------
    Use(
        "keycloak-access-tokens",
        SIGN_IN,
        "Access tokens",
        "Keycloak signs each access token; the API accepts only RS256 and checks "
        "it against the keys the realm publishes.",
        "signature",
        ("rsa-2048-sha256",),
        "Keycloak 26.8.4 signs; PyJWT 2.15 verifies",
        ("apps/api/auth/jwt_validator.py", "deploy/compose/keycloak/realm-export.json"),
        key="An RSA 2048 key Keycloak generates for the realm (Realm settings → Keys)",
    ),
    Use(
        "oidc-pkce",
        SIGN_IN,
        "Sign-in code exchange",
        "OpenID Connect with PKCE: the browser proves it started the sign-in "
        "with a SHA-256 hash of a one-time secret (S256).",
        "protocol",
        ("sha256",),
        "oidc-client-ts in the UI; keycloak-init requires S256 on the client",
        ("apps/ui/src/auth/AuthProvider.tsx", "deploy/compose/keycloak/keycloak-init.sh"),
        key="A random secret per sign-in, kept in the browser",
        protocol="other",
    ),
    Use(
        "keycloak-passwords",
        SIGN_IN,
        "Passwords",
        "Keycloak stores a hash of each password, never the password.",
        "password",
        ("argon2id",),
        "Keycloak 26.8.4 default: 5 passes, 7 MiB, 32-byte hash",
        ("deploy/compose/keycloak/realm-export.json",),
    ),
    Use(
        "keycloak-one-time-codes",
        SIGN_IN,
        "One-time codes",
        "Time-based one-time codes (TOTP, RFC 6238) for multi-factor "
        "authentication: 6 digits every 30 seconds.",
        "secret-key",
        ("hmac-sha1",),
        "Keycloak 26.8.4 default OTP policy",
        ("deploy/compose/keycloak/keycloak-init.sh",),
        key="A secret per user, made when the user sets up the authenticator app",
    ),
    Use(
        "personal-access-tokens",
        SIGN_IN,
        "Personal access tokens",
        "256 random bits. The database keeps only an HMAC-SHA256 of the token "
        "under a server-side pepper, so it can be checked but not read back.",
        "token",
        ("hmac-sha256",),
        "Python secrets and hmac",
        ("apps/api/services/api_tokens.py",),
        key="HEGEMONY_PAT_PEPPER, required in production; rotated with "
        "HEGEMONY_PAT_PEPPER_PREVIOUS",
    ),
    Use(
        "run-tokens",
        SIGN_IN,
        "Run and step tokens",
        "Short-lived tokens a running step uses for state and registry access: "
        "256 random bits, kept as HMAC-SHA256 like personal access tokens, "
        "valid at most 24 hours.",
        "token",
        ("hmac-sha256",),
        "Python secrets and hmac",
        ("apps/api/services/run_tokens/tokens.py",),
        key="HEGEMONY_PAT_PEPPER; while rotating, HEGEMONY_PAT_PEPPER_PREVIOUS too",
    ),
    Use(
        "service-client-credentials",
        SIGN_IN,
        "Service logins",
        "The worker and the scheduler each log in to Keycloak with their own "
        "client secret (client credentials grant) and call the API's internal "
        "routes with the access token they get; the API tells them apart by the client.",
        "shared-secret",
        (),
        "Keycloak 26.8.4 checks the secret; httpx sends it to the token endpoint",
        (
            "packages/core/service_auth.py",
            "apps/api/auth/service_identity.py",
            "deploy/compose/keycloak/keycloak-init.sh",
        ),
        key="HEGEMONY_WORKER_CLIENT_SECRET and HEGEMONY_SCHEDULER_CLIENT_SECRET",
    ),
    Use(
        "event-stream-tickets",
        SIGN_IN,
        "Event-stream tickets",
        "The browser trades its token for a ticket to open a live event "
        "stream: 256 random bits, single use, valid 5 minutes. In Valkey, a "
        "ticket's entry is named by an HKDF-SHA256 value derived from it, "
        "what it grants is encrypted with AES-256-GCM under a key derived "
        "from it, and the index of a user's tickets is named by a SHA-256 of "
        "the user's id.",
        "token",
        ("hkdf-sha256", "aes-256-gcm", "sha256"),
        "Python secrets and hashlib; cryptography 50 (HKDF, AESGCM)",
        ("apps/api/routers/bff.py", "apps/api/services/ticket_store.py"),
    ),
    Use(
        "registry-tokens",
        SIGN_IN,
        "Registry tokens",
        "The API signs the bearer tokens the bundled registry (zot) accepts, valid 5 minutes.",
        "signature",
        ("ed25519", "hkdf-sha256"),
        "PyJWT and cryptography sign; zot verifies",
        (
            "extensions/registry/src/hegemony_registry/services/registry_tokens.py",
            "extensions/registry/src/hegemony_registry/settings.py",
        ),
        key="HEGEMONY_REGISTRY_TOKEN_KEY: an Ed25519 private key, or a secret of "
        "at least 32 characters turned into one with HKDF-SHA256",
    ),
    # --- Webhooks -----------------------------------------------------------
    Use(
        "inbound-webhook-signatures",
        WEBHOOKS,
        "Inbound webhook signatures",
        "A sender signs the timestamp and body with HMAC-SHA256; requests older "
        "than the replay window (5 minutes by default) are refused. A webhook "
        "in NetBox's mode takes NetBox's HMAC-SHA512 of the body alone, which "
        "carries no timestamp, so it has no replay window. A webhook can use a "
        "bearer secret instead.",
        "tag",
        ("hmac-sha256", "hmac-sha512"),
        "Python hmac",
        ("apps/api/services/webhooks.py", "apps/api/routers/hooks.py"),
        key="The webhook's secret, kept in a secret backend and rotatable",
    ),
    Use(
        "inbound-webhook-addresses",
        WEBHOOKS,
        "Inbound webhook addresses",
        "Each webhook's address carries 256 random bits.",
        "token",
        (),
        "Python secrets",
        ("apps/api/routers/webhooks.py",),
    ),
    Use(
        "outgoing-webhook-signatures",
        WEBHOOKS,
        "Outgoing webhook signatures",
        "Notifications sent to a webhook can carry an HMAC-SHA256 of the body, "
        "or of a timestamp and the body.",
        "tag",
        ("hmac-sha256",),
        "Python hmac",
        (
            "hegemony-notification-plugins:plugins/notification_core_transports/"
            "src/hegemony_notification_core_transports/outgoing_webhook.py",
        ),
        key="The channel's secret, from a secret reference",
    ),
    # --- Data at rest -------------------------------------------------------
    Use(
        "tf-state-content",
        AT_REST,
        "Terraform and OpenTofu state",
        "Each state version is compressed, then encrypted with AES-256-GCM "
        "under a fresh 256-bit data key and a 12-byte random nonce, bound to "
        "its organization and state. The SHA-256 of each version is stored in "
        "clear beside it, to identify the version.",
        "ciphertext",
        ("aes-256-gcm", "sha256"),
        "cryptography 50 (AESGCM)",
        ("apps/api/services/tf_state/crypto.py",),
        key="A new data key per version, stored only wrapped (below)",
    ),
    Use(
        "tf-state-transit-keys",
        AT_REST,
        "State data keys, wrapped by Transit",
        "With an OpenBao or Vault backend, Transit makes and unwraps each data "
        "key under a key per organization.",
        "secret-key",
        ("aes-256-gcm",),
        "OpenBao or Vault Transit (aes256-gcm96), through hvac",
        (
            "apps/api/services/tf_state/keys.py",
            "hegemony-secret-plugins:plugins/secret_vault/src/hegemony_secret_vault/"
            "vault_client.py",
        ),
        key="Transit key hegemony-org-<organization>-tf-state, kept in OpenBao or Vault",
    ),
    Use(
        "tf-state-platform-key",
        AT_REST,
        "State data keys, wrapped by the platform key",
        "Without Transit, each data key is wrapped with AES-256-GCM under one platform key.",
        "secret-key",
        ("aes-256-gcm",),
        "cryptography 50 (AESGCM)",
        ("apps/api/services/tf_state/keys.py", "packages/core/settings.py"),
        key="HEGEMONY_TF_STATE_ENCRYPTION_KEY (256 bits)",
    ),
    Use(
        "openbao-seal",
        AT_REST,
        "Bundled OpenBao seal",
        "The bundled OpenBao encrypts its storage under a key it unseals with at start.",
        "secret-key",
        ("aes-256-gcm",),
        "OpenBao 2.7.4 static seal",
        ("deploy/openbao/config.hcl", "deploy/openbao/prep.sh"),
        key="A 256-bit key from openssl rand, in a file only OpenBao can read",
    ),
    # --- Network ------------------------------------------------------------
    Use(
        "tls-https-overlay",
        NETWORK,
        "HTTPS overlay",
        "The optional Caddy proxy in front of the UI and Keycloak. It offers "
        "X25519MLKEM768 first and still accepts X25519.",
        "protocol",
        (
            "x25519mlkem768",
            "x25519",
            "ecdsa-p256-sha256",
            "aes-128-gcm",
            "aes-256-gcm",
            "chacha20-poly1305",
        ),
        "Caddy 2.11 (Go crypto/tls)",
        (
            "deploy/compose/docker-compose.https.yml",
            "deploy/compose/https/Caddyfile",
            "scripts/check-pq-tls.py",
        ),
        key="Caddy's local certificate authority, ECDSA P-256 (self-signed)",
        protocol="tls",
        version="1.2, 1.3",
        notes=("Checked in CI by scripts/check-pq-tls.py --proxy",),
    ),
    Use(
        "tls-outbound",
        NETWORK,
        "Outbound HTTPS and SMTP",
        "Connections the API, worker and scheduler make: identity providers, "
        "Git, registries, secret backends, object stores, NetBox, webhooks, "
        "HTTP steps and email. They offer X25519MLKEM768 first; the server "
        "decides what is used.",
        "protocol",
        ("x25519mlkem768", "x25519", "aes-128-gcm", "aes-256-gcm", "chacha20-poly1305"),
        "Python ssl with OpenSSL 3.5.7 (Debian 13), through httpx, aiohttp, "
        "requests, boto3, hvac and aiosmtplib",
        ("deploy/compose/Dockerfile.api", "scripts/check-pq-tls.py"),
        key="Certificates checked against the system or certifi authorities",
        protocol="tls",
        version="1.2, 1.3",
        notes=("Checked weekly by scripts/check-pq-tls.py --client-image",),
    ),
    Use(
        "tls-openbao",
        NETWORK,
        "Bundled OpenBao listener",
        "The API, worker and scheduler reach the bundled OpenBao over TLS 1.2 "
        "or later; it accepts X25519MLKEM768.",
        "protocol",
        ("x25519mlkem768", "x25519", "rsa-sha256", "aes-128-gcm", "aes-256-gcm"),
        "OpenBao 2.7.4 (Go crypto/tls)",
        ("deploy/openbao/config.hcl", "deploy/openbao/prep.sh", "apps/api/routers/settings.py"),
        key="A private certificate authority (RSA 4096) and server certificate "
        "(RSA 2048), both SHA-256, made by prep.sh and renewed 30 days before expiry",
        protocol="tls",
        version="1.2, 1.3",
    ),
    Use(
        "ssh-asyncssh",
        NETWORK,
        "Device SSH: shell steps, asyncssh and scrapli transports",
        "Sessions to network devices and servers. mlkem768x25519-sha256 is "
        "offered first; a device without it gets classical key exchange. The "
        "step SDK's policy removes SHA-1, CBC and group exchange (whose server-"
        "chosen group may be under 2048 bits) unless a step sets allow_legacy_ssh.",
        "protocol",
        (
            "mlkem768x25519-sha256",
            "x25519",
            "ecdh-nist",
            "ed25519",
            "ecdsa-nist",
            "rsa-sha256",
            "chacha20-poly1305",
            "aes-256-gcm",
            "aes-128-gcm",
        ),
        "asyncssh 2.24 defaults, filtered by the step SDK's SSH policy",
        (
            "apps/worker/shell_transport.py",
            "apps/worker/host_key_trust.py",
            "hegemony-step-plugins:transports/transport_asyncssh/src/"
            "hegemony_transport_asyncssh/transport.py",
            "hegemony-step-plugins:transports/transport_scrapli/src/"
            "hegemony_transport_scrapli/transport.py",
        ),
        key="Device credentials from the secret store; host keys checked "
        "against the organization's trust store",
        protocol="ssh",
        version="2.0",
    ),
    Use(
        "ssh-netmiko",
        NETWORK,
        "Device SSH: netmiko transport",
        "Sessions through netmiko, including its bastion hop, and the napalm "
        "transport's sessions, which log in through the netmiko transport. "
        "paramiko 5.1 offers mlkem768x25519-sha256 first; a device without it "
        "gets classical key exchange.",
        "protocol",
        (
            "mlkem768x25519-sha256",
            "x25519",
            "ecdh-nist",
            "ffdh",
            "ed25519",
            "ecdsa-nist",
            "rsa-sha256",
            "aes-ctr",
            "aes-128-gcm",
            "aes-256-gcm",
            "hmac-sha256",
        ),
        "paramiko 5.1 defaults through netmiko, filtered by the step SDK's SSH "
        "policy; group exchange refuses a server group under 2048 bits",
        (
            "hegemony-step-plugins:transports/transport_netmiko/src/"
            "hegemony_transport_netmiko/transport.py",
            "hegemony-step-plugins:transports/transport_napalm/src/"
            "hegemony_transport_napalm/transport.py",
        ),
        key="Device credentials from the secret store; host keys checked "
        "against the organization's trust store",
        protocol="ssh",
        version="2.0",
    ),
    Use(
        "ssh-git",
        NETWORK,
        "Git over SSH",
        "Git repositories reached over SSH use the OpenSSH client in the API "
        "image. Debian 13 ships OpenSSH 10.0, which offers "
        "mlkem768x25519-sha256 first.",
        "protocol",
        ("mlkem768x25519-sha256", "x25519", "ed25519", "ecdsa-nist", "rsa-sha256"),
        "OpenSSH client from Debian 13",
        ("apps/api/services/git_ops.py", "deploy/compose/Dockerfile.api"),
        key="The repository's deploy key, from the secret store",
        protocol="ssh",
        version="2.0",
        notes=("Not checked by a test",),
    ),
    Use(
        "s3-request-signing",
        NETWORK,
        "Object store requests",
        "Requests to the object store are signed with AWS Signature Version 4.",
        "tag",
        ("hmac-sha256", "sha256"),
        "botocore",
        ("apps/api/services/s3_client.py",),
        key="The object store's access key and secret",
    ),
    # --- Integrity and identifiers ------------------------------------------
    Use(
        "ssh-host-key-fingerprints",
        INTEGRITY,
        "SSH host key fingerprints",
        "Trusted host keys are shown and matched by SHA-256 fingerprint.",
        "digest",
        ("sha256",),
        "cryptography 50, Python hashlib",
        ("apps/api/services/ssh_host_keys.py",),
    ),
    Use(
        "content-digests",
        INTEGRITY,
        "Content digests",
        "Files, attachments, artifacts, flow versions and container images are "
        "identified and checked by digest.",
        "digest",
        ("sha256", "sha512"),
        "Python hashlib",
        (
            "apps/api/routers/flows/attachments.py",
            "apps/worker/api_utils.py",
            "extensions/registry/src/hegemony_registry/services/oci_archive.py",
        ),
    ),
    Use(
        "egress-network-names",
        INTEGRITY,
        "Egress policy networks",
        "Each egress policy's sandbox network takes its name, labels and IPv6 "
        "subnet from an HMAC-SHA256 of the policy, so steps under the same "
        "policy share one network.",
        "tag",
        ("hmac-sha256",),
        "Python hmac",
        ("packages/core/egress.py", "apps/worker/egress_enforcement.py"),
        key="HEGEMONY_SANDBOX_TOKEN, the sandbox daemon's attestation token",
    ),
    Use(
        "release-digests",
        INTEGRITY,
        "Release digests",
        "Container images are published and promoted by digest, and plugin "
        "wheels are pinned by the SHA-256 their releases list.",
        "digest",
        ("sha256",),
        "Docker, Python hashlib",
        (".github/workflows/docker-publish.yml", "scripts/release/manifest.py"),
    ),
    Use(
        "md5-checksums",
        INTEGRITY,
        "Device and object store checksums",
        "MD5 where the other side offers nothing else: network operating "
        "systems verify uploaded images with it, and object stores report it "
        "as the ETag. Marked as not for security in the code.",
        "digest",
        ("md5",),
        "Python hashlib (usedforsecurity=False)",
        (
            "apps/api/routers/repositories.py",
            "apps/api/services/s3_client.py",
            "apps/api/services/storage/bootstrap.py",
        ),
    ),
    Use(
        "sbom-serial-numbers",
        INTEGRITY,
        "Bill of materials serial numbers",
        "Serial numbers are UUID version 5, which hashes with SHA-1 by "
        "definition. Marked as not for security in the code.",
        "digest",
        ("sha1",),
        "Python hashlib (usedforsecurity=False)",
        ("scripts/sbom/cyclonedx.py",),
    ),
)

#: Where a use's files live when they are not in this repository.
REPOSITORY_URLS = {
    "hegemony-audit-sink-plugins": "https://github.com/hegemony-sh/hegemony-audit-sink-plugins",
    "hegemony-notification-plugins": "https://github.com/hegemony-sh/hegemony-notification-plugins",
    "hegemony-secret-plugins": "https://github.com/hegemony-sh/hegemony-secret-plugins",
    "hegemony-step-plugins": "https://github.com/hegemony-sh/hegemony-step-plugins",
}


def algorithm(ref: str) -> Algorithm:
    """The algorithm with this reference."""
    [found] = [entry for entry in ALGORITHMS if entry.ref == ref]
    return found


def _algorithm_component(entry: Algorithm) -> dict[str, object]:
    properties: dict[str, object] = {
        "primitive": entry.primitive,
        "cryptoFunctions": list(entry.functions),
        "executionEnvironment": "software-plain-ram",
    }
    if entry.classical_bits is not None:
        properties["classicalSecurityLevel"] = entry.classical_bits
    if entry.nist_category is not None:
        properties["nistQuantumSecurityLevel"] = entry.nist_category
    if entry.parameter_set is not None:
        properties["parameterSetIdentifier"] = entry.parameter_set
    if entry.curve is not None:
        properties["curve"] = entry.curve
    if entry.mode is not None:
        properties["mode"] = entry.mode
    return {
        "type": "cryptographic-asset",
        "bom-ref": f"crypto/algorithm/{entry.ref}",
        "name": entry.name,
        "cryptoProperties": {"assetType": "algorithm", "algorithmProperties": properties},
        "properties": [{"name": "hegemony:quantum", "value": entry.quantum}],
    }


def _use_component(use: Use) -> dict[str, object]:
    refs = [f"crypto/algorithm/{ref}" for ref in use.algorithms]
    if use.kind == "protocol":
        protocol: dict[str, object] = {"type": use.protocol, "cryptoRefArray": refs}
        if use.version:
            protocol["version"] = use.version
        crypto: dict[str, object] = {"assetType": "protocol", "protocolProperties": protocol}
    else:
        material: dict[str, object] = {"type": use.kind}
        if refs:
            material["algorithmRef"] = refs[0]
        crypto = {
            "assetType": "related-crypto-material",
            "relatedCryptoMaterialProperties": material,
        }
    properties = [
        {"name": "hegemony:area", "value": use.area},
        {"name": "hegemony:implementation", "value": use.implementation},
    ]
    if use.key:
        properties.append({"name": "hegemony:key", "value": use.key})
    properties += [{"name": "hegemony:note", "value": note} for note in use.notes]
    return {
        "type": "cryptographic-asset",
        "bom-ref": f"crypto/use/{use.ref}",
        "name": use.name,
        "description": use.purpose,
        "cryptoProperties": crypto,
        "evidence": {"occurrences": [{"location": location} for location in use.locations]},
        "properties": properties,
    }


def render(version: str, timestamp: str | None = None) -> str:
    """The CBOM, as the exact text to write to disk."""
    metadata: dict[str, object] = {
        "lifecycles": [{"phase": "build"}],
        "component": {
            "type": "application",
            "bom-ref": "hegemony",
            "name": "hegemony",
            "version": version,
        },
        "supplier": cyclonedx.supplier(),
        "tools": {
            "components": [
                {
                    "type": "application",
                    "name": cyclonedx.GENERATOR_NAME,
                    "version": cyclonedx.FORMAT_VERSION,
                    "externalReferences": [
                        {
                            "type": "documentation",
                            "url": "https://github.com/hegemony-sh/hegemony/blob/main/docs/reference/cryptography.md",
                        }
                    ],
                }
            ]
        },
    }
    if timestamp:
        metadata["timestamp"] = timestamp
    body: dict[str, object] = {
        "$schema": cyclonedx.SCHEMA_URL,
        "bomFormat": "CycloneDX",
        "specVersion": cyclonedx.SPEC_VERSION,
        "version": 1,
        "metadata": metadata,
        "components": [_algorithm_component(entry) for entry in ALGORITHMS]
        + [_use_component(use) for use in USES],
        "dependencies": [
            {
                "ref": f"crypto/use/{use.ref}",
                "dependsOn": [f"crypto/algorithm/{ref}" for ref in use.algorithms],
            }
            for use in USES
            if use.algorithms
        ],
    }
    ordered = {
        "$schema": body["$schema"],
        "bomFormat": body["bomFormat"],
        "specVersion": body["specVersion"],
        "serialNumber": cyclonedx.serial_number(SLUG, body),
        "version": body["version"],
        "metadata": body["metadata"],
        "components": body["components"],
        "dependencies": body["dependencies"],
    }
    return json.dumps(ordered, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
