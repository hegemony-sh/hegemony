# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Core enums for Hegemony.

This module MUST NOT import FastAPI, Temporal, SQLAlchemy, or any framework.
"""

from enum import Enum


class EventKind(str, Enum):
    """Types of events emitted during workflow execution."""

    STAGE_CHANGE = "stage_change"
    LOG = "log"
    ERROR = "error"
    NOTIFICATION = "notification"
    PROGRESS = "progress"  # Fine-grained progress updates from handlers
    # Graph-based execution events
    GRAPH_FORK_SPLIT = "graph.fork_split"
    GRAPH_JOIN_ARRIVAL = "graph.join_arrival"
    GRAPH_JOIN_COMPLETE = "graph.join_complete"


class Transport(str, Enum):
    """Device communication transports."""

    SSH = "ssh"
    NETCONF = "netconf"
    GNMI = "gnmi"


class ArtifactKind(str, Enum):
    """Types of artifacts captured during evidence collection."""

    CLI_OUTPUT = "cli_output"
    FACTS_JSON = "facts_json"
    TRANSPORT_META = "transport_meta"
    STEP_RESULT = "step_result"
    POLL_RESULT = "poll_result"
    CONNECTIVITY_MONITOR = "connectivity_monitor"
    COMPARISON_RESULT = "comparison_result"
    ASSERTION_RESULT = "assertion_result"
    CONTAINER_OUTPUT = "container_output"
    DOWNLOADABLE_FILE = "downloadable_file"
    EGRESS_REPORT = "egress_report"


# =============================================================================
# Flow Engine Enums
# =============================================================================


# StepKind's canonical definition lives in the step-handler SDK (a base dependency)
# so out-of-tree handler wheels never import Hegemony; re-exported here so existing
# ``from packages.core.enums import StepKind`` imports keep the same object identity.
from hegemony_step_sdk.enums import StepKind as StepKind  # noqa: E402,PLC0414


class StepStatus(str, Enum):
    """Execution status of a step run."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"


