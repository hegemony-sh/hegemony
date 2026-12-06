# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The image cleanup: its rules, what they remove, the daily job and the Retention page's routes.

zot is replaced by an in-memory registry behind ``httpx.MockTransport`` that
answers the two GraphQL shapes the cleanup reads (the repository list and a
repository's tags with their push and pull times) and the distribution API's
manifest delete, by digest or by tag.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from apps.api.models import AuditLog, MaintenanceJob, PersonalAccessToken, Run, StepRun
from apps.api.services import api_tokens as pat_svc
from apps.api.services.maintenance import extension_job_specs, run_due_jobs
from hegemony_registry.jobs import IMAGE_RETENTION_JOB_NAME
from hegemony_registry.permissions import CONTAINER_IMAGE, CONTAINER_IMAGE_RETENTION
from hegemony_registry.routers import retention as retention_router
from hegemony_registry.services import retention
from hegemony_registry.services.container_images import ImageTag, RepositoryDetail, ZotClient
from hegemony_registry.services.registry_tokens import signer_for
from hegemony_registry.services.retention import (
    CleanupPlan,
    RetentionRules,
    plan_copies,
    plan_run_tags,
    repository_rule,
    run_cleanup,
)
from hegemony_registry.settings import RegistrySettings, duration_days
from packages.core import get_settings
from packages.core.enums import MaintenanceJobStatus, RunStatus
from tests.api.registry_extension import (
    assert_page_reads_the_answer,
    enable_registry,
    page,
    set_registry_settings,
)

NOW = datetime(2026, 10, 10, 3, 0, tzinfo=UTC)
TOKEN_KEY = "retention-test-registry-token-key-0123456789abcdef"
SIGNER = signer_for(TOKEN_KEY)
BACKEND = "http://zot.test:5000"
RULES = RetentionRules(
    cache_unused_days=30, cache_keep_newest=1, run_tags_max_age_days=30, run_tags_keep_newest=2
)

ALPINE = "orgs/default/docker.io/library/alpine"
TOOLS = "orgs/default/tools/net"
GLOBAL_COPY = "global/ghcr.io/acme/base"
GLOBAL_OWN = "global/base"


def _digest(char: str) -> str:
    return "sha256:" + char * 64


def _days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _tag(
    tag: str,
    digest: str,
    *,
    pushed: datetime | None,
    pulled: datetime | None = None,
    size: int = 1000,
) -> ImageTag:
    return ImageTag(
        tag=tag,
        digest=digest,
        media_type="application/vnd.oci.image.manifest.v1+json",
        size_bytes=size,
        pushed_at=pushed,
        last_pulled_at=pulled,
        pull_count=0,
    )


def _detail(name: str, *tags: ImageTag) -> RepositoryDetail:
    return RepositoryDetail(
        name=name, size_bytes=None, last_updated=None, pull_count=0, tags=list(tags)
    )


# ---------------------------------------------------------------------------
# The rules on their own
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "rule"),
    [
        (ALPINE, "cache"),
        ("orgs/default/registry.example.com_5000/team/tool", "cache"),
        ("orgs/default/localhost/tool", "cache"),
        (GLOBAL_COPY, "cache"),
        (TOOLS, "run_tags"),
        ("orgs/default/tool", "run_tags"),
        (GLOBAL_OWN, None),
        ("global/tools/net", None),
        ("elsewhere/tool", None),
        ("orgs/default", None),
    ],
)
def test_a_repositorys_path_says_which_rule_applies(name: str, rule: str | None) -> None:
    assert repository_rule(name) == rule


@pytest.mark.parametrize(
    "fields",
    [
        {"cache_unused_days": -1},
        {"cache_keep_newest": 1001},
        {"run_tags_max_age_days": 3651},
        {"run_tags_keep_newest": True},
        {"cache_unused_days": 1.5},
    ],
)
def test_rules_out_of_bounds_are_refused(fields: dict[str, Any]) -> None:
    values: dict[str, Any] = {
        "cache_unused_days": 30,
        "cache_keep_newest": 1,
        "run_tags_max_age_days": 30,
        "run_tags_keep_newest": 10,
        **fields,
    }
    with pytest.raises(ValueError, match="must be a whole number"):
        RetentionRules(**values)


