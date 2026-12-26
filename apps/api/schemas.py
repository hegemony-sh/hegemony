# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pydantic schemas for API request/response models."""

import ipaddress
import re
import unicodedata
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    RootModel,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
    computed_field,
    field_validator,
    model_validator,
)

from packages.core.audit import derive_resource_name
from packages.core.defaults import (
    DEFAULT_DEVICE_MGMT_PORT,
    DEFAULT_DEVICE_PLATFORM,
    DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED,
    DEFAULT_GIT_REPOSITORY_BRANCH,
    DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS,
    DEFAULT_NOTIFICATION_DESTINATION_ENABLED,
    DEFAULT_SCHEDULE_ENABLED,
    DEFAULT_SCHEDULE_TIMEZONE,
    DEFAULT_WEBHOOK_AUTH_MODE,
    DEFAULT_WEBHOOK_ENABLED,
    DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE,
    DEFAULT_WEBHOOK_REPLAY_WINDOW_SECONDS,
)
from packages.core.egress import MAX_EGRESS_RULES, egress_rule_error as core_egress_rule_error
from packages.core.enums import (
    ApprovalKind,
    ApprovalSource,
    ApprovalStatus,
    ArtifactKind,
    BranchMode,
    ConflictPolicy,
    EdgeType,
    EventKind,
    ExecutionAffinity,
    FlowAnnotationColor,
    FlowAnnotationKind,
    FlowGraphNodeType,
    InstalledPluginState,
    InterfaceEdgeSemanticType,
    InterfaceNodeKind,
    InterfaceProblemSeverity,
    JoinCancelPolicy,
    JoinFailurePolicy,
    JoinMode,
    LoopBodyFailurePolicy,
    LoopMode,
    MaintenanceJobHealth,
    MaintenanceJobStatus,
    MonitorAddressFamily,
    MonitorAddressKind,
    MonitorCheckId,
    MonitorScheduleMode,
    MonitorStatus,
    MonitorTargetType,
    NotificationEvent,
    ParallelIterationFailurePolicy,
    PortAnchor,
    RunStatus,
    ScheduleStatus,
    ScheduleType,
    StepStatus,
    SyncMode,
    WebhookAuthMode,
    WebhookTargetType,
)
from packages.core.extensions import EXTENSION_MAX_REFRESH_SECONDS, EXTENSION_MIN_REFRESH_SECONDS
from packages.core.flow_definition import MAX_GRAPH_EDGES, MAX_GRAPH_NODES, normalize_form_key
from packages.core.step_handlers.registry import DEFAULT_RUN_TIMEOUT_MARGIN_SECONDS
from packages.core.step_tags import coerce_tag_map, validate_step_tags
from packages.core.templates import env_file_refs_error, find_env_file_refs

from .device_attributes import DeviceAttributes
from .draft_revision import compute_draft_revision
from .stored_file_fields import MAX_FILE_TAGS, FileAttributes, FileTags

# Type alias for secret reference fields (any string accepted; UI shows warnings for non-recommended formats)
SecretRef = str
SECRET_REF_MAX_LENGTH = 4096
GIT_SECRET_REF_MAX_LENGTH = 1024


def reject_env_file_refs(value: Any, path: str) -> Any:
    """Refuse organization content that calls ``env()``/``file()``.

    Those helpers read the platform's own environment and secrets directory,
    so only platform configuration may use them. This gives a clear 422 at
    save time; the resolver refuses them at run time regardless.
    """
    found = find_env_file_refs(value, path)
    if found:
        raise ValueError(env_file_refs_error(found))
    return value


def reject_non_boolean_legacy_ssh(value: Any, path: str) -> Any:
    """Refuse a legacy SSH opt-in that is not a real boolean.

    ``<path>.ssh.allow_legacy_ssh`` and ``<path>.jump_host.allow_legacy_ssh``
    let connections to that hop use weak SSH algorithms and small keys. The
    worker counts only ``true``, so text such as ``"true"`` would be stored and
    then ignored without a word; refusing it at save time says so instead.
    """
    if not isinstance(value, dict):
        return value
    for scope in ("ssh", "jump_host"):
        block = value.get(scope)
        if not isinstance(block, dict):
            continue
        flag = block.get("allow_legacy_ssh")
        if flag is not None and not isinstance(flag, bool):
            raise ValueError(f"{path}.{scope}.allow_legacy_ssh must be true or false")
    return value


#: Keys ``access_config.winrm`` may hold (the worker's WinRM transport reads them).
WINRM_ACCESS_KEYS = frozenset(
    {"username_ref", "password_ref", "port", "https", "verify_tls", "auth"}
)

#: WinRM login methods the worker supports. Kerberos comes next.
WINRM_AUTH_METHODS = ("ntlm",)


def reject_invalid_winrm(value: Any, path: str) -> Any:
    """Refuse an ``access_config.winrm`` section the worker could not use.

    The worker picks WinRM over SSH for any device with this section, so a
    typo or a wrong type would only show at run time; refusing it at save
    time names the field instead.
    """
    if not isinstance(value, dict) or "winrm" not in value:
        return value
    block = value["winrm"]
    where = f"{path}.winrm"
    if not isinstance(block, dict):
        raise ValueError(f"{where} must be an object")
    # An unquoted YAML key such as ``1:`` arrives as an int; sorting it with
    # the string keys would raise TypeError instead of naming the field.
    unknown = sorted(str(key) for key in set(block) - WINRM_ACCESS_KEYS)
    if unknown:
        raise ValueError(
            f"{where} has unknown keys: {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(WINRM_ACCESS_KEYS))})"
        )
    for key in ("username_ref", "password_ref"):
        ref = block.get(key)
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError(f"{where}.{key} is required")
    # A key that is present must hold a real value: the worker applies its
    # defaults only to keys that are absent, so an explicit null would be
    # saved here and then fail every run. Leave the key out instead.
    for key in ("https", "verify_tls"):
        if key in block and not isinstance(block[key], bool):
            raise ValueError(f"{where}.{key} must be true or false")
    port = block.get("port")
    if "port" in block and (
        not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535
    ):
        raise ValueError(f"{where}.port must be a port number (1-65535)")
    auth = block.get("auth")
    if "auth" in block and auth not in WINRM_AUTH_METHODS:
        raise ValueError(f"{where}.auth must be one of: {', '.join(WINRM_AUTH_METHODS)}")
    return value


def reject_invalid_gnmi(value: Any, path: str) -> Any:
    """Refuse an ``access_config.gnmi`` section the gnmi steps could not use.

    The section holds only the device's own gNMI ``port``, which the steps dial
    instead of the step's Port. A text or out-of-range port would fail every
    run that reaches the device, so saving refuses it and names the field.
    """
    if not isinstance(value, dict) or "gnmi" not in value:
        return value
    block = value["gnmi"]
    where = f"{path}.gnmi"
    if not isinstance(block, dict):
        raise ValueError(f"{where} must be an object")
    unknown = sorted(str(key) for key in block if key != "port")
    if unknown:
        raise ValueError(f"{where} has unknown keys: {', '.join(unknown)} (allowed: port)")
    port = block.get("port")
    if "port" in block and (
        not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535
    ):
        raise ValueError(f"{where}.port must be a port number (1-65535)")
    return value


def validate_git_secret_ref(value: str | None, field_name: str) -> str | None:
    """Require a ``{{ secret('…') }}`` reference for a git credential field.

    A plaintext token or key would be stored in the database and repeated in
    exports. ``None`` or an empty string (clear the field) pass through.
    """
    if not value:
        return value
    reject_env_file_refs(value, field_name)
    # Lazy import: the validation module pulls in service-layer neighbors.
    from .services.secret_backend_validation import is_secret_ref_template

    if not is_secret_ref_template(value.strip()):
        raise ValueError(
            f"{field_name} must be a secret reference ({{{{ secret('scheme://path/key') }}}}); "
            "store the token or key as a secret instead of a plaintext value"
        )
    return value


def _serialize_datetime_utc(dt: datetime) -> str:
    """Serialize datetime to ISO 8601 with Z suffix (UTC).

    Naive datetimes are assumed to be UTC; tz-aware datetimes are converted
    to UTC before formatting so wall-clock values are correct.

    Naive values are still worth handling even though every timestamp column
    declares ``DateTimeTZ = DateTime(timezone=True)`` (PostgreSQL
    ``timestamptz``, which comes back tz-aware): SQLite has no such type and
    hands tests naive values back, and anything built in Python without an
    explicit tzinfo is naive too. Treating those as UTC is what makes the
    output honest rather than shifting by the server's local offset.
    """
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# Type alias for UTC datetime that serializes with Z suffix.
# We also force OpenAPI to treat this as an RFC3339 date-time string.
DateTimeUTC = Annotated[
    datetime,
    PlainSerializer(_serialize_datetime_utc, return_type=str),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]


# ============================================================
# Display names
# ============================================================
#
# Every human-facing object name — flows, sites, devices, secrets, schedules,
# webhooks, graph nodes — validates through one alias so the rules cannot
# drift per object. Request schemas only: response models keep their looser
# constraints so rows written before these limits stay readable.
MAX_DISPLAY_NAME_LENGTH = 128
# A name is displayed in table cells, node boxes and page headers, none of
# which can break inside an unbroken run of characters. Capping the longest
# single word keeps one pasted token from blowing out the column it lands in;
# the value clears a long FQDN (~60 chars) so real names still fit.
MAX_DISPLAY_NAME_WORD_LENGTH = 64


def _validate_display_name(value: str) -> str:
    """Reject control characters and over-long single words in a name.

    Surrounding whitespace, blank names and the overall length are handled by
    the ``StringConstraints`` on :data:`DisplayName`, which strip before they
    measure. This adds the two rules those constraints cannot express.
    """
    control = next((ch for ch in value if unicodedata.category(ch) == "Cc"), None)
    if control is not None:
        raise ValueError(
            f"Name must not contain control characters (found {control!r}); "
            "they break table rows, YAML export and log lines"
        )
    longest = max((len(word) for word in value.split()), default=0)
    if longest > MAX_DISPLAY_NAME_WORD_LENGTH:
        raise ValueError(
            f"Name must not contain a word longer than {MAX_DISPLAY_NAME_WORD_LENGTH} "
            f"characters (longest is {longest}); it cannot be wrapped when displayed"
        )
    return value


# Human-facing object name. Strips surrounding whitespace before measuring, so
# a name of only spaces is rejected as empty rather than stored as blank — and
# so "Flow" and "Flow " cannot become two objects. That last part is not
# cosmetic: flow versioning picks the next version by exact name match, so an
# untrimmed name silently starts a second version lineage.
DisplayName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DISPLAY_NAME_LENGTH),
    AfterValidator(_validate_display_name),
]

_display_name_adapter: TypeAdapter[str] = TypeAdapter(DisplayName)


def display_name_error(value: str) -> str | None:
    """Return why ``value`` is not a valid display name, or ``None`` if it is.

    For callers that cannot put :data:`DisplayName` on their own field. Bulk
    import is the case that matters: its bundle schemas are shared with export,
    so a name written under the old 255-character limit still has to serialize
    back out, and the rule has to bind the import direction on its own.

    Runs the annotated type rather than re-implementing it, so the two can
    never drift — which is the entire point of having one alias.
    """
    try:
        _display_name_adapter.validate_python(value)
    except ValidationError as exc:
        return str(exc.errors()[0]["msg"])
    return None


# ============================================================
# Git repository schemas
# ============================================================


def _validate_git_repo_url(url: str, *, allow_insecure: bool = False) -> None:
    """Shared URL validation for git repository schemas.

    ``allow_insecure`` (the repository's opt-in) additionally admits ``http://``;
    the authoritative SSRF/DNS check runs in the router with the effective flag.
    """
    if not (url.startswith("https://") or url.startswith("git@")) and not (
        allow_insecure and url.startswith("http://")
    ):
        raise ValueError(
            "URL must start with 'https://' or 'git@'"
            " ('http://' requires the repository's allow-insecure opt-in)"
        )
    # For HTTP(S) URLs, reject user:password@ but allow token-only auth (token@host)
    if url.startswith(("https://", "http://")):
        from urllib.parse import urlparse

        parsed = urlparse(url)
        if parsed.username and parsed.password:
            raise ValueError("URL must not contain embedded credentials")


class GitRepositoryCreate(BaseModel):
    """Request schema for creating a Git repository."""

    name: DisplayName = Field(..., description="Repository name")
    url: str = Field(..., max_length=1024, description="Repository clone URL")
    branch: str = Field(
        DEFAULT_GIT_REPOSITORY_BRANCH,
        min_length=1,
        max_length=255,
        description=f"Branch to use (default: {DEFAULT_GIT_REPOSITORY_BRANCH})",
    )
    auth_secret_ref: SecretRef | None = Field(
        None,
        max_length=GIT_SECRET_REF_MAX_LENGTH,
        description="Secret reference for basic auth/token (do not return in responses)",
    )
    ssh_key_secret_ref: SecretRef | None = Field(
        None,
        max_length=GIT_SECRET_REF_MAX_LENGTH,
        description="Secret reference for SSH private key (do not return in responses)",
    )
    sync_stale_seconds: int = Field(
        DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS,
        ge=0,
        description="Seconds before cache considered stale (0 = always sync)",
    )
    allow_insecure_url: bool = Field(
        False,
        description=(
            "Permit http:// and private/loopback remotes for THIS repository only "
            "(disables the SSRF guard — enable only for trusted, self-contained "
            "networks such as an internal demo Gitea)"
        ),
    )

    @model_validator(mode="after")
    def validate_exclusive_auth(self) -> "GitRepositoryCreate":
        """Ensure at most one of auth_secret_ref and ssh_key_secret_ref is provided."""
        if self.auth_secret_ref and self.ssh_key_secret_ref:
            raise ValueError("Only one of auth_secret_ref or ssh_key_secret_ref may be set")
        validate_git_secret_ref(self.auth_secret_ref, "auth_secret_ref")
        validate_git_secret_ref(self.ssh_key_secret_ref, "ssh_key_secret_ref")
        _validate_git_repo_url(self.url, allow_insecure=self.allow_insecure_url)
        return self


class GitRepositoryUpdate(BaseModel):
    """Patch schema for updating a Git repository (all fields optional)."""

    name: DisplayName | None = Field(None)
    url: str | None = Field(None, max_length=1024)
    branch: str | None = Field(None, min_length=1, max_length=255)
    auth_secret_ref: SecretRef | None = Field(None, max_length=GIT_SECRET_REF_MAX_LENGTH)
    ssh_key_secret_ref: SecretRef | None = Field(None, max_length=GIT_SECRET_REF_MAX_LENGTH)
    sync_stale_seconds: int | None = Field(None, ge=0)
    allow_insecure_url: bool | None = Field(
        None, description="Per-repository opt-in for http:///private remotes (see create schema)"
    )

    @model_validator(mode="after")
    def validate_exclusive_auth(self) -> "GitRepositoryUpdate":
        """Ensure at most one auth ref is set and pre-validate a changed URL.

        Unlike :class:`GitRepositoryCreate`, URL validation is lenient here —
        the repository's stored allow-insecure opt-in is unknown at schema
        level, so the router re-validates with the effective flag.
        """
        # If both provided (even explicitly null vs value), reject
        if self.auth_secret_ref and self.ssh_key_secret_ref:
            raise ValueError("Only one of auth_secret_ref or ssh_key_secret_ref may be set")
        validate_git_secret_ref(self.auth_secret_ref, "auth_secret_ref")
        validate_git_secret_ref(self.ssh_key_secret_ref, "ssh_key_secret_ref")
        if self.url is not None:
            # The repository's stored opt-in is unknown at schema level; stay
            # lenient here — the router re-validates with the effective flag.
            _validate_git_repo_url(
                self.url,
                allow_insecure=True if self.allow_insecure_url is None else self.allow_insecure_url,
            )
        return self


class GitRepositoryRead(BaseModel):
    """Response schema for Git repository.

    Secret ref fields contain template expressions (e.g. ``{{ secret('vault://...') }}``),
    NOT resolved secret values. These are safe to return and needed for UI editing.
    A stored value that is not a reference is never returned: the field is
    ``None`` and the matching ``*_set`` flag stays true.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    url: str
    branch: str
    sync_stale_seconds: int
    allow_insecure_url: bool = Field(
        False, description="Per-repository opt-in for http:///private remotes"
    )
    auth_secret_ref: str | None = Field(None, description="Auth secret reference template")
    ssh_key_secret_ref: str | None = Field(None, description="SSH key secret reference template")
    auth_secret_ref_set: bool = Field(False, description="True when auth_secret_ref is set")
    ssh_key_secret_ref_set: bool = Field(False, description="True when ssh_key_secret_ref is set")
    last_connected_at: DateTimeUTC | None = None
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None = None
    created_by: str | None = None
    shared: bool = Field(
        False,
        description="True when this repository belongs to the designated shared "
        "organization rather than the active one (read-only).",
    )


class GitTestConnectionResult(BaseModel):
    """Outcome of probing a Git repository's credentials and branch."""

    ok: bool
    checked_branch: str
    head_sha: str | None = None
    message: str | None = None
    error_kind: (
        Literal[
            "auth",
            "network",
            "branch_not_found",
            "invalid_repo",
            "unknown",
        ]
        | None
    ) = None


class GitTreeEntry(BaseModel):
    """One file or directory in a Git repository listing."""

    name: str
    path: str
    type: Literal["file", "dir"]
    size_bytes: int | None = None


class GitTreeResponse(BaseModel):
    """Directory listing for one path on a repository branch."""

    repo_id: UUID
    branch: str
    head_sha: str
    path: str
    entries: list[GitTreeEntry]
    truncated: bool = Field(False)


class GitFileResponse(BaseModel):
    """Contents of a single file read from a repository branch."""

    repo_id: UUID
    branch: str
    head_sha: str
    path: str
    size_bytes: int
    encoding: Literal["utf-8", "base64"]
    content: str
    is_binary: bool


# ============================================================
# Git Sync Schemas (Phases 2–4)
# ============================================================


class FlowGitSection(BaseModel):
    """Nested git info section for flow detail/list responses."""

    git_repo_id: UUID | None = None
    git_repo_name: str | None = None
    git_path: str | None = None
    git_branch: str | None = None
    sync_mode: SyncMode | None = None
    auto_commit: bool = True
    last_synced_sha: str | None = None
    last_synced_at: DateTimeUTC | None = None
    sync_stale_seconds: int | None = Field(
        None, ge=0, description="Staleness threshold from linked repo"
    )


class FlowGitConfigUpdate(BaseModel):
    """Request schema for PATCH /flows/{id}/git."""

    git_repo_id: UUID | None = None
    git_path: str | None = None
    git_branch: str | None = Field(None, min_length=1)
    sync_mode: SyncMode | None = None
    auto_commit: bool | None = None


class FlowSyncFromGitRequest(BaseModel):
    """Request schema for POST /flows/{id}/sync-from-git."""

    conflict_policy: ConflictPolicy = Field(
        ConflictPolicy.REJECT_DIRTY, description="reject_dirty or force"
    )
    force: bool = Field(False, description="Shortcut for conflict_policy=force")
    trigger_source: str = Field("manual", description="manual, on_run, or scheduled")


class FlowSyncFromGitResponse(BaseModel):
    """Response schema for pull sync."""

    ok: bool
    flow_id: UUID
    git_repo_id: UUID
    git_branch: str
    git_path: str
    remote_head_sha: str
    previous_last_synced_sha: str | None = None
    synced_sha: str
    synced_at: DateTimeUTC
    changed: bool
    definition_changed: bool
    attachments_added: int = 0
    attachments_updated: int = 0
    attachments_deleted: int = 0
    auto_committed: bool = False
    new_flow_version: int | None = None
    history_id: UUID | None = None


class FlowSyncConflictDetail(BaseModel):
    """409 conflict detail for pull sync dirty draft."""

    detail: str
    flow_id: UUID
    last_synced_at: DateTimeUTC | None = None
    draft_updated_at: DateTimeUTC | None = None
    conflict_policy: str
    remote_head_sha: str | None = None


class GitRepositorySyncRequest(BaseModel):
    """Request schema for POST /git-repositories/{id}/sync."""

    conflict_policy: ConflictPolicy = Field(ConflictPolicy.REJECT_DIRTY)
    force: bool = Field(False)
    flow_ids: list[UUID] | None = None
    trigger_source: str = Field("manual")


class GitRepositorySyncSummary(BaseModel):
    """Per-outcome counts for a repository-wide sync."""

    total: int = 0
    succeeded: int = 0
    failed: int = 0
    conflicts: int = 0
    skipped: int = 0


class GitRepositorySyncResponse(BaseModel):
    """Response for repo-wide pull sync."""

    ok: bool
    git_repo_id: UUID
    results: list[FlowSyncFromGitResponse]
    summary: GitRepositorySyncSummary


class FlowPushToGitRequest(BaseModel):
    """Request schema for POST /flows/{id}/push-to-git."""

    force: bool = Field(False, description="Allow push even if stale remote")


class FlowPushToGitResponse(BaseModel):
    """Response for push-to-git."""

    ok: bool
    flow_id: UUID
    git_repo_id: UUID
    git_branch: str
    git_path: str
    base_sha: str | None = None
    remote_head_sha: str | None = None
    pushed_sha: str
    pushed_at: DateTimeUTC
    history_id: UUID


class GitPushStatus(BaseModel):
    """Push status returned in commit response."""

    mode: str = Field("none", description="none, sync, or async")
    status: Literal["skipped", "queued", "running", "succeeded", "failed", "conflict"] = Field(
        "skipped", description="Push operation status"
    )
    history_id: UUID | None = None
    message: str | None = None


class GitSyncHistoryItem(BaseModel):
    """Single sync history entry."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    git_repo_id: UUID
    flow_id: UUID | None = None
    operation: str
    status: str
    trigger_source: str
    requested_by: str | None = None
    git_branch: str
    git_path: str | None = None
    base_sha: str | None = None
    remote_head_sha: str | None = None
    result_sha: str | None = None
    started_at: DateTimeUTC | None = None
    finished_at: DateTimeUTC | None = None
    changes_json: dict = Field(default_factory=dict)
    error_message: str | None = None


# ============================================================
# Permissions Editor schemas
# ============================================================


# Permission override policy names allowed for admin overrides. ``disabled``
# is the kill switch: the route or action refuses every caller until a platform
# admin assigns a different policy.
PermissionPolicyName = Literal[
    "viewer",
    "auditor",
    "operator",
    "editor",
    "approver",
    "admin",
    "authenticated",
    "org_member",
    "org_admin",
    "disabled",
]


HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def _normalize_permission_method(v: object) -> str:
    if not isinstance(v, str):
        raise ValueError("method must be a string")
    method = v.upper()
    return "GET" if method == "HEAD" else method


def _validate_permission_path(v: str) -> str:
    if not v.startswith("/"):
        raise ValueError("Path must start with /")
    return v


class PermissionRow(BaseModel):
    """Single permission row in the merged permissions list.

    ``policy`` is the effective policy after overrides. ``source`` says where it
    came from: the action's default, an action-level override (the whole
    ``action`` was reallocated) or a route-level override pinned to this exact
    method + path. ``is_overridden`` is true only for the route-level case —
    that is the override the Routes editor can reset.

    ``yaml_default_policy`` is the action's registry default and
    ``inherited_policy`` is what the route currently receives from its action —
    the two differ exactly when an action override is in force. A route
    override makes ``policy`` differ from ``inherited_policy``.
    """

    model_config = ConfigDict(from_attributes=True)

    method: HttpMethod
    path: str
    action: str | None = None
    policy: str
    yaml_default_policy: str
    inherited_policy: str
    source: Literal["default", "action_override", "override"]
    is_overridden: bool
    editable: bool
    assignable_policies: list[str] = Field(
        default_factory=list,
        description=(
            "Policies this route accepts as an override; empty when it is not "
            "editable. Excludes what the route cannot take — a target-org "
            "policy without an {org_ref} parameter, or 'disabled' on a route "
            "the console needs to recover."
        ),
    )
    override_id: UUID | None = None
    updated_at: DateTimeUTC | None = None
    updated_by: str | None = None


class ActionRow(BaseModel):
    """One RBAC action (``resource:verb``) with its default and effective policy."""

    action: str
    resource: str
    verb: str
    description: str
    default_policy: str
    policy: str
    source: Literal["default", "override"]
    is_overridden: bool
    editable: bool
    assignable_policies: list[str] = Field(
        default_factory=list,
        description=(
            "Policies this action accepts as an override; empty when it is not "
            "editable. Excludes what the action cannot take — a target-org "
            "policy unless every one of its routes carries an {org_ref} "
            "parameter, or 'disabled' on an action the console needs to recover."
        ),
    )
    routes: list[str] = Field(default_factory=list, description='Routes as "METHOD path"')
    route_override_count: int = 0
    override_id: UUID | None = None
    updated_at: DateTimeUTC | None = None
    updated_by: str | None = None
    step_up_routes: list[str] = Field(
        default_factory=list,
        description=(
            'Routes (as "METHOD path") that ask for step-up authentication, a recent '
            "sign-in, as things stand: the registry's marks, or what the step-up "
            "override puts in their place."
        ),
    )
    step_up_default_routes: list[str] = Field(
        default_factory=list,
        description="Routes the registry marks for step-up authentication, before any override.",
    )
    step_up_override: bool | None = Field(
        default=None,
        description=(
            "The action's step-up override: true asks on every route that changes "
            "something (any method but GET and HEAD) and on the routes the registry "
            "marks, false asks on none, null leaves the registry's marks in force."
        ),
    )
    step_up_editable: bool = Field(
        default=False,
        description=(
            "Whether step-up authentication may be switched for this action. False "
            "where the policy signs nobody in, and for a pinned action."
        ),
    )
    step_up_updated_at: DateTimeUTC | None = None
    step_up_updated_by: str | None = None


class ActionsListResponse(BaseModel):
    """Response for listing all RBAC actions."""

    items: list[ActionRow]
    total: int
    override_count: int


ActionKey = Annotated[
    str, Field(min_length=3, max_length=100, pattern=r"^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$")
]


class ActionOverrideUpsertRequest(BaseModel):
    """Request to reallocate an action to a policy."""

    action: ActionKey
    policy: PermissionPolicyName


class ActionOverrideUpsertResponse(BaseModel):
    """Response after creating/updating an action override."""

    action: str
    policy: str
    previous_policy: str
    override_id: UUID
    updated_at: DateTimeUTC


class ActionOverrideDeleteRequest(BaseModel):
    """Request to delete an action override."""

    action: ActionKey


class ActionOverrideDeleteResponse(BaseModel):
    """Response after deleting an action override."""

    action: str
    reverted_to_policy: str | None = Field(
        ...,
        description=(
            "The action's default policy, now in effect again; null when the "
            "deleted row was an orphan of an action the registry no longer knows."
        ),
    )


class ActionStepUpUpsertRequest(BaseModel):
    """Request to switch step-up authentication for an action."""

    action: ActionKey
    required: bool = Field(
        ...,
        description=(
            "true: ask for a recent sign-in on every route of the action that changes "
            "something, and on the routes the registry marks. false: ask on none."
        ),
    )


class ActionStepUpResponse(BaseModel):
    """An action's step-up authentication after a change."""

    action: str
    step_up_override: bool | None = Field(
        ..., description="The override now stored; null after it was cleared."
    )
    step_up_routes: list[str] = Field(
        default_factory=list,
        description='Routes (as "METHOD path") that now ask for a recent sign-in.',
    )
    previous_step_up_routes: list[str] = Field(
        default_factory=list, description="Routes that asked before this change."
    )
    updated_at: DateTimeUTC | None = None


class ActionStepUpDeleteRequest(BaseModel):
    """Request to clear an action's step-up override."""

    action: ActionKey


class PermissionsListResponse(BaseModel):
    """Response for listing all permissions."""

    items: list[PermissionRow]
    total: int
    override_count: int


class CapabilityItem(BaseModel):
    """Whether the current caller may access one route, in their active org.

    Lets the UI derive permission-gating from the real RBAC decision instead of
    hardcoding role names: ``allowed`` is computed with the same predicates the
    middleware uses (effective org roles for org-scoped routes, realm roles for
    platform routes). ``policy`` is the route's required policy for messaging,
    and ``scope`` says which kind of role that policy names: an organization
    membership role on an ``org`` route, a platform-wide (identity provider)
    role on a ``platform`` route, where organization roles do not apply.
    """

    method: str
    path: str
    policy: str
    allowed: bool
    scope: Literal["org", "platform"]


class CapabilitiesResponse(BaseModel):
    """The current caller's per-route access, for UI permission gating."""

    items: list[CapabilityItem]


class VersionInfo(BaseModel):
    """Which Hegemony release, and which build of it, the API runs.

    ``commit`` and ``build_date`` come from the image build and read
    ``unknown`` when the API runs outside a published image.
    """

    version: str = Field(..., description="Release number, such as 1.4.2.")
    commit: str = Field(
        ...,
        description="Full Git commit the image was built from, or `unknown`.",
    )
    build_date: str = Field(
        ...,
        description="When the image was built, as an ISO 8601 UTC time, or `unknown`.",
    )


class PermissionOverrideUpsertRequest(BaseModel):
    """Request to create/update a permission override."""

    method: HttpMethod
    path: str = Field(..., max_length=500)
    policy: PermissionPolicyName

    _normalize_method = field_validator("method", mode="before")(_normalize_permission_method)
    _validate_path = field_validator("path")(_validate_permission_path)


class PermissionOverrideUpsertResponse(BaseModel):
    """Response after creating/updating a permission override."""

    method: HttpMethod
    path: str
    policy: str
    previous_policy: str
    override_id: UUID
    updated_at: DateTimeUTC


class PermissionOverrideDeleteRequest(BaseModel):
    """Request to delete a permission override."""

    method: HttpMethod
    path: str = Field(..., max_length=500)

    _normalize_method = field_validator("method", mode="before")(_normalize_permission_method)
    _validate_path = field_validator("path")(_validate_permission_path)


class PermissionOverrideDeleteResponse(BaseModel):
    """Response after deleting a permission override.

    ``reverted_to_policy`` is the policy the route falls back to: its action
    override when one is in force, otherwise the action's registry default.
    """

    method: HttpMethod
    path: str
    reverted_to_policy: str


# ============================================================
# Personal Access Tokens (PATs)
# ============================================================


PATScope = Literal["admin", "editor", "operator", "approver", "auditor", "viewer"]


class PersonalAccessTokenCreateRequest(BaseModel):
    """Request to create a Personal Access Token.

    The token is always owned by the authenticated caller; admins cannot mint
    tokens on behalf of other users.
    """

    name: DisplayName = Field(..., description="Human-friendly token name")
    org_id: UUID | None = Field(
        default=None,
        description=(
            "Organization to bind the token to. Bound tokens are locked to that org; "
            "omit for a platform token (platform admins only), where X-Org-Id selects "
            "the org per request. Non-platform-admin callers default to their active org."
        ),
    )
    scopes: list[PATScope] = Field(..., min_length=1, description="Roles granted to the token")
    expires_in_days: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Token lifetime in days. Omit to use the server default cap. "
            "Set explicitly to override; values above HEGEMONY_PAT_MAX_LIFETIME_DAYS are rejected."
        ),
    )


class PersonalAccessTokenItem(BaseModel):
    """Personal Access Token list/detail item (never includes the plaintext)."""

    id: UUID
    org_id: UUID | None
    user_username: str
    name: str
    display_prefix: str
    scopes: list[PATScope]
    expires_at: DateTimeUTC | None
    last_used_at: DateTimeUTC | None
    created_at: DateTimeUTC
    revoked_at: DateTimeUTC | None
    issued_by_username: str


class PersonalAccessTokenCreateResponse(PersonalAccessTokenItem):
    """Response returned only at creation — includes the one-time plaintext token."""

    token: str = Field(
        ...,
        description="Plaintext PAT — shown exactly once. Store securely; it cannot be recovered.",
    )


class PersonalAccessTokenListResponse(BaseModel):
    """List response for Personal Access Tokens."""

    items: list[PersonalAccessTokenItem]
    total: int


class PersonalAccessTokenRevokeResponse(BaseModel):
    """Response after revoking one or many PATs."""

    revoked: int = Field(..., ge=0, description="Number of tokens marked revoked by this call")


# ============================================================
# Organizations (Multi-Tenancy)
# ============================================================


# Safe as a secret-store path segment, immutable after creation (secret folders
# embed the slug).
ORG_SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,61}[a-z0-9]$"

#: Slugs an organization may not take: the platform registry's repository
#: paths start with these segments (``orgs/<slug>/…``, ``global/…``), so an
#: organization named like one would collide with, or shadow, that namespace.
RESERVED_ORG_SLUGS = frozenset({"orgs", "global", "cache", "mirror"})


def reject_reserved_org_slug(slug: str) -> str:
    """Refuse a slug the platform keeps for itself (see ``RESERVED_ORG_SLUGS``)."""
    if slug in RESERVED_ORG_SLUGS:
        raise ValueError(f"slug '{slug}' is reserved for the platform's own namespaces")
    return slug


OrgRole = Literal["admin", "editor", "operator", "approver", "auditor", "viewer"]


class OrganizationItem(BaseModel):
    """Organization list/detail item."""

    id: UUID
    slug: str
    name: str
    description: str | None
    is_active: bool
    is_shared: bool = Field(
        False,
        description="Designated shared org: while active, its resources are "
        "readable (read-only) from every other organization. At most one org "
        "carries the flag; changing it is platform-admin only.",
    )
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None
    member_count: int | None = Field(
        default=None, description="Number of memberships (included on list/detail reads)"
    )


class OrganizationCreateRequest(BaseModel):
    """Request to create an organization (platform admin only)."""

    slug: str = Field(
        ...,
        min_length=2,
        max_length=63,
        pattern=ORG_SLUG_PATTERN,
        description="URL- and secret-path-safe identifier; immutable after creation",
    )
    name: DisplayName = Field(...)
    description: str | None = Field(default=None, max_length=2000)
    is_shared: bool = Field(
        default=False,
        description="Designate this org as the shared org (platform admin "
        "only; at most one org may carry the flag)",
    )

    @field_validator("slug")
    @classmethod
    def _slug_not_reserved(cls, value: str) -> str:
        return reject_reserved_org_slug(value)


