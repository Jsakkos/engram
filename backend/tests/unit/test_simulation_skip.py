"""The simulated rip must drop a track the user skipped mid-rip."""

import asyncio

import pytest
from sqlalchemy import text

import app.database as _db
from app.models.disc_job import ContentType, DiscJob, DiscTitle, JobState, TitleState
from app.services.job_manager import job_manager


def async_session():
    return _db.async_session()


@pytest.fixture(autouse=True)
async def _clean_db():
    await _db.init_db()
    async with async_session() as s:
        await s.execute(text("DELETE FROM disc_titles"))
        await s.execute(text("DELETE FROM disc_jobs"))
        await s.commit()


async def test_simulated_rip_skips_a_track_skipped_mid_rip():
    async with async_session() as s:
        job = DiscJob(
            drive_id="E:",
            volume_label="TEST",
            state=JobState.RIPPING,
            content_type=ContentType.TV,
            staging_path="/tmp/none",
            total_titles=3,
        )
        s.add(job)
        await s.commit()
        await s.refresh(job)
        titles = []
        for idx in (1, 2, 3):
            t = DiscTitle(
                job_id=job.id,
                title_index=idx,
                duration_seconds=1300,
                file_size_bytes=1024,
                state=TitleState.PENDING,
                is_selected=True,
            )
            s.add(t)
            await s.commit()
            await s.refresh(t)
            titles.append(t)
            s.expunge(t)
        job_id = job.id
        last_id = titles[-1].id

    # Use the wired singleton: SimulationService requires an EventBroadcaster and
    # a JobStateMachine, and JobManager has already constructed it with both.
    sim = job_manager._simulation
    rip = asyncio.create_task(
        sim._simulate_ripping(job_id, titles, speed_multiplier=1, content_type=ContentType.TV)
    )
    # Skip the LAST track while the loop is still on the first one.
    await asyncio.sleep(0.3)
    assert await job_manager.skip_rip_title(job_id, last_id) is True
    # wait_for, not a bare `await rip`: it bounds a hung simulation so a
    # regression cannot wedge CI, and a bare await of a name reads as
    # effect-free to static analysis (CodeQL py/ineffectual-statement).
    await asyncio.wait_for(rip, timeout=60)

    async with async_session() as s:
        t = await s.get(DiscTitle, last_id)
        assert t.state == TitleState.SKIPPED
        assert t.output_filename is None


async def test_skip_landing_as_the_rip_reaches_the_track_wins(monkeypatch):
    """A skip that commits between the loop's read and its RIPPING write is kept.

    The E2E track-skipping spec lost this race under CI load: the skip POST
    returned OK, then the loop's stale write flipped the track to RIPPING.
    """
    from sqlalchemy.ext.asyncio import AsyncSession

    async with async_session() as s:
        job = DiscJob(
            drive_id="E:",
            volume_label="TEST",
            state=JobState.RIPPING,
            content_type=ContentType.TV,
            staging_path="/tmp/none",
            total_titles=2,
        )
        s.add(job)
        await s.commit()
        await s.refresh(job)
        titles = []
        for idx in (1, 2):
            t = DiscTitle(
                job_id=job.id,
                title_index=idx,
                duration_seconds=1300,
                file_size_bytes=1024,
                state=TitleState.PENDING,
                is_selected=True,
            )
            s.add(t)
            await s.commit()
            await s.refresh(t)
            titles.append(t)
            s.expunge(t)
        job_id = job.id
        target_id = titles[-1].id

    real_get = AsyncSession.get
    raced = False

    async def get_then_skip(self, entity, ident, *args, **kwargs):
        nonlocal raced
        row = await real_get(self, entity, ident, *args, **kwargs)
        # The loop just read the target as PENDING: the user's skip lands now.
        if entity is DiscTitle and ident == target_id and not raced and row is not None:
            if row.state == TitleState.PENDING:
                raced = True
                monkeypatch.setattr(AsyncSession, "get", real_get)
                assert await job_manager.skip_rip_title(job_id, target_id) is True
        return row

    monkeypatch.setattr(AsyncSession, "get", get_then_skip)

    sim = job_manager._simulation
    await asyncio.wait_for(
        sim._simulate_ripping(job_id, titles, speed_multiplier=10, content_type=ContentType.TV),
        timeout=60,
    )

    assert raced
    async with async_session() as s:
        t = await s.get(DiscTitle, target_id)
        assert t.state == TitleState.SKIPPED
        assert t.output_filename is None
