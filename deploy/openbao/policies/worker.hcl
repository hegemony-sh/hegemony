# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Policy for Hegemony Worker
# Read-only access to secrets (for runtime resolution)

# KV v2 secrets - read operations only
path "hegemony/data/orgs/*" {
  capabilities = ["read"]
}

# KV v2 secrets - list metadata (to check existence)
path "hegemony/metadata/orgs/*" {
  capabilities = ["list", "read"]
}