class RunStatus(str, Enum):
    """Execution status of a flow run."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    # Held by a wait-for-window node until its maintenance window opens.
    # Not an active status for run limits: the run holds no concurrency slot
    # while it waits.
    WAITING_WINDOW = "WAITING_WINDOW"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class RunTriggerSource(str, Enum):
    """What started a flow run.

    The five ways a run can begin, named once so admission checks can switch
    on them instead of sniffing ``created_by``. ``manual`` is a person (or a
    script holding their token) calling ``POST /runs``; ``run_now`` is a person
    pressing "Run now" on a schedule, which is still the schedule's own
    trigger and so stays distinct from ``manual``; ``flow`` is a nested child
    run created by a parent's ``flow.run`` step.

    Recorded on an audit entry as its ``trigger_source`` detail (see
    ``AuditAction``), and read by ``apps/api/services/manual_run_policy.py``
    to decide whether a flow that refuses hand-started runs admits this one.
    """

    MANUAL = "manual"
    RUN_NOW = "run_now"
    SCHEDULE = "schedule"
    WEBHOOK = "webhook"
    FLOW = "flow"


class ExecutionAffinity(str, Enum):
    """Worker-placement preference for a flow run or an individual step.

    Controls which Temporal task queue a step's execute activity is dispatched
    to, and therefore which worker host runs it.

    - ``distributed``: any worker may pick up the step (default; today's
      behavior). Steps cannot use the per-run shared workspace because they may
      run on a different host.
    - ``shared``: all ``shared`` steps of a run are pinned to one randomly
      chosen worker and share a per-run workspace volume mounted at ``/shared``.
    - ``explicit``: pin to a named worker (see ``execution_worker``). Reserved
      for the multi-host future; today validated against the single worker.
    """

    DISTRIBUTED = "distributed"
    SHARED = "shared"
    EXPLICIT = "explicit"


class MaintenanceJobStatus(str, Enum):
    """Persisted execution status for internal maintenance jobs."""

    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class MaintenanceJobHealth(str, Enum):
    """Derived health state for internal maintenance jobs."""

    HEALTHY = "healthy"
    FAILED = "failed"
    OVERDUE = "overdue"
    RUNNING = "running"
    STALE_RUNNING = "stale_running"
    DISABLED = "disabled"
    NEVER_RUN = "never_run"


# Inventory enums. These are also defined value-identically in
# ``hegemony_inventory_sdk.enums`` so out-of-tree providers depend only on the SDK; the
# two definitions interoperate by string value and are kept in lock-step by a parity
# test. Core/models/migrations use these; the inventory service layer uses the SDK's.


class Capability(str, Enum):
    """Inventory provider capabilities."""

    READ = "read"
    QUERY = "query"
    WRITE = "write"
    WEBHOOK = "webhook"
    DISCOVER = "discover"
    #: The provider can answer "what changed since X" rather than only "what is there",
    #: and stamps each record with a marker the platform can carry back.
    DELTA = "delta"


class ResourceType(str, Enum):
    """Inventory provider resource families."""

    DEVICE = "device"
    SITE = "site"
    IP_PREFIX = "ip_prefix"
    IP_ADDRESS = "ip_address"
    VLAN = "vlan"
    CONTACT = "contact"


class ProviderErrorCode(str, Enum):
    """Stable provider error envelope codes."""

    TIMEOUT = "timeout"
    AUTH_FAILED = "auth_failed"
    TLS_FAILED = "tls_failed"
    NOT_FOUND = "not_found"
    PAGINATION_FAILED = "pagination_failed"
    MALFORMED_QUERY = "malformed_query"
    SCHEMA_VALIDATION_FAILED = "schema_validation_failed"
    UNAVAILABLE = "unavailable"


class MaintenanceState(str, Enum):
    """Local maintenance marker for inventory identity rows."""

    ACTIVE = "active"
    MAINTENANCE = "maintenance"
    DISABLED = "disabled"


# =============================================================================
# Flow Graph Edge Enums
# =============================================================================


class EdgeType(str, Enum):
    """Type of edge in a flow graph.

    execution: Normal execution edge - routes tokens and counts toward join inputs.
    termination: Monitor termination edge - when the target join fires, attached
                 monitors are stopped. Does not route tokens or count as join input.
    """

    EXECUTION = "execution"
    TERMINATION = "termination"


class PortAnchor(str, Enum):
    """Where a port sits on its node's outline: one of the 32 compass points.

    A port is a node's input or one of its outputs. Purely visual. N is the
    middle of the top side, E of the right side, and so on; NE, SE, SW and NW
    are the corners, where edges leave the port diagonally. The seven points
    between two corners (for example NWbN, NNW, NbW, N, NbE, NNE, NEbN along
    the top) are spread evenly along that side, and edges leave them straight
    out of the side. Members are listed clockwise from N.
    """

    N = "N"
    NbE = "NbE"
    NNE = "NNE"
    NEbN = "NEbN"
    NE = "NE"
    NEbE = "NEbE"
    ENE = "ENE"
    EbN = "EbN"
    E = "E"
    EbS = "EbS"
    ESE = "ESE"
    SEbE = "SEbE"
    SE = "SE"
    SEbS = "SEbS"
    SSE = "SSE"
    SbE = "SbE"
    S = "S"
    SbW = "SbW"
    SSW = "SSW"
    SWbS = "SWbS"
    SW = "SW"
    SWbW = "SWbW"
    WSW = "WSW"
    WbS = "WbS"
    W = "W"
    WbN = "WbN"
    WNW = "WNW"
    NWbW = "NWbW"
    NW = "NW"
    NWbN = "NWbN"
    NNW = "NNW"
    NbW = "NbW"


# =============================================================================
# Connectivity Monitor Enums
# =============================================================================


class MonitorScheduleMode(str, Enum):
    """How a monitor determines when to stop.

    COUNT: Run exactly N ticks, then complete and route token to successors.
           Monitor self-terminates after count is reached.

    DURATION: Run for duration_s total, then complete and route token to successors.
              Monitor self-terminates after duration elapses.

    UNTIL_JOIN: Fire-and-forget background monitor. The join node handles termination
                when all (or any, depending on join mode) regular branches have arrived.
                Does NOT route token - join does not count this as an incoming branch.
                Monitor is stopped by the join after it processes its regular inputs.

    Note: All monitors are automatically stopped when the run completes (success/failure)
    via stop_run_monitors activity, so explicit termination is only needed for mid-run control.
    """

    COUNT = "count"  # Run exactly N ticks, then complete
    DURATION = "duration"  # Run for duration_s total, then complete
    UNTIL_JOIN = "until_join"  # Stopped by termination edge to join node


class MonitorTargetType(str, Enum):
    """How a monitor target is specified."""

    ROLE = "role"  # Resolve from flow device role
    IP = "ip"  # Explicit IPv4/IPv6 address


class MonitorAddressKind(str, Enum):
    """Which address to use when resolving a role-based target."""

    MGMT = "mgmt"
    PRIMARY = "primary"
    LOOPBACK = "loopback"
    CUSTOM = "custom"


class MonitorAddressFamily(str, Enum):
    """IP address family preference."""

    AUTO = "auto"
    IPV4 = "ipv4"
    IPV6 = "ipv6"


# =============================================================================
# Flow Interface Builder Enums
# =============================================================================


class InterfaceNodeKind(str, Enum):
    """Node kinds in the Flow Interface Builder authoring graph."""

    SECTION = "section"
    FIELD = "field"
    CONDITION = "condition"
    OPTION_SOURCE = "option_source"
    VALIDATION = "validation"
    NOTE = "note"


class InterfaceEdgeSemanticType(str, Enum):
    """Semantic type of an edge in the Flow Interface Builder graph.

    Only relation types the compiler actually implements are listed; a new
    type must land together with its compiler + runtime support. Stored graphs
    containing retired/unknown types still load — the compiler skips those
    relations and reports an ``UNSUPPORTED_EDGE_RELATION`` warning.

    options_filter: Source field value filters the target field's options.
    visible_when:   Source field controls whether target field is shown.
    enabled_when:   Source field controls whether target field is editable.
    required_when:  Source field controls whether target field is required.
    """

    OPTIONS_FILTER = "options_filter"
    VISIBLE_WHEN = "visible_when"
    ENABLED_WHEN = "enabled_when"
    REQUIRED_WHEN = "required_when"


class InterfaceProblemSeverity(str, Enum):
    """Severity of a validation problem produced by the interface graph compiler."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class MonitorCheckId(str, Enum):
    """Built-in connectivity check types."""

    ICMP_PING = "icmp_ping"
    TCP_CONNECT = "tcp_connect"
    DNS_RESOLVE = "dns_resolve"
    HTTP_HEALTH = "http_health"
    TLS_HANDSHAKE = "tls_handshake"
    SSH_BANNER = "ssh_banner"