def test_the_cached_copy_window_starts_from_the_old_setting() -> None:
    assert duration_days("720h") == 30
    assert duration_days("1h") == 1
    assert duration_days("0") == 0
    assert RegistrySettings(cache_retention="2160h").cache_retention_days == 90
    assert retention.default_rules(RegistrySettings()) == RetentionRules(30, 1, 30, 10)
    with pytest.raises(ValueError, match="duration in hours"):
        RegistrySettings(cache_retention="30d")


def test_copies_nobody_used_go_but_the_newest_stays() -> None:
    plan = CleanupPlan()
    old, older, recent = _digest("a"), _digest("b"), _digest("c")
    detail = _detail(
        ALPINE,
        # Saved 100 days ago, last pulled 40 days ago: unused for 40 days.
        _tag("3.19", old, pushed=_days_ago(100), pulled=_days_ago(40), size=3000),
        _tag("sha256_" + "1" * 64, old, pushed=_days_ago(100), pulled=_days_ago(40), size=3000),
        # Older still, but the newest copy of the image: it stays (keep newest 1).
        _tag("3.18", older, pushed=_days_ago(200)),
        # Used yesterday.
        _tag("3.20", recent, pushed=_days_ago(60), pulled=_days_ago(1)),
    )

    plan_copies(detail, RULES, NOW, set(), plan)

    # 3.20 is the newest copy; 3.19 is past the window; 3.18 is too.
    assert [(r.reference, r.tags, r.frees_bytes) for r in plan.removals] == [
        (old, ("3.19", "sha256_" + "1" * 64), 3000),
        (older, ("3.18",), 1000),
    ]
    assert all(r.deletes_image and r.rule == "cache" for r in plan.removals)


def test_a_copy_a_run_still_needs_or_without_times_stays() -> None:
    plan = CleanupPlan()
    needed, unknown, newest = _digest("a"), _digest("b"), _digest("c")
    detail = _detail(
        ALPINE,
        _tag("3.19", needed, pushed=_days_ago(90)),
        _tag("3.18", unknown, pushed=None),
        _tag("3.20", newest, pushed=_days_ago(1)),
    )

    plan_copies(detail, RULES, NOW, {needed}, plan)

    assert plan.removals == []
    assert (plan.kept_for_runs, plan.kept_without_times) == (1, 1)


def test_zero_days_keeps_every_copy_and_zero_newest_keeps_none_regardless() -> None:
    detail = _detail(ALPINE, _tag("3.19", _digest("a"), pushed=_days_ago(400)))
    plan = CleanupPlan()
    plan_copies(detail, RetentionRules(0, 0, 30, 10), NOW, set(), plan)
    assert plan.removals == []

    plan = CleanupPlan()
    plan_copies(detail, RetentionRules(30, 0, 30, 10), NOW, set(), plan)
    assert [r.reference for r in plan.removals] == [_digest("a")]


def test_old_run_tags_go_with_their_image_unless_it_has_another_tag() -> None:
    plan = CleanupPlan()
    only_run, tagged, kept_1, kept_2, protected = (_digest(c) for c in "abcde")
    detail = _detail(
        TOOLS,
        # Old, only a run tag: the image goes.
        _tag("run-0000000a", only_run, pushed=_days_ago(50), size=7000),
        # Old, but also tagged latest by a person: only the run tag goes.
        _tag("run-0000000b", tagged, pushed=_days_ago(45), size=8000),
        _tag("latest", tagged, pushed=_days_ago(45), size=8000),
        # The two newest run tags stay, however old.
        _tag("run-0000000c", kept_1, pushed=_days_ago(40)),
        _tag("run-0000000d", kept_2, pushed=_days_ago(35)),
        # A run that has not finished names this one.
        _tag("run-0000000e", protected, pushed=_days_ago(60)),
        # Not a run tag at all: never touched.
        _tag("v1.0", _digest("f"), pushed=_days_ago(900)),
        _tag("run-latest", _digest("f"), pushed=_days_ago(900)),
    )

    plan_run_tags(detail, RULES, NOW, {protected}, plan)

    assert sorted((r.reference, r.tags, r.deletes_image, r.frees_bytes) for r in plan.removals) == [
        ("run-0000000b", ("run-0000000b",), False, 0),
        (only_run, ("run-0000000a",), True, 7000),
    ]
    assert plan.kept_for_runs == 1


