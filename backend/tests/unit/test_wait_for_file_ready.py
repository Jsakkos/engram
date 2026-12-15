"""Unit tests for MatchingCoordinator._wait_for_file_ready truncation handling.

A rip aborted by an uncorrectable disc read error leaves a stable file far below
the scanned size estimate. The waiter must recognize that as a truncated rip and
bail out quickly (FileWaitResult.TRUNCATED) instead of spinning to the
size-proportional timeout (which wedged job #99 / Breaking Bad S2 t02 for ~4.3h).
"""

import asyncio
import builtins
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.websocket import manager as ws_manager
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services import matching_coordinator as mc
from app.services.job_state_machine import JobStateMachine
from app.services.matching_coordinator import FileWaitResult, MatchingCoordinator
from tests.unit.conftest import _unit_session_factory

# The real probe, captured before the autouse stub below replaces it.
_real_probe = mc._probe_timestamp_near


@pytest.fixture(autouse=True)
def _no_duration_probe(monkeypatch):
    """Default: ffprobe has no answer, so the size heuristics decide alone."""
    monkeypatch.setattr(mc, "_probe_timestamp_near", lambda _path, _seek: None)


def _make_coord() -> MatchingCoordinator:
    broadcaster = MagicMock()
    return MatchingCoordinator(broadcaster, JobStateMachine(broadcaster))


def _patch_config(monkeypatch, *, poll=0.01, stable=2, timeout=5.0):
    monkeypatch.setattr(
        "app.services.config_service.get_config",
        AsyncMock(
            return_value=SimpleNamespace(
                ripping_file_poll_interval=poll,
                ripping_stability_checks=stable,
                ripping_file_ready_timeout=timeout,
            )
        ),
    )


async def _seed_title(expected_bytes: int) -> int:
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="F:",
            volume_label="SHOW_S2D1",
            content_type=ContentType.TV,
            state=JobState.MATCHING,
            detected_title="Some Show",
            detected_season=2,
            disc_number=1,
            staging_path="/tmp/staging",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        title = DiscTitle(
            job_id=job.id,
            title_index=2,
            duration_seconds=2819,
            file_size_bytes=expected_bytes,
            state=TitleState.QUEUED,
        )
        session.add(title)
        await session.commit()
        await session.refresh(title)
        return title.id


@pytest.mark.asyncio
async def test_ready_when_file_matches_expected(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    _patch_config(monkeypatch)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x" * 1000)  # 100% of expected
    coord = _make_coord()
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0)
    assert result == FileWaitResult.READY


@pytest.mark.asyncio
async def test_truncated_when_stable_far_below_expected(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.05)
    _patch_config(monkeypatch)
    # The t02 case, scaled: expected ~8.2 GB, real file tiny → ratio ~0.
    title_id = await _seed_title(expected_bytes=8_200_000_000)
    f = tmp_path / "t02.mkv"
    f.write_bytes(b"x" * 1000)
    coord = _make_coord()
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0)
    assert result == FileWaitResult.TRUNCATED


@pytest.mark.asyncio
async def test_full_length_file_far_below_scan_size_is_ready_without_grace(tmp_path, monkeypatch):
    """#912: a Blu-ray title's scan size is its m2ts, padding and all.

    Bluey's 440s episodes scan at ~1.84 GB and remux to ~880 MB, so every
    complete rip sat at ~48% of "expected", waited out the 90s grace, and was
    routed to review as an incomplete rip without ever being matched. A file
    that plays its scanned length is complete whatever its size.
    """
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    # Keep the production grace: the verdict must not wait it out.
    assert mc.TRUNCATED_STABLE_GRACE_SECONDS >= 60
    _patch_config(monkeypatch)
    title_id = await _seed_title(expected_bytes=1_000)  # scanned 2819s
    f = tmp_path / "t01.mkv"
    f.write_bytes(b"x" * 480)  # 48% of the scan size
    probed: list[tuple[Path, float]] = []

    def _probe(path, seek):
        probed.append((path, seek))
        return 2600.0  # media found near the end

    monkeypatch.setattr(mc, "_probe_timestamp_near", _probe)
    coord = _make_coord()
    result = await asyncio.wait_for(
        coord._wait_for_file_ready(f, title_id, job_id=1, timeout=30.0), timeout=5.0
    )
    assert result == FileWaitResult.READY
    assert len(probed) == 1
    assert probed[0][0] == f
    assert probed[0][1] == pytest.approx(2819 * mc.PROBE_SEEK_RATIO)


