# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The image cleanup: the retention rules, what they remove, and the job that removes it.

Platform admins set the rules on the Retention page (Artifacts → Container
Images). They apply to every namespace; the table holds them per scope, so an
organization's own rules can follow later without a new shape.

- **Cached copies** (``orgs/<slug>/<host>/…`` and ``global/<host>/…``): a copy
  is one image (one digest) with its tags, the tag it was saved under and its
  ``sha256_<upstream digest>`` key tag. Its last use is its newest push or
  pull. The ``cache_keep_newest`` most recently used copies of each
  repository stay; of the rest, a copy nobody used for ``cache_unused_days``
  is deleted with its tags.
- **Build tags**: ``container.build`` tags every image it pushes
  ``run-<the run id's first 8 characters>``. In an organization's own
  repositories (``orgs/<slug>/<image>``), the ``run_tags_keep_newest`` most
  recently pushed run tags of each repository stay; of the rest, a run tag
  pushed more than ``run_tags_max_age_days`` ago is deleted. An image whose
  every tag goes goes with them; one that keeps another tag (``latest``,
  ``v1.2``) stays under it. Tags people set are never deleted.
- Organization and global images otherwise are never deleted automatically.

A number of days of 0 means never; a count of 0 keeps none. Whatever the
rules say, an image is kept while a run that has not finished names its
digest in a step's result (the image a ``tf.plan`` waiting for approval
recorded, which its ``tf.apply`` pulls), and while it was pulled within
``RECENT_PULL_GRACE``, since a step still running names its image only once
it finishes. A copy or tag zot has no push or pull time for is kept too.

The cleanup deletes tags, never an image by its digest, and reads each
repository and the runs again just before it deletes there (see
:func:`run_cleanup`), so what changed since its scan is not deleted on the
strength of the scan. An image left without tags stays readable by its
digest until zot's next garbage collection, which runs daily, removes it.

Times and sizes come from zot's own records (its search extension). Deleting
an image frees its layers only where no other image uses them, so the bytes
reported are an upper bound.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import PLATFORM_SCOPE, RetentionPolicy
from ..permissions import CONTAINER_IMAGE
from ..settings import RegistrySettings
from .container_images import (
    ImageTag,
    RegistryBackendError,
    RepositoryDetail,
    ZotClient,
)
from .registry_tokens import (
    GLOBAL_NAMESPACE,
    ORG_NAMESPACE_ROOT,
    RegistryTokenKeyError,
    looks_like_host,
    signer_for,
)

#: The defaults while no rules are saved (the cached-copy window comes from
#: HEGEMONY_REGISTRY_CACHE_RETENTION).
DEFAULT_CACHE_KEEP_NEWEST = 1
DEFAULT_RUN_TAGS_MAX_AGE_DAYS = 30
DEFAULT_RUN_TAGS_KEEP_NEWEST = 10

#: Bounds of what the page accepts: ten years, a thousand images.
MAX_DAYS = 3650
MAX_KEEP = 1000

#: The tag container.build gives every image it builds.
RUN_TAG_RE = re.compile(r"^run-[0-9a-f]{8}$")
#: A digest as step results name it (``<repository>@sha256:<hex>``).
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
#: Failed deletes a run's notes list, at most.
_MAX_FAILURES_NOTED = 20
#: An image pulled within this long is never deleted: a step that pulled it
#: and is still running names its digest only once it finishes.
RECENT_PULL_GRACE = timedelta(days=1)

RULE_CACHE = "cache"
RULE_RUN_TAGS = "run_tags"


class RetentionError(Exception):
    """The cleanup cannot run: no signing key, say. The message is safe to show."""