def test_an_old_run_tag_pulled_in_the_last_day_is_kept() -> None:
    """A step that pulled it and is still running names the image only once it finishes."""
    detail = _detail(
        TOOLS,
        _tag("run-0000000a", _digest("a"), pushed=_days_ago(50), pulled=_days_ago(0.1)),
        _tag("run-0000000b", _digest("b"), pushed=_days_ago(50), pulled=_days_ago(2)),
    )
    plan = CleanupPlan()

    plan_run_tags(detail, RetentionRules(30, 1, 30, 0), NOW, set(), plan)

    assert [r.tags for r in plan.removals] == [("run-0000000b",)]
    assert plan.kept_recently_pulled == 1


def test_recent_run_tags_and_zero_days_are_kept() -> None:
    detail = _detail(
        TOOLS,
        *(_tag(f"run-0000000{i}", _digest(str(i)), pushed=_days_ago(i)) for i in range(1, 6)),
    )
    plan = CleanupPlan()
    plan_run_tags(detail, RULES, NOW, set(), plan)
    assert plan.removals == []

    old = _detail(TOOLS, _tag("run-0000000a", _digest("a"), pushed=_days_ago(400)))
    plan = CleanupPlan()
    plan_run_tags(old, RetentionRules(30, 1, 0, 0), NOW, set(), plan)
    assert plan.removals == []


# ---------------------------------------------------------------------------
# zot, faked
# ---------------------------------------------------------------------------


def _zot_time(moment: datetime | None) -> str:
    # zot 2.1 reports a time it never recorded as the Unix epoch.
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000000000Z") if moment else "1970-01-01T00:00:00Z"


class FakeZot:
    """Repositories with tags, push and pull times; deletes by digest or tag."""

    def __init__(self) -> None:
        self.repos: dict[str, dict[str, dict[str, Any]]] = {
            # A copy unused for 40 days next to a newer one.
            ALPINE: {
                "3.19": self._t(_digest("a"), pushed=_days_ago(100), pulled=_days_ago(40)),
                "sha256_" + "1" * 64: self._t(
                    _digest("a"), pushed=_days_ago(100), pulled=_days_ago(40)
                ),
                "3.20": self._t(_digest("b"), pushed=_days_ago(10)),
            },
            # Run tags: one old with its image alone, one old next to latest, two recent.
            TOOLS: {
                "run-0000000a": self._t(_digest("c"), pushed=_days_ago(50), size=7000),
                "run-0000000b": self._t(_digest("d"), pushed=_days_ago(45)),
                "latest": self._t(_digest("d"), pushed=_days_ago(45)),
                "run-0000000e": self._t(_digest("e"), pushed=_days_ago(5)),
                "run-0000000f": self._t(_digest("f"), pushed=_days_ago(4)),
            },
            # A global copy unused for a year; the platform's own global images stay.
            GLOBAL_COPY: {
                "1": self._t(_digest("g"), pushed=_days_ago(365)),
                "2": self._t(_digest("h"), pushed=_days_ago(2)),
            },
            GLOBAL_OWN: {"1": self._t(_digest("i"), pushed=_days_ago(900))},
        }
        self.deleted: list[tuple[str, str]] = []
        self.refuse: set[str] = set()
        self.unreachable = False

    @staticmethod
    def _t(
        digest: str, *, pushed: datetime | None, pulled: datetime | None = None, size: int = 1000
    ) -> dict[str, Any]:
        return {"digest": digest, "pushed": pushed, "pulled": pulled, "size": size}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        if request.url.path == "/v2/_catalog":
            return httpx.Response(200, json={"repositories": sorted(self.repos)})
        if request.url.path == "/v2/_zot/ext/search":
            body = json.loads(request.content)
            return self._graphql(body["query"], body.get("variables", {}))
        match = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", request.url.path)
        if match and request.method == "DELETE":
            return self._delete(match.group(1), match.group(2))
        return httpx.Response(404)

    def _graphql(self, query: str, variables: dict[str, Any]) -> httpx.Response:
        if "RepoListWithNewestImage" in query:
            names = sorted(self.repos)
            page_names = names[variables["offset"] : variables["offset"] + variables["limit"]]
            results = [
                {
                    "Name": name,
                    "Size": "0",
                    "LastUpdated": "2026-10-01T10:00:00Z",
                    "DownloadCount": 0,
                    "NewestImage": {"Tag": "x"} if self.repos[name] else None,
                }
                for name in page_names
            ]
            data = {"Page": {"TotalCount": len(names), "ItemCount": len(results)}}
            return httpx.Response(
                200, json={"data": {"RepoListWithNewestImage": {**data, "Results": results}}}
            )
        if "ExpandedRepoInfo" in query:
            name = variables["repo"]
            tags = self.repos.get(name) or {}
            images = [
                {
                    "Tag": tag,
                    "Digest": t["digest"],
                    "MediaType": "application/vnd.oci.image.manifest.v1+json",
                    "Size": str(t["size"]),
                    "DownloadCount": 0,
                    "PushTimestamp": _zot_time(t["pushed"]),
                    "LastPullTimestamp": _zot_time(t["pulled"]),
                    "Manifests": [],
                }
                for tag, t in tags.items()
            ]
            summary = {"Name": name, "Size": "0", "LastUpdated": None, "DownloadCount": 0}
            return httpx.Response(
                200,
                json={
                    "data": {
                        "ExpandedRepoInfo": {
                            "Summary": summary if tags else None,
                            "Images": images,
                        }
                    }
                },
            )
        return httpx.Response(200, json={"errors": [{"message": "unknown query"}]})

    def _delete(self, name: str, reference: str) -> httpx.Response:
        if reference in self.refuse:
            return httpx.Response(500, json={"errors": [{"code": "UNKNOWN", "message": "no"}]})
        tags = self.repos.get(name, {})
        if reference.startswith("sha256:"):
            matching = [tag for tag, t in tags.items() if t["digest"] == reference]
        else:
            matching = [reference] if reference in tags else []
        if not matching:
            return httpx.Response(404)
        for tag in matching:
            del tags[tag]
        self.deleted.append((name, reference))
        return httpx.Response(202)


