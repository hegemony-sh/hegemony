# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Policy for the Hegemony API
# Allows create/update/delete on secrets path (for secret management)

# KV v2 secrets - data operations
path "hegemony/data/orgs/*" {
  capabilities = ["create", "update", "read", "delete"]
}

# KV v2 secrets - metadata operations
path "hegemony/metadata/orgs/*" {
  capabilities = ["list", "read", "delete"]
}

# KV v2 secrets - browse (list) the metadata tree from the mount root.
# The glob above does not match the root itself ("hegemony/metadata"), which the
# backend-browse endpoint LISTs first; list-only, so no values are exposed.
path "hegemony/metadata" {
  capabilities = ["list"]
}
path "hegemony/metadata/*" {
  capabilities = ["list"]
}

# KV v2 secrets - delete versions
path "hegemony/delete/orgs/*" {
  capabilities = ["update"]
}

# KV v2 secrets - destroy versions
path "hegemony/destroy/orgs/*" {
  capabilities = ["update"]
}

# Transit - wrap and unwrap the per-version data keys of managed
# Terraform/OpenTofu state. One key per organization
# (hegemony-org-<org id>-tf-state), created on first use; never deleted or
# exported (no delete capability, and Transit keys are not exportable by default).
#
# Creating a key is a write to transit/keys/<name>, which needs "update". A glob
# there ("transit/keys/hegemony-org-*") would also match the paths below a key
# (config, which can allow deletion or export; rotate; trim, which destroys old
# versions and so old states), and "*" is a glob only at the end of a path, so
# no deny rule can carve them out. "+" matches exactly one segment: the key
# itself, never anything below it. It allows creating keys of other names on
# this mount (a create leaves an existing key's settings alone), but using a key
# stays limited to the hegemony-org-* keys below. No "read": nothing reads a
# key's metadata, and a read would show every key on a shared mount.
path "transit/keys/+" {
  capabilities = ["create", "update"]
}
path "transit/datakey/plaintext/hegemony-org-*" {
  capabilities = ["update"]
}
path "transit/decrypt/hegemony-org-*" {
  capabilities = ["update"]
}