class OrganizationUpdateRequest(BaseModel):
    """Request to update an organization. The slug is immutable."""

    model_config = ConfigDict(extra="forbid")

    name: DisplayName | None = Field(default=None)
    description: str | None = Field(default=None, max_length=2000)
    is_active: bool | None = None
    is_shared: bool | None = Field(
        default=None,
        description="Designate or undesignate this org as the shared org "
        "(platform admin only; at most one org may carry the flag)",
    )


class OrganizationListResponse(BaseModel):
    """List response for organizations."""

    items: list[OrganizationItem]
    total: int


class OrgMemberItem(BaseModel):
    """Organization membership item (user + role)."""

    user_id: UUID
    sub: str
    username: str
    email: str | None
    role: OrgRole
    source: Literal["manual", "idp"] = "manual"
    created_at: DateTimeUTC


class OrgMemberListResponse(BaseModel):
    """List response for organization members."""

    items: list[OrgMemberItem]
    total: int


AccessReviewTokenStatus = Literal["active", "expired", "revoked"]


class AccessReviewMembership(BaseModel):
    """One organization a user belongs to, in an access review."""

    org_id: UUID
    org_slug: str
    org_name: str
    org_active: bool
    role: OrgRole
    source: Literal["manual", "idp"]
    granted_at: DateTimeUTC


class AccessReviewToken(BaseModel):
    """One personal access token, in an access review (never the token itself)."""

    id: UUID
    owner_username: str
    name: str
    display_prefix: str
    org_id: UUID | None = Field(description="Null for a platform token, bound to no organization")
    org_slug: str | None
    scopes: list[PATScope]
    status: AccessReviewTokenStatus
    created_at: DateTimeUTC
    expires_at: DateTimeUTC | None
    last_used_at: DateTimeUTC | None
    revoked_at: DateTimeUTC | None
    issued_by_username: str


class AccessReviewUser(BaseModel):
    """One user, with every organization role and token they hold."""

    id: UUID
    sub: str
    username: str
    email: str | None
    display_name: str | None
    is_active: bool
    created_at: DateTimeUTC
    last_login_at: DateTimeUTC | None = Field(
        description=(
            "The last request the user made after signing in (not with a token), "
            "recorded at most once a minute"
        )
    )
    memberships: list[AccessReviewMembership]
    tokens: list[AccessReviewToken] = Field(
        description="Tokens issued to this username; a username several users share lists them under each"
    )


class AccessReviewExport(BaseModel):
    """Every user, organization role and personal access token, for an access review."""

    generated_at: DateTimeUTC
    include_revoked: bool
    users: list[AccessReviewUser]
    tokens_without_user: list[AccessReviewToken] = Field(
        description="Tokens whose owner username matches no user"
    )


class OrgAddableUserItem(BaseModel):
    """A known user who is not yet a member of the organization."""

    user_id: UUID
    sub: str
    username: str
    email: str | None


class OrgAddableUsersResponse(BaseModel):
    """Users eligible to be added to an organization (picker source)."""

    items: list[OrgAddableUserItem]
    total: int


class OrgMemberAddRequest(BaseModel):
    """Request to add a member to an organization.

    Identify the user by exactly one of ``user_id``, ``sub``, ``username``,
    or ``email``. Adding by ``sub`` pre-provisions the local user row when
    the user has not logged in yet.
    """

    role: OrgRole = "viewer"
    user_id: UUID | None = None
    sub: str | None = Field(default=None, max_length=255)
    username: str | None = Field(default=None, max_length=255)
    email: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _exactly_one_identifier(self) -> "OrgMemberAddRequest":
        provided = [v for v in (self.user_id, self.sub, self.username, self.email) if v is not None]
        if len(provided) != 1:
            raise ValueError("Provide exactly one of user_id, sub, username, or email")
        return self


class OrgMemberUpdateRequest(BaseModel):
    """Request to change a member's role within an organization."""

    model_config = ConfigDict(extra="forbid")

    role: OrgRole


class OrganizationDeleteResponse(BaseModel):
    """Result of deleting an organization."""

    status: str
    id: str


class OrgMemberRemoveResponse(BaseModel):
    """Result of removing a member from an organization."""

    status: str
    org_id: str
    user_id: str


class OrgIdpMappingItem(BaseModel):
    """An IdP group-claim -> org role mapping."""

    id: UUID
    org_id: UUID
    claim: str
    value: str
    role: OrgRole
    is_active: bool
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None


class OrgIdpMappingListResponse(BaseModel):
    """List of IdP mappings for an organization."""

    items: list[OrgIdpMappingItem]
    total: int


class OrgIdpMappingCreateRequest(BaseModel):
    """Create an IdP group-claim -> org role mapping."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1, max_length=255, description="Claim value to match")
    role: OrgRole = "viewer"
    claim: str = Field(default="groups", max_length=100, description="Token claim to key off")
    is_active: bool = True


class OrgIdpMappingUpdateRequest(BaseModel):
    """Update an IdP mapping's role or active state."""

    model_config = ConfigDict(extra="forbid")

    role: OrgRole | None = None
    is_active: bool | None = None


class GitSyncHistoryListResponse(BaseModel):
    """Response for sync history endpoints."""

    items: list[GitSyncHistoryItem]


# ============================================================
# Error Response Schemas (for OpenAPI documentation)
# ============================================================


class ErrorDetail(BaseModel):
    """Standard error response format for API errors.

    Used to document 4xx and 5xx responses in OpenAPI.
    """

    detail: str = Field(..., description="Human-readable error message")


class ApprovalAlreadyDecidedDetail(BaseModel):
    """409 from the worker's approval update: the approval keeps its saved decision."""

    detail: str = Field(..., description="Human-readable error message")
    decision: dict[str, Any] | None = Field(
        None,
        description=(
            "The approval_decision signal for the saved decision, so a workflow that timed "
            "out without hearing it can still act on it"
        ),
    )


class LayoutConflictOwnerDetail(BaseModel):
    """Conflicting Configuration Exchange layout owner details."""

    owner_kind: str = Field(..., description="Conflicting owner kind")
    owner_id: UUID = Field(..., description="Conflicting owner ID")
    base_path: str = Field(..., description="Conflicting normalized layout path")


class LayoutOverlapDetail(BaseModel):
    """Structured detail for overlapping Configuration Exchange layout owners."""

    code: Literal["LAYOUT_OVERLAP"] = Field(
        "LAYOUT_OVERLAP",
        description="Stable machine-readable layout overlap error code",
    )
    message: str = Field(..., description="Human-readable error message")
    candidate_path: str = Field(..., description="Normalized candidate layout path")
    conflict: LayoutConflictOwnerDetail = Field(..., description="Conflicting owner")


class LayoutOverlapResponse(BaseModel):
    """409 response envelope for layout ownership overlap conflicts."""

    detail: LayoutOverlapDetail


class LayoutOperationInProgressDetail(BaseModel):
    """Structured detail for retryable layout ownership lock contention."""

    code: Literal["OPERATION_IN_PROGRESS"] = Field(
        "OPERATION_IN_PROGRESS",
        description="Stable machine-readable retryable operation-in-progress code",
    )
    message: str = Field(..., description="Human-readable error message")


class LayoutOperationInProgressResponse(BaseModel):
    """409 response envelope for retryable layout ownership contention."""

    detail: LayoutOperationInProgressDetail


class LayoutPathInvalidDetail(BaseModel):
    """Structured detail for invalid Configuration Exchange layout paths."""

    code: Literal["LAYOUT_PATH_INVALID"] = Field(
        "LAYOUT_PATH_INVALID",
        description="Stable machine-readable invalid-layout-path code",
    )
    message: str = Field(..., description="Human-readable error message")


class LayoutPathInvalidResponse(BaseModel):
    """400 response envelope for invalid Configuration Exchange layout paths."""

    detail: LayoutPathInvalidDetail


class ConflictDetail(BaseModel):
    """Standard conflict response format for 409 API errors."""

    detail: str = Field(..., description="Conflict reason")


class WebhookDuplicateResponse(BaseModel):
    """Webhook duplicate response format for idempotent 409 trigger responses."""

    detail: str = Field(..., description="Conflict reason")
    delivery_id: UUID = Field(..., description="Existing delivery ID for duplicate request")
    run_id: UUID | None = Field(
        default=None,
        description="Representative run ID from the original delivery, if available",
    )


# OpenAPI responses for auth errors (reusable across routers)
AUTH_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {
        "description": "Unauthorized - Missing or invalid authentication token",
        "model": ErrorDetail,
    },
    403: {
        "description": "Forbidden - Insufficient permissions for this operation",
        "model": ErrorDetail,
    },
}


class DeleteResponse(BaseModel):
    """Standard response for delete operations."""

    status: str = Field(..., description="Operation status (e.g., 'deleted')")
    id: UUID = Field(..., description="ID of the deleted resource")


class BulkResourceActionRequest(BaseModel):
    """Request schema for applying one resource action to multiple records."""

    ids: list[UUID] = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Resource IDs to process (max 100 per request).",
    )

    @field_validator("ids")
    @classmethod
    def validate_unique_ids(cls, ids: list[UUID]) -> list[UUID]:
        """Reject duplicate IDs so per-item results are unambiguous."""
        if len(ids) != len(set(ids)):
            raise ValueError("Resource IDs must be unique")
        return ids


class BulkResourceActionResult(BaseModel):
    """Per-record result for a bulk resource action."""

    id: UUID
    name: str | None = Field(None, description="Resource name, when the record was found.")
    status: Literal["deleted", "restored", "permanently_deleted", "error"]
    status_code: int | None = Field(None, description="HTTP status represented by an error result.")
    detail: str | None = Field(None, description="Human-readable error detail for failed items.")


class BulkResourceActionResponse(BaseModel):
    """Response schema for bulk resource actions with partial success."""

    total: int = Field(..., description="Number of requested resource IDs.")
    succeeded: int = Field(..., description="Number of records successfully processed.")
    failed: int = Field(..., description="Number of records that failed processing.")
    results: list[BulkResourceActionResult]


# ============================================================
# Environment-variable discovery (names only, never values)
# ============================================================
EnvScopeLiteral = Literal["api", "worker", "both"]


class EnvironmentVariableEntry(BaseModel):
    """A single environment variable name visible to one or more processes.

    Names only; values are intentionally never exposed.
    """

    name: str = Field(..., description="Environment variable name")
    scope: EnvScopeLiteral = Field(..., description="Process scope: 'api', 'worker', or 'both'")


class WorkerEnvironmentReport(BaseModel):
    """Per-worker view of reported env var names (no values)."""

    worker_id: str = Field(..., description="Stable per-process worker identifier")
    keys: list[str] = Field(..., description="Sorted env var names (may be empty)")


class EnvironmentVariablesAdminResponse(BaseModel):
    """Admin view of all discovered env var names across processes."""

    api_keys: list[str] = Field(..., description="Sorted env var names visible to the API process")
    workers: list[WorkerEnvironmentReport] = Field(
        ..., description="Per-worker reports of env var names"
    )
    merged: list[EnvironmentVariableEntry] = Field(
        ..., description="Union of all names tagged with scope"
    )


# ============================================================
# Platform configuration (every setting, secrets masked)
# ============================================================
PlatformSettingSourceLiteral = Literal["environment", "env_file", "default", "database"]
PlatformSettingValue = bool | int | float | str | None


class PlatformSettingRead(BaseModel):
    """One platform setting as the API process runs with it.

    A secret's value and default are always null; only ``is_set`` says whether
    it has a value. There is no way to reveal a secret through the API.
    """

    key: str = Field(..., description="Setting name, as in the Settings model")
    env_var: str = Field(..., description="Environment variable that sets it")
    env_var_aliases: list[str] = Field(
        default_factory=list, description="Older environment variable names it still reads"
    )
    type: str = Field(..., description="Value type, with its validation bounds")
    description: str = Field("", description="What the setting does")
    value: PlatformSettingValue = Field(
        None,
        description=(
            "Value in effect in the API process; null for a secret. Passwords inside "
            "URLs are replaced by ***."
        ),
    )
    default: PlatformSettingValue = Field(None, description="Built-in default; null for a secret")
    is_set: bool = Field(..., description="Whether the value is non-empty")
    differs_from_default: bool = Field(
        ...,
        description=(
            "Whether the value differs from the built-in default; compared before "
            "masking, so it is also given for a secret"
        ),
    )
    source: PlatformSettingSourceLiteral = Field(
        ...,
        description=(
            "Where the value comes from: a value a platform admin stored in the UI "
            "(database), an environment variable, the .env file, or the built-in default"
        ),
    )
    source_env_var: str | None = Field(
        None, description="The environment variable the value was read from, when it was"
    )
    secret: bool = Field(..., description="Value is masked and can never be shown")
    editable: bool = Field(
        ..., description="Whether a platform admin will be able to change it from the UI"
    )
    env_only_reason: str | None = Field(
        None, description="Why it can only be set in the environment, when it can"
    )
    security_sensitive: bool = Field(
        ..., description="Changing it moves a security boundary; the UI warns first"
    )
    restart_required: bool = Field(
        False,
        description=(
            "Editable, but read once when a process starts: a change applies after "
            "the processes restart"
        ),
    )
    environment_value: PlatformSettingValue = Field(
        None,
        description=(
            "For a value stored in the UI: what the environment or the default would "
            "give without it; null otherwise and for a secret"
        ),
    )
    stored_value: PlatformSettingValue = Field(
        None, description="The value stored in the UI, when one is; null otherwise and for a secret"
    )
    pending_restart: bool = Field(
        False,
        description=(
            "A stored value for a restart_required setting that the running process "
            "does not use yet: it applies after a restart"
        ),
    )
    updated_at: datetime | None = Field(None, description="When the stored value was last changed")
    updated_by: str | None = Field(None, description="Who last changed the stored value")


class PlatformSettingGroup(BaseModel):
    """A section of related platform settings."""

    id: str = Field(..., description="Stable section id; extension:<id> for an extension")
    title: str = Field(..., description="Section title")
    settings: list[PlatformSettingRead]
    note: str | None = Field(
        None, description="Why the section lists fewer settings than it has, when it does"
    )


class PlatformConfigurationResponse(BaseModel):
    """Every platform setting, by section, as the API process runs with them."""

    groups: list[PlatformSettingGroup]
    overrides_fingerprint: str = Field(
        "", description="Hash of the stored values this API process has in force"
    )


class PlatformSettingUpdate(BaseModel):
    """A new value for one editable platform setting, stored in the database."""

    value: PlatformSettingValue = Field(
        ..., description="The value; validated with every other setting before it is stored"
    )


class PlatformSettingProblem(BaseModel):
    """Why a value was refused."""

    detail: str
    problems: dict[str, str] = Field(default_factory=dict, description="Reason per setting")


class PlatformConfigurationExportEntry(BaseModel):
    """One setting in an export file."""

    key: str
    section: str
    env_var: str
    value: PlatformSettingValue = Field(
        None, description="Null for a secret, which is never exported"
    )
    secret: bool
    is_set: bool
    source: PlatformSettingSourceLiteral
    editable: bool
    importable: bool = Field(..., description="Whether an import may set it (editable, not secret)")


class PlatformConfigurationExport(BaseModel):
    """Every platform setting, for a file. Secrets are never included."""

    format: str
    format_version: int
    platform_version: str
    exported_at: datetime
    exported_by: str | None = None
    settings: list[PlatformConfigurationExportEntry]


class PlatformSettingsOverridesInternal(BaseModel):
    """The stored platform settings, for workers and the scheduler to apply."""

    overrides: dict[str, PlatformSettingValue]
    fingerprint: str


class WorkerInfo(BaseModel):
    """Public view of a registered Temporal worker (from heartbeat registry)."""

    worker_id: str = Field(..., description="Stable worker identifier")
    host_task_queue: str = Field(..., description="Per-worker host task queue")
    capabilities: list[str] = Field(
        default_factory=list, description="Capability tokens (e.g. ['container'])"
    )
    assigned_runs: int = Field(0, description="Runs currently pinned to this worker")
    last_seen_at: datetime = Field(..., description="Timestamp of the most recent heartbeat")
    stale: bool = Field(
        ..., description="True when the last heartbeat is older than the stale threshold"
    )
    version: str | None = Field(
        None, description="Release number the worker reported; null when it reported none"
    )
    build_commit: str | None = Field(
        None, description="Commit the worker's image was built from; null when not reported"
    )
    build_matches: bool | None = Field(
        None,
        description=(
            "True when the worker runs the same build as the API (same release, and the "
            "same commit where both know theirs), false when it runs another, null when "
            "the worker reported no build"
        ),
    )
    missing_handlers: list[str] | None = Field(
        None,
        description=(
            "Step handlers the API offers that the worker does not carry; a step using "
            "one fails on this worker. Empty when it carries them all, null when the "
            "worker reported no handlers"
        ),
    )
    in_step: bool = Field(
        False,
        description="True only when the build matches and no handler is missing",
    )


# ============================================================
# Secret schemas (backend-stored secrets)
# ============================================================


class SecretCreate(BaseModel):
    """Request schema for creating a secret.

    The 'values' dict contains key-value pairs that will be stored in the configured backend.
    Values are NEVER returned in API responses.

    With 'claim_existing', an unmanaged path already present in the backend (see
    GET /secrets/discovered) is registered as a managed secret instead: nothing is
    written, so 'values' must be empty and 'folder' names the existing path.
    """

    name: DisplayName = Field(..., description="Secret name (unique within org)")
    description: str | None = Field(None, description="Optional description")
    backend_id: UUID | None = Field(
        None, description="Backend ID (uses default backend if not provided)"
    )
    folder: str | None = Field(
        None,
        max_length=500,
        description="Backend path/folder (auto-generated from name if not provided)",
    )
    values: dict[str, str] = Field(
        default_factory=dict,
        description="Key-value pairs to store (keys are used in references). "
        "Required unless claim_existing is set.",
    )
    claim_existing: bool = Field(
        False,
        description="Register an existing backend path as a managed secret without "
        "writing values; requires folder, forbids values.",
    )

    @field_validator("values")
    @classmethod
    def validate_values(cls, v: dict[str, str]) -> dict[str, str]:
        """Validate that keys are valid identifiers and values are non-empty."""
        import re

        key_pattern = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")
        for key, value in v.items():
            if not key_pattern.match(key):
                raise ValueError(
                    f"Key '{key}' is invalid. Keys must start with a letter and contain only letters, numbers, and underscores."
                )
            if not value:
                raise ValueError(f"Value for key '{key}' cannot be empty.")
        return v

    @model_validator(mode="after")
    def validate_claim_or_values(self) -> "SecretCreate":
        """Normal creates write values; claims point at an existing folder and write nothing."""
        if self.claim_existing:
            if not self.folder:
                raise ValueError("folder is required when claiming an existing secret")
            if self.values:
                raise ValueError("values must be empty when claiming an existing secret")
        elif not self.values:
            raise ValueError("values must contain at least one key-value pair")
        return self


class SecretUpdate(BaseModel):
    """Request schema for updating a secret.

    If 'values' is provided, the secret will be updated in the backend.
    Existing keys not in the update will be preserved; use 'delete_keys' to
    remove keys from the backend data.
    """

    name: DisplayName | None = Field(None, description="Secret name")
    description: str | None = Field(None, description="Description")
    values: dict[str, str] | None = Field(
        None, description="Key-value pairs to update/add (merges with existing)"
    )
    delete_keys: list[str] | None = Field(
        None,
        description="Keys to remove from the secret's backend data. A key may not "
        "appear in both 'values' and 'delete_keys', and a secret must keep at "
        "least one key (delete the secret instead).",
    )

    @field_validator("values")
    @classmethod
    def validate_values(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        """Validate that keys are valid identifiers and values are non-empty."""
        if v is None:
            return v
        import re

        key_pattern = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")
        for key, value in v.items():
            if not key_pattern.match(key):
                raise ValueError(
                    f"Key '{key}' is invalid. Keys must start with a letter and contain only letters, numbers, and underscores."
                )
            if not value:
                raise ValueError(f"Value for key '{key}' cannot be empty.")
        return v

    @field_validator("delete_keys")
    @classmethod
    def validate_delete_keys(cls, v: list[str] | None) -> list[str] | None:
        """Reject blank or duplicated key names."""
        if v is None:
            return v
        seen: set[str] = set()
        for key in v:
            if not key or not key.strip():
                raise ValueError("delete_keys entries must be non-empty key names")
            if key in seen:
                raise ValueError(f"Key '{key}' appears more than once in delete_keys")
            seen.add(key)
        return v

    @model_validator(mode="after")
    def validate_values_delete_disjoint(self) -> "SecretUpdate":
        """A key cannot be both written and deleted in the same request."""
        overlap = set(self.values or {}) & set(self.delete_keys or [])
        if overlap:
            raise ValueError(
                f"Keys cannot appear in both values and delete_keys: {', '.join(sorted(overlap))}"
            )
        return self


class SecretRead(BaseModel):
    """Response schema for a secret.

    Note: The 'values' field contains only the KEYS, not the actual values.
    Secret values are stored in the backend, not in the database.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    org_id: UUID | None = None
    name: str
    description: str | None = None
    backend_id: UUID | None = None
    backend_scheme: str | None = Field(
        None,
        description="Reference scheme used in secret refs (e.g., 'vault' for {{ secret('vault://path/key') }}).",
    )
    folder: str
    claimed: bool = Field(
        False,
        description="True when the secret was claimed from pre-existing backend data; "
        "deleting it removes only Hegemony metadata, never the backend data.",
    )
    keys: list[str] = Field(default_factory=list, description="List of keys stored in this secret")
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None = None
    last_rotated_at: DateTimeUTC | None = None
    created_by: str | None = None
    updated_by: str | None = None
    shared: bool = Field(
        False,
        description="True when this secret belongs to the designated shared "
        "organization rather than the active one (read-only).",
    )


class SecretSummary(BaseModel):
    """Minimal secret info for selection UIs."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    backend_id: UUID | None = None
    backend_scheme: str | None = Field(
        None,
        description="Reference scheme used in secret refs.",
    )


class DiscoveredSecretItem(BaseModel):
    """A secret found in a backend's store that Hegemony did not create.

    Discovered by walking listable backends; only paths are enumerated, values are
    never read. Such secrets can be referenced from templates but have no Hegemony
    metadata (no id, name, or audit trail).
    """

    backend_id: UUID
    backend_tag: str
    backend_scheme: str
    folder: str


class DiscoveredSecretsResponse(BaseModel):
    """Secrets found by scanning a configured backend."""

    items: list[DiscoveredSecretItem]


# ============================================================
# Secret Backend schemas (DB-backed configuration)
# ============================================================


class SecretBackendCreate(BaseModel):
    """Request schema for creating a secrets backend."""

    tag: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="Unique identifier (lowercase, alphanumeric, underscores)",
    )
    scheme: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="Reference scheme used in secret refs",
    )
    name: DisplayName = Field(..., description="Human-readable name")
    type: str = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Backend type (e.g., 'vault_kv2')",
    )
    schema_type: str | None = Field(None, max_length=50, description="Schema for UI forms")
    is_default: bool = Field(False, description="Set as default backend for new secrets")
    read_only: bool = Field(
        False,
        description="Reject secret create/update/delete against this backend (read/list stay allowed)",
    )
    config: dict[str, Any] = Field(
        default_factory=dict,
        description="Backend configuration. Sensitive fields must use placeholder syntax, e.g. {{ env('VAR_NAME') }} or {{ file('FILENAME') }}.",
    )
    description: str | None = Field(None, description="Optional description")


class SecretBackendUpdate(BaseModel):
    """Request schema for updating a secrets backend."""

    scheme: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z][a-z0-9_]*$",
    )
    name: DisplayName | None = Field(None)
    schema_type: str | None = Field(None, max_length=50)
    is_default: bool | None = Field(None)
    enabled: bool | None = Field(
        None,
        description="Enable/disable the backend. Disabled backends are skipped for secret "
        "resolution and rejected for secret CRUD; disabling is refused while another "
        "backend's config references this backend's scheme.",
    )
    read_only: bool | None = Field(None)
    config: dict[str, Any] | None = Field(None)
    description: str | None = Field(None)


_LAST_TESTED_AT = (
    "When the connection was last tested, in the background or by hand; null when it was "
    "not tested since its settings last changed"
)
_LAST_TEST_OK = "Whether the last connection test passed; null when there is none"
_SECRET_TEST_ERROR = (
    "Why the last connection test failed; null for a caller who may not test the backend"
)


class SecretBackendRead(BaseModel):
    """Response schema for a secrets backend."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tag: str
    scheme: str
    name: str
    type: str
    schema_type: str | None = None
    is_default: bool = False
    enabled: bool = True
    read_only: bool = False
    config: dict[str, Any] = Field(default_factory=dict)
    description: str | None = None
    last_tested_at: DateTimeUTC | None = Field(None, description=_LAST_TESTED_AT)
    last_test_ok: bool | None = Field(None, description=_LAST_TEST_OK)
    last_test_error: str | None = Field(None, description=_SECRET_TEST_ERROR)
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None = None
    created_by: str | None = None
    updated_by: str | None = None


class SecretBackendTestResponse(BaseModel):
    """Outcome of a backend connectivity self-test.

    Always returned with HTTP 200 so the UI renders pass/fail uniformly; only an
    unknown or disabled backend is an HTTP error.
    """

    success: bool
    message: str | None = Field(
        None, description="Failure detail from the backend; None on success."
    )


class SecretBackendInfo(BaseModel):
    """Summary info for backend selection dropdowns."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tag: str = Field(..., description="Backend identifier (used in API calls)")
    scheme: str = Field(..., description="Reference scheme used in secret refs")
    name: str = Field(..., description="Human-readable backend name")
    type: str = Field(..., description="Backend type (e.g., 'vault_kv2')")
    schema_type: str | None = Field(None, description="Schema type for UI form generation")
    is_default: bool = Field(False, description="Whether this is the default backend")
    enabled: bool = Field(True, description="Whether the backend is enabled")
    read_only: bool = Field(False, description="Whether secret writes to this backend are rejected")
    last_tested_at: DateTimeUTC | None = Field(None, description=_LAST_TESTED_AT)
    last_test_ok: bool | None = Field(None, description=_LAST_TEST_OK)
    last_test_error: str | None = Field(None, description=_SECRET_TEST_ERROR)


# ============================================================
# Variable schemas (DB-backed cleartext variables)
# ============================================================


