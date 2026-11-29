#!/bin/sh

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# OpenBao bootstrap for Hegemony's bundled ("internal") secret backend.
#
# Idempotent and safe to re-run: the openbao-init container runs it once at start and
# then again on a timer, which is how AppRole secret IDs get rotated.
#
# There is deliberately no unseal step. OpenBao auto-unseals from the static seal key
# (see config.hcl), so it comes back unsealed from every restart on its own. That is the
# whole reason this script no longer needs an unseal key on a shared volume.
#
# Responsibilities:
# - Initialize OpenBao and persist the recovery keys (first run only)
# - Provision the KV v2 mount, policies and AppRoles
# - Mint fresh AppRole secret IDs and destroy the superseded ones
# - Revoke the initial root token once a scoped bootstrap AppRole can take over
#
# Order matters at the end: the readiness marker is written as soon as the credential
# files are on disk, and the superseded secret IDs are revoked *after* that. Readiness
# does not depend on the revocation -- api and worker need the files, not the cleanup --
# and the revoke grace is minutes long, which is far past what anything gating on this
# container's health will wait for. See mark_ready and destroy_queued_secret_ids.

set -eu

BAO_ADDR="${BAO_ADDR:-https://openbao:8200}"
export BAO_ADDR
if [ -n "${BAO_CACERT:-}" ]; then
    export BAO_CACERT
fi

CREDS_DIR="${CREDS_DIR:-/run/secrets}"
BOOTSTRAP_CREDS_DIR="${BOOTSTRAP_CREDS_DIR:-/openbao/bootstrap-creds}"
RECOVERY_DIR="${RECOVERY_DIR:-/openbao/recovery}"
POLICY_DIR="${POLICY_DIR:-/openbao/policies}"

# Not a general knob: the policy files in POLICY_DIR hardcode the `hegemony/` prefix,
# and bootstrap.hcl hardcodes sys/mounts/hegemony. Changing this alone would enable a
# mount no policy grants access to -- bootstrap would report success and reads would be
# denied later. Change it only together with the three .hcl files.
KV_MOUNT="${KV_MOUNT:-hegemony}"
TRANSIT_MOUNT="${TRANSIT_MOUNT:-transit}"
API_ROLE="hegemony-api"
WORKER_ROLE="hegemony-worker"
BOOTSTRAP_ROLE="hegemony-bootstrap"

# Recovery shares: by default three, any two of which make the quorum, so no one
# person holding a share can act alone once the shares are handed out. A deployment
# with a single administrator can set both to 1 deliberately.
RECOVERY_SHARES="${OPENBAO_RECOVERY_SHARES:-3}"
RECOVERY_THRESHOLD="${OPENBAO_RECOVERY_THRESHOLD:-2}"

# Token and secret-ID lifetimes. Tokens are short because they are cheap to re-mint;
# secret IDs are longer because rotating them means rewriting files that running
# processes read.
TOKEN_TTL="${OPENBAO_TOKEN_TTL:-20m}"
TOKEN_MAX_TTL="${OPENBAO_TOKEN_MAX_TTL:-1h}"
SECRET_ID_TTL="${OPENBAO_SECRET_ID_TTL:-24h}"

# Restrict where these credentials may be used from. Empty disables the binding, which
# is the right call only if the OpenBao network has no fixed subnet.
BOUND_CIDRS="${OPENBAO_BOUND_CIDRS:-}"

# How long a superseded secret ID stays valid after a new one is written. This must
# exceed the worker's backend-config cache TTL (60s), or a worker still holding the old
# credential would fail authentication before it re-reads the file.
#
# Paid once per run, not once per role: every credential file is written before the wait
# starts, so one wait covers every reader. Waiting per role would double it for no gain.
REVOKE_GRACE_SECONDS="${OPENBAO_REVOKE_GRACE_SECONDS:-120}"

# The floor under that grace: _BACKEND_CACHE_TTL_SECONDS in apps/worker/template_resolver.py.
# Deliberately not an environment variable -- the value it mirrors is a Python constant, so
# a knob here could only ever be used to defeat the check it exists to enforce.
MIN_REVOKE_GRACE_SECONDS=60

