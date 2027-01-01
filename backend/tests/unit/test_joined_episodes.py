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
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.core import joined_episodes as je
from app.core.discdb_exporter import generate_export
from app.database import get_session
from app.main import app
from app.models import AppConfig, DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services import config_service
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


def test_a_last_moment_left_out_of_the_chapters_is_dropped_from_the_map():
    title = _title("1-3,4-6,7-9,10,11", chapters=10)
    assert je.episode_chapter_groups(title, AppConfig()) == [(1, 3), (4, 6), (7, 9), (10, 10)]


INTERLEAVED = "(1,3),5-8,(9,11),(13,15),17-20,(21,23),25-27"


@pytest.mark.parametrize("segment_map", [INTERLEAVED, "1-24", "", "1-3,4-6,7-9"])
def test_a_long_title_is_worth_checking_without_a_usable_map(segment_map):
    title = _title(segment_map, chapters=24)
    assert je.episode_chapter_groups(title, AppConfig()) == []
    assert je.may_hold_episodes(title, AppConfig())


@pytest.mark.parametrize(
    "title",
    [
        _title(INTERLEAVED, chapters=24, minutes=66),
        _title(INTERLEAVED, chapters=8),
        _title(INTERLEAVED, chapters=None),
        _title(INTERLEAVED, chapters=24, source="00001.mpls"),
        _title(INTERLEAVED, chapters=24, suggested="X_t00_part01.mkv"),
    ],
)
def test_titles_not_worth_checking(title):
    assert not je.may_hold_episodes(title, AppConfig())
    assert not je.may_hold_episodes(
        _title(INTERLEAVED, chapters=24), AppConfig(split_joined_episodes=False)
    )


# Chapter lengths, in seconds, as on real discs.
FIVE_EACH = [
    90,
    592,
    598,
    90,
    32,
    90,
    661,
    529,
    90,
    32,
    90,
    571,
    619,
    90,
    32,
    90,
    613,
    463,
    206,
    91,
]
FIVE_EACH_GROUPS = [(1, 5), (6, 10), (11, 15), (16, 20)]
EIGHT_EACH = [
    *(100.0, 53.1, 287.2, 222.7, 376.2, 341.3, 89.5, 30.0),
    *(100.0, 67.2, 267.1, 352.7, 333.7, 259.8, 89.5, 30.0),
    *(100.0, 61.7, 345.2, 226.1, 341.8, 305.7, 89.5, 30.0),
    *(100.0, 29.3, 291.8, 313.9, 283.1, 362.4, 89.5, 30.0),
]
EIGHT_EACH_GROUPS = [(1, 8), (9, 16), (17, 24), (25, 32)]
UNLIKE = [
    *(90, 610, 610, 90, 90, 675, 675, 90, 90, 620, 620, 90),
    *(90, 660, 660, 90, 90, 630, 630, 90, 90, 650, 650, 90),
]
FILM = [412, 388, 501, 297, 455, 620, 342, 518, 377, 466, 590, 434]


def _episodes(monkeypatch, tmp_path, lengths, groups):
    """First and last chapter of the episodes split_episodes would cut."""
    chapters, start = [], 0.0
    for length in lengths:
        chapters.append({"start_time": str(start), "end_time": str(start + length)})
        start += length
    found = []

    def find(*args):
        found.extend(real(*args))
        return []

    real = je._find_episodes
    monkeypatch.setattr(je, "_probe", lambda *a: {"chapters": chapters})
    monkeypatch.setattr(je, "_find_episodes", find)
    limits = {"min_seconds": 18 * 60, "max_seconds": 70 * 60, "max_spread": 120}
    assert je.split_episodes(tmp_path / "X_t00.mkv", groups, **limits) == []
    return found


@pytest.mark.parametrize(
    ("lengths", "groups", "expected"),
    [
        (FIVE_EACH, FIVE_EACH_GROUPS, FIVE_EACH_GROUPS),
        # The map ends in a moment the file has no chapter for, or a tiny one.
        (FIVE_EACH, [*FIVE_EACH_GROUPS, (21, 21)], FIVE_EACH_GROUPS),
        ([*FIVE_EACH, 0.5], [*FIVE_EACH_GROUPS, (21, 21)], FIVE_EACH_GROUPS),
        ([*FIVE_EACH, 0.5], [*FIVE_EACH_GROUPS[:3], (16, 21)], FIVE_EACH_GROUPS),
        # No usable map: the opening and ending repeat.
        (EIGHT_EACH, [], EIGHT_EACH_GROUPS),
        ([*EIGHT_EACH, 0.5, 0.5, 0.1], [], EIGHT_EACH_GROUPS),
    ],
)
def test_episodes_found_in_the_files_chapters(monkeypatch, tmp_path, lengths, groups, expected):
    assert _episodes(monkeypatch, tmp_path, lengths, groups) == expected


