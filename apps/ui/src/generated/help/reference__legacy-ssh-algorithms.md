<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/reference/legacy-ssh-algorithms.md (transformed for the in-app Help drawer).
-->

# Legacy SSH Algorithms

Hegemony connects to devices and servers with secure SSH algorithms only. Weak
ones are off by default. Two settings turn them on, and nothing else does:

- **On a device.** **Allow legacy SSH algorithms for this device**
  (`access_config.ssh.allow_legacy_ssh`) covers connections to that one device,
  in every step. Its jump host is not affected; a jump host has its own setting
  (`access_config.jump_host.allow_legacy_ssh`). Prefer this: only the old
  device is weakened.
- **On a step.** **Allow legacy SSH algorithms** (`allow_legacy_ssh`), on
  `shell.execute` and on the network-CLI steps, covers every device that step
  connects to, including their jump hosts.

Either way, every run of the flow records what each connection actually used.

This page lists exactly what the setting adds, for each way Hegemony connects.
The lists come from the SSH libraries Hegemony installs, so they match this
release.

## What changes when you turn it on

- **More algorithms are offered, after every secure one.** The connection
  also offers the algorithms listed below as *added*: SHA-1 key exchanges and
  signatures, CBC and 64-bit ciphers, SHA-1 and MD5 MACs, and key exchanges
  whose group size Hegemony cannot check. The *added* lists also name the
  secure algorithms the library leaves off by default, which the setting turns
  on too. Every secure algorithm comes first, in the order listed. So a device that
  supports any secure algorithm still agrees on one; only a device that
  supports none falls back to a weak one, and the run's evidence says which.
- **Small and old keys are accepted.** RSA host and login keys under 2048
  bits, and DSA keys, are no longer refused.
- **Host keys are still checked.** A device must still present the key Hegemony
  trusts for it. The setting never turns off host-key verification.
- **A failed secure connection is never retried weakly.** Without the setting,
  a device that offers only legacy algorithms is refused. Hegemony does not
  fall back on its own.
- **The run says what was used.** The step's `ssh-algorithms` evidence lists,
  for each connection, the key exchange, host key, cipher and MAC it agreed
  on, and names any of them that only this setting allowed
  (`legacy_algorithms`).
- **The run warns when a device did not need it.** A device or jump host that
  has the setting but agreed only on secure algorithms, with a strong host
  key, would have connected the same way without it. The evidence marks that
  connection (`legacy_flag_unneeded`) and the step logs a warning, so you know
  when to turn the setting off. A small login key is the one thing this check
  cannot see.

Use it only for an older device on a network you trust, while the device is
being upgraded. Turn it off again once the device supports modern algorithms.

## Shell steps, asyncssh transport and scrapli transport

### Key exchange

Added by **Allow legacy SSH algorithms**:

- `diffie-hellman-group14-sha224@ssh.com`
- `diffie-hellman-group15-sha256@ssh.com`
- `diffie-hellman-group15-sha384@ssh.com`
- `diffie-hellman-group16-sha384@ssh.com`
- `diffie-hellman-group16-sha512@ssh.com`
- `diffie-hellman-group18-sha512@ssh.com`
- `rsa2048-sha256`
- `gss-gex-sha256`
- `gss-group14-sha1`
- `diffie-hellman-group-exchange-sha256`
- `diffie-hellman-group14-sha1`
- `gss-gex-sha1`
- `gss-group1-sha1`
- `diffie-hellman-group-exchange-sha224@ssh.com`
- `diffie-hellman-group-exchange-sha384@ssh.com`
- `diffie-hellman-group-exchange-sha512@ssh.com`
- `diffie-hellman-group-exchange-sha1`
- `diffie-hellman-group1-sha1`
- `rsa1024-sha1`

Offered by default, in order: `gss-curve25519-sha256`, `gss-curve448-sha512`, `gss-nistp521-sha512`, `gss-nistp384-sha384`, `gss-nistp256-sha256`, `gss-1.3.132.0.10-sha256`, `gss-group14-sha256`, `gss-group15-sha512`, `gss-group16-sha512`, `gss-group17-sha512`, `gss-group18-sha512`, `mlkem768x25519-sha256`, `mlkem768nistp256-sha256`, `mlkem1024nistp384-sha384`, `curve25519-sha256`, `curve25519-sha256@libssh.org`, `curve448-sha512`, `ecdh-sha2-nistp521`, `ecdh-sha2-nistp384`, `ecdh-sha2-nistp256`, `ecdh-sha2-1.3.132.0.10`, `diffie-hellman-group14-sha256`, `diffie-hellman-group15-sha512`, `diffie-hellman-group16-sha512`, `diffie-hellman-group17-sha512`, `diffie-hellman-group18-sha512`, `diffie-hellman-group14-sha256@ssh.com`.