class MonitorStatus(str, Enum):
    """Status of a monitor instance."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    COMPLETED = "completed"
    FAILED = "failed"


class ApprovalStatus(str, Enum):
    """Status of an approval request."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    # A decision request (kind "decision") answered with one of its options.
    DECIDED = "DECIDED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class ApprovalSource(str, Enum):
    """Who decides an approval request.

    INTERNAL: a person in Hegemony (the approval node's default).
    EXTERNAL: an external system through an approval provider (Jira,
    ServiceNow); the worker checks it on a schedule. An admin may still
    override it in Hegemony (``approval:override``).
    """

    INTERNAL = "internal"
    EXTERNAL = "external"


class ApprovalKind(str, Enum):
    """What a person is asked on a human gate.

    APPROVAL: approve or reject (approval node).
    DECISION: pick one of the node's named options (decision node).
    """

    APPROVAL = "approval"
    DECISION = "decision"


# =============================================================================
# Schedule Enums
# =============================================================================


class ScheduleType(str, Enum):
    """Types of schedule cadence."""

    ONE_TIME = "one_time"
    RECURRING = "recurring"


class ScheduleStatus(str, Enum):
    """Lifecycle status for schedules."""

    ACTIVE = "active"
    DISABLED = "disabled"
    COMPLETED = "completed"