# How often the openbao-init container re-runs this script. Read here only to check it
# against SECRET_ID_TTL below; the loop that acts on it lives in the compose overlay.
ROTATE_INTERVAL_SECONDS="${OPENBAO_ROTATE_INTERVAL_SECONDS:-21600}"

# Where to record that this run has issued usable credentials. The compose overlay
# points this at a tmpfs its healthcheck watches. Empty disables the marker, which is
# what a manual run outside the container wants.
READY_MARKER="${OPENBAO_READY_MARKER:-}"

# Ownership for the credential files the API and worker read.
APP_UID="${HEGEMONY_APP_UID:-1000}"
APP_GID="${HEGEMONY_APP_GID:-1000}"

API_ROLE_ID_FILE="${CREDS_DIR}/hegemony_vault_api_role_id"
API_SECRET_ID_FILE="${CREDS_DIR}/hegemony_vault_api_secret_id"
WORKER_ROLE_ID_FILE="${CREDS_DIR}/hegemony_vault_worker_role_id"
WORKER_SECRET_ID_FILE="${CREDS_DIR}/hegemony_vault_worker_secret_id"

BOOTSTRAP_ROLE_ID_FILE="${BOOTSTRAP_CREDS_DIR}/role_id"
BOOTSTRAP_SECRET_ID_FILE="${BOOTSTRAP_CREDS_DIR}/secret_id"

log() { echo "openbao-init: $*"; }
err() { echo "openbao-init: $*" >&2; }

# --- tiny JSON helpers -------------------------------------------------------------
# The OpenBao image ships BusyBox and no jq, so these parse the specific shapes this
# script asks for rather than pretending to be a general JSON parser.

json_str() {
    # $1 = json document, $2 = key -> first string value for that key
    printf '%s' "$1" | tr -d '\n' \
        | sed -n "s/.*\"$2\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p"
}

json_bool() {
    printf '%s' "$1" | tr -d '\n' \
        | sed -n "s/.*\"$2\"[[:space:]]*:[[:space:]]*\(true\|false\).*/\1/p"
}

json_strings() {
    # every quoted string in the document, one per line (used for LIST responses)
    printf '%s' "$1" | tr -d '\n' | grep -o '"[^"]*"' | tr -d '"'
}

write_secret_file() {
    # $1 = path, $2 = value. Written 0600 and owned by the app user: these files are
    # mounted read-only into api/worker, which run unprivileged.
    printf '%s\n' "$2" > "$1"
    chmod 600 "$1"
    chown "${APP_UID}:${APP_GID}" "$1" 2>/dev/null || true
}

mark_ready() {
    # Written as soon as the credential files exist, and before the revoke grace: a
    # reader needs the files, not the cleanup, and the wait that follows is minutes
    # long. The compose overlay puts this on a tmpfs, so the marker cannot outlive a
    # container start and can only be true because this run made it true.
    [ -n "$READY_MARKER" ] || return 0
    mkdir -p "$(dirname "$READY_MARKER")"
    : > "$READY_MARKER"
    log "ready: credentials issued"
}

# --- configuration checks ----------------------------------------------------------

duration_seconds() {
    # $1 = an OpenBao duration ("24h", "90m", "1h30m", or bare seconds). Echoes the
    # value in seconds, or nothing at all when the string is not one this understands --
    # callers treat "nothing" as "cannot check", never as zero.
    value=$1
    if printf '%s' "$value" | grep -q '^[0-9][0-9]*$'; then
        printf '%s' "$value"
        return 0
    fi
    total=0
    matched=0
    while [ -n "$value" ]; do
        number=$(printf '%s' "$value" | sed -n 's/^\([0-9][0-9]*\).*/\1/p')
        if [ -z "$number" ]; then
            matched=0
            break
        fi
        rest=${value#"$number"}
        case $(printf '%s' "$rest" | cut -c1) in
            s) factor=1 ;;
            m) factor=60 ;;
            h) factor=3600 ;;
            d) factor=86400 ;;
            *)
                matched=0
                break
                ;;
        esac
        total=$((total + number * factor))
        matched=1
        value=${rest#?}
    done
    if [ "$matched" -eq 1 ]; then
        printf '%s' "$total"
    fi
    return 0
}

