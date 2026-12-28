"""Splitting a DVD title that holds several episodes (app.core.joined_episodes)."""

import asyncio
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.core import joined_episodes as je
from app.core.discdb_exporter import generate_export
from app.models import AppConfig, DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.failed_job_recovery import assess_staging_recovery
from app.services.job_manager import job_manager
from app.services.matching_coordinator import FileWaitResult
from tests.unit.conftest import _unit_session_factory

# The package attribute of that name is the JobManager instance.
JM = sys.modules["app.services.job_manager"]

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
LIMITS = {"min_seconds": 2, "max_seconds": 10, "max_spread": 1}


def _title(segment_map="1-3,4-6,7-9", chapters=9, source="", suggested="X_t00.mkv", minutes=75):
    return SimpleNamespace(
        segment_map=segment_map,
        chapter_count=chapters,
        source_filename=source,
        suggested_filename=suggested,
        duration_seconds=minutes * 60,
    )


def test_groups_of_a_joined_title():
    assert je.episode_chapter_groups(_title(), AppConfig()) == [(1, 3), (4, 6), (7, 9)]
    assert je.episode_chapter_groups(_title("1-3,4,5-9"), AppConfig()) == [(1, 3), (4, 4), (5, 9)]


@pytest.mark.parametrize(
    "title",
    [
        _title(""),
        _title("1-9"),
        _title("1-4,5-9"),  # two halves of a film
        _title("1-3,5-6,7-9"),  # a gap
        _title("4-6,1-3,7-9"),  # out of order
        _title("1-3,4-6,x"),
        _title(chapters=10),  # chapters the map does not cover
        _title(source="00001.mpls"),  # a Blu-ray's clips
        _title(suggested="X_t00_part01.mkv"),  # already split
        _title(minutes=24),  # the acts of one episode
        _title(minutes=66),  # could be one long episode
        _title(segment_map="1,2,3,4,5,6,7,8,9", minutes=90),
    ],
)
def test_no_groups(title):
    assert je.episode_chapter_groups(title, AppConfig()) == []


@pytest.mark.parametrize(
    ("title", "setting"),
    [
        (_title(minutes=66), {"split_min_title_duration": 60 * 60}),
        (_title("1-4,5-9"), {"split_min_episodes": 2}),
        (_title(minutes=72, segment_map="1-2,3-4,5-6,7-8,9"), {"analyst_tv_min_duration": 14 * 60}),
    ],
)
def test_the_limits_are_settings(title, setting):
    assert je.episode_chapter_groups(title, AppConfig()) == []
    assert je.episode_chapter_groups(title, AppConfig(**setting))


def test_splitting_can_be_turned_off():
    assert je.episode_chapter_groups(_title(), AppConfig(split_joined_episodes=False)) == []


def _make_joined(path, seconds=9, chapters=9):
    """A title of 1 s chapters, with a keyframe every half second."""
    meta = path.with_suffix(".txt")
    meta.write_text(
        ";FFMETADATA1\n"
        + "".join(
            f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={i * 1000}\nEND={(i + 1) * 1000}\n"
            for i in range(chapters)
        )
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x120:r=10"]
        + ["-f", "lavfi", "-i", "sine", "-i", str(meta), "-map", "0", "-map", "1"]
        + ["-map_chapters", "2", "-t", str(seconds), "-c:v", "mpeg2video", "-g", "5"]
        + ["-c:a", "ac3", str(path)],
        check=True,
    )
    meta.unlink()
    return path


def _packets(path, stream):
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{stream}", "-c", "copy"]
        + ["-f", "data", "-"],
        check=True,
        capture_output=True,
    )
    return out.stdout


