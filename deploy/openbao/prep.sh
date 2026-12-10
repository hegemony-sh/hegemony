#!/bin/sh

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# One-shot preparation for the bundled OpenBao: generate the auto-unseal key and the TLS
# material, both only if they are not already there.
#
# This runs before OpenBao starts, in its own container, so that neither the seal key nor
# the CA private key is ever mounted into anything that serves requests.
#
# Everything here is idempotent: an operator who bind-mounts their own seal key or their
# own certificates over these paths keeps them.

set -eu

SEAL_DIR="${SEAL_DIR:-/openbao/seal}"
TLS_DIR="${TLS_DIR:-/openbao/tls}"

SEAL_KEY_FILE="${SEAL_DIR}/seal.key"
CA_KEY_FILE="${TLS_DIR}/ca.key"
CA_CERT_FILE="${TLS_DIR}/ca.crt"
SERVER_KEY_FILE="${TLS_DIR}/server.key"
SERVER_CERT_FILE="${TLS_DIR}/server.crt"

# The uid/gid OpenBao runs as inside its image. OpenBao 2.6 runs as a non-root user by
# default, and it must be able to read the seal key and the server key.
#
# Confirmed against openbao/openbao:2.7.3, which reports uid=100(openbao)
# gid=1000(openbao). Overridable because a future image could change it, and a wrong
# value fails in a specific way: OpenBao starts, cannot read its seal key, and exits.
# Re-check after an image bump with:
#   docker run --rm --entrypoint sh openbao/openbao:<tag> -c 'id openbao'
OPENBAO_UID="${OPENBAO_UID:-100}"
OPENBAO_GID="${OPENBAO_GID:-1000}"

# Rotate the server certificate once it is within this many seconds of expiring.
RENEW_WITHIN_SECONDS="${OPENBAO_TLS_RENEW_WITHIN_SECONDS:-2592000}"  # 30 days
CA_DAYS="${OPENBAO_TLS_CA_DAYS:-3650}"
CERT_DAYS="${OPENBAO_TLS_CERT_DAYS:-365}"
CERT_CN="${OPENBAO_TLS_CN:-openbao}"
CERT_SANS="${OPENBAO_TLS_SANS:-DNS:openbao,DNS:localhost,IP:127.0.0.1}"

log() { echo "openbao-prep: $*"; }

# Do not mutate metadata that already meets the contract: chmod/chown fail even
# for a no-op on a read-only bind mount. If correction is needed, it must succeed;
# ignoring failures could leave a private key exposed or unreadable by OpenBao.
ensure_mode() {
    mode=$1
    file=$2
    if [ "$(stat -Lc '%a' "$file")" != "$mode" ]; then
        if ! chmod "$mode" "$file"; then
            log "ERROR: ${file} must have mode ${mode}; set it on the host before mounting read-only" >&2
            exit 1
        fi
    fi
}

ensure_owner() {
    owner=$1
    file=$2
    if [ "$(stat -Lc '%u:%g' "$file")" != "$owner" ]; then
        if ! chown "$owner" "$file"; then
            log "ERROR: ${file} must be owned by ${owner}; set it on the host before mounting read-only" >&2
            exit 1
        fi
    fi
}

mkdir -p "$SEAL_DIR" "$TLS_DIR"

# --- auto-unseal key ---------------------------------------------------------------

if [ -s "$SEAL_KEY_FILE" ]; then
    log "seal key already present - keeping it"
else
    log "generating an auto-unseal key"
    # 32 raw bytes, exactly as OpenBao's own static-seal documentation generates them.
    # The seal needs an AES-256-GCM-96 key and nothing else is supported. Raw rather
    # than base64: the documented form leaves no room for the server and this script to
    # disagree about how the file should be decoded. Generated here rather than
    # committed, so no key ever lives in the repository and the demo needs no setup.
    openssl rand -out "$SEAL_KEY_FILE" 32
    log "seal key written to ${SEAL_KEY_FILE}"
    log "NOTE: losing this key loses the data. Back up the volume, or supply your own"
    log "      key by bind-mounting it over that path."