@pytest.mark.parametrize(
    ("lengths", "groups"),
    [
        (FILM, []),
        ([300] * 20, []),  # chapters at fixed intervals
        ([300] * 20, [*FIVE_EACH_GROUPS, (21, 21)]),
        (EIGHT_EACH[:16], []),  # two episodes: too few to be sure
        (EIGHT_EACH[:-1], []),
        ([8, *FIVE_EACH[1:4], 9] * 4, []),  # repeats too short to be an opening
        # Episodes too unlike, or too short, are not paired into longer ones.
        (UNLIKE, []),
        (UNLIKE, [(n, n + 3) for n in range(1, 25, 4)]),
        ([90, 300, 420, 90] * 6, []),
        ([90, 810] * 6, []),
        # A logo first, and no preview last: every group starts with a preview.
        ([12, *[90, 592, 598, 90, 30] * 3, 90, 592, 598, 90], []),
        # No recap in the first episode: every group ends with the next one's.
        ([*[90, 592, 598, 90, 45] * 3, 90, 592, 598, 90, 25], []),
        # A chapter missing from the first episode puts the map's cuts one off.
        ([90, 1190, *FIVE_EACH[3:]], [*FIVE_EACH_GROUPS, (21, 21)]),
        ([90, 1190, *FIVE_EACH[3:], 90], [*FIVE_EACH_GROUPS, (21, 21)]),
    ],
)
def test_chapters_that_prove_nothing(monkeypatch, tmp_path, lengths, groups):
    assert _episodes(monkeypatch, tmp_path, lengths, groups) == []


def test_unreadable_chapters_only_matter_for_a_title_with_a_map(monkeypatch, tmp_path):
    def probe(*args):
        raise je.SplitError("ffprobe could not run: timed out")

    monkeypatch.setattr(je, "_probe", probe)
    assert je.split_episodes(tmp_path / "X_t00.mkv", [], **LIMITS) == []
    with pytest.raises(je.SplitError):
        je.split_episodes(tmp_path / "X_t00.mkv", [(1, 3), (4, 6), (7, 9)], **LIMITS)


@needs_ffmpeg
def test_split_without_a_map_keeps_a_tiny_last_chapter_in_the_last_episode(tmp_path, monkeypatch):
    monkeypatch.setattr(je, "_MARK_MIN_SECONDS", 9)
    monkeypatch.setattr(je, "_MARK_MIN_VARIETY", 9)
    source = _make_joined(tmp_path / "X_t00.mkv", lengths=[10, 30, 10] * 3 + [2.4])
    limits = {"min_seconds": 49, "max_seconds": 60, "max_spread": 5}
    parts = je.split_episodes(source, [], **limits)
    assert [(p.duration_seconds, p.chapter_count) for p in parts] == [(50, 3), (50, 3), (52, 3)]
    for stream in ("v", "a"):
        assert b"".join(_packets(p.path, stream) for p in parts) == _packets(source, stream)