check_rotation_fits_in_the_secret_id_ttl() {
    # The two halves of the rotation design are set in different units, in different
    # files: the TTL is an OpenBao duration in this script, the interval is raw seconds
    # in the compose overlay. Nothing ties them together, so an operator who shortens
    # one and not the other gets secret IDs that expire hours before their replacements
    # are written -- and the symptom is api/worker failing authentication long after,
    # nowhere near the setting that caused it. Refuse to start instead.
    # Name/value pairs rather than bare values: an error that says only the bad value
    # leaves the operator guessing which of the two settings it came from.
    for pair in \
        "OPENBAO_ROTATE_INTERVAL_SECONDS=${ROTATE_INTERVAL_SECONDS}" \
        "OPENBAO_REVOKE_GRACE_SECONDS=${REVOKE_GRACE_SECONDS}"; do
        name=${pair%%=*}
        value=${pair#*=}
        if ! printf '%s' "$value" | grep -q '^[0-9][0-9]*$'; then
            err "${name} must be a whole number of seconds; got '${value}'"
            return 1
        fi
    done

    # The grace has a floor as well as a ceiling. It exists to outlast the *worker's*
    # backend-config cache, so a value below that cuts off a worker that has not yet
    # refreshed it -- the exact mid-flight authentication failure the grace prevents,
    # and one whose symptom appears in the worker rather than here. Zero would be the
    # worst case and nothing rejected it before this check.
    #
    # The worker specifically, not "api and worker": the API's client cache has no TTL
    # to bound (see docs/features/openbao-internal.md), so this number is not a
    # guarantee about it either way.
    if [ "$REVOKE_GRACE_SECONDS" -lt "$MIN_REVOKE_GRACE_SECONDS" ]; then
        err "OPENBAO_REVOKE_GRACE_SECONDS='${REVOKE_GRACE_SECONDS}' is shorter than the"
        err "worker's backend-config cache (${MIN_REVOKE_GRACE_SECONDS}s), so a worker"
        err "still holding the previous secret ID would lose authentication before it"
        err "refreshed. Raise it to at least ${MIN_REVOKE_GRACE_SECONDS}."
        return 1
    fi

    ttl_seconds=$(duration_seconds "$SECRET_ID_TTL")
    if [ -z "$ttl_seconds" ]; then
        log "cannot parse OPENBAO_SECRET_ID_TTL='${SECRET_ID_TTL}'; leaving the"
        log "rotation-interval check to OpenBao's own validation"
        return 0
    fi
    if [ "$ttl_seconds" -eq 0 ]; then
        # 0 is OpenBao's "never expires". That is the pre-rotation Vault behaviour this
        # replaced, so it is worth saying out loud -- but rotation still revokes the
        # superseded IDs, so it is not a reason to refuse to start.
        err "OPENBAO_SECRET_ID_TTL='${SECRET_ID_TTL}' means secret IDs never expire;"
        err "rotation still revokes superseded ones, but nothing bounds a leaked copy"
        err "that is never superseded."
        return 0
    fi

    needed=$((ROTATE_INTERVAL_SECONDS + REVOKE_GRACE_SECONDS))
    if [ "$needed" -ge "$ttl_seconds" ]; then
        err "OPENBAO_SECRET_ID_TTL='${SECRET_ID_TTL}' (${ttl_seconds}s) is not longer"
        err "than one rotation cycle: OPENBAO_ROTATE_INTERVAL_SECONDS"
        err "(${ROTATE_INTERVAL_SECONDS}s) plus OPENBAO_REVOKE_GRACE_SECONDS"
        err "(${REVOKE_GRACE_SECONDS}s) is ${needed}s. Every secret ID would expire"
        err "before its replacement was written, and api/worker would fail to"
        err "authenticate between rotations. Raise the TTL or shorten the interval."
        return 1
    fi
    return 0
}

# --- startup -----------------------------------------------------------------------

wait_for_openbao() {
    attempt=0
    while [ "$attempt" -lt 150 ]; do
        rc=0
        bao status -format=json >/dev/null 2>&1 || rc=$?
        # 0 = unsealed, 2 = sealed (which includes "not yet initialized"). Either way the
        # server answered, which is all this loop waits for.
        if [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ]; then
            return 0
        fi
        attempt=$((attempt + 1))
        sleep 2
    done
    err "OpenBao did not become reachable at ${BAO_ADDR}"
    return 1
}

# What to do with the recovery shares. A quorum of one cannot be split between
# people, so it gets different advice.
recovery_custody_advice() {
    if [ "$RECOVERY_THRESHOLD" = 1 ]; then
        log "  Move them off this host. With a threshold of 1, whoever holds any"
        log "  one share makes the quorum alone, so guard each one accordingly."
    else
        log "  Move them off this host, and give each share to a different person"
        log "  so that no one of them can act alone."
    fi
}

initialize_if_needed() {
    # Sets ROOT_TOKEN when this run performed the initialization; leaves it empty
    # otherwise. The root token is never written to disk.
    ROOT_TOKEN=""
    status_json=$(bao status -format=json 2>/dev/null || true)
    if [ "$(json_bool "$status_json" initialized)" != "false" ]; then
        return 0
    fi

    log "OpenBao is not initialized - initializing"
    init_json=$(bao operator init \
        -recovery-shares="$RECOVERY_SHARES" \
        -recovery-threshold="$RECOVERY_THRESHOLD" \
        -format=json)

    ROOT_TOKEN=$(json_str "$init_json" root_token)
    if [ -z "$ROOT_TOKEN" ]; then
        err "could not parse the root token out of the init response"
        return 1
    fi

    mkdir -p "$RECOVERY_DIR"
    # Persist the recovery material with the root token stripped: it is revoked at the
    # end of this run, so keeping a copy would be misleading rather than useful.
    printf '%s' "$init_json" \
        | sed 's/"root_token"[[:space:]]*:[[:space:]]*"[^"]*"/"root_token": "<revoked after bootstrap>"/' \
        > "${RECOVERY_DIR}/init.json"
    chmod 600 "${RECOVERY_DIR}/init.json"

    log ""
    log "================================================================"
    log "  RECOVERY KEYS were written to ${RECOVERY_DIR}/init.json"
    log "  (${RECOVERY_SHARES} shares; any ${RECOVERY_THRESHOLD} of them make the quorum)."
    log ""
    recovery_custody_advice
    log "  They are the quorum for OpenBao's root-token ceremony, and they"
    log "  do NOT decrypt storage - losing the seal key still loses the data."
    log ""
    log "  NOTE: since OpenBao 2.6.0 they are not sufficient on their own."
    log "  'bao operator generate-root' now calls the authenticated"
    log "  /sys/generate-root-token endpoint, so the ceremony needs a token"
    log "  before it can issue one and answers 403 with the keys alone."
    log "  See docs/features/openbao-internal.md."
    log "================================================================"
    log ""
}

authenticate() {
    # Prefer the scoped bootstrap AppRole; fall back to the root token only on the run
    # that created it.
    if [ -s "$BOOTSTRAP_ROLE_ID_FILE" ] && [ -s "$BOOTSTRAP_SECRET_ID_FILE" ]; then
        login_json=$(bao write -format=json auth/approle/login \
            role_id="$(cat "$BOOTSTRAP_ROLE_ID_FILE")" \
            secret_id="$(cat "$BOOTSTRAP_SECRET_ID_FILE")" 2>/dev/null || true)
        token=$(json_str "$login_json" client_token)
        if [ -n "$token" ]; then
            BAO_TOKEN="$token"
            export BAO_TOKEN
            log "authenticated with the ${BOOTSTRAP_ROLE} AppRole"
            return 0
        fi
        err "the stored ${BOOTSTRAP_ROLE} credentials no longer work"
    fi

    if [ -n "${ROOT_TOKEN:-}" ]; then
        BAO_TOKEN="$ROOT_TOKEN"
        export BAO_TOKEN
        log "authenticated with the initial root token (first run)"
        return 0
    fi

    err "no usable credential: OpenBao is initialized but the ${BOOTSTRAP_ROLE}"
    err "credentials are missing or rejected, and there is no root token."
    err ""
    err "The recovery keys in ${RECOVERY_DIR} are NOT enough on their own:"
    err "since OpenBao 2.6.0 'bao operator generate-root' calls the authenticated"
    err "/sys/generate-root-token endpoint and answers 403 without a token."
    err "See docs/features/openbao-internal.md before planning a recovery."
    return 1
}

# --- provisioning ------------------------------------------------------------------

ensure_kv_mount() {
    if bao secrets list 2>/dev/null | grep -q "^${KV_MOUNT}/"; then
        log "KV v2 already enabled at '${KV_MOUNT}'"
    else
        log "enabling KV v2 at '${KV_MOUNT}'"
        bao secrets enable -path="$KV_MOUNT" -version=2 kv
    fi
}

ensure_transit_mount() {
    # Transit wraps the per-version keys of managed Terraform/OpenTofu state
    # (one key per organization, created by the API on first use). Only a
    # bootstrap policy written by this release may enable it: an OpenBao set up
    # earlier keeps its older bootstrap policy (it changes only while the root
    # token exists), so there this warns instead of failing. Such a deployment
    # uses the platform key for managed state instead, by configuration
    # (HEGEMONY_TF_STATE_KEY_BACKEND=none); the API never switches on its own.
    if bao secrets list 2>/dev/null | grep -q "^${TRANSIT_MOUNT}/"; then
        log "Transit already enabled at '${TRANSIT_MOUNT}'"
    elif transit_error=$(bao secrets enable -path="$TRANSIT_MOUNT" transit 2>&1); then
        log "enabled Transit at '${TRANSIT_MOUNT}' (managed state keys)"
    else
        err "could not enable Transit at '${TRANSIT_MOUNT}': $(printf '%s' "$transit_error" | head -n 1)"
        err "An OpenBao set up before Transit support keeps a bootstrap policy that cannot"
        err "enable it. For managed Terraform/OpenTofu state, set"
        err "HEGEMONY_TF_STATE_KEY_BACKEND=none and HEGEMONY_TF_STATE_ENCRYPTION_KEY"
        err "(see docs/features/terraform-state.md, 'Encryption and Keys')."
    fi
}

ensure_approle_auth() {
    if bao auth list 2>/dev/null | grep -q "^approle/"; then
        log "AppRole auth already enabled"
    else
        log "enabling AppRole auth"
        bao auth enable approle
    fi
}

verify_audit_device() {
    # A check, not a fallback. OpenBao refuses to enable an audit device over the API:
    #
    #   cannot enable audit device via API; use declarative, config-based audit
    #   device management instead
    #
    # so config.hcl's audit stanza is the only way in, and there is nothing this script
    # could do to repair a missing one. It therefore fails the bootstrap instead: a
    # bundled secret store that hands out credentials with no audit trail is a real gap,
    # and a run that stops before issuing them is recoverable by fixing the config,
    # where one that carries on is silently unaudited from then on.
    #
    # Needs the root token - the bootstrap policy deliberately has no sys/audit access.
    # Later runs authenticate with that AppRole and cannot check, so they skip: the
    # verification that matters is the one on the boot that provisions everything.
    [ -n "${ROOT_TOKEN:-}" ] || return 0
    if ! devices=$(bao audit list -format=json 2>&1); then
        err "could not list audit devices: ${devices}"
        return 1
    fi
    # Match on "is there any device at all", never on a path. The declarative stanza's
    # path is its second label ("to-stdout"), while "file" is only its type -- grepping
    # for a path called file/ is what made this miss a device that was already active
    # and then attempt an enable the server was always going to reject.
    case "$devices" in
        "" | "{}" | "null")
            err "no audit device is enabled, and one cannot be enabled through the API."
            err "check the audit stanza in deploy/openbao/config.hcl and the server log."
            return 1
            ;;
    esac
    log "audit device active"
}