fi
ensure_mode 400 "$SEAL_KEY_FILE"
ensure_owner "${OPENBAO_UID}:${OPENBAO_GID}" "$SEAL_KEY_FILE"

# --- TLS material -------------------------------------------------------------------

CA_SUBJECT="/CN=Hegemony Internal OpenBao CA"

# The CA's extensions in a config file of their own, so the result does not depend on
# the image's openssl.cnf. Python 3.13 and later verify TLS strictly: they reject a CA
# without a key usage extension, and with it every connection from the API and worker.
write_ca_config() {
    config=$(mktemp)
    printf '%s\n' "[req]" "distinguished_name = dn" "prompt = no" "[dn]" "[v3_ca]" \
        "basicConstraints = critical,CA:TRUE" "keyUsage = critical,keyCertSign,cRLSign" \
        "subjectKeyIdentifier = hash" "authorityKeyIdentifier = keyid:always" > "$config"
    echo "$config"
}

needs_cert=0

# A CA this script generated before it set a key usage: re-sign it with its own key and
# name, so certificates it issued still chain to it, then issue a new server
# certificate. Only this script's own CA, and only when its key is here: a CA an
# operator supplies is theirs to replace.
if [ -s "$CA_KEY_FILE" ] && [ -s "$CA_CERT_FILE" ] \
    && [ "$(openssl x509 -in "$CA_CERT_FILE" -noout -subject -nameopt RFC2253 2>/dev/null)" \
        = "subject=${CA_SUBJECT#/}" ] \
    && [ -z "$(openssl x509 -in "$CA_CERT_FILE" -noout -ext keyUsage 2>/dev/null)" ]; then
    log "the CA has no key usage extension, which strict TLS clients reject - re-signing it"
    ca_config=$(write_ca_config)
    if openssl req -x509 -new -key "$CA_KEY_FILE" -sha256 \
        -config "$ca_config" -extensions v3_ca -days "$CA_DAYS" \
        -subj "$CA_SUBJECT" -out "${CA_CERT_FILE}.new" >/dev/null 2>&1 \
        && mv -f "${CA_CERT_FILE}.new" "$CA_CERT_FILE"; then
        needs_cert=1
        log "CA re-signed with its existing key"
    else
        rm -f "${CA_CERT_FILE}.new"
        log "WARNING: could not re-sign ${CA_CERT_FILE}; Python clients will reject it" >&2
    fi
    rm -f "$ca_config"
fi

if [ ! -s "$SERVER_CERT_FILE" ] || [ ! -s "$SERVER_KEY_FILE" ] || [ ! -s "$CA_CERT_FILE" ]; then
    needs_cert=1
    log "no usable certificate found"
elif ! openssl x509 -checkend "$RENEW_WITHIN_SECONDS" -noout -in "$SERVER_CERT_FILE" >/dev/null 2>&1; then
    needs_cert=1
    log "certificate expires soon - renewing"
elif [ -s "$CA_KEY_FILE" ] && { \
    [ "$(openssl x509 -in "$SERVER_CERT_FILE" -noout -pubkey 2>/dev/null)" \
        != "$(openssl pkey -in "$SERVER_KEY_FILE" -pubout 2>/dev/null)" ] \
    || ! openssl verify -x509_strict -CAfile "$CA_CERT_FILE" "$SERVER_CERT_FILE" >/dev/null 2>&1; }; then
    # Only with a CA key here, so a replacement can be issued: a pair an operator
    # supplies with their CA kept offline is theirs to fix. Catches a run that stopped
    # between repairing the CA and replacing the certificate, or between the two moves
    # below, and a certificate issued before this script set its extensions.
    needs_cert=1
    log "the server certificate does not match its key or fails strict verification - reissuing"
fi

