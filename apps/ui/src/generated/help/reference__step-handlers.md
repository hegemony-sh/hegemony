<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/reference/step-handlers.md (transformed for the in-app Help drawer).
-->

# Step Handler Catalog

> **Scope:** this catalog documents the handler set shipped with the demo/e2e plugin wheels. Handlers are pluggable and installed per instance — your instance lists its live handler set under **Settings → Installed Plugins**, and the flow editor's step palette shows the same configuration forms rendered from these schemas. In the app, the Help drawer's **Installed Handlers** topic (on the flow editor) shows the live catalog instead of this pinned one, including each handler's own documentation page when its plugin ships one.

Handlers are grouped into namespaces by their id prefix (for example `netcli.*` for network-CLI steps). Configuration tables list top-level fields; nested objects are edited structurally in the flow editor.

## `ansible.playbook`

**Ansible Playbook** · category: Actions · kinds: `ACTION`, `CHECK`, `EXECUTE`

Run an Ansible playbook against the step's target devices, with the inventory and credentials generated from Hegemony's inventory.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `timeout_seconds` | integer, or empty | `null` | Timeout (seconds) — Maximum run time of the container, including the image pull. Empty: the step's timeout. A longer time raises the step's timeout to fit. |
| `memory` | string | `""` | Memory Limit — Container memory limit, e.g. 512m or 2g. Defaults to 1g. |
| `cpus` | string | `""` | CPU Limit — Container CPU limit, e.g. 0.5 or 2.0. Defaults to 1.0. |
| `env` | object |  | Environment Variables — KEY=VALUE format, one per line. Keys starting with HEGEMONY_ are reserved and ignored. Prefer Secrets for sensitive values: environment variables are visible in the sandbox's container metadata. |
| `egress_mode` | string | `""` | Egress policy mode — Outbound firewall for this step's container: 'open' allows everything except Deny rules, 'allow-listed' allows only Allow rules (minus Deny), 'deny-all' blocks all network access. Leave empty to inherit the flow's network policy. |
| `egress_allow` | array of string |  | Egress allow rules — One rule per line, used with allow-listed mode: CIDR[:port[-port]][/tcp\|udp] or service:port. |
| `egress_deny` | array of string |  | Egress deny rules — One rule per line, same format as Allow rules. Deny always wins. |
| `sources` | array of object, or empty | `null` | Sources — Folders of registered Git repositories and file repositories, copied read-only into the container. One entry per folder: kind (git or file), repository (its name on the platform), ref (Git only: branch, tag or commit; blank for the repository's branch), path (folder, or one file of a file repository; blank for the whole tree) and mount (absolute path in the container; defaults to /sources/&lt;repository&gt;). A file source with delivery link is not copied: the container gets a links.json at the mount with one short-lived download link per file, for large files such as software images. The run pins each branch to one commit and each file to its checksum when it starts, so every step sees the same files. |
| `mounted_files` | array of string, or empty | `null` | Attachments — Which flow attachments are copied into the container under /attachments. Leave at All to copy every attachment; a selector ending in / includes that folder recursively. |
| `playbook` | string |  | Playbook — Path of the playbook among the flow attachments, e.g. site.yml or ansible/site.yml, or an absolute path inside a Git source, e.g. /sources/playbooks/site.yml. It runs from its own folder, so roles/, group_vars/ and ansible.cfg next to it are picked up. (required) |
| `limit` | string | `""` | Limit — Optional host pattern passed to --limit, e.g. a group name or host name. |
| `check_mode` | boolean | `false` | Check mode (dry run) — Run with --check: report what would change without changing anything. Combine with Show differences to review changes before approving a real run. |
| `diff` | boolean | `false` | Show differences — Run with --diff so changed files and configuration show before/after. |
| `syntax_check` | boolean | `false` | Syntax check only — Run with --syntax-check: parse the playbook, its roles and included files without connecting to any host, as a cheap gate before a real run. The step fails when the playbook does not parse. |
| `tags` | array of string |  | Tags — Only run tasks with these tags (--tags), one per line. |
| `skip_tags` | array of string |  | Skip tags — Skip tasks with these tags (--skip-tags), one per line. |
| `extra_vars` | object |  | Extra variables — NAME=value, one per line, passed as extra variables (highest precedence). Values may use templates such as &#123;&#123; inputs.service }}; Ansible reads the result as plain text and does not template it again. |
| `extra_vars_files` | array of string |  | Extra variables files — YAML or JSON files of variables, one per line, passed as -e @file: attachment paths, or absolute paths inside a Git source. Extra variables above win over them. |
| `secrets` | object |  | Secrets — NAME=secret reference, one per line: a &#123;&#123; secret('...') }} template or a bare reference such as vault://orgs/acme/secrets/db/password. Each becomes the Ansible variable NAME, passed from a file (never an environment variable or argument) and redacted from output. |
| `group_secrets` | object |  | Group secrets — GROUP:NAME=secret reference, one per line: the variable NAME for hosts in inventory group GROUP only, e.g. site_emea:api_key=vault://… |
| `vault_password` | string | `""` | Ansible Vault password — Secret reference holding the password for files encrypted with ansible-vault, so existing repositories run unchanged. |
| `vault_ids` | object |  | Ansible Vault IDs — LABEL=secret reference, one per line, for playbooks that use several vault IDs (--vault-id LABEL@…). |
| `inventory_scope` | enum: step, run | `"step"` | Inventory scope — 'step' puts the step's target devices in the inventory; 'run' puts every device the run targets, grouped by role, so plays can reach other roles. |
| `group_by` | array of string |  | Inventory groups — Which groups to derive: role (the flow's role names), platform (platform_ios_xe), site (site_emea, site_emea_nl, …), tag (tag_env_prod), provider (provider_netbox_main). |
| `extra_inventory` | array of string |  | Extra inventory files — Attachment paths of further inventory sources layered on the generated one (-i), one per line. |
| `device_credentials` | boolean | `true` | Use device credentials — Give Ansible each device's login from its access configuration. Turn off when the playbook brings its own credentials. |
| `become_with_login_password` | boolean | `false` | Use the login password for sudo — Give Ansible each device's login password as its become (sudo) password, for servers where the login user may sudo with its own password. The playbook still decides where to become. Network devices keep their enable password. |
| `host_key_checking` | enum: accept_new, strict, off | `"accept_new"` | Host key checking — accept_new trusts a host's key on first contact within the run and rejects a change; strict needs the keys in the image's known_hosts; off disables checking. |
| `requirements_file` | string | `""` | Requirements file — Attachment path of a requirements.yml to install with ansible-galaxy before the play (roles and collections). Needs network access to the Galaxy server. |
| `galaxy_servers` | object |  | Galaxy servers — NAME=https URL, one per line, of the Galaxy or Automation Hub servers the requirements file installs from, tried in this order instead of the configured ones, e.g. hub=https://hub.example.com/api/galaxy/. |
| `galaxy_tokens` | object |  | Galaxy tokens — NAME=secret reference, one per line: the API token for the Galaxy server of that name. Kept out of the play's environment: ansible-galaxy reads it from a file, and it is redacted from output. |
| `forks` | integer, or empty | `null` | Forks — How many hosts Ansible works on in parallel (--forks). Unset, the playbook's ansible.cfg decides (Ansible's default is 5). |
| `verbosity` | integer | `0` | Verbosity — Ansible verbosity: 0 is normal, 1-4 add -v to -vvvv. |
| `ansible_core_version` | enum: default, 2.19, 2.21 | `"default"` | ansible-core version — The ansible-core series to run: default (ansible-core 2.19 today; a new minor release of the plugins may move it), 2.19 or 2.21. Name a series to stay on it across plugin upgrades; patch releases of that series still arrive. The step output names the exact version that ran (ansible_version). |
| `image` | string | `"ghcr.io/hegemony-sh/ansible-runner:0.73"` | Execution image — Container image with ansible-playbook and the collections the playbook needs. The default has ansible-core 2.19, or the series ansible-core version names; an image of your own replaces that setting, so set only one. The step output names the version that ran (ansible_version). Any Ansible execution environment image works. |
| `cache_image` | boolean | `true` | Cache image — Keep a copy of the pulled image in the platform registry, under this organization, and use it on later runs. A tag is still checked against the image's registry by digest, and the copy serves when that registry is unreachable. Turn off for an image that must come straight from its registry every time. No effect when the platform runs no registry. |

## `container.build`

**Build Image** · category: Actions · kinds: `ACTION`, `EXECUTE`

Build a container image from the flow's attachments on the Docker-in-Docker sandbox and push it to the organization's namespace of the platform registry, or to another registry; without a platform registry, keep it in the sandbox.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `image` | string |  | Image name — A name such as tools/netbox-sync goes under this organization's namespace (registry.hegemony.internal/orgs/ORG/tools/netbox-sync): pushed to the platform registry when the platform runs one, otherwise built into the sandbox only. A name with its registry in front, such as ghcr.io/acme/netbox-sync, is pushed there with the organization's saved login for that registry. Lowercase, without a tag. (required) |
| `tags` | array of string |  | Extra tags — Tags to give the image besides run-SHORT_RUN_ID, which every build gets; one per line, e.g. latest or &#123;&#123; inputs.version }}. |
| `context_dir` | string | `""` | Build context folder — Folder among the flow attachments to build from, e.g. images/netbox-sync. Leave empty for the attachments root. Only the files under it are sent to the build. |
| `sources` | array of object, or empty | `null` | Source — Build from a folder of a registered Git repository or a file repository instead of the flow attachments: one entry with kind (git or file), repository, ref (Git only; blank for the repository's branch) and path. The run pins it to one commit, or each file to its checksum, when it starts. The build context folder is then a folder inside it. |
| `dockerfile` | string | `"Dockerfile"` | Dockerfile — Path of the Dockerfile inside the build context folder. |
| `cache_base_images` | boolean | `true` | Cache base images — Build on copies of the Dockerfile's base images (FROM and COPY --from) kept in the platform registry under this organization, saving a copy on first use, as Cache image does for a container step. A tag is still checked against the image's registry by digest, and a copy serves only once checked to be the image that digest names, so not while that registry is unreachable. Turn off for base images that must come straight from their registries every time. No effect when the platform runs no registry, or when the build targets another platform. |
| `build_args` | object |  | Build arguments — NAME=value, one per line, for the Dockerfile's ARG instructions. Values may use templates such as &#123;&#123; inputs.version }}. Build arguments are recorded in the image's history: put credentials in Build secrets instead. |
| `secrets` | object |  | Build secrets — ID=secret reference, one per line (a &#123;&#123; secret('...') }} template or a bare reference such as vault://orgs/acme/secrets/pypi/token). A RUN instruction reads one with --mount=type=secret,id=ID (at /run/secrets/ID); it never lands in a layer, the image's history or the build's command line, and is redacted from the log. |
| `target` | string | `""` | Target stage — Build only up to this stage of a multi-stage Dockerfile (--target). |
| `platform` | string | `""` | Platform — Platform to build for, e.g. linux/arm64. Leave empty for the sandbox's own. Another architecture needs emulation (QEMU) registered on the sandbox host. |
| `labels` | object |  | Labels — KEY=value image labels, one per line, e.g. org.opencontainers.image.source=https://git.example.com/netbox-sync. The step always sets org.opencontainers.image.created, sh.hegemony.run and sh.hegemony.step; keys starting with sh.hegemony. are reserved. |
| `egress_mode` | string | `""` | Egress policy mode — Network for the build's RUN instructions: they reach the network only when the effective policy is 'open' with no Deny rules, and build without any network otherwise ('allow-listed', 'deny-all', or Deny rules). Leave empty to inherit the flow's network policy. |
| `egress_allow` | array of string |  | Egress allow rules — One rule per line, used with allow-listed mode: CIDR[:port[-port]][/tcp\|udp] or service:port. A build cannot be held to them, so it gets no network at all. |
| `egress_deny` | array of string |  | Egress deny rules — One rule per line, same format as Allow rules. Any Deny rule takes the build's network away entirely. |

## `container.run`

**Run Container** · category: Actions · kinds: `ACTION`, `EXECUTE`

Run a command inside a Docker container on the Docker-in-Docker sandbox.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `image` | string |  | Docker Image — Full image reference including tag (e.g., registry.example.com/tools:v1) (required) |
| `cache_image` | boolean | `true` | Cache image — Keep a copy of the pulled image in the platform registry, under this organization, and use it on later runs. A tag is still checked against the image's registry by digest, and a copy runs only once checked to be the image that digest names, so not while that registry is unreachable. Turn off for an image that must come straight from its registry every time. No effect when the platform runs no registry. |
| `command` | array of string |  | Command — Shell script lines joined with newlines under set -e. With no entrypoint override, the handler appends sh -c &lt;script&gt;; with entrypoint /bin/sh, it passes -c &lt;script&gt; to that shell. Leave empty to add no script. |
| `entrypoint` | string / array of string, or empty | `null` | Entrypoint override — Optional Docker --entrypoint. Leave empty to use the image entrypoint. Set /bin/sh for tool images such as hashicorp/terraform so Command runs as a shell script. Advanced YAML may use list form, e.g. ["/usr/bin/env", "bash", "-lc"]. |
| `working_dir` | string | `"/workspace"` | Working Directory — Working directory inside the container (default: /workspace) |
| `timeout_seconds` | integer, or empty | `null` | Timeout (seconds) — Max execution time in seconds, including the image pull. Empty: the step's timeout. A longer time raises the step's timeout to fit. |
| `memory` | string | `""` | Memory Limit — e.g., 256m, 1g |
| `cpus` | string | `""` | CPU Limit — e.g., 0.5, 2.0 |
| `network_disabled` | boolean | `false` | Disable network access — Off by default to preserve Docker networking. Turn on only when this step should run with --network=none. |
| `network_mode` | string | `""` | Network mode — Optional. Use to attach to a specific Docker network (e.g. clab-mylab) or share another container's namespace (host shares the Docker-in-Docker sandbox's, not the machine's). Disabled when network access is disabled; leave empty for default Docker networking. |
| `attach_docker_socket` | boolean | `false` | Attach sandbox Docker socket — Mounts the Docker-in-Docker sandbox daemon's /var/run/docker.sock into the container, giving it full control of the sandbox daemon (not the host's). Required by tools that start their own containers, like containerlab. Off by default. |
| `privileged` | boolean | `false` | Run as privileged — Runs the container with --privileged, granting all capabilities and access to /proc/sys inside the Docker-in-Docker sandbox (needed by containerlab to adjust rp_filter, etc.). The sandbox itself runs privileged, so the step becomes a sandbox admin. Off by default. |
| `pid_mode` | string | `""` | PID namespace — Optional. Share the PID namespace of the Docker-in-Docker sandbox (host) or of another container (container:&lt;name&gt;). Required by containerlab-in-Docker so it can resolve sibling container PIDs. Leave empty for default isolation. |
| `extra_mounts` | array of string |  | Extra bind mounts — One per line, format &lt;abs-src&gt;:&lt;abs-dst&gt;[:opts]. Sources resolve inside the Docker-in-Docker sandbox, not on the host. Bypasses workspace isolation; use sparingly (e.g. containerlab needs /var/run/netns shared). |
| `egress_mode` | string | `""` | Egress policy mode — Outbound firewall for this step's container, enforced on the sandbox daemon: 'open' allows everything except Deny rules, 'allow-listed' allows only Allow rules (minus Deny), 'deny-all' blocks all network access. Leave empty to inherit the flow's network policy. Cannot be combined with host-access options or 'Disable network access'. |
| `egress_allow` | array of string |  | Egress allow rules — One rule per line, used with allow-listed mode: CIDR[:port[-port]][/tcp\|udp] or service:port (e.g. 172.20.30.0/24, 0.0.0.0/0:443/tcp, dind:3000). |
| `egress_deny` | array of string |  | Egress deny rules — One rule per line, same format as Allow rules. Deny always wins over Allow and is unioned with the flow policy's Deny rules. |
| `env` | object |  | Environment Variables — KEY=VALUE format, one per line. Keys starting with HEGEMONY_ are reserved and will be ignored. |
| `secrets` | object |  | Secret files — NAME=secret reference, one per line (a &#123;&#123; secret('...') }} template or a bare reference such as vault://orgs/acme/secrets/db/password). Each value is written to /run/secrets/NAME inside the container and redacted from output; unlike environment variables, it never appears in the sandbox's container metadata. |
| `trusted_cas` | boolean | `false` | Trust the organization's CAs — Give the container the worker's system trust store plus the organization's trusted CAs (Settings, Trusted CAs) as a read-only file, /hegemony/ca/ca-bundle.pem, and point SSL_CERT_FILE, REQUESTS_CA_BUNDLE and CURL_CA_BUNDLE at it; NODE_EXTRA_CA_CERTS points at /hegemony/ca/org-cas.pem, the organization's CAs alone. These replace the image's own trust store, so it is off by default; a variable set in Environment Variables wins. No effect when the organization trusts no extra CA. |
| `mounted_artifacts` | array of string, or empty | `null` | Artifacts — Select which upstream step artifacts are copied into the container. Leave at All to make every upstream step artifact available by default. |
| `mounted_step_outputs` | array of string, or empty | `null` | Step Outputs — Select which upstream step output snapshots are copied into the container. Leave at All to make every upstream predecessor step output available by default. |
| `sources` | array of object, or empty | `null` | Sources — Folders of registered Git repositories and file repositories, copied read-only into the container. One entry per folder: kind (git or file), repository (its name on the platform), ref (Git only: branch, tag or commit; blank for the repository's branch), path (folder, or one file of a file repository; blank for the whole tree) and mount (absolute path in the container; defaults to /sources/&lt;repository&gt;). A file source with delivery link is not copied: the container gets a links.json at the mount with one short-lived download link per file, for large files such as software images. The run pins each branch to one commit and each file to its checksum when it starts, so every step sees the same files. |
| `mounted_files` | array of string, or empty | `null` | Attachments — Select which flow attachments are copied into the container under the attachments mount path. Leave at All to copy every flow attachment; a selector ending in / includes that folder recursively. |
| `artifacts_path` | string | `""` | Artifacts mount path — Absolute path inside the container where upstream step artifacts are copied. Defaults to /artifacts. |
| `new_artifacts_path` | string | `""` | New artifacts upload path — Absolute path inside the container where newly created files are harvested after the container exits: UTF-8 text files become step artifacts, and every other file is uploaded as a downloadable artifact up to the worker's per-file cap (50 MiB by default). Files the harvest drops are listed in the step's skipped-artifacts report. Defaults to /artifacts/new, or &lt;artifacts_path&gt;/new when you change the artifacts root. |
| `attachments_path` | string | `""` | Attachments mount path — Absolute path inside the container where attachments are copied. Defaults to /attachments. |
| `step_outputs_path` | string | `""` | Step outputs mount path — Absolute path inside the container where completed step output snapshots are copied. Defaults to /step_outputs. |
| `shared_path` | string | `""` | Shared workspace mount path — Absolute path inside the container where the shared run workspace is mounted when this step uses shared or explicit execution affinity. Defaults to /shared. |
| `shared_read_only` | boolean | `false` | Shared workspace read-only — Mount the shared run workspace read-only, so this step can read what earlier steps left there (a saved plan, say) but cannot change it. |

## `evidence.assert`

**Assert** · category: Checks · kinds: `CHECK`

Assert an expected value against evidence collected by another step.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `artifact_step_id` | string |  | Evidence Step — Only netcli.collect_evidence steps shown (required) |
| `operator` | enum: contains, not_contains, matches, not_matches, eq, ne, gt, lt, ge, le | `"contains"` | Operator — How the artifact content is compared with the expected value. Regex operators treat the expected value as a regular expression; ordering operators compare numbers and fail when either side is not a number. Defaults to Contains. |
| `match_scope` | enum: output, lines | `"output"` | Match Scope — 'Whole output' asserts once against the entire artifact; 'Every line' asserts the operator against each selected line (e.g. every OSPF neighbor row must contain 'Full'). |
| `line_filter` | string | `""` | Line Filter (regex) — With 'Every line' scope: only lines matching this regex are asserted, so headers and blanks don't count. Empty selects every non-empty line. |
| `min_lines` | integer | `1` | Minimum Lines — With 'Every line' scope: fail unless at least this many lines were selected — an empty selection must not pass vacuously. |
| `extract` | string | `""` | Extract (regex) — Compare only part of the content: a regex whose first group (or whole match, without a group) is what the operator compares, in the whole output or in each selected line. For example '([0-9]+) bytes free' compares the free space as a number. Content the regex does not match fails. Empty compares the whole content. |
| `target_role` | string | `""` | Evidence Output — Choose a target and command from the selected evidence step. |
| `command` | string | `""` | Evidence Command — The command whose collected output is asserted; the editor's evidence-output picker sets it together with the Evidence Output target. Each device bound to the target is checked against the artifact the evidence step stored for that device and this command. |
| `expected` | string | `""` | Expected Value / Pattern — The value compared against the artifact content: literal text for the contains and equality operators, a regular expression for the regex operators, or a number for the ordering operators. |
| `message` | string | `""` | Custom Message (optional) — Shown verbatim as the step summary when the assertion passes and as the error when it fails, replacing the generated messages. Leave empty to get an auto-generated message that names the operator and expected value. |

## `evidence.compare`

**Compare Evidence** · category: Checks · kinds: `CHECK`

Diff evidence artifacts between two steps (precheck vs postcheck).

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `precheck_step_id` | string | `""` | Precheck Step — Select the step that collected pre-change evidence |
| `postcheck_step_id` | string | `""` | Postcheck Step — Select the step that collected post-change evidence |
| `comparison_type` | enum: exact, changed, subset, superset, json_diff | `"exact"` | Comparison mode — What a difference between the pre- and post-check evidence means. 'exact': pass only when they are identical — a difference FAILS the step (drift / no-change checks). 'changed': pass only when they differ — a difference SUCCEEDS the step (confirm an intended change actually took effect). 'subset': pass when every precheck line (or list item, or dict key and value) is still in the postcheck. 'superset': as subset, and the postcheck adds at least one. 'json_diff': parse JSON text on both sides and compare the structures; output that is not JSON must match exactly. |
| `artifact_name` | string | `""` | Only this artifact — Compare a single artifact by its exact name (e.g. 'dc1-core-01:show running-config'). Leave blank to compare every precheck artifact with its postcheck pair. |
| `artifact_name_pattern` | string | `""` | Only artifacts matching — Glob over artifact names (e.g. '*show running-config') so volatile outputs — routing tables, neighbor tables — can be left out of the comparison. Ignored when a single artifact name is set. |
| `ignore_patterns` | array of string |  | Mask text matching — Regular expressions; every match is removed from BOTH sides before a text comparison, so volatile output — uptimes, timers, packet/byte counters — does not register as a difference while the rest of the line is kept. Matched per line (^ and $ anchor to line boundaries), e.g. ', \d\d:\d\d:\d\d,' to mask route uptimes. |
| `ignore_fields` | array of string |  | Ignore fields — Structured (dict) evidence, and JSON output in the JSON diff mode: top-level keys removed from both sides before comparing. |

## `flow.notify`

**Send Notification** · category: Notifications · kinds: `ACTION`

Send an on-demand notification to a configured destination.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `destination_id` | string |  | Notification Destination — Where to send the notification (Slack, Teams, etc.) (required) |
| `title` | string | `""` | Title — Notification title template, rendered by the notification renderer with the full notification context (run values, step outputs, secret()/env() helpers). Leave empty to use the shared default title template. |
| `message` | string | `""` | Message — Notification body template, rendered by the notification renderer with the full notification context (run values, step outputs, secret()/env() helpers). Leave empty to use the shared default body template. |

## `flow.run`

**Run Flow** · category: Actions · kinds: `ACTION`, `EXECUTE`

Launch another committed flow as a child run.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `flow_id` | string | `""` | Flow — UUID of the committed child flow to launch. Provide exactly one of flow_id / flow_name; leave this empty when selecting the child flow by name. |
| `flow_name` | string | `""` | Flow name — Child flow name, resolved to the newest flow at launch time — the portable alternative to flow_id for imported bundles. Provide exactly one of flow_id / flow_name. |
| `version` | integer, or empty | `null` | Version — Committed version number of the child flow to run, starting at 1. Omit to launch the newest committed version at start time. |
| `wait_for_completion` | boolean | `true` | Wait for completion — When enabled (the default), the step polls the child run until it finishes and mirrors its result, exposing the child flow's outputs. Disable to succeed as soon as the child run is created. |
| `run_name` | string, or empty | `null` | Child run name — Name given to the child run. Leave empty to derive one from the parent run's name plus a short random suffix. |
| `field_mappings` | object |  | Field mappings — Values for the child flow's input fields: one entry per field id with mode default (keep the child's default), literal, or template, plus the value to pass. Managed by the run-flow editor widget. |
| `target_mappings` | object |  | Target mappings — Device binding for each child target role: mode child_default, parent_role (forwarding the devices this run bound to the given parent_role_id), or none. Managed by the run-flow editor widget. |
| `poll_interval_seconds` | number | `5` | Poll interval (sec) — Seconds between status checks of the child run while waiting for completion, from 1 to 60 (default 5). Ignored when the step does not wait. |

## `general.sleep`

**Sleep** · category: Actions · kinds: `ACTION`, `WAIT`

Pause the flow for a fixed duration.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `duration_seconds` | integer | `30` | Duration (seconds) — How many seconds the flow pauses at this step before moving on. Must be at least 1; defaults to 30. |
| `message` | string, or empty | `null` | Message (optional) — Note recorded as the step summary and in the sleep evidence, e.g. why the flow is waiting. When omitted, a generated 'Sleeping for N seconds' text is used. |

## `git.commit`

**Git Commit** · category: Actions · kinds: `ACTION`, `EXECUTE`

Commit an earlier step's evidence to a Git repository when it changed.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `timeout_seconds` | integer, or empty | `null` | Timeout (seconds) — Maximum run time of the container, including the image pull. Empty: the step's timeout. A longer time raises the step's timeout to fit. |
| `memory` | string | `""` | Memory Limit — Container memory limit, e.g. 512m or 2g. Defaults to 1g. |
| `cpus` | string | `""` | CPU Limit — Container CPU limit, e.g. 0.5 or 2.0. Defaults to 1.0. |
| `env` | object |  | Environment Variables — KEY=VALUE format, one per line. Keys starting with HEGEMONY_ are reserved and ignored. Prefer Secrets for sensitive values: environment variables are visible in the sandbox's container metadata. |
| `egress_mode` | string | `""` | Egress policy mode — Outbound firewall for this step's container: 'open' allows everything except Deny rules, 'allow-listed' allows only Allow rules (minus Deny), 'deny-all' blocks all network access. Leave empty to inherit the flow's network policy. |
| `egress_allow` | array of string |  | Egress allow rules — One rule per line, used with allow-listed mode: CIDR[:port[-port]][/tcp\|udp] or service:port. |
| `egress_deny` | array of string |  | Egress deny rules — One rule per line, same format as Allow rules. Deny always wins. |
| `sources` | array of object, or empty | `null` | Sources — Folders of registered Git repositories and file repositories, copied read-only into the container. One entry per folder: kind (git or file), repository (its name on the platform), ref (Git only: branch, tag or commit; blank for the repository's branch), path (folder, or one file of a file repository; blank for the whole tree) and mount (absolute path in the container; defaults to /sources/&lt;repository&gt;). A file source with delivery link is not copied: the container gets a links.json at the mount with one short-lived download link per file, for large files such as software images. The run pins each branch to one commit and each file to its checksum when it starts, so every step sees the same files. |
| `mounted_files` | array of string, or empty | `null` | Attachments — Which flow attachments are copied into the container under /attachments. Leave at All to copy every attachment; a selector ending in / includes that folder recursively. |
| `repository_url` | string | `""` | Repository URL — The repository's https:// clone URL, without a login. The flow's network policy must allow the step to reach it. |
| `branch` | string | `"main"` | Branch — The branch to commit to. Defaults to main. |
| `create_branch` | boolean | `false` | Create the branch — Start the branch when it does not exist yet (needed for the first commit to an empty repository). It starts empty, holding only this step's files. Off: a missing branch fails the step. |
| `username` | string | `""` | Username — The Git login's user name: text, a secret reference or a &#123;&#123; secret('...') }} template. With a token, any name the server accepts (GitHub takes x-access-token). |
| `password` | string | `""` | Password or Token — The Git login's password or access token: a secret reference such as vault://orgs/acme/secrets/git/token, or a &#123;&#123; secret('...') }} template. A value written in clear is refused. Empty: no login. |
| `source_step` | string | `""` | Evidence Step — The earlier step whose evidence is committed, such as a netcli.collect_evidence step. Its newest artifact per device and command is written; failed captures are skipped. |
| `path_template` | string | `"{device}/{command}.txt"` | Path — Where each artifact is written in the repository. {device} is the device name, {command} the command, {name} the artifact's name and {step} the evidence step's id, each made safe for a file name. Defaults to {device}/{command}.txt. |
| `commit_message` | string | `""` | Commit Message — The commit's message. Empty: 'Hegemony: &lt;flow&gt; run &lt;run id&gt;'. Templates such as &#123;&#123; run_id }} are filled in. |
| `author_name` | string | `"Hegemony"` | Author Name — The commit's author and committer name. Defaults to Hegemony. |
| `author_email` | string | `"hegemony@localhost"` | Author Email — The commit's author and committer email. Defaults to hegemony@localhost. |
| `trusted_cas` | boolean | `false` | Trust the organization's CAs — Let git trust the organization's trusted CAs (Settings, Trusted CAs) as well as the public ones, for a Git server whose certificate a private CA signed. |
| `image` | string | `"ghcr.io/hegemony-sh/git-runner:0.73"` | Execution image — Container image with git and /bin/sh. Change it only to pull the default image from a mirror. |
| `cache_image` | boolean | `true` | Cache image — Keep a copy of the pulled image in the platform registry, under this organization, and use it on later runs. No effect when the platform runs no registry. |

## `glpi.change.comment`

**Comment on GLPI Change** · category: GLPI · kinds: `ACTION`

Add a private or public followup to a GLPI change, such as a run's result or a link to it.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change's id, a whole number such as 42 (the number GLPI shows on the change), or a template such as &#123;&#123; steps.change.output.id }}. (required) |
| `url` | string |  | GLPI URL — Address GLPI is served at, such as https://glpi.example.com or https://example.com/glpi, without /apirest.php. Change links in the output are built from it. May use templates such as &#123;&#123; vars.GLPI.url }}. (required) |
| `auth_type` | enum: user_token, basic | `"user_token"` | Authentication — How the step opens a GLPI session. User token, the default, sends the API token of a GLPI user (My settings, API token), which can be revoked on its own. Basic sends a GLPI user's login and password. |
| `username` | string | `""` | Login — For Basic: the GLPI user's login. May use templates. |
| `password` | string |  | User Token or Password — The user's API token (User token) or password (Basic): a secret reference such as vault://orgs/acme/secrets/glpi/user_token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user a profile with only the rights the flow needs on changes. (required) |
| `app_token` | string | `""` | App Token — The app token of the GLPI API client (Setup, General, API) this step connects as, as a secret reference, a &#123;&#123; secret('...') }} template or literal text. Empty when that API client has none. |
| `entity_id` | integer, or empty | `null` | Entity — The id of the GLPI entity to work in (Administration, Entities; 0 is the root entity), with the entities below it. A new change is created in it. Empty uses the user's default entity, as GLPI does at login. |
| `allow_insecure_auth` | boolean | `false` | Allow credentials over HTTP — Send the token or password to a plain http:// GLPI URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal GLPI that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate GLPI's certificate on HTTPS. Turn off only for a test GLPI with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for GLPI instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to GLPI, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `comment` | string | `""` | Comment — The followup's text, as plain text. May use templates such as Run &#123;&#123; run_id }} finished. |
| `is_private` | boolean | `true` | Private — Add a private followup (the default), which only technicians see, rather than a public one, which the requester sees too. |

## `glpi.change.create`

**Create GLPI Change** · category: GLPI · kinds: `ACTION`

Open a GLPI change with a title, description, urgency, impact, category and other fields, ask users to approve it, and return its id and link for later steps.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | GLPI URL — Address GLPI is served at, such as https://glpi.example.com or https://example.com/glpi, without /apirest.php. Change links in the output are built from it. May use templates such as &#123;&#123; vars.GLPI.url }}. (required) |
| `auth_type` | enum: user_token, basic | `"user_token"` | Authentication — How the step opens a GLPI session. User token, the default, sends the API token of a GLPI user (My settings, API token), which can be revoked on its own. Basic sends a GLPI user's login and password. |
| `username` | string | `""` | Login — For Basic: the GLPI user's login. May use templates. |
| `password` | string |  | User Token or Password — The user's API token (User token) or password (Basic): a secret reference such as vault://orgs/acme/secrets/glpi/user_token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user a profile with only the rights the flow needs on changes. (required) |
| `app_token` | string | `""` | App Token — The app token of the GLPI API client (Setup, General, API) this step connects as, as a secret reference, a &#123;&#123; secret('...') }} template or literal text. Empty when that API client has none. |
| `entity_id` | integer, or empty | `null` | Entity — The id of the GLPI entity to work in (Administration, Entities; 0 is the root entity), with the entities below it. A new change is created in it. Empty uses the user's default entity, as GLPI does at login. |
| `allow_insecure_auth` | boolean | `false` | Allow credentials over HTTP — Send the token or password to a plain http:// GLPI URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal GLPI that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate GLPI's certificate on HTTPS. Turn off only for a test GLPI with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for GLPI instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to GLPI, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `name` | string |  | Title — The change's title, one line of at most 255 characters. May use templates such as Upgrade &#123;&#123; inputs.site }}. (required) |
| `content` | string | `""` | Description — The change's description, as plain text. May use templates. The step adds a last line with its reference, so a retry finds the change it made. |
| `urgency` | integer | `3` | Urgency — 1 (very low) to 5 (very high); GLPI works out the priority. Defaults to 3. |
| `impact` | integer | `3` | Impact — 1 (very low) to 5 (very high). Defaults to 3. |
| `category_id` | integer | `0` | Category — The id of the change's ITIL category (Setup, Dropdowns, ITIL categories). 0, the default, leaves it unset. |
| `approvers` | array of integer |  | Approvers — Ids of the GLPI users asked to approve the change (Administration, Users), such as 7. Each gets an approval request, unless one is already open for them. Empty asks nobody: GLPI's rules or a person may still ask. |
| `approval_comment` | string | `""` | Approval Request Comment — The comment sent with each approval request. May use templates. |
| `fields` | object |  | Other Fields — More change fields as JSON, by GLPI field name, such as {"rolloutplancontent": "Upgrade one node at a time", "backoutplancontent": "Reload the old image", "locations_id": 3}. Values are text, numbers or true/false. The fields above have their own settings. |

## `glpi.change.get`

**Get GLPI Change** · category: GLPI · kinds: `CHECK`

Read a GLPI change's status, approval and chosen fields, and optionally require a status or an approval, such as an accepted change.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change's id, a whole number such as 42 (the number GLPI shows on the change), or a template such as &#123;&#123; steps.change.output.id }}. (required) |
| `url` | string |  | GLPI URL — Address GLPI is served at, such as https://glpi.example.com or https://example.com/glpi, without /apirest.php. Change links in the output are built from it. May use templates such as &#123;&#123; vars.GLPI.url }}. (required) |
| `auth_type` | enum: user_token, basic | `"user_token"` | Authentication — How the step opens a GLPI session. User token, the default, sends the API token of a GLPI user (My settings, API token), which can be revoked on its own. Basic sends a GLPI user's login and password. |
| `username` | string | `""` | Login — For Basic: the GLPI user's login. May use templates. |
| `password` | string |  | User Token or Password — The user's API token (User token) or password (Basic): a secret reference such as vault://orgs/acme/secrets/glpi/user_token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user a profile with only the rights the flow needs on changes. (required) |
| `app_token` | string | `""` | App Token — The app token of the GLPI API client (Setup, General, API) this step connects as, as a secret reference, a &#123;&#123; secret('...') }} template or literal text. Empty when that API client has none. |
| `entity_id` | integer, or empty | `null` | Entity — The id of the GLPI entity to work in (Administration, Entities; 0 is the root entity), with the entities below it. A new change is created in it. Empty uses the user's default entity, as GLPI does at login. |
| `allow_insecure_auth` | boolean | `false` | Allow credentials over HTTP — Send the token or password to a plain http:// GLPI URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal GLPI that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate GLPI's certificate on HTTPS. Turn off only for a test GLPI with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for GLPI instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to GLPI, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `fields` | array of string |  | Fields — More fields to read, by GLPI field name, such as rolloutplancontent or time_to_resolve; later steps read steps.&lt;id&gt;.output.fields.&lt;field&gt;. A dropdown, such as locations_id, gives its name. Id, title, status, approval, urgency, impact, priority, category and entity are always read. |
| `require_status` | array of string |  | Required Status — Statuses the change must have, by value or English name, case ignored, such as 7 (Accepted); the step fails on any other. Empty requires none. |
| `require_approval` | array of string |  | Required Approval — Approvals the change must have: none, waiting, accepted or refused, case ignored, such as accepted; the step fails on any other. Empty requires none. |

## `glpi.change.update`

**Update GLPI Change** · category: GLPI · kinds: `ACTION`

Move a GLPI change to a status, such as Accepted or Closed, and set other fields, such as its rollout plan.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change's id, a whole number such as 42 (the number GLPI shows on the change), or a template such as &#123;&#123; steps.change.output.id }}. (required) |
| `url` | string |  | GLPI URL — Address GLPI is served at, such as https://glpi.example.com or https://example.com/glpi, without /apirest.php. Change links in the output are built from it. May use templates such as &#123;&#123; vars.GLPI.url }}. (required) |
| `auth_type` | enum: user_token, basic | `"user_token"` | Authentication — How the step opens a GLPI session. User token, the default, sends the API token of a GLPI user (My settings, API token), which can be revoked on its own. Basic sends a GLPI user's login and password. |
| `username` | string | `""` | Login — For Basic: the GLPI user's login. May use templates. |
| `password` | string |  | User Token or Password — The user's API token (User token) or password (Basic): a secret reference such as vault://orgs/acme/secrets/glpi/user_token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user a profile with only the rights the flow needs on changes. (required) |
| `app_token` | string | `""` | App Token — The app token of the GLPI API client (Setup, General, API) this step connects as, as a secret reference, a &#123;&#123; secret('...') }} template or literal text. Empty when that API client has none. |
| `entity_id` | integer, or empty | `null` | Entity — The id of the GLPI entity to work in (Administration, Entities; 0 is the root entity), with the entities below it. A new change is created in it. Empty uses the user's default entity, as GLPI does at login. |
| `allow_insecure_auth` | boolean | `false` | Allow credentials over HTTP — Send the token or password to a plain http:// GLPI URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal GLPI that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate GLPI's certificate on HTTPS. Turn off only for a test GLPI with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for GLPI instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to GLPI, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `status` | string | `""` | Status — The status to move the change to: its value, such as 7, or its English name, such as Accepted, case ignored. A change's statuses: 1 New, 9 Evaluation, 10 Approval, 7 Accepted, 4 Pending, 11 Testing, 12 Qualification, 5 Applied, 8 Review, 6 Closed, and from GLPI 11 on 13 Refused and 14 Cancelled. A change already in it is left alone, so a re-run passes. Empty sets only Other Fields. |
| `fields` | object |  | Other Fields — Fields to set as JSON, by GLPI field name, such as {"rolloutplancontent": "Done in two waves", "urgency": 4}. Values are text, numbers or true/false. Written before the status. |

## `glpi.change.wait`

**Wait For GLPI Change** · category: GLPI · kinds: `WAIT`

Wait until a GLPI change reaches a status or an approval, such as accepted or Accepted, and fail early on another, such as refused or Cancelled.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change's id, a whole number such as 42 (the number GLPI shows on the change), or a template such as &#123;&#123; steps.change.output.id }}. (required) |
| `url` | string |  | GLPI URL — Address GLPI is served at, such as https://glpi.example.com or https://example.com/glpi, without /apirest.php. Change links in the output are built from it. May use templates such as &#123;&#123; vars.GLPI.url }}. (required) |
| `auth_type` | enum: user_token, basic | `"user_token"` | Authentication — How the step opens a GLPI session. User token, the default, sends the API token of a GLPI user (My settings, API token), which can be revoked on its own. Basic sends a GLPI user's login and password. |
| `username` | string | `""` | Login — For Basic: the GLPI user's login. May use templates. |
| `password` | string |  | User Token or Password — The user's API token (User token) or password (Basic): a secret reference such as vault://orgs/acme/secrets/glpi/user_token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user a profile with only the rights the flow needs on changes. (required) |
| `app_token` | string | `""` | App Token — The app token of the GLPI API client (Setup, General, API) this step connects as, as a secret reference, a &#123;&#123; secret('...') }} template or literal text. Empty when that API client has none. |
| `entity_id` | integer, or empty | `null` | Entity — The id of the GLPI entity to work in (Administration, Entities; 0 is the root entity), with the entities below it. A new change is created in it. Empty uses the user's default entity, as GLPI does at login. |
| `allow_insecure_auth` | boolean | `false` | Allow credentials over HTTP — Send the token or password to a plain http:// GLPI URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal GLPI that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate GLPI's certificate on HTTPS. Turn off only for a test GLPI with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for GLPI instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to GLPI, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `until_statuses` | array of string |  | Until Statuses — Statuses that end the wait with success, by value or English name, case ignored, such as 7 (Accepted). |
| `until_approvals` | array of string |  | Until Approvals — Approvals that end the wait with success: none, waiting, accepted or refused, such as accepted. Give these, Until Statuses, or both. |
| `fail_statuses` | array of string |  | Fail Statuses — Statuses that end the wait with failure at once, such as 14 (Cancelled). Empty waits until success or Max Wait. |
| `fail_approvals` | array of string |  | Fail Approvals — Approvals that end the wait with failure at once, such as refused. |
| `poll_interval_seconds` | integer | `60` | Poll Interval (sec) — Seconds from the start of one read of the change to the start of the next. Defaults to 60; at least 15, to spare GLPI. |
| `max_wait_seconds` | integer | `3600` | Max Wait (sec) — Time limit for the whole step, in seconds; the step fails when the change has not reached Until Statuses or Until Approvals by then. Defaults to 3600; at most 86400 (24 hours). The step's timeout is raised to cover it. |

## `gnmi.cancel_commit`

**gNMI Cancel Commit** · category: Actions · kinds: `ACTION`, `EXECUTE`

Roll back the commit an earlier gNMI Set step left pending.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `9339` | Port — The gNMI port of a device whose inventory record sets none (access_config.gnmi.port, which wins). Defaults to 9339 (the IANA port); vendors differ: 6030 on Arista EOS, 57400 on Nokia SR Linux and Cisco IOS XR, 32767 on Junos. |
| `credentials` | enum: device, step, none | `"device"` | Login — Device uses each device's SSH username and password from the inventory. Step uses Username and Password below for every device. None sends no login, for a device that authenticates by client certificate alone. |
| `username` | string | `""` | Username — The gNMI username for every device. |
| `password` | string | `""` | Password — The password: a secret reference such as vault://orgs/acme/secrets/gnmi/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. |
| `use_tls` | boolean | `true` | Use TLS — Encrypt the connection and verify the device's certificate. Off sends gRPC in plaintext, for lab devices only. |
| `ca_bundle` | string | `""` | CA Bundle — Trust only these certificates for the device, instead of the system authorities and the organization's trusted CAs: PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. For a lab device with a self-signed certificate, give that certificate. Empty trusts the system authorities plus the organization's trusted CAs (Settings, Trusted CAs). |
| `tls_server_name` | string | `""` | TLS Server Name — The name the device's certificate must carry, when it is not the device's management address. Empty checks the management address. |
| `client_certificate` | string | `""` | Client Certificate — A certificate the step presents to the device (mutual TLS): PEM text or a secret reference. Set it with Client Key. |
| `client_key` | string | `""` | Client Key — The private key of Client Certificate: a secret reference such as vault://orgs/acme/secrets/gnmi/client-key, or a &#123;&#123; secret('...') }} template. |
| `allow_insecure_auth` | boolean | `false` | Allow login without TLS — Send the username and password over a plaintext connection, where anyone on the path can read them. Only for lab devices. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting, the TLS handshake and the first request (Capabilities) may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request. Defaults to 120. |
| `change_step` | string | `""` | Change Step — The gnmi.set step that left the commit pending (Commit: confirm in a later step). Its output names each device's commit id. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 10. |

## `gnmi.commit`

**gNMI Confirm Commit** · category: Actions · kinds: `ACTION`, `EXECUTE`

Confirm the commit an earlier gNMI Set step left pending.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `9339` | Port — The gNMI port of a device whose inventory record sets none (access_config.gnmi.port, which wins). Defaults to 9339 (the IANA port); vendors differ: 6030 on Arista EOS, 57400 on Nokia SR Linux and Cisco IOS XR, 32767 on Junos. |
| `credentials` | enum: device, step, none | `"device"` | Login — Device uses each device's SSH username and password from the inventory. Step uses Username and Password below for every device. None sends no login, for a device that authenticates by client certificate alone. |
| `username` | string | `""` | Username — The gNMI username for every device. |
| `password` | string | `""` | Password — The password: a secret reference such as vault://orgs/acme/secrets/gnmi/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. |
| `use_tls` | boolean | `true` | Use TLS — Encrypt the connection and verify the device's certificate. Off sends gRPC in plaintext, for lab devices only. |
| `ca_bundle` | string | `""` | CA Bundle — Trust only these certificates for the device, instead of the system authorities and the organization's trusted CAs: PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. For a lab device with a self-signed certificate, give that certificate. Empty trusts the system authorities plus the organization's trusted CAs (Settings, Trusted CAs). |
| `tls_server_name` | string | `""` | TLS Server Name — The name the device's certificate must carry, when it is not the device's management address. Empty checks the management address. |
| `client_certificate` | string | `""` | Client Certificate — A certificate the step presents to the device (mutual TLS): PEM text or a secret reference. Set it with Client Key. |
| `client_key` | string | `""` | Client Key — The private key of Client Certificate: a secret reference such as vault://orgs/acme/secrets/gnmi/client-key, or a &#123;&#123; secret('...') }} template. |
| `allow_insecure_auth` | boolean | `false` | Allow login without TLS — Send the username and password over a plaintext connection, where anyone on the path can read them. Only for lab devices. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting, the TLS handshake and the first request (Capabilities) may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request. Defaults to 120. |
| `change_step` | string | `""` | Change Step — The gnmi.set step that left the commit pending (Commit: confirm in a later step). Its output names each device's commit id. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 10. |

## `gnmi.get`

**gNMI Get** · category: Checks · kinds: `CHECK`, `EXECUTE`

Read configuration or state data from devices over gNMI.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `9339` | Port — The gNMI port of a device whose inventory record sets none (access_config.gnmi.port, which wins). Defaults to 9339 (the IANA port); vendors differ: 6030 on Arista EOS, 57400 on Nokia SR Linux and Cisco IOS XR, 32767 on Junos. |
| `credentials` | enum: device, step, none | `"device"` | Login — Device uses each device's SSH username and password from the inventory. Step uses Username and Password below for every device. None sends no login, for a device that authenticates by client certificate alone. |
| `username` | string | `""` | Username — The gNMI username for every device. |
| `password` | string | `""` | Password — The password: a secret reference such as vault://orgs/acme/secrets/gnmi/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. |
| `use_tls` | boolean | `true` | Use TLS — Encrypt the connection and verify the device's certificate. Off sends gRPC in plaintext, for lab devices only. |
| `ca_bundle` | string | `""` | CA Bundle — Trust only these certificates for the device, instead of the system authorities and the organization's trusted CAs: PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. For a lab device with a self-signed certificate, give that certificate. Empty trusts the system authorities plus the organization's trusted CAs (Settings, Trusted CAs). |
| `tls_server_name` | string | `""` | TLS Server Name — The name the device's certificate must carry, when it is not the device's management address. Empty checks the management address. |
| `client_certificate` | string | `""` | Client Certificate — A certificate the step presents to the device (mutual TLS): PEM text or a secret reference. Set it with Client Key. |
| `client_key` | string | `""` | Client Key — The private key of Client Certificate: a secret reference such as vault://orgs/acme/secrets/gnmi/client-key, or a &#123;&#123; secret('...') }} template. |
| `allow_insecure_auth` | boolean | `false` | Allow login without TLS — Send the username and password over a plaintext connection, where anyone on the path can read them. Only for lab devices. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting, the TLS handshake and the first request (Capabilities) may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request. Defaults to 120. |
| `paths` | array of string |  | Paths (one per line) — What to read, one gNMI path per line, such as /interfaces/interface[name=Ethernet1]/state. Write origin:/path for another origin (openconfig:/system). A key value from a template is written [name=&#123;&#123; inputs.interface \| tojson }}]. |
| `data_type` | enum: all, config, state, operational | `"all"` | Data — All reads configuration and state; Config only configuration (read-write) nodes; State only state (read-only) nodes; Operational only state nodes that are not derived from configuration. Defaults to all. |
| `encoding` | enum: auto, json_ietf, json, proto, ascii | `"auto"` | Encoding — How the device encodes the data. Auto takes JSON_IETF, else JSON, else PROTO, whichever the device lists first in that order. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 10. |

## `gnmi.set`

**gNMI Set** · category: Actions · kinds: `EXECUTE`

Change configuration on devices over gNMI: delete, replace and update paths as one transaction, with a dry run and the values before and after.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `9339` | Port — The gNMI port of a device whose inventory record sets none (access_config.gnmi.port, which wins). Defaults to 9339 (the IANA port); vendors differ: 6030 on Arista EOS, 57400 on Nokia SR Linux and Cisco IOS XR, 32767 on Junos. |
| `credentials` | enum: device, step, none | `"device"` | Login — Device uses each device's SSH username and password from the inventory. Step uses Username and Password below for every device. None sends no login, for a device that authenticates by client certificate alone. |
| `username` | string | `""` | Username — The gNMI username for every device. |
| `password` | string | `""` | Password — The password: a secret reference such as vault://orgs/acme/secrets/gnmi/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. |
| `use_tls` | boolean | `true` | Use TLS — Encrypt the connection and verify the device's certificate. Off sends gRPC in plaintext, for lab devices only. |
| `ca_bundle` | string | `""` | CA Bundle — Trust only these certificates for the device, instead of the system authorities and the organization's trusted CAs: PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. For a lab device with a self-signed certificate, give that certificate. Empty trusts the system authorities plus the organization's trusted CAs (Settings, Trusted CAs). |
| `tls_server_name` | string | `""` | TLS Server Name — The name the device's certificate must carry, when it is not the device's management address. Empty checks the management address. |
| `client_certificate` | string | `""` | Client Certificate — A certificate the step presents to the device (mutual TLS): PEM text or a secret reference. Set it with Client Key. |
| `client_key` | string | `""` | Client Key — The private key of Client Certificate: a secret reference such as vault://orgs/acme/secrets/gnmi/client-key, or a &#123;&#123; secret('...') }} template. |
| `allow_insecure_auth` | boolean | `false` | Allow login without TLS — Send the username and password over a plaintext connection, where anyone on the path can read them. Only for lab devices. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting, the TLS handshake and the first request (Capabilities) may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request. Defaults to 120. |
| `deletes` | array of string |  | Delete (one path per line) — Paths to delete, one per line. Applied first. |
| `replaces` | array of string |  | Replace (PATH = JSON, one per line) — Paths whose whole content is replaced by the value, one PATH = JSON per line. Anything under the path the value leaves out is removed. Applied after the deletes. |
| `updates` | array of string |  | Update (PATH = JSON, one per line) — Paths merged with the value, one PATH = JSON per line; what the value leaves out stays as it is. Text values are written in double quotes. A value from a template is written &#123;&#123; inputs.x \| tojson }}. Applied last. |
| `encoding` | enum: auto, json_ietf, json | `"auto"` | Encoding — How values are sent. Auto takes JSON_IETF (RFC 7951) when the device lists it, else JSON. |
| `dry_run` | boolean | `false` | Dry run — Connect, read the current values of the paths and show what would be sent, then stop: nothing is changed. gNMI has no device-side check of a change, so a dry run cannot tell whether the device would accept it. |
| `commit_mode` | enum: direct, check, later | `"direct"` | Commit — Commit directly: the device applies the change at once. Confirm in this step: a confirmed commit (gNMI's commit confirmed extension), confirmed once a second gNMI connection shows the device is still manageable, else cancelled. Confirm in a later step: a confirmed commit left pending for a gnmi.commit step (or gnmi.cancel_commit), which the device rolls back after Confirm Timeout. The two confirmed modes need a device that supports the extension. Defaults to commit directly. |
| `confirm_timeout_seconds` | integer | `600` | Confirm Timeout (sec) — How long the device waits for the confirmation before it restores the previous configuration (30-86400). Defaults to 600. |
| `read_back` | boolean | `true` | Read before and after — Read the configuration of every changed path before the change and after it, and report which paths changed. Off sends the change alone. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 1. |

## `http.request`

**HTTP Request** · category: Actions · kinds: `ACTION`

Send an HTTP(S) request with any method, headers, body and authentication, and return the response for later steps.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | URL — Address the request goes to, starting with https:// or http://, such as https://api.example.com/v1/items. May use templates such as &#123;&#123; inputs.base_url }}/items. Credentials never go in the URL: use Authentication. (required) |
| `method` | enum: GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS | `"GET"` | Method — HTTP method of the request. GET, HEAD and OPTIONS send no body. Defaults to GET. |
| `query` | object |  | Query Parameters — Query parameters added to the URL, NAME=value, one per line. A parameter the URL already carries is replaced. Values may use templates. |
| `headers` | object |  | Headers — Request headers, Name=value, one per line, such as Accept=application/json. Values may use templates. Put credentials in Authentication instead: a redirect to another origin drops the credentials and every header set here except Accept, Accept-Language, Content-Type and User-Agent. Host, Content-Length, Transfer-Encoding and Connection are set by the step. |
| `json_body` | object | `null` | JSON Body — Request body sent as JSON, with Content-Type application/json unless Headers set another. Text is parsed as JSON, so a template that renders JSON works, such as {"name": "&#123;&#123; inputs.name }}"}. Not allowed with GET, HEAD or OPTIONS, or together with Text Body. |
| `text_body` | string | `""` | Text Body — Request body sent as written, with Content-Type text/plain; charset=utf-8 unless Headers set another. Not allowed with GET, HEAD or OPTIONS, or together with JSON Body. |
| `auth_type` | enum: none, bearer, basic, header | `"none"` | Authentication — How the request authenticates: none; a bearer token (Authorization: Bearer and the secret); basic, with a username and the secret as password; or a custom header carrying the secret. Credentials go only to the URL's own scheme, host and port: a redirect elsewhere drops them. They need an https:// URL unless Allow credentials over HTTP is on. |
| `auth_secret` | string | `""` | Secret — The token or password: a secret reference such as vault://orgs/acme/secrets/api/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. |
| `auth_username` | string | `""` | Username — Username for basic authentication; it may not contain a colon. May use templates. |
| `auth_header_name` | string | `"Authorization"` | Header Name — Header that carries the secret when Authentication is Custom header, such as X-API-Key. Defaults to Authorization. |
| `auth_prefix` | string | `""` | Value Prefix — Text sent before the secret in the custom header, such as 'Token ' with its trailing space. Empty sends the secret alone. |
| `allow_insecure_auth` | boolean | `false` | Allow credentials over HTTP — Send the Authentication credential to a plain http:// URL. Off by default, because over HTTP the token or password travels unencrypted and anyone on the network path can read it; turn on only for an internal endpoint that offers no HTTPS. |
| `expected_status` | string | `"200-299"` | Expected Status — Comma-separated status codes and ranges that count as success, such as 200-299,304. Defaults to 200-299. With pagination every page must match. |
| `request_timeout_seconds` | integer | `30` | Timeout (sec) — Time limit for each request, in seconds: connecting, sending and reading the whole response. Redirect hops and pages each get their own. Defaults to 30; 1 to 600. |
| `follow_redirects` | boolean | `false` | Follow redirects — Follow 3xx redirects, at most 10, and report the final response. Off by default, when the redirect response itself is the result. Every hop is checked against the egress policy, and a redirect to a scheme other than http or https, or one that would send the request body to another origin, is refused. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate the server's certificate on HTTPS requests. Turn off only for test endpoints with self-signed certificates, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for this request instead of the public certificate authorities and the organization's trusted CAs, which pins them: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `max_response_bytes` | integer | `1048576` | Max Response Size (bytes) — Largest response body the step reads, in bytes, summed over all pages. A larger response fails the step instead of being cut short. Defaults to 1048576 (1 MiB); at most 16777216 (16 MiB). |
| `extract` | object |  | Extract — Values to pick from the JSON response, NAME=path one per line, such as id=results[0].id. A path is keys separated by dots, [n] for list items (negative counts from the end), and an optional leading $. A missing value is null. Later steps read them as steps.&lt;id&gt;.output.extracted.NAME. |
| `sensitive` | boolean | `false` | Sensitive response — Treat the response as secret: its body, data and extracted values stay out of the output and evidence, which keep the status, headers, size and SHA-256 of the body. Off by default. |
| `paginate_next` | string | `""` | Next Page Path — Path of the next page's URL in each JSON response, such as next. A missing, null or empty value ends pagination. Next pages are fetched with GET, the same headers and credentials, and must stay on the first request's scheme, host and port. Needs GET, Items Path, and Max Pages above 1. |
| `paginate_items` | string | `""` | Items Path — Path of the item list in each JSON response, such as results. The output's data is the first page with this list replaced by the items of every page. |
| `max_pages` | integer | `1` | Max Pages — Most pages fetched, the first included. 1, the default, fetches a single response; at most 100. |

## `inventory.sync`

**Sync Inventory** · category: Actions · kinds: `ACTION`

Sync an inventory provider of the run's organization now, so later steps see what the source of truth holds, such as a device a previous step created there.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `provider` | string |  | Provider — The inventory provider to sync, by its id (netbox:primary) or its name (primary). Only providers of the run's organization are found, and only one an administrator has opened to flows ('Flows may sync this provider') may be synced. (required) |
| `max_age_seconds` | integer | `0` | Skip if synced within (seconds) — When the provider's last sync succeeded no longer ago than this, no sync runs and the step succeeds with status 'fresh'. 0 (the default) always syncs. |
| `wait_seconds` | integer | `300` | Wait for a running sync (seconds) — When another sync of the provider is running, ask again every 10 seconds for up to this long, then start this step's own sync. 0 fails at once with status 'busy'. |
| `fail_on_partial` | boolean | `false` | Fail on a partial sync — A partial sync brought devices and sites up to date but failed for some other object type (VLANs, say). Off (the default): the step succeeds. On: it fails. |
| `timeout_seconds` | integer | `1800` | Timeout (seconds) — The longest the whole step may take, waiting for a running sync included. Leave room for the platform's sync deadline (15 minutes unless an administrator changed it). |

## `jira.issue.comment`

**Comment on Jira Issue** · category: Jira · kinds: `ACTION`

Add a comment to a Jira issue, such as a run's result or a link to it.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `issue_key` | string |  | Issue Key — Key of the issue, such as HAPPR-12. May use templates such as &#123;&#123; steps.ticket.output.key }}. (required) |
| `url` | string |  | Jira URL — Address of the Jira site, such as https://acme.atlassian.net, without /rest/api. Issue links in the output are built from it. May use templates such as &#123;&#123; vars.JIRA.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, is Jira Cloud's: the account's email as Username and an API token. Bearer sends the token as Authorization: Bearer, for a Jira personal access token. |
| `username` | string | `""` | Username — For Basic: the Jira account's email address (Jira Cloud) or username. May use templates. |
| `api_token` | string |  | API Token — The API token (Basic) or personal access token (Bearer): a secret reference such as vault://orgs/acme/secrets/jira/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the account only the Jira permissions the flow needs. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// Jira URL. Off by default, because over HTTP the token travels unencrypted; turn on only for an internal Jira that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate Jira's certificate on HTTPS. Turn off only for a test Jira with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for Jira instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to Jira, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `comment` | object | `""` | Comment — The comment. Plain text: a blank line starts a new paragraph. An Atlassian Document Format document (JSON with type doc) is sent as written. May use templates such as Run &#123;&#123; run_id }} finished. |

## `jira.issue.create`

**Create Jira Issue** · category: Jira · kinds: `ACTION`

Open a Jira issue with a summary, description, labels and other fields, and return its key and link for later steps.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | Jira URL — Address of the Jira site, such as https://acme.atlassian.net, without /rest/api. Issue links in the output are built from it. May use templates such as &#123;&#123; vars.JIRA.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, is Jira Cloud's: the account's email as Username and an API token. Bearer sends the token as Authorization: Bearer, for a Jira personal access token. |
| `username` | string | `""` | Username — For Basic: the Jira account's email address (Jira Cloud) or username. May use templates. |
| `api_token` | string |  | API Token — The API token (Basic) or personal access token (Bearer): a secret reference such as vault://orgs/acme/secrets/jira/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the account only the Jira permissions the flow needs. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// Jira URL. Off by default, because over HTTP the token travels unencrypted; turn on only for an internal Jira that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate Jira's certificate on HTTPS. Turn off only for a test Jira with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for Jira instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to Jira, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `project_key` | string |  | Project Key — Key of the Jira project the issue goes to, such as NET. May use templates. (required) |
| `issue_type` | string | `"Task"` | Issue Type — Name of the issue type, as the project has it, such as Task, Bug or Change; a number is read as the type's ID. Defaults to Task. |
| `summary` | string |  | Summary — The issue's one-line title, at most 255 characters. May use templates such as Upgrade &#123;&#123; inputs.site }}. (required) |
| `description` | object | `""` | Description — The issue's description. Plain text: a blank line starts a new paragraph. An Atlassian Document Format document (JSON with type doc) is sent as written. May use templates. |
| `labels` | array of string |  | Labels — Labels to put on the issue, without spaces. The step adds its own hegemony-&lt;hash&gt; label, which marks the issue as this step run's. |
| `fields` | object |  | Other Fields — More issue fields as JSON, by field ID, such as {"priority": {"name": "High"}, "customfield_10010": "x"}. Project, issue type, summary, description and labels have their own settings. |

## `jira.issue.get`

**Get Jira Issue** · category: Jira · kinds: `CHECK`

Read a Jira issue's status, summary, assignee and chosen fields, and optionally require a status, such as an approved change ticket.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `issue_key` | string |  | Issue Key — Key of the issue, such as HAPPR-12. May use templates such as &#123;&#123; steps.ticket.output.key }}. (required) |
| `url` | string |  | Jira URL — Address of the Jira site, such as https://acme.atlassian.net, without /rest/api. Issue links in the output are built from it. May use templates such as &#123;&#123; vars.JIRA.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, is Jira Cloud's: the account's email as Username and an API token. Bearer sends the token as Authorization: Bearer, for a Jira personal access token. |
| `username` | string | `""` | Username — For Basic: the Jira account's email address (Jira Cloud) or username. May use templates. |
| `api_token` | string |  | API Token — The API token (Basic) or personal access token (Bearer): a secret reference such as vault://orgs/acme/secrets/jira/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the account only the Jira permissions the flow needs. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// Jira URL. Off by default, because over HTTP the token travels unencrypted; turn on only for an internal Jira that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate Jira's certificate on HTTPS. Turn off only for a test Jira with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for Jira instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to Jira, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `fields` | array of string |  | Fields — More fields to read, by field ID, such as priority, duedate or customfield_10010; later steps read steps.&lt;id&gt;.output.fields.&lt;field&gt;. Summary, status, assignee and labels are always read. |
| `require_status` | array of string |  | Required Status — Statuses the issue must be in, case ignored, such as Approved; the step fails when it is in any other. Empty only reads the issue. |

## `jira.issue.transition`

**Transition Jira Issue** · category: Jira · kinds: `ACTION`

Move a Jira issue to a target status or through a named transition, with an optional comment.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `issue_key` | string |  | Issue Key — Key of the issue, such as HAPPR-12. May use templates such as &#123;&#123; steps.ticket.output.key }}. (required) |
| `url` | string |  | Jira URL — Address of the Jira site, such as https://acme.atlassian.net, without /rest/api. Issue links in the output are built from it. May use templates such as &#123;&#123; vars.JIRA.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, is Jira Cloud's: the account's email as Username and an API token. Bearer sends the token as Authorization: Bearer, for a Jira personal access token. |
| `username` | string | `""` | Username — For Basic: the Jira account's email address (Jira Cloud) or username. May use templates. |
| `api_token` | string |  | API Token — The API token (Basic) or personal access token (Bearer): a secret reference such as vault://orgs/acme/secrets/jira/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the account only the Jira permissions the flow needs. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// Jira URL. Off by default, because over HTTP the token travels unencrypted; turn on only for an internal Jira that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate Jira's certificate on HTTPS. Turn off only for a test Jira with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for Jira instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to Jira, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `transition` | string |  | Transition or Status — Where to move the issue: the target status (such as Done) or the transition's name (such as Approve), case ignored. A status is the safer choice: an issue already in it is left alone, so a re-run passes. (required) |
| `comment` | object | `""` | Comment — A comment added with the transition, as plain text or an Atlassian Document Format document. Empty adds none. Not added when the issue is already in the target status. |

## `jira.issue.wait`

**Wait For Jira Issue** · category: Jira · kinds: `WAIT`

Wait until a Jira issue reaches a status, such as Approved, and fail early on another, such as Rejected.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `issue_key` | string |  | Issue Key — Key of the issue, such as HAPPR-12. May use templates such as &#123;&#123; steps.ticket.output.key }}. (required) |
| `url` | string |  | Jira URL — Address of the Jira site, such as https://acme.atlassian.net, without /rest/api. Issue links in the output are built from it. May use templates such as &#123;&#123; vars.JIRA.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, is Jira Cloud's: the account's email as Username and an API token. Bearer sends the token as Authorization: Bearer, for a Jira personal access token. |
| `username` | string | `""` | Username — For Basic: the Jira account's email address (Jira Cloud) or username. May use templates. |
| `api_token` | string |  | API Token — The API token (Basic) or personal access token (Bearer): a secret reference such as vault://orgs/acme/secrets/jira/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the account only the Jira permissions the flow needs. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// Jira URL. Off by default, because over HTTP the token travels unencrypted; turn on only for an internal Jira that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate Jira's certificate on HTTPS. Turn off only for a test Jira with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for Jira instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to Jira, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `until_statuses` | array of string |  | Until Statuses — Statuses that end the wait with success, case ignored, such as Approved or Done. (required) |
| `fail_statuses` | array of string |  | Fail Statuses — Statuses that end the wait with failure at once, case ignored, such as Rejected. Empty waits until Until Statuses or Max Wait. |
| `poll_interval_seconds` | integer | `60` | Poll Interval (sec) — Seconds from the start of one read of the issue to the start of the next. Defaults to 60; at least 15, to spare Jira's rate limits. |
| `max_wait_seconds` | integer | `3600` | Max Wait (sec) — Time limit for the whole step, in seconds; the step fails when the issue has not reached Until Statuses by then. Defaults to 3600; at most 86400 (24 hours). The step's timeout is raised to cover it. |

## `monitor.connectivity`

**Connectivity Monitor** · category: Checks · kinds: `CHECK`

Continuously probe targets in the background during a flow run.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `check_type` | enum: dns_resolve, http_health, icmp_ping, tcp_connect | `"tcp_connect"` | Check Type — The kind of probe sent to each target on every sample, such as a TCP connection attempt, an ICMP echo, an HTTP health request, or a DNS lookup. Options come from the host's monitor check registry and the value is validated when the step runs. Defaults to a plain TCP connect check. |
| `port` | integer, or empty | `null` | Port — TCP port probed on each target by the port-based checks such as TCP Connect and HTTP Health. When empty, HTTP Health uses 80 and the other checks 22 (SSH). Ignored by checks that do not connect to a port, such as ICMP Ping and DNS Resolve. Must be between 1 and 65535. |
| `interval_ms` | integer | `5000` | Interval (ms) — Time between successive samples, in milliseconds. Defaults to 5000 (one sample every five seconds); minimum 100. |
| `schedule_mode` | enum: count, duration, until_join | `"count"` | Schedule Mode — How the monitor decides when to stop sampling: after a fixed number of samples, after a fixed duration, or - with Until Join - when the flow engine stops it at the branch's join point. Defaults to a fixed count. |
| `count` | integer | `10` | Count — Number of samples to take before the monitor stops on its own. Only used when Schedule Mode is Fixed Count. Defaults to 10; minimum 1. |
| `duration_seconds` | integer | `60` | Duration (sec) — How long the monitor keeps sampling, in seconds, before it stops on its own. Only used when Schedule Mode is Duration. Defaults to 60; minimum 1. |
| `attempt_timeout_seconds` | integer | `10` | Timeout (sec) — Per-sample time limit in seconds: how long each probe waits for an answer before giving up on that sample. Defaults to 10; minimum 1. |
| `url_path` | string | `""` | URL Path — Request path for the HTTP Health check, e.g. /health. Used only when Check Type is HTTP Health; when omitted, /health is probed. |
| `ping_count` | integer | `3` | Ping Count — Echo requests sent to each target on every ICMP Ping sample. Used only when Check Type is ICMP Ping. Defaults to 3; must be between 1 and 10. |
| `socks_proxy` | string | `""` | SOCKS Proxy — Optional authenticated SOCKS5 proxy for the TCP-based checks (tcp_connect, http_health), so a monitor can reach targets only accessible through a bastion (e.g. a lab management subnet behind dind:1080). socks5[h]://[user:pass@]host:port. Not usable by icmp_ping or dns_resolve — neither ICMP nor DNS traverses a SOCKS5 CONNECT tunnel, so those checks reject a configured proxy rather than probe the wrong path. |

## `napalm.config`

**NAPALM Config** · category: Actions · kinds: `ACTION`, `EXECUTE`

Change device configuration with NAPALM: merge or replace, diff, dry run and confirmed commit.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long logging in to the device may take. Defaults to 15. |
| `command_timeout_seconds` | integer | `120` | Command Timeout (sec) — How long the device may take to answer one NAPALM operation (a large configuration, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `config` | string |  | Configuration — The configuration in the device's own syntax. Templates such as &#123;&#123; inputs.service_address }} are filled in before it is sent. (required) |
| `mode` | enum: merge, replace | `"merge"` | Mode — Merge adds the lines to the running configuration. Replace makes the text the whole configuration: anything it leaves out is removed. Cisco NX-OS supports merge only. Defaults to merge. |
| `dry_run` | boolean | `false` | Dry run — Only show the difference, then discard it: nothing on the device changes. Use it before an approval, and commit in a later step. |
| `revert_in_seconds` | integer | `0` | Confirm Within (sec) — 0 commits at once. Otherwise a confirmed commit: the device rolls the change back by itself after this long unless the step confirms it, which it does once a new session shows the device can still be managed. A multiple of 60, from 60 to 86340 (23 h 59 min) on Arista EOS, and to 7200 (2 h) on Cisco IOS, which also needs the archive feature. Cisco NX-OS does not support it. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 1. |

## `napalm.get`

**NAPALM Get** · category: Checks · kinds: `CHECK`, `EXECUTE`

Read vendor-neutral structured data (facts, interfaces, BGP, ...) with NAPALM.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long logging in to the device may take. Defaults to 15. |
| `command_timeout_seconds` | integer | `120` | Command Timeout (sec) — How long the device may take to answer one NAPALM operation (a large configuration, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `getters` | array of string |  | Getters — What to read, one getter per line, such as facts, interfaces or bgp_neighbors. Each gives the same data shape on every platform. Defaults to facts. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 10. |

## `napalm.rollback`

**NAPALM Rollback** · category: Actions · kinds: `ACTION`, `EXECUTE`

Return devices to the configuration before the last NAPALM commit.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long logging in to the device may take. Defaults to 15. |
| `command_timeout_seconds` | integer | `120` | Command Timeout (sec) — How long the device may take to answer one NAPALM operation (a large configuration, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 1. |

## `netbox.ipam.allocate`

**NetBox Allocate** · category: NetBox · kinds: `ACTION`

Take the next free IP address, prefix, VLAN or ASN from a NetBox pool, or return what an earlier attempt already took.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | NetBox URL — Address of NetBox, without /api, such as https://netbox.example.com. May use templates such as &#123;&#123; vars.NETBOX.url }}. (required) |
| `token` | string |  | API Token — NetBox API token: a secret reference such as vault://orgs/acme/secrets/netbox/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the token only the permissions the flow needs. (required) |
| `token_type` | enum: auto, v1, v2 | `"auto"` | Token Type — How the token is sent. Auto, the default, sends a token starting with nbt_ as a v2 token (Authorization: Bearer, NetBox 4.5 and later) and any other as a v1 token (Authorization: Token). |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// NetBox URL. Off by default, because over HTTP the token travels unencrypted and anyone on the network path can read it; turn on only for an internal NetBox that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate NetBox's certificate on HTTPS. Turn off only for a test NetBox with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for NetBox instead of the public certificate authorities and the organization's trusted CAs, which pins them: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `branch` | string | `""` | Branch — Schema ID of a NetBox Branching branch to work in (sent as the X-NetBox-Branch header), so changes stay in the branch until it is merged. Empty works on main. Needs the netbox-branching plugin. |
| `request_timeout_seconds` | integer | `30` | Timeout (sec) — Time limit for each request to NetBox, in seconds: connecting, sending and reading the whole response. Each page and each retry gets its own. Defaults to 30; 1 to 600. |
| `allocate` | enum: ip_from_prefix, ip_from_range, prefix_from_prefix, vlan_from_group, asn_from_range | `"ip_from_prefix"` | Allocate — What to take, and from where: an IP address from a prefix or an IP range, a child prefix from a prefix, a VLAN from a VLAN group, or an ASN from an ASN range. |
| `pool_id` | string | `""` | Pool ID — NetBox ID of the prefix, IP range, VLAN group or ASN range to take from. Either this or Pool Filters. May use templates. |
| `pool_filters` | object |  | Pool Filters — Filters that find the pool when Pool ID is empty, NAME=value one per line, such as prefix=10.20.0.0/24 and vrf_id=3, or name=servers for a VLAN group. They must match exactly one. |
| `prefix_length` | integer, or empty | `null` | Prefix Length — Length of the child prefix to take, such as 28. Required for a prefix. |
| `count` | integer | `1` | Count — How many to take in one go. Defaults to 1; at most 256. |
| `data` | object | `null` | Data — Fields of the new object, as JSON, such as {"status": "active", "dns_name": "web-01.example.com", "description": "web-01"}. A VLAN needs a name. Text is parsed as JSON. |
| `existing_filters` | object |  | Existing Filters — Filters that find what an earlier attempt of the same work already took, such as dns_name=web-01.example.com. When they match Count objects the step returns those and takes nothing new, so a re-run does not allocate twice; when they match none it allocates. Searched within the pool for prefixes, VLAN groups and ASN ranges, within the range's VRF for IP ranges, so make them specific there. Empty always allocates. |
| `changelog_message` | string | `""` | Change Log Message — Message recorded with the change in NetBox's change log (NetBox 4.4+). |

## `netbox.ipam.release`

**NetBox Release** · category: NetBox · kinds: `ACTION`

Give back an IP address, prefix, VLAN or ASN by deleting it from NetBox; succeeds when it is already gone.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | NetBox URL — Address of NetBox, without /api, such as https://netbox.example.com. May use templates such as &#123;&#123; vars.NETBOX.url }}. (required) |
| `token` | string |  | API Token — NetBox API token: a secret reference such as vault://orgs/acme/secrets/netbox/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the token only the permissions the flow needs. (required) |
| `token_type` | enum: auto, v1, v2 | `"auto"` | Token Type — How the token is sent. Auto, the default, sends a token starting with nbt_ as a v2 token (Authorization: Bearer, NetBox 4.5 and later) and any other as a v1 token (Authorization: Token). |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// NetBox URL. Off by default, because over HTTP the token travels unencrypted and anyone on the network path can read it; turn on only for an internal NetBox that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate NetBox's certificate on HTTPS. Turn off only for a test NetBox with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for NetBox instead of the public certificate authorities and the organization's trusted CAs, which pins them: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `branch` | string | `""` | Branch — Schema ID of a NetBox Branching branch to work in (sent as the X-NetBox-Branch header), so changes stay in the branch until it is merged. Empty works on main. Needs the netbox-branching plugin. |
| `request_timeout_seconds` | integer | `30` | Timeout (sec) — Time limit for each request to NetBox, in seconds: connecting, sending and reading the whole response. Each page and each retry gets its own. Defaults to 30; 1 to 600. |
| `resource` | enum: ip_address, prefix, vlan, asn | `"ip_address"` | Resource — What to give back: an IP address, a prefix, a VLAN or an ASN. |
| `object_id` | string | `""` | Object ID — NetBox ID of the object to release, such as &#123;&#123; steps.allocate.output.id }}. Either this or Filters. |
| `filters` | object |  | Filters — Filters that find the objects to release when Object ID is empty, NAME=value one per line, such as address=10.20.0.5/24 or dns_name=web-01.example.com. |
| `max_objects` | integer | `1` | Max Objects — Most objects Filters may match. More fails the step and releases nothing, so a filter that is too broad cannot delete a whole pool. Defaults to 1. |
| `missing_ok` | boolean | `true` | Missing is OK — Succeed when nothing matches or the object is already gone, so a re-run of a clean-up passes. On by default. |
| `changelog_message` | string | `""` | Change Log Message — Message recorded with the change in NetBox's change log (NetBox 4.4+). |

## `netbox.render_config`

**NetBox Render Config** · category: NetBox · kinds: `ACTION`

Have NetBox render the intended configuration of the target devices from their config templates, and keep it for later steps.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | NetBox URL — Address of NetBox, without /api, such as https://netbox.example.com. May use templates such as &#123;&#123; vars.NETBOX.url }}. (required) |
| `token` | string |  | API Token — NetBox API token: a secret reference such as vault://orgs/acme/secrets/netbox/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the token only the permissions the flow needs. (required) |
| `token_type` | enum: auto, v1, v2 | `"auto"` | Token Type — How the token is sent. Auto, the default, sends a token starting with nbt_ as a v2 token (Authorization: Bearer, NetBox 4.5 and later) and any other as a v1 token (Authorization: Token). |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// NetBox URL. Off by default, because over HTTP the token travels unencrypted and anyone on the network path can read it; turn on only for an internal NetBox that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate NetBox's certificate on HTTPS. Turn off only for a test NetBox with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for NetBox instead of the public certificate authorities and the organization's trusted CAs, which pins them: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `branch` | string | `""` | Branch — Schema ID of a NetBox Branching branch to work in (sent as the X-NetBox-Branch header), so changes stay in the branch until it is merged. Empty works on main. Needs the netbox-branching plugin. |
| `request_timeout_seconds` | integer | `30` | Timeout (sec) — Time limit for each request to NetBox, in seconds: connecting, sending and reading the whole response. Each page and each retry gets its own. Defaults to 30; 1 to 600. |
| `object_type` | enum: device, virtual_machine | `"device"` | Object Type — Render for devices (the step's target devices, or Object IDs) or for virtual machines (Object IDs only). |
| `object_ids` | object | `null` | Object IDs — NetBox IDs to render for, separated by commas or lines, or a list. Empty renders for the step's target devices, which must come from a NetBox inventory provider. |
| `inventory_provider` | string | `""` | Inventory Provider — Hegemony inventory provider of the target devices, such as netbox:main, when the run's devices come from more than one NetBox. Empty: the target devices must all come from one NetBox provider, the one this step's URL points at. |
| `context` | object | `null` | Extra Context — Extra template context as a JSON object, added to the object's config context for this rendering only, such as {"change": "&#123;&#123; inputs.change_id }}"}. Text is parsed as JSON. |

## `netbox.request`

**NetBox Request** · category: NetBox · kinds: `ACTION`

Get, list, create, update or delete NetBox objects, or post to a NetBox endpoint, and return the objects for later steps.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | NetBox URL — Address of NetBox, without /api, such as https://netbox.example.com. May use templates such as &#123;&#123; vars.NETBOX.url }}. (required) |
| `token` | string |  | API Token — NetBox API token: a secret reference such as vault://orgs/acme/secrets/netbox/token, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the token only the permissions the flow needs. (required) |
| `token_type` | enum: auto, v1, v2 | `"auto"` | Token Type — How the token is sent. Auto, the default, sends a token starting with nbt_ as a v2 token (Authorization: Bearer, NetBox 4.5 and later) and any other as a v1 token (Authorization: Token). |
| `allow_insecure_auth` | boolean | `false` | Allow token over HTTP — Send the token to a plain http:// NetBox URL. Off by default, because over HTTP the token travels unencrypted and anyone on the network path can read it; turn on only for an internal NetBox that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate NetBox's certificate on HTTPS. Turn off only for a test NetBox with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for NetBox instead of the public certificate authorities and the organization's trusted CAs, which pins them: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `branch` | string | `""` | Branch — Schema ID of a NetBox Branching branch to work in (sent as the X-NetBox-Branch header), so changes stay in the branch until it is merged. Empty works on main. Needs the netbox-branching plugin. |
| `request_timeout_seconds` | integer | `30` | Timeout (sec) — Time limit for each request to NetBox, in seconds: connecting, sending and reading the whole response. Each page and each retry gets its own. Defaults to 30; 1 to 600. |
| `action` | enum: get, list, create, update, delete, post | `"get"` | Action — What to do: get one object, list objects, create, update or delete objects, or post to an endpoint (a route such as render-config or available-ips). Defaults to get. |
| `endpoint` | string |  | Endpoint — REST path of the objects, after /api/, such as dcim/devices, ipam/ip-addresses or plugins/&lt;plugin&gt;/&lt;objects&gt;. May use templates. (required) |
| `object_id` | string | `""` | Object ID — NetBox ID of the object: required to update, delete or post to one object; for get, either this or Filters. Empty with a list in Data updates or deletes those objects in bulk. May use templates such as &#123;&#123; steps.lookup.output.id }}. |
| `route` | string | `""` | Route — Path after the object (or after the endpoint), such as render-config, available-ips or trace. Required to post. |
| `filters` | object |  | Filters — Query filters, NAME=value one per line, such as name=web-01 or tag=managed; a list repeats the filter (tag: [a, b]). For get without an Object ID they must match exactly one object. Values may use templates. limit and offset are set by the step. |
| `data` | object | `null` | Data — The object to create, the fields to change, or what to post, as JSON: an object, or a list for many objects at once (each with its id to update or delete). Text is parsed as JSON, so a template that renders JSON works, such as {"status": "active", "description": &#123;&#123; inputs.note \| tojson }}}. |
| `changelog_message` | string | `""` | Change Log Message — Message recorded with the change in NetBox's change log (NetBox 4.4 and later), such as the run's URL. Sent with create, update and delete. |
| `missing_ok` | boolean | `false` | Missing is OK — For get and delete: succeed when the object does not exist (output found is false) instead of failing. Off by default. |
| `max_results` | integer | `1000` | Max Results — Most objects list returns, fetched in pages of up to 1000. Defaults to 1000; at most 100000. |
| `expected_status` | string, or empty | `null` | Expected Status — Status codes and ranges that count as success, such as 200-299. Empty uses the action's own: 200 for get, list and update, 201 for create, 204 for delete, 200-299 for post. |
| `extract` | object |  | Extract — Values to pick from the result, NAME=path one per line, such as primary_ip=primary_ip4.address. Paths start at the object (get, create, update, post) or at the list of objects (list, and many objects at once: [0].id). A missing value is null. Later steps read steps.&lt;id&gt;.output.extracted.NAME. |
| `max_response_bytes` | integer | `4194304` | Max Response Size (bytes) — Largest response the step reads, in bytes, summed over pages and retries. Defaults to 4194304 (4 MiB); at most 16777216 (16 MiB). |
| `retries` | integer | `2` | Retries — How often a read (get, list) is tried again while NetBox is busy or unreachable (HTTP 429, 502, 503, 504, a timeout or a dropped connection). Writes are never repeated: NetBox may already have made the change. Defaults to 2; at most 5. |

## `netcli.collect_evidence`

**Collect Evidence** · category: Checks · kinds: `CHECK`

Capture CLI command outputs from devices as evidence.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH algorithms — Enable weak SSH algorithms and small host or login keys for older devices, including the jump host, for every device this step connects to. To allow them for one old device only, set allow_legacy_ssh in that device's SSH access configuration instead. Host-key verification remains enabled. Use only on trusted networks while upgrading the device. |
| `commands` | array of string |  | Commands (one per line) — Device CLI commands whose outputs are captured as evidence, one artifact per command per device. Use &#123;&#123; variable }} syntax for flow inputs. Leave empty to collect nothing (the step still succeeds). |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Devices processed concurrently (1 = sequential) |
| `command_timeout_seconds` | integer | `30` | Command timeout (seconds) — How long one command may run on a device before it fails. Raise it for slow commands such as show tech-support. The step timeout must still cover every command on every device. Defaults to 30 seconds. |

## `netcli.execute`

**Execute CLI** · category: Actions · kinds: `ACTION`

Run CLI commands on target devices.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH algorithms — Enable weak SSH algorithms and small host or login keys for older devices, including the jump host, for every device this step connects to. To allow them for one old device only, set allow_legacy_ssh in that device's SSH access configuration instead. Host-key verification remains enabled. Use only on trusted networks while upgrading the device. |
| `commands` | array of string |  | Commands (one per line) — Use &#123;&#123; variable }} syntax for flow inputs |
| `prompts` | array of object |  | Answers to questions — Questions a command may ask before the device prompt returns, and what to answer, such as the 'Delete filename [x]?' and '[confirm]' of a delete. Each entry names the commands it applies to by a pattern, and answers once per command unless it repeats. Only listed questions are answered; any other fails the command with the line the device is waiting at. Applies to commands run at the exec prompt, not to configuration lines. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Devices processed concurrently (1 = sequential) |
| `allow_disconnect_after_last_command` | boolean | `false` | Allow disconnect after the last command — Count it as success when the device closes the session during the last command, as it does when a reload starts. A session closed during an earlier command still fails. Needs the netmiko or scrapli transport. |
| `command_timeout_seconds` | integer | `30` | Command timeout (seconds) — How long one command, or one configuration line, may run on a device before it fails. The step timeout must still cover every command on every device. Defaults to 30 seconds. |

## `netcli.file_download`

**Download File to Device** · category: Actions · kinds: `ACTION`

Have each target network device download a file-repository file over HTTP(S), through a short-lived link.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH algorithms — Enable weak SSH algorithms and small host or login keys for older devices, including the jump host, for every device this step connects to. To allow them for one old device only, set allow_legacy_ssh in that device's SSH access configuration instead. Host-key verification remains enabled. Use only on trusted networks while upgrading the device. |
| `file` | object / array of object / string, or empty | `null` | File — The file each target downloads. Pick a file from a file repository, or reference a run-form field such as &#123;&#123; inputs.firmware }}. |
| `file_ids` | array of string |  | File by id (legacy) — The file each target downloads, by its id, as older flows store it. Leave empty when File is set. |
| `dest_fs` | string | `"flash:"` | Destination — Where the file goes on the target: a device filesystem with its colon (flash:, bootflash:), or a directory on a server (/var/tmp). Defaults to "flash:". |
| `dest_filename` | string | `""` | Destination Filename — File name on the target. Leave empty to keep the stored file's name. |
| `transfer_timeout_seconds` | integer | `3600` | Transfer timeout (seconds) — How long one target's download may take before it fails. The step timeout must still cover every target. Defaults to one hour. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Targets downloading concurrently (1 = sequential) |

## `netcli.wait_for`

**Wait For CLI Output** · category: Checks · kinds: `WAIT`

Run a CLI command until its output matches a pattern (after a reload or install).

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `command` | string | `""` | Command — One exec-mode command run on every poll, such as 'show install summary'. Its output is checked against Pattern. Use &#123;&#123; variable }} syntax for flow inputs. |
| `pattern` | string | `""` | Pattern (regex) — Regular expression (Python syntax) searched for in the command's output. It may match anywhere; anchor it with ^ and $ for a whole line with Scope 'Any line'. Start it with (?i) to ignore case. |
| `until` | enum: matches, not_matches | `"matches"` | Wait Until — Wait until the output matches the pattern, or until it no longer does (a process gone from a list, an alarm cleared). A command that fails never counts, in either mode. Defaults to Matches. |
| `match_scope` | enum: output, lines | `"output"` | Match Scope — 'Whole output' searches the whole output at once, so a pattern can span lines. 'Any line' searches each line on its own and counts a match in any of them. Defaults to Whole output. |
| `poll_interval_seconds` | integer | `10` | Poll Interval (sec) — Seconds from the start of one poll to the start of the next. A device that cannot be reached is tried again at the same pace. Defaults to 10. |
| `max_wait_seconds` | integer | `600` | Max Wait (sec) — Time limit for the whole step, in seconds. A device whose output does not meet the condition in time fails. Time a device cannot be reached counts against it. Defaults to 600. The step's timeout is raised to cover it. |
| `stable_polls` | integer | `1` | Stable For (polls) — How many polls in a row must meet the condition, so a value that flaps is not taken as settled. A poll that does not meet it, fails, or cannot reach the device starts the count again. Defaults to 1. |
| `connect_timeout_seconds` | integer | `10` | Connect Timeout (sec) — Time limit for each login to a device, in seconds. A login that runs out is tried again at the next poll. Defaults to 10. |
| `command_timeout_seconds` | integer | `30` | Command Timeout (sec) — How long the command may run on each poll. A command that runs out counts as a lost session: the step logs in again at the next poll. Defaults to 30. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices waited on at the same time (1 = one after another). Max Wait covers the whole step, so a device that waits for others to finish has less time left. Defaults to 10. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH algorithms — Enable weak SSH algorithms and small host or login keys for older devices, including the jump host, for every device this step connects to. To allow them for one old device only, set allow_legacy_ssh in that device's SSH access configuration instead. Host-key verification remains enabled. Use only on trusted networks while upgrading the device. |

## `netconf.cancel_commit`

**NETCONF Cancel Commit** · category: Actions · kinds: `ACTION`, `EXECUTE`

Roll back the commit an earlier NETCONF change step left pending.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `830` | Port — The device's NETCONF over SSH port. Defaults to 830. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting and the hello exchange may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request (a large get-config, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `change_step` | string | `""` | Change Step — The change step (such as netconf.edit_config) that left the commit pending (Commit: confirm in a later step). Its output names each device's persist id. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 10. |

## `netconf.commit`

**NETCONF Confirm Commit** · category: Actions · kinds: `ACTION`, `EXECUTE`

Confirm the commit an earlier NETCONF change step left pending.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `830` | Port — The device's NETCONF over SSH port. Defaults to 830. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting and the hello exchange may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request (a large get-config, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `change_step` | string | `""` | Change Step — The change step (such as netconf.edit_config) that left the commit pending (Commit: confirm in a later step). Its output names each device's persist id. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 10. |
| `save_config` | boolean | `false` | Save to startup — After confirming, save running to startup: copy-config when the device has a startup datastore, else Cisco's save-config RPC. A change step with Save to startup on is saved here even when this is off. |

## `netconf.edit_config`

**NETCONF Edit Config** · category: Actions · kinds: `ACTION`, `EXECUTE`

Change device configuration over NETCONF: candidate, diff, validate, dry run and confirmed commit.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `830` | Port — The device's NETCONF over SSH port. Defaults to 830. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting and the hello exchange may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request (a large get-config, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `dry_run` | boolean | `false` | Dry run — Apply the change to the candidate, show the diff and validate it, then discard it: nothing is committed. Needs the candidate datastore. |
| `commit_mode` | enum: check, later, direct | `"check"` | Commit — Confirm in this step: a confirmed commit, confirmed once a second NETCONF session shows the device is still manageable, else rolled back. Confirm in a later step: a confirmed commit left pending for a netconf.commit step (or netconf.cancel_commit), which the device rolls back after Confirm Timeout. Commit directly: a plain commit. Defaults to confirm in this step. |
| `confirm_timeout_seconds` | integer | `600` | Confirm Timeout (sec) — How long the device waits for the confirmation before it restores the previous configuration (30-86400). Defaults to 600. |
| `validate_candidate` | boolean | `true` | Validate — Validate the candidate before committing, when the device offers :validate. Defaults to on. |
| `save_config` | boolean | `false` | Save to startup — After the commit is final, save running to startup: copy-config when the device has a startup datastore, else Cisco's save-config RPC. A pending commit is saved by the netconf.commit step that confirms it, whatever that step's own setting. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 1. |
| `config` | string | `""` | Configuration — The configuration to apply: the XML that goes inside &lt;config&gt;, with each top node's namespace. Templates such as &#123;&#123; inputs.vlan }} are filled in; escape each value placed in XML with the e filter (&#123;&#123; inputs.description \| e }}), so a value holding &lt; or &amp; cannot add or end elements. |
| `default_operation` | enum: merge, replace, none | `"merge"` | Default Operation — Merge adds and changes nodes. Replace makes every node in Configuration match it exactly, removing what it leaves out under them: with the whole tree of a model it replaces that model's configuration. None applies only the nodes with an explicit operation attribute. Defaults to merge. |
| `target` | enum: auto, candidate, running | `"auto"` | Datastore — Where the change goes. Auto uses the candidate when the device has one, else running. Running applies at once: no dry run, diff before validation, or confirmed commit. Defaults to auto. |
| `diff_filter` | string | `""` | Diff Filter — A subtree filter limiting the configuration read before and after the change for the diff, for devices with a large configuration. Empty reads it all. |

## `netconf.get`

**NETCONF Get** · category: Checks · kinds: `CHECK`, `EXECUTE`

Read configuration or state data from devices over NETCONF.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `830` | Port — The device's NETCONF over SSH port. Defaults to 830. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting and the hello exchange may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request (a large get-config, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `source` | enum: running, candidate, startup, state | `"running"` | Read — Running, candidate or startup reads that datastore's configuration (get-config). Configuration and state reads both, operational data included (get). Defaults to running. |
| `filter_type` | enum: subtree, xpath | `"subtree"` | Filter Type — How Filter selects the data: a subtree of XML, or an XPath expression. |
| `filter` | string | `""` | Filter — What to read. A subtree filter is XML naming the nodes, with their namespace; an XPath filter is one expression. Empty reads everything, which can be large. |
| `namespaces` | object |  | Namespaces — Prefixes an XPath filter uses, one prefix=namespace per line, such as if=urn:ietf:params:xml:ns:yang:ietf-interfaces. They are declared on the filter. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 10. |

## `netconf.rpc`

**NETCONF RPC** · category: Actions · kinds: `ACTION`, `EXECUTE`

Send any NETCONF operation (a vendor RPC, an action) and keep the reply.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `830` | Port — The device's NETCONF over SSH port. Defaults to 830. |
| `connect_timeout_seconds` | integer | `15` | Connect Timeout (sec) — How long connecting and the hello exchange may take. Defaults to 15. |
| `rpc_timeout_seconds` | integer | `120` | Request Timeout (sec) — How long the device may take to answer one request (a large get-config, a commit). Defaults to 120. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH — Accept weak SSH algorithms and small keys for this step, for old devices. Off: the platform's SSH policy applies. |
| `rpc` | string | `""` | Operation — The XML that goes inside &lt;rpc&gt;: one operation element with its namespace, such as &lt;save-config xmlns="http://cisco.com/yang/cisco-ia"/&gt;. Templates are filled in; escape each value placed in XML with the e filter (&#123;&#123; inputs.name \| e }}). |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Devices worked on at the same time (1 = one after another). Defaults to 1. |

## `probe.connectivity`

**Connectivity Check** · category: Checks · kinds: `CHECK`

One-shot connectivity probes (TCP/ICMP/HTTP/DNS) against targets.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `check_type` | enum: dns_resolve, http_health, icmp_ping, tcp_connect | `"tcp_connect"` | Check Type — Which probe to run against each target; the list comes from the checks registered on the worker. Defaults to a TCP connection attempt (tcp_connect) on the configured port. |
| `port` | integer, or empty | `null` | Port — Port the port-based checks connect to. When empty, HTTP Health uses 80 and the other checks 22. Ignored by ICMP Ping and DNS Resolve. |
| `attempt_timeout_seconds` | integer | `10` | Timeout (sec) — Time limit for each probe attempt, in seconds. An attempt that does not complete in time counts as failed. Defaults to 10. |
| `attempts` | integer | `1` | Attempts — Number of attempts (1-10) |
| `url_path` | string | `""` | URL Path — URL path requested by the HTTP Health check; when omitted the check requests /health. Ignored by every other check type. |
| `hostname` | string | `""` | Hostname to Resolve — DNS name the DNS Resolve check looks up with the worker's system resolver, once per target; the target is not asked. When empty, each target's own name is looked up, so an IP address target needs this field. An IP address here fails the check, as the resolver returns it without a lookup. Ignored by every other check type. |
| `socks_proxy` | string | `""` | SOCKS5 Proxy — Route TCP-based checks through an authenticated SOCKS5 proxy (socks5[h]://user:pass@host:port), e.g. the lab bastion. icmp_ping rejects it — use tcp_connect for tunneled targets. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Targets checked at the same time (1 = one after another). Defaults to 10. |

## `probe.dns`

**DNS Check** · category: Checks · kinds: `CHECK`

Resolve a DNS name (or each target's hostname) and assert the answers.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `query_name` | string | `""` | Name to Resolve — Leave empty to resolve each target device's hostname |
| `record_type` | enum: A, AAAA, CNAME, MX, NS, TXT | `"A"` | Record Type — Which kind of DNS record to query for. Defaults to A records. |
| `resolver` | string | `""` | Resolver (optional) — Nameserver IP address, asked on port 53 under the flow's network policy; empty uses the system resolver |
| `expected_values` | array of string |  | Expected Values (optional) — One per line; every listed value must appear in the answers |
| `attempt_timeout_seconds` | integer | `5` | Timeout (sec) — Overall time budget for each resolution attempt, in seconds. A lookup that has not answered in time counts as a failed attempt. Defaults to 5. |
| `attempts` | integer | `1` | Attempts — Number of attempts (1-10) |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Targets looked up at the same time (1 = one after another). Defaults to 10. |

## `probe.http`

**HTTP Check** · category: Checks · kinds: `CHECK`

Request an HTTP(S) endpoint on each target and assert status/body.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `scheme` | enum: http, https | `"http"` | Scheme — Whether the request uses plain HTTP or TLS-protected HTTPS. Also selects the default port (80 or 443) when Port is left empty. |
| `port` | integer, or empty | `null` | Port — Defaults to 80/443 by scheme |
| `path` | string | `"/"` | Path — Request path on the target, such as /health. A missing leading slash is added automatically, and an empty value requests the root path /. |
| `method` | enum: GET, HEAD, POST | `"GET"` | Method — HTTP request method to send. Defaults to GET; note that a HEAD response has no body for the Body Contains assertion to match. |
| `expected_status` | string | `"200-399"` | Expected Status — Comma-separated status codes and ranges, e.g. 200-299,301 |
| `body_contains` | string | `""` | Body Contains (optional) — Fail unless the response body contains this text |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate the server's TLS certificate on HTTPS checks against the public certificate authorities plus the organization's trusted CAs (Settings, Trusted CAs); turn off for devices with self-signed certificates. Enabled by default and ignored by plain HTTP checks. |
| `follow_redirects` | boolean | `true` | Follow redirects — Follow HTTP redirects and assert the final response. When disabled, the redirect response itself is what Expected Status and Body Contains see. Enabled by default. |
| `attempt_timeout_seconds` | integer | `10` | Timeout (sec) — Time limit for each request attempt, in seconds, covering connection setup and the response. Defaults to 10. |
| `attempts` | integer | `1` | Attempts — Number of attempts (1-10) |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Targets requested at the same time (1 = one after another). Defaults to 10. |

## `probe.snmp`

**SNMP Check** · category: Checks · kinds: `CHECK`

Read values from each target's SNMP agent (read only) and output them.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `operation` | enum: get, walk | `"get"` | Operation — Get reads exactly the listed OIDs. Walk reads every value under each listed OID (a table or a subtree), up to Max Rows per OID. Defaults to Get. |
| `oids` | array of string |  | OIDs — Numeric OIDs, one per line (at most 64). Defaults to sysDescr.0, sysObjectID.0, sysUpTime.0 and sysName.0. |
| `version` | enum: v2c, v3 | `"v2c"` | SNMP Version — SNMPv2c with a community, or SNMPv3 with a user. Defaults to v2c. |
| `community` | string | `""` | Community — The SNMPv2c community: a secret reference such as vault://orgs/acme/secrets/snmp/community, or a &#123;&#123; secret('...') }} template. A value written in clear is refused. |
| `username` | string | `""` | User — The SNMPv3 user name. |
| `context_name` | string | `""` | Context — The SNMPv3 context name. Empty uses the agent's default context. |
| `auth_protocol` | enum: none, sha, sha224, sha256, sha384, sha512 | `"sha256"` | Authentication — The SNMPv3 authentication protocol; None sends requests unauthenticated (noAuthNoPriv). Defaults to SHA-256. |
| `auth_secret` | string | `""` | Authentication Key — The SNMPv3 authentication passphrase: a secret reference such as vault://orgs/acme/secrets/snmp/auth, or a &#123;&#123; secret('...') }} template. A value written in clear is refused. |
| `priv_protocol` | enum: none, aes128, aes192, aes256, aes192_blumenthal, aes256_blumenthal | `"aes128"` | Privacy — The SNMPv3 encryption protocol; None sends values unencrypted (authNoPriv). AES-192 and AES-256 use the key extension Cisco and most vendors use; the Blumenthal variants are the one Net-SNMP uses. Defaults to AES-128. |
| `priv_secret` | string | `""` | Privacy Key — The SNMPv3 encryption passphrase: a secret reference such as vault://orgs/acme/secrets/snmp/priv, or a &#123;&#123; secret('...') }} template. A value written in clear is refused. |
| `port` | integer | `161` | Port — The agent's UDP port. Defaults to 161. |
| `max_rows` | integer | `100` | Max Rows — Most values a walk reads under one OID (1-1000). The walk stops there and says it was cut short. Defaults to 100. |
| `attempt_timeout_seconds` | integer | `5` | Timeout (sec) — How long one request waits for the agent's answer, in seconds (1-60). Defaults to 5. |
| `attempts` | integer | `2` | Attempts — How many times a request is sent before the target fails (1-10). SNMP runs over UDP, so one lost packet is common. Defaults to 2. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Targets queried at the same time (1 = one after another). Defaults to 10. |

## `probe.tls`

**TLS Certificate Check** · category: Checks · kinds: `CHECK`

Read the TLS certificate endpoints serve and check expiry, chain, host name, and fingerprint.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `port` | integer | `443` | Port — TCP port the step's targets are checked on. Endpoints listed below carry their own port. Defaults to 443. |
| `sni` | string | `""` | Server Name (SNI) — Host name sent to the step's targets during the handshake and checked against their certificates. Leave empty to use each target's address. With a pasted certificate, the name it is checked against. |
| `endpoints` | array of string / string |  | Endpoints — Further endpoints to check besides the step's targets, one per line as host:port or host:port:sni. Write IPv6 addresses in brackets, such as [2001:db8::1]:443. A template that renders a comma- or newline-separated list works too. At most 500 endpoints per step. |
| `pem` | string | `""` | Certificate PEM — Check this certificate instead of connecting anywhere: paste PEM text with the server certificate first, then any chain certificates. Cannot be combined with targets or endpoints. |
| `attempt_timeout_seconds` | integer | `10` | Timeout (sec) — Time limit for each connection and handshake, and for each OCSP request and download including its whole response, in seconds. Defaults to 10. |
| `require_reachable` | boolean | `true` | Require reachable — Fail the step when an endpoint cannot be reached or completes no TLS handshake. Turn off to report unreachable endpoints without failing. |
| `min_days_left` | integer, or empty | `null` | Minimum days left — Fail the step when a certificate expires in fewer whole days than this. 0 fails only expired certificates; leave empty to never fail on expiry. |
| `require_valid_chain` | boolean | `false` | Require valid chain — Fail the step when a certificate does not chain to a trusted CA: the worker's system trust store plus the organization's trusted CAs (Settings, Trusted CAs), or only the CA bundle when one is set. |
| `require_hostname_match` | boolean | `false` | Require host name match — Fail the step when a certificate is not valid for the name it was reached by (the SNI name, or else the endpoint's host or address). |
| `expected_fingerprint` | string | `""` | Expected fingerprint — SHA-256 fingerprint every certificate must have; colons and case are ignored. A certificate with any other fingerprint fails the step. |
| `expected_fingerprints` | object |  | Expected fingerprints per endpoint — host:port=fingerprint or host:port:sni=fingerprint, one per line. Overrides Expected fingerprint for the endpoints it names: an entry with a server name applies only to that name, one without to every server name on that host and port. |
| `ca_bundle` | string | `""` | CA bundle — PEM certificates to trust instead of the worker's system store and the organization's trusted CAs when validating chains, which pins them, or a secret reference holding them (a bare reference or a secret() template). Empty trusts the system store plus the organization's trusted CAs. |
| `check_ocsp` | boolean | `false` | Check OCSP — Ask each certificate's OCSP responder whether it has been revoked. Needs the worker to reach the responder named in the certificate. |
| `require_ocsp_good` | boolean | `false` | Require OCSP good — With Check OCSP on, fail the step unless the responder reports every certificate good (revoked, unknown, or no answer fails). |
| `check_crl` | boolean | `false` | Check CRL — Download each certificate's certificate revocation list (CRL) from the address the certificate names and look the certificate up in it. Needs the worker to reach that address. |
| `require_crl_good` | boolean | `false` | Require CRL good — With Check CRL on, fail the step unless a current CRL signed by the issuer leaves every certificate off (revoked, a stale or unverifiable list, or no list fails). |
| `warn_days` | array of integer |  | Warning windows (days) — Day counts, one per line, for the expiry counters in the output summary (warn_30 counts certificates with fewer than 30 days left). They never fail the step. |
| `include_pem` | boolean | `false` | Include certificate PEM — Add each served certificate as PEM text to the step output, for later steps that store or compare it. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Endpoints checked at the same time (1 = one after another). Defaults to 10. |

## `probe.wait_reachable`

**Wait Reachable (Stable)** · category: Checks · kinds: `WAIT`

Wait until targets stay reachable for a stability window.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `check_type` | enum: dns_resolve, http_health, icmp_ping, tcp_connect | `"tcp_connect"` | Check Type — Which probe each poll runs against each target; the list comes from the checks registered on the worker. Defaults to a TCP connection attempt (tcp_connect). |
| `port` | integer, or empty | `null` | Port — Port the port-based checks connect to. When empty, a device is polled on its management port (22 when the inventory sets none), an IP target on 22, and HTTP Health uses 80. Ignored by ICMP Ping and DNS Resolve. |
| `max_wait_seconds` | integer | `300` | Max Wait (sec) — Overall deadline for the wait, in seconds. The step fails once this much time passes without every target completing its stability window. Defaults to 300. The step's timeout is raised to cover it. |
| `stable_seconds` | integer | `30` | Stable (sec) — How long every target must remain continuously reachable before the step succeeds, in seconds; must be shorter than Max Wait (sec). A target that goes unreachable restarts its window from zero. Defaults to 30. |
| `poll_interval_seconds` | integer | `5` | Poll Interval (sec) — Seconds to wait between reachability polls. Defaults to 5. |
| `connect_timeout_seconds` | integer | `5` | Connect Timeout (sec) — Time limit for each poll of a target, in seconds. A target that does not answer in time counts as unreachable for that poll. Defaults to 5. |
| `url_path` | string | `""` | URL Path — URL path requested by the HTTP Health check; when omitted the check requests /health. Ignored by every other check type. |
| `socks_proxy` | string | `""` | SOCKS5 Proxy — Route TCP-based checks through an authenticated SOCKS5 proxy (socks5[h]://user:pass@host:port), e.g. the lab bastion. icmp_ping rejects it — use tcp_connect for tunneled targets. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Targets polled at the same time (1 = one after another). Defaults to 10. |

## `probe.wait_unreachable`

**Wait Unreachable** · category: Checks · kinds: `WAIT`

Wait until targets stop answering, such as after a reload starts.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `check_type` | enum: dns_resolve, http_health, icmp_ping, tcp_connect | `"tcp_connect"` | Check Type — Which probe each poll runs against each target; the list comes from the checks registered on the worker. Defaults to a TCP connection attempt (tcp_connect). |
| `port` | integer, or empty | `null` | Port — Port the port-based checks connect to. When empty, a device is polled on its management port (22 when the inventory sets none), an IP target on 22, and HTTP Health uses 80. Ignored by ICMP Ping and DNS Resolve. |
| `max_wait_seconds` | integer | `300` | Max Wait (sec) — Overall deadline for the wait, in seconds. The step fails once this much time passes without every target having been down for Down For (sec). Defaults to 300. The step's timeout is raised to cover it. |
| `stable_seconds` | integer | `10` | Down For (sec) — How long a target must fail every poll before it counts as down, in seconds, so one lost packet is not taken for a reload; must be shorter than Max Wait (sec). 0 counts the first failed poll. A target that answers again restarts its count. Defaults to 10. |
| `poll_interval_seconds` | integer | `5` | Poll Interval (sec) — Seconds to wait between reachability polls. Defaults to 5. |
| `connect_timeout_seconds` | integer | `5` | Connect Timeout (sec) — Time limit for each poll of a target, in seconds. A target that does not answer in time counts as unreachable for that poll. Defaults to 5. |
| `url_path` | string | `""` | URL Path — URL path requested by the HTTP Health check; when omitted the check requests /health. Ignored by every other check type. |
| `socks_proxy` | string | `""` | SOCKS5 Proxy — Route TCP-based checks through an authenticated SOCKS5 proxy (socks5[h]://user:pass@host:port), e.g. the lab bastion. icmp_ping rejects it — use tcp_connect for tunneled targets. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Targets polled at the same time (1 = one after another). Defaults to 10. |

## `secret.write`

**Write Secret** · category: Actions · kinds: `ACTION`

Store files from the run's shared workspace or values in the organization's secret store, swap two secrets, or delete one.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `operation` | enum: write, swap, delete | `"write"` | Operation — write stores keys at Secret path; swap exchanges the keys of Secret path and Swap with; delete removes the secret at Secret path. |
| `path` | string |  | Secret path — Path of the secret under the organization's own secret root, e.g. certs/web: segments of letters, digits, '_', '.', '-' joined by '/', no leading '/', no segment starting with '.'. The platform decides the backend and refuses paths outside the prefixes the organization allows steps to write. (required) |
| `files` | object |  | Keys from files — KEY=file, one per line: the content of a file an earlier step wrote to the run's shared workspace becomes the key's value. Write the file as the step container saw it (/shared/out/cert.pem) or relative to the workspace (out/cert.pem). Needs shared (or explicit) execution affinity. |
| `encoding` | enum: base64, text | `"base64"` | File encoding — How a file's bytes are stored: base64 (the default) keeps any file intact, multi-line text included, in stores that change line endings; text stores the file as it is and requires UTF-8. |
| `values` | object |  | Keys from values — KEY=value, one per line: a bare secret reference (vault://orgs/acme/secrets/db/password), a &#123;&#123; secret('...') }} template, or a literal stored as written. A literal stays readable in the flow definition: use references for anything sensitive. |
| `merge` | boolean | `false` | Keep other keys — Off (the default): the secret holds exactly the keys written now. On: keys the secret already holds and this step does not write are kept. |
| `keep_previous_at` | string | `""` | Keep previous values at — Optional secret path that receives the secret's current keys before they are overwritten (replacing what that path held), e.g. certs/web-previous. Nothing is copied when Secret path holds no secret yet. Must differ from Secret path. |
| `delete_source_files` | boolean | `true` | Delete source files — After a successful write, overwrite each source file with zeros and delete it from the shared workspace. Best effort, not a secure wipe. |
| `swap_with` | string | `""` | Swap with — Path of the other secret, under the organization's secret root. Both secrets must exist; each ends up holding the other's keys. |
| `missing_ok` | boolean | `true` | Succeed when absent — On (the default): deleting a secret that does not exist succeeds. Off: the step fails when there is nothing to delete. |

## `servicenow.change.comment`

**Comment on ServiceNow Change** · category: ServiceNow · kinds: `ACTION`

Add a work note or an additional comment to a ServiceNow change request, such as a run's result or a link to it.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change request's sys_id, or its number such as CHG0030001. Prefer the sys_id, such as &#123;&#123; steps.change.output.sys_id }}: a number can be shared by more than one change, and then the step fails. (required) |
| `url` | string |  | Instance URL — Address of the ServiceNow instance, such as https://acme.service-now.com, without /api. Record links in the output are built from it. May use templates such as &#123;&#123; vars.SERVICENOW.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, sends a ServiceNow user's name and password. Bearer sends Password as Authorization: Bearer, for an OAuth access token. |
| `username` | string | `""` | Username — For Basic: the ServiceNow user's name (user_name). May use templates. |
| `password` | string |  | Password or Token — The user's password (Basic) or an OAuth access token (Bearer): a secret reference such as vault://orgs/acme/secrets/servicenow/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user only the roles the flow needs, such as itil. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow password over HTTP — Send the password or token to a plain http:// instance URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal instance that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate the instance's certificate on HTTPS. Turn off only for a test instance with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for the instance instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to ServiceNow, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `comment` | string | `""` | Comment — The text to add, as plain text. May use templates such as Run &#123;&#123; run_id }} finished. |
| `journal_field` | enum: work_notes, comments | `"work_notes"` | Add As — Where the text goes: a work note (work_notes, the default), which only fulfillers see, or an additional comment (comments), which the caller sees too. |

## `servicenow.change.create`

**Create ServiceNow Change** · category: ServiceNow · kinds: `ACTION`

Open a ServiceNow change request with a short description, type, assignment group, configuration item, planned dates and other fields, and return its number and link for later steps.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `url` | string |  | Instance URL — Address of the ServiceNow instance, such as https://acme.service-now.com, without /api. Record links in the output are built from it. May use templates such as &#123;&#123; vars.SERVICENOW.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, sends a ServiceNow user's name and password. Bearer sends Password as Authorization: Bearer, for an OAuth access token. |
| `username` | string | `""` | Username — For Basic: the ServiceNow user's name (user_name). May use templates. |
| `password` | string |  | Password or Token — The user's password (Basic) or an OAuth access token (Bearer): a secret reference such as vault://orgs/acme/secrets/servicenow/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user only the roles the flow needs, such as itil. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow password over HTTP — Send the password or token to a plain http:// instance URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal instance that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate the instance's certificate on HTTPS. Turn off only for a test instance with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for the instance instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to ServiceNow, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `short_description` | string |  | Short Description — The change request's one-line title, at most 160 characters. May use templates such as Upgrade &#123;&#123; inputs.site }}. (required) |
| `description` | string | `""` | Description — The change request's description, as plain text. May use templates. |
| `type` | enum: normal, standard, emergency | `"normal"` | Type — The change's type: normal (the default), standard or emergency. |
| `assignment_group` | string | `""` | Assignment Group — The group the change is assigned to: its name, such as Network, or its sys_id. Empty leaves it unset. A name ServiceNow cannot match is kept as written, without a group, so prefer the sys_id. |
| `cmdb_ci` | string | `""` | Configuration Item — The configuration item the change is about: its name or sys_id. Empty leaves it unset. May use templates such as &#123;&#123; device.name }}. |
| `start_date` | string | `""` | Planned Start — When the change is planned to start: 2026-12-20 01:00:00 (UTC) or ISO 8601 with an offset, such as 2026-12-20T02:00:00+01:00. Empty leaves it unset. |
| `end_date` | string | `""` | Planned End — When the change is planned to end, in the form of Planned Start. Empty leaves it unset. |
| `fields` | object |  | Other Fields — More change request fields as JSON, by field name, such as {"risk": "3", "justification": "Firmware fix"}. Values are text, numbers or true/false. The fields above have their own settings. |

## `servicenow.change.get`

**Get ServiceNow Change** · category: ServiceNow · kinds: `CHECK`

Read a ServiceNow change request's state, approval and chosen fields, and optionally require a state or an approval, such as an approved change.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change request's sys_id, or its number such as CHG0030001. Prefer the sys_id, such as &#123;&#123; steps.change.output.sys_id }}: a number can be shared by more than one change, and then the step fails. (required) |
| `url` | string |  | Instance URL — Address of the ServiceNow instance, such as https://acme.service-now.com, without /api. Record links in the output are built from it. May use templates such as &#123;&#123; vars.SERVICENOW.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, sends a ServiceNow user's name and password. Bearer sends Password as Authorization: Bearer, for an OAuth access token. |
| `username` | string | `""` | Username — For Basic: the ServiceNow user's name (user_name). May use templates. |
| `password` | string |  | Password or Token — The user's password (Basic) or an OAuth access token (Bearer): a secret reference such as vault://orgs/acme/secrets/servicenow/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user only the roles the flow needs, such as itil. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow password over HTTP — Send the password or token to a plain http:// instance URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal instance that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate the instance's certificate on HTTPS. Turn off only for a test instance with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for the instance instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to ServiceNow, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `fields` | array of string |  | Fields — More fields to read, by field name, such as risk, start_date or cmdb_ci; later steps read steps.&lt;id&gt;.output.fields.&lt;field&gt;.value and .display_value. Number, state, approval, short description, type and assignment group are always read. |
| `require_state` | array of string |  | Required State — States the change must be in, by value or name, case ignored, such as -2 (Scheduled) or -1 (Implement); the step fails when it is in any other. Names follow the account's language; values do not. Empty requires none. |
| `require_approval` | array of string |  | Required Approval — Approval values the change must have, case ignored, such as approved; the step fails on any other. Empty requires none. |

## `servicenow.change.update`

**Update ServiceNow Change** · category: ServiceNow · kinds: `ACTION`

Move a ServiceNow change request to a state, such as Implement or Closed, and set other fields, such as close notes.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change request's sys_id, or its number such as CHG0030001. Prefer the sys_id, such as &#123;&#123; steps.change.output.sys_id }}: a number can be shared by more than one change, and then the step fails. (required) |
| `url` | string |  | Instance URL — Address of the ServiceNow instance, such as https://acme.service-now.com, without /api. Record links in the output are built from it. May use templates such as &#123;&#123; vars.SERVICENOW.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, sends a ServiceNow user's name and password. Bearer sends Password as Authorization: Bearer, for an OAuth access token. |
| `username` | string | `""` | Username — For Basic: the ServiceNow user's name (user_name). May use templates. |
| `password` | string |  | Password or Token — The user's password (Basic) or an OAuth access token (Bearer): a secret reference such as vault://orgs/acme/secrets/servicenow/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user only the roles the flow needs, such as itil. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow password over HTTP — Send the password or token to a plain http:// instance URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal instance that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate the instance's certificate on HTTPS. Turn off only for a test instance with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for the instance instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to ServiceNow, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `state` | string | `""` | State — The state to move the change to: its name as ServiceNow shows it, such as Implement or Closed (ServiceNow matches the case), or its value, such as -1. A change already in it is left alone, so a re-run passes. Empty sets only Other Fields. |
| `fields` | object |  | Other Fields — Fields to set as JSON, by field name, such as {"close_code": "successful", "close_notes": "Done"}. Values are text, numbers or true/false. Written before the state. |

## `servicenow.change.wait`

**Wait For ServiceNow Change** · category: ServiceNow · kinds: `WAIT`

Wait until a ServiceNow change request reaches a state or an approval, such as approved or Scheduled, and fail early on another, such as rejected or Canceled.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `change` | string |  | Change — The change request's sys_id, or its number such as CHG0030001. Prefer the sys_id, such as &#123;&#123; steps.change.output.sys_id }}: a number can be shared by more than one change, and then the step fails. (required) |
| `url` | string |  | Instance URL — Address of the ServiceNow instance, such as https://acme.service-now.com, without /api. Record links in the output are built from it. May use templates such as &#123;&#123; vars.SERVICENOW.url }}. (required) |
| `auth_type` | enum: basic, bearer | `"basic"` | Authentication — How the step signs in. Basic, the default, sends a ServiceNow user's name and password. Bearer sends Password as Authorization: Bearer, for an OAuth access token. |
| `username` | string | `""` | Username — For Basic: the ServiceNow user's name (user_name). May use templates. |
| `password` | string |  | Password or Token — The user's password (Basic) or an OAuth access token (Bearer): a secret reference such as vault://orgs/acme/secrets/servicenow/password, a &#123;&#123; secret('...') }} template, or literal text. A value resolved from a reference is redacted from the run's logs; literal text is not, so prefer a reference. Give the user only the roles the flow needs, such as itil. (required) |
| `allow_insecure_auth` | boolean | `false` | Allow password over HTTP — Send the password or token to a plain http:// instance URL. Off by default, because over HTTP it travels unencrypted; turn on only for an internal instance that offers no HTTPS. |
| `verify_tls` | boolean | `true` | Verify TLS certificate — Validate the instance's certificate on HTTPS. Turn off only for a test instance with a self-signed certificate, and prefer CA Bundle. On by default. |
| `ca_bundle` | string | `""` | CA Bundle — PEM certificates to trust for the instance instead of the public certificate authorities and the organization's trusted CAs: the PEM text, a secret reference, or a &#123;&#123; secret('...') }} template. Empty trusts the public authorities plus the organization's trusted CAs (Settings, Trusted CAs). Ignored when Verify TLS certificate is off. |
| `request_timeout_seconds` | integer | `30` | Request Timeout (sec) — Time limit for each request to ServiceNow, in seconds: connecting, sending and reading the whole response. Each retry gets its own. Defaults to 30; 1 to 120. |
| `until_states` | array of string |  | Until States — States that end the wait with success, by value or name, case ignored, such as -2 (Scheduled) or -1 (Implement). Names follow the account's language; values do not. |
| `until_approvals` | array of string |  | Until Approvals — Approval values that end the wait with success, case ignored, such as approved. Give these, Until States, or both. |
| `fail_states` | array of string |  | Fail States — States that end the wait with failure at once, such as 4 (Canceled). Empty waits until success or Max Wait. |
| `fail_approvals` | array of string |  | Fail Approvals — Approval values that end the wait with failure at once, such as rejected. |
| `poll_interval_seconds` | integer | `60` | Poll Interval (sec) — Seconds from the start of one read of the change to the start of the next. Defaults to 60; at least 15, to spare the instance. |
| `max_wait_seconds` | integer | `3600` | Max Wait (sec) — Time limit for the whole step, in seconds; the step fails when the change has not reached Until States or Until Approvals by then. Defaults to 3600; at most 86400 (24 hours). The step's timeout is raised to cover it. |

## `shell.execute`

**Execute Shell** · category: Actions · kinds: `ACTION`, `EXECUTE`

Run shell commands on Linux, Unix and Windows hosts (exit codes, stdout/stderr).

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH algorithms — Enable weak SSH algorithms and small host or login keys for older devices, including the jump host, for every device this step connects to. To allow them for one old device only, set allow_legacy_ssh in that device's SSH access configuration instead. Host-key verification remains enabled. Use only on trusted networks while upgrading the device. |
| `commands` | array of string |  | Commands (one per line) — Each line runs as its own exec-channel command with its own exit code. A &#123;&#123; }} value must end with \| quote and stand outside quotes, e.g. systemctl restart &#123;&#123; inputs.service \| quote }}, or come in through Environment Variables. With pwsh or powershell, values only come in through Environment Variables, read as $env:NAME. On a Windows host, default takes no values at all: use powershell to pass them. |
| `shell` | enum: default, sh, bash, pwsh, powershell | `"default"` | Interpreter — How commands are wrapped on the remote host. On Windows (WinRM) use default for cmd.exe lines or powershell; sh and bash are refused there |
| `env` | object |  | Environment Variables — KEY=VALUE per line, quoted and set for every command, which reads them as "$KEY" ($env:KEY with pwsh or powershell). The safe way to pass run inputs or step results. Names are letters, digits and _ (not starting with a digit). Values appear on the remote command line, so use secrets elsewhere. |
| `fail_fast` | boolean | `true` | Stop on first failure — Skip remaining commands on a device after a non-zero exit code |
| `command_timeout_seconds` | integer | `60` | Per-command timeout (sec) — Maximum time in seconds each command may run. The limit applies to every command individually, not to the step as a whole; a command that exceeds it fails the device and its remaining commands are skipped. A command also stops when the step's own timeout is about to run out. Defaults to 60 seconds. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Hosts processed concurrently (1 = sequential) |

## `shell.file_download`

**Download File to Host** · category: Actions · kinds: `ACTION`

Have each Linux/Unix or Windows host download a file-repository file through a short-lived link, and verify its checksum.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH algorithms — Enable weak SSH algorithms and small host or login keys for older devices, including the jump host, for every device this step connects to. To allow them for one old device only, set allow_legacy_ssh in that device's SSH access configuration instead. Host-key verification remains enabled. Use only on trusted networks while upgrading the device. |
| `file` | object / array of object / string, or empty | `null` | File — The file each host downloads. Pick a file from a file repository, or reference a run-form field such as &#123;&#123; inputs.package }}. |
| `file_ids` | array of string |  | File by id (legacy) — The file each host downloads, by its id, as older flows store it. Leave empty when File is set. |
| `dest_dir` | string | `"/var/tmp"` | Destination Directory — Directory on the host the file goes into, as an absolute path. It must exist and the login account must be able to write to it. Defaults to "/var/tmp"; on a Windows host use a Windows path such as C:\Windows\Temp. |
| `dest_filename` | string | `""` | Destination Filename — File name on the host. Leave empty to keep the stored file's name. |
| `verify_checksum` | boolean | `true` | Verify checksum — Compare the downloaded file's SHA-256 with the stored file's before it takes its place (needs sha256sum on the host, or PowerShell 4 or later on Windows). On by default. |
| `transfer_timeout_seconds` | integer | `3600` | Transfer timeout (seconds) — How long one host's download may take before it fails. The step timeout must still cover every host. Defaults to one hour. |
| `max_parallel_devices` | integer | `1` | Max Parallel Devices — Hosts downloading concurrently (1 = sequential) |

## `shell.wait_for`

**Wait For Shell Output** · category: Checks · kinds: `WAIT`

Run a shell command until its output matches a pattern (after a reboot).

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `command` | string | `""` | Command — One command run on every poll, such as 'systemctl is-active nginx'. Its standard output is checked against Pattern; a non-zero exit code never counts as met. A &#123;&#123; }} value must end with \| quote and stand outside quotes, as in shell.execute. |
| `shell` | enum: default, sh, bash, pwsh, powershell | `"default"` | Interpreter — How the command is wrapped on the remote host, as in shell.execute |
| `pattern` | string | `""` | Pattern (regex) — Regular expression (Python syntax) searched for in the command's output. It may match anywhere; anchor it with ^ and $ for a whole line with Scope 'Any line'. Start it with (?i) to ignore case. |
| `until` | enum: matches, not_matches | `"matches"` | Wait Until — Wait until the output matches the pattern, or until it no longer does (a process gone from a list, an alarm cleared). A command that fails never counts, in either mode. Defaults to Matches. |
| `match_scope` | enum: output, lines | `"output"` | Match Scope — 'Whole output' searches the whole output at once, so a pattern can span lines. 'Any line' searches each line on its own and counts a match in any of them. Defaults to Whole output. |
| `poll_interval_seconds` | integer | `10` | Poll Interval (sec) — Seconds from the start of one poll to the start of the next. A device that cannot be reached is tried again at the same pace. Defaults to 10. |
| `max_wait_seconds` | integer | `600` | Max Wait (sec) — Time limit for the whole step, in seconds. A device whose output does not meet the condition in time fails. Time a device cannot be reached counts against it. Defaults to 600. The step's timeout is raised to cover it. |
| `stable_polls` | integer | `1` | Stable For (polls) — How many polls in a row must meet the condition, so a value that flaps is not taken as settled. A poll that does not meet it, fails, or cannot reach the device starts the count again. Defaults to 1. |
| `connect_timeout_seconds` | integer | `10` | Connect Timeout (sec) — Time limit for each login to a device, in seconds. A login that runs out is tried again at the next poll. Defaults to 10. |
| `command_timeout_seconds` | integer | `30` | Command Timeout (sec) — How long the command may run on each poll. A command that runs out counts as a lost session: the step logs in again at the next poll. Defaults to 30. |
| `max_parallel_devices` | integer | `10` | Max Parallel Devices — Devices waited on at the same time (1 = one after another). Max Wait covers the whole step, so a device that waits for others to finish has less time left. Defaults to 10. |
| `allow_legacy_ssh` | boolean | `false` | Allow legacy SSH algorithms — Enable weak SSH algorithms and small host or login keys for older devices, including the jump host, for every device this step connects to. To allow them for one old device only, set allow_legacy_ssh in that device's SSH access configuration instead. Host-key verification remains enabled. Use only on trusted networks while upgrading the device. |

## `tf.apply`

**OpenTofu/Terraform Apply** · category: Actions · kinds: `ACTION`, `EXECUTE`

Apply exactly the plan a tf.plan step saved earlier in the run.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `timeout_seconds` | integer, or empty | `null` | Timeout (seconds) — Maximum run time of the container, including the image pull. Empty: the step's timeout. A longer time raises the step's timeout to fit. |
| `memory` | string | `""` | Memory Limit — Container memory limit, e.g. 512m or 2g. Defaults to 1g. |
| `cpus` | string | `""` | CPU Limit — Container CPU limit, e.g. 0.5 or 2.0. Defaults to 1.0. |
| `env` | object |  | Environment Variables — KEY=VALUE format, one per line. Keys starting with HEGEMONY_ are reserved and ignored. Prefer Secrets for sensitive values: environment variables are visible in the sandbox's container metadata. |
| `egress_mode` | string | `""` | Egress policy mode — Outbound firewall for this step's container: 'open' allows everything except Deny rules, 'allow-listed' allows only Allow rules (minus Deny), 'deny-all' blocks all network access. Leave empty to inherit the flow's network policy. |
| `egress_allow` | array of string |  | Egress allow rules — One rule per line, used with allow-listed mode: CIDR[:port[-port]][/tcp\|udp] or service:port. |
| `egress_deny` | array of string |  | Egress deny rules — One rule per line, same format as Allow rules. Deny always wins. |
| `sources` | array of object, or empty | `null` | Sources — Folders of registered Git repositories and file repositories, copied read-only into the container. One entry per folder: kind (git or file), repository (its name on the platform), ref (Git only: branch, tag or commit; blank for the repository's branch), path (folder, or one file of a file repository; blank for the whole tree) and mount (absolute path in the container; defaults to /sources/&lt;repository&gt;). A file source with delivery link is not copied: the container gets a links.json at the mount with one short-lived download link per file, for large files such as software images. The run pins each branch to one commit and each file to its checksum when it starts, so every step sees the same files. |
| `mounted_files` | array of string, or empty | `null` | Attachments — Which flow attachments are copied into the container under /attachments. Leave at All to copy every attachment; a selector ending in / includes that folder recursively. |
| `stop_grace_seconds` | integer | `120` | Stop grace period (seconds) — How long the tool gets to stop cleanly when the step is cancelled or reaches its timeout: it receives SIGTERM, lets the changes in progress finish, saves the state and releases the lock, and is killed only after this time. At a timeout the time comes out of the step's timeout (at most half of it). 0 stops the tool at once. |
| `secret_env` | object |  | Secret environment — NAME=secret reference, one per line, exported to the tool's process only (provider credentials such as AWS_SECRET_ACCESS_KEY). A reference is a &#123;&#123; secret('...') }} template or a bare reference such as vault://orgs/acme/secrets/aws/key. Values are redacted from output and never appear in the container's metadata. |
| `trusted_cas` | boolean | `false` | Trust the organization's CAs — Let the tool and its providers trust the organization's CAs (Settings, Trusted CAs) next to the worker's system trust store, for a private module or provider registry, a provider mirror or a provider API behind an internal CA. The combined bundle is a read-only file, /hegemony/ca/ca-bundle.pem, and SSL_CERT_FILE points at it; it replaces the image's own trust store, so it is off by default. A variable set in Environment Variables wins. No effect when the organization trusts no extra CA. |
| `plan_step` | string |  | Plan step — The tf.plan step whose saved plan to apply. It must have run in this run. (required) |
| `state_encryption_key` | string | `""` | State encryption key — OpenTofu only: the same secret reference the plan step used, needed to read the encrypted plan and write encrypted state. |
| `lock_timeout` | string | `"300s"` | Lock timeout — How long to wait for the state lock (-lock-timeout), e.g. 300s or 5m. |

## `tf.plan`

**OpenTofu/Terraform Plan** · category: Actions · kinds: `ACTION`, `CHECK`, `EXECUTE`

Plan an OpenTofu or Terraform configuration from the flow's attachments and report what would change; tf.apply applies the saved plan.

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `timeout_seconds` | integer, or empty | `null` | Timeout (seconds) — Maximum run time of the container, including the image pull. Empty: the step's timeout. A longer time raises the step's timeout to fit. |
| `memory` | string | `""` | Memory Limit — Container memory limit, e.g. 512m or 2g. Defaults to 1g. |
| `cpus` | string | `""` | CPU Limit — Container CPU limit, e.g. 0.5 or 2.0. Defaults to 1.0. |
| `env` | object |  | Environment Variables — KEY=VALUE format, one per line. Keys starting with HEGEMONY_ are reserved and ignored. Prefer Secrets for sensitive values: environment variables are visible in the sandbox's container metadata. |
| `egress_mode` | string | `""` | Egress policy mode — Outbound firewall for this step's container: 'open' allows everything except Deny rules, 'allow-listed' allows only Allow rules (minus Deny), 'deny-all' blocks all network access. Leave empty to inherit the flow's network policy. |
| `egress_allow` | array of string |  | Egress allow rules — One rule per line, used with allow-listed mode: CIDR[:port[-port]][/tcp\|udp] or service:port. |
| `egress_deny` | array of string |  | Egress deny rules — One rule per line, same format as Allow rules. Deny always wins. |
| `sources` | array of object, or empty | `null` | Sources — Folders of registered Git repositories and file repositories, copied read-only into the container. One entry per folder: kind (git or file), repository (its name on the platform), ref (Git only: branch, tag or commit; blank for the repository's branch), path (folder, or one file of a file repository; blank for the whole tree) and mount (absolute path in the container; defaults to /sources/&lt;repository&gt;). A file source with delivery link is not copied: the container gets a links.json at the mount with one short-lived download link per file, for large files such as software images. The run pins each branch to one commit and each file to its checksum when it starts, so every step sees the same files. |
| `mounted_files` | array of string, or empty | `null` | Attachments — Which flow attachments are copied into the container under /attachments. Leave at All to copy every attachment; a selector ending in / includes that folder recursively. |
| `stop_grace_seconds` | integer | `120` | Stop grace period (seconds) — How long the tool gets to stop cleanly when the step is cancelled or reaches its timeout: it receives SIGTERM, lets the changes in progress finish, saves the state and releases the lock, and is killed only after this time. At a timeout the time comes out of the step's timeout (at most half of it). 0 stops the tool at once. |
| `secret_env` | object |  | Secret environment — NAME=secret reference, one per line, exported to the tool's process only (provider credentials such as AWS_SECRET_ACCESS_KEY). A reference is a &#123;&#123; secret('...') }} template or a bare reference such as vault://orgs/acme/secrets/aws/key. Values are redacted from output and never appear in the container's metadata. |
| `trusted_cas` | boolean | `false` | Trust the organization's CAs — Let the tool and its providers trust the organization's CAs (Settings, Trusted CAs) next to the worker's system trust store, for a private module or provider registry, a provider mirror or a provider API behind an internal CA. The combined bundle is a read-only file, /hegemony/ca/ca-bundle.pem, and SSL_CERT_FILE points at it; it replaces the image's own trust store, so it is off by default. A variable set in Environment Variables wins. No effect when the organization trusts no extra CA. |
| `engine` | enum: opentofu, terraform | `"opentofu"` | Engine — opentofu (default) or terraform. The apply step uses the same one. |
| `source_dir` | string | `""` | Configuration folder — Folder among the flow attachments holding the .tf files, e.g. terraform/network, or an absolute folder inside a Git source, e.g. /sources/infra/network. Leave empty for the attachments root. Commit its .terraform.lock.hcl. |
| `state` | enum: managed, backend, ephemeral | `"managed"` | State — managed: Hegemony stores the state (encrypted, locked, versioned) under the state name; any backend block in the configuration is replaced. backend: the configuration's own backend block (S3, Azure, GCS, Consul, PostgreSQL, …), required. ephemeral: local state that lives only for this run, for tests and demos. |
| `state_name` | string | `""` | State name — Name of the managed state in this organization, e.g. network-core. Every flow and laptop using the same name shares one state (and its lock). May use a template, such as network-&#123;&#123; inputs.site }}, to keep one state per site or environment; the rendered name must follow the same rules. Anyone who can start the run can then pick any state the template can render to, so prefer a choice input over free text. |
| `hold_until_apply` | boolean | `false` | Hold the state until apply — Keep the managed state for this run from this plan until the run applies or ends: meanwhile other runs and people cannot lock or change it, so the plan stays valid while the run waits (for an approval, say). Every other flow using the state waits that long. A plan with no changes, or one that fails, ends the hold at once. |
| `keep_json_plan` | boolean | `false` | Keep the JSON plan — Also leave the plan as JSON (plan.json) in the working directory, for a container.run step that checks it before tf.apply (a policy or scanner step). It holds every value in the plan, secrets included, in clear text: only this run's steps can read it, and it is deleted when the run ends. Needs a shared workspace, like tf.apply. |
| `backend_config` | object |  | Backend settings — KEY=value, one per line, for a partial backend block (for example bucket=…, key=…). Values may use &#123;&#123; secret('...') }}; they are passed from a file, not the command line. Only for backend state. |
| `vars` | object |  | Variables — NAME=value, one per line. Values may use templates such as &#123;&#123; inputs.service_name }}; a JSON list or object (["r1","r2"]) is passed as that type. |
| `secret_vars` | object |  | Secret variables — NAME=secret reference, one per line, for sensitive variables. Always passed as strings (decode a JSON secret with jsondecode() in the configuration), from a file, and redacted from output; like every variable they are stored in the saved plan, which lives only in the run's workspace. |
| `var_files` | array of string |  | Variable files — Attachment paths of .tfvars or .tfvars.json files, one per line, or absolute paths inside a Git source. |
| `destroy` | boolean | `false` | Plan a destroy — Plan the destruction of every resource the state holds (-destroy). |
| `refresh_only` | boolean | `false` | Refresh only — Only reconcile state with the real infrastructure (-refresh-only). |
| `targets` | array of string |  | Targets — Resource addresses to limit the plan to (-target), one per line, e.g. aws_vpc.main or aws_instance.web["blue"]. |
| `replace` | array of string |  | Replace — Resource addresses to force-replace (-replace), one per line, e.g. aws_instance.web["blue"]. |
| `git_credentials` | object |  | Git HTTPS credentials — HOST=secret reference, one per line, for modules from private Git repositories over HTTPS, such as git::https://git.example.com/net/mod.git. The secret is a token; the user name is x-access-token unless the entry names one, as in deploy@git.example.com. Used only while init fetches modules, and redacted from output. |
| `lock_timeout` | string | `"300s"` | Lock timeout — How long to wait for the state lock (-lock-timeout), e.g. 300s or 5m. |
| `state_encryption_key` | string | `""` | State encryption key — OpenTofu only: secret reference of a passphrase (16+ characters). State and saved plans are then encrypted by OpenTofu before they are written anywhere. |
| `opentofu_version` | enum: default, 1.12, 1.13 | `"default"` | OpenTofu version — The OpenTofu series to run: default (OpenTofu 1.12 today; a new minor release of the plugins may move it), 1.12 or 1.13. Name a series to stay on it across plugin upgrades; patch releases of that series still arrive. The step output names the exact version that ran (tool_version). The apply step uses the same one. |
| `image` | string | `""` | Image — Container image with the tool, run as root with a POSIX sh. Leave empty for the engine's default: ghcr.io/hegemony-sh/opentofu-runner:0.73 (OpenTofu 1.12, or the series OpenTofu version names) for OpenTofu, hashicorp/terraform (Terraform 1.16) for Terraform. An image replaces OpenTofu version, so set only one. The step output names the version that ran (tool_version). |
| `cache_image` | boolean | `true` | Cache image — Keep a copy of the pulled image in the platform registry, under this organization, and use it on later runs. A tag is still checked against the image's registry by digest, and the copy serves when that registry is unreachable. Turn off for an image that must come straight from its registry every time. No effect when the platform runs no registry. |

## Internal handlers

These handlers are registered but hidden from the step palette; flows use them indirectly (for example through notification or monitor nodes).

| Handler | Description |
| --- | --- |
| `flow.approval_watch` | Started by the platform for an approval decided by an external system; not placed in flows. |
| `general.noop` | Does nothing; placeholder/testing step. |