@pytest.mark.asyncio
async def test_short_file_far_below_scan_size_is_still_truncated(tmp_path, monkeypatch):
    """The #366 abort: the file stops early, so the seek lands far short."""
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.05)
    _patch_config(monkeypatch)
    title_id = await _seed_title(expected_bytes=1_000)  # scanned 2819s
    f = tmp_path / "t02.mkv"
    f.write_bytes(b"x" * 120)
    monkeypatch.setattr(mc, "_probe_timestamp_near", lambda _path, _seek: 340.0)
    coord = _make_coord()
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0)
    assert result == FileWaitResult.TRUNCATED


def _ffmpeg_or_skip() -> str:
    import shutil

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not installed")
    return ffmpeg


def test_probe_reads_packets_not_the_header_duration(tmp_path):
    """A file cut off part-way still claims its full length in the header.

    ffprobe's format=duration reports 60s for both files below; only reading
    real packets near the end tells the complete one from the cut one.
    """
    import subprocess

    ffmpeg = _ffmpeg_or_skip()
    full = tmp_path / "full.mkv"
    subprocess.run(
        [
            ffmpeg, "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=60:size=160x120:rate=24",
            "-f", "lavfi", "-i", "sine=duration=60",
            "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-g", "24",
            "-c:a", "aac", str(full),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip
    data = full.read_bytes()
    cut = tmp_path / "cut.mkv"
    cut.write_bytes(data[: len(data) * 4 // 10])

    seek = 60 * mc.PROBE_SEEK_RATIO
    reached_full = _real_probe(full, seek)
    reached_cut = _real_probe(cut, seek)
    assert reached_full is not None and reached_full >= 60 * mc.COMPLETE_DURATION_RATIO
    assert reached_cut is None or reached_cut < 60 * mc.COMPLETE_DURATION_RATIO


def test_probe_has_no_answer_for_a_non_media_file(tmp_path):
    _ffmpeg_or_skip()
    junk = tmp_path / "junk.mkv"
    junk.write_bytes(b"x" * 1000)
    assert _real_probe(junk, 10.0) is None


@pytest.mark.asyncio
async def test_ready_after_grace_when_modestly_undersized(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.05)
    _patch_config(monkeypatch)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x" * 600)  # 60% — smaller than projected but NOT truncated
    coord = _make_coord()
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0)
    assert result == FileWaitResult.READY


@pytest.mark.asyncio
async def test_timeout_when_file_never_appears(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    _patch_config(monkeypatch, timeout=0.05)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "missing.mkv"  # never created
    coord = _make_coord()
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=0.05)
    assert result == FileWaitResult.TIMEOUT


@pytest.mark.asyncio
async def test_wait_broadcasts_queued_not_ripping(tmp_path, monkeypatch):
    spy = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast_title_update", spy)
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.05)
    _patch_config(monkeypatch)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x" * 600)  # undersized → loops a few times before grace
    coord = _make_coord()
    await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0)
    states = [c.args[2] for c in spy.call_args_list if len(c.args) > 2]
    assert states, "expected at least one title broadcast during the wait"
    assert TitleState.RIPPING.value not in states
    assert TitleState.QUEUED.value in states


@pytest.mark.asyncio
async def test_growing_file_is_never_truncated(tmp_path, monkeypatch):
    """A file still being written (size growing) must never be judged TRUNCATED."""
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    # Large grace window so transient scheduling jitter can't accumulate enough
    # stable polls to trip truncation while the file is still growing.
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.2)
    _patch_config(monkeypatch, poll=0.01, stable=2, timeout=2.0)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "growing.mkv"
    f.write_bytes(b"x" * 100)

    async def _grow():
        for size in range(200, 1001, 100):  # 200..1000 bytes
            await asyncio.sleep(0.02)
            f.write_bytes(b"x" * size)

    coord = _make_coord()
    _, result = await asyncio.gather(
        _grow(),
        coord._wait_for_file_ready(f, title_id, job_id=1, timeout=2.0),
    )
    assert result == FileWaitResult.READY
    assert result != FileWaitResult.TRUNCATED


