<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Hegemony - TODO

This is the product backlog: what is not built yet, and the limits that
follow from it. The README's [Status](README.md#status) section links here, so
an entry is also an honest statement of what Hegemony cannot do today. It is
not a schedule or a commitment. Work someone has started lives in a GitHub
issue or pull request, and an entry names its issue when it has one;
discussion and assignment happen there. A finished entry is removed, because
the changelog and the Releases page record what shipped. Unresolved
vulnerabilities never go here: they follow the private process in
[SECURITY.md](SECURITY.md).

## Device software upgrades

- [ ] **Device software upgrade steps** - `netcli.file_download` has a device download an image from a file repository over HTTP(S) through a download link (`shell.file_download` does the same for a server, with a checksum check); no step installs or verifies device software yet. Steps for it would stage the image (also over SCP or TFTP, after a small test transfer and a free-space check), verify it on the device, install it, verify the running version, report progress during transfer and install, and roll back to the previous image on failure

## Documentation

Live status home for the documentation system - the design itself is in
[docs/development/documentation-system.md](docs/development/documentation-system.md).
Product documentation stays production-ready; anything not yet built belongs
here, not in the docs.

- [ ] **Docs-site tarball release asset** - publish the built site as a release artifact so air-gapped deployments can host it internally (`HEGEMONY_DOCS_BASE_URL` already points the app at such a copy)
- [ ] **`repository_dispatch` site rebuild** - trigger a site deploy from this repo's CI when docs change on the default branch (needs a cross-repo token; today the site rebuilds on push, daily schedule, and manual dispatch)
- [ ] **Czech platform docs** - deliberately out of scope (EN-only policy); revisit only with a translation-freshness plan
- [ ] **Better flow-editor and run-detail screenshots** - A first-visitor review before 1.0.0 found that `flow-editor.png` shows only trigger nodes into Start and End. Regenerate it from a populated flow and add a run-detail evidence shot, both through `apps/ui/e2e/docs-shots/manifest.json` and `task docs:screenshots`
- [ ] **Claims linter follow-ups** - promote Tier-2 checks to blocking once the false-positive rate is known; add checks for bare API paths (without the `/api` prefix) and permission policy names against `actions.yaml`
- [ ] **Plugin documentation decisions** - Decide whether prose from plugins outside this project's own repositories ever reaches hegemony.sh (recommendation: no), whether plugin docs may contain diagrams (recommendation: no, the renderer would parse untrusted input), and whether `hegemony.flow_interface` joins the shared docs loader (recommendation: not until it has a load record and a description field)

## Webhooks

- [ ] **Valkey-backed webhook rate limiting** - Replace the in-memory per-endpoint token bucket so rate limits hold across horizontally scaled API instances
- [ ] **Webhook metrics** - Prometheus counters/histogram for webhook requests, signature failures, dedupe hits, and trigger duration (`hegemony_webhook_*`)
- [ ] **Webhook payload mapping + schema validation** - Configurable payload-to-run-input mapping rules (use `payload_mapping_json`), JSON Schema validation of inbound payloads, and dry-run mapping checks in `POST /webhooks/{id}/test`
- [ ] **Webhook approval callbacks and hardening** - Approve/reject waiting runs via inbound webhook (ServiceNow/Jira/ChatOps), maintenance-window schedule toggling, `mtls` auth mode, delivery replay endpoint, and signature-failure circuit breaker

## Connectivity Monitor

- [ ] **Monitor "latest sample" aggregates** - Maintain a cheap latest view per (run_id, monitor_id, target_instance_id) so monitor list endpoints can show summaries without scanning samples
- [ ] **Device-centric monitor samples endpoint** - `GET /runs/{run_id}/devices/{device_id}/monitor-samples` convenience view
- [ ] **Additional connectivity-monitor checks** - tls_handshake, ssh_banner, udp_dns_query, ntp_offset, traceroute_fingerprint, snmp_get, netconf_hello, restconf_get, arp_nd_probe, reverse_heartbeat probes for `monitor.connectivity`

