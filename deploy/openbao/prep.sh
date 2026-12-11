#!/bin/sh

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Preparation for the bundled OpenBao: generate the auto-unseal key and the TLS material,
# both only if they are not already there, and renew the server certificate when it nears
# expiry.
#
# Two containers run it, neither of which serves requests, so neither the seal key nor
# the CA private key is ever mounted into anything that does:
#
#   openbao-prep   one-shot, before OpenBao starts. Everything (OPENBAO_PREP_SCOPE=all).
#   openbao-certs  long-lived, re-runs it on a timer so a renewal happens without an
#                  operator, also after a host reboot. TLS only (OPENBAO_PREP_SCOPE=tls):
#                  it never mounts the seal volume. OpenBao picks the renewed certificate
#                  up by itself (tls_auto_reload in config.hcl).
#
# Everything here is idempotent: an operator who bind-mounts their own seal key or their
# own certificates over these paths keeps them.

set -eu

SEAL_DIR="${SEAL_DIR:-/openbao/seal}"
TLS_DIR="${TLS_DIR:-/openbao/tls}"
# The CA private key has a volume of its own, mounted only into openbao-prep and
# openbao-certs. The TLS volume is mounted -- as root, in openbao-init and openbao-token
# -- by containers that need only the public certificate, and a key there would be
# readable to them.
CA_DIR="${CA_DIR:-/openbao/ca}"

SEAL_KEY_FILE="${SEAL_DIR}/seal.key"
CA_KEY_FILE="${CA_DIR}/ca.key"
CA_SERIAL_FILE="${CA_DIR}/ca.srl"
# Where the CA key lived before it had its own volume. Moved out on the next run.
LEGACY_CA_KEY_FILE="${TLS_DIR}/ca.key"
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
# Warn once a certificate is within this many seconds of expiring. Shorter than the
# renewal window, so a warning means renewal is due and did not happen: the CA key is
# offline (a certificate you supply has its own renewal), or the renewal is failing.
WARN_WITHIN_SECONDS="${OPENBAO_TLS_WARN_WITHIN_SECONDS:-1209600}"  # 14 days
CA_DAYS="${OPENBAO_TLS_CA_DAYS:-3650}"
CERT_DAYS="${OPENBAO_TLS_CERT_DAYS:-365}"
CERT_CN="${OPENBAO_TLS_CN:-openbao}"
CERT_SANS="${OPENBAO_TLS_SANS:-DNS:openbao,DNS:localhost,IP:127.0.0.1}"

# all: seal key and TLS (openbao-prep). tls: TLS only (openbao-certs).
SCOPE="${OPENBAO_PREP_SCOPE:-all}"
LOG_NAME="${OPENBAO_PREP_LOG_NAME:-openbao-prep}"

log() { echo "${LOG_NAME}: $*"; }
warn() { echo "${LOG_NAME}: WARNING: $*" >&2; }

case "$SCOPE" in
    all | tls) ;;
    *)
        echo "${LOG_NAME}: ERROR: OPENBAO_PREP_SCOPE must be all or tls, not ${SCOPE}" >&2
        exit 1
        ;;
esac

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

