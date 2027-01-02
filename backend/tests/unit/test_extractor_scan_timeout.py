"""A slow disc scan is stopped for lack of progress, not for taking long (#1031).

A made-on-demand DVD-R failed with "Disc scan timed out after 10 minutes" while
MakeMKV could open and rip it. The scan had a flat 600 s limit, threw away what
MakeMKV had printed, and blamed encryption or damage without evidence.

These run a real child process standing in for makemkvcon, because what is under
test is pipe reading and process cleanup.
"""

import asyncio
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.extractor import MakeMKVExtractor, ScanTimeoutError, _build_scan_command
from app.models import JobState
from tests.unit.test_identify_rip_first_gates import (
    _bare_coord,
    _make_analysis,
    _reload_job,
    _seed_identifying_job,
    gate_env,  # noqa: F401 (pytest fixture)
)

OPENING = """
import time
def say(line):
    print(line, flush=True)
say('MSG:1005,0,1,"MakeMKV v1.18.3 linux(x64-release) started","%1 started","x"')
say('PRGC:3100,0,"Processing title sets"')
say('MSG:3007,0,0,"Using direct disc access mode","Using direct disc access mode"')
"""
SILENT = OPENING + "time.sleep(60)\n"
# The bar stops moving but MakeMKV keeps repeating it.
REPEATING = OPENING + "while True:\n    say('PRGV:100,0,65536')\n    time.sleep(0.1)\n"
ENDLESS = (
    OPENING + "n = 0\nwhile True:\n    n += 1\n    say(f'PRGV:{n},0,65536')\n    time.sleep(0.1)\n"
)
# Runs past STALL in total, never silent for as long as STALL.
SLOW_BUT_MOVING = (
    OPENING
    + "for n in range(1, 21):\n    say(f'PRGV:{n},0,65536')\n    time.sleep(0.2)\n"
    + "say('TCOUNT:1')\nsay('CINFO:2,0,\"SLOW DISC\"')\n"
    + "say('TINFO:0,9,0,\"0:42:00\"')\n"
)
STALL = 3.0  # long enough for a loaded machine to start the child