def _client(fake: FakeZot) -> ZotClient:
    return ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(fake.handler))


@pytest_asyncio.fixture
async def zot(monkeypatch, db_session) -> FakeZot:
    fake = FakeZot()
    await enable_registry(db_session)
    set_registry_settings(monkeypatch, backend_url=BACKEND, token_key=TOKEN_KEY)
    monkeypatch.setattr(retention, "zot_client", lambda _settings: _client(fake))
    monkeypatch.setattr(retention_router, "zot_client", lambda _settings: _client(fake))
    return fake


async def _run_naming(db_session, default_org, digest: str, status: RunStatus) -> None:
    run_id = uuid4()
    db_session.add(
        Run(
            id=run_id,
            org_id=default_org.id,
            name="plan",
            flow_version=1,
            flow_name="Network",
            workflow_id=f"run-{run_id}",
            status=status,
        )
    )
    db_session.add(
        StepRun(
            id=uuid4(),
            run_id=run_id,
            step_id="plan",
            name="plan",
            handler="tf.plan",
            sequence=1,
            result_json={
                "output": {"image_digest": f"registry.hegemony.internal/{TOOLS}@{digest}"}
            },
        )
    )
    await db_session.commit()


def _body(rules: RetentionRules) -> dict[str, int]:
    return {name: getattr(rules, name) for name in RetentionRules.__dataclass_fields__}


async def _audit(db_session, resource_type: str) -> list[AuditLog]:
    rows = await db_session.execute(
        select(AuditLog).where(AuditLog.resource_type == resource_type).order_by(AuditLog.ts)
    )
    return list(rows.scalars())