def _is_supported_variable_value(value: Any) -> bool:
    """Return True when value is a supported variable payload type.

    Supported types:
    - string, int, bool, float
    - list of supported values
    - dict with string keys and supported values
    """
    if isinstance(value, (str, int, bool, float)):
        return True
    if isinstance(value, list):
        return all(_is_supported_variable_value(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(k, str) and _is_supported_variable_value(val) for k, val in value.items()
        )
    return False


class VariableCreate(BaseModel):
    """Request schema for creating a global variable."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Variable name (letters, digits, underscore; cannot start with digit)",
    )
    value: Any = Field(
        ...,
        description="Variable value (supports string/int/bool/float/list/dict; stored in DB cleartext)",
    )
    description: str | None = Field(None, description="Optional description")

    @field_validator("value")
    @classmethod
    def validate_value_type(cls, v: Any) -> Any:
        """Reject unsupported payload types and values using ``env()``/``file()``."""
        if not _is_supported_variable_value(v):
            raise ValueError(
                "Variable value must be string, int, bool, float, list, or dict with string keys"
            )
        return reject_env_file_refs(v, "value")


class VariableUpdate(BaseModel):
    """Request schema for updating a global variable."""

    value: Any | None = Field(
        None,
        description=(
            "Variable value. Accepts non-null JSON types (string, number, object, array, boolean)."
        ),
    )
    description: str | None = Field(None, description="Optional description")

    @field_validator("value")
    @classmethod
    def validate_value_type(cls, v: Any | None) -> Any | None:
        """Reject unsupported payload types and ``env()``/``file()``; ``None`` (omitted) passes."""
        if v is None:
            return v

        if not _is_supported_variable_value(v):
            raise ValueError(
                "Variable value must be string, int, bool, float, list, or dict with string keys"
            )
        return reject_env_file_refs(v, "value")


class VariableRead(BaseModel):
    """Response schema for a global variable."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    org_id: UUID | None = None
    name: str
    value: Any
    description: str | None = None
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None = None
    created_by: str | None = None
    updated_by: str | None = None
    deleted_at: DateTimeUTC | None = Field(
        None,
        description="Soft-delete timestamp (null for active variables)",
    )
    deleted_by: str | None = Field(
        None,
        description="Identifier of the user who soft-deleted the resource (null for active variables)",
    )
    shared: bool = Field(
        False,
        description="True when this variable belongs to the designated shared "
        "organization rather than the active one (read-only).",
    )


# ============================================================
# Site schemas
# ============================================================
class SiteCreate(BaseModel):
    """Request schema for creating a site."""

    name: DisplayName = Field(..., description="Site name")
    description: str | None = Field(None, description="Site description")
    location: str | None = Field(None, description="Location (address or JSON lat/long)")
    tags: dict[str, Any] = Field(default_factory=dict, description="Site tags (key=value)")
    parent_id: UUID | None = Field(None, description="Parent site ID for hierarchy")


class SiteUpdate(BaseModel):
    """Request schema for updating a site."""

    name: DisplayName | None = Field(None, description="Site name")
    description: str | None = Field(None, description="Site description")
    location: str | None = Field(None, description="Location")
    tags: dict[str, Any] | None = Field(None, description="Site tags")
    parent_id: UUID | None = Field(None, description="Parent site ID (set to null for root)")


class Site(BaseModel):
    """Response schema for a site."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    provider_id: str = "local"
    external_id: str | None = None
    display_name: str | None = None
    name: str
    description: str | None
    location: str | None
    tags: dict[str, Any]
    descriptive: dict[str, Any] = Field(default_factory=dict)
    parent_id: UUID | None
    created_at: datetime
    updated_at: datetime | None = None
    created_by: str | None = None
    updated_by: str | None = None
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    sync_status: Literal["active", "stale"] = "active"
    last_seen_at: datetime | None = None
    source_object_id: UUID | None = Field(
        None,
        description="The stored inventory object this site was projected from, if any.",
    )
    source_object_type: str | None = Field(
        None,
        description="That object's type. Set on the single-site read only.",
    )
    shared: bool = Field(
        False,
        description="True when this site belongs to the designated shared "
        "organization rather than the active one (read-only).",
    )


class SiteTreeNode(BaseModel):
    """Site with nested children for tree view."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    provider_id: str = "local"
    external_id: str | None = None
    display_name: str | None = None
    name: str
    description: str | None
    location: str | None
    tags: dict[str, Any]
    descriptive: dict[str, Any] = Field(default_factory=dict)
    parent_id: UUID | None
    created_at: datetime
    updated_at: datetime | None = None
    deleted_at: datetime | None = None
    sync_status: Literal["active", "stale"] = "active"
    last_seen_at: datetime | None = None
    children: list["SiteTreeNode"] = Field(default_factory=list)
    device_count: int = Field(0, description="Number of devices at this site")
    shared: bool = Field(
        False,
        description="True when this site belongs to the designated shared "
        "organization rather than the active one (read-only).",
    )


# ============================================================
# Device schemas
# ============================================================
class TagFilters(RootModel[dict[str, str]]):
    """Search tag filters (devices, files) keyed by tag name."""

    model_config = ConfigDict(
        json_schema_extra={
            "description": "Tag filters keyed by tag name, for example {'role': 'core'}.",
        }
    )


class DeviceCreate(BaseModel):
    """Request schema for creating a device."""

    model_config = ConfigDict(extra="forbid")

    attributes: DeviceAttributes = Field(default_factory=dict)

    name: DisplayName = Field(..., description="Device name")
    hostname: str | None = Field(None, max_length=255, description="Device hostname")
    mgmt_host: str = Field(..., min_length=1, max_length=255, description="Management hostname/IP")
    mgmt_port: int = Field(DEFAULT_DEVICE_MGMT_PORT, ge=1, le=65535, description="Management port")
    mgmt_ips: list[str] = Field(default_factory=list, description="Additional management IPs")
    platform: str = Field(
        DEFAULT_DEVICE_PLATFORM, min_length=1, max_length=100, description="Device platform"
    )
    site_id: UUID | None = Field(None, description="Site ID")
    access_config: dict[str, Any] = Field(
        default_factory=dict,
        description="Transport/vendor-scoped access references, e.g. ssh.username_ref and enable.password_ref",
    )
    tags: dict[str, Any] = Field(default_factory=dict, description="Device tags (key=value)")

    @field_validator("platform", mode="before")
    @classmethod
    def normalize_platform(cls, value: object) -> object:
        """Strip surrounding whitespace from string platform values."""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("access_config")
    @classmethod
    def reject_platform_helpers(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Device credentials are org content: ``env()``/``file()`` are refused."""
        reject_non_boolean_legacy_ssh(value, "access_config")
        reject_invalid_winrm(value, "access_config")
        reject_invalid_gnmi(value, "access_config")
        return reject_env_file_refs(value, "access_config")


class DeviceOverlayUpdate(BaseModel):
    """The operator-owned columns beside a provider-sourced device's own data.

    Provider truth stays read-only; this is the one write such a device accepts.
    A field left out is left alone; ``null`` clears it.
    """

    model_config = ConfigDict(extra="forbid")

    tags_local: dict[str, str] | None = Field(
        None,
        description="Local tag overlay. It wins over the provider's tags key by key and a "
        "provider sync never writes it. null clears it. Refused on a local device, whose "
        "tags are edited with PUT /devices/{device_id}.",
    )
    maintenance_state_override: Literal["active", "maintenance", "disabled"] | None = Field(
        None,
        description="Local lifecycle state. While set it is the effective maintenance_state "
        "and the provider sync leaves the state alone; null clears it, which puts the "
        "provider's last reported state back at once.",
    )


class DeviceUpdate(BaseModel):
    """Request schema for updating a device."""

    model_config = ConfigDict(extra="forbid")

    attributes: DeviceAttributes = Field(default_factory=dict)

    name: DisplayName | None = Field(None, description="Device name")
    hostname: str | None = Field(None, max_length=255, description="Device hostname")
    mgmt_host: str | None = Field(
        None, min_length=1, max_length=255, description="Management hostname/IP"
    )
    mgmt_port: int | None = Field(None, ge=1, le=65535, description="Management port")
    mgmt_ips: list[str] | None = Field(None, description="Additional management IPs")
    platform: str | None = Field(None, min_length=1, max_length=100, description="Device platform")
    site_id: UUID | None = Field(None, description="Site ID (set to null to remove)")
    access_config: dict[str, Any] | None = Field(
        None,
        description="Transport/vendor-scoped access references, e.g. ssh.username_ref and enable.password_ref",
    )
    tags: dict[str, Any] | None = Field(None, description="Device tags")

    @field_validator("platform", mode="before")
    @classmethod
    def normalize_platform(cls, value: object) -> object:
        """Strip surrounding whitespace from string platform values."""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("access_config")
    @classmethod
    def reject_platform_helpers(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """Device credentials are org content: ``env()``/``file()`` are refused."""
        reject_non_boolean_legacy_ssh(value, "access_config")
        reject_invalid_winrm(value, "access_config")
        reject_invalid_gnmi(value, "access_config")
        return reject_env_file_refs(value, "access_config")


class Device(BaseModel):
    """Response schema for a device."""

    model_config = ConfigDict(from_attributes=True)

    attributes: dict[str, Any] = Field(default_factory=dict)
    relationships: list[dict[str, Any]] = Field(default_factory=list)
    source_object_id: UUID | None = None
    source_object_type: str | None = None

    id: UUID
    provider_id: str = "local"
    external_id: str | None = None
    display_name: str | None = None
    maintenance_state: str = "active"
    maintenance_state_override: str | None = Field(
        None,
        description="The operator's lifecycle state, when one is set locally. While set it "
        "is the effective maintenance_state and a provider sync leaves the state alone; "
        "the provider's own opinion is kept in descriptive.provider_maintenance_state.",
    )
    name: str
    hostname: str | None = None
    mgmt_host: str
    mgmt_port: int
    mgmt_ips: list[str] = Field(default_factory=list)
    platform: str
    site_id: UUID | None = None
    access_config: dict[str, Any] = Field(default_factory=dict)
    tags: dict[str, Any]
    tags_local: dict[str, Any] = Field(default_factory=dict)
    descriptive: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime | None = None
    created_by: str | None = None
    updated_by: str | None = None
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    sync_status: Literal["active", "stale"] = "active"
    last_seen_at: datetime | None = None
    shared: bool = Field(
        False,
        description="True when this device belongs to the designated shared "
        "organization rather than the active one (read-only, targetable).",
    )

    @classmethod
    def from_device(cls, device: Any) -> "Device":
        """Create response from Device model."""
        # Lazy import: schemas is a leaf module the ORM layer imports.
        from .tenancy_orm import is_shared_org_row as _is_shared_org_row

        tags_local = getattr(device, "tags_local", None)
        if tags_local is None:
            tags_local = {}

        from .services.inventory.device_data import device_inventory_data

        return cls(
            **device_inventory_data(device),
            id=device.id,
            provider_id=getattr(device, "provider_id", "local"),
            external_id=getattr(device, "external_id", None),
            display_name=getattr(device, "display_name", None),
            maintenance_state=getattr(
                getattr(device, "maintenance_state", "active"),
                "value",
                getattr(device, "maintenance_state", "active"),
            ),
            maintenance_state_override=getattr(device, "maintenance_state_override", None),
            name=device.name,
            hostname=getattr(device, "hostname", None),
            mgmt_host=device.mgmt_host,
            mgmt_port=device.mgmt_port,
            mgmt_ips=getattr(device, "mgmt_ips", []) or [],
            platform=str(
                getattr(device.platform, "value", device.platform) or DEFAULT_DEVICE_PLATFORM
            ),
            site_id=getattr(device, "site_id", None),
            access_config=getattr(device, "access_config", None) or {},
            tags=device.tags,
            tags_local=tags_local,
            descriptive=getattr(device, "descriptive", None) or {},
            created_at=device.created_at,
            updated_at=getattr(device, "updated_at", None),
            created_by=getattr(device, "created_by", None),
            updated_by=getattr(device, "updated_by", None),
            deleted_at=getattr(device, "deleted_at", None),
            deleted_by=getattr(device, "deleted_by", None),
            sync_status=getattr(device, "sync_status", "active") or "active",
            last_seen_at=getattr(device, "last_seen_at", None),
            shared=_is_shared_org_row(device),
        )


class DeviceListResponse(BaseModel):
    """Paginated response schema for searchable device lists."""

    items: list[Device]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    per_page: int = Field(ge=1, le=500)
    total_pages: int = Field(ge=0)


class DeviceSelectionResponse(BaseModel):
    """Response schema for selecting all device IDs matching a filter."""

    ids: list[UUID]
    total: int = Field(ge=0, description="Total devices matching the filter")
    returned: int = Field(ge=0, description="Number of device IDs returned")
    truncated: bool = Field(
        False,
        description="Whether more matching devices exist beyond the requested limit",
    )


# ============================================================
# Flow Engine Schemas
# ============================================================


# ----------------------
# Target Selectors
# ----------------------
class RoleTargetSelector(BaseModel):
    """Selector for role-based targeting (resolved at run time)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["role"]
    role: str = Field(..., description="Role name: primary, hsrp_peer, vpc_peer, etc.")


class IpTargetSelector(BaseModel):
    """Selector for direct IP targeting."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["ip"]
    addresses: list[str] = Field(..., min_length=1, description="Target IP addresses")

    @field_validator("addresses")
    @classmethod
    def validate_addresses(cls, addresses: list[str]) -> list[str]:
        """Reject unparsable IP addresses and strip surrounding whitespace."""
        normalized: list[str] = []
        for address in addresses:
            value = address.strip()
            try:
                ipaddress.ip_address(value)
            except ValueError as exc:
                raise ValueError(f"Invalid IP address: {address}") from exc
            normalized.append(value)
        return normalized


class RoleMemberTargetSelector(BaseModel):
    """Selector for some devices of a role, chosen when the step runs.

    ``device`` is rendered on the worker just before the step runs, with the
    step's template context (``{{ loop.item }}``, ``{{ run.vars.X }}``,
    ``{{ steps.X.output.Y }}``). It must name devices already bound to
    ``role`` by the run form: a device id or name, a device record from
    ``targets.<role>``, or a list of those. A value naming any other device
    fails the step, so the selector can only narrow a role, never widen it.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["role_member"]
    role: str = Field(..., description="Role whose devices the value picks from")
    device: str = Field(
        ...,
        min_length=1,
        max_length=1000,
        description=(
            "Device id or name, or a template such as '{{ loop.item }}' that "
            "renders to one or a list of them"
        ),
    )

    @field_validator("role", "device")
    @classmethod
    def strip_non_empty(cls, value: str) -> str:
        """Strip surrounding whitespace and refuse a blank value."""
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


# Union of supported selector types
TargetSelector = RoleTargetSelector | IpTargetSelector | RoleMemberTargetSelector


# ----------------------
# Step tags
# ----------------------
# A step's tags are a small key=value map the flow author writes freely, in
# the same shape as device, site and flow tags (and rendered by the same
# chips). The rules live in :mod:`packages.core.step_tags`, shared with the
# worker; this is the Pydantic wrapper the API models use.
StepTags = Annotated[
    dict[str, str],
    # ``tags: null`` means no tags, as ``parse_step_tags(None)`` does; the model
    # must not be stricter than the parser.
    BeforeValidator(lambda value: {} if value is None else value),
    BeforeValidator(coerce_tag_map),
    AfterValidator(validate_step_tags),
]


# A step's phase and kind used to be fields of their own, and for a while a
# ``labels`` map carried them. Today they are ordinary keys of ``tags`` and
# nothing folds the old shapes at runtime: bundle/git import upgrades old
# files (flow_serializer.deserialize_flow_definition) and migration 053
# rewrote stored definitions once. A client still sending one is told so
# rather than having the value dropped as an unknown key.
_RETIRED_STEP_FIELDS: tuple[str, ...] = ("phase", "kind", "labels")


def reject_retired_tag_fields(data: Any) -> Any:
    """Refuse a node written in the shape from before step tags.

    Presence is what is checked (``phase: null`` is refused too), so the rule
    is one sentence: these are not step fields, write them as tags.
    """
    if isinstance(data, Mapping):
        for name in _RETIRED_STEP_FIELDS:
            if name not in data:
                continue
            if name == "labels":
                raise ValueError("labels is not a step field any more; write the map as tags")
            raise ValueError(f"{name} is not a step field any more; write it as the tag {name}=...")
    return data


# ----------------------
# Step Policy
# ----------------------
class StepPolicy(BaseModel):
    """Policy controlling step execution behavior."""

    timeout_sec: int | None = Field(None, ge=1, description="Step execution timeout override")
    retries: int = Field(
        0,
        ge=0,
        description=(
            "How many more times the step is run when a run of it ends without a result: "
            "it timed out, stopped heartbeating or lost its worker. A step whose handler "
            "reports a failure is not run again; it takes its failure edge."
        ),
    )
    on_failure: str = Field(
        "FAIL_RUN",
        pattern="^(FAIL_RUN|CONTINUE)$",
        description=(
            "Not used: a failed step takes its failure edge, and the run fails when it "
            "has none. Kept so older flows still load."
        ),
    )
    evidence_required: bool = Field(True, description="Not used; kept so older flows still load.")
    required_artifacts: list[str] = Field(
        default_factory=list, description="Not used; kept so older flows still load."
    )

    @field_validator("on_failure", mode="before")
    @classmethod
    def _coerce_legacy_on_failure(cls, value: object) -> object:
        """Map removed compensation policy values to the current fail-fast behavior."""
        if value == "COMPENSATE":
            return "FAIL_RUN"
        return value


class StepDefinition(BaseModel):
    """Schema for a step definition within a flow."""

    step_id: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Unique step identifier within flow",
    )
    name: str = Field(..., min_length=1, max_length=255, description="Human-readable step name")
    tags: StepTags = Field(
        default_factory=dict,
        description=(
            "Free-form key=value tags for the step. They do not affect "
            "ordering, scheduling or handler selection; a step whose config "
            "references one (``{{ tags.env }}``) resolves it into that step's "
            "input like any other template variable. ``phase`` and ``kind`` are "
            "conventional keys the editor suggests; nothing enforces their values."
        ),
    )
    handler: str = Field(..., min_length=1, max_length=255, description="Handler ID from registry")
    # Target selectors for device resolution at run creation
    target_selectors: list[TargetSelector] = Field(
        default_factory=list,
        description="Target selectors for device resolution at run creation",
    )
    # Policy (contains timeout_sec, retries, on_failure, etc.)
    policy: StepPolicy = Field(default_factory=StepPolicy, description="Step execution policy")
    requires_evidence: bool = Field(True, description="Not used; kept so older flows still load.")
    # Handler-specific configuration
    config: dict[str, Any] = Field(default_factory=dict, description="Handler-specific config")
    # Params with templating support
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Step params with templating: {{inputs.var}}, {{device.field}}",
    )
    # Background execution (for long-running steps like monitors)
    background: bool = Field(False, description="Run step in background (non-blocking)")
    wait_for: str | None = Field(
        None, description="Wait for background step_id to complete before this step"
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_retired_tag_fields(cls, data: Any) -> Any:
        """``phase``/``kind``/``labels`` are tags, not fields; say so instead of ignoring them."""
        return reject_retired_tag_fields(data)


# ============================================================
# Flow Graph Schemas
# ============================================================


# Shared denylist for expression/reference fields: control-flow conditions and
# nested-flow refs must never reach the secret-material helpers. Single source
# of truth — lifecycle.py imports this instead of keeping its own copy.
PROTECTED_EXPRESSION_HELPER_RE = re.compile(r"\b(secret|env|file)\s*\(")


def _validate_condition_expression(value: str) -> str:
    """Validate a bare Jinja condition expression (no ``{{ }}`` delimiters).

    Mirrors the flow-output expression rules: non-empty and no
    ``secret()``/``env()``/``file()`` helpers (conditions must never touch
    secret material).
    """
    expr = value.strip()
    if not expr:
        raise ValueError("Expression must not be empty")
    if PROTECTED_EXPRESSION_HELPER_RE.search(expr):
        raise ValueError("Expressions may not use secret(), env(), or file()")
    return expr


class BranchCase(BaseModel):
    """A single ordered case of a branch node.

    In 'rules' mode each case carries a boolean condition (`when`); the first
    case whose condition is truthy wins. In 'value' mode the node's
    `value_expr` is evaluated once and each case carries a literal `equals`
    value to compare against. The case `id` is the stable identity used by
    edge `source_outcome` values (``case:<id>``) — labels are display-only.
    """

    id: str = Field(
        ...,
        pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,49}$",
        description="Stable case ID referenced by edges as source_outcome 'case:<id>'",
    )
    label: str = Field(..., min_length=1, max_length=100, description="Display label")
    when: str | None = Field(
        None,
        max_length=4096,
        description='Bare Jinja condition (rules mode), e.g. "steps.check.output.ok"',
    )
    equals: str | None = Field(
        None,
        max_length=1024,
        description="Literal value compared against value_expr (value mode)",
    )

    @field_validator("when")
    @classmethod
    def validate_when(cls, value: str | None) -> str | None:
        """Validate ``when`` with :func:`_validate_condition_expression`; ``None`` passes."""
        if value is None:
            return None
        return _validate_condition_expression(value)


class SetVarAssignment(BaseModel):
    """A single run-variable assignment on a set_vars node.

    Assignments are evaluated in order; a later assignment sees the values set
    by earlier ones. The expression is a bare Jinja expression evaluated
    against the same context steps use (``run.vars``, ``steps``, ``inputs``,
    ``vars``, ``loop``) — secret helpers are forbidden.
    """

    name: str = Field(
        ...,
        pattern=r"^[A-Za-z][A-Za-z0-9_]{0,99}$",
        description="Run variable name, referenced as {{ run.vars.<name> }}",
    )
    expr: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Bare Jinja expression producing the value",
    )

    @field_validator("expr")
    @classmethod
    def validate_expr(cls, value: str) -> str:
        """Validate the assignment expression with :func:`_validate_condition_expression`."""
        return _validate_condition_expression(value)


PortName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_:-]{0,63}$")]
"""A node's port: ``in``, ``termination``, or an outcome name such as ``case:<id>``."""


class DecisionOption(BaseModel):
    """One option a person can pick on a decision node.

    The ``id`` is the stable identity: edges leave the node from the outcome
    ``case:<id>``, and the run records the id that was picked. The label is
    display-only and may change freely.
    """

    id: str = Field(
        ...,
        pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,49}$",
        description="Stable option ID referenced by edges as source_outcome 'case:<id>'",
    )
    label: str = Field(..., min_length=1, max_length=100, description="Display label")


MAX_DECISION_OPTIONS = 20
"""Most options one decision node may offer."""


#: A step node's device-transport override: a hegemony.device_transports id.
STEP_TRANSPORT_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"


class FlowGraphNode(BaseModel):
    """A node in a flow graph.

    Nodes represent execution points in the flow. The node type determines
    behavior and available outcomes:
    - start: Entry point, produces 'start' outcome
    - step: Handler execution, produces success/failure/cancelled
    - approval: Approval gate, produces approved/rejected/expired/cancelled
    - decision: Human choice gate, produces case:<option id> for the option
      picked, or expired/cancelled
    - pause: Pause gate (waits for manual resume), produces success/failure
    - wait_window: Holds the run until the maintenance window in the run input
      its ``params.window_input`` names opens, produces success/failure
      (failure when the window was missed)
    - terminal: End point, produces no outcomes (terminates the run)
    - branch: Conditional routing, produces case:<id>/else/error
    - loop: Loop head, produces iterate/done/max_iterations
    - loop_end: Loop tail, routes back to its loop head (no outgoing outcomes)
    - set_vars: Assigns run-scoped variables, produces success/error
    """

    # No ':' — reserved as the node/outcome separator in the compact YAML edge
    # notation ("node_id:outcome") and in worker activity exec keys.
    id: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[^:]+$", description="Unique node ID"
    )
    type: FlowGraphNodeType = Field(..., description="Node type")
    name: DisplayName = Field(..., description="Human-readable node name")

    # Step/Approval node fields (reuse from StepDefinition)
    tags: StepTags = Field(
        default_factory=dict,
        description=(
            "Free-form key=value tags for the step. They do not affect "
            "ordering, scheduling or handler selection; a step whose config "
            "references one (``{{ tags.env }}``) resolves it into that step's "
            "input like any other template variable. ``phase`` and ``kind`` are "
            "conventional keys the editor suggests; nothing enforces their values."
        ),
    )
    handler: str | None = Field(None, max_length=255, description="Handler ID from registry")

    # Target selectors for device resolution at run creation
    target_selectors: list[TargetSelector] = Field(
        default_factory=list,
        description="Target selectors for device resolution at run creation",
    )

    # Policy (contains timeout_sec, retries, on_failure, etc.)
    policy: StepPolicy | None = Field(None, description="Step execution policy")

    # Handler settings. ``params`` is the one place for them; ``config`` is the
    # older key, folded into ``params`` on every save and import
    # (services/flow_serializer.fold_step_config_into_params).
    config: dict[str, Any] = Field(
        default_factory=dict,
        deprecated="Use params. config is folded into params when the flow is saved or imported.",
        description=(
            "Deprecated: use params. The older key for the step's handler settings. A save "
            "or import moves its keys into params (a key in both keeps the params value) "
            "and leaves config empty; container-backed steps refuse it."
        ),
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The step's handler settings, with templating: {{inputs.var}}, {{device.field}}"
        ),
    )

    # File attachment mounting (for container handler steps)
    mounted_files: list[str] | None = Field(
        None,
        description=(
            "Selects which flow attachments to mount in the container workspace. "
            "null/absent = mount all, [] = mount none, "
            "entry ending with '/' = folder prefix match, otherwise exact file match."
        ),
    )

    # Device-transport override (step nodes only)
    transport: str | None = Field(
        None,
        max_length=64,
        pattern=STEP_TRANSPORT_PATTERN,
        description=(
            "Device-transport plugin (a hegemony.device_transports id such as netmiko, "
            "asyncssh or scrapli) this step's device connections use. Overrides each "
            "target device's access_config.ssh.transport; null keeps the device's choice, "
            "then the platform default (netmiko). Only valid on step nodes."
        ),
    )

    # Note: background/wait_for are obsolete in v2 graph flows.
    # - Parallelism is handled by fork/join nodes
    # - Monitor handlers are auto-detected as background by the workflow engine

    # Terminal node fields
    terminal_status: str | None = Field(
        None,
        pattern="^(success|failure|cancelled)$",
        description="Final run status for terminal nodes",
    )

    # Trigger limit (step nodes only; absent means default behavior)
    trigger_limit: int | None = Field(
        None,
        ge=0,
        description="Max number of times this node may be triggered by arriving tokens. "
        "Default 1 = first-arrival-wins (subsequent tokens absorbed). "
        "0 = unlimited (execute on every token). "
        "Only valid on step nodes; approval nodes always use trigger_limit=1.",
    )

    # Join node fields (for fork/join parallelism)
    join_mode: JoinMode | None = Field(
        None,
        description="Join wait mode: 'all' waits for all branches, 'any' continues on first success",
    )
    failure_policy: JoinFailurePolicy | None = Field(
        None,
        description="How join handles failed branches: propagate, fail_fast, ignore_failures",
    )
    cancel_policy: JoinCancelPolicy | None = Field(
        None,
        description="What to do with remaining branches: cancel_others or wait",
    )

    # Branch node fields (conditional routing)
    branch_mode: BranchMode | None = Field(
        None,
        description="Branch selection mode: 'rules' (ordered conditions) or 'value' (switch)",
    )
    cases: list[BranchCase] | None = Field(
        None,
        description="Ordered branch cases; first match wins (rules) or value comparison (value)",
    )
    value_expr: str | None = Field(
        None,
        max_length=4096,
        description="Bare Jinja expression evaluated once and compared to case 'equals' values",
    )

    # Decision node field: the options a person picks from
    options: list[DecisionOption] | None = Field(
        None,
        max_length=MAX_DECISION_OPTIONS,
        description=(
            "Options offered by a decision node (2 to 20, unique ids); the run "
            "continues on the edge from 'case:<id>' of the option picked"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_retired_tag_fields(cls, data: Any) -> Any:
        """``phase``/``kind``/``labels`` are tags, not fields.

        Nothing folds the old shapes here: import upgrades old flow files and
        migration 053 rewrote stored definitions, so a node that still carries
        one is a client bug to report, not a value to drop silently.
        """
        return reject_retired_tag_fields(data)

    @field_validator("value_expr")
    @classmethod
    def validate_value_expr(cls, value: str | None) -> str | None:
        """Validate ``value_expr`` with :func:`_validate_condition_expression`; ``None`` passes."""
        if value is None:
            return None
        return _validate_condition_expression(value)

    # Loop node fields (head). Body membership is the set of nodes between the
    # 'iterate' outcome and the matching loop_end node.
    loop_mode: LoopMode | None = Field(
        None,
        description="Loop iteration mode: while, until (do-while), count, or for_each",
    )
    condition: str | None = Field(
        None,
        max_length=4096,
        description="Bare Jinja boolean condition (while/until modes)",
    )
    count: int | None = Field(
        None,
        ge=0,
        description="Number of iterations (count mode)",
    )
    items_expr: str | None = Field(
        None,
        max_length=4096,
        description="Bare Jinja expression producing an iterable (for_each mode)",
    )
    max_iterations: int | None = Field(
        None,
        ge=1,
        le=100000,
        description="Hard cap on iterations; the loop stops (or takes max_iterations) when hit",
    )
    iteration_delay_sec: int | None = Field(
        None,
        ge=0,
        le=3600,
        description=(
            "Seconds to wait between iterations (durable timer). No delay before "
            "the first iteration or after the last."
        ),
    )
    collect: str | None = Field(
        None,
        max_length=4096,
        description="Optional bare Jinja expression gathered each iteration into the loop's results",
    )
    on_body_failure: LoopBodyFailurePolicy | None = Field(
        None,
        description=(
            "What to do when a body step fails with no wired failure edge "
            "(only 'fail' is accepted; 'break'/'continue' are reserved "
            "and rejected at commit)"
        ),
    )
    max_parallel_iterations: int | None = Field(
        None,
        ge=1,
        le=100000,
        description=(
            "How many iterations may run concurrently (count/for_each modes). "
            "Absent or 1 = sequential; set at or above the iteration count to run "
            "them all at once. Iterations still start at most the flow's "
            "max_parallelism step activities at a time (default 20)."
        ),
    )
    parallel_failure_policy: ParallelIterationFailurePolicy | None = Field(
        None,
        description=(
            "What a parallel loop does when one iteration fails: 'drain' (default) "
            "finishes in-flight iterations first, 'cancel' cancels them, 'continue' "
            "runs every remaining iteration. Requires max_parallel_iterations > 1."
        ),
    )

    # Loop end node field (tail): references the loop head it closes.
    loop_ref: str | None = Field(
        None,
        description="ID of the loop head node this loop_end closes",
    )

    # Set-variables node field: ordered run-variable assignments.
    assignments: list[SetVarAssignment] | None = Field(
        None,
        description="Ordered run-variable assignments (set_vars node)",
    )

    @field_validator("condition", "items_expr", "collect")
    @classmethod
    def validate_loop_expressions(cls, value: str | None) -> str | None:
        """Validate loop expressions with :func:`_validate_condition_expression`; ``None`` passes."""
        if value is None:
            return None
        return _validate_condition_expression(value)

    # Group membership (for visual grouping and optional scope semantics)
    scope_id: str | None = Field(
        None,
        description="ID of parent group node for visual containment and optional scope semantics",
    )

    # Execution affinity override (step nodes only; absent = inherit flow default)
    execution_affinity: ExecutionAffinity | None = Field(
        None,
        description=(
            "Per-step worker-placement override. Absent = inherit the flow default. "
            "'distributed' = any worker; 'shared' = the run's pinned shared worker; "
            "'explicit' = the worker named by execution_worker."
        ),
    )
    execution_worker: str | None = Field(
        None,
        max_length=255,
        description="Worker id to pin this step to when execution_affinity is 'explicit'.",
    )

    # Canvas position (promoted from UI sub-dict by migration 050)
    position_x: float = Field(0, description="X coordinate in the editor canvas")
    position_y: float = Field(0, description="Y coordinate in the editor canvas")

    # Dimensions (promoted from UI sub-dict; collapsed is runtime-only)
    width: int | None = Field(None, ge=50, description="Node width in pixels")
    height: int | None = Field(None, ge=30, description="Node height in pixels")

    # Moved ports (purely visual)
    port_anchors: dict[PortName, PortAnchor] | None = Field(
        None,
        max_length=64,
        description=(
            "Ports moved on the node's outline, by port: 'in' for the input, "
            "'termination' for a monitor's termination input, and the outcome "
            "name for an output ('success', 'failure', 'case:<id>', ...). The "
            "value is a compass point (N = middle of the top side, NE = "
            "top-right corner, NbE/NNE/NEbN = spread along the top between N "
            "and NE, and so on). Every edge on a moved port attaches there. "
            "A port that is not listed stays in its usual place, and a name "
            "the node has no port for is ignored. Purely visual; no runtime "
            "semantics."
        ),
    )


class EdgeWaypoint(BaseModel):
    """A user-placed routing point on an edge, in absolute canvas coordinates.

    Purely visual: waypoints pin where the edge is drawn in the editor (and
    the run/version views) and have no runtime semantics.
    """

    x: float = Field(..., ge=-100_000, le=100_000, allow_inf_nan=False)
    y: float = Field(..., ge=-100_000, le=100_000, allow_inf_nan=False)


class FlowGraphEdge(BaseModel):
    """An edge connecting two nodes in a flow graph.

    Edges define execution flow between nodes. The source_outcome determines
    which outcome from the source node triggers this edge.

    Edges carry no id: they are identified by the natural key
    (source, source_outcome, target, type). Legacy definitions that still
    contain an ``id`` field validate fine — the extra key is ignored and
    shed on the next save.

    Edge types:
    - execution (default): Normal execution edge that routes tokens and counts
      toward join inputs.
    - termination: Monitor termination edge. When the target join fires, attached
      monitors are stopped. Does not route tokens or count as join input.
    """

    source: str = Field(..., description="Source node ID")
    source_outcome: str = Field(
        ...,
        description="Outcome that triggers this edge (maps to React Flow sourceHandle)",
    )
    target: str = Field(..., description="Target node ID")
    type: EdgeType = Field(
        EdgeType.EXECUTION,
        description="Edge type: 'execution' (routes tokens) or 'termination' (stops monitors)",
    )
    # No length limit here: labels were never limited, and every save validates
    # every edge, so a limit would leave flows with a longer label unsavable.
    # The editor caps what users type instead.
    label: str | None = Field(
        None,
        description="Edge label to display in the editor; may span several lines",
    )
    label_offset: EdgeWaypoint | None = Field(
        None,
        description=(
            "Where the user moved the label, as an offset from the edge's path "
            "midpoint (absent = at the midpoint). Purely visual."
        ),
    )
    waypoints: list[EdgeWaypoint] | None = Field(
        None,
        max_length=20,
        description=(
            "User-placed routing points in absolute canvas coordinates, ordered "
            "along the edge as rendered (termination edges render join->monitor "
            "and store waypoints in that direction). When set, the editor draws "
            "the edge through these points instead of routing automatically. "
            "Purely visual; no runtime semantics."
        ),
    )


FLOW_ANNOTATION_TEXT_MAX_LENGTH = 4000
FLOW_ANNOTATIONS_MAX = 200


class FlowAnnotation(BaseModel):
    """A text note placed on the flow graph canvas.

    Purely visual, like edge waypoints: notes document the flow next to its
    steps and have no runtime semantics. They are versioned and exported with
    the graph, but the run engine never receives them.
    """

    id: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[^:]+$",
        description="Note ID, unique among the graph's node and note IDs",
    )
    kind: FlowAnnotationKind = Field(
        FlowAnnotationKind.TEXT, description="Note kind (only 'text' today)"
    )
    text: str = Field(
        "",
        max_length=FLOW_ANNOTATION_TEXT_MAX_LENGTH,
        description="Note body in Markdown",
    )
    color: FlowAnnotationColor = Field(
        FlowAnnotationColor.YELLOW, description="Background colour on the canvas"
    )
    position_x: float = Field(
        0, ge=-100_000, le=100_000, allow_inf_nan=False, description="X coordinate"
    )
    position_y: float = Field(
        0, ge=-100_000, le=100_000, allow_inf_nan=False, description="Y coordinate"
    )
    width: int | None = Field(None, ge=50, le=4000, description="Note width in pixels")
    height: int | None = Field(None, ge=30, le=4000, description="Note height in pixels")
    scope_id: str | None = Field(
        None,
        description="ID of the group or loop node the note sits in (moves with it)",
    )


def edge_ref(
    source: object, source_outcome: object, target: object, edge_type: object = None
) -> str:
    """Human-readable edge reference for validation messages.

    Edges have no ids; the identity quadruple names one unambiguously in
    prose, e.g. ``deploy:success->verify``. Termination edges get a suffix so
    they never read identically to an execution edge between the same nodes.
    """
    ref = f"{source or '?'}:{source_outcome or '?'}->{target or '?'}"
    type_value = getattr(edge_type, "value", edge_type)
    return f"{ref} (termination)" if type_value == "termination" else ref


class FlowGraphDefinition(BaseModel):
    """Complete flow graph definition.

    This replaces the linear steps[] array with a graph structure
    supporting parallel branches, outcome-driven routing, and loops.

    The start node is auto-detected (the single node with type='start').
    Both engine limits default per-flow: the concurrency window defaults to 20
    (ceiling 100) and the per-run node-execution budget to 750 (ceiling 2000,
    for loops with large bodies).
    """

    nodes: list[FlowGraphNode] = Field(
        ...,
        min_length=1,
        max_length=MAX_GRAPH_NODES,
        description="All nodes in the graph",
    )
    edges: list[FlowGraphEdge] = Field(
        default_factory=list,
        max_length=MAX_GRAPH_EDGES,
        description="Edges connecting nodes",
    )
    max_total_node_executions: int | None = Field(
        None,
        ge=1,
        le=2000,
        description="Per-run node-execution budget (default 750, ceiling 2000). Raise for loops "
        "with large bodies; commit validation estimates the loop budget against this.",
    )
    max_parallelism: int | None = Field(
        None,
        ge=1,
        le=100,
        description="How many step activities one run may keep in flight at once — fork "
        "branches and loop-body steps share this window (default 20, ceiling 100). Raising it "
        "increases concurrent load on the workers executing this flow.",
    )
    annotations: list[FlowAnnotation] = Field(
        default_factory=list,
        max_length=FLOW_ANNOTATIONS_MAX,
        description=(
            "Text notes on the canvas. Purely visual: versioned and exported with "
            "the graph, never sent to the run engine."
        ),
    )


FlowOutputType = Literal["string", "number", "boolean", "object", "array", "any"]


class FlowOutputDefinition(BaseModel):
    """A named flow-level output evaluated after the run reaches a terminal status."""

    label: str = Field(..., min_length=1, max_length=255)
    type: FlowOutputType = Field(
        "any",
        description="Expected JSON type for the evaluated output value",
    )
    description: str | None = Field(None, max_length=1024)
    expression: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Jinja expression evaluated after the flow finishes",
    )

    @field_validator("expression")
    @classmethod
    def validate_expression(cls, value: str) -> str:
        """Validate and strip the output expression (non-empty, no secret helpers)."""
        expr = value.strip()
        if not expr:
            raise ValueError("Output expression must not be empty")
        import re

        if re.search(r"\b(secret|env|file)\s*\(", expr):
            raise ValueError("Output expressions may not use secret(), env(), or file()")
        return expr


def _validate_flow_outputs(
    outputs: dict[str, FlowOutputDefinition] | None,
) -> dict[str, FlowOutputDefinition] | None:
    if outputs is None:
        return None

    import re

    key_pattern = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,99}$")
    for output_id in outputs:
        if not key_pattern.fullmatch(output_id):
            raise ValueError(
                "Flow output IDs must start with a letter and contain only letters, numbers, "
                "or underscores"
            )
    return outputs


def _collect_role_names_from_target_selectors(selectors: list[Any]) -> set[str]:
    """Collect all role references from target selectors."""
    role_names: set[str] = set()
    for selector in selectors:
        if isinstance(selector, BaseModel):
            selector_type = getattr(selector, "type", None)
            role_name = getattr(selector, "role", None)
        elif isinstance(selector, dict):
            selector_type = selector.get("type")
            role_name = selector.get("role")
        else:
            continue
        if (
            selector_type in ("role", "role_member")
            and isinstance(role_name, str)
            and role_name.strip()
        ):
            role_names.add(role_name.strip())
    return role_names


def _annotation_reference_errors(
    node_types: Mapping[str, str], notes: list[tuple[str, str | None]]
) -> list[str]:
    """Check canvas notes (id, scope_id) against the graph's nodes (id -> type).

    Notes share the canvas id space with nodes, so a note id must not repeat
    another note's or name a node; a note inside a container names an
    existing group or loop node.
    """
    container_types = {FlowGraphNodeType.GROUP.value, FlowGraphNodeType.LOOP.value}
    containers = {
        node_id for node_id, node_type in node_types.items() if node_type in container_types
    }
    seen: set[str] = set()
    errors: list[str] = []
    for note_id, scope_id in notes:
        if note_id in seen:
            errors.append(f"Graph contains duplicate note id '{note_id}'")
        elif note_id in node_types:
            errors.append(f"Note id '{note_id}' is already used by a node")
        seen.add(note_id)
        if scope_id is not None and scope_id not in containers:
            errors.append(
                f"Note '{note_id}' references '{scope_id}', which is not a group "
                "or loop node in this graph"
            )
    return errors


def _annotation_errors(graph: "FlowGraphDefinition") -> list[str]:
    """Check a validated graph's canvas notes against its nodes."""
    return _annotation_reference_errors(
        {node.id: node.type.value for node in graph.nodes},
        [(note.id, note.scope_id) for note in graph.annotations],
    )