write_policies() {
    log "writing policies"
    bao policy write "$API_ROLE" "${POLICY_DIR}/api.hcl"
    bao policy write "$WORKER_ROLE" "${POLICY_DIR}/worker.hcl"
    # The bootstrap policy is only writable while we hold the root token: its own policy
    # deliberately excludes sys/policies/acl/hegemony-bootstrap, so a compromised
    # bootstrap credential cannot widen itself.
    if [ -n "${ROOT_TOKEN:-}" ]; then
        bao policy write "$BOOTSTRAP_ROLE" "${POLICY_DIR}/bootstrap.hcl"
    fi
}

write_role() {
    # $1 = role name, $2 = policy list, $3 = secret_id_ttl
    if [ -n "$BOUND_CIDRS" ]; then
        bao write "auth/approle/role/$1" \
            token_policies="$2" \
            token_ttl="$TOKEN_TTL" \
            token_max_ttl="$TOKEN_MAX_TTL" \
            secret_id_ttl="$3" \
            secret_id_bound_cidrs="$BOUND_CIDRS" \
            token_bound_cidrs="$BOUND_CIDRS" > /dev/null
    else
        bao write "auth/approle/role/$1" \
            token_policies="$2" \
            token_ttl="$TOKEN_TTL" \
            token_max_ttl="$TOKEN_MAX_TTL" \
            secret_id_ttl="$3" > /dev/null
    fi
}