def _make_joined(path, seconds=9, chapters=9, lengths=None):
    """A title of chapters, of 1 s unless told, with a keyframe every half second."""
    lengths = lengths or [1] * chapters
    starts = [sum(lengths[:n]) for n in range(len(lengths) + 1)]
    seconds = max(seconds, starts[-1])
    meta = path.with_suffix(".txt")
    meta.write_text(
        ";FFMETADATA1\n"
        + "".join(
            f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={round(start * 1000)}\nEND={round(end * 1000)}\n"
            for start, end in zip(starts, starts[1:], strict=False)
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
def test_a_subtitle_shown_past_an_episodes_end_does_not_make_it_too_long(tmp_path):
    cues = tmp_path / "cues.srt"
    cues.write_text(
        "1\n00:00:02,500 --> 00:00:08,000\nA\n\n2\n00:00:08,500 --> 00:00:14,000\nB\n\n"
    )
    plain = _make_joined(tmp_path / "plain.mkv")
    source = tmp_path / "X_t00.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(plain), "-i", str(cues), "-map", "0", "-map", "1"]
        + ["-map_chapters", "0", "-c", "copy", str(source)],
        check=True,
    )
    parts = je.split_episodes(source, [(1, 3), (4, 6), (7, 9)], **LIMITS)
    assert [p.duration_seconds for p in parts] == [3, 3, 3]
    assert b"".join(_packets(p.path, "s") for p in parts) == _packets(source, "s")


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
def test_chosen_chapters_are_the_cuts(tmp_path):
    # Lengths no automatic split would take, and a last chapter it would drop.
    source = _make_joined(tmp_path / "X_t00.mkv", lengths=[1, 3, 1, 2, 2, 0.5])
    parts = je.split_episodes(source, [], **{**LIMITS, "min_seconds": 100}, starts_at=[3, 6])
    assert [p.chapter_count for p in parts] == [2, 3, 1]
    lengths = [je._video_seconds(p.path) for p in parts]
    assert lengths == pytest.approx([4, 5, 0.5], abs=0.3)
    for stream in ("v", "a"):
        assert b"".join(_packets(p.path, stream) for p in parts) == _packets(source, stream)


@needs_ffmpeg
def test_a_chosen_chapter_the_file_lacks_fails(tmp_path):
    source = _make_joined(tmp_path / "X_t00.mkv")
    with pytest.raises(je.SplitError, match="no chapter 10: the file has 9"):
        je.split_episodes(source, [], **LIMITS, starts_at=[4, 10])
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
    await _numbered()


async def _numbered():
    """Wait for numbering tasks: the tests share one database connection."""
    while job_manager._numbering_tasks:
        await asyncio.gather(*job_manager._numbering_tasks)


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
async def test_a_title_without_a_usable_map_is_split_by_its_chapters(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _seed(tmp_path, segment_map=INTERLEAVED, chapter_count=24)
    await _dispatch(tmp_path, job_id, title_id)
    _, rows = await _rows(job_id)
    assert [r.matched_episode for r in rows] == ["S01E01", "S01E02", "S01E03"]
    quiet.assert_not_called()


@pytest.mark.asyncio
async def test_a_very_long_title_without_episodes_is_matched_whole(tmp_path, monkeypatch, quiet):
    monkeypatch.setattr(JM, "split_episodes", lambda *a, **k: [])
    job_id, title_id = await _seed(
        tmp_path, segment_map="1-24", chapter_count=24, duration_seconds=4 * 3600
    )
    source = await _dispatch(tmp_path, job_id, title_id)
    quiet.assert_called_once_with(job_id, title_id, source)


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
    assert "pick the first one's number" in job.review_reason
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


async def _split_unnumbered(tmp_path, disc=3, **job_fields):
    """A disc whose three episodes wait in review without numbers."""
    folder = tmp_path / f"disc{disc}"
    folder.mkdir()
    job_id, title_id = await _seed(folder, disc=disc)
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
        for key, value in job_fields.items():
            setattr(job, key, value)
        await session.commit()
    await _dispatch(folder, job_id, title_id)
    job, rows = await _rows(job_id)
    assert job.state == JobState.REVIEW_NEEDED
    assert [r.matched_episode for r in rows] == [None] * 3
    return job_id, rows


def _numbers(rows):
    return [r.matched_episode for r in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [True, False])
async def test_saving_one_number_suggests_the_others(tmp_path, monkeypatch, quiet, batch):
    _fake_split(monkeypatch)
    job_id, rows = await _split_unnumbered(tmp_path)
    if batch:
        await job_manager.apply_review_batch(
            job_id, [{"title_id": rows[1].id, "episode_code": "S01E21"}]
        )
    else:
        await job_manager.apply_review(job_id, rows[1].id, "S01E21")
    job, rows = await _rows(job_id)
    assert _numbers(rows) == ["S01E20", "S01E21", "S01E22"]
    assert [r.match_confidence for r in rows] == [0, 1, 0]
    assert job.state == JobState.REVIEW_NEEDED
    assert "2 more episodes" in job.review_reason


@pytest.mark.asyncio
async def test_the_season_of_a_saved_number_is_kept(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, rows = await _split_unnumbered(tmp_path, detected_season=None)
    assert "pick the season" in (await _rows(job_id))[0].review_reason
    await job_manager.apply_review(job_id, rows[0].id, "S03E05")
    assert _numbers((await _rows(job_id))[1]) == ["S03E05", "S03E06", "S03E07"]


@pytest.mark.asyncio
async def test_saved_numbers_out_of_order_suggest_nothing(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, rows = await _split_unnumbered(tmp_path)
    await job_manager.apply_review_batch(
        job_id,
        [
            {"title_id": rows[0].id, "episode_code": "S01E09"},
            {"title_id": rows[1].id, "episode_code": "S01E04"},
        ],
    )
    job, rows = await _rows(job_id)
    assert _numbers(rows) == ["S01E09", "S01E04", None]
    assert "have no number" in job.review_reason


@pytest.mark.asyncio
async def test_a_number_that_puts_the_first_below_one_suggests_nothing(
    tmp_path, monkeypatch, quiet
):
    _fake_split(monkeypatch)
    job_id, rows = await _split_unnumbered(tmp_path)
    await job_manager.apply_review(job_id, rows[2].id, "S01E02")
    assert _numbers((await _rows(job_id))[1]) == [None, None, "S01E02"]


@pytest.mark.asyncio
async def test_a_discarded_episode_keeps_its_place(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, rows = await _split_unnumbered(tmp_path)
    await job_manager.apply_review_batch(
        job_id,
        [
            {"title_id": rows[0].id, "episode_code": "S01E05"},
            {"title_id": rows[1].id, "episode_code": "skip"},
        ],
    )
    assert _numbers((await _rows(job_id))[1]) == ["S01E05", "skip", "S01E07"]


@pytest.mark.asyncio
async def test_an_earlier_disc_seen_later_numbers_the_waiting_one(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, _ = await _split_unnumbered(tmp_path, disc=2)
    (tmp_path / "one").mkdir()
    first, _ = await _seed(tmp_path / "one", disc=1, state=JobState.BACKING_UP)
    # Scanned, not split yet: its chapters already say how many it holds.
    monkeypatch.setattr(job_manager, "_copy_disc_to_backup", AsyncMock(side_effect=RuntimeError))
    monkeypatch.setattr(job_manager, "_fall_back_to_direct_rip", AsyncMock())
    await job_manager._run_backup(first)
    job, rows = await _rows(job_id)
    assert _numbers(rows) == ["S01E04", "S01E05", "S01E06"]
    assert "as disc 2 of the set" in job.review_reason


@pytest.mark.asyncio
async def test_a_disc_numbered_by_a_person_places_the_ones_after_it(tmp_path, monkeypatch, quiet):
    """Discs 1 to 4 were ripped elsewhere."""
    _fake_split(monkeypatch)
    fifth, rows = await _split_unnumbered(tmp_path, disc=5)
    sixth, _ = await _split_unnumbered(tmp_path, disc=6)
    seventh, _ = await _split_unnumbered(tmp_path, disc=7)
    await job_manager.apply_review(fifth, rows[0].id, "S01E36")
    assert _numbers((await _rows(fifth))[1]) == ["S01E36", "S01E37", "S01E38"]
    assert _numbers((await _rows(sixth))[1]) == ["S01E39", "S01E40", "S01E41"]
    assert _numbers((await _rows(seventh))[1]) == ["S01E42", "S01E43", "S01E44"]


@pytest.mark.asyncio
async def test_reaching_review_numbers_the_discs_after_it(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    second, _ = await _split_unnumbered(tmp_path, disc=2)
    (tmp_path / "one").mkdir()
    first, title_id = await _seed(tmp_path / "one", disc=1)
    await _dispatch(tmp_path / "one", first, title_id)
    await _numbered()
    assert _numbers((await _rows(second))[1]) == ["S01E04", "S01E05", "S01E06"]


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [{"tmdb_id": 2}, {"detected_season": 2}, {"disc_number": 3}])
async def test_only_later_discs_of_the_same_season_are_numbered(
    tmp_path, monkeypatch, quiet, other
):
    _fake_split(monkeypatch)
    second, _ = await _split_unnumbered(tmp_path, disc=2)
    first, _ = await _seed(tmp_path, disc=1)
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, first)
        for key, value in other.items():
            setattr(job, key, value)
        await session.commit()
    await job_manager._number_later_discs(first)
    assert _numbers((await _rows(second))[1]) == [None] * 3


@pytest.mark.asyncio
async def test_correcting_a_saved_number_moves_the_suggestions(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    fifth, rows = await _split_unnumbered(tmp_path, disc=5)
    sixth, _ = await _split_unnumbered(tmp_path, disc=6)
    await job_manager.apply_review(fifth, rows[0].id, "S01E26")
    assert _numbers((await _rows(sixth))[1]) == ["S01E29", "S01E30", "S01E31"]
    await job_manager.apply_review(fifth, rows[0].id, "S01E36")
    assert _numbers((await _rows(fifth))[1]) == ["S01E36", "S01E37", "S01E38"]
    assert _numbers((await _rows(sixth))[1]) == ["S01E39", "S01E40", "S01E41"]


@pytest.mark.asyncio
async def test_a_disc_is_numbered_when_it_reaches_review(tmp_path, monkeypatch, quiet):
    """The disc before it was saved while this one was still ripping."""
    _fake_split(monkeypatch)
    second, rows = await _split_unnumbered(tmp_path, disc=2)
    first, _ = await _seed(tmp_path, disc=1, state=JobState.COMPLETED)
    job_manager._number_later_discs_on_transition(second, JobState.REVIEW_NEEDED, JobState.RIPPING)
    await _numbered()
    assert _numbers((await _rows(second))[1]) == ["S01E04", "S01E05", "S01E06"]


@pytest.mark.asyncio
async def test_a_reason_about_something_else_is_kept(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, rows = await _split_unnumbered(tmp_path, disc=2)
    async with _unit_session_factory() as session:
        (await session.get(DiscJob, job_id)).review_reason = "1 files already exist in library"
        await session.commit()
    await job_manager.apply_review(job_id, rows[0].id, "S01E04")
    job, rows = await _rows(job_id)
    assert _numbers(rows) == ["S01E04", "S01E05", "S01E06"]
    assert job.review_reason == "1 files already exist in library"


@pytest.mark.asyncio
async def test_a_skipped_copy_of_a_title_is_not_counted(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    second, _ = await _split_unnumbered(tmp_path, disc=2)
    first, _ = await _seed(tmp_path, disc=1)
    joined = {"chapter_count": 9, "segment_map": "1-3,4-6,7-9", "duration_seconds": 4500}
    await _add(first, title_index=1, is_selected=False, state=TitleState.SKIPPED, **joined)
    await job_manager._number_later_discs(first)
    assert _numbers((await _rows(second))[1]) == ["S01E04", "S01E05", "S01E06"]


@pytest.mark.asyncio
async def test_a_saved_title_places_the_next_one_on_the_disc(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, rows = await _split_unnumbered(tmp_path, disc=3)
    joined = {"chapter_count": 9, "segment_map": "1-3,4-6,7-9", "duration_seconds": 4500}
    await _add(job_id, title_index=9, state=TitleState.REVIEW, **joined)
    await job_manager.apply_review(job_id, rows[0].id, "S01E10")
    assert await _first(job_id) == 13


@pytest.mark.asyncio
async def test_a_discarded_last_episode_still_counts(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    first, rows = await _split_unnumbered(tmp_path, disc=5)
    second, _ = await _split_unnumbered(tmp_path, disc=6)
    await job_manager.apply_review(first, rows[0].id, "S01E10")
    await job_manager.apply_review(first, rows[2].id, "skip")
    await job_manager._number_later_discs(first)
    assert _numbers((await _rows(second))[1]) == ["S01E13", "S01E14", "S01E15"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [JobState.BACKING_UP, JobState.FAILED])
async def test_a_disc_put_in_again_keeps_the_saved_numbers(tmp_path, monkeypatch, quiet, state):
    _fake_split(monkeypatch)
    await _seed(tmp_path, disc=1, state=JobState.COMPLETED)
    second, rows = await _split_numbered(tmp_path, disc=2)
    assert _numbers(rows) == ["S01E04", "S01E05", "S01E06"]
    third, rows3 = await _split_numbered(tmp_path, disc=3)
    await job_manager.apply_review(second, rows[0].id, "S01E05")
    assert _numbers((await _rows(third))[1]) == ["S01E08", "S01E09", "S01E10"]
    again, _ = await _seed(tmp_path, disc=2, state=state)
    await job_manager._number_later_discs(again)
    assert _numbers((await _rows(third))[1]) == ["S01E08", "S01E09", "S01E10"]


@pytest.mark.asyncio
async def test_two_different_discs_with_one_number_change_nothing(tmp_path, monkeypatch, quiet):
    """A disc whose label has no number counts as disc 1."""
    _fake_split(monkeypatch)
    first, rows = await _split_numbered(tmp_path, disc=1)
    second, _ = await _split_numbered(tmp_path, disc=2)
    (tmp_path / "other").mkdir()
    other, rows = await _split_numbered(tmp_path / "other", disc=1)
    async with _unit_session_factory() as session:
        (await session.get(DiscJob, other)).content_hash = "CD"
        await session.commit()
    await job_manager.apply_review(first, (await _rows(first))[1][0].id, "S01E01")
    await job_manager.apply_review(other, rows[0].id, "S01E07")
    assert _numbers((await _rows(second))[1]) == ["S01E04", "S01E05", "S01E06"]


async def _split_numbered(tmp_path, disc):
    folder = tmp_path / f"disc{disc}"
    folder.mkdir()
    job_id, title_id = await _seed(folder, disc=disc)
    await _dispatch(folder, job_id, title_id)
    return job_id, (await _rows(job_id))[1]


A, B = ("AB", "ONE"), ("CD", "TWO")


def _copy(end, confidence, count=3):
    return [
        SimpleNamespace(
            title_index=n,
            matched_episode=f"S01E{end - count + 1 + n:02}",
            match_confidence=confidence,
            suggested_filename="",
            is_extra=False,
            is_selected=True,
            state=TitleState.COMPLETED,
            duration_seconds=1500,
            segment_map=None,
            chapter_count=3,
            source_filename="",
            output_filename=None,
        )
        for n in range(count)
    ]


@pytest.mark.parametrize(
    ("copies", "end"),
    [
        ([(A, _copy(7, 1.0)), (A, _copy(6, 0.0))], 7),  # guesses of a cancelled try
        ([(A, _copy(6, 0.0)), (A, _copy(7, 0.9))], 7),
        ([(A, _copy(4, 0.9, 4)), (A, _copy(3, 0.9))], 4),  # a first try cut short
        ([(A, _copy(2, 1.0, 1)), (A, _copy(4, 0.9))], 4),  # one title done again
        ([(A, _copy(4, 1.0)), (A, _copy(9, 0.4))], 4),  # a wrong match in the first try
        ([(A, _copy(4, 1.0, 4)), ((None, "ONE"), _copy(3, 0.9))], 4),  # read from an image
        ([(A, _copy(3, 1.0)), (B, _copy(10, 1.0))], None),  # not the same disc
        ([(A, _copy(3, 1.0)), (B, _copy(3, 1.0))], 3),
        ([], None),
    ],
)
def test_the_end_of_a_disc_read_more_than_once(copies, end):
    assert job_manager._disc_end(copies, 1, None, AppConfig()) == end


@pytest.mark.asyncio
async def test_a_last_part_marked_extra_is_not_an_episode(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    first, rows = await _split_unnumbered(tmp_path, disc=5)
    second, _ = await _split_unnumbered(tmp_path, disc=6)
    await job_manager.apply_review(first, rows[0].id, "S01E10")
    await job_manager.apply_review(first, rows[2].id, "extra")
    await job_manager._number_later_discs(first)
    assert _numbers((await _rows(second))[1]) == ["S01E12", "S01E13", "S01E14"]


async def _whole_in_review(tmp_path, monkeypatch, staging="", **fields):
    monkeypatch.setattr(JM, "count_chapters", lambda path: 12)
    config = (await config_service.get_config()).model_copy(
        update={"staging_path": str(tmp_path / staging)}
    )
    monkeypatch.setattr(config_service, "get_config", AsyncMock(return_value=config))
    source = tmp_path / "X_t00.mkv"
    source.write_bytes(b"joined")
    job_id, title_id = await _seed(tmp_path, state=JobState.REVIEW_NEEDED, segment_map="")
    fields = {"state": TitleState.REVIEW, "output_filename": str(source)} | fields
    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title_id)
        for name, value in fields.items():
            setattr(title, name, value)
        await session.commit()
    return job_id, title_id


@pytest.mark.asyncio
async def test_a_title_in_review_is_split_at_chosen_chapters(tmp_path, monkeypatch, quiet):
    asked = []
    _fake_split(monkeypatch)
    split = JM.split_episodes
    monkeypatch.setattr(
        JM, "split_episodes", lambda *a, **k: asked.append((a[1], k["starts_at"])) or split(*a, **k)
    )
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    await job_manager.split_title(job_id, title_id, [4, 7])
    await _settled(title_id)
    job, rows = await _rows(job_id)
    assert asked == [([], [4, 7])]
    assert job.state == JobState.REVIEW_NEEDED
    assert [(r.state, r.matched_episode) for r in rows] == [
        (TitleState.REVIEW, f"S01E0{n}") for n in (1, 2, 3)
    ]
    assert not (tmp_path / "X_t00.mkv").exists()
    quiet.assert_not_awaited()
    with pytest.raises(ValueError, match="already an episode"):
        await job_manager.split_title(job_id, title_id, [2])


@pytest.mark.asyncio
async def test_a_chosen_split_forgets_what_was_decided_about_the_whole(
    tmp_path, monkeypatch, quiet
):
    _fake_split(monkeypatch)
    decided = {
        "conflict_resolution": "overwrite",
        "edition": "Extended",
        "is_extra": True,
        "match_source": "user",
        "chromaprint_blob": b"whole",
    }
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch, **decided)
    await job_manager.split_title(job_id, title_id, [4, 7])
    await _settled(title_id)
    first = (await _rows(job_id))[1][0]
    assert {name: getattr(first, name) for name in decided} == {
        "conflict_resolution": None,
        "edition": None,
        "is_extra": False,
        "match_source": None,
        "chromaprint_blob": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, "disk full"])
async def test_a_chosen_split_leaves_saved_numbers_alone(tmp_path, monkeypatch, quiet, error):
    _fake_split(monkeypatch, error=error)
    rematch = AsyncMock()
    monkeypatch.setattr(job_manager._finalization, "_rematch_title", rematch)
    monkeypatch.setattr(job_manager._finalization, "_review_passes", {})  # as after a restart
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    await _add(
        job_id,
        title_index=1,
        state=TitleState.REVIEW,
        matched_episode="S01E09",
        match_confidence=1.0,
        duration_seconds=1500,
    )
    await job_manager.split_title(job_id, title_id, [4, 7])
    await _settled(title_id)
    job, rows = await _rows(job_id)
    rematch.assert_not_awaited()
    assert job.state == JobState.REVIEW_NEEDED
    assert [r.matched_episode for r in rows if r.title_index == 1] == ["S01E09"]


@pytest.mark.asyncio
async def test_two_versions_a_person_saved_are_not_matched_again(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    rematch = AsyncMock(return_value={"dispatched": [1]})
    monkeypatch.setattr(job_manager._finalization, "_rematch_conflict", rematch)
    monkeypatch.setattr(job_manager._finalization, "_conflict_passes", {})
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    saved = {"state": TitleState.REVIEW, "matched_episode": "S01E09", "match_confidence": 1.0}
    await _add(job_id, title_index=1, **saved)
    await _add(job_id, title_index=2, edition="4x3", **saved)
    await job_manager.split_title(job_id, title_id, [4, 7])
    await _settled(title_id)
    rematch.assert_not_awaited()
    assert (await _rows(job_id))[0].state == JobState.REVIEW_NEEDED


@pytest.mark.asyncio
async def test_a_clash_with_a_saved_number_matches_only_the_other(tmp_path, monkeypatch, quiet):
    job_id, _ = await _seed(tmp_path)
    claim = {"state": TitleState.MATCHED, "matched_episode": "S01E09"}
    await _add(job_id, title_index=1, match_confidence=1.0, **claim)
    await _add(job_id, title_index=2, match_confidence=0.9, **claim)
    again = AsyncMock()
    monkeypatch.setattr(job_manager._matching, "rematch_single_title", again)
    ids = [r.id for r in (await _rows(job_id))[1] if r.matched_episode]
    kept = await job_manager._matching.rematch_conflict(job_id, "S01E09", keep_saved=True)
    assert kept["dispatched"] == ids[1:]
    # A person who asks for it gets them all matched again.
    assert (await job_manager._matching.rematch_conflict(job_id, "S01E09"))["dispatched"] == ids


@pytest.mark.asyncio
async def test_a_title_filed_during_its_split_does_not_hold_the_job(tmp_path, monkeypatch, quiet):
    running, go_on = threading.Event(), threading.Event()
    _fake_split(monkeypatch, meanwhile=lambda: (running.set(), go_on.wait(10)))
    done = AsyncMock()
    monkeypatch.setattr(job_manager._finalization, "check_job_completion", done)
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    await job_manager.split_title(job_id, title_id, [4, 7])
    assert await asyncio.to_thread(running.wait, 10)
    async with _unit_session_factory() as session:
        (await session.get(DiscTitle, title_id)).state = TitleState.COMPLETED
        await session.commit()
    go_on.set()
    await _settled(title_id)
    done.assert_awaited_once()
    assert len((await _rows(job_id))[1]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "state"),
    [
        (ContentType.MOVIE, JobState.ORGANIZING),
        (ContentType.MOVIE, JobState.REVIEW_NEEDED),
        (ContentType.MOVIE, JobState.MATCHING),
        (ContentType.TV, JobState.ORGANIZING),
        (ContentType.TV, JobState.RIPPING),
    ],
)
async def test_a_job_filed_during_a_split_is_left_alone(
    tmp_path, monkeypatch, quiet, content_type, state
):
    running, go_on = threading.Event(), threading.Event()
    _fake_split(monkeypatch, meanwhile=lambda: (running.set(), go_on.wait(10)))
    done = AsyncMock()
    monkeypatch.setattr(job_manager._finalization, "check_job_completion", done)
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    await job_manager.split_title(job_id, title_id, [4, 7])
    assert await asyncio.to_thread(running.wait, 10)
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
        job.content_type, job.state = content_type, state
        (await session.get(DiscTitle, title_id)).state = TitleState.MATCHED
        await session.commit()
    go_on.set()
    await _settled(title_id)
    done.assert_not_awaited()
    job, rows = await _rows(job_id)
    assert job.state == state
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_a_long_title_matched_as_an_extra_is_split(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    extra = {"state": TitleState.MATCHED, "matched_episode": "extra", "is_extra": True}
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch, **extra, match_confidence=1.0)
    await job_manager.split_title(job_id, title_id, [4, 7])
    await _settled(title_id)
    assert [r.matched_episode for r in (await _rows(job_id))[1]] == ["S01E01", "S01E02", "S01E03"]


@pytest.mark.asyncio
@pytest.mark.parametrize("drive", ["import", "staging"])
async def test_a_file_in_a_persons_own_folder_is_not_split(tmp_path, monkeypatch, quiet, drive):
    _fake_split(monkeypatch)
    mine = tmp_path / "staging-old" / "X_t00.mkv"  # beside the staging folder, not in it
    mine.parent.mkdir()
    mine.write_bytes(b"mine")
    job_id, title_id = await _whole_in_review(
        tmp_path, monkeypatch, staging="staging", output_filename=str(mine)
    )
    async with _unit_session_factory() as session:
        (await session.get(DiscJob, job_id)).drive_id = drive
        await session.commit()
    with pytest.raises(ValueError, match="staging folder"):
        await job_manager.split_title(job_id, title_id, [4, 7])
    assert mine.read_bytes() == b"mine"


@pytest.mark.asyncio
async def test_a_title_whose_skipped_match_still_runs_is_not_split(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    live = [True]
    monkeypatch.setattr(job_manager._matching, "has_live_match", lambda _: live[0])
    with pytest.raises(ValueError, match="being matched"):
        await job_manager.split_title(job_id, title_id, [4, 7])
    assert (await _rows(job_id))[1][0].state == TitleState.REVIEW
    live[0] = False
    await job_manager.split_title(job_id, title_id, [4, 7])
    await _settled(title_id)
    assert len((await _rows(job_id))[1]) == 3


@pytest.mark.asyncio
async def test_a_title_being_split_is_not_split_twice(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    first = asyncio.create_task(job_manager.split_title(job_id, title_id, [4, 7]))
    await asyncio.sleep(0)
    with pytest.raises(ValueError, match="being matched"):
        await job_manager.split_title(job_id, title_id, [4, 7])
    await first
    await _settled(title_id)
    assert len((await _rows(job_id))[1]) == 3


@pytest.mark.asyncio
async def test_a_failed_chosen_split_says_so_and_can_be_repeated(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch, error="disk full")
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    await job_manager.split_title(job_id, title_id, [4, 12])
    await _settled(title_id)
    job, rows = await _rows(job_id)
    assert (job.state, rows[0].state) == (JobState.REVIEW_NEEDED, TitleState.REVIEW)
    assert "disk full" in json.loads(rows[0].match_details)["reason"]
    assert (tmp_path / "X_t00.mkv").exists()

    _fake_split(monkeypatch)
    await job_manager.split_title(job_id, title_id, [4, 7])
    await _settled(title_id)
    assert len((await _rows(job_id))[1]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("starts_at", [[], [1, 4], [0], [-2], [7, 4], [4, 4]])
async def test_chosen_chapters_must_be_in_order(tmp_path, monkeypatch, quiet, starts_at):
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="in order"):
        await job_manager.split_title(job_id, title_id, starts_at)
    assert (await _rows(job_id))[1][0].state == TitleState.REVIEW


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "job_state", "reason"),
    [
        ({"state": TitleState.COMPLETED}, None, "waiting in review"),
        ({}, JobState.MATCHING, "waiting in review"),
        ({}, None, "no chapter 13: this title has 12"),
        ({"output_filename": None}, None, "missing"),
        ({"output_filename": "/nowhere/X_t00.mkv"}, None, "missing"),
    ],
)
async def test_a_title_that_cannot_be_split_now_is_left_alone(
    tmp_path, monkeypatch, quiet, fields, job_state, reason
):
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch, **fields)
    if job_state:
        async with _unit_session_factory() as session:
            (await session.get(DiscJob, job_id)).state = job_state
            await session.commit()
    before = [r.model_dump() for r in (await _rows(job_id))[1]]
    with pytest.raises(ValueError, match=reason):
        await job_manager.split_title(job_id, title_id, [4, 13])
    assert [r.model_dump() for r in (await _rows(job_id))[1]] == before
    assert title_id not in job_manager._inflight_match_dispatch
    assert title_id not in job_manager._splitting


@pytest.mark.asyncio
async def test_matching_again_while_the_chapters_are_checked_wins(tmp_path, monkeypatch, quiet):
    _fake_split(monkeypatch)
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)

    async def meanwhile(_):
        await job_manager.rerun_matching(job_id)

    monkeypatch.setattr(job_manager._prewarmer, "cancel_and_wait", meanwhile)
    with pytest.raises(ValueError, match="waiting in review"):
        await job_manager.split_title(job_id, title_id, [4, 7])
    await asyncio.sleep(0)
    quiet.assert_awaited_once()  # the title is matched, not left queued for nobody
    assert title_id not in job_manager._splitting


@pytest.mark.asyncio
async def test_matching_again_during_a_chosen_split_leaves_it_alone(tmp_path, monkeypatch, quiet):
    running, go_on = threading.Event(), threading.Event()
    _fake_split(monkeypatch, meanwhile=lambda: (running.set(), go_on.wait(10)))
    # Too short for Engram to split by itself.
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch, duration_seconds=2900)
    await job_manager.split_title(job_id, title_id, [4, 7])
    assert await asyncio.to_thread(running.wait, 10)
    await job_manager.rerun_matching(job_id)
    await asyncio.sleep(0)
    go_on.set()
    await _settled(title_id)
    quiet.assert_not_awaited()
    assert len((await _rows(job_id))[1]) == 3


@pytest.mark.asyncio
async def test_the_split_route(tmp_path, monkeypatch, quiet):
    job_id, title_id = await _whole_in_review(tmp_path, monkeypatch)
    asked = AsyncMock()
    monkeypatch.setattr(job_manager, "split_title", asked)
    url = f"/api/jobs/{job_id}/titles/{title_id}/split"

    async def session():
        async with _unit_session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post(url, json={"starts_at": [4, 7]})).status_code == 200
            asked.assert_awaited_once_with(job_id, title_id, [4, 7])
            assert (await client.post(url, json={"starts_at": []})).status_code == 422
            missing = url.replace(f"titles/{title_id}", "titles/99999")
            assert (await client.post(missing, json={"starts_at": [4]})).status_code == 404
            asked.side_effect = ValueError("not now")
            refused = await client.post(url, json={"starts_at": [4]})
            assert (refused.status_code, refused.json()["detail"]) == (400, "not now")
    finally:
        app.dependency_overrides.pop(get_session, None)