## Runs and Output Streaming

- [ ] **run_events index decision** - Decide unique vs plain (run_id, seq) index
- [ ] **emits_output handler metadata** - Additive SDK registry flag for principled UI gating of output-capable handlers
- [ ] **Atomic seq counter on runs** - Replace FOR UPDATE + max(seq) run-event sequencing
- [ ] **Per-step stream_output opt-out** - For steps whose operator-authored commands carry inline literal secrets

## Flows and Engine

- [ ] **Loop `on_body_failure` break/continue policies** - Implement the reserved LoopBodyFailurePolicy values (BREAK exits the loop via its "done" outcome, CONTINUE skips to the next iteration); commit validation accepts only `fail` today
- [ ] **Lift parallel-iteration body restrictions** - fork/join, nested loops, set_vars, and break are rejected inside `max_parallel_iterations > 1` bodies
- [ ] **Continue-as-new for long flow runs** - Roll over Temporal workflow history when suggested (`is_continue_as_new_suggested`); today the engine only logs a warning as history grows
- [ ] **Author-time guard for required_when** - Show a field's requiredness as "Conditional" when it has an incoming required_when edge, instead of a Required toggle the runtime overrides
- [ ] **Fail a run with the reason shared-worker assignment refused it** - A `shared` or `explicit` run that no worker can take (none online, the requested one stale, or none advertising `containers`, as with a lone worker whose sandbox is not attested yet) fails its workflow with the assignment activity's bare HTTP error. The API's 409 detail, which names the missing worker or capability, reaches neither the worker log nor the run, and the run shows RUNNING until run-status sync records the opaque "Workflow failed in Temporal". Carry the detail out of `assign_run_shared_worker` as a non-retryable `ApplicationError`, and have `_resolve_shared_task_queue` fail the run with it through `update_run_status`, as the workflow's other early failures do

## Canvas Notes

- [ ] **Images in notes** - Flow graph notes (`graph.annotations`) and form notes are text only. Images need a storage choice first: flow attachments are text-only and inlined into YAML exports and git, file repositories are not versioned with the flow, and external image URLs leak who is viewing and break air-gapped installs. If added: PNG/JPEG/WebP only (never SVG), a small size cap, served from an authenticated endpoint with `X-Content-Type-Options: nosniff`
- [ ] **Conditional form notes** - Let a `visible_when` edge show or hide a form note (today notes take no edges and the compiler warns with `NOTE_EDGE_IGNORED`)

## Temporal

- [ ] **Read-only Temporal endpoints for platform admins** - A platform-classified `/platform/temporal` router (workflow describe, history, stack trace) enforced by the existing RBACMiddleware, with payload redaction by default and an audit event naming the acting principal and the owning org. Today the only way to see workflow state is host shell access (`tctl`, or the on-demand console — `docs/operations/temporal-admin-access.md`), which leaves a platform admin without a host account with nothing, and leaves no record when one tenant's history is read. Cost: a Temporal proto-to-pydantic mapping the project then owns across every `temporalio` upgrade, plus `actions.yaml`, `routes.yaml`, the route snapshot fixture and a new audit namespace

## Secrets