write_roles() {
    log "creating/updating AppRoles (token_ttl=${TOKEN_TTL}, secret_id_ttl=${SECRET_ID_TTL}, cidrs=${BOUND_CIDRS:-none})"
    write_role "$API_ROLE" "$API_ROLE" "$SECRET_ID_TTL"
    write_role "$WORKER_ROLE" "$WORKER_ROLE" "$SECRET_ID_TTL"
    if [ -n "${ROOT_TOKEN:-}" ]; then
        # The bootstrap role's secret ID deliberately does NOT expire, and that is a
        # deliberate trade rather than an oversight. It is this container's only way
        # back in once the root token is revoked, so an expiring one would lock the
        # deployment out of its own provisioning whenever the stack stayed down longer
        # than the TTL -- recoverable only through the recovery keys. Instead it is
        # re-minted on every run (below) and the superseded accessor destroyed, so a
        # leaked copy still stops working; it just never expires on a clock.
        write_role "$BOOTSTRAP_ROLE" "$BOOTSTRAP_ROLE" "0"
    fi
}

# --- credential rotation -----------------------------------------------------------

mint_secret_id() {
    # $1 = role. Echoes "<secret_id> <accessor>".
    resp=$(bao write -f -format=json "auth/approle/role/$1/secret-id")
    secret_id=$(json_str "$resp" secret_id)
    accessor=$(json_str "$resp" secret_id_accessor)
    if [ -z "$secret_id" ] || [ -z "$accessor" ]; then
        err "could not mint a secret ID for $1"
        return 1
    fi
    printf '%s %s' "$secret_id" "$accessor"
}

