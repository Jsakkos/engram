"""A TV-to-movie correction must give back the title the TV pass took as Play All (#949).

Thunderball (THUNDERBALL_F1) identified as TV: its 7823 s feature runs about as
long as the other four titles together (7601 s), so the TV pass tagged it a
"Play All" concatenation and settled it before the rip (deselected, COMPLETED,
extra). Correcting the job to a movie kept that tag, so:

* ``any_title_ripped`` read the COMPLETED title as ripped, the correction resumed
  as "resolve_movie" on a disc that was never ripped, and Start rip was refused;
* feature resolution saw only titles 1-4 ("longest 50 min", file as extras);
* the review page hid the feature as a settled extra, with no way back.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, text

from app.database import async_session, init_db
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState, any_title_ripped
from app.services.identification_coordinator import (
    PLAY_ALL_REASON,
    IdentificationCoordinator,
)

DURATIONS = [7823, 3054, 1029, 1654, 1864]


@pytest.fixture(autouse=True)
async def setup_db():
    await init_db()
    async with async_session() as session:
        await session.execute(text("DELETE FROM disc_titles"))
        await session.execute(text("DELETE FROM disc_jobs"))
        await session.commit()


@pytest.fixture(autouse=True)
def no_network():
    with (
        patch("app.services.identification_coordinator._resolve_year", return_value=1965),
        patch.object(
            IdentificationCoordinator,
            "_resolve_missing_tmdb_id",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            IdentificationCoordinator,
            "_next_state_after_identify",
            new=AsyncMock(return_value=JobState.RIPPING),
        ),
    ):
        yield


async def _tv_identified_job(*, ripped_extras: bool = False) -> int:
    """A job the TV pass parked pre-rip, with Title 0 settled as Play All."""
    async with async_session() as session:
        job = DiscJob(
            volume_label="THUNDERBALL_F1",
            drive_id="E:",
            state=JobState.REVIEW_NEEDED,
            content_type=ContentType.TV,
            detected_title="Thunderball",
            needs_review=True,
            review_reason="Low confidence classification",
            play_all_indices_json=json.dumps([0]),
        )
        session.add(job)
        await session.flush()
        for idx, dur in enumerate(DURATIONS):
            t = DiscTitle(job_id=job.id, title_index=idx, duration_seconds=dur)
            if idx == 0:
                t.is_selected = False
                t.state = TitleState.COMPLETED
                t.is_extra = True
                t.match_details = json.dumps({"reason": PLAY_ALL_REASON})
            elif ripped_extras:
                t.state = TitleState.MATCHED
                t.output_filename = f"/staging/x/Thunderball_t{idx:02d}.mkv"
            session.add(t)
        await session.commit()
        return job.id


async def _titles(job_id: int) -> list[DiscTitle]:
    async with async_session() as session:
        rows = await session.execute(
            select(DiscTitle).where(DiscTitle.job_id == job_id).order_by(DiscTitle.title_index)
        )
        return list(rows.scalars().all())


def _coordinator() -> IdentificationCoordinator:
    return IdentificationCoordinator(MagicMock(), MagicMock(), MagicMock(), MagicMock())


@pytest.mark.asyncio
async def test_play_all_tag_reads_as_ripped_before_any_rip():
    """The precondition: the settled Play All title alone makes the disc look ripped."""
    job_id = await _tv_identified_job()
    assert any_title_ripped(await _titles(job_id))


@pytest.mark.asyncio
async def test_re_identify_as_movie_restores_play_all_title_and_rips():
    job_id = await _tv_identified_job()

    result = await _coordinator().re_identify(job_id, "Thunderball", "movie", tmdb_id=660)

    assert result["has_ripped"] is False
    assert result["resume_action"] == "start_rip"
    feature = (await _titles(job_id))[0]
    assert feature.is_selected is True
    assert feature.is_extra is False
    assert feature.state == TitleState.PENDING
    assert feature.match_details is None
    assert not any_title_ripped(await _titles(job_id))
    async with async_session() as session:
        job = await session.get(DiscJob, job_id)
        assert job.play_all_indices_json is None
        assert job.state == JobState.RIPPING


@pytest.mark.asyncio
async def test_set_name_as_movie_restores_play_all_title_and_rips():
    job_id = await _tv_identified_job()

    result = await _coordinator().set_name_and_resume(job_id, "Thunderball", "movie")

    assert result["resume_action"] == "start_rip"
    feature = (await _titles(job_id))[0]
    assert (feature.is_selected, feature.is_extra, feature.state) == (
        True,
        False,
        TitleState.PENDING,
    )


@pytest.mark.asyncio
async def test_tv_answer_keeps_play_all_tag():
    job_id = await _tv_identified_job()

    await _coordinator().re_identify(job_id, "Thunderball", "tv", season=1, tmdb_id=1)

    feature = (await _titles(job_id))[0]
    assert (feature.is_selected, feature.is_extra, feature.state) == (
        False,
        True,
        TitleState.COMPLETED,
    )


@pytest.mark.asyncio
async def test_post_rip_correction_leaves_play_all_title_alone():
    """Other titles already ripped: the disc is gone, so nothing is restored to PENDING.

    Restoring an unripped title into the selected set after the rip would let
    feature resolution pick a title with no file, and the organizer would then
    file whatever MKV is largest as the movie (#814).
    """
    job_id = await _tv_identified_job(ripped_extras=True)

    result = await _coordinator().re_identify(job_id, "Thunderball", "movie", tmdb_id=660)

    assert result["resume_action"] == "resolve_movie"
    feature = (await _titles(job_id))[0]
    assert feature.state == TitleState.COMPLETED
    assert feature.is_selected is False


def test_restored_title_is_the_feature():
    """Back in the set, Title 0 is the only title near Thunderball's 130 min runtime."""
    from app.core.analyst import TitleInfo, select_movie_main_feature

    infos = [
        TitleInfo(index=i, duration_seconds=d, size_bytes=d * 4_000_000, chapter_count=1)
        for i, d in enumerate(DURATIONS)
    ]
    decision = select_movie_main_feature(infos, 130)
    assert decision.feature_index == 0
    assert not decision.needs_review
    assert sorted(decision.extra_indices) == [1, 2, 3, 4]
