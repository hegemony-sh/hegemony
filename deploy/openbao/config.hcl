# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# OpenBao server configuration for Hegemony's bundled ("internal") secret backend.
#
# Unlike the Vault configuration this replaces, the defaults here are meant to be
# production-shaped rather than dev-shaped: TLS is on, the server auto-unseals from a
# key only it can read, audit logging is active from boot, and the UI is off. What
# remains site-specific is documented in docs/features/openbao-internal.md.

# Integrated storage (Raft), single node.
#
# Not the `file` backend: OpenBao deprecated it and removes it in 2.7.0, so anything
# started on it today would need `bao operator migrate` before that release. Raft is the
# supported single-node choice, and it is what makes `bao operator raft snapshot save`
# available -- the file backend has no snapshot command at all.
#
# The path stays /openbao/file even though this is no longer the file backend, and that
# is deliberate rather than leftover. That directory exists in the openbao image already,
# owned by the uid the server runs as, so Docker initialises the named volume mounted
# there with the right ownership. A fresh path like /openbao/raft would be created
# root-owned and the server -- which does not run as root -- could not write to it.
#
# Growing this to a real cluster means giving each node its own node_id (or setting
# BAO_RAFT_NODE_ID) and adding retry_join blocks. Three nodes, not two.
storage "raft" {
  path    = "/openbao/file"
  node_id = "openbao-1"
}

listener "tcp" {
  address = "0.0.0.0:8200"

  # Certificates are generated on first boot by the openbao-prep container and live on a
  # volume this container mounts read-only. They are self-signed: this encrypts the
  # Docker-network hop and exercises the client's TLS path, it is not identity. Replace
  # with a real certificate in production.
  tls_cert_file   = "/openbao/tls/server.crt"
  tls_key_file    = "/openbao/tls/server.key"
  tls_min_version = "tls12"

  # Load a renewed certificate without a restart. openbao-certs renews the server
  # certificate on a timer, and OpenBao otherwise reads it only at start (or on a
  # SIGHUP, which nothing in this stack can send: the container drops every capability
  # and nothing has the Docker socket). OpenBao polls both files and swaps them in when
  # their contents change; a pair that does not load is ignored and retried on the next
  # poll, so the old certificate keeps serving meanwhile. Needs OpenBao 2.7.0 or newer.
  tls_auto_reload          = true
  tls_auto_reload_interval = "1m"
}

# Static-key auto-unseal. The alternative — Shamir with the unseal key parked in a
# plaintext file that an init container re-reads on every boot — is what this replaces.
#
# Honest limit: the key sits on the same host as the data, so host root gets both. That
# is inherent to any self-contained bundled secret store. The production upgrade is a
# `transit` or KMS seal, where the key lives somewhere else entirely.
#
# Losing this key means losing the data. Recovery keys re-establish admin access; they
# do not decrypt storage.
seal "static" {
  current_key_id = "hegemony-bundled-v1"
  current_key    = "file:///openbao/seal/seal.key"
}

# Audit to the container's stdout, so entries land in `docker compose logs` and cannot
# fill a volume. A blocking audit device stops OpenBao serving requests, which is why
# this is a local sink rather than a network one.
#
# This stanza is the only way to get an audit device: OpenBao refuses `bao audit enable`
# over the API ("use declarative, config-based audit device management instead"), so
# bootstrap.sh can verify the device exists but cannot create one. Two labels, and the
# settings nest in an `options` block -- a one-label form is not the same stanza.
audit "file" "to-stdout" {
  description = "Bundled backend audit log, read with `docker compose logs openbao`."
  options {
    file_path = "stdout"
  }
}

api_addr = "https://openbao:8200"

# Required by Raft: it is the address peers use to reach this node. Single-node today,
# but the setting is not optional even then -- the server refuses to start without it.
cluster_addr = "https://openbao:8201"

# The bundled backend is driven entirely by the Hegemony API; the OpenBao UI would only
# add attack surface, so it stays off wherever this file is the whole story -- which
# means production.
#
# Dev and demo turn it on with BAO_UI=true (OpenBao's own documented override for this
# setting) in docker-compose.openbao-internal-dev.yml and docker-compose.demo.yml,
# rather than by editing this line, so the environments diverge without production
# drifting.
# Serving the UI still does not publish it: reaching it needs the profiled `openbao-ui`
# relay, and getting past its login screen needs a token from `openbao-token`, because
# the root token is revoked at the end of bootstrap.
ui = false

# No disable_mlock here, deliberately: OpenBao has dropped mlock support entirely, and
# the setting is now a hard startup error whichever value it carries --
#
#   error loading configuration: OpenBao has dropped support for mlock.
#
# So the root key CAN be paged to swap, and the protection has to come from the host
# instead: disable swap, or encrypt it. That is a real gap against the Vault this
# replaces, it is not one this config can close, and it is written down in
# docs/features/openbao-internal.md rather than left implicit.
# See https://openbao.org/docs/install/#post-installation-hardening

log_level = "info"
