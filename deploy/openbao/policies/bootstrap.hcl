# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Policy for the openbao-init bootstrap container.
#
# The initial root token is used exactly once — to provision this role — and is then
# revoked. Every later bootstrap run authenticates with this AppRole instead, so the
# capabilities below are the complete set the provisioning flow needs and nothing more.
# There is no `sys/*` wildcard, so this credential cannot mount arbitrary secret
# engines or add an audit device.
#
# WHAT IT DOES NOT BUY YOU. This credential is not a barrier against reading secrets,
# and no arrangement of paths below could make it one. openbao-init *issues* the api
# and worker AppRole secret IDs and writes them to the shared credentials volume, so
# the container necessarily holds credentials that can read the whole `hegemony/` KV
# tree — before any question of policy. Two of the grants below are independently
# sufficient as well: write access to `sys/policies/acl/hegemony-api` can widen that
# role, and write access to `auth/approle/role/hegemony-api` can change which policies
# a login gets. Both are needed for the provisioning this container exists to do.
#
# So the honest statement of the boundary is: whoever can read the
# `openbao-bootstrap-creds` volume is effectively an administrator of the bundled
# store. What the AppRole buys over a stored root token is that the credential is
# short-lived, rotated on a timer, bound to the OpenBao network's CIDR, and revocable
# without re-initialising the server. That is worth having; the containment this
# header used to claim was never true, and is not what to rely on.
#
# The volume is mounted by openbao-init and by nothing else -- pinned by
# tests/deploy/test_openbao_hardening.py -- and that mount is the control that matters.

# Read the mount table, and manage only Hegemony's own mounts (KV v2 and Transit).
path "sys/mounts" {
  capabilities = ["read"]
}
path "sys/mounts/hegemony" {
  capabilities = ["create", "read", "update"]
}
# Transit, for the keys of managed Terraform/OpenTofu state.
path "sys/mounts/transit" {
  capabilities = ["create", "read", "update"]
}

# Read the auth table, and enable only the AppRole method.
path "sys/auth" {
  capabilities = ["read"]
}
path "sys/auth/approle" {
  capabilities = ["create", "read", "update"]
}

# Write only Hegemony's own policies. Scoped by prefix so this credential cannot rewrite
# its own policy to widen itself.
path "sys/policies/acl/hegemony-api" {
  capabilities = ["create", "read", "update"]
}
path "sys/policies/acl/hegemony-worker" {
  capabilities = ["create", "read", "update"]
}

# Manage the Hegemony AppRoles: read role IDs, mint secret IDs, and destroy superseded
# ones by accessor. LIST on .../secret-id is what makes the revoke-on-rotate step
# possible — without it, every secret ID ever issued would stay valid.
path "auth/approle/role/hegemony-api" {
  capabilities = ["create", "read", "update"]
}
path "auth/approle/role/hegemony-worker" {
  capabilities = ["create", "read", "update"]
}
# Deliberately NOT auth/approle/role/hegemony-bootstrap: this credential must not be
# able to rewrite its own role. Only the initial root token creates that role, and the
# wildcards below still let this credential read its own role ID and rotate its own
# secret ID, which is all the rotation loop needs.
path "auth/approle/role/+/role-id" {
  capabilities = ["read"]
}
path "auth/approle/role/+/secret-id" {
  capabilities = ["create", "update", "list"]
}
path "auth/approle/role/+/secret-id-accessor/destroy" {
  capabilities = ["update"]
}

# Inspect and drop its own token.
path "auth/token/lookup-self" {
  capabilities = ["read"]
}
path "auth/token/revoke-self" {
  capabilities = ["update"]
}