# =============================================================================
# Flow Graph Enums
# =============================================================================


class FlowGraphNodeType(str, Enum):
    """Type of node in a flow graph."""

    START = "start"
    STEP = "step"
    APPROVAL = "approval"
    DECISION = "decision"
    PAUSE = "pause"
    WAIT_WINDOW = "wait_window"
    TERMINAL = "terminal"
    FORK = "fork"
    JOIN = "join"
    GROUP = "group"
    BRANCH = "branch"
    LOOP = "loop"
    LOOP_END = "loop_end"
    SET_VARS = "set_vars"


class FlowAnnotationKind(str, Enum):
    """Kind of a note on the flow graph canvas (only Markdown text today)."""

    TEXT = "text"


class FlowAnnotationColor(str, Enum):
    """Background colour of a note on the flow graph canvas.

    Notes are purely visual: the colour only helps authors group or flag
    them, and the engine never reads it.
    """

    YELLOW = "yellow"
    BLUE = "blue"
    GREEN = "green"
    RED = "red"
    GRAY = "gray"


class BranchMode(str, Enum):
    """How a branch node selects its outgoing case.

    RULES: Ordered per-case boolean conditions; first true case wins (if/elif).
    VALUE: One expression evaluated once, compared against per-case values (switch).
    """

    RULES = "rules"
    VALUE = "value"


class LoopMode(str, Enum):
    """How a loop node decides whether to run another iteration.

    WHILE: Check the condition before each iteration (0..N runs).
    UNTIL: Run the body, then check the condition (do-while, 1..N runs).
    COUNT: Run a fixed number of iterations.
    FOR_EACH: Iterate over the items produced by an expression.
    """

    WHILE = "while"
    UNTIL = "until"
    COUNT = "count"
    FOR_EACH = "for_each"


class LoopBodyFailurePolicy(str, Enum):
    """What a loop does when a body step fails without a wired failure edge.

    FAIL: Fail the whole run (default; matches non-loop behavior).
    BREAK: Exit the loop via its 'done' outcome (reserved; rejected at commit).
    CONTINUE: Skip to the next iteration (reserved; rejected at commit).

    Commit validation accepts only FAIL; BREAK and CONTINUE are reserved
    for forward compatibility and rejected.
    """

    FAIL = "fail"
    BREAK = "break"
    CONTINUE = "continue"


class ParallelIterationFailurePolicy(str, Enum):
    """What a parallel loop does when one iteration fails.

    DRAIN: Stop dispatching new iterations, let in-flight ones finish, then
        fail the loop (default).
    CANCEL: Cancel the in-flight iterations and fail the loop immediately.
    CONTINUE: Run every remaining iteration, then fail the loop reporting all
        failed iterations.

    Only meaningful when max_parallel_iterations > 1; sequential loops keep
    their existing failure behavior.
    """

    DRAIN = "drain"
    CANCEL = "cancel"
    CONTINUE = "continue"


class JoinMode(str, Enum):
    """How a join node waits for incoming branches.

    ALL: Wait for all incoming branches to complete
    ANY: Continue when any single branch completes successfully
    """

    ALL = "all"
    ANY = "any"