# Superseded accessors waiting to be destroyed, as space-separated "<role>/<accessor>"
# pairs. Accessors are UUIDs and role names carry no slash, so the first slash splits
# them unambiguously.
PENDING_REVOKE=""

queue_stale_secret_ids() {
    # $1 = role, $2 = the accessor to keep.
    #
    # Collect only; destroying is destroy_queued_secret_ids' job. Splitting the two is
    # what lets every role's replacement credential be written before any waiting
    # starts, so the grace is paid once for the whole run rather than once per role.
    # Exit status and output are kept apart, because they mean different things and
    # collapsing them is how a broken LIST would look like an empty one.
    #
    # Emptiness is only half the test, though, and the weaker half: `[]` and
    # `{"keys":[]}` are non-empty strings that parse to no accessors. What actually
    # tells a good response from a bad one is whether the secret ID this run just
    # minted appears in it -- the caller minted it moments ago, so a list without it
    # is not describing this role. That check is below, after parsing.
    #
    # stderr goes to a file rather than into the variable: on success this output is
    # parsed for accessors, and a warning line merged into it could contribute a
    # quoted string that is not one.
    stderr_file=$(mktemp)
    rc=0
    list_json=$(bao list -format=json "auth/approle/role/$1/secret-id" 2>"$stderr_file") || rc=$?

    if [ "$rc" -ne 0 ] || [ -z "$list_json" ]; then
        # Loud, but not fatal: the credentials this run wrote are already valid, and
        # failing here would leave api and worker without a ready OpenBao over what is
        # only deferred cleanup. The next rotation lists again and catches up.
        err "could not list secret-id accessors for $1 (bao exited ${rc}); superseded"
        err "secret IDs for that role stay valid until a later run revokes them."
        while IFS= read -r line; do
            [ -n "$line" ] && err "  bao: ${line}"
        done < "$stderr_file"
        rm -f "$stderr_file"
        return 0
    fi
    rm -f "$stderr_file"

    # Buffered rather than appended straight to PENDING_REVOKE: nothing this response
    # names is trustworthy until the accessor this run just minted is found in it.
    queued=""
    found_keep=0
    for accessor in $(json_strings "$list_json"); do
        if [ "$accessor" = "$2" ]; then
            found_keep=1
            continue
        fi
        # Guard against an object-shaped response ({"keys": [...]}) rather than the bare
        # array the CLI prints today: "keys" is a field name, not an accessor.
        [ "$accessor" = "keys" ] && continue
        queued="${queued} $1/${accessor}"
    done

    if [ "$found_keep" -eq 0 ]; then
        # The role's own list does not contain the secret ID this run just minted, so
        # the response does not describe the state we know to be true. This is the case
        # the emptiness check above cannot see: `[]` and `{"keys":[]}` are non-empty
        # strings that parse to no accessors at all, so they reach here rather than
        # being caught as a failed call.
        #
        # Discard what it named instead of acting on it. Revoking an accessor listed by
        # a response this untrustworthy could destroy a credential a reader is holding,
        # which is worse than deferring cleanup to the next run.
        err "the secret ID just minted for $1 is missing from that role's accessor"
        err "list, so the response does not reflect what this run did. Skipping"
        err "revocation for $1 rather than acting on it; the next run lists again."
        return 0
    fi

    PENDING_REVOKE="${PENDING_REVOKE}${queued}"
}