@pytest.mark.asyncio
async def test_truncated_detected_after_slow_intermittent_growth(tmp_path, monkeypatch):
    """Grace window fires from last-write time, not from consecutive stable polls.

    Simulates MakeMKV writing intermittently (retry pause → resume → pause → stop).
    A single growth event resets last_growth_time but must not restart the full
    grace window in a way that prevents detection once writing truly stops.
    """
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.15)
    _patch_config(monkeypatch, poll=0.01, stable=2)
    title_id = await _seed_title(expected_bytes=8_200_000_000)
    f = tmp_path / "t04.mkv"
    f.write_bytes(b"x" * 1000)

    # One additional write after 0.05 s — mimics MakeMKV resuming after a retry
    # then stopping again. The grace window (0.15 s) should fire ~0.15 s after
    # this last write, not after 0.15 s of *consecutive* stability (which would
    # also have been broken if the write came while stable_count was accumulating).
    async def _write_more() -> None:
        await asyncio.sleep(0.05)
        f.write_bytes(b"x" * 2000)

    coord = _make_coord()
    # Two valid paths: _write_more normally fires at 0.05 s, before the 0.15 s
    # grace window, exercising the growth-then-stable sequence. If the scheduler
    # delays it past the grace window the test still passes (TRUNCATED from the
    # initial 1000-byte file) — the timing ratios are generous enough in practice.
    _, result = await asyncio.gather(
        _write_more(),
        coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0),
    )
    assert result == FileWaitResult.TRUNCATED


@pytest.mark.asyncio
async def test_grace_window_survives_transient_file_lock(tmp_path, monkeypatch):
    """A transient file lock during the slow-path decision must not reset the grace window.

    The old code reset stable_count = 0 when _readable() returned False, restarting
    the 90-second window even though the file had stopped growing. The fix removes that
    reset; this test confirms a single locked poll still yields TRUNCATED.
    """
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.10)
    _patch_config(monkeypatch, poll=0.01, stable=2)
    title_id = await _seed_title(expected_bytes=8_200_000_000)
    f = tmp_path / "t04.mkv"
    f.write_bytes(b"x" * 1000)  # tiny vs expected → TRUNCATED once unlocked

    call_count = 0
    original_open = builtins.open

    def _maybe_locked(path, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:  # first _readable() attempt: simulate Windows file lock
            raise PermissionError("file locked")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _maybe_locked)
    coord = _make_coord()
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0)
    assert result == FileWaitResult.TRUNCATED  # lock cleared → still TRUNCATED, not TIMEOUT


async def _seed_queued_title() -> tuple[int, int]:
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="F:",
            volume_label="SHOW_S2D1",
            content_type=ContentType.TV,
            state=JobState.MATCHING,
            detected_title="Some Show",
            detected_season=2,
            disc_number=1,
            staging_path="/tmp/staging",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        title = DiscTitle(
            job_id=job.id,
            title_index=2,
            duration_seconds=2819,
            file_size_bytes=8_200_000_000,
            state=TitleState.QUEUED,
        )
        session.add(title)
        await session.commit()
        await session.refresh(title)
        return job.id, title.id


async def _reload_title(title_id: int) -> DiscTitle:
    async with _unit_session_factory() as session:
        return await session.get(DiscTitle, title_id)


