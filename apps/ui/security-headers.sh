#!/bin/sh

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Writes the security response headers the UI's nginx sends, for
# nginx.conf to include. The nginx image runs it from /docker-entrypoint.d at
# every container start, so it reads the container's environment; the image
# also runs it once at build time, so the file exists when the entrypoint is
# bypassed.
#
# Always sent:
#   X-Content-Type-Options, X-Frame-Options, Referrer-Policy,
#   Permissions-Policy, and a Content-Security-Policy limited to what the UI
#   cannot break: frame-ancestors, base-uri and object-src.
# Report-only, so a browser logs a violation instead of blocking it:
#   the full Content-Security-Policy. It names the Keycloak realm the browser
#   signs in at, from HEGEMONY_KEYCLOAK_PUBLIC_ISSUER, else
#   HEGEMONY_KEYCLOAK_ISSUER (the API's own fallback for the browser).
#   HEGEMONY_UI_CSP_ENFORCE=true enforces it instead, in place of the
#   limited one.
# Opt-in:
#   Strict-Transport-Security, when HEGEMONY_UI_HSTS_MAX_AGE holds a number of
#   seconds. It is for the TLS proxy in front to decide: a browser that has
#   seen it refuses to let anyone click through a certificate warning, which
#   the self-signed certificate of the bundled HTTPS overlay always raises.

set -eu

# A warning as one JSON line, like the rest of the stack's logs
# (packages/core/logging_setup.py), so the log shipper reads its level. The
# message may hold an environment value: backslashes and quotes are escaped,
# and control characters become spaces.
warn() {
  msg="$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\000-\037' ' ')"
  printf '{"ts":"%s","level":"WARNING","logger":"hegemony.ui.security_headers","msg":"%s"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)" "$msg" >&2
}

out="${HEGEMONY_SECURITY_HEADERS_FILE:-/etc/nginx/snippets/security-headers.conf}"

issuer="${HEGEMONY_KEYCLOAK_PUBLIC_ISSUER:-${HEGEMONY_KEYCLOAK_ISSUER:-}}"
issuer="${issuer%/}"
keycloak=""
if [ -n "$issuer" ]; then
  # The value lands in a CSP source list and in a quoted nginx string, so it
  # may hold URL characters and nothing else.
  if printf '%s' "$issuer" | grep -Eq '^https?://[A-Za-z0-9.:_/-]+$'; then
    # The trailing slash makes the path a prefix: the realm's token, userinfo
    # and discovery URLs all sit below it.
    keycloak=" $issuer/"
  else
    warn "the Keycloak issuer '$issuer' is not a plain http(s) URL, so it is left out of the report-only policy"
  fi
fi

hsts=""
max_age="${HEGEMONY_UI_HSTS_MAX_AGE:-}"
if [ -n "$max_age" ]; then
  case "$max_age" in
    *[!0-9]*)
      warn "HEGEMONY_UI_HSTS_MAX_AGE='$max_age' is not a number of seconds; Strict-Transport-Security is not sent"
      ;;
    *)
      hsts="add_header Strict-Transport-Security \"max-age=$max_age\" always;"
      ;;
  esac
fi

csp_full="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'$keycloak; frame-src 'self'$keycloak; worker-src 'self' blob:; manifest-src 'self'; form-action 'self'; frame-ancestors 'self'; base-uri 'self'; object-src 'none'"
csp="add_header Content-Security-Policy \"frame-ancestors 'self'; base-uri 'self'; object-src 'none'\" always;"
csp_report_only="add_header Content-Security-Policy-Report-Only \"$csp_full\" always;"
enforce="${HEGEMONY_UI_CSP_ENFORCE:-false}"
case "$enforce" in
  true)
    csp="add_header Content-Security-Policy \"$csp_full\" always;"
    csp_report_only=""
    ;;
  false) ;;
  *)
    warn "HEGEMONY_UI_CSP_ENFORCE='$enforce' is neither true nor false; the full Content-Security-Policy stays report-only"
    ;;
esac

# A container whose file system is read-only, or that runs as another user,
# cannot rewrite the file: it keeps the one written at build time, with the
# defaults, rather than failing to start. nginx's own entrypoint scripts skip
# the same way. The check is a test write, because root passes "test -w" even
# on a read-only file system.
tmp="$out.$$"
if ! (mkdir -p "$(dirname "$out")" && printf '' > "$tmp") 2>/dev/null; then
  warn "cannot write $out; the headers written at build time stay in force"
  exit 0
fi

cat > "$tmp" <<EOF
# Written by security-headers.sh at container start; edits are overwritten.
# "always" sends them on error responses too.
add_header X-Content-Type-Options "nosniff" always;
add_header X-Frame-Options "SAMEORIGIN" always;
add_header Referrer-Policy "same-origin" always;
add_header Permissions-Policy "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), hid=(), midi=()" always;
$csp
$csp_report_only
$hsts
EOF
mv -f "$tmp" "$out"