class JoinFailurePolicy(str, Enum):
    """How a join node handles failed branches.

    PROPAGATE: If any branch fails, the join fails after all complete
    FAIL_FAST: Fail immediately when any branch fails
    IGNORE_FAILURES: Continue if at least one branch succeeds (with ANY mode)
    """

    PROPAGATE = "propagate"
    FAIL_FAST = "fail_fast"
    IGNORE_FAILURES = "ignore_failures"


class JoinCancelPolicy(str, Enum):
    """What to do with remaining branches when join condition is met.

    CANCEL_OTHERS: Cancel remaining branches when condition met (useful with ANY)
    WAIT: Wait for all branches to complete regardless
    """

    CANCEL_OTHERS = "cancel_others"
    WAIT = "wait"


class FlowGraphOutcome(str, Enum):
    """Canonical outcomes for graph node execution.

    These are the standard outcomes that nodes produce.
    Edges attach to outcomes via source_outcome.
    """

    # Start node outcome
    START = "start"

    # Step node outcomes
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"

    # Approval node outcomes
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"

    # Fork node outcome (single outcome that branches to multiple targets)
    FORK = "fork"

    # Join node outcomes (after all/any branches complete)
    JOINED = "joined"
    JOIN_FAILED = "join_failed"

    # Branch node outcomes (per-case outcomes use the dynamic "case:<id>" form)
    ELSE = "else"
    ERROR = "error"

    # Loop node outcomes
    ITERATE = "iterate"
    DONE = "done"
    MAX_ITERATIONS = "max_iterations"


# =============================================================================
# Notification Enums
# =============================================================================


class NotificationDestinationType(str, Enum):
    """Types of notification destinations.

    EMAIL: Send via SMTP
    SHOUTRRR: Use Shoutrrr CLI for arbitrary services (Discord, Slack, etc.)
    OUTGOING_WEBHOOK: Send HTTP requests to arbitrary endpoints
    """

    EMAIL = "email"
    SHOUTRRR = "shoutrrr"
    OUTGOING_WEBHOOK = "outgoing_webhook"


class NotificationEvent(str, Enum):
    """Events that can trigger notifications.

    Run lifecycle events and approval events.
    """

    # Run lifecycle events
    RUN_STARTED = "run.started"
    RUN_PAUSED = "run.paused"
    RUN_RESUMED = "run.resumed"
    RUN_CANCELLED = "run.cancelled"
    RUN_FAILED = "run.failed"
    RUN_COMPLETED = "run.completed"

    # Approval events
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_APPROVED = "approval.approved"
    APPROVAL_REJECTED = "approval.rejected"
    APPROVAL_DECIDED = "approval.decided"
    APPROVAL_EXPIRED = "approval.expired"


# =============================================================================
# Webhook Enums
# =============================================================================


class WebhookAuthMode(str, Enum):
    """Authentication mode for inbound webhook verification.

    ``hmac_sha256``: Hegemony's own signature over the timestamp and body
    (``X-Hegemony-Signature``, ``X-Hegemony-Timestamp``). ``hmac_sha512``: the
    signature NetBox sends (``X-Hook-Signature``, hex HMAC-SHA512 of the raw
    body, no timestamp). ``bearer``: a shared token in ``Authorization``.
    """

    HMAC_SHA256 = "hmac_sha256"
    HMAC_SHA512 = "hmac_sha512"
    BEARER = "bearer"


class WebhookTargetType(str, Enum):
    """Concrete target type linked to a webhook endpoint."""

    FLOW = "flow"


# =============================================================================
# Git Repository Integration Enums
# =============================================================================


class SyncMode(str, Enum):
    """Repository sync mode.

    - SYNCED: Repository is kept in sync with upstream and changes are applied.
    - READONLY: Repository content is available but cannot be mutated via the API.
    - DETACHED: Repository is tracked but not actively synced.
    """

    SYNCED = "synced"
    READONLY = "readonly"
    DETACHED = "detached"