@pytest.mark.asyncio
async def test_truncated_result_routes_title_to_review(monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    job_id, title_id = await _seed_queued_title()
    coord = _make_coord()
    coord._check_job_completion = AsyncMock()
    handled = await coord._handle_file_wait_result(
        FileWaitResult.TRUNCATED, job_id, title_id, Path("t02.mkv")
    )
    assert handled is True
    title = await _reload_title(title_id)
    assert title.state == TitleState.REVIEW
    assert "Incomplete rip" in (title.match_details or "")
    coord._check_job_completion.assert_awaited()


@pytest.mark.asyncio
async def test_timeout_result_fails_title(monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    job_id, title_id = await _seed_queued_title()
    coord = _make_coord()
    coord._check_job_completion = AsyncMock()
    handled = await coord._handle_file_wait_result(
        FileWaitResult.TIMEOUT, job_id, title_id, Path("t02.mkv")
    )
    assert handled is True
    title = await _reload_title(title_id)
    assert title.state == TitleState.FAILED
    assert title.match_details is None  # TIMEOUT leaves match_details unset (unlike TRUNCATED)
    coord._check_job_completion.assert_awaited()


@pytest.mark.asyncio
async def test_ready_result_proceeds(monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    job_id, title_id = await _seed_queued_title()
    coord = _make_coord()
    coord._check_job_completion = AsyncMock()
    handled = await coord._handle_file_wait_result(
        FileWaitResult.READY, job_id, title_id, Path("t02.mkv")
    )
    assert handled is False
    title = await _reload_title(title_id)
    assert title.state == TitleState.QUEUED  # untouched — caller proceeds to match


@pytest.mark.asyncio
async def test_legacy_truthy_result_proceeds(monkeypatch):
    # Existing integration tests patch _wait_for_file_ready to return True;
    # the dispatcher must treat any non-TRUNCATED/non-TIMEOUT value as "proceed".
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    job_id, title_id = await _seed_queued_title()
    coord = _make_coord()
    coord._check_job_completion = AsyncMock()
    handled = await coord._handle_file_wait_result(True, job_id, title_id, Path("t02.mkv"))
    assert handled is False


@pytest.mark.asyncio
async def test_rip_complete_file_is_ready_without_polling(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    _patch_config(monkeypatch, poll=30.0, stable=3)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x" * 1000)
    coord = _make_coord()
    coord.note_rip_output_complete(1, f)
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=1.0)
    assert result == FileWaitResult.READY


@pytest.mark.asyncio
async def test_second_wait_on_an_unchanged_file_is_immediate(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    _patch_config(monkeypatch)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x" * 1000)
    coord = _make_coord()
    assert await coord._wait_for_file_ready(f, title_id, job_id=1) == FileWaitResult.READY

    _patch_config(monkeypatch, poll=30.0, stable=3)
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=1.0)
    assert result == FileWaitResult.READY


@pytest.mark.asyncio
async def test_rewritten_file_is_polled_again(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    _patch_config(monkeypatch, poll=0.01, stable=1000)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x" * 1000)
    coord = _make_coord()
    coord.note_rip_output_complete(1, f)
    f.write_bytes(b"x" * 900)
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=0.05)
    assert result == FileWaitResult.TIMEOUT


@pytest.mark.asyncio
async def test_rip_complete_but_truncated_file_is_still_caught(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(mc, "TRUNCATED_STABLE_GRACE_SECONDS", 0.05)
    _patch_config(monkeypatch)
    title_id = await _seed_title(expected_bytes=1000)
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x" * 100)
    coord = _make_coord()
    coord.note_rip_output_complete(1, f)
    result = await coord._wait_for_file_ready(f, title_id, job_id=1, timeout=5.0)
    assert result == FileWaitResult.TRUNCATED


@pytest.mark.asyncio
async def test_clear_job_caches_forgets_settled_files(tmp_path):
    f = tmp_path / "t.mkv"
    f.write_bytes(b"x")
    coord = _make_coord()
    coord.note_rip_output_complete(7, f)
    await coord.clear_job_caches(7, None)
    assert coord._settled_file_state(7, f) is None
