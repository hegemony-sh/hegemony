# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run tokens: the platform's short-lived credential for one run step.

The tokens do not care what their scope names: managed state
(``tf_state:<name>``) and the platform registry (``registry:step:<slug>``)
use the same ones, so these tests use scopes of both kinds and import the
code of neither.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from apps.api.models import Run, RunAccessToken
from apps.api.services import run_tokens
from apps.api.services.api_tokens import hash_token
from packages.core import get_settings
from packages.core.enums import RunStatus
from packages.core.settings import Settings

STATE_SCOPE = "tf_state:core"
REGISTRY_SCOPE = "registry:step:acme"
GRACE = 600
GRACE_ENV = "HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS"


async def _run(
    db, org_id: UUID, status: RunStatus = RunStatus.RUNNING, finished_at: datetime | None = None
) -> Run:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="nightly",
        flow_version=1,
        flow_name="IaC",
        workflow_id=f"run-{run_id}",
        status=status,
        finished_at=finished_at,
    )
    db.add(run)
    await db.flush()
    return run


async def _mint(
    db,
    run: Run,
    *,
    scope: str = STATE_SCOPE,
    step_id: str = "apply",
    ttl_seconds: int = 900,
    hold: bool = False,
) -> tuple[str, RunAccessToken]:
    return await run_tokens.mint_run_token(
        db, run, step_id=step_id, scope=scope, ttl_seconds=ttl_seconds, hold_until_apply=hold
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# --- minting -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_token_is_stored_as_a_digest_and_shown_once(db_session, default_org):
    run = await _run(db_session, default_org.id)
    plaintext, row = await _mint(db_session, run)

    assert plaintext.startswith(run_tokens.RUN_TOKEN_PREFIX)
    assert run_tokens.RUN_TOKEN_PREFIX == "hgm_run_"
    assert row.token_hash == hash_token(plaintext)
    assert row.display_prefix == plaintext[:12]
    assert (row.run_id, row.step_id, row.scope) == (run.id, "apply", STATE_SCOPE)
    assert row.revoked_at is None and row.hold_until_apply is False


@pytest.mark.parametrize(("asked", "granted"), [(1, 60), (900, 900), (10**6, 24 * 3600)])
@pytest.mark.asyncio
async def test_a_tokens_life_is_one_minute_to_one_day(db_session, default_org, asked, granted):
    # tf.plan and tf.apply mirror the one-day maximum (MAX_STATE_ACCESS_SECONDS).
    assert (run_tokens.MIN_TTL_SECONDS, run_tokens.MAX_TTL_SECONDS) == (60, 24 * 3600)
    run = await _run(db_session, default_org.id)
    _, row = await _mint(db_session, run, ttl_seconds=asked)

    assert row.expires_at - row.created_at == timedelta(seconds=granted)


@pytest.mark.asyncio
async def test_minting_deletes_tokens_dead_for_over_a_day(db_session, default_org):
    run = await _run(db_session, default_org.id)
    _, long_dead = await _mint(db_session, run, step_id="old")
    _, just_dead = await _mint(db_session, run, step_id="recent")
    long_dead.expires_at = datetime.now(UTC) - timedelta(days=2)
    just_dead.expires_at = datetime.now(UTC) - timedelta(hours=1)
    long_dead_id, just_dead_id = long_dead.id, just_dead.id
    await db_session.commit()

    _, fresh = await _mint(db_session, run, step_id="new")
    await db_session.commit()

    ids = set((await db_session.execute(select(RunAccessToken.id))).scalars())
    assert ids == {just_dead_id, fresh.id}
    assert long_dead_id not in ids


# --- validating ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_live_token_validates_to_its_principal(db_session, default_org):
    run = await _run(db_session, default_org.id)
    plaintext, row = await _mint(db_session, run, step_id="plan", hold=True)
    await db_session.commit()

    principal = await run_tokens.validate_run_token(
        db_session, plaintext, run_end_grace_seconds=GRACE
    )

    assert principal == run_tokens.RunTokenPrincipal(
        token_id=row.id,
        run_id=run.id,
        step_id="plan",
        org_id=default_org.id,
        scope=STATE_SCOPE,
        hold_until_apply=True,
    )


@pytest.mark.asyncio
async def test_an_unknown_token_is_refused_naming_nobody(db_session):
    refusal = await run_tokens.validate_run_token(db_session, "hgm_run_unknown")

    assert refusal == run_tokens.RunTokenRefusal("run_token_unknown")


@pytest.mark.asyncio
async def test_a_known_token_is_refused_with_whose_it_is(db_session, default_org):
    """Revoked, expired, or its run ended past the grace: each refusal names the token."""
    now = datetime.now(UTC)
    running = await _run(db_session, default_org.id)
    revoked_plain, revoked = await _mint(db_session, running, step_id="revoked")
    await run_tokens.revoke_run_token(db_session, running.id, revoked.id)
    expired_plain, expired = await _mint(db_session, running, step_id="expired")
    expired.expires_at = now - timedelta(seconds=1)
    ended = await _run(
        db_session, default_org.id, RunStatus.FAILED, finished_at=now - timedelta(seconds=GRACE + 1)
    )
    ended_plain, ended_row = await _mint(db_session, ended, scope=REGISTRY_SCOPE, step_id="pull")
    await db_session.commit()

    cases = [
        (revoked_plain, revoked, running, "run_token_revoked", STATE_SCOPE),
        (expired_plain, expired, running, "run_token_expired", STATE_SCOPE),
        (ended_plain, ended_row, ended, "run_token_run_ended", REGISTRY_SCOPE),
    ]
    for plaintext, row, run, reason, scope in cases:
        refusal = await run_tokens.validate_run_token(
            db_session, plaintext, run_end_grace_seconds=GRACE
        )
        assert refusal == run_tokens.RunTokenRefusal(
            reason,
            token_id=row.id,
            run_id=run.id,
            step_id=row.step_id,
            org_id=default_org.id,
            scope=scope,
        )


@pytest.mark.asyncio
async def test_a_token_lives_on_within_the_grace_after_its_run_ends(db_session, default_org):
    run = await _run(
        db_session,
        default_org.id,
        RunStatus.CANCELLED,
        finished_at=datetime.now(UTC) - timedelta(seconds=GRACE - 60),
    )
    plaintext, _ = await _mint(db_session, run)
    await db_session.commit()

    result = await run_tokens.validate_run_token(db_session, plaintext, run_end_grace_seconds=GRACE)
    assert isinstance(result, run_tokens.RunTokenPrincipal)
    shorter = await run_tokens.validate_run_token(db_session, plaintext, run_end_grace_seconds=0)
    assert shorter == run_tokens.RunTokenRefusal(
        "run_token_run_ended",
        token_id=result.token_id,
        run_id=run.id,
        step_id="apply",
        org_id=default_org.id,
        scope=STATE_SCOPE,
    )


@pytest.mark.asyncio
async def test_a_token_minted_before_a_pepper_rotation_still_validates(
    db_session, default_org, monkeypatch
):
    settings = get_settings()
    monkeypatch.setattr(settings, "pat_pepper", "old-pepper")
    monkeypatch.setattr(settings, "pat_pepper_previous", "")
    run = await _run(db_session, default_org.id)
    plaintext, _ = await _mint(db_session, run)
    monkeypatch.setattr(settings, "pat_pepper", "new-pepper")

    refused = await run_tokens.validate_run_token(db_session, plaintext)
    assert refused == run_tokens.RunTokenRefusal("run_token_unknown")
    monkeypatch.setattr(settings, "pat_pepper_previous", "old-pepper")
    validated = await run_tokens.validate_run_token(db_session, plaintext)
    assert isinstance(validated, run_tokens.RunTokenPrincipal)


@pytest.mark.asyncio
async def test_live_token_ids_applies_the_same_rule(db_session, default_org):
    now = datetime.now(UTC)
    running = await _run(db_session, default_org.id)
    _, live = await _mint(db_session, running, step_id="live")
    _, revoked = await _mint(db_session, running, step_id="revoked")
    await run_tokens.revoke_run_token(db_session, running.id, revoked.id)
    _, expired = await _mint(db_session, running, step_id="expired")
    expired.expires_at = now - timedelta(seconds=1)
    ended = await _run(
        db_session, default_org.id, RunStatus.SUCCESS, finished_at=now - timedelta(seconds=GRACE)
    )
    _, past_grace = await _mint(db_session, ended)
    await db_session.commit()

    wanted = {live.id, revoked.id, expired.id, past_grace.id, uuid4()}
    assert await run_tokens.live_token_ids(db_session, wanted, grace_seconds=GRACE) == {live.id}
    assert await run_tokens.live_token_ids(db_session, [], grace_seconds=GRACE) == set()


# --- revoking, and a run's end ---------------------------------------------------


@pytest.mark.asyncio
async def test_revoking_a_token_needs_its_run_and_keeps_the_first_revocation(
    db_session, default_org
):
    run = await _run(db_session, default_org.id)
    other = await _run(db_session, default_org.id)
    _, token = await _mint(db_session, run, scope=REGISTRY_SCOPE, step_id="pull")
    await db_session.commit()

    assert await run_tokens.revoke_run_token(db_session, other.id, token.id) is None
    assert await run_tokens.revoke_run_token(db_session, run.id, uuid4()) is None
    assert token.revoked_at is None
    assert await run_tokens.revoke_run_token(db_session, run.id, token.id) == "pull"
    first = token.revoked_at
    assert first is not None
    await db_session.commit()
    assert await run_tokens.revoke_run_token(db_session, run.id, token.id) == "pull"
    assert token.revoked_at == first


@pytest.mark.asyncio
async def test_a_runs_end_shortens_every_live_token_of_that_run(db_session, default_org):
    """Every scope's: the registry's tokens rely on this as much as managed state's."""
    run = await _run(db_session, default_org.id)
    other = await _run(db_session, default_org.id)
    _, state = await _mint(db_session, run, ttl_seconds=3600)
    _, registry = await _mint(
        db_session, run, scope=REGISTRY_SCOPE, step_id="pull", ttl_seconds=3600
    )
    _, short = await _mint(db_session, run, step_id="check", ttl_seconds=60)
    _, revoked = await _mint(db_session, run, step_id="old", ttl_seconds=3600)
    await run_tokens.revoke_run_token(db_session, run.id, revoked.id)
    _, elsewhere = await _mint(db_session, other, ttl_seconds=3600)
    await db_session.commit()
    untouched = {t.id: _aware(t.expires_at) for t in (short, revoked, elsewhere)}

    before = datetime.now(UTC)
    assert await run_tokens.limit_run_tokens(db_session, run.id, GRACE) == 2
    await db_session.commit()
    after = datetime.now(UTC)

    for token in (state, registry, short, revoked, elsewhere):
        await db_session.refresh(token)
    for token in (state, registry):
        expires = _aware(token.expires_at)
        assert before + timedelta(seconds=GRACE) <= expires <= after + timedelta(seconds=GRACE)
    assert {t.id: _aware(t.expires_at) for t in (short, revoked, elsewhere)} == untouched


@pytest.mark.asyncio
async def test_locking_the_run_for_a_mint_reads_it_afresh(db_session, default_org):
    """The mint sees a run's end that committed meanwhile, never a stale status."""
    run = await _run(db_session, default_org.id)
    await db_session.commit()
    await db_session.execute(
        update(Run)
        .where(Run.id == run.id)
        .values(status=RunStatus.CANCELLED)
        .execution_options(synchronize_session=False)
    )

    locked = await run_tokens.lock_run_for_token(db_session, run.id)

    assert locked is run and locked.status == RunStatus.CANCELLED
    assert await run_tokens.lock_run_for_token(db_session, uuid4()) is None


# --- naming a run step, and the grace ----------------------------------------------


def test_a_run_step_is_named_by_its_run_and_step():
    run_id = uuid4()
    ref = run_tokens.run_step_ref(run_id, "deploy/apply")

    assert ref == f"run:{run_id}/deploy/apply"
    assert run_tokens.parse_run_step_ref(ref) == (run_id, "deploy/apply")
    for other in ("alice", "pat:42", "run:not-a-uuid/apply", f"run:{run_id}/", "", None):
        assert run_tokens.parse_run_step_ref(other) is None


def test_the_grace_counts_from_the_runs_recorded_end():
    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    ended = now - timedelta(seconds=GRACE)

    assert run_tokens.run_end_grace_passed(RunStatus.FAILED, ended, GRACE, now=now)
    assert not run_tokens.run_end_grace_passed(
        RunStatus.FAILED, ended + timedelta(seconds=1), GRACE, now=now
    )
    # An end stored without a time zone is UTC.
    assert run_tokens.run_end_grace_passed(
        RunStatus.CANCELLED, ended.replace(tzinfo=None), GRACE, now=now
    )
    # A run still going, or one whose end time was never recorded, leaves it to the tokens.
    assert not run_tokens.run_end_grace_passed(RunStatus.RUNNING, ended, GRACE, now=now)
    assert not run_tokens.run_end_grace_passed(RunStatus.SUCCESS, None, GRACE, now=now)


# --- the setting ---------------------------------------------------------------------


def test_the_grace_setting_defaults_to_the_token_codes_default():
    field = Settings.model_fields["run_token_end_grace_seconds"]
    assert field.default == run_tokens.DEFAULT_GRACE_SECONDS == 600


@pytest.mark.parametrize(("env", "expected"), [({}, 600), ({GRACE_ENV: "900"}, 900)])
def test_the_grace_setting_reads_its_name(monkeypatch, tmp_path, env, expected):
    monkeypatch.chdir(tmp_path)  # no .env file
    monkeypatch.delenv(GRACE_ENV, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert Settings().run_token_end_grace_seconds == expected


def test_the_grace_settings_pre_release_name_is_not_read(monkeypatch, tmp_path):
    """The name it carried before 1.0.0, when it was managed state's, is gone."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(GRACE_ENV, raising=False)
    monkeypatch.setenv("HEGEMONY_TF_STATE_RUN_END_GRACE_SECONDS", "700")

    assert Settings().run_token_end_grace_seconds == 600