# Rename a staged file over its final path. A file bind-mounted on its own cannot be
# renamed over (EBUSY), so fall back to copying it in place, which keeps the target's
# inode, owner and mode: not atomic, but OpenBao ignores a pair that does not load and
# retries on its next poll. Returns non-zero, rather than exiting, so the caller can
# undo the half of a pair it already published.
publish() {
    if mv -f "$1" "$2" 2>/dev/null; then
        return 0
    fi
    cp "$1" "$2" || return 1
    rm -f "$1"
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

# --- auto-unseal key ---------------------------------------------------------------

# openbao-certs runs with SCOPE=tls and does not even mount the seal volume.
if [ "$SCOPE" = all ]; then
    mkdir -p "$SEAL_DIR"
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
fi

# --- TLS material -------------------------------------------------------------------

mkdir -p "$TLS_DIR"

# One run at a time. openbao-certs runs this on a timer, and an operator can run
# openbao-prep (or the renew-tls task) at the same moment; two interleaved renewals
# could publish one run's key with the other's certificate. flock releases the lock
# when the process exits, however it exits, so a killed run leaves nothing stale.
# Skipped where the directory is read-only: then nothing here can write anyway.
LOCK_FILE="${TLS_DIR}/.prep.lock"
if (: >>"$LOCK_FILE") 2>/dev/null; then
    if command -v flock >/dev/null 2>&1; then
        exec 9>>"$LOCK_FILE"
        flock 9
    else
        warn "flock is not available; not serialising with other runs"
    fi
fi

# True only when both public keys can be read and they differ. Anything prep cannot
# parse is left to the checks it already has, so this never fails a run by itself.
pair_mismatch() {
    cert_pub=$(openssl x509 -noout -pubkey -in "$SERVER_CERT_FILE" 2>/dev/null) || return 1
    key_pub=$(openssl pkey -pubout -in "$SERVER_KEY_FILE" 2>/dev/null) || return 1
    [ -n "$cert_pub" ] && [ -n "$key_pub" ] && [ "$cert_pub" != "$key_pub" ]
}

# Move a CA key left in the TLS volume by an older release into its own volume. Copy,
# then delete, so a failure in between leaves a key behind rather than none. A key
# already in the CA volume wins; the old one is then left alone (it may be a different
# key the operator mounted there) and reported.
if [ -s "$LEGACY_CA_KEY_FILE" ]; then
    if [ -s "$CA_KEY_FILE" ]; then
        warn "${LEGACY_CA_KEY_FILE} is still in the TLS volume, where openbao-init can" \
            "read it; ${CA_KEY_FILE} is the one in use. Remove the old one."
    else
        log "moving the CA key out of the TLS volume into ${CA_DIR}"
        mkdir -p "$CA_DIR"
        cp "$LEGACY_CA_KEY_FILE" "$CA_KEY_FILE"
        ensure_mode 400 "$CA_KEY_FILE"
        ensure_owner 0:0 "$CA_KEY_FILE"
        if ! rm -f "$LEGACY_CA_KEY_FILE" 2>/dev/null; then
            warn "could not remove ${LEGACY_CA_KEY_FILE} (read-only mount?); remove it" \
                "from the TLS volume, where openbao-init can read it"
        fi
    fi
fi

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
renewing=0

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
        renewing=1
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
    renewing=1
    log "certificate expires soon - renewing"
elif pair_mismatch; then
    # OpenBao refuses a pair that does not match and keeps serving the old certificate,
    # so leaving this alone would run that one into its expiry unnoticed.
    needs_cert=1
    renewing=1
    log "server key and certificate do not match - reissuing"
elif [ -s "$CA_KEY_FILE" ] \
    && ! openssl verify -x509_strict -CAfile "$CA_CERT_FILE" "$SERVER_CERT_FILE" >/dev/null 2>&1; then
    # Only with a CA key here, so a replacement can be issued: a pair an operator
    # supplies with their CA kept offline is theirs to fix. Catches a certificate issued
    # before this script set its extensions, or one left from before a CA re-sign.
    needs_cert=1
    renewing=1
    log "the server certificate fails strict verification - reissuing"
fi

# A renewal reuses the CA, always: the API and worker verify against ca.crt, so a new CA
# would break them until they restart. With no CA key there is nothing to renew with --
# that is a certificate the operator supplies and keeps the CA for offline, and it has
# its own renewal. Keep it, and leave the expiry warning below to say so.
if [ "$renewing" -eq 1 ] && [ ! -s "$CA_KEY_FILE" ]; then
    needs_cert=0
    log "no CA key here, so this certificate is managed outside Hegemony - not renewing it"
fi

if [ "$needs_cert" -eq 1 ]; then
    # A CA is generated only when there is none at all. Half of one -- a ca.crt the
    # operator supplied with the key kept offline, or a key without its certificate --
    # is someone's trust material, and overwriting it would break every client that
    # pinned it. Stop and say so instead, changing nothing.
    if [ -s "$CA_KEY_FILE" ] && [ -s "$CA_CERT_FILE" ]; then
        :
    elif [ -s "$CA_KEY_FILE" ] || [ -s "$CA_CERT_FILE" ]; then
        echo "${LOG_NAME}: ERROR: a server certificate is needed, but ${TLS_DIR} has only" \
            "one of ca.key and ca.crt, so it cannot be signed. Supply server.crt and" \
            "server.key, or both CA files." >&2
        exit 1
    else
        log "generating a CA"
        ca_config=$(write_ca_config)
        mkdir -p "$CA_DIR"
        openssl req -x509 -newkey rsa:4096 -sha256 -nodes \
            -config "$ca_config" -extensions v3_ca -days "$CA_DAYS" \
            -keyout "$CA_KEY_FILE" -out "$CA_CERT_FILE" \
            -subj "$CA_SUBJECT" >/dev/null 2>&1
        rm -f "$ca_config"
    fi

    log "issuing a server certificate for ${CERT_CN} (${CERT_SANS})"
    # The key and certificate are written next to their final paths and renamed into
    # place, so OpenBao -- which reloads them on its own when they change -- never reads
    # a half-written file. It may briefly see the new key with the old certificate; it
    # rejects that pair, keeps serving the old one, and loads both on its next poll.
    new_key=$(mktemp "${TLS_DIR}/.server.key.XXXXXX")
    new_cert=$(mktemp "${TLS_DIR}/.server.crt.XXXXXX")
    ext_file=$(mktemp)
    csr_file=$(mktemp)
    old_key=""
    old_cert=""
    trap 'rm -f "$new_key" "$new_cert" "$ext_file" "$csr_file" "$old_key" "$old_cert"' EXIT
    # Kept in a file rather than a process substitution: this runs under POSIX sh.
    # Key usage and both key identifiers: strict verifiers (Python 3.13 and later, for
    # one) reject a chain that lacks them.
    printf '%s\n' "subjectAltName=${CERT_SANS}" "extendedKeyUsage=serverAuth" \
        "basicConstraints=critical,CA:FALSE" "keyUsage=critical,digitalSignature,keyEncipherment" \
        "subjectKeyIdentifier=hash" "authorityKeyIdentifier=keyid" > "$ext_file"

    openssl req -newkey rsa:2048 -sha256 -nodes \
        -keyout "$new_key" -out "$csr_file" \
        -subj "/CN=${CERT_CN}" >/dev/null 2>&1
    openssl x509 -req -in "$csr_file" -sha256 \
        -CA "$CA_CERT_FILE" -CAkey "$CA_KEY_FILE" -CAserial "$CA_SERIAL_FILE" -CAcreateserial \
        -days "$CERT_DAYS" -extfile "$ext_file" \
        -out "$new_cert" >/dev/null 2>&1
    # Final mode and owner before the rename, so the key is never readable by the wrong
    # user, nor unreadable by OpenBao, at its real path.
    ensure_mode 400 "$new_key"
    ensure_owner "${OPENBAO_UID}:${OPENBAO_GID}" "$new_key"
    ensure_mode 444 "$new_cert"
    # The key and certificate go in as a pair or not at all. Copy both aside first: the
    # in-place fallback can truncate a file and then fail (a full disk), and a read-only
    # mount can refuse the second file after the first went in. On any failure both are
    # put back; if even that fails, the copies are kept and named, so nothing is lost.
    if [ -s "$SERVER_KEY_FILE" ]; then
        old_key=$(mktemp "${TLS_DIR}/.server.key.old.XXXXXX")
        cp -p "$SERVER_KEY_FILE" "$old_key"
    fi
    if [ -s "$SERVER_CERT_FILE" ]; then
        old_cert=$(mktemp "${TLS_DIR}/.server.crt.old.XXXXXX")
        cp -p "$SERVER_CERT_FILE" "$old_cert"
    fi
    if ! publish "$new_key" "$SERVER_KEY_FILE" || ! publish "$new_cert" "$SERVER_CERT_FILE"; then
        restored=1
        if [ -n "$old_key" ] && ! cmp -s "$old_key" "$SERVER_KEY_FILE"; then
            cp "$old_key" "$SERVER_KEY_FILE" || restored=0
        fi
        if [ -n "$old_cert" ] && ! cmp -s "$old_cert" "$SERVER_CERT_FILE"; then
            cp "$old_cert" "$SERVER_CERT_FILE" || restored=0
        fi
        if [ "$restored" -eq 1 ] && [ -n "$old_key" ] && [ -n "$old_cert" ]; then
            echo "${LOG_NAME}: ERROR: could not write the new server key and certificate;" \
                "put the previous pair back, so nothing changed" >&2
        else
            echo "${LOG_NAME}: ERROR: could not write the new server key and certificate," \
                "and the previous pair is not intact either. Copies are kept:" \
                "${old_key:-none} and ${old_cert:-none}" >&2
            # Keep them past the cleanup trap.
            old_key=""
            old_cert=""
        fi
        exit 1
    fi
    rm -f "$csr_file" "$ext_file" "$old_key" "$old_cert"
    trap - EXIT
    log "certificate issued"
    # OpenBao polls its certificate files (tls_auto_reload in config.hcl), so a running
    # server serves the renewed certificate within a minute, with no restart.
    if [ "$renewing" -eq 1 ]; then
        log "a running openbao loads it on its own within a minute"
    fi
else
    log "certificate is current - keeping it"
fi

# The CA private key stays root-owned, in a volume only prep and openbao-certs mount:
# nothing that serves requests or talks to OpenBao can read it, so none of them can mint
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

# Warn, loudly, once either certificate is closer to expiry than renewal should ever let
# it get. openbao-certs' healthcheck makes the same check, so this also turns the
# container unhealthy in `docker compose ps`. Same best effort as above: only a
# certificate that parses and is inside the window triggers it.
for cert in "$SERVER_CERT_FILE" "$CA_CERT_FILE"; do
    if openssl x509 -noout -in "$cert" >/dev/null 2>&1 \
        && ! openssl x509 -checkend "$WARN_WITHIN_SECONDS" -noout -in "$cert" >/dev/null 2>&1; then
        warn "${cert} expires within $((WARN_WITHIN_SECONDS / 86400)) days and has not" \
            "been renewed - see Certificate renewal in docs/features/openbao-internal.md"
    fi
done

log "ready"