destroy_queued_secret_ids() {
    # $1 = seconds to wait before revoking.
    #
    # This is what stops every secret ID ever issued from staying valid forever. The
    # grace period matters: a process that has not yet re-read its credential file is
    # still using the previous secret ID, and revoking it immediately would break
    # authentication mid-flight. One wait covers every queued role, because every
    # replacement credential is already on disk by the time this runs.
    [ -n "$PENDING_REVOKE" ] || return 0

    if [ "$1" -gt 0 ]; then
        log "waiting ${1}s before revoking superseded secret IDs"
        sleep "$1"
    fi

    for entry in $PENDING_REVOKE; do
        role=${entry%%/*}
        accessor=${entry#*/}
        if bao write "auth/approle/role/${role}/secret-id-accessor/destroy" \
            secret_id_accessor="$accessor" > /dev/null 2>&1; then
            log "revoked superseded secret ID for ${role}"
        else
            err "could not revoke a superseded secret ID for ${role}"
        fi
    done
    PENDING_REVOKE=""
}

issue_component_credentials() {
    # $1 = role, $2 = role-id file, $3 = secret-id file
    role_id=$(bao read -field=role_id "auth/approle/role/$1/role-id")
    minted=$(mint_secret_id "$1")
    secret_id=${minted% *}
    accessor=${minted#* }

    write_secret_file "$2" "$role_id"
    write_secret_file "$3" "$secret_id"
    log "wrote fresh credentials for $1"

    queue_stale_secret_ids "$1" "$accessor"
}

issue_bootstrap_credentials() {
    # Re-minted on every run, so a leaked copy stops working at the next rotation even
    # though the secret ID itself does not expire (see write_roles). No grace period:
    # this container is the only reader, and it has already written the new value.
    mkdir -p "$BOOTSTRAP_CREDS_DIR"
    role_id=$(bao read -field=role_id "auth/approle/role/${BOOTSTRAP_ROLE}/role-id")
    minted=$(mint_secret_id "$BOOTSTRAP_ROLE")
    printf '%s\n' "$role_id" > "$BOOTSTRAP_ROLE_ID_FILE"
    printf '%s\n' "${minted% *}" > "$BOOTSTRAP_SECRET_ID_FILE"
    chmod 600 "$BOOTSTRAP_ROLE_ID_FILE" "$BOOTSTRAP_SECRET_ID_FILE"
    log "stored ${BOOTSTRAP_ROLE} credentials for later runs"

    # Queued and flushed immediately, with no grace: this container is the only reader
    # and it has already written the new value, so nothing is holding the old one.
    queue_stale_secret_ids "$BOOTSTRAP_ROLE" "${minted#* }"
    destroy_queued_secret_ids 0
}

revoke_root_token() {
    # Only after proving the replacement credential works. Revoking first and failing
    # second would leave the deployment recoverable only through the recovery keys.
    [ -n "${ROOT_TOKEN:-}" ] || return 0

    verify_json=$(bao write -format=json auth/approle/login \
        role_id="$(cat "$BOOTSTRAP_ROLE_ID_FILE")" \
        secret_id="$(cat "$BOOTSTRAP_SECRET_ID_FILE")" 2>/dev/null || true)
    if [ -z "$(json_str "$verify_json" client_token)" ]; then
        err "the ${BOOTSTRAP_ROLE} credentials do not work - KEEPING the root token"
        err "so this deployment stays recoverable. Investigate before relying on it."
        return 0
    fi

    if BAO_TOKEN="$ROOT_TOKEN" bao token revoke -self >/dev/null 2>&1; then
        log "initial root token revoked"
    else
        err "could not revoke the initial root token - revoke it by hand"
    fi
    ROOT_TOKEN=""
}

# --- main ---------------------------------------------------------------------------

log "=== OpenBao bootstrap ==="
log "BAO_ADDR: ${BAO_ADDR}"

check_rotation_fits_in_the_secret_id_ttl

mkdir -p "$CREDS_DIR" "$BOOTSTRAP_CREDS_DIR" "$RECOVERY_DIR"

wait_for_openbao
initialize_if_needed
authenticate

ensure_kv_mount
ensure_transit_mount
ensure_approle_auth
verify_audit_device
write_policies
write_roles

issue_bootstrap_credentials
issue_component_credentials "$API_ROLE" "$API_ROLE_ID_FILE" "$API_SECRET_ID_FILE"
issue_component_credentials "$WORKER_ROLE" "$WORKER_ROLE_ID_FILE" "$WORKER_SECRET_ID_FILE"

revoke_root_token

# Everything api and worker need is on disk now. Announce it here rather than after the
# revoke grace below: that wait is minutes long, and on any run other than the very
# first there is always something to revoke, so deferring the marker until afterwards
# is what made openbao-init report unhealthy on every restart -- taking api and worker,
# which gate on its health, down with it.
mark_ready

log "=== bootstrap complete ==="
log "KV v2 mount: ${KV_MOUNT}/"
log "credentials: ${CREDS_DIR}"

# Last, and deliberately so: nothing waits on this.
destroy_queued_secret_ids "$REVOKE_GRACE_SECONDS"