@dataclass(frozen=True)
class RetentionRules:
    """The four numbers of the Retention page."""

    cache_unused_days: int
    cache_keep_newest: int
    run_tags_max_age_days: int
    run_tags_keep_newest: int

    def __post_init__(self) -> None:
        for name, value, upper in (
            ("cache_unused_days", self.cache_unused_days, MAX_DAYS),
            ("cache_keep_newest", self.cache_keep_newest, MAX_KEEP),
            ("run_tags_max_age_days", self.run_tags_max_age_days, MAX_DAYS),
            ("run_tags_keep_newest", self.run_tags_keep_newest, MAX_KEEP),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= upper:
                raise ValueError(f"{name} must be a whole number from 0 to {upper}")


def default_rules(settings: RegistrySettings) -> RetentionRules:
    """The rules that apply while none are saved."""
    return RetentionRules(
        cache_unused_days=min(settings.cache_retention_days, MAX_DAYS),
        cache_keep_newest=DEFAULT_CACHE_KEEP_NEWEST,
        run_tags_max_age_days=DEFAULT_RUN_TAGS_MAX_AGE_DAYS,
        run_tags_keep_newest=DEFAULT_RUN_TAGS_KEEP_NEWEST,
    )


def rules_of(row: RetentionPolicy) -> RetentionRules:
    """A saved row's rules."""
    return RetentionRules(
        cache_unused_days=row.cache_unused_days,
        cache_keep_newest=row.cache_keep_newest,
        run_tags_max_age_days=row.run_tags_max_age_days,
        run_tags_keep_newest=row.run_tags_keep_newest,
    )


async def saved_policy(db: AsyncSession) -> RetentionPolicy | None:
    """The platform-wide rules as saved, or None while none are."""
    return await db.scalar(select(RetentionPolicy).where(RetentionPolicy.scope == PLATFORM_SCOPE))


async def current_rules(db: AsyncSession, settings: RegistrySettings) -> RetentionRules:
    """The rules the cleanup applies now: the saved ones, else the defaults.

    Every namespace gets the platform-wide rules; this is where an
    organization's own rules would be looked up first.
    """
    row = await saved_policy(db)
    return rules_of(row) if row is not None else default_rules(settings)


async def save_rules(
    db: AsyncSession,
    rules: RetentionRules,
    *,
    actor_sub: str | None,
    actor_username: str | None,
    now: datetime | None = None,
) -> tuple[RetentionPolicy, RetentionRules | None]:
    """Store the platform-wide rules; returns the row and the rules it replaced (None: defaults).

    Does not commit.
    """
    now = now or datetime.now(UTC)
    row = await saved_policy(db)
    before = rules_of(row) if row is not None else None
    if row is None:
        row = RetentionPolicy(scope=PLATFORM_SCOPE, org_id=None, created_at=now)
        db.add(row)
    for name, value in asdict(rules).items():
        setattr(row, name, value)
    row.updated_at = now
    row.updated_by = actor_username
    row.updated_by_sub = actor_sub
    await db.flush()
    return row, before


# ---------------------------------------------------------------------------
# What the rules remove
# ---------------------------------------------------------------------------


def repository_rule(name: str) -> str | None:
    """Which rule applies to a repository: cached copies, build tags, or none.

    ``orgs/<slug>/<host>/…`` and ``global/<host>/…`` hold cached copies;
    ``orgs/<slug>/<image>`` an organization's own images, whose run tags
    expire; ``global/<image>`` the platform's own images, which no rule
    touches.
    """
    parts = name.split("/")
    if parts[0] == ORG_NAMESPACE_ROOT and len(parts) >= 3:
        path = parts[2:]
    elif parts[0] == GLOBAL_NAMESPACE and len(parts) >= 2:
        path = parts[1:]
    else:
        return None
    if len(path) >= 2 and looks_like_host(path[0]):
        return RULE_CACHE
    return RULE_RUN_TAGS if parts[0] == ORG_NAMESPACE_ROOT else None


@dataclass(frozen=True)
class Removal:
    """Tags the cleanup deletes from one image; the image goes once they are all its tags.

    The cleanup deletes tags, never an image by its digest: a tag someone adds
    to the image after the cleanup read the repository stays, and so does the
    image under it. An image left without tags is removed by zot's next
    garbage collection.
    """

    repository: str
    digest: str
    # The tags that go.
    tags: tuple[str, ...]
    rule: str
    # The copy's last push or pull; for run tags, their push.
    last_used_at: datetime | None
    # Whether the tags are all the image's tags, so the image goes with them.
    deletes_image: bool
    # The image's size when it goes, else 0.
    frees_bytes: int

    @property
    def reference(self) -> str:
        """How pages and audit entries name it: the digest when the image goes, else its tags."""
        return self.digest if self.deletes_image else ", ".join(self.tags)


@dataclass
class CleanupPlan:
    """What the rules remove now, and what they keep on purpose."""

    removals: list[Removal] = field(default_factory=list)
    repositories_scanned: int = 0
    # Images kept because a run that has not finished names their digest.
    kept_for_runs: int = 0
    # Images kept because something pulled them within RECENT_PULL_GRACE: a
    # step still running names its image only once it finishes.
    kept_recently_pulled: int = 0
    # Copies and tags kept because zot has no push or pull time for them.
    kept_without_times: int = 0

    @property
    def images(self) -> int:
        """Images the plan deletes."""
        return sum(1 for removal in self.removals if removal.deletes_image)

    @property
    def tags(self) -> int:
        """Tags the plan deletes, those of deleted images included."""
        return sum(len(removal.tags) for removal in self.removals)

    @property
    def frees_bytes(self) -> int:
        """At most this much is freed: layers other images share stay."""
        return sum(removal.frees_bytes for removal in self.removals)


def _last_use(tags: Iterable[ImageTag]) -> datetime | None:
    times = [moment for tag in tags for moment in (tag.pushed_at, tag.last_pulled_at) if moment]
    return max(times) if times else None


def _pulled_since(tags: Iterable[ImageTag], moment: datetime) -> bool:
    return any(tag.last_pulled_at is not None and tag.last_pulled_at > moment for tag in tags)


def _newest_first(moment: datetime | None) -> tuple[bool, datetime]:
    # Unknown times sort last, so they never push a known copy out of the kept ones.
    return (moment is not None, moment or datetime.min.replace(tzinfo=UTC))


def plan_copies(
    detail: RepositoryDetail,
    rules: RetentionRules,
    now: datetime,
    protected: set[str],
    plan: CleanupPlan,
) -> None:
    """Add a cache repository's copies the rules delete to ``plan``."""
    if rules.cache_unused_days == 0:
        return
    by_digest: dict[str, list[ImageTag]] = defaultdict(list)
    for tag in detail.tags:
        by_digest[tag.digest].append(tag)
    copies = sorted(
        ((digest, tags, _last_use(tags)) for digest, tags in by_digest.items()),
        key=lambda copy: _newest_first(copy[2]),
        reverse=True,
    )
    # At least a day: a copy pulled within RECENT_PULL_GRACE is never past it.
    cutoff = now - timedelta(days=rules.cache_unused_days)
    for digest, tags, last_used in copies[rules.cache_keep_newest :]:
        if last_used is None:
            plan.kept_without_times += 1
            continue
        if last_used > cutoff:
            continue
        if digest in protected:
            plan.kept_for_runs += 1
            continue
        plan.removals.append(
            Removal(
                repository=detail.name,
                digest=digest,
                tags=tuple(sorted(tag.tag for tag in tags)),
                rule=RULE_CACHE,
                last_used_at=last_used,
                deletes_image=True,
                frees_bytes=max((tag.size_bytes or 0 for tag in tags), default=0),
            )
        )


def plan_run_tags(
    detail: RepositoryDetail,
    rules: RetentionRules,
    now: datetime,
    protected: set[str],
    plan: CleanupPlan,
) -> None:
    """Add an organization repository's run tags the rules delete to ``plan``."""
    if rules.run_tags_max_age_days == 0:
        return
    run_tags = sorted(
        (tag for tag in detail.tags if RUN_TAG_RE.match(tag.tag)),
        key=lambda tag: _newest_first(tag.pushed_at),
        reverse=True,
    )
    cutoff = now - timedelta(days=rules.run_tags_max_age_days)
    expired: dict[str, list[ImageTag]] = defaultdict(list)
    for tag in run_tags[rules.run_tags_keep_newest :]:
        if tag.pushed_at is None:
            plan.kept_without_times += 1
            continue
        if tag.pushed_at > cutoff:
            continue
        expired[tag.digest].append(tag)
    for digest, going in expired.items():
        every = [tag for tag in detail.tags if tag.digest == digest]
        if digest in protected:
            plan.kept_for_runs += 1
            continue
        if _pulled_since(every, now - RECENT_PULL_GRACE):
            plan.kept_recently_pulled += 1
            continue
        whole = len(going) == len(every)
        plan.removals.append(
            Removal(
                repository=detail.name,
                digest=digest,
                tags=tuple(sorted(tag.tag for tag in going)),
                rule=RULE_RUN_TAGS,
                last_used_at=max(tag.pushed_at for tag in going if tag.pushed_at),
                deletes_image=whole,
                frees_bytes=max((tag.size_bytes or 0 for tag in every), default=0) if whole else 0,
            )
        )


def plan_repository(
    detail: RepositoryDetail,
    rules: RetentionRules,
    now: datetime,
    protected: set[str],
    plan: CleanupPlan,
) -> None:
    """Add what the rules delete in one repository to ``plan``, by the rule its path takes."""
    rule = repository_rule(detail.name)
    if rule == RULE_CACHE:
        plan_copies(detail, rules, now, protected, plan)
    elif rule == RULE_RUN_TAGS:
        plan_run_tags(detail, rules, now, protected, plan)


async def plan_cleanup(
    client: ZotClient, rules: RetentionRules, now: datetime, protected: set[str]
) -> CleanupPlan:
    """What the rules delete now, read from zot.

    Raises :class:`RegistryBackendUnavailable` or :class:`RegistryBackendError`
    when zot cannot be read.
    """
    plan = CleanupPlan()
    for summary in await client.list_repositories():
        rule = repository_rule(summary.name)
        if rule is None or not summary.has_images:
            continue
        if rule == RULE_CACHE and rules.cache_unused_days == 0:
            continue
        if rule == RULE_RUN_TAGS and rules.run_tags_max_age_days == 0:
            continue
        detail = await client.repository(summary.name)
        if detail is None or not detail.tags:
            continue
        plan.repositories_scanned += 1
        plan_repository(detail, rules, now, protected, plan)
    plan.removals.sort(key=lambda removal: (removal.repository, removal.reference))
    return plan


async def digests_runs_still_need(db: AsyncSession) -> set[str]:
    """Every image digest a step result of a run that has not finished names.

    Read across every organization: the cleanup runs for all of them, from a
    maintenance tick or a platform admin's request alike.
    """
    from apps.api.models import Run, StepRun
    from apps.api.services.statuses import TERMINAL_RUN_STATUSES
    from apps.api.tenancy import UNSCOPED, current_org_id

    token = current_org_id.set(UNSCOPED)
    try:
        rows = await db.execute(
            select(StepRun.result_json)
            .join(Run, Run.id == StepRun.run_id)
            .where(Run.status.not_in(list(TERMINAL_RUN_STATUSES)))
            .where(StepRun.result_json.is_not(None))
        )
        found: set[str] = set()
        for (result,) in rows:
            found.update(_DIGEST_RE.findall(json.dumps(result, default=str)))
        return found
    finally:
        current_org_id.reset(token)


# ---------------------------------------------------------------------------
# Removing it
# ---------------------------------------------------------------------------


def zot_client(settings: RegistrySettings) -> ZotClient:
    """zot, with the tokens the API signs for itself."""
    try:
        signer = signer_for(settings.token_key)
    except RegistryTokenKeyError as exc:
        raise RetentionError(
            "The registry's token signing key is not set up (HEGEMONY_REGISTRY_TOKEN_KEY)"
        ) from exc
    return ZotClient(settings.zot_url, signer=signer)


@dataclass
class CleanupOutcome:
    """What one cleanup did."""

    plan: CleanupPlan
    done: list[Removal] = field(default_factory=list)
    # (repository, tag, why) for each delete zot refused.
    failed: list[tuple[str, str, str]] = field(default_factory=list)
    # Planned tags left alone because the repository or the runs changed
    # since the scan: a tag added, an image pulled, a run that named it.
    kept_since_scan: int = 0

    def notes(self, rules: RetentionRules) -> dict[str, Any]:
        """The run's notes, kept with the job's state and shown on the Retention page."""
        return {
            "rules": asdict(rules),
            "repositories_scanned": self.plan.repositories_scanned,
            "removed_images": sum(1 for removal in self.done if removal.deletes_image),
            "removed_tags": sum(len(removal.tags) for removal in self.done),
            "freed_bytes_at_most": sum(removal.frees_bytes for removal in self.done),
            "kept_for_runs": self.plan.kept_for_runs,
            "kept_recently_pulled": self.plan.kept_recently_pulled,
            "kept_without_times": self.plan.kept_without_times,
            "kept_since_scan": self.kept_since_scan,
            "failed": len(self.failed),
            "failures": [
                {"repository": repository, "reference": reference, "error": error}
                for repository, reference, error in self.failed[:_MAX_FAILURES_NOTED]
            ],
        }


async def _org_ids(db: AsyncSession, slugs: Iterable[str]) -> dict[str, UUID]:
    from apps.api.models import Organization

    wanted = sorted(set(slugs))
    if not wanted:
        return {}
    rows = await db.execute(
        select(Organization.slug, Organization.id).where(Organization.slug.in_(wanted))
    )
    return {slug: org_id for slug, org_id in rows.all()}


def _org_slug(repository: str) -> str | None:
    parts = repository.split("/")
    return parts[1] if parts[0] == ORG_NAMESPACE_ROOT and len(parts) >= 3 else None


async def _record(
    db: AsyncSession, repository: str, removals: list[Removal], org_id: UUID | None
) -> None:
    """One audit entry per repository, naming what the cleanup deleted there."""
    from apps.api.audit import emit_audit_log
    from packages.core.enums import AuditAction, AuditOutcome

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=CONTAINER_IMAGE,
        resource_id=repository,
        resource_name=repository,
        before_state={
            "repository": repository,
            "removed": [
                {
                    "reference": removal.reference,
                    "digest": removal.digest,
                    "tags": list(removal.tags),
                    "rule": removal.rule,
                    "last_used_at": (
                        removal.last_used_at.isoformat() if removal.last_used_at else None
                    ),
                    "size_bytes": removal.frees_bytes or None,
                }
                for removal in removals
            ],
        },
        extra_details={"reason": "retention"},
        org_id=org_id,
    )