class ConflictPolicy(str, Enum):
    """Policy to resolve conflicts when syncing remote changes.

    - REJECT_DIRTY: Reject operations if local changes would be overwritten.
    - OVERWRITE: Overwrite local changes with remote content.
    - SKIP: Skip conflicting flows without applying changes.
    - FORCE: Overwrite local changes with remote (force).
    """

    REJECT_DIRTY = "reject_dirty"
    OVERWRITE = "overwrite"
    SKIP = "skip"
    FORCE = "force"


# =============================================================================
# Platform Sync Enums
# =============================================================================


class PlatformSyncOperation(str, Enum):
    """Platform sync operation kind.

    A profile only exports. ``PLAN`` and ``APPLY`` name the runs recorded before
    Git could no longer apply configuration to the platform; nothing starts them
    now, but their run rows stay readable as the profile's history.
    """

    EXPORT = "export"
    PLAN = "plan"
    APPLY = "apply"


class PlatformSyncTriggerSource(str, Enum):
    """How a platform sync run was triggered."""

    MANUAL = "manual"
    SCHEDULE = "schedule"


class PlatformSyncRunStatus(str, Enum):
    """Lifecycle status for platform sync runs."""

    RUNNING = "running"
    SUCCESS = "success"
    NOOP = "noop"
    FAILED = "failed"
    CONFLICT = "conflict"
    BLOCKED = "blocked"


class PlatformSyncChangeKind(str, Enum):
    """How an incoming resource compares with the platform's live one.

    Used by Configuration Exchange imports and per-flow Git pulls.
    """

    CREATE = "create"
    UPDATE = "update"
    NOOP = "noop"


class PlatformSyncResourceFamily(str, Enum):
    """Supported resource families for platform sync bundles."""

    FLOW = "flow"
    SITE = "site"
    DEVICE = "device"
    SECRET = "secret"
    SECRET_BACKEND = "secret_backend"
    VARIABLE = "variable"
    SCHEDULE = "schedule"
    NOTIFICATION_DESTINATION = "notification_destination"
    FLOW_NOTIFICATION_SUBSCRIPTION = "flow_notification_subscription"
    WEBHOOK_ENDPOINT = "webhook_endpoint"
    FILE_REPOSITORY = "file_repository"
    GIT_REPOSITORY = "git_repository"
    REGISTRY_CREDENTIAL = "registry_credential"
    PERMISSION_OVERRIDE = "permission_override"
    PERMISSION_ACTION_OVERRIDE = "permission_action_override"
    PERMISSION_STEP_UP_OVERRIDE = "permission_step_up_override"
    PLATFORM_SETTING = "platform_setting"
    INVENTORY_PROVIDER_CONFIG = "inventory_provider_config"
    # Profile definitions are configuration too: full backups carry the
    # profiles needed to resume scheduled synchronization after a restore.
    PLATFORM_SYNC_PROFILE = "platform_sync_profile"


# =============================================================================
# Config Exchange Enums
# =============================================================================


class ConfigExchangeActorKind(str, Enum):
    """Actor kind for configuration exchange operations."""

    USER = "user"
    SERVICE = "service"


class ConfigExchangeLayout(str, Enum):
    """Layout options for configuration exchange payloads."""

    SINGLE_YAML = "single_yaml"
    EXPLODED_PLATFORM = "exploded_platform"
    FLOW_YAML = "flow_yaml"


class ConfigExchangeOperation(str, Enum):
    """Operation types for configuration exchange."""

    EXPORT = "export"
    IMPORT = "import"
    PLAN = "plan"
    APPLY = "apply"


class ConfigExchangeScope(str, Enum):
    """Scope for configuration exchange operations."""

    PLATFORM = "platform"
    FLOW = "flow"


class ConfigExchangeTransport(str, Enum):
    """Transport options for configuration exchange payload delivery."""

    DOWNLOAD = "download"
    UPLOAD = "upload"
    INLINE = "inline"
    GIT = "git"