# ---------------------------------------------------------------------------
# The cleanup against zot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_cleanup_deletes_what_the_rules_remove_and_records_it(
    db_session, zot, default_org
) -> None:
    outcome = await run_cleanup(db_session, _client(zot), RULES, NOW)

    # Tags only, never an image by its digest: an image left without tags is
    # zot's garbage collection's.
    assert sorted(zot.deleted) == sorted(
        [
            (ALPINE, "3.19"),
            (ALPINE, "sha256_" + "1" * 64),
            (TOOLS, "run-0000000a"),
            (TOOLS, "run-0000000b"),
            (GLOBAL_COPY, "1"),
        ]
    )
    # The image tagged latest stays; the platform's own global image is untouched.
    assert "latest" in zot.repos[TOOLS] and zot.repos[GLOBAL_OWN]
    notes = outcome.notes(RULES)
    assert {key: notes[key] for key in ("removed_images", "removed_tags", "failed")} == {
        "removed_images": 3,
        "removed_tags": 5,
        "failed": 0,
    }
    assert notes["freed_bytes_at_most"] == 1000 + 7000 + 1000

    entries = await _audit(db_session, CONTAINER_IMAGE)
    by_repository = {entry.resource_id: entry for entry in entries}
    assert set(by_repository) == {ALPINE, TOOLS, GLOBAL_COPY}
    tools = by_repository[TOOLS]
    assert tools.action == "delete" and tools.event_type == "entity.deleted"
    assert tools.org_id == default_org.id and by_repository[GLOBAL_COPY].org_id is None
    removed = tools.details_json["before"]["removed"]
    assert sorted((item["reference"], tuple(item["tags"]), item["rule"]) for item in removed) == [
        ("run-0000000b", ("run-0000000b",), "run_tags"),
        (_digest("c"), ("run-0000000a",), "run_tags"),
    ]
    assert tools.details_json["reason"] == "retention"


@pytest.mark.asyncio
async def test_an_image_a_run_still_needs_is_kept(db_session, zot, default_org) -> None:
    await _run_naming(db_session, default_org, _digest("c"), RunStatus.WAITING_APPROVAL)
    # A finished run protects nothing.
    await _run_naming(db_session, default_org, _digest("a"), RunStatus.SUCCESS)

    outcome = await run_cleanup(db_session, _client(zot), RULES, NOW)

    assert (TOOLS, "run-0000000a") not in zot.deleted
    assert (ALPINE, "3.19") in zot.deleted
    assert outcome.plan.kept_for_runs == 1


def _after_the_scan(monkeypatch, change) -> None:
    """Have ``change`` happen right after the cleanup planned, before it deletes."""
    plan = retention.plan_cleanup

    async def plan_then_change(*args: Any, **kwargs: Any) -> CleanupPlan:
        planned = await plan(*args, **kwargs)
        await change()
        return planned

    monkeypatch.setattr(retention, "plan_cleanup", plan_then_change)


@pytest.mark.asyncio
async def test_a_tag_added_after_the_scan_stays_with_its_image(
    db_session, zot, monkeypatch
) -> None:
    async def tag_release() -> None:
        zot.repos[TOOLS]["release"] = zot._t(_digest("c"), pushed=_days_ago(50), size=7000)

    _after_the_scan(monkeypatch, tag_release)

    outcome = await run_cleanup(db_session, _client(zot), RULES, NOW)

    # The run tag goes; the image stays under the tag added since.
    assert (TOOLS, "run-0000000a") in zot.deleted
    assert zot.repos[TOOLS]["release"]["digest"] == _digest("c")
    assert all(not reference.startswith("sha256:") for _name, reference in zot.deleted)
    [gone] = [removal for removal in outcome.done if removal.digest == _digest("c")]
    assert (gone.tags, gone.deletes_image, gone.frees_bytes) == (("run-0000000a",), False, 0)


@pytest.mark.asyncio
async def test_a_run_that_names_an_image_after_the_scan_keeps_it(
    db_session, zot, default_org, monkeypatch
) -> None:
    async def plan_finishes() -> None:
        # A tf.plan finishes meanwhile and waits for approval: its apply needs the image.
        await _run_naming(db_session, default_org, _digest("c"), RunStatus.WAITING_APPROVAL)

    _after_the_scan(monkeypatch, plan_finishes)

    outcome = await run_cleanup(db_session, _client(zot), RULES, NOW)

    assert (TOOLS, "run-0000000a") not in zot.deleted
    assert "run-0000000a" in zot.repos[TOOLS]
    assert outcome.kept_since_scan == 1
    # The rest of the plan still went.
    assert (TOOLS, "run-0000000b") in zot.deleted and (ALPINE, "3.19") in zot.deleted