def graph_annotation_errors(graph: Any) -> list[str]:
    """Check the canvas notes of a raw, unvalidated graph dict.

    For the paths that store a definition without validating it as
    :class:`FlowDefinitionCreate` - draft save and imports - so a malformed
    note list cannot reach the canvases that render it. Returns an empty list
    when the graph carries no notes.
    """
    if not isinstance(graph, dict):
        return []
    raw_notes = graph.get("annotations")
    if raw_notes is None:
        return []
    if not isinstance(raw_notes, list):
        return ["Graph annotations must be a list"]
    if len(raw_notes) > FLOW_ANNOTATIONS_MAX:
        return [f"Graph has more than {FLOW_ANNOTATIONS_MAX} notes"]
    errors: list[str] = []
    notes: list[tuple[str, str | None]] = []
    for index, raw_note in enumerate(raw_notes):
        try:
            note = FlowAnnotation.model_validate(raw_note)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"]) or "note"
            errors.append(f"Note {index}: {where}: {first['msg']}")
            continue
        notes.append((note.id, note.scope_id))
    node_types = {
        node["id"]: str(node.get("type") or "")
        for node in graph.get("nodes") or []
        if isinstance(node, dict) and isinstance(node.get("id"), str)
    }
    return errors + _annotation_reference_errors(node_types, notes)


def _collect_roles_from_interface_graph(form: dict[str, Any] | None) -> set[str]:
    """Collect target-role names synthesised by device-target form fields.

    Device-target fields (``field_type == "inventory.device"``) own a target
    role: ``data.config.role`` if set, else the field's ``field_id``. The Form
    Builder is the source of truth for device targeting, so steps may reference
    these roles without a persisted ``target_roles`` collection.
    """
    roles: set[str] = set()
    if not isinstance(form, dict):
        return roles
    nodes = form.get("nodes")
    if not isinstance(nodes, list):
        return roles
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kind = node.get("kind")
        if isinstance(kind, InterfaceNodeKind):
            kind = kind.value
        if kind != InterfaceNodeKind.FIELD.value:
            continue
        data = node.get("data")
        if not isinstance(data, dict):
            continue
        if data.get("field_type") != "inventory.device":
            continue
        config = data.get("config") if isinstance(data.get("config"), dict) else {}
        role = config.get("role") if isinstance(config, dict) else None
        if not (isinstance(role, str) and role.strip()):
            role = data.get("field_id")
        if isinstance(role, str) and role.strip():
            roles.add(role.strip())
    return roles


class FlowNotificationTemplateOverride(BaseModel):
    """Per-flow override of the default notification message templates.

    Either field may be omitted to keep the backend default for that part.
    """

    title: str | None = Field(None, description="Notification title template override")
    body: str | None = Field(None, description="Notification body template override")


class FlowRunLimits(BaseModel):
    """Admission limits applied when a run of this flow is created.

    Every limit is opt-in: ``0`` means "no limit" so existing flows keep their
    current behaviour. Limits are evaluated against the runs of this flow in
    the *consumer* organization (a shared flow gets its own budget per tenant)
    and only for externally triggered runs — nested child runs (``flow.run``
    steps) are exempt so a flow that fans out to itself cannot deadlock
    waiting for a child it would never admit.
    """

    max_concurrent_runs: int = Field(
        0,
        ge=0,
        description=(
            "Maximum runs of this flow in flight at once (PENDING, RUNNING, PAUSED or "
            "WAITING_APPROVAL). A run waiting for its maintenance window (WAITING_WINDOW) "
            "does not count. 0 disables the limit."
        ),
    )
    max_runs_per_window: int = Field(
        0,
        ge=0,
        description=(
            "Maximum runs of this flow that may be started within the trailing "
            "window_seconds. 0 disables the limit."
        ),
    )
    window_seconds: int = Field(
        3600,
        ge=1,
        le=604_800,
        description="Length of the rolling window for max_runs_per_window (default 1 hour).",
    )
    cooldown_seconds: int = Field(
        0,
        ge=0,
        le=604_800,
        description=(
            "Minimum number of seconds between the start of one run and the next. "
            "0 disables the limit."
        ),
    )


class FlowEgressPolicy(BaseModel):
    """Outbound firewall declaration for a flow's container.run steps.

    Enforced on the sandbox daemon (docs/architecture/container-sandbox.md). Steps may
    only narrow this policy (their ``egress_*`` params intersect with it);
    widening requires the admin role at save time. Rule grammar lives in
    ``packages.core.egress`` — ``CIDR[:port[-port]][/tcp|udp]`` or the
    compose-service shorthand ``service:port``.
    """

    mode: Literal["open", "allow-listed", "deny-all"] = Field(
        "open",
        description=(
            "'open' allows everything except deny rules, 'allow-listed' allows "
            "only allow rules (minus deny), 'deny-all' blocks all network access."
        ),
    )
    allow: list[str] = Field(
        default_factory=list,
        max_length=MAX_EGRESS_RULES,
        description="Allow rules for allow-listed mode, one CIDR/port or service:port each.",
    )
    deny: list[str] = Field(
        default_factory=list,
        max_length=MAX_EGRESS_RULES,
        description="Deny rules (always win over allow; unioned with step-level deny).",
    )

    @field_validator("allow", "deny")
    @classmethod
    def _validate_rules(cls, rules: list[str]) -> list[str]:
        """Reject any rule the shared grammar cannot parse, and strip the rest.

        Grammar lives in packages.core.egress so the API, the worker and the
        container wheel all judge a rule the same way.
        """
        cleaned: list[str] = []
        for rule in rules:
            error = core_egress_rule_error(rule)
            if error:
                raise ValueError(error)
            cleaned.append(rule.strip())
        return cleaned

    @model_validator(mode="after")
    def _validate_coherence(self) -> "FlowEgressPolicy":
        """Reject mode/rule combinations that cannot mean what they say.

        A rule list the mode ignores is not harmless: it reads as protection
        that is not there. Rejecting at save time is what keeps the stored
        policy and the programmed rules the same thing.
        """
        if self.mode == "deny-all" and (self.allow or self.deny):
            raise ValueError("'deny-all' does not take allow/deny rules")
        if self.mode == "allow-listed" and not self.allow:
            raise ValueError(
                "'allow-listed' requires at least one allow rule (use 'deny-all' to block all)"
            )
        if self.mode == "open" and self.allow:
            raise ValueError(
                "'open' does not take allow rules (everything not denied is already allowed)"
            )
        return self


class FlowNetworkPolicy(BaseModel):
    """Flow-level network policy, stored top-level in ``definition_json``."""

    egress: FlowEgressPolicy = Field(default_factory=FlowEgressPolicy)


class FlowDefinitionCreate(BaseModel):
    """Request schema for creating a flow definition.

    Uses graph-based schema with nodes and edges.
    """

    @model_validator(mode="before")
    @classmethod
    def _normalize_form_key(cls, value: Any) -> Any:
        """Accept legacy authoring clients while storing only the canonical key."""
        return normalize_form_key(value) if isinstance(value, dict) else value

    name: DisplayName = Field(..., description="Flow name")
    description: str | None = Field(None, description="Flow description")
    tags: dict[str, Any] = Field(
        default_factory=dict,
        description="Flow tags (key=value), the list view's grouping and filtering axis",
    )

    # Graph definition (required)
    graph: FlowGraphDefinition = Field(..., description="Graph definition with nodes and edges")

    # Per-flow notification message template override. Stored top-level in
    # ``definition_json["notification_templates"]``; the worker renders it (or the
    # backend default) for flow-subscription notifications.
    notification_templates: FlowNotificationTemplateOverride | None = Field(
        None,
        description="Per-flow override for run-event notification title/body templates.",
    )

    step_timeout_seconds: int | None = Field(
        None,
        ge=1,
        description=(
            "Optional flow-level default step timeout in seconds. Step policy timeout overrides "
            "this when set; when omitted, handlers fall back to their built-in defaults."
        ),
    )

    # Admission limits, stored top-level in ``definition_json["run_limits"]``
    # and enforced at run creation for every trigger (API, schedule, webhook).
    run_limits: FlowRunLimits | None = Field(
        None,
        description="Optional per-flow run admission limits (concurrency, rate, cooldown).",
    )

    # Outbound firewall for container.run steps, stored top-level in
    # ``definition_json["network_policy"]`` and enforced on the sandbox
    # daemon; steps may only narrow it (admin role required to widen).
    network_policy: FlowNetworkPolicy | None = Field(
        None,
        description="Optional flow-level egress policy for container.run steps.",
    )

    # Flow-level execution affinity default (applies to steps without an override)
    execution_affinity: ExecutionAffinity = Field(
        ExecutionAffinity.DISTRIBUTED,
        description=(
            "Default worker-placement policy for the flow. 'distributed' (default) lets any "
            "worker run each step; 'shared' pins the whole run to one worker so steps can share "
            "a workspace; 'explicit' pins to the worker named by execution_worker."
        ),
    )
    execution_worker: str | None = Field(
        None,
        max_length=255,
        description="Worker id to pin the run to when execution_affinity is 'explicit'.",
    )

    # Flow Interface Builder authoring graph (form designer). Stored inside
    # ``definition_json["form"]`` so it is versioned with the flow.
    # When omitted on update, the existing interface graph is preserved.
    form: dict[str, Any] | None = Field(
        None,
        description="Form interface builder authoring graph (versioned with the flow).",
    )
    outputs: dict[str, FlowOutputDefinition] | None = Field(
        None,
        description="Named flow outputs evaluated from run inputs and step outputs after completion",
    )

    @field_validator("form")
    @classmethod
    def validate_interface_graph(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """Check the raw dict parses as an :class:`InterfaceGraph` (stored unconverted)."""
        if value is not None:
            InterfaceGraph.model_validate(value)
        return value

    @field_validator("outputs")
    @classmethod
    def validate_outputs(
        cls,
        value: dict[str, FlowOutputDefinition] | None,
    ) -> dict[str, FlowOutputDefinition] | None:
        """Reject flow output IDs that are not simple identifiers."""
        return _validate_flow_outputs(value)

    @model_validator(mode="after")
    def _validate_graph(self) -> "FlowDefinitionCreate":
        """Validate graph has required structure."""
        if not self.graph.nodes:
            raise ValueError("Graph must have at least one node")

        node_ids = [node.id for node in self.graph.nodes]
        seen_node_ids: set[str] = set()
        duplicate_node_ids: set[str] = set()
        for node_id in node_ids:
            if node_id in seen_node_ids:
                duplicate_node_ids.add(node_id)
            seen_node_ids.add(node_id)
        if duplicate_node_ids:
            duplicates = ", ".join(sorted(duplicate_node_ids))
            raise ValueError(f"Graph contains duplicate node id(s): {duplicates}")

        # Ensure there's exactly one start node
        start_nodes = [n for n in self.graph.nodes if n.type == FlowGraphNodeType.START]
        if len(start_nodes) != 1:
            raise ValueError("Graph must have exactly one start node")

        edge_reference_errors: list[str] = []
        known_node_ids = set(node_ids)
        for edge in self.graph.edges:
            ref = edge_ref(edge.source, edge.source_outcome, edge.target, edge.type)
            if edge.source not in known_node_ids:
                edge_reference_errors.append(
                    f"Edge '{ref}' references unknown source node '{edge.source}'"
                )
            if edge.target not in known_node_ids:
                edge_reference_errors.append(
                    f"Edge '{ref}' references unknown target node '{edge.target}'"
                )
        if edge_reference_errors:
            raise ValueError("; ".join(edge_reference_errors))

        annotation_errors = _annotation_errors(self.graph)
        if annotation_errors:
            raise ValueError("; ".join(annotation_errors))

        defined_roles = _collect_roles_from_interface_graph(self.form)
        undefined_role_errors: list[str] = []

        for node in self.graph.nodes:
            referenced_roles = _collect_role_names_from_target_selectors(node.target_selectors)

            missing_roles = referenced_roles - defined_roles
            if missing_roles:
                missing_list = ", ".join(sorted(missing_roles))
                undefined_role_errors.append(
                    f"Node '{node.name}' ({node.id}) references undefined target role(s): {missing_list}"
                )

        if undefined_role_errors:
            raise ValueError("; ".join(undefined_role_errors))

        # Flow-level affinity/worker coherence
        if self.execution_affinity == ExecutionAffinity.EXPLICIT and not (
            self.execution_worker and self.execution_worker.strip()
        ):
            raise ValueError(
                "Flow execution_affinity 'explicit' requires execution_worker to be set"
            )
        if self.execution_worker and self.execution_affinity != ExecutionAffinity.EXPLICIT:
            raise ValueError(
                "Flow execution_worker may only be set when execution_affinity is 'explicit'"
            )

        # Per-step affinity/worker coherence
        affinity_errors: list[str] = []
        for node in self.graph.nodes:
            if node.execution_affinity == ExecutionAffinity.EXPLICIT and not (
                node.execution_worker and node.execution_worker.strip()
            ):
                affinity_errors.append(
                    f"Node '{node.name}' ({node.id}) execution_affinity 'explicit' requires "
                    "execution_worker to be set"
                )
            if node.execution_worker and node.execution_affinity != ExecutionAffinity.EXPLICIT:
                affinity_errors.append(
                    f"Node '{node.name}' ({node.id}) execution_worker may only be set when "
                    "execution_affinity is 'explicit'"
                )

        if affinity_errors:
            raise ValueError("; ".join(affinity_errors))

        return self


class FlowDefinition(BaseModel):
    """Response schema for a flow definition."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    version: int
    description: str | None
    tags: dict[str, Any] = Field(default_factory=dict, description="Flow tags (key=value)")
    pinned: bool = Field(
        False, description="Pinned to the top of the flow list for the whole organization"
    )
    manual_runs_enabled: bool = Field(
        True,
        description=(
            "Whether a person may start this flow by hand. False makes it automation-only: "
            "only a schedule, a webhook or another flow's Run Flow step can start it."
        ),
    )
    definition_json: dict[str, Any]
    # Versioning fields
    committed_version: int | None = None
    draft_updated_at: datetime | None = None
    # Timestamps and audit
    created_at: datetime
    updated_at: datetime | None = None
    created_by: str | None = None
    updated_by: str | None = None
    # Soft delete
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    shared: bool = Field(
        False,
        description="True when this flow belongs to the designated shared "
        "organization rather than the active one (read-only, runnable).",
    )
    # Git linkage
    git: FlowGitSection | None = None

    @computed_field(
        description=(
            "Fingerprint of this draft (name, description, tags, definition). Send it as "
            "base_draft_revision when saving the draft to have the save refused (409) if "
            "the draft changed since this response."
        )
    )
    @property
    def draft_revision(self) -> str:
        """The revision of the draft in this response (see :mod:`..draft_revision`)."""
        return compute_draft_revision(
            name=self.name,
            description=self.description,
            tags=self.tags,
            definition_json=self.definition_json,
        )


class FlowDefinitionListItem(BaseModel):
    """Response schema for flow definition list."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    version: int
    description: str | None
    tags: dict[str, Any] = Field(default_factory=dict, description="Flow tags (key=value)")
    pinned: bool = Field(
        False, description="Pinned to the top of the flow list for the whole organization"
    )
    manual_runs_enabled: bool = Field(
        True,
        description=(
            "Whether a person may start this flow by hand. False makes it automation-only: "
            "only a schedule, a webhook or another flow's Run Flow step can start it."
        ),
    )
    step_count: int = 0
    committed_version: int | None = None
    has_draft_changes: bool = False
    created_at: datetime
    updated_at: datetime | None = None
    deleted_at: datetime | None = None
    definition_json: dict[str, Any] | None = Field(
        None, description="Flow definition JSON (inputs, target_selector, policy)"
    )
    # Live signals for the list view: how the flow is triggered, and how its
    # last run went. Flat scalars rather than a nested object so a list row
    # costs three columns, not another response model.
    schedule_count: int = Field(0, description="Number of live schedules pointing at this flow")
    last_run_id: UUID | None = Field(None, description="Most recent run of this flow, if any")
    last_run_status: RunStatus | None = Field(None, description="Status of that run")
    last_run_at: datetime | None = Field(
        None, description="When that run finished, or when it started if it is still running"
    )
    # Git linkage
    git: FlowGitSection | None = None
    shared: bool = Field(
        False,
        description="True when this flow belongs to the designated shared "
        "organization rather than the active one (read-only, runnable).",
    )


class FlowPinUpdate(BaseModel):
    """Request schema for pinning or unpinning a flow.

    Its own request rather than a field on the flow save: pinning is a one-bit
    decision made from the list, and routing it through the full flow update
    would rewrite the draft definition and stamp ``draft_updated_at`` just to
    move a card.
    """

    pinned: bool = Field(..., description="True to pin the flow to the top of the list")


class FlowManualRunsUpdate(BaseModel):
    """Request schema for allowing or refusing runs a person starts by hand.

    Turning this off makes the flow automation-only: ``POST /runs`` refuses it,
    while a schedule, a webhook and a parent flow's Run Flow step all still
    start it. Use it for subflows, whose parameters come from their caller, and
    for flows that must only run on their own cadence.

    Its own request rather than a field on the flow save, for the same reason
    as the pin: this is one bit, and routing it through the full flow update
    would rewrite the draft definition and stamp ``draft_updated_at``. It also
    takes effect immediately - no commit - the way pausing a schedule does, and
    it applies to every version of the flow, so a manual run pinned to an older
    committed version is refused too.
    """

    manual_runs_enabled: bool = Field(
        ...,
        description=(
            "True to let people start this flow by hand. False makes it automation-only: "
            "only a schedule, a webhook or another flow's Run Flow step can start it."
        ),
    )


class FlowGraphStats(BaseModel):
    """Statistics about a flow graph."""

    node_count: int = Field(0, description="Total number of nodes")
    edge_count: int = Field(0, description="Total number of edges")
    has_cycle: bool = Field(False, description="Whether the graph contains cycles")
    has_unreachable_nodes: bool = Field(False, description="Whether there are unreachable nodes")

    # Fork/join/group counts for parallelism analysis
    fork_count: int = Field(0, description="Number of fork nodes")
    join_count: int = Field(0, description="Number of join nodes")
    group_count: int = Field(0, description="Number of group (container) nodes")


class FlowValidation(BaseModel):
    """Response schema for flow validation."""

    valid: bool = Field(..., description="Whether the flow is valid")
    errors: list[str] = Field(default_factory=list, description="Validation errors")
    warnings: list[str] = Field(default_factory=list, description="Validation warnings")

    # v1 stats (step-based)
    step_count: int = Field(0, description="Number of steps in the flow (v1)")
    input_count: int = Field(0, description="Number of inputs in the flow")

    # v2 graph stats (computed during validation)
    graph_stats: FlowGraphStats | None = Field(None, description="Graph statistics (v2)")


class FlowYamlIssue(BaseModel):
    """A problem in YAML edited in the flow editor's YAML tab."""

    message: str = Field(..., description="What is wrong, in plain words")
    line: int | None = Field(None, ge=1, description="1-based line it is on, when known")
    column: int | None = Field(None, ge=1, description="1-based column it starts at, when known")
    blocks_commit: bool = Field(
        False, description="For a warning: whether it stops a commit until it is fixed"
    )


class FlowYamlCheckRequest(BaseModel):
    """YAML to check as the flow's new draft, without saving it."""

    model_config = ConfigDict(extra="forbid")

    yaml: str = Field(..., description="The edited flow YAML, in the YAML preview's format")


class FlowYamlApplyRequest(FlowYamlCheckRequest):
    """YAML to save as the flow's new draft."""

    base_yaml: str = Field(
        ...,
        description=(
            "The draft's YAML preview the edit started from. The save is refused "
            "if the draft has changed since, so nobody's edits are overwritten."
        ),
    )


class FlowYamlCheck(BaseModel):
    """Whether edited flow YAML can be saved as the draft, and what it would change."""

    valid: bool = Field(..., description="Whether the YAML can be saved as the draft")
    errors: list[FlowYamlIssue] = Field(
        default_factory=list, description="Problems that stop the save"
    )
    warnings: list[FlowYamlIssue] = Field(
        default_factory=list,
        description=(
            "Problems that allow saving the draft but stop a commit until they are fixed, "
            "and other warnings from flow validation"
        ),
    )
    changed: bool = Field(
        False, description="Whether saving would change the stored draft (false when invalid)"
    )


class FlowCommitRequest(BaseModel):
    """Request schema for committing a flow version."""

    message: str | None = Field(None, description="Optional commit message")


class FlowCommitResponse(BaseModel):
    """Response schema for flow commit."""

    version: int = Field(..., description="The new committed version number")
    message: str | None = Field(None, description="Commit message")
    committed_at: datetime = Field(..., description="When the version was committed")
    warnings: list[str] = Field(
        default_factory=list, description="Non-blocking validation warnings"
    )

    # Graph stats
    graph_stats: FlowGraphStats | None = Field(None, description="Graph statistics (v2)")

    # Git push status
    git_push: GitPushStatus | None = Field(None, description="Git push status when flow is linked")


class FlowDeleteReference(BaseModel):
    """A schedule or webhook currently referencing a flow."""

    kind: Literal["schedule", "webhook"] = Field(..., description="Reference resource kind")
    id: UUID = Field(..., description="Referencing resource ID")
    name: str = Field(..., description="Referencing resource display name")
    route: str = Field(..., description="UI route for managing the reference")


class FlowDeleteConflictDetail(BaseModel):
    """409 conflict detail returned when flow deletion is blocked by references."""

    detail: str = Field(..., description="Human-readable conflict reason")
    code: Literal["flow_delete_blocked_by_references"] = Field(
        "flow_delete_blocked_by_references",
        description="Stable machine-readable conflict code",
    )
    flow_id: UUID = Field(..., description="Flow ID that could not be deleted")
    flow_name: str = Field(..., description="Flow name that could not be deleted")
    schedules: list[FlowDeleteReference] = Field(
        default_factory=list,
        description="Non-deleted schedules still referencing this flow",
    )
    webhooks: list[FlowDeleteReference] = Field(
        default_factory=list,
        description="Non-deleted webhook endpoints still referencing this flow",
    )


class FlowDeleteConflictResponse(BaseModel):
    """Standard FastAPI error envelope for flow delete conflicts."""

    detail: FlowDeleteConflictDetail


# ============================================================
# Flow & Run Attachments
# ============================================================


class FlowAttachmentCreate(BaseModel):
    """Request schema for uploading a flow-level attachment."""

    filename: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="File path (e.g., script.py or ansible/playbooks/site.yml)",
    )
    content: str = Field(
        ...,
        max_length=1_048_576,
        description="File content (text, max 1 MB)",
    )

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, v: str) -> str:
        """Reject paths that fail :func:`~apps.api.utils.validate_attachment_path`."""
        from apps.api.utils import validate_attachment_path

        error = validate_attachment_path(v)
        if error:
            raise ValueError(error)
        return v


class FlowAttachmentUpdate(BaseModel):
    """Request schema for updating an existing flow attachment."""

    filename: str | None = Field(
        None,
        min_length=1,
        max_length=512,
        description="New file path (for rename/move)",
    )
    content: str | None = Field(
        None,
        max_length=1_048_576,
        description="Updated file content (text, max 1 MB)",
    )

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, v: str | None) -> str | None:
        """Reject invalid attachment paths; ``None`` (no rename) passes through."""
        if v is not None:
            from apps.api.utils import validate_attachment_path

            error = validate_attachment_path(v)
            if error:
                raise ValueError(error)
        return v

    @model_validator(mode="after")
    def validate_non_empty_update(self) -> "FlowAttachmentUpdate":
        """Require at least one field for partial updates."""
        if self.filename is None and self.content is None:
            raise ValueError("At least one of filename or content must be provided")
        return self


class BulkAttachmentItem(BaseModel):
    """Single item in a bulk attachment create request.

    Unlike FlowAttachmentCreate, allows empty content (for scaffolding files).
    """

    filename: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="File path (e.g., script.py or ansible/playbooks/site.yml)",
    )
    content: str = Field(
        "",
        max_length=1_048_576,
        description="File content (text, max 1 MB; empty allowed)",
    )

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, v: str) -> str:
        """Reject paths that fail :func:`~apps.api.utils.validate_attachment_path`."""
        from apps.api.utils import validate_attachment_path

        error = validate_attachment_path(v)
        if error:
            raise ValueError(error)
        return v


class BulkAttachmentCreateRequest(BaseModel):
    """Request schema for bulk-creating flow attachments (folder upload)."""

    items: list[BulkAttachmentItem] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Attachments to create (max 50 per request)",
    )
    on_conflict: Literal["skip", "overwrite"] = Field(
        "skip",
        description="How to handle filename conflicts: skip or overwrite",
    )


class BulkAttachmentResult(BaseModel):
    """Per-item result from a bulk attachment create."""

    filename: str
    status: Literal["created", "overwritten", "skipped_conflict", "error"]
    error: str | None = None
    attachment_id: str | None = None


class BulkAttachmentCreateResponse(BaseModel):
    """Response from bulk attachment creation."""

    results: list[BulkAttachmentResult]
    created: int
    overwritten: int
    skipped: int
    errors: int


# ── Bulk Rename ──────────────────────────────────────────────────────


class BulkAttachmentRenameItem(BaseModel):
    """Single rename operation in a bulk-rename request."""

    attachment_id: UUID
    new_filename: str = Field(..., min_length=1, max_length=512)

    @field_validator("new_filename")
    @classmethod
    def validate_new_filename(cls, v: str) -> str:
        """Reject paths that fail :func:`~apps.api.utils.validate_attachment_path`."""
        from apps.api.utils import validate_attachment_path

        error = validate_attachment_path(v)
        if error:
            raise ValueError(error)
        return v


class BulkAttachmentRenameRequest(BaseModel):
    """Request schema for renaming multiple attachments."""

    items: list[BulkAttachmentRenameItem] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Renames to apply (max 50 per request)",
    )


class BulkAttachmentRenameResult(BaseModel):
    """Per-item result from a bulk rename."""

    attachment_id: UUID
    old_filename: str
    new_filename: str
    status: Literal["renamed", "error"]
    error: str | None = None


class BulkAttachmentRenameResponse(BaseModel):
    """Response from bulk attachment rename."""

    results: list[BulkAttachmentRenameResult]
    renamed: int
    errors: int


class FlowAttachmentFolderDeleteResponse(BaseModel):
    """Response from deleting all attachments beneath a folder path."""

    folder_path: str
    deleted_count: int


class FlowAttachmentRead(BaseModel):
    """Response schema for a flow-level attachment (metadata only)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    flow_id: UUID
    filename: str
    content_hash: str
    size_bytes: int
    created_at: datetime
    created_by: str | None = None


class FlowAttachmentDetail(BaseModel):
    """Response schema for a flow-level attachment including content."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    flow_id: UUID
    filename: str
    content: str
    content_hash: str
    size_bytes: int
    created_at: datetime
    created_by: str | None = None


class AttachmentContent(BaseModel):
    """Internal schema for worker attachment fetch (includes content)."""

    filename: str
    content: str


class RunSourceFile(BaseModel):
    """A file-repository file a run pinned as part of a source.

    ``path`` is relative to the source's folder (the file's name for a
    one-file source). A step's download link for it names ``id``; the worker
    checks the link's SHA-256 against ``sha256``.
    """

    id: UUID
    path: str
    size_bytes: int
    sha256: str


class RunSourceInfo(BaseModel):
    """A source a run pinned when it started: a Git folder or a file-repository folder or file.

    Served to the worker (``GET /internal/runs/{run_id}/sources``) and to the
    run page (``GET /runs/{run_id}/sources``).

    ``kind`` is ``git`` or ``file``. ``repository``, ``ref`` and ``path`` are
    as the step names the source (``ref`` "" for the repository's own branch,
    and always "" for a file repository; ``path`` "" for the root).
    ``resolved_ref`` and ``commit_sha`` are what the run pinned for a Git
    source ("" for a file repository). The archive
    (``GET /internal/runs/{run_id}/sources/{id}/archive``) is a tar of the
    folder's regular files, ``size_bytes`` long, with SHA-256 ``sha256``;
    ``archived`` is false for a file-repository source that steps take by
    download link only, which has no archive (``size_bytes`` is then the
    files' total and ``sha256`` ""). ``files`` lists a file-repository
    source's pinned files for the worker; the run page gets it empty.
    """

    id: UUID
    kind: str
    repository: str
    ref: str
    path: str
    resolved_ref: str
    commit_sha: str
    size_bytes: int
    sha256: str
    file_count: int
    archived: bool = True
    files: list[RunSourceFile] = Field(default_factory=list)


class RunCreate(BaseModel):
    """Request schema for creating/starting a run."""

    model_config = ConfigDict(extra="forbid")

    flow_id: UUID = Field(..., description="Flow definition ID to execute")
    version: int | None = Field(
        None,
        ge=1,
        description="Specific committed version to run (defaults to the current committed version)",
    )
    name: DisplayName | None = Field(None, description="Run name (auto-generated if not provided)")
    related_targets: dict[str, list[UUID]] = Field(
        default_factory=dict,
        description="Related targets by role: { 'hsrp_peer': [uuid, ...] }",
    )
    params: dict[str, Any] = Field(
        default_factory=dict, description="Run parameters (overrides, variables)"
    )


class RunUpdate(BaseModel):
    """Request schema for updating a run."""

    name: DisplayName | None = Field(None, description="Run name")


class PauseRunRequest(BaseModel):
    """Request schema for pausing a run."""

    pause_monitors: bool = Field(
        False,
        description="Whether to also pause active monitors",
    )


class RunWindowUpdateRequest(BaseModel):
    """Move the maintenance window a waiting run waits for.

    ``start`` and ``end`` are ISO 8601 date-times. Without a UTC offset they
    are wall-clock times in ``timezone``.
    """

    start: str = Field(..., min_length=1, max_length=64, description="Window start")
    end: str = Field(..., min_length=1, max_length=64, description="Window end")
    timezone: str = Field(
        "UTC",
        min_length=1,
        max_length=64,
        description="IANA time zone of the window, e.g. Europe/Prague",
    )
    input: str | None = Field(
        None,
        max_length=255,
        description=(
            "The window input to move. Needed only when the run waits for the windows "
            "of several inputs at once."
        ),
    )


class RunWindowStartNowRequest(BaseModel):
    """Start a waiting run before its maintenance window."""

    input: str | None = Field(
        None,
        max_length=255,
        description="The window input to stop waiting for; all of the run's waits when omitted.",
    )


class RunWindowResponse(BaseModel):
    """Result of moving a waiting run's window, or starting it at once."""

    status: Literal["window_moved", "starting"]
    run_id: UUID
    window: dict[str, str] | None = Field(
        None,
        description="The new window (start and end in UTC, and its time zone)",
    )
    previous_window: dict[str, str] | None = Field(
        None,
        description="The window the run waited for before the move",
    )


class WindowWaitSettleRequest(BaseModel):
    """Worker request to end a pending maintenance-window wait."""

    window: dict[str, Any] = Field(..., description="The window the worker waited for")


class StepRun(BaseModel):
    """Response schema for a step run."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    step_id: str
    name: str
    # The step's free-form tags, snapshotted when the step run was created
    # (migration 053), so later edits to the flow never rewrite run history.
    # The alias is load-bearing. The ORM column is ``tags_json``, so without
    # it ``model_validate(step_run)`` finds no ``tags`` attribute and quietly
    # answers with the empty default -- dropping every tag from run detail
    # while the row still holds them.
    tags: dict[str, str] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("tags", "tags_json"),
    )
    handler: str
    sequence: int
    status: StepStatus
    started_at: datetime | None
    finished_at: datetime | None
    attempt: int
    max_attempts: int
    error: str | None
    result_json: dict[str, Any] | None
    worker_id: str | None = None


class RunEvent(BaseModel):
    """Response schema for a run event."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    step_run_id: UUID | None
    ts: datetime
    seq: int
    kind: EventKind
    step_id: str | None
    phase: str | None = Field(None, max_length=80)
    message: str
    attrs: dict[str, Any]
    target_role: str | None
    device_id: UUID | None
    provider_id: str | None = None
    external_id: str | None = None


class RunTarget(BaseModel):
    """Durable run target provenance response."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    step_id: str | None = None
    target_role: str | None = None
    selector_type: str | None = None
    selector_index: int | None = None
    device_id: UUID | None = None
    provider_id: str | None = None
    external_id: str | None = None
    display_name: str | None = None
    attrs: dict[str, Any]
    created_at: datetime


class PaginatedEventsResponse(BaseModel):
    """Paginated response for run events with cursor."""

    events: list[RunEvent]
    next_seq: int | None = None
    has_more: bool = False


class RunArtifact(BaseModel):
    """Response schema for a run artifact."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    step_run_id: UUID | None
    step_id: str | None
    phase: str | None = Field(None, max_length=80)
    kind: ArtifactKind
    name: str
    content_text: str | None
    content_json: dict[str, Any] | None
    # Binary/downloadable artifact metadata (object stored in S3)
    content_object_key: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    # Set when the binary content was purged from object storage; the row is
    # retained so the run detail can show the content as deleted.
    content_deleted_at: datetime | None = None
    created_at: datetime
    target_role: str | None
    device_id: UUID | None


