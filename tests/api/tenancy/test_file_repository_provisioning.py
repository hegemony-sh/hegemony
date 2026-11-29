# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Per-org file-repository provisioning.

The S3 backend is shared infrastructure; every org gets its own
``FileRepository`` row pointing at it, isolated by an org-scoped key prefix.
These tests pin that behaviour so a freshly created tenant can use object
storage without manual setup (and without seeing another org's files).
"""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps.api.models import FileRepository, Organization, StoredFile
from apps.api.routers.repositories import (
    DEFAULT_FILE_REPOSITORY_NAME,
    delete_empty_internal_file_repository,
    ensure_org_file_repositories,
    provision_org_file_repository,
)
from packages.core import get_settings

# The endpoint of the object store this deployment used to point at. Its only
# requirement is that it differ from the current ``settings.s3_endpoint_url``:
# the reconcile tests below assert that a stale row is re-pointed at the
# default, and a fixture already sitting on the default would satisfy that
# without any re-pointing having happened.
LEGACY_ENDPOINT_URL = "http://minio:9000"


async def _resolved(value):
    return value


async def _repo_count(db, org_id) -> int:
    return await db.scalar(
        select(func.count()).select_from(FileRepository).where(FileRepository.org_id == org_id)
    )


class TestProvisionOrgFileRepository:
    @pytest.mark.asyncio
    async def test_new_org_gets_repository_with_isolated_prefix(self, db_session, second_org):
        repo, created = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()

        settings = get_settings()
        assert created is True
        assert repo.org_id == second_org.id
        assert repo.name == DEFAULT_FILE_REPOSITORY_NAME
        assert repo.is_default is True
        assert repo.managed is True
        # Non-default orgs get a slug-scoped namespace within the shared bucket.
        assert repo.prefix == f"{settings.s3_prefix}/orgs/{second_org.slug}"
        assert repo.bucket == settings.s3_bucket
        assert repo.endpoint_url == settings.s3_endpoint_url

    @pytest.mark.asyncio
    async def test_default_org_keeps_bare_prefix(self, db_session, default_org):
        repo, created = await provision_org_file_repository(
            db_session, default_org.id, default_org.slug
        )
        await db_session.commit()

        # The default org keeps the legacy layout so objects it already stored
        # stay addressable — no /orgs/<slug> segment.
        assert created is True
        assert repo.prefix == get_settings().s3_prefix

    @pytest.mark.asyncio
    async def test_is_idempotent(self, db_session, second_org):
        first, created_first = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()
        second, created_second = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()

        assert created_first is True
        assert created_second is False
        assert first.id == second.id
        assert await _repo_count(db_session, second_org.id) == 1

    @pytest.mark.asyncio
    async def test_prefixes_do_not_collide_across_orgs(self, db_session, default_org, second_org):
        default_repo, _ = await provision_org_file_repository(
            db_session, default_org.id, default_org.slug
        )
        other_repo, _ = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()

        assert default_repo.prefix != other_repo.prefix
        assert other_repo.prefix.startswith(default_repo.prefix)

    @pytest.mark.asyncio
    async def test_lost_insert_race_adopts_winner_row(self, db_session, second_org, monkeypatch):
        """A concurrent provisioner that wins the insert must not abort the loser.

        Simulated by inserting the winning row after the loser's existence
        check: the loser's flush hits the per-org name uniqueness, rolls back
        to its savepoint, and returns the winner's row.
        """
        from datetime import UTC, datetime

        from apps.api.routers import repositories as repos_mod

        winner_id = uuid4()
        real_query = repos_mod._internal_file_repository_query
        calls = {"n": 0}

        def _query_with_race(org_id):
            calls["n"] += 1
            if calls["n"] == 1:
                # First existence check runs before the winner commits: return
                # a query that finds nothing, then materialize the winner.
                settings = get_settings()
                db_session.add(
                    FileRepository(
                        id=winner_id,
                        org_id=org_id,
                        name=DEFAULT_FILE_REPOSITORY_NAME,
                        kind="s3",
                        endpoint_url=settings.s3_endpoint_url,
                        bucket=settings.s3_bucket,
                        prefix="race-winner",
                        is_default=True,
                        managed=True,
                        created_at=datetime.now(UTC),
                    )
                )
                return select(FileRepository).where(FileRepository.id == uuid4())
            return real_query(org_id)

        monkeypatch.setattr(repos_mod, "_internal_file_repository_query", _query_with_race)

        repo, created = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()

        assert created is False
        assert repo.id == winner_id
        assert await _repo_count(db_session, second_org.id) == 1

    @pytest.mark.asyncio
    async def test_user_repo_reusing_the_name_is_not_treated_as_internal(
        self, db_session, second_org
    ):
        """A user repo that merely reuses the display name is left alone."""
        from datetime import UTC, datetime

        lookalike = FileRepository(
            id=uuid4(),
            org_id=second_org.id,
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="https://user-managed.example.com",
            bucket="user-bucket",
            prefix="theirs",
            is_default=True,
            created_at=datetime.now(UTC),
        )
        db_session.add(lookalike)
        await db_session.commit()

        # The lookalike is not recognized as the internal row… and because it
        # occupies the per-org unique name, provisioning adopts nothing and
        # must not delete or overwrite the user's repository.
        removed = await delete_empty_internal_file_repository(db_session, second_org.id)
        await db_session.commit()
        assert removed is False
        assert await _repo_count(db_session, second_org.id) == 1

    @pytest.mark.asyncio
    async def test_user_repo_holding_the_default_name_yields_a_fallback_named_managed_row(
        self, db_session, second_org, caplog
    ):
        """Provisioning beside a user repo that took the default name neither adopts nor aborts."""
        import logging
        from datetime import UTC, datetime

        from apps.api.routers.repositories import MANAGED_FILE_REPOSITORY_FALLBACK_NAME

        lookalike = FileRepository(
            id=uuid4(),
            org_id=second_org.id,
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="https://user-managed.example.com",
            bucket="user-bucket",
            prefix="theirs",
            is_default=True,
            created_at=datetime.now(UTC),
        )
        db_session.add(lookalike)
        await db_session.commit()
        caplog.set_level(logging.WARNING, logger="apps.api.routers.repositories")

        repo, created = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()

        assert created is True
        assert repo.id != lookalike.id
        assert repo.name == MANAGED_FILE_REPOSITORY_FALLBACK_NAME
        assert repo.managed is True
        assert repo.is_default is False
        assert any("under a fallback name" in r.message for r in caplog.records)

        await db_session.refresh(lookalike)
        assert lookalike.name == DEFAULT_FILE_REPOSITORY_NAME
        assert lookalike.endpoint_url == "https://user-managed.example.com"
        assert lookalike.bucket == "user-bucket"
        assert lookalike.managed is False
        assert lookalike.is_default is True
        assert await _repo_count(db_session, second_org.id) == 2

        # The managed row is found by its flag afterwards; nothing is re-created.
        again, created_again = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        assert created_again is False
        assert again.id == repo.id

    @pytest.mark.asyncio
    async def test_user_repos_holding_both_reserved_names_yield_a_numbered_fallback(
        self, db_session, second_org
    ):
        """Both reserved names user-owned: provisioning picks a free numbered name."""
        from datetime import UTC, datetime

        from apps.api.routers.repositories import MANAGED_FILE_REPOSITORY_FALLBACK_NAME

        for name, endpoint in (
            (DEFAULT_FILE_REPOSITORY_NAME, "https://user-managed.example.com"),
            (MANAGED_FILE_REPOSITORY_FALLBACK_NAME, "https://other.example.com"),
        ):
            db_session.add(
                FileRepository(
                    id=uuid4(),
                    org_id=second_org.id,
                    name=name,
                    kind="s3",
                    endpoint_url=endpoint,
                    bucket="user-bucket",
                    prefix="theirs",
                    is_default=name == DEFAULT_FILE_REPOSITORY_NAME,
                    created_at=datetime.now(UTC),
                )
            )
        await db_session.commit()

        repo, created = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()

        assert created is True
        assert repo.name == f"{DEFAULT_FILE_REPOSITORY_NAME} (platform 2)"
        assert repo.managed is True
        assert repo.is_default is False
        assert await _repo_count(db_session, second_org.id) == 3

    @pytest.mark.asyncio
    async def test_existing_managed_row_is_reconciled_from_the_environment(
        self, db_session, second_org
    ):
        """A store swap or rename must reach every org's managed row, not only the default org's."""
        from datetime import UTC, datetime

        settings = get_settings()
        org_prefix = f"{settings.s3_prefix}/orgs/{second_org.slug}"
        stale = FileRepository(
            id=uuid4(),
            org_id=second_org.id,
            name="Internal MinIO",
            kind="s3",
            endpoint_url=LEGACY_ENDPOINT_URL,
            bucket="old-bucket",
            prefix=org_prefix,
            config={"access_key_id_ref": "{{ env('INJECTED') }}"},
            is_default=True,
            managed=True,
            created_at=datetime.now(UTC),
        )
        assert stale.endpoint_url != settings.s3_endpoint_url
        db_session.add(stale)
        await db_session.commit()

        repo, created = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()
        await db_session.refresh(stale)

        assert created is False
        assert repo.id == stale.id
        assert stale.name == DEFAULT_FILE_REPOSITORY_NAME
        assert stale.endpoint_url == settings.s3_endpoint_url
        assert stale.bucket == settings.s3_bucket
        assert stale.prefix == org_prefix  # the org-scoped prefix is kept
        assert stale.config == {}
        assert stale.managed is True
        assert await _repo_count(db_session, second_org.id) == 1

    @pytest.mark.asyncio
    async def test_reconcile_keeps_the_fallback_name_while_a_user_repo_holds_the_default(
        self, db_session, second_org
    ):
        """Re-pointing the connection never trips the per-org name uniqueness."""
        from datetime import UTC, datetime

        from apps.api.routers.repositories import MANAGED_FILE_REPOSITORY_FALLBACK_NAME

        settings = get_settings()
        db_session.add(
            FileRepository(
                id=uuid4(),
                org_id=second_org.id,
                name=DEFAULT_FILE_REPOSITORY_NAME,
                kind="s3",
                endpoint_url="https://user-managed.example.com",
                bucket="user-bucket",
                prefix="theirs",
                is_default=True,
                created_at=datetime.now(UTC),
            )
        )
        managed = FileRepository(
            id=uuid4(),
            org_id=second_org.id,
            name=MANAGED_FILE_REPOSITORY_FALLBACK_NAME,
            kind="s3",
            endpoint_url=LEGACY_ENDPOINT_URL,
            bucket=settings.s3_bucket,
            prefix=f"{settings.s3_prefix}/orgs/{second_org.slug}",
            is_default=False,
            managed=True,
            created_at=datetime.now(UTC),
        )
        assert managed.endpoint_url != settings.s3_endpoint_url
        db_session.add(managed)
        await db_session.commit()

        repo, created = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()
        await db_session.refresh(managed)

        assert created is False
        assert repo.id == managed.id
        assert managed.name == MANAGED_FILE_REPOSITORY_FALLBACK_NAME
        assert managed.endpoint_url == settings.s3_endpoint_url
        assert await _repo_count(db_session, second_org.id) == 2

    @pytest.mark.asyncio
    async def test_reconcile_is_a_no_op_for_a_current_row(self, db_session, second_org):
        repo, _ = await provision_org_file_repository(db_session, second_org.id, second_org.slug)
        await db_session.commit()
        before = (repo.name, repo.endpoint_url, repo.bucket, repo.prefix, dict(repo.config or {}))

        again, created = await provision_org_file_repository(
            db_session, second_org.id, second_org.slug
        )
        await db_session.commit()

        assert created is False
        assert (
            again.name,
            again.endpoint_url,
            again.bucket,
            again.prefix,
            dict(again.config or {}),
        ) == before


class TestEnsureOrgFileRepositories:
    @pytest.mark.asyncio
    async def test_reconcile_of_one_org_survives_a_later_org_failing(
        self, db_session, default_org, second_org, monkeypatch
    ):
        """A reconcile-only pass is committed per org, so a later failure cannot roll it back."""
        from datetime import UTC, datetime

        from apps.api.routers import repositories as repos_mod

        settings = get_settings()
        stale = FileRepository(
            id=uuid4(),
            org_id=second_org.id,
            name="Internal MinIO",
            kind="s3",
            endpoint_url=LEGACY_ENDPOINT_URL,
            bucket=settings.s3_bucket,
            prefix=f"{settings.s3_prefix}/orgs/{second_org.slug}",
            is_default=True,
            managed=True,
            created_at=datetime.now(UTC),
        )
        assert stale.endpoint_url != settings.s3_endpoint_url
        db_session.add(stale)
        await db_session.commit()
        stale_id = stale.id

        real = repos_mod.provision_org_file_repository
        # Captured up front: the sweep's rollback expires the fixture instance,
        # and touching it afterwards would lazy-load outside the async context.
        failing_org_id = default_org.id

        async def _fail_default_org(db, org_id, org_slug):
            if org_id == failing_org_id:
                raise RuntimeError("storage down")
            return await real(db, org_id, org_slug)

        monkeypatch.setattr(repos_mod, "provision_org_file_repository", _fail_default_org)

        ensured, failed = await ensure_org_file_repositories(db_session)
        assert (ensured, failed) == (1, 1)

        db_session.expire_all()
        row = await db_session.get(FileRepository, stale_id)
        assert row.name == DEFAULT_FILE_REPOSITORY_NAME
        assert row.endpoint_url == settings.s3_endpoint_url

    @pytest.mark.asyncio
    async def test_backfills_every_active_org_and_skips_inactive(
        self, db_session, default_org, second_org
    ):
        inactive = Organization(id=uuid4(), slug="dormant", name="Dormant", is_active=False)
        db_session.add(inactive)
        await db_session.commit()

        await ensure_org_file_repositories(db_session)

        assert await _repo_count(db_session, default_org.id) == 1
        assert await _repo_count(db_session, second_org.id) == 1
        # Deactivated orgs are not provisioned.
        assert await _repo_count(db_session, inactive.id) == 0

    @pytest.mark.asyncio
    async def test_backfill_is_idempotent(self, db_session, second_org):
        await ensure_org_file_repositories(db_session)
        await ensure_org_file_repositories(db_session)

        assert await _repo_count(db_session, second_org.id) == 1


class TestDeleteEmptyInternalFileRepository:
    """Org deletion requires a resource-free org; the auto-provisioned repo
    must not make an empty org permanently undeletable."""

    @pytest.mark.asyncio
    async def test_removes_empty_repository(self, db_session, second_org):
        await provision_org_file_repository(db_session, second_org.id, second_org.slug)
        await db_session.commit()

        removed = await delete_empty_internal_file_repository(db_session, second_org.id)
        await db_session.commit()

        assert removed is True
        assert await _repo_count(db_session, second_org.id) == 0

    @pytest.mark.asyncio
    async def test_keeps_repository_holding_files(self, db_session, second_org):
        repo, _ = await provision_org_file_repository(db_session, second_org.id, second_org.slug)
        db_session.add(
            StoredFile(
                id=uuid4(),
                org_id=second_org.id,
                file_repository_id=repo.id,
                filename="report.pdf",
                size_bytes=10,
                sha256="deadbeef",
                object_key=f"{repo.prefix}/file/de/deadbeef/report.pdf",
            )
        )
        await db_session.commit()

        removed = await delete_empty_internal_file_repository(db_session, second_org.id)
        await db_session.commit()

        # Real data present — the repo stays so org deletion keeps 409-ing.
        assert removed is False
        assert await _repo_count(db_session, second_org.id) == 1

    @pytest.mark.asyncio
    async def test_noop_when_no_repository(self, db_session, second_org):
        removed = await delete_empty_internal_file_repository(db_session, second_org.id)
        assert removed is False


class TestBackfillMaintenanceJob:
    @pytest.mark.asyncio
    async def test_returns_ensured_and_failed_counts(self, db_session, default_org, second_org):
        ensured, failed = await ensure_org_file_repositories(db_session)
        assert (ensured, failed) == (2, 0)
        # Second pass: everything already provisioned, still counted as ensured.
        ensured, failed = await ensure_org_file_repositories(db_session)
        assert (ensured, failed) == (2, 0)

    @pytest.mark.asyncio
    async def test_job_fails_when_any_org_fails(
        self, db_session, default_org, second_org, monkeypatch
    ):
        from datetime import UTC, datetime

        from apps.api.routers import repositories as repos_mod
        from apps.api.services.maintenance.jobs import file_repository_backfill as job_mod

        real = repos_mod.provision_org_file_repository

        async def _flaky(db, org_id, org_slug):
            if org_id == second_org.id:
                raise RuntimeError("storage down")
            return await real(db, org_id, org_slug)

        monkeypatch.setattr(repos_mod, "provision_org_file_repository", _flaky)

        with pytest.raises(RuntimeError, match="1 of 2 active organization"):
            await job_mod.run(db_session, datetime.now(UTC))

        # The healthy org's provisioning persisted despite the failed run.
        assert await _repo_count(db_session, default_org.id) == 1
        assert await _repo_count(db_session, second_org.id) == 0

    @pytest.mark.asyncio
    async def test_job_notes_carry_the_full_bootstrap_outcome(
        self, db_session, default_org, monkeypatch
    ):
        """Refused buckets and failed seed objects must be visible in the job run."""
        from datetime import UTC, datetime

        from apps.api.services.maintenance.jobs import file_repository_backfill as job_mod
        from apps.api.services.storage.bootstrap import BucketBootstrapResult

        outcome = BucketBootstrapResult(
            reachable=True,
            buckets_present=("hegemony",),
            buckets_refused=("golden",),
            objects_seeded=3,
            objects_skipped=1,
            objects_failed=2,
        )
        monkeypatch.setattr(job_mod.asyncio, "to_thread", lambda fn, **kw: _resolved(outcome))

        result = await job_mod.run(db_session, datetime.now(UTC))

        assert result.notes["object_store"] == {
            "reachable": True,
            "buckets_created": [],
            "buckets_present": ["hegemony"],
            "buckets_refused": ["golden"],
            "objects_seeded": 3,
            "objects_skipped": 1,
            "objects_failed": 2,
        }

    @pytest.mark.asyncio
    async def test_job_noops_when_internal_store_disabled(self, db_session, monkeypatch):
        from datetime import UTC, datetime

        from apps.api.services.maintenance.jobs import file_repository_backfill as job_mod

        monkeypatch.setattr(get_settings(), "s3_internal_enabled", False)
        result = await job_mod.run(db_session, datetime.now(UTC))
        assert result.notes == {"skipped": "s3_internal_disabled"}
        assert result.affected == 0

    @pytest.mark.asyncio
    async def test_job_is_registered(self):
        from apps.api.services.maintenance import build_default_registry

        registry = build_default_registry()
        assert "file_repository_backfill" in registry