class ConfigExchangePlanStatus(str, Enum):
    """Lifecycle status for configuration exchange import plans."""

    PENDING = "pending"
    CONSUMED = "consumed"
    INVALIDATED = "invalidated"


class AuditOutcome(str, Enum):
    """Result recorded on an audit log entry.

    ``success`` is the recorded operation completing: a committed change,
    or a non-mutating one such as an access or an authentication that was
    allowed. ``failure`` is a change that was
    attempted and did not happen, or a post-commit side effect that failed.
    ``denied`` is an authorization or authentication refusal. ``attempt`` is
    an operation recorded before its result is known (long-running platform
    sync). ``conflict`` is a request rejected as a duplicate or stale
    (idempotent webhook replay, stale sync plan).
    """

    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"
    ATTEMPT = "attempt"
    CONFLICT = "conflict"


class AuditAction(str, Enum):
    """Verb recorded on an audit log entry: what was done to the resource.

    ``delete`` is the hard delete of a resource that has no soft-delete
    lifecycle; ``soft_delete`` / ``permanent_delete`` / ``restore`` are the
    three steps of that lifecycle. ``start`` covers every way a run begins;
    which one is recorded in the entry's ``trigger_source`` detail, as a
    ``RunTriggerSource`` value, rather than as a separate verb.
    """

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    SOFT_DELETE = "soft_delete"
    PERMANENT_DELETE = "permanent_delete"
    RESTORE = "restore"
    RENAME = "rename"
    MOVE = "move"
    BULK_CREATE = "bulk_create"
    BULK_RENAME = "bulk_rename"
    DUPLICATE = "duplicate"
    ANNOTATE = "annotate"
    UPLOAD = "upload"
    COMMIT = "commit"
    IMPORT = "import"
    EXPORT = "export"
    PLAN = "plan"
    APPLY = "apply"
    SYNC = "sync"
    DISCOVER = "discover"
    TEST = "test"
    SET_DEFAULT = "set_default"
    START = "start"
    CANCEL = "cancel"
    PAUSE = "pause"
    RESUME = "resume"
    TRIGGER = "trigger"
    REQUEST = "request"
    APPROVE = "approve"
    REJECT = "reject"
    DECIDE = "decide"
    EXPIRE = "expire"
    REVOKE = "revoke"
    ROTATE = "rotate"
    ROLLBACK = "rollback"
    LOCK = "lock"
    UNLOCK = "unlock"
    PURGE = "purge"
    PRUNE = "prune"
    LINK_GIT = "link_git"
    CLEAR_GIT = "clear_git"
    UPDATE_GIT = "update_git"
    DETACH_GIT = "detach_git"
    ACCESS = "access"
    AUTHENTICATE = "authenticate"
    PROVISION = "provision"


class TfStateEventKind(str, Enum):
    """What happened to a managed state's lock or hold (an entry of its lock activity).

    ``released`` is a release by the platform itself: the step's container is
    gone, the run ended, or a dead step's lock was taken over. ``refused`` is
    a lock, unlock, write or read the state turned down.
    """

    LOCKED = "locked"
    UNLOCKED = "unlocked"
    RELEASED = "released"
    REFUSED = "refused"


class TfStateEventOperation(str, Enum):
    """What a lock activity entry is about, or what a refused request asked for."""

    LOCK = "lock"
    HOLD = "hold"
    UNLOCK = "unlock"
    WRITE = "write"
    READ = "read"


