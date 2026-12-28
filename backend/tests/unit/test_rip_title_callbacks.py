"""A rip's title callbacks finish before the job acts on what they record."""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select, text

import app.database as _db
from app.core.extractor import RipResult
from app.models.disc_job import ContentType, DiscJob, DiscTitle, JobState, TitleState
from app.services.job_manager import job_manager


@pytest.fixture(autouse=True)
async def _clean_db():
    await _db.init_db()
    async with _db.async_session() as s:
        await s.execute(text("DELETE FROM disc_titles"))
        await s.execute(text("DELETE FROM disc_jobs"))
        await s.commit()


async def test_a_movie_is_filed_only_after_every_title_recorded_its_file(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    staging.mkdir()
    async with _db.async_session() as s:
        job = DiscJob(
            drive_id="Z:",
            volume_label="TEST",
            state=JobState.RIPPING,
            content_type=ContentType.MOVIE,
            detected_title="Test",
            staging_path=str(staging),
            total_titles=2,
        )
        s.add(job)
        await s.commit()
        await s.refresh(job)
        job_id = job.id
        # The state the progress monitor leaves a title in once another file is
        # the one growing: past RIPPING, its file not recorded yet. Nothing after
        # the rip recovers it from there.
        for index in (0, 1):
            s.add(
                DiscTitle(
                    job_id=job_id,
                    title_index=index,
                    duration_seconds=6000 if index == 0 else 140,
                    file_size_bytes=4096,
                    state=TitleState.MATCHED,
                    is_selected=True,
                )
            )
        await s.commit()

    class _Extractor:
        async def rip_titles(self, drive, output_dir, *, title_complete_callback=None, **kw):
            files = [staging / "TEST_t00.mkv", staging / "TEST_t01.mkv"]
            for i, f in enumerate(files, 1):
                f.write_bytes(b"x" * 4096)
                title_complete_callback(i, f)
            return RipResult(success=True, output_files=files)

    real_on_title_ripped = job_manager._on_title_ripped

    async def _slow_on_title_ripped(job_id, idx, path: Path, titles):
        await asyncio.sleep(0.5)
        await real_on_title_ripped(job_id, idx, path, titles)

    recorded: list[str | None] = []

    async def _finalize(job_id, *a, **kw):
        async with _db.async_session() as s:
            rows = await s.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
            recorded.extend(t.output_filename for t in rows.scalars())

    monkeypatch.setattr(job_manager, "_extractor", _Extractor())
    monkeypatch.setattr(job_manager, "_loop", asyncio.get_running_loop())
    monkeypatch.setattr("app.core.sentinel.eject_disc", lambda *_a, **_k: None)
    monkeypatch.setattr(job_manager, "_on_title_ripped", _slow_on_title_ripped)
    monkeypatch.setattr(job_manager, "_finalize_ripped_movie", _finalize)

    await job_manager._run_ripping(job_id)
    # Without the wait the callbacks outlive the rip; let them end inside the test.
    await asyncio.sleep(0.7)

    assert sorted(map(str, recorded)) == [
        str(staging / "TEST_t00.mkv"),
        str(staging / "TEST_t01.mkv"),
    ]