class BinaryArtifactListItem(BaseModel):
    """Response schema for a downloadable binary artifact in the management list."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    content_type: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    created_at: datetime
    run_id: UUID
    run_name: str
    # True when the parent run has been soft-deleted.
    run_deleted: bool = False
    # True when the binary content has been purged from object storage.
    content_deleted: bool = False
    content_deleted_at: datetime | None = None


class BinaryArtifactListResponse(BaseModel):
    """Paginated response schema for the binary artifact management list."""

    items: list[BinaryArtifactListItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    per_page: int = Field(ge=1, le=500)
    total_pages: int = Field(ge=0)
    # Aggregate storage usage (bytes) across all non-deleted binary artifacts.
    total_size_bytes: int = Field(ge=0)


class BinaryArtifactBulkRequest(BaseModel):
    """Request body for bulk binary artifact operations."""

    ids: list[UUID] = Field(min_length=1, max_length=500)


class Run(BaseModel):
    """Response schema for a run."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str  # User-facing run name
    flow_id: UUID | None  # NULL if flow was deleted; use flow_name for audit
    flow_version: int
    flow_name: str
    flow_definition_version: int | None = None  # Which committed version was executed
    workflow_id: str
    temporal_run_id: str | None = None  # Correlation id for tctl/the admin console
    status: RunStatus
    related_targets_json: dict[str, Any]
    display_targets_json: dict[str, Any]  # Display-friendly targets for UI
    params_json: dict[str, Any]
    # Schedule reference (if run was triggered by a schedule)
    schedule_id: UUID | None = None
    schedule_name: str | None = None
    # Webhook reference (if run was triggered by a webhook)
    webhook_endpoint_id: UUID | None = None
    webhook_endpoint_name: str | None = None
    triggers_snapshot_json: dict[str, Any] | None = Field(
        None,
        description="Trigger configuration recorded when the run was created "
        "(schedules and webhooks are live config with no version of their own).",
    )
    # Nested-flow lineage (if this run was triggered by another run)
    parent_run_id: UUID | None = None
    parent_step_run_id: UUID | None = None
    parent_run_name: str | None = None
    parent_run_status: RunStatus | None = None
    parent_flow_id: UUID | None = None
    parent_flow_name: str | None = None
    parent_flow_definition_version: int | None = None
    # Resolved values at run creation
    resolved_inputs_json: dict[str, Any] | None = None
    step_targets_resolved_json: dict[str, Any] | None = None
    # Latest run-scoped variables snapshot ({{ run.vars.* }}). Best-effort:
    # workflow memory is authoritative while the run is live.
    run_vars_json: dict[str, Any] | None = None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error_message: str | None
    failed_at_step_id: str | None
    # Pause/resume state
    is_paused: bool = False
    paused_at: datetime | None = None
    step_mode: bool = Field(
        False,
        description=(
            "Whether the run pauses before each step. Set when a person with `run:debug` "
            "starts it with `step_mode=true`; off once they turn it off."
        ),
    )
    # Audit fields
    created_by: str | None = None
    updated_by: str | None = None
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    shared: bool = Field(
        False,
        description="True when this run belongs to the designated shared "
        "organization rather than the active one (view-only).",
    )


class RunDescendantRef(BaseModel):
    """A run somewhere below a top-level run, named in that run's summary.

    The run list uses it to say where a run failed, or which run is waiting
    for an approval, without loading the run's whole tree.
    """

    run_id: UUID
    run_name: str
    flow_name: str
    flow_definition_version: int | None = None
    status: RunStatus
    depth: int = Field(ge=1, description="1 for a direct child, 2 for a grandchild, and so on.")
    parent_step_name: str | None = Field(
        None,
        description="Name of the step in the parent run that started this run.",
    )
    failed_step_id: str | None = Field(
        None, description="For a failed run: the id of the step it failed at, when recorded."
    )
    failed_step_name: str | None = Field(
        None, description="For a failed run: the name of the step it failed in, when known."
    )


class RunDescendantSummary(BaseModel):
    """What happened in the runs started below a run, however deeply nested.

    Counts every descendant (children, grandchildren and so on) that is not
    deleted. A deleted run hides its own descendants as well, as on the run
    detail page.
    """

    total: int = Field(0, ge=0, description="Number of descendant runs.")
    status_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Descendant runs per status, keyed by run status; "
        "a status no descendant has is left out.",
    )
    first_failure: RunDescendantRef | None = Field(
        None,
        description="The descendant that failed first: the earliest to finish failed, "
        "the deepest on a tie. A failure deep in the tree fails its parents after it, "
        "so this is where the failure started.",
    )
    first_waiting_approval: RunDescendantRef | None = Field(
        None, description="The deepest, then oldest, descendant waiting for an approval."
    )


class RunMaintenanceWindow(BaseModel):
    """The maintenance window a waiting run waits for (start and end in UTC)."""

    start: str = Field(..., description="Window start, ISO 8601 in UTC")
    end: str = Field(..., description="Window end, ISO 8601 in UTC")
    timezone: str = Field("UTC", description="IANA time zone the window was set in")
    message: str | None = Field(None, description="The wait node's message, if it has one")
    input: str | None = Field(None, description="The run input that holds the window")
    step_id: str | None = Field(None, description="The wait node's id in the flow graph")
    start_now: bool = Field(
        False,
        description="True once someone asked to start before the window; the wait ends shortly.",
    )


class RunListItem(BaseModel):
    """Response schema for run list."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str  # User-facing run name
    flow_id: UUID | None  # NULL if flow was deleted
    flow_name: str
    flow_definition_version: int | None = None  # Which committed version was executed
    workflow_id: str
    status: RunStatus
    display_targets_json: dict[str, Any]  # Display-friendly targets for UI
    # Schedule reference (if run was triggered by a schedule)
    schedule_id: UUID | None = None
    schedule_name: str | None = None
    # Webhook reference (if run was triggered by a webhook)
    webhook_endpoint_id: UUID | None = None
    webhook_endpoint_name: str | None = None
    # Nested-flow lineage (if this run was triggered by another run)
    parent_run_id: UUID | None = None
    parent_step_run_id: UUID | None = None
    parent_run_name: str | None = None
    parent_run_status: RunStatus | None = None
    parent_flow_id: UUID | None = None
    parent_flow_name: str | None = None
    parent_flow_definition_version: int | None = None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    duration: float | None = None
    # Audit: actor sub of the user who created the run (None for automated)
    created_by: str | None = None
    deleted_at: datetime | None = None
    shared: bool = Field(
        False,
        description="True when this run belongs to the designated shared "
        "organization rather than the active one (view-only).",
    )
    descendants: RunDescendantSummary | None = Field(
        None,
        description="Summary of the runs started below this one. Filled in only when "
        "the list is called with include_descendants=true.",
    )
    maintenance_window: RunMaintenanceWindow | None = Field(
        None,
        description="The maintenance window the run waits for (the one that opens first "
        "when it waits for several); set while a wait-for-window node of the run waits, "
        "whatever else of the run is still working.",
    )


class RunListResponse(BaseModel):
    """Paginated response schema for run list."""

    items: list[RunListItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    per_page: int = Field(ge=1, le=500)
    total_pages: int = Field(ge=0)


class RunFilterOptions(BaseModel):
    """Distinct values available for the run list's dropdown filters."""

    statuses: list[str] = Field(
        default_factory=list, description="Statuses present among the listed runs"
    )
    flow_names: list[str] = Field(
        default_factory=list, description="Flow names present among the listed runs"
    )
    triggered_by: list[str] = Field(
        default_factory=list,
        description="Trigger kinds present among the listed runs "
        "(subset of: manual, schedule, webhook, subflow)",
    )


class NestedRunSummary(BaseModel):
    """Compact child run metadata for nested-flow navigation in run detail."""

    id: UUID
    name: str
    status: RunStatus
    flow_id: UUID | None = None
    flow_name: str
    flow_definition_version: int | None = None
    parent_step_run_id: UUID | None = None
    parent_step_id: str | None = None
    parent_step_name: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class RunTreeNode(BaseModel):
    """One run below the root of a run tree."""

    id: UUID
    name: str
    parent_run_id: UUID
    parent_step_run_id: UUID | None = None
    parent_step_name: str | None = Field(
        None, description="Name of the step in the parent run that started this run."
    )
    depth: int = Field(ge=1, description="1 for a direct child of the root, 2 below that, ...")
    status: RunStatus
    flow_id: UUID | None = None
    flow_name: str
    flow_definition_version: int | None = None
    display_targets_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration: float | None = Field(None, description="Seconds from start to finish, once finished.")
    child_count: int = Field(
        0,
        ge=0,
        description="Direct children of this run that are not deleted, counted even "
        "when the tree was cut short before them.",
    )


class RunTree(BaseModel):
    """Every run below one run, in display order.

    Nodes come depth first: each run is followed by its children, oldest
    first, so the list reads top to bottom as an indented tree. Deleted runs
    are left out, with everything below them.
    """

    run_id: UUID
    nodes: list[RunTreeNode] = Field(default_factory=list)
    truncated: bool = Field(
        False,
        description="True when the tree holds more runs than max_nodes, or nests deeper "
        "than the depth bound. The shallowest runs are the ones returned.",
    )
    max_nodes: int = Field(ge=1, description="The cap the nodes were limited to.")


class RunForkState(BaseModel):
    """A fork node that split during the run."""

    node_id: str
    branch_count: int


class RunJoinState(BaseModel):
    """Where a join node stands: its latest arrival count and, once fired, its outcome.

    A join inside a loop body fires once per iteration; this is the latest one.
    """

    node_id: str
    arrived: int
    expected: int
    complete: bool
    result: str | None = Field(
        None,
        description=(
            "The outcome the join fired with: 'joined', 'join_failed', or 'cancelled' "
            "when every branch of an any-mode join was cancelled."
        ),
    )


class RunDetail(BaseModel):
    """Response schema for run detail with steps, events, artifacts."""

    run: Run
    step_runs: list[StepRun]
    child_runs: list[NestedRunSummary] = Field(default_factory=list)
    events: list[RunEvent]
    artifacts: list[RunArtifact]
    approvals: list["ApprovalRequest"] = Field(default_factory=list)
    events_truncated: bool = False
    latest_event_seq: int | None = None
    maintenance_windows: list[RunMaintenanceWindow] = Field(
        default_factory=list,
        description="The maintenance windows the run's wait-for-window nodes wait for now.",
    )
    # Built from all of the run's fork/join events, not the `events` window
    # above, so a long run's early forks and joins keep their state.
    fork_states: list[RunForkState] = Field(default_factory=list)
    join_states: list[RunJoinState] = Field(default_factory=list)


# ============================================================
# Schedule Schemas
# ============================================================


# Unsupported cron shortcuts (system-level, not time-based)
_UNSUPPORTED_CRON_SHORTCUTS: set[str] = {"@reboot"}


def _validate_cron_expression(v: str | None) -> str | None:
    """Shared cron expression validation for schemas.

    Rejects unsupported shortcuts (@reboot), 6-field expressions (seconds),
    and the ? character (not supported by cronsim).
    """
    if v:
        stripped = v.strip().lower()
        if stripped in _UNSUPPORTED_CRON_SHORTCUTS:
            raise ValueError(f"'{v.strip()}' is not supported for scheduled jobs")
        # Reject 6-field expressions (with seconds) - scheduler polls at minute granularity
        if len(stripped.split()) == 6:
            raise ValueError(
                "Second-level precision not supported. Use 5 fields: minute hour day month weekday"
            )
        # Reject ? character (cronstrue accepts but cronsim/scheduler does not)
        if "?" in stripped:
            raise ValueError("'?' is not supported. Use '*' for 'any value'")
    return v


class ScheduleCreate(BaseModel):
    """Request schema for creating a schedule."""

    name: DisplayName = Field(...)
    flow_id: UUID = Field(..., description="Flow definition ID to execute")
    version: int | None = Field(
        None,
        ge=1,
        description="Specific version to run (defaults to committed version)",
    )
    schedule_type: ScheduleType = Field(..., description="Schedule cadence type")
    run_at: datetime | None = Field(None, description="Run time for one-time schedules")
    cron_expression: str | None = Field(
        None,
        description="Cron expression for recurring schedules",
    )

    @field_validator("cron_expression")
    @classmethod
    def reject_unsupported_cron_syntax(cls, v: str | None) -> str | None:
        """Reject cron syntax the scheduler cannot run (see :func:`_validate_cron_expression`)."""
        return _validate_cron_expression(v)

    interval_seconds: int | None = Field(
        None,
        ge=60,
        description="Interval in seconds for recurring schedules",
    )
    timezone: str = Field(
        DEFAULT_SCHEDULE_TIMEZONE,
        max_length=64,
        description="IANA timezone for display (execution always uses UTC)",
    )
    related_targets: dict[str, list[UUID]] = Field(
        default_factory=dict,
        description="Related targets by role: { 'hsrp_peer': [uuid, ...] }",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Run parameters (overrides, variables)",
    )
    enabled: bool = Field(
        DEFAULT_SCHEDULE_ENABLED,
        description="Whether the schedule starts enabled",
    )

    @model_validator(mode="after")
    def validate_schedule_fields(self) -> "ScheduleCreate":
        """Require timing fields consistent with ``schedule_type``.

        One-time schedules need ``run_at`` (and no cron/interval); recurring
        schedules need ``cron_expression`` or ``interval_seconds`` (and no
        ``run_at``).
        """
        if self.schedule_type == ScheduleType.ONE_TIME:
            if not self.run_at:
                raise ValueError("run_at is required for one-time schedules")
            if self.cron_expression:
                raise ValueError("cron_expression is not applicable for one-time schedules")
            if self.interval_seconds:
                raise ValueError("interval_seconds is not applicable for one-time schedules")
        if self.schedule_type == ScheduleType.RECURRING:
            if self.run_at:
                raise ValueError("run_at is not applicable for recurring schedules")
            if not self.cron_expression and not self.interval_seconds:
                raise ValueError("cron_expression or interval_seconds is required for recurring")
        return self


class ScheduleUpdate(BaseModel):
    """Request schema for updating a schedule."""

    name: DisplayName | None = Field(None)
    version: int | None = Field(None, ge=1, description="Specific version to run")
    run_at: datetime | None = Field(None, description="Run time for one-time schedules")
    cron_expression: str | None = Field(None, description="Cron expression for recurring")

    @field_validator("cron_expression")
    @classmethod
    def reject_unsupported_cron_syntax(cls, v: str | None) -> str | None:
        """Reject cron syntax the scheduler cannot run (see :func:`_validate_cron_expression`)."""
        return _validate_cron_expression(v)

    interval_seconds: int | None = Field(None, ge=60, description="Interval for recurring")
    related_targets: dict[str, list[UUID]] | None = Field(
        None,
        description="Related targets by role",
    )
    params: dict[str, Any] | None = Field(None, description="Run parameters")
    enabled: bool | None = Field(None, description="Enable or disable schedule")


class Schedule(BaseModel):
    """Response schema for schedules."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    flow_id: UUID | None
    flow_name: str
    flow_definition_version: int | None = None
    schedule_type: ScheduleType
    status: ScheduleStatus
    run_at: datetime | None
    cron_expression: str | None
    interval_seconds: int | None
    timezone: str = "UTC"
    related_targets_json: dict[str, Any]
    params_json: dict[str, Any]
    last_run_at: datetime | None
    next_run_at: datetime | None
    last_error: str | None = Field(
        None,
        description=(
            "Why the last automated trigger produced no run; cleared when the "
            "schedule next starts one."
        ),
    )
    last_error_at: datetime | None = Field(
        None, description="When the failure in last_error was recorded"
    )
    created_at: datetime
    updated_at: datetime | None
    created_by: str | None = None
    updated_by: str | None = None
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    shared: bool = Field(
        False,
        description="True when this schedule belongs to the designated shared "
        "organization rather than the active one (view-only).",
    )


class ScheduleListItem(BaseModel):
    """Response schema for schedule list."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    flow_id: UUID | None
    flow_name: str
    flow_definition_version: int | None = None
    schedule_type: ScheduleType
    status: ScheduleStatus
    run_at: datetime | None
    cron_expression: str | None
    interval_seconds: int | None
    timezone: str = "UTC"
    last_run_at: datetime | None
    next_run_at: datetime | None
    last_error: str | None = Field(
        None,
        description=(
            "Why the last automated trigger produced no run; cleared when the "
            "schedule next starts one."
        ),
    )
    last_error_at: datetime | None = Field(
        None, description="When the failure in last_error was recorded"
    )
    created_at: datetime
    deleted_at: datetime | None = None
    shared: bool = Field(
        False,
        description="True when this schedule belongs to the designated shared "
        "organization rather than the active one (view-only).",
    )


class ScheduleTriggerResponse(BaseModel):
    """Response schema for triggering a schedule run."""

    schedule_id: UUID
    schedule_name: str | None = None
    flow_name: str | None = None
    run_id: UUID
    workflow_id: str


class DueScheduleItem(BaseModel):
    """Single due schedule item with schedule and flow metadata."""

    schedule_id: UUID
    schedule_name: str
    flow_name: str


class DueSchedulesResponse(BaseModel):
    """Response schema containing a ``schedules`` array of due schedule objects."""

    schedules: list[DueScheduleItem] = Field(
        default_factory=list,
        description=(
            "Array of due schedules. Each item contains schedule_id (UUID), "
            "schedule_name, and flow_name."
        ),
    )


class MaintenanceJobRunSummary(BaseModel):
    """Summary for a maintenance job that ran during a tick."""

    name: str
    status: MaintenanceJobStatus
    scanned: int = 0
    affected: int = 0
    duration_ms: int = 0
    error: str | None = None
    notes: dict[str, Any] = Field(default_factory=dict)


class MaintenanceJobSkipSummary(BaseModel):
    """Summary for a maintenance job skipped during a tick."""

    name: str
    reason: str
    next_run_at: DateTimeUTC | None = None


class MaintenanceTickResponse(BaseModel):
    """Response for an internal maintenance tick."""

    ran: list[MaintenanceJobRunSummary]
    skipped: list[MaintenanceJobSkipSummary]


class MaintenanceJobRead(BaseModel):
    """Read-only admin view of a registered maintenance job."""

    name: str
    description: str
    enabled: bool
    interval_seconds: int
    lease_seconds: int
    last_status: MaintenanceJobStatus | None = None
    last_started_at: DateTimeUTC | None = None
    last_finished_at: DateTimeUTC | None = None
    next_run_at: DateTimeUTC | None = None
    last_duration_ms: int = 0
    last_scanned: int = 0
    last_affected: int = 0
    last_error: str | None = None
    notes: dict[str, Any] = Field(default_factory=dict)
    is_overdue: bool = False
    is_running_stale: bool = False
    health: MaintenanceJobHealth


class MaintenanceJobsResponse(BaseModel):
    """Response for listing registered maintenance jobs and last-run state."""

    jobs: list[MaintenanceJobRead]


class CronValidationRequest(BaseModel):
    """Request schema for validating a cron expression."""

    expression: str
    count: int = 5  # Number of next occurrences to return


class CronValidationResponse(BaseModel):
    """Response schema for cron validation results."""

    is_valid: bool
    normalized_expression: str | None = None
    explain: str | None = None
    next_occurrences_utc: list[str] = []
    error: str | None = None


# ============================================================
# Approval Schemas
# ============================================================


class ApprovalRequest(BaseModel):
    """Response schema for an approval request."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    step_run_id: UUID | None
    step_id: str
    title: str
    message: str | None
    status: ApprovalStatus
    requested_at: DateTimeUTC
    decided_at: DateTimeUTC | None
    decided_by: str | None
    decision_comment: str | None
    timeout_seconds: int | None
    meta_json: dict[str, Any]
    kind: ApprovalKind = ApprovalKind.APPROVAL
    options: list[DecisionOption] = Field(
        default_factory=list, description="Options a decision request offers (empty for approvals)"
    )
    chosen_option: str | None = Field(
        None, description="ID of the option picked, once a decision request is decided"
    )
    source: ApprovalSource = Field(
        ApprovalSource.INTERNAL,
        description="Who decides it: a person in Hegemony or an external system",
    )
    external_provider: str | None = Field(
        None, description="Approval provider id of an external request (e.g. 'jira')"
    )
    external_ref: str | None = Field(None, description="The provider's reference to its ticket")
    external_url: str | None = Field(None, description="Link to the ticket in the provider")
    external_checked_at: DateTimeUTC | None = Field(
        None, description="When the worker last checked the provider"
    )
    external_error: str | None = Field(
        None, description="The error the last check reported (null: the last check succeeded)"
    )


class ApprovalDecisionRequest(BaseModel):
    """Request schema for making an approval decision.

    An approval (kind ``approval``) takes ``approve`` or ``reject``. A decision
    request (kind ``decision``) takes ``choose`` with the picked ``option``.
    """

    decision: str = Field(
        ...,
        pattern="^(approve|reject|choose)$",
        description="'approve' or 'reject' an approval, or 'choose' an option of a decision",
    )
    option: str | None = Field(
        None,
        max_length=50,
        description="ID of the option picked; required with 'choose', refused otherwise",
    )
    comment: str | None = Field(None, description="Optional comment for the decision")


class ApprovalListItem(BaseModel):
    """Response schema for approval list with run context."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    step_run_id: UUID | None
    step_id: str
    title: str
    message: str | None
    status: ApprovalStatus
    requested_at: DateTimeUTC
    decided_at: DateTimeUTC | None
    decided_by: str | None
    decision_comment: str | None
    timeout_seconds: int | None
    meta_json: dict[str, Any]
    kind: ApprovalKind = ApprovalKind.APPROVAL
    options: list[DecisionOption] = Field(default_factory=list)
    chosen_option: str | None = None
    source: ApprovalSource = Field(
        ApprovalSource.INTERNAL,
        description="Who decides it: a person in Hegemony or an external system",
    )
    external_provider: str | None = Field(
        None, description="Approval provider id of an external request (e.g. 'jira')"
    )
    external_ref: str | None = Field(None, description="The provider's reference to its ticket")
    external_url: str | None = Field(None, description="Link to the ticket in the provider")
    external_checked_at: DateTimeUTC | None = Field(
        None, description="When the worker last checked the provider"
    )
    external_error: str | None = Field(
        None, description="The error the last check reported (null: the last check succeeded)"
    )
    # Run context for display
    run_name: str | None = None
    flow_name: str | None = None


class ApprovalListResponse(BaseModel):
    """Paginated response schema for approval list."""

    items: list[ApprovalListItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    per_page: int = Field(ge=1, le=500)
    total_pages: int = Field(ge=0)


class ApprovalNotificationTemplates(BaseModel):
    """Default Jinja templates used to render approval notifications."""

    title: str = Field(description="Default notification title template")
    body: str = Field(description="Default notification body template")


class ApprovalNodeDefaultsResponse(BaseModel):
    """Editor defaults for the approval flow node.

    Lets the UI prefill/reset the approval node's notification template fields
    from the backend single source of truth instead of a duplicated constant.
    """

    notification_templates: ApprovalNotificationTemplates


class FlowNotificationDefaultsResponse(BaseModel):
    """Editor defaults for flow-level notification subscriptions.

    Lets Flow Settings prefill/reset the shared run-event notification templates
    (overridable per flow) from the backend single source of truth.
    """

    notification_templates: ApprovalNotificationTemplates


class CreateRunResponse(BaseModel):
    """Response schema for run creation."""

    run_id: UUID
    workflow_id: str


# ============================================================
# Inventory provider schemas
# ============================================================


class ProviderErrorEnvelopeSchema(BaseModel):
    """A provider failure, carrying only detail that is safe to return to a client."""

    provider_id: str
    provider_type: str
    operation: str
    resource_type: str | None = None
    code: str
    message: str
    retryable: bool = False
    cause_chain: list[str] = Field(default_factory=list)
    safe_details: dict[str, Any] = Field(default_factory=dict)


class InventoryProviderTypeInfo(BaseModel):
    """One registered inventory provider type, with the schema its config must match."""

    provider_type: str
    display_name: str
    capabilities: list[str]
    supported_resources: list[str]
    config_schema: dict[str, Any]
    default_config: dict[str, Any] = Field(default_factory=dict)
    description: str | None = None


class InventoryProviderTypesResponse(BaseModel):
    """The inventory provider types this instance can create."""

    items: list[InventoryProviderTypeInfo]


# ============================================================
# Secret backend type schemas
# ============================================================


class SecretBackendTypeInfo(BaseModel):
    """One registered secret backend type, with the schema its config must match."""

    backend_type: str
    display_name: str
    description: str | None = None
    config_schema: dict[str, Any]
    default_config: dict[str, Any] = Field(default_factory=dict)
    # Hidden types are still returned (edit forms need their schemas) but are excluded
    # from create-time type pickers.
    hidden: bool = False


class SecretBackendTypesResponse(BaseModel):
    """The secret backend types this instance can create."""

    items: list[SecretBackendTypeInfo]


class StepHandlerTargeting(BaseModel):
    """Which target selectors the flow editor offers for a handler's steps."""

    roles: bool = True
    ips: bool = True
    multi_role: bool = True


class StepHandlerTypeInfo(BaseModel):
    """A registered step-handler type (in-tree or plugin-supplied).

    ``config_schema`` is the handler's pydantic config model as JSON schema,
    carrying the x_widget / x_show_when / x_hide_when / x_disabled_when field
    extensions the flow editor renders from.
    """

    handler_id: str
    display_name: str
    description: str | None = None
    category: str | None = None
    supported_kinds: list[str]
    targeting: StepHandlerTargeting
    config_schema: dict[str, Any]
    default_config: dict[str, Any] = Field(default_factory=dict)
    # Hidden handlers are still returned (existing steps need their schemas) but are
    # excluded from the editor's add-step picker.
    hidden: bool = False
    # Whether the handler's installed wheel ships a documentation page the
    # editor can fetch from GET /flows/step-handler-types/{handler_id}/docs.
    has_docs: bool = False
    # Whether the handler's steps launch containers on the sandbox; the editor
    # renders the egress policy editor for them.
    container_backed: bool = False
    default_timeout_seconds: int | None = Field(
        None,
        description=(
            "The handler's built-in step timeout in seconds, used when neither the step "
            "nor the flow sets one; null means the engine's default applies."
        ),
    )
    run_timeout_field: str | None = Field(
        None,
        description=(
            "The config field holding the handler's own time limit in seconds, if it has "
            "one. A step that sets it gets a step timeout of at least that limit plus "
            "run_timeout_margin_seconds, whatever its timeout override or the flow "
            "default says."
        ),
    )
    run_timeout_margin_seconds: int = Field(
        DEFAULT_RUN_TIMEOUT_MARGIN_SECONDS,
        description=(
            "Seconds the step timeout must exceed the handler's own time limit by, so "
            "the step can save its output and report back after that limit."
        ),
    )


class StepTagKeySuggestion(BaseModel):
    """One tag key the flow editor can suggest, with the values seen under it."""

    key: str = Field(..., description="Tag key, e.g. 'env'")
    builtin: bool = Field(
        ...,
        description=(
            "Whether the key is one of the conventional keys (phase, kind) the "
            "editor always offers; its values are suggestions, not a vocabulary"
        ),
    )
    values: list[str] = Field(default_factory=list, description="Values suggested under this key")


class StepTagSuggestionsResponse(BaseModel):
    """Tag keys this organization's flows already use, plus the conventional ones."""

    keys: list[StepTagKeySuggestion]


class StepHandlerTypesResponse(BaseModel):
    """The step handler types registered on this instance."""

    items: list[StepHandlerTypeInfo]


class StepHandlerDocResponse(BaseModel):
    """One handler's plugin-shipped documentation page.

    ``markdown`` is sanitized server-side (HTML comments and raw HTML dropped,
    images reduced to alt text, mermaid replaced by a placeholder); the UI
    renders it in a visibly attributed frame and blocks images and raw HTML
    again. ``distribution``/``version`` name the wheel for attribution.
    """

    handler_id: str
    markdown: str
    source_package: str
    distribution: str | None = None
    version: str | None = None


class SecretBackendItemsResponse(BaseModel):
    """One level of a backend's contents, for browsing.

    Entries ending with "/" are containers (list further by appending them to ``path``);
    other entries are readable secret paths.
    """

    path: str
    entries: list[str]


class InventoryObjectTypeUIHints(BaseModel):
    """Presentation hints a provider supplies for one inventory object type."""

    icon: str | None = None
    columns: list[str] = Field(default_factory=list)
    detail_layout: list[str] = Field(default_factory=list)
    search_fields: list[str] = Field(default_factory=list)
    default_sort: str | None = None
    custom_component: str | None = None


class InventoryObjectTypeRelationshipManifest(BaseModel):
    """One relationship an inventory object type may expose."""

    rel: str
    target_object_type: str
    label: str | None = None
    many: bool = False


class InventoryObjectTypeManifest(BaseModel):
    """Schema-driven UI manifest for a registered inventory object type."""

    id: str
    display_name: str
    plural: str | None = None
    description: str | None = None
    group: str | None = Field(
        None,
        description=(
            "Family this type belongs to, as the plugin names it (e.g. 'IPAM'). The UI "
            "groups a long type list under these; null groups with the rest."
        ),
    )
    field_schema: dict[str, Any] = Field(default_factory=dict)
    query_schema: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Provider-advertised JSON Schema for collection filters. Unlike field_schema, "
            "this includes only queryable fields and source lookup expressions."
        ),
    )
    identity_keys: list[str] = Field(default_factory=list)
    relationships: list[InventoryObjectTypeRelationshipManifest] = Field(default_factory=list)
    ui: InventoryObjectTypeUIHints = Field(default_factory=InventoryObjectTypeUIHints)


class InventoryObjectTypesResponse(BaseModel):
    """The inventory object types providers on this instance can sync."""

    items: list[InventoryObjectTypeManifest]


class InventoryObjectTypeCountsResponse(BaseModel):
    """How many objects of each object type this organization holds."""

    counts: dict[str, int] = Field(default_factory=dict)


class InventoryObjectRead(BaseModel):
    """A provider-synced inventory object other than a site or a device."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    object_type: str
    provider_id: str
    external_id: str | None = None
    name: str
    display_name: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    descriptive: dict[str, Any] = Field(default_factory=dict)
    relationships: list[dict[str, Any]] = Field(default_factory=list)
    sync_status: str
    maintenance_state: str
    last_seen_at: DateTimeUTC | None = None
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None = None


class InventoryObjectListResponse(BaseModel):
    """One page of inventory objects."""

    items: list[InventoryObjectRead]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    per_page: int = Field(ge=1, le=500)
    total_pages: int = Field(ge=0)


class InventoryReferenceGroup(BaseModel):
    """Objects of one type that point at a target through one relationship."""

    object_type: str = Field(description="Type of the objects that carry the edge")
    rel: str = Field(description="The relationship name on those objects")
    count: int = Field(ge=0, description="How many active objects carry it")


class InventoryReferencedBy(BaseModel):
    """What points at one inventory object, grouped by source type and relationship."""

    groups: list[InventoryReferenceGroup]
    total: int = Field(ge=0, description="Distinct active objects pointing at the target")


class InventoryReferencingObject(InventoryObjectRead):
    """An object pointing at the target, with the device or site projected from it."""

    device_id: UUID | None = Field(
        None, description="The device projected from this object, if any"
    )
    site_id: UUID | None = Field(None, description="The site projected from this object, if any")


class InventoryReferencingListResponse(BaseModel):
    """One page of the objects of one type that point at a target."""

    items: list[InventoryReferencingObject]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    per_page: int = Field(ge=1, le=500)
    total_pages: int = Field(ge=0)


class InventoryPluginInfo(BaseModel):
    """An installed inventory plugin distribution."""

    name: str
    distribution: str | None = None
    version: str | None = None


class InventoryPluginsResponse(BaseModel):
    """Installed out-of-tree inventory plugins + the types they register."""

    plugins: list[InventoryPluginInfo]
    provider_types: list[str] = Field(default_factory=list)
    object_types: list[str] = Field(default_factory=list)


class InstalledPluginInfo(BaseModel):
    """Identity of one installed out-of-tree plugin wheel (entry point).

    ``version`` is what is installed on disk right now; ``loaded``/``loaded_version``
    reflect what this API process registered at startup. A wheel installed, upgraded or
    removed after startup sets ``restart_required`` (workers load plugins the same way, so
    restart them too). A wheel that raised while loading is ``failed`` instead: a restart
    alone would fail the same way.
    """

    name: str
    distribution: str | None = None
    version: str | None = Field(
        None, description="Version on disk; null when removed since startup, or unknown"
    )
    summary: str | None = Field(None, description="The package's own one-line description")
    state: InstalledPluginState
    loaded: bool = False
    loaded_version: str | None = None
    restart_required: bool = False
    load_error: str | None = Field(
        None,
        description=(
            "Why the plugin failed to load. Null for callers who are not platform admins: "
            "the text can name internal paths and hosts."
        ),
    )


class InstalledPluginTypeInfo(BaseModel):
    """Standardized metadata for one type registered by a plugin group.

    The core fields (type_name, display_name, description, config_fields) apply to every
    subsystem; the remaining fields are subsystem-specific and keep their defaults where
    not applicable (hidden: secret-backend legacy aliases and internal step handlers;
    base_transport: notification presets; capabilities/supported_resources: inventory
    providers; has_docs: step handlers).
    """

    type_name: str
    plugin: str | None = Field(
        None, description="Name of the plugin that registered the type; null when none did"
    )
    display_name: str
    description: str | None = None
    config_fields: list[str] = Field(default_factory=list)
    hidden: bool = False
    base_transport: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    supported_resources: list[str] = Field(default_factory=list)
    has_docs: bool = False


class InstalledPluginGroup(BaseModel):
    """Installed plugins for one entry-point group, plus the types registered in-process.

    One plugin may register several types (e.g. the vault wheel registers three); each
    type names its plugin in ``plugin``.
    """

    group: str
    label: str
    plugins: list[InstalledPluginInfo]
    types: list[InstalledPluginTypeInfo] = Field(default_factory=list)


class InstalledPluginsResponse(BaseModel):
    """Installed out-of-tree plugins across all pluggable subsystems."""

    groups: list[InstalledPluginGroup]


class ExtensionPageColumnRead(BaseModel):
    """A table column or detail field of an extension page."""

    model_config = ConfigDict(from_attributes=True)

    key: str
    label: str
    format: Literal["text", "code", "number", "bytes", "datetime", "boolean", "badge", "progress"]


class ExtensionPageInputRead(BaseModel):
    """A form input of an extension page; its value is sent under ``key``."""

    model_config = ConfigDict(from_attributes=True)

    key: str
    label: str
    type: Literal["text", "textarea", "number", "boolean", "select", "file"]
    required: bool
    options: list[str]
    help: str
    accept: str = Field(description="A file input's accepted types; empty accepts any.")


class ExtensionPageLinkRead(BaseModel):
    """A link to another page of the same extension, with its URL query parameters."""

    model_config = ConfigDict(from_attributes=True)

    label: str
    page: str
    params: dict[str, str]
    when: list[str] = Field(
        description="Conditions on the row or object, all of which must hold for it to show."
    )


class ExtensionPageActionRead(BaseModel):
    """A button that calls one of the extension's own routes."""

    model_config = ConfigDict(from_attributes=True)

    label: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    query: dict[str, str]
    confirm: str
    destructive: bool
    next_page: str
    when: list[str] = Field(
        description="Conditions on the row or object, all of which must hold for it to show."
    )
    download: bool = Field(description="A GET that saves what the route answers as a file.")