@needs_ffmpeg
def test_split_is_lossless_and_keeps_chapters(tmp_path):
    source = _make_joined(tmp_path / "X_t00.mkv")
    parts = je.split_episodes(source, [(1, 3), (4, 6), (7, 9)], **LIMITS)

    assert [p.path.name for p in parts] == [f"X_t00_part0{n}.mkv" for n in (1, 2, 3)]
    assert [(p.duration_seconds, p.chapter_count) for p in parts] == [(3, 3)] * 3
    for stream in ("v", "a"):
        assert b"".join(_packets(p.path, stream) for p in parts) == _packets(source, stream)
    for part in parts:
        chapters = je._probe(part.path, "-show_chapters")["chapters"]
        assert [round(float(c["start_time"]), 1) for c in chapters] == [0, 1, 2]
    # A disc still ripping takes a new .mkv beside the source for a ripped title.
    assert [p.name for p in tmp_path.glob("*.mkv")] == ["X_t00.mkv"]
    assert sorted(p.name for p in parts[0].path.parent.iterdir()) == [p.path.name for p in parts]

    assert je.split_parts(tmp_path) == []  # could be a split cut short
    source.unlink()
    assert sorted(je.split_parts(tmp_path)) == [p.path for p in parts]


@needs_ffmpeg
def test_a_percent_sign_in_the_name_is_only_a_name(tmp_path):
    source = _make_joined(tmp_path / "100% X_t00.mkv")
    parts = je.split_episodes(source, [(1, 3), (4, 6), (7, 9)], **LIMITS)
    assert [p.path.name for p in parts] == [f"100% X_t00_part0{n}.mkv" for n in (1, 2, 3)]


@needs_ffmpeg
def test_a_stopped_split_leaves_only_the_source(tmp_path):
    source = _make_joined(tmp_path / "X_t00.mkv")
    stop = threading.Event()
    stop.set()
    with pytest.raises(je.SplitError):
        je.split_episodes(source, [(1, 3), (4, 6), (7, 9)], **LIMITS, stop=stop)
    assert [p.name for p in tmp_path.iterdir()] == ["X_t00.mkv"]


@needs_ffmpeg
@pytest.mark.parametrize(
    ("groups", "limits"),
    [
        ([(1, 1), (2, 2), (3, 9)], LIMITS),  # unlike lengths
        ([(1, 3), (4, 6), (7, 9)], {**LIMITS, "min_seconds": 5}),
        ([(1, 3), (4, 6), (7, 9)], {**LIMITS, "max_seconds": 2.5}),
        ([(1, 3), (4, 6), (7, 8)], LIMITS),  # not the file's chapters
    ],
)
def test_chapters_that_are_not_episodes_are_left_alone(tmp_path, groups, limits):
    source = _make_joined(tmp_path / "X_t00.mkv")
    assert je.split_episodes(source, groups, **limits) == []
    assert [p.name for p in tmp_path.iterdir()] == ["X_t00.mkv"]