class AuditResourceType(str, Enum):
    """Kind of object an audit log entry is about.

    Values are the audit log's own resource names, which do not always match
    ORM class names (``webhook_endpoint``, ``inventory_provider_config``).
    ``api_route`` is used for access decisions, where the "object" is the
    route that was requested.
    """

    SITE = "site"
    DEVICE = "device"
    FLOW = "flow"
    FLOW_VERSION = "flow_version"
    FLOW_ATTACHMENT = "flow_attachment"
    FLOW_NOTIFICATION_SUBSCRIPTION = "flow_notification_subscription"
    RUN = "run"
    APPROVAL = "approval"
    SCHEDULE = "schedule"
    VARIABLE = "variable"
    VARIABLE_CONTEXT = "variable_context"
    SECRET = "secret"
    SECRET_BACKEND = "secret_backend"
    WEBHOOK_ENDPOINT = "webhook_endpoint"
    NOTIFICATION_DESTINATION = "notification_destination"
    GIT_REPOSITORY = "git_repository"
    FILE_REPOSITORY = "file_repository"
    FILE_REPOSITORY_FOLDER = "file_repository_folder"
    STORED_FILE = "stored_file"
    REGISTRY_CREDENTIAL = "registry_credential"
    SSH_HOST_KEY = "ssh_host_key"
    SSH_HOST_KEY_EXEMPTION = "ssh_host_key_exemption"
    # A trusted CA. Not named TRUSTED_CA: code scanners read any name with
    # "trusted" in it as a secret, and this constant is logged with every entry.
    TRUST_ANCHOR = "trusted_ca"
    BINARY_ARTIFACT = "binary_artifact"
    INVENTORY_PROVIDER_CONFIG = "inventory_provider_config"
    INVENTORY_PROVIDER_INVENTORY = "inventory_provider_inventory"
    ORGANIZATION = "organization"
    ORG_MEMBERSHIP = "org_membership"
    ORG_IDP_MAPPING = "org_idp_mapping"
    USER = "user"
    PERSONAL_ACCESS_TOKEN = "personal_access_token"
    PERMISSION_OVERRIDE = "permission_override"
    PERMISSION_ACTION_OVERRIDE = "permission_action_override"
    PERMISSION_STEP_UP_OVERRIDE = "permission_step_up_override"
    PLATFORM_EXTENSION = "platform_extension"
    PLATFORM_SETTING = "platform_setting"
    PLATFORM_SYNC_PROFILE = "platform_sync_profile"
    CONFIG_EXCHANGE = "config_exchange"
    RUNTIME_ENV_KEY = "runtime_env_key"
    TF_STATE = "tf_state"
    AUDIT_LOG = "audit_log"
    AUDIT_SINK = "audit_sink"
    API_ROUTE = "api_route"


class AuditSinkStatus(str, Enum):
    """Delivery health of an audit stream sink (``apps/api/services/audit_stream``).

    ``healthy``: the last attempt delivered, or none was due yet.
    ``retrying``: the last attempt failed in a way that may pass; the dispatcher
    tries again after a backoff. ``failing``: the receiver refused the batch in a
    way that will not pass until an administrator changes the sink, so the
    dispatcher stops sending to it. Events are kept in every state.
    """

    HEALTHY = "healthy"
    RETRYING = "retrying"
    FAILING = "failing"


class AuditAuthMethod(str, Enum):
    """How the actor of an audit log entry was authenticated.

    ``jwt`` is an interactive or service-account token from the identity
    provider, ``pat`` a personal access token, ``internal`` the shared
    worker/scheduler token on ``/internal`` routes, ``system`` a background
    job or bootstrap path with no request at all, ``dev_bypass`` the
    auth-disabled development mode, ``public`` an unauthenticated route
    such as an inbound webhook, and ``run_token`` a run step's short-lived
    token (a ``tf.*`` step's container writing its managed state).
    """

    JWT = "jwt"
    PAT = "pat"
    RUN_TOKEN = "run_token"
    INTERNAL = "internal"
    SYSTEM = "system"
    DEV_BYPASS = "dev_bypass"
    PUBLIC = "public"


class InstalledPluginState(str, Enum):
    """How an installed plugin on disk compares with what the API process runs."""

    LOADED = "loaded"
    # Installed, upgraded or removed since the process started.
    RESTART_REQUIRED = "restart_required"
    # The version on disk raised while loading; restarting alone does not help.
    FAILED = "failed"