@pytest.fixture
def spawned(monkeypatch):
    """Record every process the scan starts, so a test can prove none is left."""
    procs: list[subprocess.Popen] = []
    real = subprocess.Popen

    def popen(*args, **kwargs):
        proc = real(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr("app.core.extractor.subprocess.Popen", popen)
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()


def _extractor(stall: float = STALL) -> MakeMKVExtractor:
    return MakeMKVExtractor(Path("makemkvcon"), min_title_length=120, scan_stall_timeout=stall)


def _child(script: str):
    return patch(
        "app.core.extractor._build_scan_command",
        return_value=[sys.executable, "-c", textwrap.dedent(script)],
    )


def _scan(ext: MakeMKVExtractor, script: str, **kwargs):
    with _child(script):
        return asyncio.run(ext.scan_disc("dev:/dev/sr0", **kwargs))


def test_scan_asks_makemkv_for_progress():
    # Without it `info` prints only MSG lines, which can be minutes apart.
    cmd = _build_scan_command("mmk", "dev:/dev/sr0")
    assert "--progress=-same" in cmd[: cmd.index("info")]


def test_progressing_scan_outlives_the_stall_limit(tmp_path, spawned):
    ext = _extractor()
    beats: list[int] = []
    ext.on_scan_activity = beats.append
    started = time.monotonic()
    titles, name = _scan(ext, SLOW_BUT_MOVING, log_dir=tmp_path, job_id=7)
    assert time.monotonic() - started > STALL
    assert (len(titles), name) == (1, "SLOW DISC")
    # The watchdog fails IDENTIFYING after the same number of seconds, so a scan
    # that keeps going has to keep the job's clock fresh.
    assert set(beats) == {7}
    assert len(beats) >= 20
    # This file is submitted to TheDiscDB: progress lines stay out of it.
    log = (tmp_path / "scan.log").read_text(encoding="utf-8")
    assert "TCOUNT:1" in log
    assert "PRG" not in log


@pytest.mark.parametrize("script", [SILENT, REPEATING], ids=["silent", "repeating"])
def test_stalled_scan_is_stopped_and_its_output_kept(script, tmp_path, spawned):
    ext = _extractor()
    beats: list[int] = []
    ext.on_scan_activity = beats.append
    with pytest.raises(ScanTimeoutError) as exc:
        _scan(ext, script, log_dir=tmp_path, job_id=7)
    assert len(beats) < 10  # a repeated bar must not pass for progress
    assert not ext._get_source_lock("dev:/dev/sr0").locked()

    message = str(exc.value)
    assert "no progress for 3 seconds" in message
    assert "Processing title sets" in message
    assert "scan.log" in message
    assert "encrypted" not in message and "damaged" not in message
    assert "—" not in message

    log = (tmp_path / "scan.log").read_text(encoding="utf-8")
    assert "# argv: " in log
    assert "Using direct disc access mode" in log
    assert "Processing title sets" in log

    assert spawned[0].poll() is not None
    assert ext._processes == {}


def test_scan_that_never_finishes_hits_the_overall_cap(tmp_path, spawned, monkeypatch):
    monkeypatch.setattr("app.core.extractor.SCAN_MAX_SECONDS", 4.0)
    with pytest.raises(ScanTimeoutError) as exc:
        _scan(_extractor(), ENDLESS, log_dir=tmp_path)
    assert "had not finished after 4 seconds" in str(exc.value)
    assert "no progress" not in str(exc.value)
    # The last reading shows how far it got.
    assert "last progress: PRGV:" in (tmp_path / "scan.log").read_text(encoding="utf-8")
    assert spawned[0].poll() is not None


def test_cancel_during_a_scan_returns_empty_and_leaves_no_process(spawned):
    ext = _extractor(stall=30)

    async def run():
        task = asyncio.create_task(ext.scan_disc("dev:/dev/sr0", job_id=7))
        while 7 not in ext._processes:
            await asyncio.sleep(0.02)
        ext.cancel(7)
        return await asyncio.wait_for(task, 15)

    with _child(SILENT):
        assert asyncio.run(run()) == ([], "")
    assert spawned[0].poll() is not None


def _scan_with_a_late_line(job_id: int) -> tuple[list[int], int]:
    """Stall a scan whose pipe yields one more line after the scan was stopped.

    That happens when a wrapper's child still holds the pipe. Returns the jobs
    reported as active, and how many of those reports came before the stop.
    """
    stopped, drained = threading.Event(), threading.Event()

    def stdout():
        yield "PRGV:1,0,65536\n"
        stopped.wait(10)
        yield "PRGV:2,0,65536\n"
        drained.set()

    def still_running(timeout):
        time.sleep(0.01)
        raise subprocess.TimeoutExpired("makemkvcon", timeout)

    ext = _extractor(stall=0.2)
    beats: list[int] = []
    ext.on_scan_activity = beats.append
    with patch("app.core.extractor.subprocess.Popen") as popen:
        popen.return_value.stdout = stdout()
        popen.return_value.wait.side_effect = still_running
        with pytest.raises(ScanTimeoutError):
            asyncio.run(ext.scan_disc("dev:/dev/sr0", job_id=job_id))
    before = len(beats)
    stopped.set()
    assert drained.wait(10)
    return beats, before


def test_late_output_of_a_stopped_scan_is_not_activity():
    # The job has failed by then: it would bring back the clock entry that the
    # transition to FAILED removed, and nothing would remove it again.
    beats, before = _scan_with_a_late_line(job_id=7)
    assert before > 0
    assert len(beats) == before


def test_scan_without_a_job_reports_no_activity():
    assert _scan_with_a_late_line(job_id=0) == ([], 0)


async def test_watchdog_lets_the_scan_report_its_own_stall(monkeypatch):
    # Both use the same limit. If the watchdog won the tie, the job would fail
    # with a vaguer reason and the scan's output would be lost.
    from types import SimpleNamespace

    from app.services.job_manager import SCAN_STALL_GRACE_SECONDS, job_manager

    advance = AsyncMock()
    monkeypatch.setattr(job_manager, "reconcile_and_advance", advance)
    monkeypatch.setattr(job_manager, "_last_activity", {7: 1000.0})
    monkeypatch.setattr(job_manager, "_activity_state", {})
    job = SimpleNamespace(id=7, state=JobState.IDENTIFYING)
    config = SimpleNamespace(
        timeout_identifying_seconds=600,
        timeout_backing_up_seconds=0,
        timeout_ripping_seconds=0,
        timeout_matching_seconds=0,
        timeout_organizing_seconds=0,
    )
    await job_manager._watchdog_check_job(job, config, 1600.5)
    advance.assert_not_awaited()
    await job_manager._watchdog_check_job(job, config, 1600.0 + SCAN_STALL_GRACE_SECONDS)
    advance.assert_awaited_once()


def test_job_manager_feeds_scan_activity_to_the_watchdog():
    from app.services.job_manager import job_manager

    assert job_manager._extractor.on_scan_activity == job_manager._note_activity


def test_stall_limit_is_the_identifying_timeout_setting(monkeypatch):
    from types import SimpleNamespace

    import app.services.config_service as config_service

    ext = MakeMKVExtractor(Path("makemkvcon"))
    monkeypatch.setattr(
        config_service,
        "get_config_sync",
        lambda: SimpleNamespace(timeout_identifying_seconds=900),
    )
    assert ext.scan_stall_timeout == 900


@pytest.mark.unit
async def test_identify_reports_the_timeout_in_its_own_words(gate_env):  # noqa: F811
    job_id = await _seed_identifying_job("LAW_AND_ORDER_SVU_S24_D1")
    coord = _bare_coord(_make_analysis(None, None), [], "LAW_AND_ORDER_SVU_S24_D1")
    timeout = ScanTimeoutError("Disc scan stopped: no progress for 10 minutes.")
    coord._extractor.scan_disc = AsyncMock(side_effect=timeout)

    await coord.identify_disc(job_id)

    job = await _reload_job(job_id)
    assert job.state == JobState.FAILED
    assert job.error_message == str(timeout)