@pytest.mark.asyncio
async def test_an_image_pulled_after_the_scan_is_kept(db_session, zot, monkeypatch) -> None:
    async def pulled() -> None:
        zot.repos[ALPINE]["3.19"]["pulled"] = NOW - timedelta(minutes=1)
        zot.repos[ALPINE]["sha256_" + "1" * 64]["pulled"] = NOW - timedelta(minutes=1)

    _after_the_scan(monkeypatch, pulled)

    outcome = await run_cleanup(db_session, _client(zot), RULES, NOW)

    assert not any(name == ALPINE for name, _reference in zot.deleted)
    assert outcome.kept_since_scan == 2


@pytest.mark.asyncio
async def test_a_refused_delete_is_noted_and_the_rest_goes_on(db_session, zot) -> None:
    zot.refuse.add("3.19")

    outcome = await run_cleanup(db_session, _client(zot), RULES, NOW)

    assert (ALPINE, "3.19") not in zot.deleted
    assert (ALPINE, "sha256_" + "1" * 64) in zot.deleted and (GLOBAL_COPY, "1") in zot.deleted
    notes = outcome.notes(RULES)
    assert notes["failed"] == 1
    assert notes["failures"][0]["repository"] == ALPINE
    assert notes["failures"][0]["reference"] == "3.19"
    assert "HTTP 500" in notes["failures"][0]["error"]
    # One of the copy's two tags went: the copy itself stays, under 3.19.
    assert notes["removed_images"] == 2


@pytest.mark.asyncio
async def test_the_daily_job_runs_from_the_maintenance_tick(db_session, zot) -> None:
    specs = await extension_job_specs(db_session)
    assert specs[IMAGE_RETENTION_JOB_NAME].interval_seconds == 86400

    tick = await run_due_jobs(db_session, now=NOW, registry=specs)

    [ran] = tick.ran
    assert (ran.name, ran.status) == (IMAGE_RETENTION_JOB_NAME, MaintenanceJobStatus.SUCCESS)
    # The defaults keep the newest 10 run tags, so only the two old copies go.
    assert ran.affected == 2 and ran.notes["removed_images"] == 2
    assert (ALPINE, "3.19") in zot.deleted and (GLOBAL_COPY, "1") in zot.deleted
    assert ran.notes["rules"] == {
        "cache_unused_days": 30,
        "cache_keep_newest": 1,
        "run_tags_max_age_days": 30,
        "run_tags_keep_newest": 10,
    }


@pytest.mark.asyncio
async def test_the_job_fails_when_zot_cannot_be_reached(db_session, zot) -> None:
    zot.unreachable = True
    tick = await run_due_jobs(db_session, now=NOW, registry=await extension_job_specs(db_session))
    [ran] = tick.ran
    assert ran.status == MaintenanceJobStatus.FAILED
    assert "zot.test" in (ran.error or "")


# ---------------------------------------------------------------------------
# The Retention page's routes (auth disabled: the dev principal is a platform admin)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_page_shows_the_defaults_until_rules_are_saved(api_client, zot) -> None:
    answer = await api_client.get("/images/retention")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert {key: body[key] for key in RetentionRules.__dataclass_fields__} == {
        "cache_unused_days": 30,
        "cache_keep_newest": 1,
        "run_tags_max_age_days": 30,
        "run_tags_keep_newest": 10,
    }
    assert body["saved"] is False and body["can_manage"] is True
    assert body["rules_source"].startswith("Defaults")
    assert body["cached_copies"] == (
        "A copy nobody pulled or pushed for 30 days is deleted. Each image's newest copy "
        "always stays."
    )
    assert "Run tags (run-…) pushed more than 30 days ago are deleted" in body["build_tags"]
    assert body["last_cleanup"] == "Not run yet"
    assert body["schedule"].startswith("Daily")
    # Never run: due at the next tick.
    assert body["next_cleanup_at"] is not None
    detail = page("retention")
    missing = {column.key for column in detail.columns} - set(body)
    assert not missing
    for link in detail.links:
        assert set(link.params.values()) <= set(body)