class ExtensionPageRead(BaseModel):
    """One page of an extension, described as data and drawn by the web app.

    Paths are the extension's declared route templates; ``{name}``
    placeholders and query parameters are filled by value key, from the row
    or loaded object first and then from the page's URL query parameters.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    kind: Literal["table", "detail", "form"]
    description: str
    source: str
    source_query: dict[str, str]
    items_key: str
    item_key: str = Field(
        description="A table's field that identifies each item; empty for the row's position."
    )
    columns: list[ExtensionPageColumnRead]
    row_link: ExtensionPageLinkRead | None = None
    row_actions: list[ExtensionPageActionRead]
    links: list[ExtensionPageLinkRead]
    actions: list[ExtensionPageActionRead]
    inputs: list[ExtensionPageInputRead]
    submit: ExtensionPageActionRead | None = None
    refresh_seconds: int = Field(
        ge=0,
        le=EXTENSION_MAX_REFRESH_SECONDS,
        description=(
            "How often the page reloads its data while open, in seconds: 0 never, "
            f"otherwise {EXTENSION_MIN_REFRESH_SECONDS} to {EXTENSION_MAX_REFRESH_SECONDS}."
        ),
    )


class ExtensionMenuItemRead(BaseModel):
    """A sidebar entry that opens one of the extension's pages."""

    model_config = ConfigDict(from_attributes=True)

    label: str
    page: str
    group: Literal["runtime", "build", "resources", "artifacts", "inventory", "extensions"]
    icon: str


class ExtensionRead(BaseModel):
    """An enabled extension, as every signed-in user's navigation sees it."""

    id: str
    name: str
    description: str
    version: str | None = None
    pages: list[ExtensionPageRead]
    menu: list[ExtensionMenuItemRead]


class ExtensionListResponse(BaseModel):
    """The extensions enabled on this platform, sorted by id."""

    items: list[ExtensionRead]


class ExtensionAdminRead(BaseModel):
    """One installed extension, with its switch, as a platform admin manages it.

    ``state`` is ``refused`` when the platform will not run the package (an
    incompatible contract, permissions that collide with another's, a failed
    registration); ``reason`` then says why, and the extension cannot be
    enabled until the package is fixed and the API restarted. A refused
    extension keeps its stored switch: ``enabled`` is what the admin chose.
    """

    id: str
    name: str
    description: str
    distribution: str | None = None
    version: str | None = None
    state: Literal["enabled", "disabled", "refused"]
    enabled: bool
    reason: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None


class ExtensionAdminListResponse(BaseModel):
    """Every installed extension, refused ones included, sorted by id."""

    items: list[ExtensionAdminRead]


class ExtensionUpdate(BaseModel):
    """Enable or disable an installed extension, platform-wide."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class InventoryProviderConfigCreate(BaseModel):
    """Request schema for creating an inventory provider."""

    model_config = ConfigDict(extra="forbid")

    # Open set: validated against the inventory provider registry (built-in +
    # plugin-supplied types) in the router, not a closed Literal.
    provider_type: str = Field(..., min_length=1, max_length=50, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(..., min_length=1, max_length=100, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    sync_interval_seconds: int = Field(
        default=1800,
        ge=0,
        le=86400 * 7,
        description="Per-provider auto-sync interval. 0 disables scheduled syncs.",
    )
    object_types: list[str] | None = Field(
        default=None,
        description=(
            "Object types beyond devices and sites this provider syncs, e.g. "
            "['ip_prefix', 'vlan']; each must be one the provider type serves. Null "
            "means every type it serves; an empty list syncs devices and sites only."
        ),
    )
    delta_sync_enabled: bool = Field(
        default=False,
        description="Ask this provider what changed since the last sync rather than for everything, where it declares it can answer that. Off by default, and off for every provider that predates the option: a delta read cannot see a deletion, so it only works alongside the full reconcile below.",
    )
    full_reconcile_interval_seconds: int = Field(
        default=86400,
        ge=0,
        le=86400 * 7,
        description="How long this provider may go without reading a family in full, and so the longest a record deleted at the source can linger before the platform notices it is gone. 0 reconciles on every pass, which is the same as switching delta off.",
    )
    step_sync_enabled: bool = Field(
        default=False,
        description="Let a flow step (inventory.sync) start a sync of this provider. Starting a sync is an admin action and flows are written by editors, so this is off by default.",
    )


class InventoryProviderConfigUpdate(BaseModel):
    """Request schema for updating an inventory provider; omitted fields are left alone."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    config: dict[str, Any] | None = None
    sync_interval_seconds: int | None = Field(default=None, ge=0, le=86400 * 7)
    delta_sync_enabled: bool | None = Field(
        default=None,
        description="Ask this provider what changed since the last sync rather than for everything, where it declares it can answer that. Off by default, and off for every provider that predates the option: a delta read cannot see a deletion, so it only works alongside the full reconcile below.",
    )
    full_reconcile_interval_seconds: int | None = Field(
        default=None,
        ge=0,
        le=86400 * 7,
        description="How long this provider may go without reading a family in full, and so the longest a record deleted at the source can linger before the platform notices it is gone. 0 reconciles on every pass, which is the same as switching delta off.",
    )
    step_sync_enabled: bool | None = Field(
        default=None,
        description="Let a flow step (inventory.sync) start a sync of this provider. Starting a sync is an admin action and flows are written by editors, so this is off by default.",
    )
    object_types: list[str] | None = Field(
        default=None,
        description=(
            "Object types beyond devices and sites to sync. Omit to leave the "
            "selection alone; send null to go back to every type the provider serves; "
            "an empty list syncs devices and sites only. Rows of a deselected type "
            "are marked stale on the next sync."
        ),
    )


class InventoryProviderConfigRead(BaseModel):
    """An inventory provider's configuration, with secrets redacted.

    Also carries the outcome of the provider's last connectivity test and its
    last sync, so a caller can render provider health without a second request.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    provider_type: str
    name: str
    enabled: bool
    config_version: int
    config_redacted: dict[str, Any] = Field(default_factory=dict)
    config_valid: bool = Field(
        True,
        description=(
            "False when the stored config no longer validates against the installed "
            "provider plugin; config_redacted is then empty and config_errors says why"
        ),
    )
    config_errors: list[str] = Field(
        default_factory=list,
        description="Field-level validation errors for a stored config that does not validate",
    )
    last_tested_at: DateTimeUTC | None = None
    last_test_ok: bool | None = None
    last_test_error: str | None = None
    sync_interval_seconds: int = 0
    delta_sync_enabled: bool = Field(
        default=False,
        description="Ask this provider what changed since the last sync rather than for everything, where it declares it can answer that. Off by default, and off for every provider that predates the option: a delta read cannot see a deletion, so it only works alongside the full reconcile below.",
    )
    full_reconcile_interval_seconds: int = Field(
        default=86400,
        description="How long this provider may go without reading a family in full, and so the longest a record deleted at the source can linger before the platform notices it is gone. 0 reconciles on every pass, which is the same as switching delta off.",
    )
    step_sync_enabled: bool = Field(
        default=False,
        description="Let a flow step (inventory.sync) start a sync of this provider. Starting a sync is an admin action and flows are written by editors, so this is off by default.",
    )
    object_types: list[str] | None = Field(
        default=None,
        description=(
            "Object types beyond devices and sites this provider syncs; null means "
            "every type the provider type serves"
        ),
    )
    served_object_types: list[str] = Field(
        default_factory=list,
        description=(
            "Every object type this provider could sync: what its plugin declares plus "
            "what this instance reported when it described itself. The plugin's list is "
            "identical for every provider of a type, so on its own it can never name a "
            "family only this instance has"
        ),
    )
    last_sync_at: DateTimeUTC | None = None
    last_sync_status: Literal["running", "ok", "partial", "error"] | None = None
    last_sync_error: str | None = None
    next_sync_at: DateTimeUTC | None = None
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None = None
    created_by: str | None = None
    updated_by: str | None = None
    deleted_at: DateTimeUTC | None = None
    deleted_by: str | None = None


class InventoryProviderConfigListResponse(BaseModel):
    """The inventory providers configured for this tenant."""

    items: list[InventoryProviderConfigRead]


class InventoryProviderInventorySummary(BaseModel):
    """How many records one inventory provider owns, by kind."""

    provider_id: str
    provider_exists: bool
    provider_deleted: bool = False
    provider_type: str | None = None
    provider_name: str | None = None
    device_count: int = 0
    site_count: int = 0
    object_count: int = 0
    sync_history_count: int = 0
    total_count: int = 0


class InventoryProviderInventorySummaryListResponse(BaseModel):
    """Owned-record counts for every inventory provider."""

    items: list[InventoryProviderInventorySummary]


class InventoryProviderInventoryPurgeResponse(InventoryProviderInventorySummary):
    """What a provider inventory purge removed, and when."""

    purged_at: DateTimeUTC


class InventoryProviderTestResponse(BaseModel):
    """Outcome of an inventory provider connectivity test."""

    ok: bool
    provider_id: str
    provider_type: str
    latency_ms: int | None = None
    message: str | None = None
    error: ProviderErrorEnvelopeSchema | dict[str, Any] | None = None
    safe_details: dict[str, Any] = Field(default_factory=dict)


class InventorySyncHistoryItem(BaseModel):
    """One recorded provider sync run, with its per-item counts."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    provider_config_id: str
    trigger_source: Literal["manual", "tick", "startup", "flow"] = Field(
        ...,
        description="Who started the sync: a person (manual), the schedule (tick), the "
        "API's startup, or a flow step (flow, inventory.sync)",
    )
    status: Literal["running", "ok", "partial", "error"] = Field(
        ...,
        description="'partial' means devices and sites synced but at least one object "
        "type failed; error_detail names each failed type.",
    )
    started_at: DateTimeUTC
    finished_at: DateTimeUTC | None = None
    duration_ms: int | None = None
    items_added: int = 0
    items_updated: int = 0
    items_unchanged: int = 0
    items_stale: int = 0
    items_restored: int = 0
    sites_added: int = 0
    sites_updated: int = 0
    sites_stale: int = 0
    sites_restored: int = 0
    error_message: str | None = None
    error_detail: dict[str, Any] | None = Field(
        None,
        description="For a partial run, one failure envelope per object type that failed "
        "(code, message, retryable, cause_chain, safe_details), keyed by object type.",
    )
    error_code: str | None = None
    retryable: bool | None = None


class InventoryProjectionPlanEntry(BaseModel):
    """What one binding would contribute, from the objects stored right now."""

    object_type: str
    target: Literal["device", "site"]
    external_id_prefix: str = ""
    source_objects: int = Field(
        0, description="Live objects of this family the platform currently holds."
    )
    projects: int = Field(0, description="How many of them would become a row.")
    skipped: int = Field(
        0,
        description="How many would not. A device needs a management address, and an "
        "object without one is not a device any run could reach.",
    )


class InventoryProjectionPlanTarget(BaseModel):
    """What projection would do to one of the platform's own tables."""

    target: Literal["device", "site"]
    existing: int = Field(0, description="Rows this provider owns in that table today.")
    kept: int = Field(
        0,
        description="Existing rows a projected id matches. They are updated in place and "
        "keep their identity, and everything referring to it.",
    )
    superseded: int = Field(
        0,
        description="Existing rows nothing projected matches. They are not deleted: the "
        "first sync after projection begins simply stops reporting them, so they go "
        "stale like any row whose source dropped it. A large number here means the "
        "estate is about to be replaced rather than re-keyed.",
    )
    created: int = Field(0, description="Projected ids with no existing row.")


class InventoryProjectionPlan(BaseModel):
    """What the next sync would do, computed without doing any of it.

    Describes this moment only: a family that has never synced has nothing stored to
    plan from, and says so by counting zero rather than by guessing.
    """

    entries: list[InventoryProjectionPlanEntry] = Field(default_factory=list)
    targets: list[InventoryProjectionPlanTarget] = Field(default_factory=list)


class InventoryProviderDiscoveryResponse(BaseModel):
    """What asking one provider to describe its own instance changed.

    The lists name object types rather than counting them: an operator who has just been
    told a family disappeared needs to know which one, because that is the family whose
    selection will now sync nothing.
    """

    provider_id: str
    source_version: str | None = Field(
        None, description="The instance's own version; a description is only valid for it."
    )
    added: list[str] = Field(default_factory=list, description="Object types newly discovered.")
    updated: list[str] = Field(
        default_factory=list, description="Object types re-described by this run."
    )
    unchanged: list[str] = Field(
        default_factory=list, description="Object types whose stored description is unchanged."
    )
    removed: list[str] = Field(
        default_factory=list,
        description="Object types this instance no longer serves, now forgotten.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Shapes the provider could not interpret; each is something the "
        "instance serves and the plugin does not yet understand.",
    )
    projection_plan: InventoryProjectionPlan = Field(
        default_factory=InventoryProjectionPlan,
        description="What projecting the bindings this run stored would do to the "
        "devices and sites tables. Discovery stores bindings and the next scheduled "
        "sync begins projecting, so this is the one moment between the platform "
        "learning what these families mean and acting on it.",
    )


class InventoryProviderSyncTriggerResponse(BaseModel):
    """Outcome of a sync run triggered on demand for one provider."""

    history_id: UUID
    provider_id: str
    status: Literal["running", "ok", "partial", "error"]
    started_at: DateTimeUTC
    finished_at: DateTimeUTC | None = None
    duration_ms: int | None = None
    items_added: int = 0
    items_updated: int = 0
    items_unchanged: int = 0
    items_stale: int = 0
    items_restored: int = 0
    sites_added: int = 0
    sites_updated: int = 0
    sites_stale: int = 0
    sites_restored: int = 0
    error_message: str | None = None
    error_detail: dict[str, Any] | None = None


class InventoryProviderSyncHistoryResponse(BaseModel):
    """The recorded sync runs for one inventory provider."""

    items: list[InventorySyncHistoryItem]


# ============================================================
# Connectivity Monitor Schemas
# ============================================================


# ----------------------
# Monitor Target Selectors
# ----------------------
class MonitorRoleSelector(BaseModel):
    """Select targets by role name (resolved at run time)."""

    type: MonitorTargetType = Field(MonitorTargetType.ROLE, description="Selector type")
    role: str = Field(..., min_length=1, description="Role name from flow targets")


class MonitorIPSelector(BaseModel):
    """Select targets by explicit IP addresses."""

    type: MonitorTargetType = Field(MonitorTargetType.IP, description="Selector type")
    addresses: list[str] = Field(..., min_length=1, description="IP addresses to monitor")


# Union of monitor target selector types
MonitorTargetSelector = MonitorRoleSelector | MonitorIPSelector


# ----------------------
# Monitor Schedule
# ----------------------
class MonitorSchedule(BaseModel):
    """Schedule configuration for monitor probes.

    Schedule modes:
    - COUNT: Run exactly N ticks, then complete (routes token)
    - DURATION: Run for duration_s total, then complete (routes token)
    - UNTIL_JOIN: Fire-and-forget, stopped by termination edge to join node
    """

    mode: MonitorScheduleMode = Field(MonitorScheduleMode.COUNT, description="Schedule mode")
    interval_ms: int = Field(5000, ge=100, le=300000, description="Probe interval in ms")
    count: int | None = Field(None, ge=1, description="Number of ticks (for COUNT mode)")
    duration_s: int | None = Field(
        None, ge=1, description="Duration in seconds (for DURATION mode)"
    )


# ----------------------
# Check-specific Options
# ----------------------
class IcmpPingOptions(BaseModel):
    """Options for icmp_ping check."""

    count: int = Field(1, ge=1, le=10, description="Number of pings per probe")
    timeout_ms: int = Field(1000, ge=100, le=30000, description="Timeout per ping")


class TcpConnectOptions(BaseModel):
    """Options for tcp_connect check."""

    port: int = Field(..., ge=1, le=65535, description="TCP port to connect to")
    timeout_ms: int = Field(5000, ge=100, le=30000, description="Connection timeout")


class DnsResolveOptions(BaseModel):
    """Options for dns_resolve check."""

    query_name: str = Field(..., min_length=1, description="DNS name to resolve")
    record_type: str = Field("A", pattern="^(A|AAAA|CNAME|MX|TXT)$", description="DNS record type")
    timeout_ms: int = Field(5000, ge=100, le=30000, description="Query timeout")
    nameserver: str | None = Field(None, description="Optional nameserver (uses target if None)")


class HttpHealthOptions(BaseModel):
    """Options for http_health check."""

    method: str = Field("GET", pattern="^(GET|HEAD|POST)$", description="HTTP method")
    path: str = Field("/", description="Request path")
    port: int = Field(80, ge=1, le=65535, description="HTTP port")
    tls: bool = Field(False, description="Use HTTPS")
    expected_status: list[int] = Field(
        default_factory=lambda: [200], description="Expected HTTP status codes"
    )
    timeout_ms: int = Field(5000, ge=100, le=30000, description="Request timeout")


class TlsHandshakeOptions(BaseModel):
    """Options for tls_handshake check."""

    port: int = Field(443, ge=1, le=65535, description="TLS port")
    timeout_ms: int = Field(5000, ge=100, le=30000, description="Handshake timeout")
    verify_cert: bool = Field(True, description="Verify certificate validity")


class SshBannerOptions(BaseModel):
    """Options for ssh_banner check."""

    port: int = Field(22, ge=1, le=65535, description="SSH port")
    timeout_ms: int = Field(5000, ge=100, le=30000, description="Connection timeout")


# ----------------------
# Monitor Configuration
# ----------------------
class MonitorConfig(BaseModel):
    """Full monitor configuration for API requests."""

    monitor_id: str = Field(..., min_length=1, max_length=100, description="Unique monitor ID")
    check_id: MonitorCheckId = Field(..., description="Type of check to run")
    targets: list[MonitorTargetSelector] = Field(..., min_length=1, description="Target selectors")
    schedule: MonitorSchedule = Field(default_factory=MonitorSchedule, description="Schedule")
    address_kind: MonitorAddressKind = Field(
        MonitorAddressKind.MGMT, description="Which address to use for IP resolution"
    )
    address_family: MonitorAddressFamily = Field(
        MonitorAddressFamily.AUTO, description="IP address family preference"
    )
    labels: dict[str, str] = Field(default_factory=dict, description="Custom labels")
    # Check-specific options (use appropriate one based on check_id)
    icmp_ping: IcmpPingOptions | None = Field(None, description="ICMP ping options")
    tcp_connect: TcpConnectOptions | None = Field(None, description="TCP connect options")
    dns_resolve: DnsResolveOptions | None = Field(None, description="DNS resolve options")
    http_health: HttpHealthOptions | None = Field(None, description="HTTP health options")
    tls_handshake: TlsHandshakeOptions | None = Field(None, description="TLS handshake options")
    ssh_banner: SshBannerOptions | None = Field(None, description="SSH banner options")


# ----------------------
# Monitor Start/Stop Commands (via handler)
# ----------------------
class StartMonitorCommand(BaseModel):
    """Command to start a connectivity monitor."""

    config: MonitorConfig = Field(..., description="Monitor configuration")


class StopMonitorCommand(BaseModel):
    """Command to stop a connectivity monitor."""

    monitor_id: str = Field(..., description="Monitor ID to stop")
    reason: str | None = Field(None, description="Optional stop reason")


# ----------------------
# Monitor Response Schemas
# ----------------------
class ResolvedTarget(BaseModel):
    """A single resolved target from a selector."""

    instance_id: str = Field(..., description="Unique instance identifier")
    selector_index: int = Field(..., description="Index of the selector that produced this target")
    selector_type: MonitorTargetType = Field(..., description="Type of selector")
    role: str | None = Field(None, description="Role name (if from role selector)")
    device_id: UUID | None = Field(None, description="Device ID (if resolved from device)")
    address: str = Field(..., description="Resolved IP address")


class Monitor(BaseModel):
    """Response schema for a monitor."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    step_id: str | None
    step_run_id: UUID | None
    monitor_id: str
    check_id: MonitorCheckId
    status: MonitorStatus
    config_json: dict[str, Any]
    resolved_targets_json: list[ResolvedTarget]
    labels: dict[str, str]
    created_at: DateTimeUTC
    started_at: DateTimeUTC | None
    stopped_at: DateTimeUTC | None
    total_ticks: int
    total_samples: int


class MonitorSampleMetrics(BaseModel):
    """Common metrics structure for monitor samples."""

    rtt_ms: float | None = Field(None, description="Round-trip time in milliseconds")
    connect_ms: float | None = Field(None, description="Connection time in milliseconds")
    dns_ms: float | None = Field(None, description="DNS resolution time in milliseconds")
    ttfb_ms: float | None = Field(None, description="Time to first byte in milliseconds")
    http_status: int | None = Field(None, description="HTTP status code")
    cert_days_remaining: int | None = Field(None, description="Days until cert expiration")
    ssh_version: str | None = Field(None, description="SSH server version string")


class MonitorSample(BaseModel):
    """Response schema for a monitor sample."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    seq: int | None = Field(None, description="Monotonic sequence for streaming")
    run_id: UUID
    monitor_db_id: UUID
    step_id: str | None
    monitor_id: str
    check_id: str
    ts: DateTimeUTC  # Serializes with Z suffix for UTC
    target_instance_id: str
    selector_index: int
    selector_type: MonitorTargetType
    role: str | None
    device_id: UUID | None
    address: str
    ok: bool
    metrics_json: dict[str, Any]
    error_kind: str | None
    error_detail: str | None
    raw_text: str | None


# ----------------------
# Monitor List/Query Responses
# ----------------------
class MonitorListResponse(BaseModel):
    """Response for listing monitors."""

    monitors: list[Monitor]


class MonitorSamplesResponse(BaseModel):
    """Response for listing monitor samples with pagination."""

    samples: list[MonitorSample]
    total: int
    has_more: bool


class MonitorSummaryStats(BaseModel):
    """Summary statistics for a monitor."""

    monitor_id: str
    total_samples: int
    success_count: int
    failure_count: int
    success_rate: float
    avg_rtt_ms: float | None
    min_rtt_ms: float | None
    max_rtt_ms: float | None
    p50_rtt_ms: float | None
    p95_rtt_ms: float | None
    p99_rtt_ms: float | None


# ============================================================
# Internal API Schemas (Worker -> API)
# ============================================================


class ResolvedTargetPayload(BaseModel):
    """Resolved target from worker for monitor creation."""

    instance_id: str = Field(..., description="Unique instance identifier")
    selector_index: int = Field(..., ge=0, description="Index of source selector")
    selector_type: MonitorTargetType = Field(..., description="Type of selector")
    role: str | None = Field(None, description="Role name if from role selector")
    device_id: str | None = Field(None, description="Device ID if resolved from device")
    address: str = Field(..., description="Resolved IP address")


class CreateMonitorPayload(BaseModel):
    """Request schema for creating a monitor (from worker)."""

    run_id: UUID = Field(..., description="Run ID")
    step_id: str | None = Field(None, description="Step ID that started monitor")
    step_run_id: UUID | None = Field(None, description="Step run that started monitor")
    monitor_id: str = Field(..., min_length=1, max_length=100, description="Monitor identifier")
    check_id: MonitorCheckId = Field(..., description="Type of check")
    status: MonitorStatus = Field(MonitorStatus.PENDING, description="Initial status")
    config_json: dict[str, Any] = Field(..., description="Monitor configuration snapshot")
    resolved_targets_json: list[ResolvedTargetPayload] = Field(..., description="Resolved targets")
    labels: dict[str, str] = Field(default_factory=dict, description="Custom labels")


class SetRunMonitorsStatusPayload(BaseModel):
    """Request schema for stopping, pausing or resuming a run's monitors (from worker).

    Only monitors in a state the change applies to move: ``STOPPED`` ends any
    monitor not yet ended, ``PAUSED`` pauses running ones, and ``RUNNING``
    resumes paused ones. The worker running each monitor follows its row.
    """

    status: Literal[MonitorStatus.STOPPED, MonitorStatus.PAUSED, MonitorStatus.RUNNING] = Field(
        ..., description="Status to move the matching monitors to"
    )
    step_run_id: UUID | None = Field(None, description="Only the monitors this step run started")
    monitor_id: str | None = Field(
        None, min_length=1, max_length=100, description="Only monitors with this identifier"
    )
    without_step_run: bool = Field(
        False,
        description=(
            "Only monitors that recorded no step run (started by a worker from before "
            "step runs were recorded)"
        ),
    )
    requested_at: datetime | None = Field(
        None,
        description=(
            "When the pause or resume was asked for. It is recorded on every matching "
            "monitor not yet ended, even one already in that status, and a monitor whose "
            "newest recorded request is later keeps its status."
        ),
    )


class UpdateMonitorPayload(BaseModel):
    """Request schema for updating a monitor (from worker).

    A monitor that has ended (stopped, completed or failed) never moves back to
    pending, running or paused: such an update is skipped, and the response
    carries the status the monitor has.
    """

    status: MonitorStatus | None = Field(None, description="New status")
    started_at: datetime | None = Field(None, description="Start timestamp (UTC with Z)")
    stopped_at: datetime | None = Field(None, description="Stop timestamp (UTC with Z)")
    total_ticks: int | None = Field(None, ge=0, description="Total probe ticks")
    total_samples: int | None = Field(None, ge=0, description="Total samples emitted")
    if_status_in: list[MonitorStatus] | None = Field(
        None,
        description="Apply the update only while the monitor's status is one of these",
    )
    control_requested_at: datetime | None = Field(
        None,
        description=(
            "When the pause or resume this update carries was asked for: it applies only "
            "if no later one has been recorded for the monitor, and is recorded"
        ),
    )


class MonitorSamplePayload(BaseModel):
    """Single sample in batch payload."""

    id: UUID = Field(..., description="Sample UUID")
    run_id: UUID = Field(..., description="Run ID")
    monitor_db_id: UUID = Field(..., description="Monitor database ID")
    step_id: str | None = Field(None, description="Step ID")
    monitor_id: str = Field(..., description="Monitor identifier")
    check_id: str = Field(..., description="Check type")
    ts: datetime = Field(..., description="Sample timestamp (UTC with Z)")
    target_instance_id: str = Field(..., description="Target instance identifier")
    selector_index: int = Field(..., ge=0, description="Selector index")
    selector_type: MonitorTargetType = Field(..., description="Selector type")
    role: str | None = Field(None, description="Role name")
    device_id: UUID | None = Field(None, description="Device ID")
    address: str = Field(..., description="Target address")
    ok: bool = Field(..., description="Check success")
    metrics_json: dict[str, Any] = Field(default_factory=dict, description="Check metrics")
    error_kind: str | None = Field(None, description="Error category")
    error_detail: str | None = Field(None, description="Error message")
    raw_text: str | None = Field(None, description="Raw output")


class BatchMonitorSamplesPayload(BaseModel):
    """Request schema for batch sample creation."""

    samples: list[MonitorSamplePayload] = Field(..., min_length=1, description="Samples to insert")


# ============================================================
# Internal Approval API Schemas (Worker -> API)
# ============================================================


class CreateApprovalPayload(BaseModel):
    """Request schema for creating an approval request (from worker)."""

    step_run_id: UUID = Field(..., description="Step run ID")
    step_id: str = Field(..., description="Step ID")
    title: str = Field(..., min_length=1, max_length=255, description="Approval title")
    message: str | None = Field(None, description="Approval message")
    timeout_seconds: int | None = Field(None, ge=1, description="Timeout in seconds")
    meta_json: dict[str, Any] = Field(default_factory=dict, description="Extra metadata")
    kind: ApprovalKind = Field(
        ApprovalKind.APPROVAL,
        description="'approval' (approve/reject) or 'decision' (pick one of meta_json.options)",
    )
    source: ApprovalSource = Field(
        ApprovalSource.INTERNAL,
        description="'internal' (a person in Hegemony) or 'external' (an approval provider)",
    )
    external_provider: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        description="Approval provider id; required with source 'external', refused otherwise",
    )

    @model_validator(mode="after")
    def _external_names_provider(self) -> "CreateApprovalPayload":
        """An external request names its provider; an internal one names none."""
        if self.source == ApprovalSource.EXTERNAL and not self.external_provider:
            raise ValueError("an external approval request needs external_provider")
        if self.source == ApprovalSource.INTERNAL and self.external_provider is not None:
            raise ValueError("an internal approval request takes no external_provider")
        return self

    @model_validator(mode="after")
    def _decision_has_options(self) -> "CreateApprovalPayload":
        """A decision request must offer valid options to pick; they are stored as checked."""
        if self.kind == ApprovalKind.DECISION:
            options = self.meta_json.get("options")
            if not isinstance(options, list) or not options:
                raise ValueError("a decision request needs meta_json.options")
            if len(options) > MAX_DECISION_OPTIONS:
                raise ValueError(
                    f"a decision request offers at most {MAX_DECISION_OPTIONS} options"
                )
            checked = [DecisionOption.model_validate(o).model_dump() for o in options]
            if len({o["id"] for o in checked}) != len(checked):
                raise ValueError("decision option ids must be unique")
            self.meta_json = {**self.meta_json, "options": checked}
        return self


class UpdateApprovalPayload(BaseModel):
    """Request schema for updating an approval request (from worker)."""

    status: ApprovalStatus | None = Field(None, description="New status")
    decided_at: datetime | None = Field(None, description="Decision timestamp")
    decided_by: str | None = Field(None, description="Who made the decision")
    decision_comment: str | None = Field(None, description="Decision comment")


# Longest error text an external check stores; longer text is cut.
MAX_EXTERNAL_ERROR_LENGTH = 2000


class ExternalApprovalVerdict(BaseModel):
    """What the external system decided, as the approval provider reported it."""

    state: Literal["approved", "rejected", "decided"] = Field(
        ...,
        description="'approved'/'rejected' for an approval, 'decided' (with an option) for a decision",
    )
    option: str | None = Field(
        None, max_length=50, description="ID of the option picked, with 'decided'"
    )
    actor: str | None = Field(
        None, max_length=180, description="Who decided it in the external system"
    )
    decided_at: datetime | None = Field(None, description="When the external system decided it")
    comment: str | None = Field(None, max_length=4000, description="Comment the decider left")


class ExternalApprovalCheckPayload(BaseModel):
    """One check of an external approval, reported by the worker's watcher."""

    step_run_id: UUID = Field(
        ...,
        description=(
            "The step run the reporting watch runs under; it must be the approval's own, "
            "so a step elsewhere cannot report on (or decide) this approval"
        ),
    )
    ref: str | None = Field(None, max_length=255, description="The provider's ticket reference")
    url: str | None = Field(None, max_length=2048, description="Link to the ticket")
    checked_at: datetime = Field(..., description="When the worker checked the provider")
    error: str | None = Field(
        None, description="Why the check failed (null: it succeeded); long text is cut"
    )
    error_permanent: bool = Field(
        False, description="Whether the failure will not go away by checking again"
    )
    verdict: ExternalApprovalVerdict | None = Field(
        None, description="The decision, once the external system made one"
    )

    @field_validator("error")
    @classmethod
    def _cap_error(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value[:MAX_EXTERNAL_ERROR_LENGTH]


class ExternalApprovalCheckResponse(BaseModel):
    """What an external check changed."""

    approval_id: UUID
    status: ApprovalStatus = Field(..., description="The approval's status after the check")
    applied: bool = Field(..., description="Whether this check's verdict decided the approval")


class ApprovalProviderResponse(BaseModel):
    """An approval provider the flow editor can offer on an approval node."""

    id: str = Field(..., description="Provider id, used in the node's params.external.provider")
    title: str
    description: str
    config_schema: dict[str, Any] = Field(..., description="JSON Schema of the provider settings")
    secret_fields: list[str] = Field(
        default_factory=list, description="Settings that hold secret references"
    )
    supports_options: bool = Field(..., description="Whether it can answer a decision node")
    default_poll_interval_seconds: int
    min_poll_interval_seconds: int


# ============================================================
# File Repository schemas (File Catalog)
# ============================================================


_S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]$")


def normalize_object_prefix(prefix: str) -> str:
    """Normalize an object-key prefix to a canonical slash-free-edges form.

    Strips whitespace, leading/trailing slashes, and collapses duplicate
    slashes so object-key building can join segments without ever producing
    ``//``. Rejects backslashes, NUL, and ``.``/``..`` segments — exactly what
    the object-key builder refuses, so a repository that is accepted here can
    always take an upload. An empty result is valid and means keys are
    written at the bucket root.
    """
    cleaned = prefix.strip()
    if "\\" in cleaned:
        raise ValueError("Object key prefix must use forward slashes")
    if "\x00" in cleaned:
        raise ValueError("Object key prefix must not contain NUL characters")
    cleaned = re.sub(r"/+", "/", cleaned).strip("/")
    if any(segment in {".", ".."} for segment in cleaned.split("/")):
        raise ValueError("Object key prefix must not contain '.' or '..' segments")
    return cleaned


def _validate_s3_endpoint_url(value: str) -> str:
    from urllib.parse import urlsplit

    cleaned = value.strip().rstrip("/")
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("Endpoint URL must be an absolute http(s) URL")
    return cleaned


def _validate_s3_bucket(value: str) -> str:
    cleaned = value.strip()
    if not _S3_BUCKET_RE.match(cleaned):
        raise ValueError(
            "Bucket name must be 3-63 characters of lowercase letters, "
            "digits, dots, and hyphens, starting and ending alphanumeric"
        )
    return cleaned


class FileRepositoryCreate(BaseModel):
    """Request schema for creating a file repository."""

    name: DisplayName = Field(..., description="File repository name (unique per organization)")
    kind: str = Field(
        "s3", max_length=50, description="File repository kind (from the storage-kind registry)"
    )
    endpoint_url: str = Field(..., max_length=500, description="S3 endpoint URL")
    bucket: str = Field(..., max_length=255, description="S3 bucket name")
    prefix: str = Field("files", max_length=255, description="Object key prefix")
    config: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Kind-specific connection settings (credential template refs, region, "
            "external URL, …). Empty keeps the repository on the platform's "
            "HEGEMONY_S3_* credentials."
        ),
    )
    is_default: bool = Field(
        False, description="Make this the organization's default file repository"
    )

    @field_validator("kind")
    @classmethod
    def validate_kind(cls, v: str) -> str:
        """Reject kinds the storage-kind registry does not know."""
        # Lazy import: the registry pulls in service modules that in turn
        # import this module's neighbors.
        from .services.storage import is_known_storage_kind, known_storage_kind_names

        if not is_known_storage_kind(v):
            known = ", ".join(known_storage_kind_names()) or "none"
            raise ValueError(f"Unknown file repository kind '{v}'. Known kinds: {known}")
        return v

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint_url(cls, v: str) -> str:
        """Validate the endpoint URL's shape."""
        return _validate_s3_endpoint_url(v)

    @field_validator("bucket")
    @classmethod
    def validate_bucket(cls, v: str) -> str:
        """Validate the bucket name against S3 naming rules."""
        return _validate_s3_bucket(v)

    @field_validator("prefix")
    @classmethod
    def validate_prefix(cls, v: str) -> str:
        """Normalize the object-key prefix."""
        return normalize_object_prefix(v)

    @model_validator(mode="after")
    def validate_config_for_kind(self) -> "FileRepositoryCreate":
        """Validate the config against its kind and keep the normalized form."""
        from .services.storage import normalize_storage_config

        # Persist the normalized form, never the raw input: pydantic coerces
        # values during validation (e.g. "false" -> False for the SSRF
        # opt-in), and downstream policy checks read the persisted dict.
        self.config = normalize_storage_config(self.kind, self.config)
        return self