async def run_cleanup(
    db: AsyncSession,
    client: ZotClient,
    rules: RetentionRules,
    now: datetime,
) -> CleanupOutcome:
    """Delete what the rules remove now, with an audit entry per repository.

    Scanning every repository takes a while, and steps, builds and people
    change the registry meanwhile. So just before it deletes in a repository,
    the cleanup reads that repository and the unfinished runs' digests again,
    applies the rules to what it reads, and deletes only the planned tags
    they still remove: a tag added since, a pull since, or a run that named
    the image since keeps it. It deletes tags, never an image by digest (see
    :class:`Removal`).

    A delete zot refuses is noted and the cleanup goes on; zot becoming
    unreachable stops it (:class:`RegistryBackendUnavailable`), keeping the
    audit entries of what was already deleted.
    """
    plan = await plan_cleanup(client, rules, now, await digests_runs_still_need(db))
    outcome = CleanupOutcome(plan=plan)
    by_repository: Mapping[str, list[Removal]] = _grouped(plan.removals)
    org_ids = await _org_ids(db, filter(None, (_org_slug(name) for name in by_repository)))
    for repository, planned in by_repository.items():
        planned_tags = {(removal.digest, tag) for removal in planned for tag in removal.tags}
        current = CleanupPlan()
        detail = await client.repository(repository)
        if detail is not None and detail.tags:
            plan_repository(detail, rules, now, await digests_runs_still_need(db), current)
        done: list[Removal] = []
        try:
            for removal in current.removals:
                tags = [tag for tag in removal.tags if (removal.digest, tag) in planned_tags]
                deleted: list[str] = []
                for tag in tags:
                    try:
                        # False: something else deleted it first; nothing to record.
                        if await client.delete_reference(repository, tag):
                            deleted.append(tag)
                    except RegistryBackendError as exc:
                        outcome.failed.append((repository, tag, str(exc)[:300]))
                if deleted:
                    whole = removal.deletes_image and len(deleted) == len(removal.tags)
                    done.append(
                        replace(
                            removal,
                            tags=tuple(deleted),
                            deletes_image=whole,
                            frees_bytes=removal.frees_bytes if whole else 0,
                        )
                    )
        finally:
            outcome.kept_since_scan += len(planned_tags) - sum(
                1
                for removal in current.removals
                for tag in removal.tags
                if (removal.digest, tag) in planned_tags
            )
            if done:
                slug = _org_slug(repository)
                await _record(db, repository, done, org_ids.get(slug) if slug else None)
                await db.commit()
                outcome.done.extend(done)
    return outcome