@needs_ffmpeg
def test_a_truncated_rip_fails_and_leaves_only_the_source(tmp_path):
    source = _make_joined(tmp_path / "X_t00.mkv")
    data = source.read_bytes()
    source.write_bytes(data[: len(data) // 2])
    with pytest.raises(je.SplitError):
        je.split_episodes(source, [(1, 3), (4, 6), (7, 9)], **LIMITS)
    assert [p.name for p in tmp_path.iterdir()] == ["X_t00.mkv"]


async def _seed(tmp_path, disc=1, *, state=JobState.MATCHING, tmdb_id=1, **title):
    fields = {
        "title_index": 0,
        "duration_seconds": 4500,
        "chapter_count": 9,
        "segment_map": "1-3,4-6,7-9",
        "segment_count": 9,
        "suggested_filename": "X_t00.mkv",
        "state": TitleState.QUEUED,
    } | title
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="F:",
            volume_label=f"SHOW_DISC_{disc}",
            content_type=ContentType.TV,
            state=state,
            detected_title="Show",
            detected_season=1,
            tmdb_id=tmdb_id,
            disc_number=disc,
            staging_path=str(tmp_path),
            total_titles=1,
            content_hash="AB",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        row = DiscTitle(job_id=job.id, **fields)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return job.id, row.id


async def _rows(job_id):
    async with _unit_session_factory() as session:
        found = await session.execute(
            select(DiscTitle).where(DiscTitle.job_id == job_id).order_by(DiscTitle.title_index)
        )
        return await session.get(DiscJob, job_id), found.scalars().all()


@pytest.fixture
def quiet(monkeypatch):
    for name in ("broadcast_title_update", "broadcast_titles_discovered", "broadcast_job_update"):
        monkeypatch.setattr(ws_manager, name, AsyncMock())
    match = AsyncMock()
    monkeypatch.setattr(job_manager._matching, "match_single_file", match)
    monkeypatch.setattr(
        job_manager._matching, "_wait_for_file_ready", AsyncMock(return_value=FileWaitResult.READY)
    )
    return match


def _fake_split(monkeypatch, count=3, error=None, meanwhile=None):
    def split(source, groups, **_):
        if meanwhile:
            meanwhile()
        if error:
            raise je.SplitError(error)
        folder = source.with_name(f"X_t00{je.PARTS_FOLDER}abc")
        folder.mkdir()
        parts = []
        for n in range(1, count + 1):
            path = folder / f"X_t00_part{n:02d}.mkv"
            path.write_bytes(b"x" * n)
            parts.append(je.EpisodePart(path, 1475 + n, 3))
        return parts

    monkeypatch.setattr(JM, "split_episodes", split)


async def _dispatch(tmp_path, job_id, title_id):
    source = tmp_path / "X_t00.mkv"
    source.write_bytes(b"joined")
    assert await job_manager._dispatch_title_match(job_id, title_id, source)

    await _settled(title_id)
    return source


async def _settled(title_id):
    for _ in range(200):
        if title_id not in job_manager._inflight_match_dispatch:
            break
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_joined_title_becomes_one_title_per_episode(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _seed(tmp_path)
    source = await _dispatch(tmp_path, job_id, title_id)

    job, rows = await _rows(job_id)
    assert job.state == JobState.REVIEW_NEEDED
    assert job.total_titles == 3
    assert [r.matched_episode for r in rows] == ["S01E01", "S01E02", "S01E03"]
    assert [r.title_index for r in rows] == [0, 1, 2]
    assert [(r.duration_seconds, r.file_size_bytes) for r in rows] == [
        (1476, 1),
        (1477, 2),
        (1478, 3),
    ]
    assert {r.state for r in rows} == {TitleState.REVIEW}
    assert all(json.loads(r.match_details)["forced_review"] for r in rows)
    assert not source.exists()
    quiet.assert_not_called()
    # The parts are not the disc's titles, so they are not sent anywhere as such.
    assert generate_export(job, rows, None) is None
    assert "as disc 1 of the set" in job.review_reason


@pytest.mark.asyncio
async def test_matching_again_splits_a_title_still_whole(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    source = tmp_path / "X_t00.mkv"
    source.write_bytes(b"joined")
    job_id, title_id = await _seed(
        tmp_path, state=JobState.REVIEW_NEEDED, output_filename=str(source)
    )
    await job_manager._rerun_matching(job_id)
    await _settled(title_id)
    _, rows = await _rows(job_id)
    assert [r.matched_episode for r in rows] == ["S01E01", "S01E02", "S01E03"]
    quiet.assert_not_called()


@pytest.mark.asyncio
async def test_a_joined_title_is_matched_whole_when_splitting_is_off(tmp_path, monkeypatch, quiet):
    from app.services.config_service import update_config

    monkeypatch.setattr(JM, "split_episodes", lambda *a, **k: pytest.fail("split"))
    await update_config(split_joined_episodes=False)
    job_id, title_id = await _seed(tmp_path)
    source = await _dispatch(tmp_path, job_id, title_id)
    quiet.assert_called_once_with(job_id, title_id, source)


@pytest.mark.asyncio
async def test_ordinary_chapters_are_matched_as_before(tmp_path, monkeypatch, quiet):
    monkeypatch.setattr(JM, "split_episodes", lambda *a, **k: [])
    job_id, title_id = await _seed(tmp_path, duration_seconds=90 * 60)
    source = await _dispatch(tmp_path, job_id, title_id)
    quiet.assert_awaited_once_with(job_id, title_id, source)
    assert source.exists()


@pytest.mark.asyncio
async def test_failed_split_keeps_the_title_for_review(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch, error="disk full")
    job_id, title_id = await _seed(tmp_path)
    source = await _dispatch(tmp_path, job_id, title_id)
    job, rows = await _rows(job_id)
    assert job.state == JobState.REVIEW_NEEDED
    assert [r.state for r in rows] == [TitleState.REVIEW]
    assert "disk full" in job.review_reason
    assert "Re-match all" in job.review_reason
    assert source.exists()


async def _first(job_id):
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
        found = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
        title = max(found.scalars().all(), key=lambda t: t.title_index)
        return await job_manager._first_episode(session, job, title, AppConfig())


async def _add(job_id, **title):
    async with _unit_session_factory() as session:
        session.add(DiscTitle(**({"job_id": job_id, "duration_seconds": 1500} | title)))
        await session.commit()


@pytest.mark.asyncio
async def test_numbers_continue_from_the_discs_before(tmp_path):
    third, _ = await _seed(tmp_path, disc=3)
    assert await _first(third) is None  # discs 1 and 2 were never seen
    await _seed(tmp_path, disc=1, matched_episode="S01E09")
    assert await _first(third) is None
    await _seed(tmp_path, disc=2)  # scanned, not split yet: three groups
    assert await _first(third) == 13
    # A later attempt at disc 2 that never got as far as its titles changes nothing.
    await _seed(tmp_path, disc=2, state=JobState.FAILED, segment_map=None)
    assert await _first(third) == 13
    other, _ = await _seed(tmp_path, disc=2, tmdb_id=2)
    assert await _first(other) is None  # another show's disc 1 does not count


@pytest.mark.asyncio
async def test_a_partly_numbered_disc_before_gives_no_number(tmp_path):
    plain = {"segment_map": None, "duration_seconds": 1500}
    first, _ = await _seed(tmp_path, disc=1, matched_episode="S01E02", **plain)
    second, _ = await _seed(tmp_path, disc=2)
    assert await _first(second) == 3
    await _add(first, title_index=1, duration_seconds=120)  # a trailer
    assert await _first(second) == 3
    await _add(first, title_index=2)
    assert await _first(second) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("keep", [True, False])
async def test_matching_again_can_leave_numbered_episodes_alone(tmp_path, monkeypatch, quiet, keep):
    _fake_split(monkeypatch)
    job_id, title_id = await _seed(tmp_path)
    await _dispatch(tmp_path, job_id, title_id)
    async with _unit_session_factory() as session:
        (await session.get(DiscJob, job_id)).state = JobState.MATCHING
        await session.commit()
    await job_manager._rerun_matching(job_id, keep_parts=keep)
    await _settled(title_id)
    job, rows = await _rows(job_id)
    numbers = ["S01E01", "S01E02", "S01E03"] if keep else [None] * 3
    assert [r.matched_episode for r in rows] == numbers
    assert quiet.call_count == (0 if keep else 3)
    if keep:
        assert job.state == JobState.REVIEW_NEEDED
        assert "Check the numbers" in job.review_reason


@pytest.mark.asyncio
async def test_two_joined_titles_on_a_disc_are_numbered_in_order(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _seed(tmp_path)
    await _add(
        job_id, title_index=1, chapter_count=9, segment_map="1-3,4-6,7-9", duration_seconds=4500
    )
    assert await _first(job_id) == 4  # before the first is split
    await _dispatch(tmp_path, job_id, title_id)
    async with _unit_session_factory() as session:
        found = await session.execute(
            select(DiscTitle).where(DiscTitle.job_id == job_id, DiscTitle.title_index == 1)
        )
        second = found.scalars().one()
        job = await session.get(DiscJob, job_id)
        assert await job_manager._first_episode(session, job, second, AppConfig()) == 4
        # Numbers a person changed and saved carry on into the next title.
        parts = [t for t in await job_manager._titles_of(session, job_id) if t.id != second.id]
        for number, part in enumerate(sorted(parts, key=lambda t: t.title_index), 5):
            part.matched_episode, part.match_confidence = f"S01E{number:02}", 1.0
        await session.commit()
        assert await job_manager._first_episode(session, job, second, AppConfig()) == 8


@pytest.mark.asyncio
async def test_unnumbered_episodes_wait_and_are_not_matched_again(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    rematch = AsyncMock()
    monkeypatch.setattr(job_manager._finalization, "_rematch_title", rematch)
    job_id, title_id = await _seed(tmp_path, disc=3)
    async with _unit_session_factory() as session:
        (await session.get(DiscJob, job_id)).subtitle_status = "completed"
        await session.commit()
    await _dispatch(tmp_path, job_id, title_id)
    job, rows = await _rows(job_id)
    assert job.state == JobState.REVIEW_NEEDED
    assert job.detected_season == 1
    assert "pick each one's number" in job.review_reason
    assert [r.matched_episode for r in rows] == [None] * 3
    rematch.assert_not_called()


@pytest.mark.asyncio
async def test_only_confirmed_episodes_are_filed(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _seed(tmp_path)
    await _dispatch(tmp_path, job_id, title_id)
    _, rows = await _rows(job_id)
    filed = []

    def organize(source, *_, **__):
        filed.append(source.name)
        return {"success": True, "final_path": source, "error": None}

    monkeypatch.setattr("app.core.organizer.tv_organizer.organize", organize)
    monkeypatch.setattr("app.core.organizer.organize_tv_episode", organize)
    fc = job_manager._finalization
    monkeypatch.setattr(
        sys.modules["app.services.finalization_coordinator"],
        "check_library_writable",
        lambda _: None,
    )
    decide = [{"title_id": r.id, "episode_code": r.matched_episode} for r in rows]

    await fc.apply_review_batch(job_id, decide[:1])
    await fc.process_matched_titles(job_id)
    assert filed == ["X_t00_part01.mkv"]

    await fc.apply_review_batch(job_id, decide[1:])
    assert sorted(filed) == [f"X_t00_part0{n}.mkv" for n in (1, 2, 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table", "change"),
    [("disc_jobs", "content_type = 'MOVIE'"), ("disc_titles", "state = 'MATCHED'")],
)
async def test_a_change_during_the_split_keeps_the_original(
    tmp_path, monkeypatch, quiet, table, change
):
    job_id, title_id = await _seed(tmp_path)
    loop = asyncio.get_running_loop()

    async def update():
        async with _unit_session_factory() as session:
            await session.execute(text(f"UPDATE {table} SET {change}"))
            await session.commit()

    _fake_split(
        monkeypatch,
        meanwhile=lambda: asyncio.run_coroutine_threadsafe(update(), loop).result(5),
    )
    source = await _dispatch(tmp_path, job_id, title_id)
    _, rows = await _rows(job_id)
    assert len(rows) == 1
    assert rows[0].matched_episode is None
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.asyncio
async def test_a_long_title_that_cannot_be_split_waits_for_a_person(tmp_path, monkeypatch, quiet):
    monkeypatch.setattr(JM, "split_episodes", lambda *a, **k: [])
    job_id, title_id = await _seed(tmp_path, duration_seconds=3 * 3600)
    source = await _dispatch(tmp_path, job_id, title_id)
    job, _ = await _rows(job_id)
    assert job.state == JobState.REVIEW_NEEDED
    assert "too long for one episode" in job.review_reason
    assert "Wrong title?" in job.review_reason
    assert source.exists()
    quiet.assert_not_called()


@pytest.mark.asyncio
async def test_a_truncated_rip_is_offered_again_not_split(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    monkeypatch.setattr(
        job_manager._matching,
        "_wait_for_file_ready",
        AsyncMock(return_value=FileWaitResult.TRUNCATED),
    )
    job_id, title_id = await _seed(tmp_path)
    await _dispatch(tmp_path, job_id, title_id)
    _, rows = await _rows(job_id)
    assert len(rows) == 1
    assert json.loads(rows[0].match_details)["rerip_eligible"]


@pytest.mark.asyncio
async def test_split_episodes_can_be_retried_after_a_failure(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _seed(tmp_path)
    await _dispatch(tmp_path, job_id, title_id)
    job, rows = await _rows(job_id)
    job.state = JobState.FAILED
    recovery = assess_staging_recovery(job, rows)
    assert [Path(f).name for f in recovery.files] == [f"X_t00_part0{n}.mkv" for n in (1, 2, 3)]
    assert recovery.retry_manifest["files"] == list(recovery.files)


@pytest.mark.asyncio
async def test_a_job_cancelled_during_the_split_keeps_no_parts(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _seed(tmp_path, state=JobState.FAILED)
    source = await _dispatch(tmp_path, job_id, title_id)
    _, rows = await _rows(job_id)
    assert len(rows) == 1
    assert list(tmp_path.iterdir()) == [source]