@pytest.mark.parametrize(
    ("keep", "cached", "built"),
    [
        (1, "Each image's newest copy always stays.", "Each image's newest run tag always stays."),
        (
            3,
            "Each image's newest 3 copies always stay.",
            "Each image's newest 3 run tags always stay.",
        ),
        (0, "No copy is kept regardless.", "No run tag is kept regardless."),
    ],
)
def test_rules_in_words_count_what_stays(keep: int, cached: str, built: str) -> None:
    rules = RetentionRules(
        cache_unused_days=1,
        cache_keep_newest=keep,
        run_tags_max_age_days=1,
        run_tags_keep_newest=keep,
    )
    assert retention_router.describe_cached_copies(rules) == (
        f"A copy nobody pulled or pushed for 1 day is deleted. {cached}"
    )
    assert "pushed more than 1 day ago are deleted" in retention_router.describe_build_tags(rules)
    assert built in retention_router.describe_build_tags(rules)


@pytest.mark.asyncio
async def test_saving_rules_records_before_and_after(api_client, zot, db_session) -> None:
    rules = {
        "cache_unused_days": 0,
        "cache_keep_newest": 2,
        "run_tags_max_age_days": 7,
        "run_tags_keep_newest": 0,
    }
    saved = await api_client.put("/platform/images/retention", json=rules)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["saved"] is True and body["cache_unused_days"] == 0
    assert body["cached_copies"] == "Never deleted automatically."
    assert "No run tag is kept regardless." in body["build_tags"]

    again = await api_client.put(
        "/platform/images/retention", json={**rules, "cache_unused_days": 9}
    )
    assert again.status_code == 200 and again.json()["cache_unused_days"] == 9

    entries = await _audit(db_session, CONTAINER_IMAGE_RETENTION)
    assert [entry.action for entry in entries] == ["update", "update"]
    first, second = entries
    assert first.details_json["before"]["saved"] is False
    assert first.details_json["before"]["cache_unused_days"] == 30
    assert first.details_json["after"] == {**rules, "saved": True}
    assert second.details_json["before"]["cache_unused_days"] == 0


@pytest.mark.parametrize(
    "body",
    [
        {
            "cache_unused_days": -1,
            "cache_keep_newest": 1,
            "run_tags_max_age_days": 1,
            "run_tags_keep_newest": 1,
        },
        {
            "cache_unused_days": 1,
            "cache_keep_newest": 1001,
            "run_tags_max_age_days": 1,
            "run_tags_keep_newest": 1,
        },
        {
            "cache_unused_days": 1.5,
            "cache_keep_newest": 1,
            "run_tags_max_age_days": 1,
            "run_tags_keep_newest": 1,
        },
        {"cache_unused_days": 1, "cache_keep_newest": 1, "run_tags_max_age_days": 1},
        {
            "cache_unused_days": 1,
            "cache_keep_newest": 1,
            "run_tags_max_age_days": 1,
            "run_tags_keep_newest": 1,
            "extra": 1,
        },
    ],
)
@pytest.mark.asyncio
async def test_rules_out_of_bounds_are_a_422(api_client, zot, body) -> None:
    answer = await api_client.put("/platform/images/retention", json=body)
    assert answer.status_code == 422, answer.text


@pytest.mark.asyncio
async def test_the_preview_lists_what_the_cleanup_would_delete(api_client, zot) -> None:
    saved = await api_client.put("/platform/images/retention", json=_body(RULES))
    assert saved.status_code == 200, saved.text
    answer = await api_client.get("/platform/images/retention/preview")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert (body["images"], body["tags"], body["truncated"]) == (3, 5, False)
    assert [(item["repository"], item["deletes"], item["rule"]) for item in body["items"]] == [
        (GLOBAL_COPY, "image", "cached copy"),
        (ALPINE, "image", "cached copy"),
        (TOOLS, "tag", "run tag"),
        (TOOLS, "image", "run tag"),
    ]
    assert body["items"][1]["tags"] == "3.19, sha256_" + "1" * 64
    # Nothing was deleted.
    assert zot.deleted == []
    assert_page_reads_the_answer("retention-preview", body, {})


