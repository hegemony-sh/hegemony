#!/bin/bash

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# keycloak-start.sh MODE [ARG...]
#
# The keycloak service's entrypoint (docker-compose.auth.yml). It picks the
# address Keycloak names itself by, then runs kc.sh with the service's command.
#
# Keycloak in production mode (`start`) refuses to start unless it has a fixed
# hostname or hostname checks are off. So when KC_HOSTNAME_STRICT is true and
# KC_HOSTNAME is not set, the hostname is taken from
# HEGEMONY_KEYCLOAK_PUBLIC_ISSUER, the address the browser already signs in at:
# https://auth.example.com:5444/realms/hegemony gives
# KC_HOSTNAME=https://auth.example.com:5444. That is the https overlay's
# address, and http://localhost:8081 through an SSH tunnel.
#
# Calls from inside the stack keep working: Keycloak still answers at
# http://keycloak:8081, and only names the public address in the tokens it
# issues. The API accepts either issuer for service tokens and fetches signing
# keys from the internal address (apps/api/auth/jwt_validator.py).
#
# With KC_HOSTNAME_STRICT false (the dev stack, start-dev) nothing changes:
# Keycloak takes its address from each request, as before. A KC_HOSTNAME the
# operator sets is always passed on as it is.
#
# KEYCLOAK_KC_SH names kc.sh; only tests set it.
set -euo pipefail

KC_SH="${KEYCLOAK_KC_SH:-/opt/keycloak/bin/kc.sh}"

# Compose passes an unset setting as an empty value; Keycloak must not see an
# empty hostname.
if [ -z "${KC_HOSTNAME:-}" ]; then
  unset KC_HOSTNAME
fi

# Any letter case counts as true. A case pattern rather than ${var,,}: the
# tests run this script with the host's bash, which is 3.2 on macOS.
strict=false
case "${KC_HOSTNAME_STRICT:-}" in
  [Tt][Rr][Uu][Ee]) strict=true ;;
esac
if [ -z "${KC_HOSTNAME:-}" ] && [ "$strict" = "true" ]; then
  issuer="${HEGEMONY_KEYCLOAK_PUBLIC_ISSUER:-}"
  case "$issuer" in
    http://?*/realms/?* | https://?*/realms/?*)
      KC_HOSTNAME="${issuer%%/realms/*}"
      export KC_HOSTNAME
      echo "keycloak-start: KC_HOSTNAME=$KC_HOSTNAME (from HEGEMONY_KEYCLOAK_PUBLIC_ISSUER)"
      ;;
    *)
      echo "keycloak-start: KC_HOSTNAME_STRICT=true needs a hostname. Set" \
        "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER to the browser's realm URL" \
        "(https://auth.example.com/realms/hegemony), or set KC_HOSTNAME." \
        "Got HEGEMONY_KEYCLOAK_PUBLIC_ISSUER='$issuer'." >&2
      exit 1
      ;;
  esac
fi

exec "$KC_SH" "$@"