- [ ] **Dynamic secrets** - Issued credentials from Vault/OpenBao and richer 1Password reads. A backend `read(path)` takes no parameters and returns one string today, so each kind needs a change: SSH CA certificates for bastions and Linux hosts (an ephemeral key signed by `ssh/sign/:role` in the shell transport, then a certificate field on the step SDK's jump-host spec), leased database users (an issue-style call, a per-step ledger revoked when the step ends), X.509 client certificates, and 1Password SSH-key items and one-time-password codes (never the seed). Cisco IOS-XE gains nothing from these: no item removes its standing credential
- [ ] **Never register short all-digit values for redaction** - A 6-digit TOTP code clears the 4-character floor and substring redaction would corrupt every counter in evidence; land the rule in `register_step_secrets` together with the first change that exposes such codes (1Password OTP fields)
- [ ] **KV v2 versions, check-and-set and rollback** - The Vault/OpenBao plugin reads only the latest version, writes without `cas` and deletes every version; an optional versioned-backend protocol beside the listable one, with an `undelete` policy stanza
- [ ] **SSH one-time passwords for shell steps** - A `vault_ssh_otp` backend type whose `read()` mints from `ssh/creds/:role` with the organization slug in the path; `shell.execute` is the only handler that dials once per device per step, so it is the only consumer

## Releases

- [ ] **Prerequisites for the first LTS line** - No LTS line is named yet; `1.x` is the intended first one, to be confirmed at the latest before 2.0.0. First: scheduled scans (`ci-heavy.yml`, Semgrep) for every supported `N.x` branch and the images its releases published, not only the default branch; a plan that keeps every supported line buildable for its whole support period, with plugin releases that match its SDK and base images that still get fixes; and one coordinated publication tried end to end (a draft advisory with its private fork, and a backport released through it)

## Auth

- [ ] **Full BFF HttpOnly-cookie mode** - Extend the BFF pattern from SSE-only tickets to all API calls so tokens are never JS-accessible (removes sessionStorage JWT exposure)
- [ ] **ABAC** - Fine-grained permissions based on resource attributes

## Multi-tenancy

- [ ] **Per-org Configuration Exchange / platform sync** - Per-org export/import semantics (both subsystems are platform-scoped, admin-only today)
- [ ] **Org-level billing / quotas / rate limits** - Natural hooks: OrgContext + organizations.settings_json
- [ ] **Resource re-homing between orgs**
- [ ] **Automated secret-store cleanup on org deletion**
- [ ] **Drop pre-tenancy history fallbacks** - The worker still carries
      fallback paths for Temporal workflow histories with no org context
      (`apps/worker/flow_activities.py`, `apps/worker/template_resolver.py`,
      `apps/worker/notification_workflow.py`); no deployment predates
      multi-tenancy, so these can go once in-flight dev histories drain
- [ ] **Per-organization secret backends** - Backends are platform-global today (`secrets_backends`), so every organization can use every backend, and only the path keeps organizations apart: paths outside `orgs/<slug>/` (a 1Password `vault/item`, or an existing layout of a store of your own) work in the default organization only. Let platform admins assign a backend to specific organizations, so an organization can bring its own store (for example its own 1Password vault) and use its own paths there

## API Tokens

- [ ] **Validate PAT owner usernames against Keycloak** - Owner usernames are free text today; wire in Keycloak user lookup so typos are caught at issue time

## Schedules

- [ ] **Run link from schedule detail** - Link the schedule's last run to the run detail page in the planned V2 schedule detail view

## File Repositories

- [ ] **File-store migration path** - Configuration Exchange carries the repository connection and, with **Include file catalog**, the file and folder metadata, which an import uses to claim objects already in the bucket. The objects themselves still move at the storage level (same bucket, or a copy); a one-to-one move to a different store needs a tool that copies the objects too. Git platform sync profiles do not export the catalog yet
- [ ] **Tag rule for repository file fields** - A run form's file field can require an attribute value (`metadata_eq`) but not a tag; add a rule such as `tag_eq` now that files carry tags

## Device Access

- [ ] **WinRM: Kerberos login** - The WinRM shell transport (`apps/worker/winrm_transport.py`) logs in with NTLM only. Add `auth: kerberos` with realm settings for the worker (`HEGEMONY_*`), and a CI target that has a KDC
- [ ] **WinRM without an administrator account** - The WinRM transport is tested with a local administrator (`LocalAccountTokenFilterPolicy=1`). A Remote Management Users account is refused ("Access is denied"), and one granted Execute in WinRM's RootSDDL still cannot launch a shell host on Windows Server 2025. Find the least set of rights, or a JEA (Just Enough Administration) endpoint, and test it in `winrm-roundtrip`
- [ ] **WinRM through a jump host** - A device with `access_config.winrm` and `access_config.jump_host` is refused today. Tunnel the WinRM connection through the bastion as the SSH transport does
- [ ] **WinRM references from a provider's field_map** - A provider sets `access_config.winrm` in `default_access_config` (the Git provider also per device file), so a provider that mixes Windows and other devices cannot pick out the Windows ones. Add `access_config.winrm.username_ref` and `password_ref` to each provider's `field_map` keys (hegemony-inventory-plugins)
- [ ] **Ansible against Windows hosts** - The Ansible steps reach hosts over SSH only. Run Ansible over WinRM (`ansible_connection: winrm` or `psrp`) for a device with an `access_config.winrm` section, with the same login and TLS settings as the shell transport
- [ ] **Windows shell steps** - `shell.execute` and `shell.wait_for` run on WinRM hosts (`cmd.exe` lines, or `powershell`/`pwsh` sent as `-EncodedCommand`). Remaining: a Windows `shell.file_download` (hegemony-step-plugins)
- [ ] **SSH host-key trust** - The shell transport and the netmiko, asyncssh and scrapli transports check both hops against the organization's trusted keys (`ssh_host_keys`, `accept_new` by default, `strict` and an audited `off`; [SSH Host Keys](docs/features/ssh-host-keys.md)). Remaining: CA-signed host certificates; keys supplied by an inventory provider
- [ ] **SSH CA certificates for bastions and Linux hosts** - An ephemeral key signed by the Vault/OpenBao SSH CA per step; the shell transport takes (key, certificate) pairs in-tree, the bastion hop needs a `JumpHostSpec.certificate` field in the step SDK and three wheel call sites
- [ ] **Per-call SSH re-authentication in the device transports** - The netmiko, asyncssh and scrapli wheels open a fresh session inside every transport method, so a one-time password dies on the second call; one-time passwords for network devices need a session-lifecycle redesign first
- [ ] **Additional device platforms** - Support device platforms beyond Cisco IOS XE. The `napalm.*` steps cover Arista EOS and Cisco NX-OS for structured reads and configuration changes; `netcli.*` steps still have IOS XE prompt handling only
- [ ] **NAPALM on Junos and IOS-XR** - The NAPALM Junos driver connects through PyEZ, which skips SSH host-key checks unless `hostkey_verify` is passed, and NAPALM does not pass it; IOS-XR's driver has its own SSH stack. Both need the driver handed a hardened connection, as the SSH drivers are, before the napalm transport can offer them

## DinD Sandbox

- [ ] **Resource limits on the dind service** - mem_limit/cpus and inner pids-limit once real lab sizing is measured
- [ ] **Registry mirror for the sandbox daemon's other pulls** - Container steps with Cache image on already pull through the platform registry's per-organization cache, and image import and export carries images to an air-gapped site; see [docs/features/container-registries.md](docs/features/container-registries.md). `container.build` builds on the cached copies of its base images with Cache base images on. Still pulled straight from upstream: the images `dind-init` pre-pulls, the base images a build cannot take from the cache (a build for another platform, say), and every image on a deployment without the registry extension. A mirror on the sandbox daemon (`registry-mirrors`) would cover those, but Docker applies it to Docker Hub images only
- [ ] **Decide dind transport/publish defaults** - TCP vs unix-socket transport default, Gitea :3000 publish scope; document sysctl headroom for large labs
- [ ] **Keep a degraded worker off distributed container steps** - A worker whose sandbox is not attested yet no longer advertises `containers`, which keeps shared-worker assignment off it, but it still polls the shared `HEGEMONY_TEMPORAL_TASK_QUEUE`. With several workers, a `distributed` container step can land on it and be refused (the step fails and is not retried) while an attested worker sits idle. Route container steps through a task queue that a worker polls only once its sandbox is attested
- [ ] **Hold a pinned run's steps while its worker restarts degraded** - Assignment returns an existing pin without looking at the worker again (`assign_shared_worker_internal`), and a worker keeps its id across restarts, so a run pinned to a worker that comes back with its sandbox not attested has its container steps refused there instead of waiting for the attestation. Start the per-host worker (`hegemony-host-<id>`) only once the sandbox is attested, so pinned steps queue until then, or fail such a run at once with that reason
- [ ] **Egress policies: add a section to the production hardening guide**
- [ ] **Org-level and global default egress policies** - Layer default policies above the flow's `network_policy`, with the same intersection semantics (a flow may only narrow them), stored per organization or in platform settings. See [docs/architecture/container-sandbox.md](docs/architecture/container-sandbox.md#policy-model)
- [ ] **Hostname egress rules and the embedded-DNS side channel** - Rules are CIDR, port and protocol only, and a policied container can still resolve any name through Docker's embedded resolver. An egress proxy (reusing the bastion's SOCKS5 approach) would add domain rules and close the side channel; pinning policied containers to a controlled resolver (`--dns`) closes the channel alone. eBPF (cgroup `connect4`/`sendmsg4` hooks) is possible because the sandbox is privileged, but adds nothing over iptables for L3/L4 rules and runs in the shared host kernel; revisit it only if hostname rules need it
- [ ] **Raise the distinct egress-policy ceiling** - One bridge per distinct effective policy draws on Docker's default address pools (roughly 30), and unattached policy networks are swept at worker startup only. Set `default-address-pools` on the sandbox daemon and sweep policy networks periodically
- [ ] **Route runs to worker hosts for multi-host deployments** - Give workers an optional host or site label and let the API map flows (or inventory scopes) to per-host queues. Flows that build an image in one step and run it in another without declaring `execution_affinity: shared` rely on a single host's image store; they would need the affinity, or a registry every host pulls from
- [ ] **Revisit the egress-nflog container's root requirement** - `Dockerfile.egress-nflog` has no `USER`, so Trivy's DS-0002 is suppressed for it in `.trivyignore.yaml`. Root is genuinely needed today: ulogd2 reads the sandbox daemon's NFLOG group over nfnetlink, which is netns scoped. Worth retrying as a non-root user holding only `CAP_NET_ADMIN`, which needs the ulogd2 socket and pidfile paths made writable by that user. Kept as a deliberate exception rather than an expiry date so it cannot turn CI red on a date nobody chose; this entry is the reminder.