async def run_retention_job(context: Any, db: AsyncSession, now: datetime) -> Any:
    """The daily cleanup (``registry:image_retention``), run by the platform's maintenance tick.

    Returns an ``ExtensionJobResult``: repositories scanned, references
    deleted, and the notes the Retention page shows.
    """
    from packages.core.extensions import ExtensionJobResult

    from ..settings import registry_settings

    settings = context.extension_settings
    if not isinstance(settings, RegistrySettings):
        settings = registry_settings()
    rules = await current_rules(db, settings)
    outcome = await run_cleanup(db, zot_client(settings), rules, now)
    return ExtensionJobResult(
        scanned=outcome.plan.repositories_scanned,
        affected=len(outcome.done),
        notes=outcome.notes(rules),
    )


def _grouped(removals: list[Removal]) -> dict[str, list[Removal]]:
    grouped: dict[str, list[Removal]] = defaultdict(list)
    for removal in removals:
        grouped[removal.repository].append(removal)
    return dict(grouped)


__all__ = [
    "MAX_DAYS",
    "MAX_KEEP",
    "RECENT_PULL_GRACE",
    "RULE_CACHE",
    "RULE_RUN_TAGS",
    "RUN_TAG_RE",
    "CleanupOutcome",
    "CleanupPlan",
    "Removal",
    "RetentionError",
    "RetentionRules",
    "current_rules",
    "default_rules",
    "digests_runs_still_need",
    "plan_cleanup",
    "plan_repository",
    "repository_rule",
    "rules_of",
    "run_cleanup",
    "run_retention_job",
    "save_rules",
    "saved_policy",
    "zot_client",
]