class FileRepositoryUpdate(BaseModel):
    """Request schema for updating a file repository.

    ``kind`` is immutable and the default flag is switched exclusively via
    the set-default endpoint, so neither is accepted here.
    """

    name: DisplayName | None = Field(None, description="File repository name")
    endpoint_url: str | None = Field(None, max_length=500, description="S3 endpoint URL")
    bucket: str | None = Field(None, max_length=255, description="S3 bucket name")
    prefix: str | None = Field(None, max_length=255, description="Object key prefix")
    config: dict[str, Any] | None = Field(
        None,
        description=(
            "Kind-specific connection settings; replaces the whole config document "
            "when provided. Validated against the repository's kind by the router."
        ),
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        """Reject blank names and strip surrounding whitespace when a name is given."""
        if v is None:
            return v
        stripped = v.strip()
        if not stripped:
            raise ValueError("Name must not be blank")
        return stripped

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint_url(cls, v: str | None) -> str | None:
        """Validate the endpoint URL's shape when one is given."""
        if v is None:
            return v
        return _validate_s3_endpoint_url(v)

    @field_validator("bucket")
    @classmethod
    def validate_bucket(cls, v: str | None) -> str | None:
        """Validate the bucket name when one is given."""
        if v is None:
            return v
        return _validate_s3_bucket(v)

    @field_validator("prefix")
    @classmethod
    def validate_prefix(cls, v: str | None) -> str | None:
        """Normalize the object-key prefix when one is given."""
        if v is None:
            return v
        return normalize_object_prefix(v)


class FileRepository(BaseModel):
    """Response schema for a file repository.

    ``config`` contains template refs and connection settings, never resolved
    secret values. On shared-org rows the sensitive keys are dropped entirely
    (only the ``*_set`` booleans remain) so tenants cannot learn the owning
    org's secret paths.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    kind: str
    endpoint_url: str
    bucket: str
    prefix: str
    config: dict[str, Any] = Field(
        default_factory=dict,
        description="Kind-specific connection settings (sensitive keys redacted on shared rows)",
    )
    is_default: bool
    managed: bool = Field(
        False,
        description="Provisioned and reconciled from deployment environment "
        "settings (HEGEMONY_S3_*); connection fields cannot be edited.",
    )
    access_key_id_ref_set: bool = Field(
        False, description="True when the config carries an access key id ref"
    )
    secret_access_key_ref_set: bool = Field(
        False, description="True when the config carries a secret access key ref"
    )
    last_connected_at: datetime | None = None
    last_tested_at: DateTimeUTC | None = Field(None, description=_LAST_TESTED_AT)
    last_test_ok: bool | None = Field(None, description=_LAST_TEST_OK)
    last_test_error: str | None = Field(
        None, description="Why the last connection test failed; null on shared rows"
    )
    created_at: datetime
    updated_at: datetime | None = None
    shared: bool = Field(
        False,
        description="True when this repository belongs to the designated shared "
        "organization rather than the active one (read-only).",
    )


class FileRepositoryTestConnectionResult(BaseModel):
    """Outcome of a file repository connection test (HTTP 200 even on failure)."""

    ok: bool
    bucket: str
    message: str | None = None
    error_kind: (
        Literal[
            "auth",
            "network",
            "bucket_not_found",
            "endpoint_invalid",
            "unknown",
        ]
        | None
    ) = None


class FileRepositoryKindInfo(BaseModel):
    """One registered storage kind (for the create form's kind selector)."""

    kind: str
    display_name: str
    description: str
    config_schema: dict[str, Any]


class FileRepositoryKindsResponse(BaseModel):
    """The storage kinds a repository can be created with."""

    kinds: list[FileRepositoryKindInfo]


# ============================================================
# Registry credentials (logins for external container registries)
# ============================================================

# Host names Docker treats as Docker Hub. Stored canonically as ``docker.io``
# so one row serves every spelling an image reference may use.
DOCKER_HUB_HOST_ALIASES = frozenset(
    {"docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}
)
_REGISTRY_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# Semgrep FP: each label is bounded and the labels are split by a required
# dot, and normalize_registry_host caps the input at 253 characters first.
_REGISTRY_HOST_RE = re.compile(  # nosemgrep: regex_dos
    rf"^{_REGISTRY_HOST_LABEL}(?:\.{_REGISTRY_HOST_LABEL})*(?::(?P<port>[0-9]{{1,5}}))?$"
)
REGISTRY_HOST_MAX_LENGTH = 253


def normalize_registry_host(value: str) -> str:
    """Canonical form of a registry host as it appears in image references.

    Lowercase, no scheme and no path, an optional ``:port``; Docker Hub's
    aliases collapse to ``docker.io``. Docker matches credentials by this
    exact string, so the same normalization runs on every write path (REST,
    Configuration Exchange, platform sync).
    """
    host = value.strip().lower()
    if not host:
        raise ValueError("Registry host is required")
    if "://" in host or "/" in host or any(ch.isspace() for ch in host):
        raise ValueError(
            "Registry host must be a bare host name with an optional port "
            "(for example ghcr.io or registry.example.com:5000), without a scheme or path"
        )
    if host in DOCKER_HUB_HOST_ALIASES:
        return "docker.io"
    if len(host) > REGISTRY_HOST_MAX_LENGTH:
        raise ValueError(f"Registry host must be at most {REGISTRY_HOST_MAX_LENGTH} characters")
    match = _REGISTRY_HOST_RE.match(host)
    if not match:
        raise ValueError(
            "Registry host must be a host name of letters, digits, dots and hyphens "
            "with an optional :port (for example ghcr.io or registry.example.com:5000)"
        )
    port = match.group("port")
    if port is not None and not 1 <= int(port) <= 65535:
        raise ValueError("Registry host port must be between 1 and 65535")
    return host


def validate_registry_password_ref(value: str) -> str:
    """Require a ``{{ secret('…') }}`` reference for a registry password.

    Registry credentials are organization content: a plaintext password would
    land in the database, and the platform-only ``env()``/``file()`` helpers
    would read the API's own environment.
    """
    # Lazy import: the validation module pulls in service-layer neighbors.
    from .services.secret_backend_validation import is_secret_ref_template

    candidate = value.strip()
    if not is_secret_ref_template(candidate):
        raise ValueError(
            "password_ref must be a secret reference ({{ secret('scheme://path/key') }}); "
            "plaintext values and the platform-only env() and file() helpers are not allowed"
        )
    return candidate


class RegistryCredentialCreate(BaseModel):
    """Request schema for adding a login for an external container registry."""

    host: str = Field(
        ...,
        max_length=REGISTRY_HOST_MAX_LENGTH + 8,
        description=(
            "Registry host as written in image references, with an optional port "
            "(ghcr.io, registry.example.com:5000). Use docker.io for Docker Hub."
        ),
    )
    username: str = Field(..., min_length=1, max_length=255, description="Registry login name")
    password_ref: SecretRef = Field(
        ...,
        max_length=GIT_SECRET_REF_MAX_LENGTH,
        description=(
            "Password or token as a secret reference ({{ secret('…') }}); never a plaintext value"
        ),
    )
    description: str | None = Field(None, max_length=1000, description="Optional note")

    @field_validator("host")
    @classmethod
    def validate_host(cls, v: str) -> str:
        """Normalize the host to the form Docker matches credentials by."""
        return normalize_registry_host(v)

    @field_validator("password_ref")
    @classmethod
    def validate_password_ref(cls, v: str) -> str:
        """Refuse anything but a ``{{ secret('…') }}`` reference."""
        return validate_registry_password_ref(v)


class RegistryCredentialUpdate(BaseModel):
    """Patch schema for a registry credential (all fields optional)."""

    host: str | None = Field(None, max_length=REGISTRY_HOST_MAX_LENGTH + 8)
    username: str | None = Field(None, min_length=1, max_length=255)
    password_ref: SecretRef | None = Field(None, max_length=GIT_SECRET_REF_MAX_LENGTH)
    description: str | None = Field(None, max_length=1000)

    @field_validator("host")
    @classmethod
    def validate_host(cls, v: str | None) -> str | None:
        """Normalize a changed host."""
        return normalize_registry_host(v) if v is not None else None

    @field_validator("password_ref")
    @classmethod
    def validate_password_ref(cls, v: str | None) -> str | None:
        """Refuse anything but a ``{{ secret('…') }}`` reference for a changed password."""
        return validate_registry_password_ref(v) if v is not None else None


class RegistryCredential(BaseModel):
    """Response schema for a registry credential.

    ``password_ref`` is the reference as written (never a value). On rows read
    through the shared organization it is omitted, and only
    ``password_ref_set`` remains, so tenants cannot learn the owning
    organization's secret paths.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    host: str
    username: str
    password_ref: str | None = Field(
        None, description="Secret reference for the password (omitted on shared rows)"
    )
    password_ref_set: bool = Field(True, description="True when a password reference is stored")
    description: str | None = None
    last_connected_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None
    shared: bool = Field(
        False,
        description="True when this credential belongs to the designated shared "
        "organization rather than the active one (read-only).",
    )


class RegistryCredentialTestResult(BaseModel):
    """Outcome of a registry login test (HTTP 200 even on failure)."""

    ok: bool
    host: str
    message: str | None = None
    error_kind: Literal["auth", "network", "endpoint_invalid", "unknown"] | None = None


class RegistryCredentialInternal(BaseModel):
    """A registry credential as the worker fetches it: the reference, never the value."""

    host: str
    username: str
    password_ref: str


class TrustedCaCreate(BaseModel):
    """Request schema for adding a CA certificate the organization trusts."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="A name for the CA, such as the PKI or team it belongs to",
    )
    pem: str = Field(
        ...,
        min_length=1,
        max_length=64_000,
        description=(
            "One CA certificate in PEM form (-----BEGIN CERTIFICATE-----). Certificates "
            "only: a private key is refused."
        ),
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Refuse a blank name."""
        stripped = v.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped


class TrustedCaUpdate(BaseModel):
    """Patch schema for a trusted CA: only its name changes (add a new entry for a new PEM)."""

    name: str = Field(..., min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Refuse a blank name."""
        stripped = v.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped


class TrustedCa(BaseModel):
    """A CA certificate the organization trusts; certificates are public, so the PEM is returned."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    pem: str = Field(..., description="The certificate in PEM form")
    subject: str = Field(..., description="The certificate's subject (RFC 4514)")
    fingerprint_sha256: str = Field(
        ..., description="SHA-256 fingerprint of the certificate (64 lower-case hex digits)"
    )
    not_before: datetime
    not_after: datetime
    created_by: str | None = None
    created_at: datetime
    updated_at: datetime | None = None


class TrustedCaBundleInternal(BaseModel):
    """The run organization's trusted CAs as the worker fetches them for a step."""

    pem: str = Field("", description="Every trusted CA certificate, concatenated; empty for none")
    count: int = Field(0, description="How many certificates the bundle holds")


class FileUsageResponse(BaseModel):
    """Flows referencing a stored file (they block its deletion)."""

    flows: list[str] = Field(
        default_factory=list,
        description="Names of the caller organization's flows referencing the file",
    )
    foreign_flow_count: int = Field(
        0, description="Count of flows in other organizations referencing the file"
    )


class StoredFileCreate(BaseModel):
    """Request schema for creating a stored file record (internal)."""

    file_repository_id: UUID
    type: str = Field("file", max_length=50)
    filename: str = Field(..., max_length=255)
    content_type: str | None = Field(None, max_length=100)
    size_bytes: int = Field(..., ge=0)
    sha256: str = Field(..., min_length=64, max_length=64)
    sha512: str | None = Field(None, min_length=128, max_length=128)
    md5: str | None = Field(None, min_length=32, max_length=32)
    object_key: str = Field(..., max_length=500)
    source: str = Field("upload", max_length=50)
    source_url: str | None = Field(None, max_length=2000)
    folder_path: str = Field("", max_length=500)
    tags: FileTags = Field(default_factory=dict)
    attributes: FileAttributes = Field(default_factory=dict)


_FILE_FOLDER_DESCRIPTION = "Logical folder the file is listed under; empty for the repository root"
_FILE_TAGS_DESCRIPTION = "Key=value tags for grouping and filtering (GET /files?tags[key]=value)"
_FILE_ATTRIBUTES_DESCRIPTION = "Any other facts about the file, as a JSON object"


class _StoredFileFields(BaseModel):
    """The folder, tags and attributes every stored-file answer carries."""

    model_config = ConfigDict(from_attributes=True)

    folder_path: str = Field("", description=_FILE_FOLDER_DESCRIPTION)
    tags: dict[str, str] = Field(default_factory=dict, description=_FILE_TAGS_DESCRIPTION)
    attributes: dict[str, Any] = Field(
        default_factory=dict, description=_FILE_ATTRIBUTES_DESCRIPTION
    )


class StoredFile(_StoredFileFields):
    """Response schema for a stored file."""

    id: UUID
    file_repository_id: UUID
    type: str
    filename: str
    content_type: str | None = None
    size_bytes: int
    sha256: str
    sha512: str | None = None
    md5: str | None = None
    object_key: str
    source: str
    source_url: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
    deleted_at: datetime | None = None


class FileUploadStatus(BaseModel):
    """A resumable upload into a file repository: how much of it arrived.

    ``received`` is the tus ``Upload-Offset``: the next chunk starts there.
    ``stored_file`` is set once the last chunk arrived and the file is stored.
    """

    id: UUID
    file_repository_id: UUID
    filename: str
    folder_path: str = Field("", description=_FILE_FOLDER_DESCRIPTION)
    length: int = Field(..., description="The file's size in bytes (Upload-Length)")
    received: int = Field(..., description="Bytes stored so far (Upload-Offset)")
    expires_at: datetime = Field(
        ..., description="When the upload is discarded if no chunk arrives before"
    )
    completed_at: datetime | None = None
    stored_file: StoredFile | None = None


class StoredFileSummary(_StoredFileFields):
    """Summary schema for stored file (for lists)."""

    id: UUID
    file_repository_id: UUID
    type: str
    filename: str
    size_bytes: int
    sha256: str
    source: str
    created_at: datetime


class StoredFileUpdate(BaseModel):
    """Field-by-field edit of a stored file's name, tags and attributes.

    Only the keys named change. ``remove_tags`` and ``remove_attributes`` go
    first, then ``tags`` and ``attributes`` set their keys; every other key
    keeps its value. A key may not be both set and removed in one edit.
    ``filename`` renames the file in its folder.
    """

    model_config = ConfigDict(extra="forbid")

    filename: str | None = Field(
        None,
        min_length=1,
        max_length=255,
        description=(
            "New name of the file in its folder; one path segment (no '/', '\\' or NUL). "
            "The stored object keeps its key: the name lives in the catalog."
        ),
    )
    tags: FileTags | None = Field(None, description="Tags to add or change")
    remove_tags: list[str] = Field(
        default_factory=list, max_length=MAX_FILE_TAGS, description="Tag keys to remove"
    )
    attributes: FileAttributes | None = Field(None, description="Attributes to add or change")
    remove_attributes: list[str] = Field(
        default_factory=list, max_length=1000, description="Attribute names to remove"
    )

    @model_validator(mode="after")
    def _one_change_per_key(self) -> "StoredFileUpdate":
        if not (
            self.filename
            or self.tags
            or self.remove_tags
            or self.attributes
            or self.remove_attributes
        ):
            raise ValueError(
                "Send at least one of filename, tags, remove_tags, attributes or remove_attributes"
            )
        for label, set_values, removed in (
            ("Tag", self.tags, self.remove_tags),
            ("Attribute", self.attributes, self.remove_attributes),
        ):
            both = sorted(set(set_values or {}) & set(removed))
            if both:
                raise ValueError(f"{label} '{both[0]}' is both set and removed")
        return self


class FileImportRequest(BaseModel):
    """Request schema for importing a file from URL."""

    url: str = Field(..., description="HTTP(S) URL to download from")
    type: str = Field("file", max_length=50, description="File type")
    sha256: str | None = Field(None, min_length=64, max_length=64, description="Expected SHA-256")
    sha512: str | None = Field(None, min_length=128, max_length=128, description="Expected SHA-512")
    md5: str | None = Field(None, min_length=32, max_length=32, description="Expected MD5")
    filename: str | None = Field(None, max_length=255, description="Override filename")
    folder_path: str | None = Field(
        None,
        max_length=500,
        description="Logical folder path for organization (e.g. releases/iosxe/17.9)",
    )
    tags: FileTags = Field(default_factory=dict, description=_FILE_TAGS_DESCRIPTION)
    attributes: FileAttributes | None = Field(None, description=_FILE_ATTRIBUTES_DESCRIPTION)


class FileDownloadUrlResponse(BaseModel):
    """Response schema for presigned download URL."""

    url: str = Field(..., description="Presigned download URL")
    expires_at: datetime = Field(..., description="URL expiry time")
    filename: str = Field(..., description="Original filename")


class FileRepositoryFolderCreate(BaseModel):
    """Request schema for creating a logical file repository folder."""

    path: str = Field(..., min_length=1, max_length=500, description="Folder path")


class FileRepositoryFolderRenameRequest(BaseModel):
    """Request schema for renaming/moving a logical file repository folder subtree."""

    from_path: str = Field(..., min_length=1, max_length=500, description="Current folder path")
    to_path: str = Field(..., min_length=1, max_length=500, description="Destination folder path")


class FileRepositoryFolder(BaseModel):
    """Response schema for a file repository folder."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    file_repository_id: UUID
    path: str
    created_at: datetime
    updated_at: datetime | None = None


class FileRepositoryFolderSummary(BaseModel):
    """One folder of a file repository, as a file browser shows it.

    A folder exists when it was created on its own (``registered``) or when a
    stored file sits in it or below it. Most folders are the second kind: an
    upload or a flow names a folder path and no folder row is ever written.
    """

    path: str = Field(..., description="Folder path, without leading or trailing slashes.")
    file_count: int = Field(
        ..., ge=0, description="Stored files directly in this folder, not in folders below it."
    )
    registered: bool = Field(
        ..., description="Whether the folder was created on its own, not only implied by files."
    )


class FileMoveRequest(BaseModel):
    """Request schema for moving a file between logical folders."""

    destination_folder_path: str | None = Field(
        None,
        max_length=500,
        description="Destination folder path (null/empty for file repository root)",
    )


# ============================================================
# Notification Destination schemas
# ============================================================


class NotificationDestinationCreate(BaseModel):
    """Request schema for creating a notification destination."""

    name: DisplayName = Field(..., description="Destination name (unique)")
    type: str = Field(
        ...,
        min_length=1,
        max_length=50,
        description=(
            "Destination type. Built-in: 'email', 'shoutrrr', 'outgoing_webhook'. "
            "Plugin-supplied types (see GET /notifications/destination-types) are also "
            "accepted; the API validates the value against the registry."
        ),
    )
    enabled: bool = Field(
        DEFAULT_NOTIFICATION_DESTINATION_ENABLED,
        description="Whether destination is enabled",
    )
    config_json: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Provider config. Optional 'title'/'body' template overrides apply to any "
            "destination type. Email: {to, cc, from, "
            "smtp_host_ref, smtp_port_ref, smtp_username_ref, smtp_password_ref, "
            "smtp_use_tls_ref, smtp_use_starttls_ref}. "
            "Shoutrrr: {url_secret}. "
            "Outgoing Webhook: {url, method, headers, payload_template, "
            "timeout_seconds, auth_type, auth_token_ref, auth_username, "
            "auth_password_ref, auth_header_name, auth_header_value_ref, "
            "signing: {secret_ref}, verify_tls, custom_ca_bundle, "
            "retry_count, retry_backoff_seconds}"
        ),
    )

    @field_validator("config_json")
    @classmethod
    def reject_platform_helpers(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Destination config is org content: ``env()``/``file()`` are refused."""
        return reject_env_file_refs(value, "config_json")


class NotificationDestinationUpdate(BaseModel):
    """Request schema for updating a notification destination."""

    name: DisplayName | None = Field(None, description="Destination name")
    enabled: bool | None = Field(None, description="Whether destination is enabled")
    config_json: dict[str, Any] | None = Field(None, description="Provider config")

    @field_validator("config_json")
    @classmethod
    def reject_platform_helpers(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """Destination config is org content: ``env()``/``file()`` are refused."""
        return reject_env_file_refs(value, "config_json")


class NotificationDestination(BaseModel):
    """Response schema for a notification destination."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    type: str
    enabled: bool
    config_json: dict[str, Any]
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None = None
    deleted_at: DateTimeUTC | None = None
    shared: bool = Field(
        False,
        description="True when this destination belongs to the designated shared "
        "organization rather than the active one (read-only, usable).",
    )


class NotificationDestinationListItem(BaseModel):
    """List item schema for notification destinations."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    type: str
    enabled: bool
    config_json: dict[str, Any]
    created_at: DateTimeUTC
    deleted_at: DateTimeUTC | None = None
    shared: bool = Field(
        False,
        description="True when this destination belongs to the designated shared "
        "organization rather than the active one (read-only, usable).",
    )


class NotificationTestResult(BaseModel):
    """Response schema for testing a notification destination."""

    ok: bool
    error: str | None = None


class NotificationDestinationTypeInfo(BaseModel):
    """A registered destination type (core transport or plugin-supplied) for the UI."""

    destination_type: str
    display_name: str
    description: str
    config_schema: dict[str, Any] = Field(default_factory=dict)
    base_transport: str | None = None


class NotificationDestinationTypesResponse(BaseModel):
    """Response listing all available notification destination types."""

    types: list[NotificationDestinationTypeInfo]


# ============================================================
# Flow Notification Subscription schemas
# ============================================================


class FlowNotificationSubscriptionCreate(BaseModel):
    """Request schema for creating a flow notification subscription."""

    destination_id: UUID = Field(..., description="Target destination ID")
    event: NotificationEvent = Field(..., description="Event to subscribe to (e.g., 'run.started')")
    enabled: bool = Field(
        DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED,
        description="Whether subscription is enabled",
    )
    filters_json: dict[str, Any] = Field(default_factory=dict, description="Future: event filters")


class FlowNotificationSubscriptionUpdate(BaseModel):
    """Request schema for updating a flow notification subscription."""

    enabled: bool | None = Field(None, description="Whether subscription is enabled")
    filters_json: dict[str, Any] | None = Field(None, description="Event filters")


class FlowNotificationSubscription(BaseModel):
    """Response schema for a flow notification subscription."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    flow_id: UUID
    destination_id: UUID
    event: NotificationEvent
    enabled: bool
    filters_json: dict[str, Any]
    created_at: DateTimeUTC

    # Denormalized for convenience
    destination_name: str | None = None
    destination_type: str | None = None


# ============================================================
# Audit Log Schemas
# ============================================================


class AuditLogEntry(BaseModel):
    """One audit log entry: who did what to which object, when, and with what result.

    ``details_json`` carries the recorded state: ``before`` and ``after``
    snapshots (redacted), a field-level ``changes`` map for updates, the
    originating ``request`` (method and path), and any event-specific keys.
    ``resource_name`` is the object's display name at the time of the event;
    for entries written before it was stored it is derived from the snapshots.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    seq: int | None = Field(
        default=None,
        description=(
            "Position in the audit journal: 1, 2, 3, ... with no gaps. Given only "
            "after the entry's transaction commits, by an export call or the audit "
            "stream: each numbers up to 10,000 committed entries that have no number "
            "yet, in (ts, id) order. Empty until one of them reaches the entry"
        ),
    )
    ts: datetime
    org_id: UUID | None = None
    event_type: str
    actor_sub: str | None
    actor_username: str | None
    actor_auth_method: str | None = Field(
        default=None,
        description="How the actor authenticated: jwt, pat, internal, system, dev_bypass, public",
    )
    resource_type: str | None
    resource_id: str | None
    resource_name: str | None = Field(
        default=None, description="Display name of the object at the time of the event"
    )
    action: str
    outcome: str
    details_json: dict | None
    client_ip: str | None
    user_agent: str | None

    @model_validator(mode="after")
    def _derive_resource_name(self) -> "AuditLogEntry":
        if self.resource_name is None:
            self.resource_name = derive_resource_name(self.details_json)
        return self


class AuditLogListResponse(BaseModel):
    """Paginated response for audit log entries."""

    items: list[AuditLogEntry]
    total: int
    page: int
    per_page: int
    total_pages: int


class AuditLogFilterOptions(BaseModel):
    """Distinct values available for the audit log's dropdown filters."""

    actions: list[str] = Field(default_factory=list, description="Actions present in the audit log")
    outcomes: list[str] = Field(
        default_factory=list, description="Outcomes present in the audit log"
    )
    resource_types: list[str] = Field(
        default_factory=list, description="Resource types present in the audit log"
    )
    event_types: list[str] = Field(
        default_factory=list, description="Event types present in the audit log"
    )
    org_ids: list[str] = Field(
        default_factory=list,
        description="Organization ids present in the audit log; includes 'platform' "
        "when platform-level entries exist",
    )


class AuditSinkTypeRead(BaseModel):
    """A sink type an installed ``hegemony.audit_sinks`` plugin registered."""

    sink_type: str
    display_name: str
    description: str
    config_schema: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "JSON Schema of the type's config. Properties marked x_secret_ref hold a "
            "secret reference, never a value"
        ),
    )
    formats: list[str] = Field(
        description="Event formats this type carries that this Hegemony version writes"
    )
    base_sink_type: str | None = Field(
        default=None, description="For a preset: the transport its config is rewritten onto"
    )
    can_check: bool = Field(description="Whether the type has a connection test")


class AuditSinkCreate(BaseModel):
    """A new audit stream sink."""

    name: str = Field(min_length=1, max_length=100)
    sink_type: str = Field(min_length=1, max_length=100)
    event_format: str = Field(default="hegemony.v1", max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    start_from: Literal["now", "beginning"] = Field(
        default="now",
        description=(
            "now: deliver entries written from now on. beginning: deliver every entry "
            "the audit log still holds first"
        ),
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value


class AuditSinkUpdate(BaseModel):
    """Changes to an audit stream sink; omitted fields stay as they are.

    Any change puts a failing or retrying sink back to healthy and makes it due
    at once, so a corrected configuration is tried straight away.
    """

    name: str | None = Field(default=None, min_length=1, max_length=100)
    event_format: str | None = Field(default=None, max_length=32)
    config: dict[str, Any] | None = None
    enabled: bool | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value


class AuditSinkRead(BaseModel):
    """An audit stream sink with its delivery state."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    sink_type: str
    event_format: str
    config: dict[str, Any]
    enabled: bool
    delivered_seq: int = Field(description="Every entry numbered up to this reached the sink")
    pending: int = Field(default=0, description="Numbered entries the sink has not received yet")
    status: str = Field(description="healthy, retrying or failing")
    consecutive_failures: int
    next_attempt_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    last_delivered_at: datetime | None = None
    created_by: str | None = None
    created_at: datetime
    updated_at: datetime | None = None


class AuditSinkTestResponse(BaseModel):
    """The outcome of a sink's connection test; always HTTP 200."""

    success: bool
    message: str | None = None


class AuditLogStats(BaseModel):
    """Statistics about the audit log."""

    total_entries: int
    oldest_entry: datetime | None
    newest_entry: datetime | None
    retention_days: int | None
    entries_eligible_for_cleanup: int


class CleanupResult(BaseModel):
    """Result of cleanup operation."""

    deleted_count: int
    retention_days: int | None
    message: str


# =============================================================================
# Webhook Schemas
# =============================================================================


def clean_allowed_source_ips(value: list[str] | None) -> list[str] | None:
    """Normalize and validate webhook source IP allowlist entries."""
    if value is None:
        return value

    cleaned: list[str] = []
    for entry in value:
        candidate = entry.strip()
        if not candidate:
            raise ValueError("allowed_source_ips entries must not be empty")
        try:
            ipaddress.ip_network(candidate, strict=False)
        except ValueError as exc:
            raise ValueError(
                f"Invalid allowed_source_ips entry '{entry}'. Expected IP or CIDR."
            ) from exc
        cleaned.append(candidate)
    return cleaned


class WebhookEndpointCreate(BaseModel):
    """Request schema for creating a webhook endpoint."""

    name: DisplayName = Field(...)
    description: str | None = Field(None, max_length=2000)
    flow_id: UUID = Field(..., description="Flow to trigger")
    secret_id: UUID | None = Field(
        None, description="Secret holding the HMAC signing key or the bearer token"
    )
    auth_mode: WebhookAuthMode = Field(
        DEFAULT_WEBHOOK_AUTH_MODE,
        description=(
            "Authentication mode: hmac_sha256 (Hegemony's signature), hmac_sha512 "
            "(NetBox's X-Hook-Signature) or bearer"
        ),
    )
    replay_window_seconds: int = Field(
        DEFAULT_WEBHOOK_REPLAY_WINDOW_SECONDS,
        ge=0,
        le=3600,
        description="Replay window in seconds (set to 0 to disable replay protection)",
    )
    rate_limit_per_minute: int = Field(
        DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE,
        ge=1,
        le=1000,
        description="Rate limit per minute",
    )
    flow_version: int | None = Field(
        None,
        ge=1,
        description="Pinned committed version of the linked flow to trigger. Null uses the flow's latest committed version.",
    )
    allowed_source_ips: list[str] | None = Field(
        None, description="Optional IP allowlist (CIDR notation)"
    )
    enabled: bool = Field(
        DEFAULT_WEBHOOK_ENABLED,
        description="Whether the endpoint is active",
    )

    @field_validator("allowed_source_ips")
    @classmethod
    def validate_allowed_source_ips(cls, value: list[str] | None) -> list[str] | None:
        """Validate allowlist entries are valid IP/CIDR values."""
        return clean_allowed_source_ips(value)

    @model_validator(mode="after")
    def validate_hmac_secret_requirement(self) -> "WebhookEndpointCreate":
        """Require secret_id for every auth mode that checks a secret (all of them today)."""
        if (
            self.auth_mode
            in {WebhookAuthMode.HMAC_SHA256, WebhookAuthMode.HMAC_SHA512, WebhookAuthMode.BEARER}
            and self.secret_id is None
        ):
            raise ValueError(f"secret_id is required when auth_mode is {self.auth_mode.value}")
        return self


class WebhookEndpointUpdate(BaseModel):
    """Request schema for updating a webhook endpoint.

    Note: auth_mode is immutable after creation and is not patchable via this
    schema.
    """

    name: DisplayName | None = Field(None)
    description: str | None = Field(None, max_length=2000)
    flow_id: UUID | None = Field(None, description="Flow to trigger")
    secret_id: UUID | None = Field(None, description="Secret for HMAC signing")
    replay_window_seconds: int | None = Field(
        None,
        ge=0,
        le=3600,
        description="Replay window in seconds (set to 0 to disable replay protection)",
    )
    rate_limit_per_minute: int | None = Field(
        None, ge=1, le=1000, description="Rate limit per minute"
    )
    flow_version: int | None = Field(
        None,
        ge=1,
        description="Pinned committed version of the linked flow to trigger. Null uses the flow's latest committed version.",
    )
    allowed_source_ips: list[str] | None = Field(
        None, description="Optional IP allowlist (CIDR notation)"
    )
    enabled: bool | None = Field(None, description="Whether the endpoint is active")

    @field_validator("allowed_source_ips")
    @classmethod
    def validate_allowed_source_ips(cls, value: list[str] | None) -> list[str] | None:
        """Validate allowlist entries are valid IP/CIDR values."""
        return clean_allowed_source_ips(value)


class WebhookEndpoint(BaseModel):
    """Response schema for webhook endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    description: str | None = None
    enabled: bool
    path_token: str
    secret_id: UUID | None = None
    auth_mode: WebhookAuthMode
    flow_id: UUID | None = None
    flow_name: str | None = None
    flow_version: int | None = None
    replay_window_seconds: int
    rate_limit_per_minute: int
    allowed_source_ips_json: list[str] | None = None
    allowed_source_ips: list[str] | None = None
    payload_mapping_json: dict[str, Any]
    last_triggered_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None
    created_by: str | None = None
    updated_by: str | None = None
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    shared: bool = Field(
        False,
        description="True when this endpoint belongs to the designated shared "
        "organization rather than the active one (view-only).",
    )


class WebhookEndpointListItem(BaseModel):
    """Response schema for webhook endpoint list."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    enabled: bool
    flow_id: UUID | None = None
    flow_name: str | None = None
    flow_version: int | None = None
    auth_mode: WebhookAuthMode
    last_triggered_at: datetime | None = None
    created_at: datetime
    deleted_at: datetime | None = None
    shared: bool = Field(
        False,
        description="True when this endpoint belongs to the designated shared "
        "organization rather than the active one (view-only).",
    )


class WebhookDeliveryRead(BaseModel):
    """Response schema for webhook delivery log entries."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    webhook_endpoint_id: UUID
    idempotency_key: str | None = None
    signature_valid: bool
    source_ip: str | None = None
    request_body_hash: str | None = None
    response_status: int
    error_detail: str | None = None
    run_ids: list[str] = Field(default_factory=list)
    processing_duration_ms: int | None = None
    created_at: datetime


class WebhookTriggeredRun(BaseModel):
    """Per-target run information for a successful webhook trigger."""

    target_type: WebhookTargetType
    target_id: UUID
    target_name: str | None = None
    run_id: UUID
    workflow_id: str
    flow_id: UUID | None = None
    flow_name: str | None = None


class WebhookTriggerResponse(BaseModel):
    """Response schema for a successful webhook trigger."""

    delivery_id: UUID
    triggered_runs: list[WebhookTriggeredRun] = Field(default_factory=list)


class WebhookRotateSecretRequest(BaseModel):
    """Request schema for rotating a webhook endpoint's secret."""

    new_secret_id: UUID = Field(..., description="New secret ID for HMAC signing")


class WebhookTestResponse(BaseModel):
    """Response schema for webhook endpoint dry-run test."""

    valid: bool
    checks: dict[str, bool]
    errors: list[str]


# ============================================================
# Flow Interface Builder — Domain Schemas
# ============================================================

# ── Authoring graph ──────────────────────────────────────────


class InterfaceViewport(BaseModel):
    """React Flow canvas viewport state persisted with the graph."""

    x: float = 0.0
    y: float = 0.0
    zoom: float = 1.0


class InterfaceNodeData(BaseModel):
    """Payload carried by an interface graph node.

    Common fields apply to every node kind; kind-specific fields are
    conditionally populated.
    """

    # Common
    label: str | None = None
    description: str | None = None

    # Field-node fields
    field_id: str | None = Field(
        None,
        min_length=1,
        max_length=100,
        description="Unique field identifier within the flow interface",
    )
    field_type: str | None = Field(
        None, max_length=128, description="Field type id, e.g. 'core.text', 'inventory.device'"
    )
    required: bool = False
    default_value: Any = None
    config: dict[str, Any] = Field(default_factory=dict, description="Field-type–specific config")

    # Section-node fields
    runtime_layout: str | None = Field(
        None,
        pattern="^(card|fieldset|tabs|accordion)$",
        description="How the section is rendered at runtime",
    )
    collapsible: bool = False


class InterfaceNode(BaseModel):
    """A node in the Flow Interface Builder authoring graph."""

    id: str = Field(..., min_length=1, max_length=100)
    kind: InterfaceNodeKind
    position_x: float = 0.0
    position_y: float = 0.0
    parent_id: str | None = Field(None, description="ID of parent section node")
    width: int | None = Field(None, ge=50)
    height: int | None = Field(None, ge=30)
    data: InterfaceNodeData = Field(default_factory=InterfaceNodeData)

    @model_validator(mode="after")
    def _limit_note_text(self) -> "InterfaceNode":
        """Cap a form note's Markdown body, as the builder's editor does."""
        if (
            self.kind == InterfaceNodeKind.NOTE
            and len(self.data.description or "") > FLOW_ANNOTATION_TEXT_MAX_LENGTH
        ):
            raise ValueError(
                f"Note '{self.id}' text is longer than {FLOW_ANNOTATION_TEXT_MAX_LENGTH} characters"
            )
        return self


def _coerce_edge_semantic_type(value: Any) -> Any:
    """Coerce a known relation string into :class:`InterfaceEdgeSemanticType`.

    Pydantic's smart-union resolution keeps a valid string (e.g. ``"visible_when"``)
    as a plain ``str`` rather than the enum, which makes the compiler treat it as
    an unsupported relation. This validator coerces recognised values to the enum
    while leaving retired/unknown strings untouched so stored graphs still load.
    """
    if isinstance(value, str):
        try:
            return InterfaceEdgeSemanticType(value)
        except ValueError:
            return value
    return value


class EdgeRelation(BaseModel):
    """A single semantic relation carried by an interface graph edge.

    ``semantic_type`` accepts plain strings so stored graphs that carry
    retired/unknown relation types still load; the compiler skips those
    relations with an ``UNSUPPORTED_EDGE_RELATION`` warning. Supported values
    coerce to :class:`InterfaceEdgeSemanticType`.
    """

    semantic_type: InterfaceEdgeSemanticType | str
    operator: str | None = Field(
        None,
        pattern="^(eq|ne|truthy|falsy|in|not_in|gt|lt|gte|lte|name_matches|ext_in)$",
    )
    value: Any = Field(None)

    _coerce_semantic_type = field_validator("semantic_type", mode="before")(
        _coerce_edge_semantic_type
    )


class InterfaceEdge(BaseModel):
    """A semantic edge in the Flow Interface Builder authoring graph.

    Carries one or more semantic relations via the ``relations`` list.
    """

    id: str = Field(..., min_length=1, max_length=100)
    source: str = Field(..., description="Source node ID")
    target: str = Field(..., description="Target node ID")
    relations: list[EdgeRelation] = Field(default_factory=list)
    label: str | None = None


class InterfaceGraph(BaseModel):
    """Complete Flow Interface Builder authoring graph."""

    # Bounded so a hand-built payload can't force the (pure but O(n²) in places)
    # compiler to chew unbounded CPU — the `validate` endpoint compiles arbitrary
    # graphs and is reachable by viewers. Real builder graphs are far smaller.
    nodes: list[InterfaceNode] = Field(default_factory=list, max_length=2000)
    edges: list[InterfaceEdge] = Field(default_factory=list, max_length=4000)
    # Editor viewport is not persisted — the canvas auto-fits on load.
    viewport: InterfaceViewport | None = None


# ── Compiled contract (runtime truth) ────────────────────────


class ConditionExpression(BaseModel):
    """A condition evaluated at runtime against current form values.

    Either one comparison (``field_id``, ``operator``, ``value``) or, when
    ``conditions`` is set, a group of comparisons joined by ``combinator``:
    a field with several edges of one kind compiles to a group.
    """

    field_id: str = Field("", description="Field whose value is compared (empty for a group)")
    operator: str = Field(
        "truthy",
        pattern="^(eq|ne|truthy|falsy|in|not_in|gt|lt|gte|lte|name_matches|ext_in)$",
    )
    value: Any = None
    combinator: Literal["AND", "OR"] | None = Field(
        None, description="How a group's conditions are joined (set only with 'conditions')"
    )
    conditions: list["ConditionExpression"] | None = Field(
        None, description="The comparisons of a group; None for a single comparison"
    )


class OptionFilter(BaseModel):
    """A single filter applied to a dynamic option source."""

    from_field: str | None = Field(None, description="Derive filter value from this field_id")
    static_value: Any = Field(
        None, description="Static filter value (mutually exclusive with from_field)"
    )


class CompiledOptionSource(BaseModel):
    """Dynamic option source configuration in a compiled contract."""

    kind: str = Field(..., description="Option source kind id, e.g. 'inventory.devices'")
    static_options: list[dict[str, Any]] | None = Field(
        None, description="Static options for 'core.static' sources"
    )
    filters: dict[str, OptionFilter] | None = Field(
        None, description="Filters applied when fetching options"
    )
    config: dict[str, Any] | None = Field(
        None,
        description=(
            "Source-specific static configuration (e.g. attachment filename and "
            "column mapping for 'attachment.csv'). Opaque to the compiler; "
            "interpreted by the option source's fetch()."
        ),
    )
    sort_by: str | None = None
    allow_clear: bool = True


class CompiledField(BaseModel):
    """A single field in the compiled interface contract."""

    type: str = Field(..., description="Field type id")
    label: str
    description: str | None = None
    required: bool = False
    default_value: Any = None
    option_source: CompiledOptionSource | None = None
    visible_when: ConditionExpression | None = None
    enabled_when: ConditionExpression | None = None
    required_when: ConditionExpression | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    # Where a submitted value is routed at run creation:
    #  - "inputs": exposed as {{ inputs.<id> }} (default)
    #  - "related_targets": routed into related_targets[<role>] (device targeting)
    routes_to: Literal["inputs", "related_targets"] = "inputs"
    # Whether multiple values may be selected (device multi-targeting / multi-select).
    multiple: bool = False
    # Target role name for routes_to=="related_targets" fields (defaults to field id).
    role: str | None = None


class CompiledNote(BaseModel):
    """A display-only text block in the compiled form (an instruction note).

    Notes carry no value: they are never submitted, resolved or stored with a
    run. ``text`` is Markdown.
    """

    title: str = ""
    text: str = ""


class CompiledRow(BaseModel):
    """An ordered row of fields, or of notes, within a compiled section.

    Fields in a row are laid out side-by-side and split the available width
    equally at render time (no per-field widths or spans). Rows read
    top-to-bottom; fields within a row read left-to-right. A row holds either
    fields or notes, never both, so readers that only know fields see a note
    row as an empty one.
    """

    field_ids: list[str] = Field(default_factory=list)
    note_ids: list[str] = Field(
        default_factory=list,
        description="Notes in this row (keys of the contract's ``notes``), left-to-right",
    )


class CompiledSection(BaseModel):
    """An ordered group of fields in the compiled interface contract."""

    id: str
    title: str = ""
    description: str | None = None
    runtime_layout: str = "card"
    collapsible: bool = False
    # 2D layout derived from canvas position. ``rows`` lists the fields per row
    # (each row splits the width equally). ``row_index`` is the section's own
    # row band on the page — sections sharing a ``row_index`` sit side-by-side
    # and split the page width equally.
    row_index: int = 0
    rows: list[CompiledRow] = Field(default_factory=list)


class CompiledInterfaceContract(BaseModel):
    """Compiled, deterministic runtime representation of a flow's input interface.

    This is what the runtime form renderer, backend resolver, run creation,
    schedule creation, and approval surfaces all consume.  It is generated by
    the compiler from the InterfaceGraph and must NOT contain any React Flow
    layout details.
    """

    version: int = 1
    sections: list[CompiledSection] = Field(default_factory=list)
    fields: dict[str, CompiledField] = Field(default_factory=dict)
    notes: dict[str, CompiledNote] = Field(
        default_factory=dict,
        description="Display-only instruction notes, keyed by node id",
    )


class FlowLaunchContract(BaseModel):
    """Contract needed to configure a nested flow launch."""

    flow_id: UUID
    version: int
    compiled_contract: CompiledInterfaceContract | None = None
    outputs: dict[str, FlowOutputDefinition] = Field(default_factory=dict)


# ── Registry manifests ────────────────────────────────────────


class ValidationOpSpec(BaseModel):
    """A single validation operator a field type offers in the designer."""

    op: str = Field(..., description="Operator id, e.g. 'gt', 'regex', 'len_lte'")
    label: str = Field(..., description="Human-readable label shown in the picker")
    arity: Literal["unary", "binary", "ternary"] = Field(
        "binary",
        description="unary = no operand, binary = one operand, ternary = two operands (mod_eq)",
    )
    operand_kind: Literal["number", "text", "charset", "regex", "none"] = Field(
        "text", description="Hint for the operand input widget"
    )
    operand_label: str | None = Field(
        None, description="Label of the operand input (default: 'Compare to', or 'Divisor')"
    )
    operand2_kind: Literal["number", "text"] = Field(
        "number", description="Hint for the second operand's input widget (ternary only)"
    )
    operand2_label: str | None = Field(
        None, description="Label of the second operand input (ternary only; default 'Remainder')"
    )


class FieldTypeCapabilities(BaseModel):
    """Declares what a field type supports in the designer and runtime."""

    supports_options: bool = False
    supports_multiple: bool = False
    supports_default: bool = True
    supports_validation: bool = True
    supports_conditions: bool = True
    # Per-field validation operators offered for this type (empty = none).
    validation_ops: list[ValidationOpSpec] = Field(default_factory=list)
    # Number fields expose an int/float subtype selector.
    supports_subtype: bool = False
    # Text fields expose a single/multi-line toggle.
    supports_multiline: bool = False
    # Whether this field selects devices and routes to related_targets (not inputs).
    is_target_role: bool = False
    # Default routing destination for values of this field type.
    routes_to: Literal["inputs", "related_targets"] = "inputs"


class FieldTypeManifest(BaseModel):
    """Frontend-safe description of a registered field type."""

    type: str = Field(..., description="Field type id, e.g. 'core.text'")
    label: str
    category: str = Field(
        ..., description="Palette group: 'Core', 'Inventory', 'Secrets', 'Approval'"
    )
    icon: str = Field("square", description="Lucide icon name")
    capabilities: FieldTypeCapabilities = Field(default_factory=FieldTypeCapabilities)
    default_config: dict[str, Any] = Field(default_factory=dict)


class OptionSourceManifest(BaseModel):
    """Frontend-safe description of a registered option source."""

    kind: str = Field(..., description="Option source kind id, e.g. 'inventory.devices'")
    label: str
    category: str
    supports_cascading: bool = False
    supports_search: bool = False


# ── Validation problems ───────────────────────────────────────


class ValidationProblem(BaseModel):
    """A problem detected by the interface graph compiler or validator."""

    severity: InterfaceProblemSeverity
    code: str = Field(..., description="Machine-readable problem code")
    message: str
    node_id: str | None = None
    edge_id: str | None = None


# ── API request / response schemas ───────────────────────────


class InterfaceGraphResponse(BaseModel):
    """Response for GET /flows/{flow_id}/interface."""

    graph: InterfaceGraph
    compiled_contract: CompiledInterfaceContract | None = None


class InterfaceValidateRequest(BaseModel):
    """Request body for POST /flows/{flow_id}/interface/validate.

    ``graph`` validates an in-memory (unsaved) graph; when omitted, the
    flow's persisted graph is validated instead.
    """

    graph: InterfaceGraph | None = None


class InterfaceValidateResponse(BaseModel):
    """Response for POST /flows/{flow_id}/interface/validate."""

    valid: bool
    problems: list[ValidationProblem] = Field(default_factory=list)
    compiled_contract: CompiledInterfaceContract | None = None


class InterfaceOptionItem(BaseModel):
    """A single selectable option returned by an option source."""

    value: str
    label: str
    description: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class InterfaceOptionsRequest(BaseModel):
    """Request body for POST /flows/{flow_id}/interface/options."""

    field_id: str = Field(..., description="Field whose options to resolve")
    current_values: dict[str, Any] = Field(
        default_factory=dict, description="Current form values (for cascading filters)"
    )
    search: str | None = Field(None, max_length=255)
    limit: int = Field(100, ge=1, le=500)


class InterfaceOptionsResponse(BaseModel):
    """Response for POST /flows/{flow_id}/interface/options."""

    options: list[InterfaceOptionItem] = Field(default_factory=list)
    total: int = 0
    truncated: bool = False


class InterfacePreviewResolveRequest(BaseModel):
    """Request body for POST /flows/{flow_id}/interface/preview-resolve."""

    submitted_values: dict[str, Any] = Field(default_factory=dict)


class InterfacePreviewResolveResponse(BaseModel):
    """Response for POST /flows/{flow_id}/interface/preview-resolve."""

    resolved: dict[str, Any] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # Device-target fields exposed as flow steps see them: { role: [device_id, ...] }.
    related_targets: dict[str, list[str]] = Field(default_factory=dict)


# =============================================================================
# Dashboard Schemas (GET /dashboard/stats — the Home page overview)
# =============================================================================


class DashboardActiveRuns(BaseModel):
    """In-flight run counts by status (runs that have not finished)."""

    pending: int = Field(0, ge=0, description="Runs created but not yet started")
    running: int = Field(0, ge=0, description="Runs currently executing")
    paused: int = Field(0, ge=0, description="Runs paused by an operator")
    waiting_approval: int = Field(0, ge=0, description="Runs blocked on an approval gate")
    waiting_window: int = Field(
        0, ge=0, description="Runs held until their maintenance window opens"
    )
    total: int = Field(0, ge=0, description="All in-flight runs (sum of the buckets above)")


class DashboardRunWindow(BaseModel):
    """Terminal run outcomes that finished within a trailing time window."""

    succeeded: int = Field(0, ge=0, description="Runs that finished with SUCCESS in the window")
    failed: int = Field(0, ge=0, description="Runs that finished with FAILED in the window")
    cancelled: int = Field(0, ge=0, description="Runs that finished with CANCELLED in the window")
    total: int = Field(0, ge=0, description="All runs that finished in the window")


class DashboardRunDay(BaseModel):
    """Terminal run outcomes for one UTC calendar day (activity chart bucket)."""

    day: date = Field(..., description="UTC calendar day the runs finished on")
    succeeded: int = Field(0, ge=0, description="Runs that finished with SUCCESS on this day")
    failed: int = Field(0, ge=0, description="Runs that finished with FAILED on this day")
    cancelled: int = Field(0, ge=0, description="Runs that finished with CANCELLED on this day")
    duration_p50_seconds: float | None = Field(
        None,
        ge=0,
        description="Median wall-clock duration of runs that SUCCEEDED on this day, or null when "
        "none did. Successes only: a run that fails on startup finishes in milliseconds and "
        "would drag the median toward zero while the work itself got slower",
    )
    duration_p95_seconds: float | None = Field(
        None,
        ge=0,
        description="95th-percentile duration of runs that SUCCEEDED on this day, or null when "
        "none did. The tail is what users actually notice",
    )


class DashboardResourceCounts(BaseModel):
    """Active (non-deleted) resource counts visible to the caller's organization."""

    flows: int = Field(0, ge=0, description="Flow definitions")
    devices: int = Field(0, ge=0, description="Devices in the inventory")
    sites: int = Field(0, ge=0, description="Sites")
    schedules: int = Field(0, ge=0, description="Schedules (all lifecycle states)")
    schedules_active: int = Field(0, ge=0, description="Schedules currently active")
    webhooks: int = Field(0, ge=0, description="Webhook endpoints (enabled and disabled)")
    webhooks_enabled: int = Field(0, ge=0, description="Webhook endpoints currently enabled")
    secrets: int = Field(0, ge=0, description="Secret references")
    variables: int = Field(0, ge=0, description="Global variables")
    git_repositories: int = Field(0, ge=0, description="Git repositories")


class DashboardRecentRun(BaseModel):
    """Compact run row for the Home page's recent-runs list."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str = Field(..., description="User-facing run name")
    flow_id: UUID | None = Field(None, description="Flow the run executed (NULL if deleted)")
    flow_name: str = Field(..., description="Denormalized flow name (survives flow deletion)")
    status: RunStatus
    created_at: DateTimeUTC
    started_at: DateTimeUTC | None
    finished_at: DateTimeUTC | None


class DashboardApproval(BaseModel):
    """Pending approval with the run context needed to act on it."""

    id: UUID
    run_id: UUID
    run_name: str = Field(..., description="Name of the run the approval belongs to")
    flow_name: str = Field(..., description="Flow the run executed")
    title: str = Field(..., description="Approval title as authored on the step")
    requested_at: DateTimeUTC
    expires_at: DateTimeUTC | None = Field(
        None,
        description="When the approval times out (requested_at + timeout_seconds); "
        "null when the step declares no timeout",
    )


class DashboardUpcomingRun(BaseModel):
    """A schedule that is due to fire soon."""

    id: UUID
    name: str = Field(..., description="Schedule name")
    flow_id: UUID | None = Field(None, description="Flow to run (NULL if the flow was deleted)")
    flow_name: str = Field(..., description="Denormalized flow name")
    next_run_at: DateTimeUTC = Field(..., description="When this schedule fires next")
    schedule_type: ScheduleType


class DashboardMyWork(BaseModel):
    """What the signed-in user personally needs to look at.

    Run ownership is matched on the actor recorded at run creation, so
    schedule- and webhook-triggered runs are nobody's personal work.
    """

    can_approve: bool = Field(
        ..., description="True when the caller's role in this organization may decide approvals"
    )
    pending_approvals: int = Field(
        0,
        ge=0,
        description="Approvals awaiting a decision the caller may make (0 when they cannot)",
    )
    active_runs: int = Field(0, ge=0, description="Caller's own runs still in flight")
    failed_runs: int = Field(
        0, ge=0, description="Caller's own runs that failed inside the selected window"
    )
    recent_runs: list[DashboardRecentRun] = Field(
        ..., description="Caller's own most recent runs, newest first"
    )


class DashboardStats(BaseModel):
    """Aggregated organization overview for the Home page.

    Every figure is scoped to the caller's active organization, plus the
    designated shared organization, matching the list endpoints. Nothing
    deployment-wide belongs here: the worker fleet and the rest of the
    infrastructure picture live in ``PlatformHealth``, behind the platform
    admin role that reading them warrants.
    """

    window_days: int = Field(
        ..., ge=1, le=30, description="Length of the selected trailing window, echoed back"
    )
    active_runs: DashboardActiveRuns = Field(..., description="In-flight runs by status")
    runs_24h: DashboardRunWindow = Field(
        ..., description="Outcomes of runs that finished in the last 24 hours (rolling window)"
    )
    runs_window: DashboardRunWindow = Field(
        ...,
        description="Outcomes of runs that finished inside the selected trailing window",
    )
    run_activity: list[DashboardRunDay] = Field(
        ...,
        description="Per-day terminal run outcomes across the selected window, in UTC calendar "
        "days (oldest first, days with no finished runs included as zeros)",
    )
    my_work: DashboardMyWork = Field(
        ..., description="The signed-in caller's own approvals and runs"
    )
    expiring_approvals: list[DashboardApproval] = Field(
        ...,
        description="Pending approvals whose timeout elapses soonest, within the alert horizon",
    )
    upcoming_runs: list[DashboardUpcomingRun] = Field(
        ..., description="Active schedules due to fire soonest, within the look-ahead horizon"
    )
    pending_approvals: int = Field(0, ge=0, description="Approval requests awaiting a decision")
    resources: DashboardResourceCounts = Field(
        ..., description="Active resource counts for the organization"
    )
    recent_runs: list[DashboardRecentRun] = Field(
        ..., description="Most recently created runs, newest first"
    )
    generated_at: DateTimeUTC = Field(..., description="Server time the snapshot was computed at")


class InventorySyncHealth(BaseModel):
    """External inventory provider sync health over some set of providers.

    One shape for both scopes: ``PlatformHealth`` reports it across every
    organization, ``OrgHealth`` for one. Sharing the model is what keeps the
    two cards from quietly disagreeing about what "overdue" means.
    """

    total: int = Field(0, ge=0, description="Enabled provider configurations")
    ok: int = Field(0, ge=0, description="Providers whose last sync succeeded")
    failing: int = Field(0, ge=0, description="Providers whose last sync failed")
    partial: int = Field(
        0,
        ge=0,
        description="Providers whose last sync brought devices and sites up to date "
        "but had at least one object type fail",
    )
    running: int = Field(0, ge=0, description="Providers currently syncing")
    never_synced: int = Field(0, ge=0, description="Providers that have never synced")
    overdue: int = Field(0, ge=0, description="Providers whose next scheduled sync time has passed")


# =============================================================================
# Organization Health Schemas (GET /dashboard/org-health — org admins)
# =============================================================================
#
# Every figure below is scoped with the STRICT org filter, not the read filter
# the rest of the dashboard uses. This section exists to answer "what must I
# fix", and shared-organization rows are read-only from a consumer org — the
# write guard in ``tenancy_orm`` refuses to touch them. Reporting one here
# would be an alarm the reader has no way to clear.


class OrgHealthMembers(BaseModel):
    """Who is in the organization, which roles they hold, and who still shows up.

    Counts active user accounts only: a deactivated member cannot sign in, so
    counting them would report coverage the organization does not have.
    """

    total: int = Field(0, ge=0, description="Members of this organization")
    admins: int = Field(0, ge=0, description="Members who can administer the organization")
    approvers: int = Field(
        0,
        ge=0,
        description="Members whose role lets them decide approvals (admins included). "
        "Platform administrators can decide anywhere, but are only counted when they "
        "hold a membership here: the question is whether the organization can clear "
        "its own queue without outside help",
    )
    signed_in_recently: int = Field(
        0, ge=0, description="Members who signed in inside the selected window"
    )
    dormant: int = Field(
        0,
        ge=0,
        description="Members who have signed in at some point, but not inside the window",
    )
    never_signed_in: int = Field(
        0,
        ge=0,
        description="Members who have never signed in — invited, and still not onboarded",
    )


class OrgHealthActor(BaseModel):
    """One person's run activity inside the window."""

    actor: str = Field(
        ...,
        description="Actor recorded when the run was created: the username, falling back to "
        "the subject when no username was present on the token",
    )
    runs: int = Field(0, ge=0, description="Runs this actor started inside the window")
    failed: int = Field(0, ge=0, description="How many of those runs failed")


class OrgHealthActivity(BaseModel):
    """Who is actually using the organization, and how much of it is automated."""

    runs_by_people: int = Field(
        0, ge=0, description="Runs a person started by hand inside the window"
    )
    runs_by_automation: int = Field(
        0,
        ge=0,
        description="Runs started by a schedule, a webhook, or a parent flow inside the "
        "window. Read beside runs_by_people this is the automation ratio — the reason "
        "the platform is there in the first place",
    )
    contributors: int = Field(
        0, ge=0, description="Distinct people who started at least one run inside the window"
    )
    busiest_actors: list[OrgHealthActor] = Field(
        ...,
        description="People who started the most runs inside the window, busiest first, with "
        "how many of their runs failed",
    )


class OrgHealthApprovals(BaseModel):
    """Approvals waiting on a human, and whether this organization has one."""

    pending: int = Field(0, ge=0, description="Approval requests awaiting a decision")
    oldest_pending_seconds: float | None = Field(
        None,
        ge=0,
        description="How long the longest-waiting request has been pending, or null when "
        "nothing is pending",
    )
    unattended: bool = Field(
        False,
        description="True when approvals are pending and no member holds a role that can "
        "decide them — the queue cannot drain and only an admin can fix it by granting "
        "the role",
    )


class OrgHealthSchedules(BaseModel):
    """Whether this organization's schedules are actually firing."""

    active: int = Field(0, ge=0, description="Schedules in the ACTIVE state")
    overdue: int = Field(
        0,
        ge=0,
        description="Active schedules whose next run was due more than "
        "``overdue_after_seconds`` ago and has not fired",
    )
    overdue_after_seconds: float = Field(
        ...,
        gt=0,
        description="Grace period a schedule gets past its due time before it counts as "
        "overdue, derived from the scheduler's own poll interval",
    )


class OrgHealthFlowFailures(BaseModel):
    """One flow's recent failure record, for triage."""

    flow_id: UUID | None = Field(None, description="Flow that failed (null once it is deleted)")
    flow_name: str = Field(..., description="Denormalized flow name (survives flow deletion)")
    failed_24h: int = Field(0, ge=0, description="Runs of this flow that failed in the last 24h")
    finished_24h: int = Field(
        0, ge=0, description="Runs of this flow that reached any terminal state in the last 24h"
    )


class OrgHealth(BaseModel):
    """What an organization administrator alone can unblock, for their own org.

    Distinct from ``DashboardStats`` (the same organization, but for every
    member) and from ``PlatformHealth`` (the deployment, for platform admins).
    Nothing here spans tenants: an organization admin reading this sees their
    own organization and no other.

    Two kinds of figure sit side by side on purpose. Some are alarms — an
    approval queue nobody can decide, schedules that stopped firing — and drive
    ``status``. The rest describe how the organization is being used: who signs
    in, who runs what, how much of the work is automated. An admin needs both
    to answer "is this healthy, and is anyone actually using it".
    """

    status: Literal["healthy", "attention"] = Field(
        ...,
        description="Two states, not three: nothing an organization administrator owns can "
        "take the deployment down, so the only question is whether work is moving. "
        "``attention`` when approvals are unattended, schedules are overdue, or an "
        "inventory provider is failing",
    )
    org_id: UUID = Field(..., description="Organization the snapshot describes")
    org_slug: str = Field(..., description="Slug of that organization")
    org_name: str = Field(..., description="Display name of that organization")
    window_days: int = Field(
        ...,
        ge=1,
        le=30,
        description="Length of the trailing window the membership-activity and contributor "
        "figures cover, echoed back",
    )
    members: OrgHealthMembers = Field(..., description="Membership, role coverage and sign-ins")
    activity: OrgHealthActivity = Field(
        ..., description="Who is running work here, and how much of it is automated"
    )
    approvals: OrgHealthApprovals = Field(..., description="Approval queue state")
    schedules: OrgHealthSchedules = Field(..., description="Whether schedules are firing")
    inventory_sync: InventorySyncHealth = Field(
        ..., description="This organization's inventory provider sync health"
    )
    failing_flows: list[OrgHealthFlowFailures] = Field(
        ...,
        description="Flows with the most failed runs in the last 24 hours, worst first. "
        "Deliberately does not drive ``status``: a failed run is an ordinary event, and "
        "letting one flip the verdict would leave every busy organization permanently "
        "flagged",
    )
    generated_at: DateTimeUTC = Field(..., description="Server time the snapshot was computed at")


# =============================================================================
# Platform Health Schemas (GET /platform/health — platform admins only)
# =============================================================================


class PlatformSubsystem(BaseModel):
    """Reachability of one infrastructure dependency."""

    status: Literal["healthy", "unhealthy"] = Field(
        ..., description="Whether the dependency answered its health probe"
    )
    detail: str | None = Field(
        None, description="Failure detail when unhealthy; omitted when the probe succeeded"
    )


class PlatformSubsystems(BaseModel):
    """The dependencies the control plane cannot serve traffic without."""

    database: PlatformSubsystem = Field(..., description="PostgreSQL connectivity")
    temporal: PlatformSubsystem = Field(..., description="Temporal frontend connectivity")
    secrets: PlatformSubsystem = Field(
        ...,
        description="Secret backend reachability. A run that resolves a secret fails "
        "when this is down, so it belongs beside the database and Temporal.",
    )
    object_storage: PlatformSubsystem = Field(
        ..., description="Object storage endpoint backing file repositories and artifacts"
    )


class PlatformTaskQueue(BaseModel):
    """Temporal task-queue saturation: whether work is piling up."""

    name: str = Field(..., description="Task queue described")
    reachable: bool = Field(
        ..., description="False when Temporal could not answer the describe call"
    )
    workflow_backlog: int = Field(
        0, ge=0, description="Approximate workflow tasks waiting to be picked up"
    )
    activity_backlog: int = Field(
        0, ge=0, description="Approximate activity tasks waiting to be picked up"
    )
    oldest_backlog_seconds: float = Field(
        0.0,
        ge=0,
        description="Age of the oldest backlogged task; the signal that work is stuck "
        "rather than merely busy",
    )
    workflow_pollers: int = Field(
        0, ge=0, description="Workers currently polling the queue for workflow tasks"
    )


class PlatformOrgUsage(BaseModel):
    """Per-organization activity, for spotting which tenant is busy or on fire."""

    org_id: UUID
    slug: str
    name: str
    is_active: bool
    active_runs: int = Field(0, ge=0, description="In-flight runs in this organization")
    failed_24h: int = Field(0, ge=0, description="Runs that failed here in the last 24 hours")


class PlatformMaintenance(BaseModel):
    """Rollup of the internal maintenance-job registry."""

    total: int = Field(0, ge=0, description="Registered maintenance jobs")
    healthy: int = Field(0, ge=0, description="Jobs that last ran cleanly and are not overdue")
    running: int = Field(0, ge=0, description="Jobs currently executing within their lease")
    failed: int = Field(0, ge=0, description="Jobs whose last run failed")
    overdue: int = Field(0, ge=0, description="Jobs that missed their scheduled interval")
    stale_running: int = Field(0, ge=0, description="Jobs whose lease expired mid-run")
    disabled: int = Field(0, ge=0, description="Jobs disabled by configuration")
    never_run: int = Field(0, ge=0, description="Jobs registered but never executed")
    attention: list[str] = Field(
        ...,
        description="Names of jobs in a failed, overdue, or stale-running state "
        "(job names are platform configuration, not tenant data)",
    )


class PlatformWorkers(BaseModel):
    """Worker fleet drawn from the heartbeat registry."""

    online: int = Field(0, ge=0, description="Workers with a fresh heartbeat")
    stale: int = Field(0, ge=0, description="Workers past the stale-heartbeat threshold")
    total: int = Field(0, ge=0, description="Workers known to the registry")
    assigned_runs: int = Field(
        0, ge=0, description="Runs pinned to online workers (advisory load signal)"
    )
    out_of_step: list[str] = Field(
        default_factory=list,
        description=(
            "Ids of the online workers that are not known to match this API: another "
            "build, a missing step handler, or a worker that reports neither"
        ),
    )


class PlatformOrganizations(BaseModel):
    """Tenant directory size."""

    total: int = Field(0, ge=0, description="Organizations on this deployment")
    active: int = Field(0, ge=0, description="Organizations currently active")


class PlatformRunLoad(BaseModel):
    """Execution load across every tenant, as counts only.

    Deliberately aggregate: platform admins get the fleet-wide numbers they
    need to spot trouble without this endpoint disclosing any tenant's run,
    flow, or organization names (the same stance the cross-org file-usage
    scan takes in ``routers/repositories.py``).
    """

    active_runs: int = Field(0, ge=0, description="In-flight runs across all organizations")
    succeeded_24h: int = Field(
        0, ge=0, description="Runs that finished successfully in the last 24 hours, all orgs"
    )
    failed_24h: int = Field(
        0, ge=0, description="Runs that failed in the last 24 hours, all organizations"
    )


class PlatformHealth(BaseModel):
    """Deployment-wide health snapshot for platform administrators.

    Unlike ``DashboardStats`` — which is scoped to the caller's active
    organization — every figure here spans the whole deployment, so the
    endpoint is restricted to platform admins (realm ``admin``) by living on
    a platform-classified route.
    """

    status: Literal["healthy", "degraded", "unhealthy"] = Field(
        ...,
        description="Overall verdict: unhealthy when a subsystem is down, degraded when "
        "maintenance jobs need attention or no worker is online, healthy otherwise",
    )
    subsystems: PlatformSubsystems = Field(..., description="Infrastructure dependencies")
    workers: PlatformWorkers = Field(..., description="Worker fleet health")
    maintenance: PlatformMaintenance = Field(..., description="Maintenance-job registry rollup")
    organizations: PlatformOrganizations = Field(..., description="Tenant directory size")
    runs: PlatformRunLoad = Field(..., description="Cross-tenant execution load (counts only)")
    task_queue: PlatformTaskQueue = Field(
        ..., description="Temporal task-queue saturation for the shared queue"
    )
    inventory_sync: InventorySyncHealth = Field(
        ..., description="External inventory provider sync health, across every tenant"
    )
    organizations_usage: list[PlatformOrgUsage] = Field(
        ...,
        description="Busiest organizations by in-flight runs, then recent failures "
        "(platform admins can already enumerate organizations)",
    )
    generated_at: DateTimeUTC = Field(..., description="Server time the snapshot was computed at")
