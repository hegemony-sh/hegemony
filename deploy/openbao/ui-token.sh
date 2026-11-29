#!/bin/sh
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Print a login token for the bundled OpenBao's web UI.
#
# There is no root token to hand out. bootstrap.sh revokes the initial one on purpose: a
# permanent root token sitting on a Docker volume is exactly what the AppRole
# arrangement exists to avoid.
#
# The recovery keys cannot mint a replacement either, and that is a change rather than
# an oversight. Since OpenBao 2.6.0 `bao operator generate-root` calls the
# *authenticated* /sys/generate-root-token endpoint instead of the deprecated
# unauthenticated /sys/generate-root one, so the ceremony now needs a token before it
# can issue one. Run with no token at all it answers:
#
#     Error initializing root generation: Error making API request.
#     URL: PUT https://openbao:8200/v1/sys/generate-root-token/attempt
#     Code: 403. Errors:
#     * permission denied
#
# See https://openbao.org/docs/commands/operator/generate-root/ -- "the new and
# authenticated /sys/generate-root-token endpoint instead of the deprecated and
# unauthenticated /sys/generate-root endpoint".
#
# So this hands back what does exist, and what someone opening the UI actually wants: a
# login with the same hegemony-api AppRole the Hegemony API authenticates with. Its
# policy covers Hegemony's own KV tree -- browse, read, write -- and nothing else, so
# the UI's administrative sections refuse. That is the right amount of access for
# looking at what the platform stored, and it is a dev/demo convenience either way.
#
# The token inherits the role's token_ttl (20m by default), so an abandoned one expires
# on its own.

set -eu

CREDS_DIR="${CREDS_DIR:-/run/secrets}"
ROLE_ID_FILE="${CREDS_DIR}/hegemony_vault_api_role_id"
SECRET_ID_FILE="${CREDS_DIR}/hegemony_vault_api_secret_id"
KV_MOUNT="${KV_MOUNT:-hegemony}"

log() { printf '%s\n' "$*" >&2; }

for file in "$ROLE_ID_FILE" "$SECRET_ID_FILE"; do
    [ -s "$file" ] && continue
    log "openbao-token: no AppRole credentials at ${file}."
    log ""
    log "  openbao-init writes them once it has provisioned OpenBao. If the stack is"
    log "  still coming up, wait for that container to report healthy and try again:"
    log ""
    log "    docker compose ps openbao-init"
    exit 1
done

# The role is bound to the OpenBao network's subnet (OPENBAO_BOUND_CIDRS), for both the
# login and the token's own use. This container sits on that network, so the login
# passes; and the browser's requests arrive through the openbao-ui relay, which is a TCP
# passthrough on the same network, so OpenBao sees the relay's address rather than the
# host's and the token stays usable from a browser outside Docker.
login_json=$(bao write -format=json auth/approle/login \
    role_id="$(cat "$ROLE_ID_FILE")" \
    secret_id="$(cat "$SECRET_ID_FILE")")

token=$(printf '%s' "$login_json" | tr -d '\n' \
    | sed -n 's/.*"client_token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')

if [ -z "$token" ]; then
    log "openbao-token: the AppRole login returned no client_token."
    log "  The credentials may have been superseded by a rotation mid-run; try again."
    exit 1
fi

# lease_duration appears twice in a login response -- once at the top level, where it is
# 0 for an auth request, and once inside "auth", which is the token's actual TTL. Cut to
# the auth object first rather than trusting which one a greedy match lands on.
ttl_seconds=$(printf '%s' "$login_json" | tr -d '\n' \
    | sed 's/.*"auth"[[:space:]]*:[[:space:]]*{//' \
    | sed -n 's/.*"lease_duration"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p')

if [ -n "$ttl_seconds" ] && [ "$ttl_seconds" -gt 0 ] 2>/dev/null; then
    ttl_note="expires in $((ttl_seconds / 60))m"
else
    ttl_note="see 'bao token lookup-self' for its lifetime"
fi

printf '\n'
printf '  OpenBao UI token (%s):\n\n' "$ttl_note"
printf '    %s\n\n' "$token"
printf '  Paste it into the token login at the UI.\n'
printf '  It carries the hegemony-api policy -- the %s/ KV tree and nothing else, so\n' "$KV_MOUNT"
printf '  the administrative sections of the UI will refuse. There is no root token to\n'
printf '  give you: bootstrap revokes it, and OpenBao 2.6 no longer lets the recovery\n'
printf '  keys mint another. See docs/features/openbao-internal.md.\n\n'
printf '  When you are done:  BAO_TOKEN=<token> bao token revoke -self\n\n'