if [ "$needs_cert" -eq 1 ]; then
    if [ ! -s "$CA_KEY_FILE" ] || [ ! -s "$CA_CERT_FILE" ]; then
        log "generating a CA"
        ca_config=$(write_ca_config)
        openssl req -x509 -newkey rsa:4096 -sha256 -nodes \
            -config "$ca_config" -extensions v3_ca -days "$CA_DAYS" \
            -keyout "$CA_KEY_FILE" -out "$CA_CERT_FILE" \
            -subj "$CA_SUBJECT" >/dev/null 2>&1
        rm -f "$ca_config"
    fi

    log "issuing a server certificate for ${CERT_CN} (${CERT_SANS})"
    ext_file=$(mktemp)
    # Kept in a file rather than a process substitution: this runs under POSIX sh.
    # Key usage and both key identifiers: strict verifiers (Python 3.13 and later, for
    # one) reject a chain that lacks them.
    printf '%s\n' "subjectAltName=${CERT_SANS}" "extendedKeyUsage=serverAuth" \
        "basicConstraints=critical,CA:FALSE" "keyUsage=critical,digitalSignature,keyEncipherment" \
        "subjectKeyIdentifier=hash" "authorityKeyIdentifier=keyid" > "$ext_file"

    # Key and certificate are written beside the live pair and only then moved over it,
    # so a run that stops part way leaves the old pair whole. The check above repairs
    # the one gap left, between the two moves.
    csr_file=$(mktemp)
    openssl req -newkey rsa:2048 -sha256 -nodes \
        -keyout "${SERVER_KEY_FILE}.new" -out "$csr_file" \
        -subj "/CN=${CERT_CN}" >/dev/null 2>&1
    openssl x509 -req -in "$csr_file" -sha256 \
        -CA "$CA_CERT_FILE" -CAkey "$CA_KEY_FILE" -CAcreateserial \
        -days "$CERT_DAYS" -extfile "$ext_file" \
        -out "${SERVER_CERT_FILE}.new" >/dev/null 2>&1
    rm -f "$csr_file" "$ext_file"
    mv -f "${SERVER_KEY_FILE}.new" "$SERVER_KEY_FILE"
    mv -f "${SERVER_CERT_FILE}.new" "$SERVER_CERT_FILE"
    log "certificate issued"
    # OpenBao reads its certificate only when it starts, and Compose does not restart a
    # running server because this one-shot ran again. On a first boot it has not started
    # yet; on a renewal it is still serving the old certificate until it is restarted.
    log "if openbao is already running, restart it to load the new certificate"
    log "      (task compose:openbao:renew-tls:<env> runs this step and the restart)"
else
    log "certificate is current - keeping it"
fi

# The CA private key stays root-owned and unreadable by OpenBao: OpenBao never needs it,
# and keeping it out of reach means a compromised server container cannot mint new
# certificates for itself.
# Guarded because the key can legitimately be absent: an operator who bind-mounts
# server.crt, server.key and ca.crt keeps their CA offline, which the header calls a
# supported case. Unguarded, chmod would fail under `set -eu`, prep would exit non-zero,
# and openbao -- which waits for it to complete successfully -- would never start.
if [ -s "$CA_KEY_FILE" ]; then
    ensure_mode 400 "$CA_KEY_FILE"
    ensure_owner 0:0 "$CA_KEY_FILE"
fi

# The server key must be readable by OpenBao; the certificates are public material and
# are read by the API and worker to verify the connection.
ensure_mode 400 "$SERVER_KEY_FILE"
ensure_owner "${OPENBAO_UID}:${OPENBAO_GID}" "$SERVER_KEY_FILE"
ensure_mode 444 "$SERVER_CERT_FILE"
ensure_mode 444 "$CA_CERT_FILE"

# Say when the certificate in use expires, so it shows in `docker compose logs
# openbao-prep` long before it matters. Best effort: a bind-mounted certificate this
# cannot read is the operator's to track, and must not stop OpenBao from starting.
not_after=$(openssl x509 -enddate -noout -in "$SERVER_CERT_FILE" 2>/dev/null \
    | sed -n 's/^notAfter=//p') || not_after=""
if [ -n "$not_after" ]; then
    log "server certificate valid until ${not_after}; prep renews it when run within" \
        "$((RENEW_WITHIN_SECONDS / 86400)) days of that"
fi

log "ready"