### Host key

Added by **Allow legacy SSH algorithms**:

- `ssh-rsa`
- `ssh-dss`

Offered by default, in order: `rsa-sha2-256`, `rsa-sha2-512`, `ssh-rsa-sha224@ssh.com`, `ssh-rsa-sha256@ssh.com`, `ssh-rsa-sha384@ssh.com`, `ssh-rsa-sha512@ssh.com`, `ssh-ed25519`, `ssh-ed448`, `ecdsa-sha2-nistp521`, `ecdsa-sha2-nistp384`, `ecdsa-sha2-nistp256`, `ecdsa-sha2-1.3.132.0.10`.

### Cipher

Added by **Allow legacy SSH algorithms**:

- `aes256-cbc`
- `aes192-cbc`
- `aes128-cbc`
- `3des-cbc`
- `blowfish-cbc`
- `cast128-cbc`
- `seed-cbc@ssh.com`
- `arcfour256`
- `arcfour128`
- `arcfour`

Offered by default, in order: `chacha20-poly1305@openssh.com`, `aes256-gcm@openssh.com`, `aes128-gcm@openssh.com`, `aes256-ctr`, `aes192-ctr`, `aes128-ctr`.

### MAC

Added by **Allow legacy SSH algorithms**:

- `hmac-sha1-etm@openssh.com`
- `hmac-sha1`
- `hmac-md5-etm@openssh.com`
- `hmac-sha2-256-96-etm@openssh.com`
- `hmac-sha2-512-96-etm@openssh.com`
- `hmac-sha1-96-etm@openssh.com`
- `hmac-md5-96-etm@openssh.com`
- `hmac-md5`
- `hmac-sha2-256-96`
- `hmac-sha2-512-96`
- `hmac-sha1-96`
- `hmac-md5-96`

Offered by default, in order: `umac-64-etm@openssh.com`, `umac-128-etm@openssh.com`, `hmac-sha2-256-etm@openssh.com`, `hmac-sha2-512-etm@openssh.com`, `umac-64@openssh.com`, `umac-128@openssh.com`, `hmac-sha2-256`, `hmac-sha2-512`, `hmac-sha256-2@ssh.com`, `hmac-sha224@ssh.com`, `hmac-sha256@ssh.com`, `hmac-sha384@ssh.com`, `hmac-sha512@ssh.com`.

## Netmiko transport

### Key exchange

Added by **Allow legacy SSH algorithms**:

- None: the library implements no weaker one, so the setting adds nothing here.

Offered by default, in order: `mlkem768x25519-sha256`, `curve25519-sha256@libssh.org`, `ecdh-sha2-nistp256`, `ecdh-sha2-nistp384`, `ecdh-sha2-nistp521`, `diffie-hellman-group16-sha512`, `diffie-hellman-group-exchange-sha256`, `diffie-hellman-group14-sha256`.

### Host key

Added by **Allow legacy SSH algorithms**:

- None: the library implements no weaker one, so the setting adds nothing here.

Offered by default, in order: `ssh-ed25519`, `ecdsa-sha2-nistp256`, `ecdsa-sha2-nistp384`, `ecdsa-sha2-nistp521`, `rsa-sha2-512`, `rsa-sha2-256`.

### Cipher

Added by **Allow legacy SSH algorithms**:

- `aes128-cbc`
- `aes192-cbc`
- `aes256-cbc`
- `3des-cbc`

Offered by default, in order: `aes128-ctr`, `aes192-ctr`, `aes256-ctr`, `aes128-gcm@openssh.com`, `aes256-gcm@openssh.com`.

### MAC

Added by **Allow legacy SSH algorithms**:

- `hmac-sha1`
- `hmac-md5`
- `hmac-sha1-96`
- `hmac-md5-96`

Offered by default, in order: `hmac-sha2-256`, `hmac-sha2-512`, `hmac-sha2-256-etm@openssh.com`, `hmac-sha2-512-etm@openssh.com`.

## Notes

- **Group exchange.** In a Diffie-Hellman group exchange
  (`diffie-hellman-group-exchange-*`) the server chooses the group. The netmiko
  transport refuses a group under 2048 bits, so it offers that
  exchange by default; the others cannot check the size, so they offer it only
  with the setting.
- **"None" under a kind** means the library does not implement any weaker
  algorithm of that kind, so the setting cannot add one. A device that needs
  one cannot be reached over that transport, with or without the setting:
  choose another transport for it.