@pytest.mark.asyncio
async def test_a_copy_zot_has_no_times_for_is_kept(api_client, zot) -> None:
    zot.repos[ALPINE]["3.17"] = zot._t(_digest("j"), pushed=None)

    body = (await api_client.get("/platform/images/retention/preview")).json()

    assert _digest("j") not in {item["digest"] for item in body["items"]}
    assert body["kept_without_times"] == 1


@pytest.mark.asyncio
async def test_the_preview_says_when_zot_cannot_be_reached(api_client, zot) -> None:
    zot.unreachable = True
    answer = await api_client.get("/platform/images/retention/preview")
    assert answer.status_code == 503, answer.text


@pytest.mark.asyncio
async def test_run_now_asks_the_next_tick_and_is_recorded(api_client, zot, db_session) -> None:
    answer = await api_client.post("/platform/images/retention/run")
    assert answer.status_code == 200, answer.text
    assert answer.json()["run_requested_at"] is not None

    row = await db_session.get(MaintenanceJob, IMAGE_RETENTION_JOB_NAME)
    assert row is not None and row.run_requested_at is not None
    [entry] = await _audit(db_session, CONTAINER_IMAGE_RETENTION)
    assert (entry.event_type, entry.action) == ("registry.cleanup_requested", "trigger")


@pytest.mark.asyncio
async def test_run_now_is_refused_while_maintenance_is_off(api_client, zot, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "maintenance_enabled", False)
    answer = await api_client.post("/platform/images/retention/run")
    assert answer.status_code == 409, answer.text
    assert "Maintenance is turned off" in answer.json()["detail"]
    page_body = (await api_client.get("/images/retention")).json()
    assert page_body["schedule"].startswith("Never: maintenance is turned off")
    assert page_body["next_cleanup_at"] is None


@pytest.mark.asyncio
async def test_the_page_shows_the_last_cleanup(api_client, zot, db_session) -> None:
    saved = await api_client.put("/platform/images/retention", json=_body(RULES))
    assert saved.status_code == 200, saved.text
    await run_due_jobs(db_session, now=NOW, registry=await extension_job_specs(db_session))

    body = (await api_client.get("/images/retention")).json()

    assert body["last_cleanup"] == "Succeeded"
    assert (body["last_removed_images"], body["last_removed_tags"]) == (3, 5)
    assert body["last_failed_deletes"] == 0
    assert body["next_cleanup_at"] is not None


@pytest.mark.asyncio
async def test_the_routes_do_not_exist_while_the_extension_is_off(api_client) -> None:
    for call in (
        api_client.get("/images/retention"),
        api_client.get("/platform/images/retention/preview"),
        api_client.post("/platform/images/retention/run"),
    ):
        answer = await call
        assert answer.status_code == 404, answer.text


# ---------------------------------------------------------------------------
# Roles, with authentication on
# ---------------------------------------------------------------------------


async def _pat(db_session, *, scopes: list[str], org_id) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username="bot",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
    )
    await db_session.commit()
    return plaintext


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Org-Id": "default"}


@pytest.mark.asyncio
async def test_everyone_reads_the_rules_and_only_platform_admins_change_them(
    api_client, zot, db_session, default_org, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    org_admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    platform_admin = await _pat(db_session, scopes=["admin"], org_id=None)

    for token in (viewer, org_admin):
        seen = await api_client.get("/images/retention", headers=_as(token))
        assert seen.status_code == 200, seen.text
        assert seen.json()["can_manage"] is False
        for call in (
            api_client.put("/platform/images/retention", json=_body(RULES), headers=_as(token)),
            api_client.get("/platform/images/retention/preview", headers=_as(token)),
            api_client.post("/platform/images/retention/run", headers=_as(token)),
        ):
            refused = await call
            assert refused.status_code == 403, refused.text

    seen = await api_client.get("/images/retention", headers=_as(platform_admin))
    assert seen.json()["can_manage"] is True
    saved = await api_client.put(
        "/platform/images/retention", json=_body(RULES), headers=_as(platform_admin)
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["rules_source"] == "Saved by bot"
    preview = await api_client.get(
        "/platform/images/retention/preview", headers=_as(platform_admin)
    )
    assert preview.status_code == 200, preview.text