## Container Registry

- [ ] **Registry quotas and TLS for multi-host** - usage per namespace prefix with a limit, and `tls internal` on the proxy with the CA under the sandbox daemons' certs.d for deployments with remote workers

## Terraform / OpenTofu

- [ ] **Graceful interrupt for `tf.apply` on cancel** - Cancelling a run during `tf.apply` ends the step with `docker rm -f` as soon as the worker sees the cancel (at its next heartbeat), so a resource being created or changed at that moment can exist in the infrastructure but be missing from the state, and then needs `terraform import`. OpenTofu and Terraform stop cleanly on SIGINT: they start no new changes, wait for the ones in progress, save the state and release the lock. Send SIGINT first and wait a bounded time before removing the container. This needs the tf step scripts to forward the signal to the tool (the shell runs as PID 1 and forwards nothing) and a "signal, wait, then remove" option in the shared container runner's cancellation path, both in hegemony-step-plugins. The step's state token already outlives its run by `HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS`, so the tool can still save its state during that wait

## Demo

- [ ] **Short install URL** - Publish https://hegemony.sh/install.sh from the latest hegemony-demo release (docs/demo.md and the README already use the short URL)
- [ ] **Demo footprint figures** - Measure the first start's time, the disk it uses and the memory it needs on a reference host, and state them in docs/demo.md, which quotes none today because none have been measured
