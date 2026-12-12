"""Tests for stuck-job recovery, force-advance, per-track skip, and match attribution.

Covers the four fixes:
- Issue 1: reconcile_stuck_titles recovers titles orphaned in PENDING/RIPPING.
- Issue 2: a no-match title goes to REVIEW with match_source unset (not "engram").
- Issue 3/4: reconcile_and_advance / skip_title drive a stuck job to a resting state.

The unit-test conftest (isolate_database) patches ``async_session`` per module to an
in-memory SQLite DB. To share that DB, these helpers reach ``async_session`` through
the module object (``db.async_session``) so the monkeypatch is honored at call time.
Scenarios are built so finalization never organizes into the real library — stuck or
unmatched titles route to REVIEW, holding the job in REVIEW_NEEDED.
"""

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.database as db
from app.models import AppConfig, DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.job_manager import job_manager


async def _make_job(
    staging: Path,
    *,
    content_type: ContentType = ContentType.TV,
    state: JobState = JobState.MATCHING,
    identity_prompt_json: str | None = None,
) -> int:
    async with db.async_session() as session:
        job = DiscJob(
            drive_id="Z:",
            volume_label="TEST_DISC",
            content_type=content_type,
            state=state,
            staging_path=str(staging),
            identity_prompt_json=identity_prompt_json,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job.id


async def _add_title(
    job_id: int,
    index: int,
    state: TitleState,
    *,
    output: str | None = None,
    output_index: int | None = None,
    matched_episode: str | None = None,
    selected: bool = True,
) -> int:
    async with db.async_session() as session:
        t = DiscTitle(
            job_id=job_id,
            title_index=index,
            output_index=output_index,
            duration_seconds=2700,
            state=state,
            is_selected=selected,
            output_filename=output,
            matched_episode=matched_episode,
        )
        session.add(t)
        await session.commit()
        await session.refresh(t)
        return t.id


async def _title(title_id: int) -> DiscTitle:
    async with db.async_session() as session:
        return await session.get(DiscTitle, title_id)


async def _job(job_id: int) -> DiscJob:
    async with db.async_session() as session:
        return await session.get(DiscJob, job_id)


# --- Issue 1: reconcile_stuck_titles ---------------------------------------


@pytest.mark.asyncio
async def test_reconcile_stuck_no_file_fails(tmp_path):
    job_id = await _make_job(tmp_path, state=JobState.RIPPING)
    tid = await _add_title(job_id, 0, TitleState.RIPPING)  # no file anywhere

    await job_manager.reconcile_stuck_titles(job_id)

    assert (await _title(tid)).state == TitleState.FAILED


@pytest.mark.asyncio
async def test_reconcile_stuck_movie_with_file_matched(tmp_path):
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.MOVIE, state=JobState.RIPPING)
    tid = await _add_title(job_id, 0, TitleState.RIPPING, output=str(f))

    await job_manager.reconcile_stuck_titles(job_id)

    t = await _title(tid)
    assert t.state == TitleState.MATCHED
    assert t.output_filename == str(f)


@pytest.mark.asyncio
async def test_reconcile_stuck_finds_file_via_output_index_when_numbering_offset(tmp_path):
    """Issue #517: disc has no "t00" — MakeMKV's native numbering starts at 1.

    Title scan-index 0 has output_index=1 (its suggested filename was
    "..._t01.mkv"). No output_filename was ever recorded (simulating the
    orphaned-last-title case reconcile_stuck_titles exists to catch) — the
    only way to find the ripped file is the glob fallback in _find_title_file,
    which must consult output_index, not title_index.
    """
    f = tmp_path / "disc_t01.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.MOVIE, state=JobState.RIPPING)
    tid = await _add_title(job_id, 0, TitleState.RIPPING, output_index=1)

    await job_manager.reconcile_stuck_titles(job_id)

    t = await _title(tid)
    assert t.state == TitleState.MATCHED
    assert t.output_filename == str(f)


@pytest.mark.asyncio
async def test_reconcile_stuck_tv_with_file_queues_match(tmp_path, monkeypatch):
    f = tmp_path / "disc_t03.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.RIPPING)
    tid = await _add_title(job_id, 3, TitleState.RIPPING, output=str(f))

    called = {}

    async def fake_match(jid, title_id, path):
        called["match"] = (jid, title_id, str(path))

    monkeypatch.setattr(job_manager._matching, "match_single_file", fake_match)
    monkeypatch.setattr(job_manager._matching, "on_match_task_done", lambda *a, **k: None)

    await job_manager.reconcile_stuck_titles(job_id)
    await asyncio.sleep(0.05)  # let the queued match task run

    # Enqueued for matching → QUEUED (the match coroutine is monkeypatched to a
    # no-op, so the post-semaphore QUEUED→MATCHING flip never runs here).
    assert (await _title(tid)).state == TitleState.QUEUED
    assert called.get("match") == (job_id, tid, str(f))


_IDENTITY_PROMPT = '{"kind": "name", "reason": "Disc label unreadable"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", [ContentType.TV, ContentType.MOVIE])
async def test_reconcile_stuck_identity_pending_parks_queued(tmp_path, monkeypatch, content_type):
    """Identity gate (walk-away Phase B): with an unanswered identity prompt, a
    recovered orphaned title parks in QUEUED — no matching dispatch, and no
    non-TV fall-through to MATCHED (that would mark it matched with no
    identity). dispatch_pending_matches releases it after the answer."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(
        tmp_path,
        content_type=content_type,
        state=JobState.RIPPING,
        identity_prompt_json=_IDENTITY_PROMPT,
    )
    tid = await _add_title(job_id, 0, TitleState.RIPPING, output=str(f))

    from unittest.mock import AsyncMock

    dispatch = AsyncMock()
    monkeypatch.setattr(job_manager._matching, "match_single_file", dispatch)
    monkeypatch.setattr(job_manager._matching, "on_match_task_done", lambda *a, **k: None)

    await job_manager.reconcile_stuck_titles(job_id)
    await asyncio.sleep(0.05)

    assert (await _title(tid)).state == TitleState.QUEUED
    dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_stuck_season_prompt_dispatches_normally(tmp_path, monkeypatch):
    """kind=season is a non-blocking shortcut CTA (B2): identity is confirmed,
    so a recovered TV title dispatches into cross-season matching instead of
    parking — a parked season-prompt job would hang forever (QUEUED titles
    refresh the watchdog clock and nothing ever dispatches)."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(
        tmp_path,
        content_type=ContentType.TV,
        state=JobState.RIPPING,
        identity_prompt_json='{"kind": "season", "reason": "select a season to continue."}',
    )
    tid = await _add_title(job_id, 0, TitleState.RIPPING, output=str(f))

    from unittest.mock import AsyncMock

    dispatch = AsyncMock()
    monkeypatch.setattr(job_manager._matching, "match_single_file", dispatch)
    monkeypatch.setattr(job_manager._matching, "on_match_task_done", lambda *a, **k: None)

    await job_manager.reconcile_stuck_titles(job_id)
    await asyncio.sleep(0.05)

    assert (await _title(tid)).state == TitleState.QUEUED  # MATCHING flip is post-semaphore
    dispatch.assert_awaited_once()


# --- QUEUED state: completion check treats it as active --------------------


@pytest.mark.asyncio
async def test_all_queued_titles_do_not_finalize(tmp_path):
    """A job whose tracks are all QUEUED (waiting for a match slot) is not 'done'.

    QUEUED must count as an active state in check_job_completion, otherwise a
    freshly-enqueued job reads as 'all terminal' and finalizes with nothing matched.
    """
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))
    await _add_title(job_id, 1, TitleState.QUEUED, output=str(f))

    async with db.async_session() as session:
        await job_manager._finalization.check_job_completion(session, job_id)

    assert (await _job(job_id)).state == JobState.MATCHING


@pytest.mark.asyncio
async def test_match_timeout_routes_to_review(tmp_path, monkeypatch):
    """A match that exceeds the per-track ceiling → REVIEW with forced_review.

    The clock starts only once matching is underway (this runs under the semaphore),
    so a genuinely stuck match is recovered while waiting (QUEUED) tracks are untouched.
    The forced_review flag stops the review-escalation from re-dispatching it into a
    timeout loop.
    """
    import json as _json

    from sqlmodel import select as sa_select

    from app.models import AppConfig

    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 0, TitleState.MATCHING, output=str(f))

    # Tiny per-track ceiling so the hung matcher trips quickly.
    async with db.async_session() as session:
        cfg = (await session.execute(sa_select(AppConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = AppConfig()
            session.add(cfg)
        cfg.timeout_matching_seconds = 1
        await session.commit()

    async def slow_match(*args, **kwargs):
        await asyncio.sleep(3)  # never finishes before the 1s ceiling
        return SimpleNamespace(
            episode_code=None, confidence=0.0, needs_review=True, match_details={}
        )

    monkeypatch.setattr(
        "app.services.matching_coordinator.episode_curator.match_single_file", slow_match
    )
    monkeypatch.setattr(
        job_manager._matching, "_check_job_completion", lambda *a, **k: asyncio.sleep(0)
    )

    await job_manager._matching._match_single_file_inner(job_id, tid, f)

    t = await _title(tid)
    assert t.state == TitleState.REVIEW
    details = _json.loads(t.match_details)
    assert details.get("forced_review") is True
    assert "tim" in details.get("reason", "").lower()  # "match timed out"


@pytest.mark.asyncio
async def test_match_timeout_preserves_existing_match_details(tmp_path, monkeypatch):
    """The timeout handler must MERGE into match_details, not stomp a concurrent skip's reason.

    If skip_title committed {"forced_review": true, "reason": "Skipped by user"} while the
    match was still running, the timeout path must preserve that reason (audit trail), not
    overwrite it with "match timed out".
    """
    import json as _json

    from sqlmodel import select as sa_select

    from app.models import AppConfig

    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 0, TitleState.MATCHING, output=str(f))

    async with db.async_session() as session:
        t = await session.get(DiscTitle, tid)
        t.match_details = _json.dumps({"forced_review": True, "reason": "Skipped by user"})
        await session.commit()
        cfg = (await session.execute(sa_select(AppConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = AppConfig()
            session.add(cfg)
        cfg.timeout_matching_seconds = 1
        await session.commit()

    async def slow_match(*args, **kwargs):
        await asyncio.sleep(3)
        return SimpleNamespace(
            episode_code=None, confidence=0.0, needs_review=True, match_details={}
        )

    monkeypatch.setattr(
        "app.services.matching_coordinator.episode_curator.match_single_file", slow_match
    )
    monkeypatch.setattr(
        job_manager._matching, "_check_job_completion", lambda *a, **k: asyncio.sleep(0)
    )

    await job_manager._matching._match_single_file_inner(job_id, tid, f)

    details = _json.loads((await _title(tid)).match_details)
    assert details.get("forced_review") is True
    assert details.get("reason") == "Skipped by user"  # preserved, not stomped


@pytest.mark.asyncio
async def test_match_timeout_releases_semaphore(tmp_path, monkeypatch):
    """A timed-out match frees its slot (via the outer finally) so the queue drains."""
    from sqlmodel import select as sa_select

    from app.models import AppConfig

    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    async with db.async_session() as session:
        cfg = (await session.execute(sa_select(AppConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = AppConfig()
            session.add(cfg)
        cfg.timeout_matching_seconds = 1
        await session.commit()

    job_manager._matching.init_semaphore(1)

    async def slow_match(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(
        "app.services.matching_coordinator.episode_curator.match_single_file", slow_match
    )
    monkeypatch.setattr(
        job_manager._matching, "_wait_for_file_ready", lambda *a, **k: asyncio.sleep(0, result=True)
    )
    monkeypatch.setattr(
        job_manager._matching, "_check_job_completion", lambda *a, **k: asyncio.sleep(0)
    )

    await job_manager._matching._run_match_single_file(job_id, tid, f)

    assert (await _title(tid)).state == TitleState.REVIEW
    # Slot returned to the pool — the next QUEUED track can acquire it.
    assert job_manager._matching._match_semaphore._value == 1


@pytest.mark.asyncio
async def test_match_failure_routes_queued_title_to_review(tmp_path, monkeypatch):
    """A match task that fails while its title is still QUEUED → REVIEW (not stuck)."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    # Isolate the state transition from downstream finalization/review-escalation.
    monkeypatch.setattr(
        job_manager._matching, "_check_job_completion", lambda *a, **k: asyncio.sleep(0)
    )

    await job_manager._matching._handle_match_failure(job_id, tid, "boom")

    assert (await _title(tid)).state == TitleState.REVIEW


# --- Issue 2: match attribution --------------------------------------------


@pytest.mark.asyncio
async def test_no_match_leaves_review_without_engram_source(tmp_path, monkeypatch):
    f = tmp_path / "disc_t05.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 5, TitleState.MATCHING, output=str(f))

    async def no_match(*args, **kwargs):
        return SimpleNamespace(
            episode_code=None,
            confidence=0.0,
            needs_review=True,
            match_details={"matches_found": 0, "matches_rejected": 10},
        )

    monkeypatch.setattr(
        "app.services.matching_coordinator.episode_curator.match_single_file", no_match
    )
    # Isolate the gating assertion from finalization.
    monkeypatch.setattr(
        job_manager._matching, "_check_job_completion", lambda *a, **k: asyncio.sleep(0)
    )

    await job_manager._matching._match_single_file_inner(job_id, tid, f)

    t = await _title(tid)
    assert t.state == TitleState.REVIEW
    assert t.match_source is None  # NOT "engram"


@pytest.mark.asyncio
async def test_successful_match_sets_engram_source(tmp_path, monkeypatch):
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 0, TitleState.MATCHING, output=str(f))

    async def good_match(*args, **kwargs):
        return SimpleNamespace(
            episode_code="S01E01",
            confidence=0.92,
            needs_review=False,
            match_details={"score": 0.92, "vote_count": 9},
        )

    monkeypatch.setattr(
        "app.services.matching_coordinator.episode_curator.match_single_file", good_match
    )
    monkeypatch.setattr(
        job_manager._matching, "_check_job_completion", lambda *a, **k: asyncio.sleep(0)
    )

    await job_manager._matching._match_single_file_inner(job_id, tid, f)

    t = await _title(tid)
    assert t.state == TitleState.MATCHED
    assert t.match_source == "engram"


# --- Issue 3/4: force-advance + skip ---------------------------------------


@pytest.mark.asyncio
async def test_advance_sends_stuck_to_review(tmp_path):
    f = tmp_path / "disc_t05.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    await _add_title(job_id, 0, TitleState.MATCHED, matched_episode="S01E01")
    stuck = await _add_title(job_id, 5, TitleState.MATCHING, output=str(f))

    assert await job_manager.reconcile_and_advance(job_id, reason="test") is True

    assert (await _title(stuck)).state == TitleState.REVIEW
    assert (await _job(job_id)).state == JobState.REVIEW_NEEDED


@pytest.mark.asyncio
async def test_advance_no_file_fails_track(tmp_path):
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.RIPPING)
    stuck = await _add_title(job_id, 0, TitleState.RIPPING)  # no file

    assert await job_manager.reconcile_and_advance(job_id, reason="test") is True

    assert (await _title(stuck)).state == TitleState.FAILED


@pytest.mark.asyncio
async def test_user_advance_clears_orphaned_queued_title_with_file(tmp_path):
    """#776: a QUEUED track whose match task is gone is not waiting on a slot.
    A user Force sends it to REVIEW so the job can leave MATCHING."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, state=JobState.MATCHING)
    orphan = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    assert await job_manager.reconcile_and_advance(job_id, reason="test", user_initiated=True)

    assert (await _title(orphan)).state == TitleState.REVIEW
    assert (await _job(job_id)).state == JobState.REVIEW_NEEDED


@pytest.mark.asyncio
async def test_user_advance_fails_orphaned_queued_title_without_file(tmp_path, monkeypatch):
    async def _no_discord(*args, **kwargs):
        return None

    # The job lands in FAILED; keep the terminal notification task from leaking.
    monkeypatch.setattr(job_manager, "_send_discord_notification", _no_discord)
    job_id = await _make_job(tmp_path, state=JobState.MATCHING)
    orphan = await _add_title(job_id, 0, TitleState.QUEUED)  # no file

    assert await job_manager.reconcile_and_advance(job_id, reason="test", user_initiated=True)

    assert (await _title(orphan)).state == TitleState.FAILED


@pytest.mark.asyncio
async def test_user_advance_spares_queued_title_with_live_match(tmp_path):
    """A QUEUED track whose match task exists (parked on the semaphore) is draining,
    not orphaned: even a user Force leaves it alone."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, state=JobState.MATCHING)
    waiting = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    release = asyncio.Event()

    async def parked_on_semaphore(*args, **kwargs):
        await release.wait()

    matching = job_manager._matching
    original = matching._run_match_single_file
    matching._run_match_single_file = parked_on_semaphore
    try:
        # Created, not yet started: registration must already count it as live.
        task = asyncio.create_task(matching.match_single_file(job_id, waiting, f))
        assert await job_manager.reconcile_and_advance(job_id, reason="test", user_initiated=True)
        assert (await _title(waiting)).state == TitleState.QUEUED
    finally:
        release.set()
        await asyncio.gather(task)
        matching._run_match_single_file = original

    assert not matching.has_live_match(waiting)


@pytest.mark.asyncio
async def test_match_cancelled_before_first_step_is_not_live(tmp_path):
    """A match task cancelled before it ever runs (job cancel or eject right after
    dispatch) must not keep its title counted as live, or Force could never clear it."""
    matching = job_manager._matching
    task = asyncio.create_task(matching.match_single_file(1, 77, tmp_path / "t.mkv"))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()
    assert not matching.has_live_match(77)


@pytest.mark.asyncio
async def test_match_coroutine_never_scheduled_is_not_live(tmp_path):
    matching = job_manager._matching
    coro = matching.match_single_file(1, 78, tmp_path / "t.mkv")
    assert matching.has_live_match(78)

    coro.close()  # e.g. the caller raised before create_task

    assert not matching.has_live_match(78)


@pytest.mark.asyncio
async def test_user_advance_spares_identity_parked_queued_titles(tmp_path):
    """Titles parked QUEUED behind an unanswered identity prompt have no task by
    design; answering the prompt releases them, so Force must not."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(
        tmp_path, state=JobState.RIPPING, identity_prompt_json=_IDENTITY_PROMPT
    )
    parked = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    assert await job_manager.reconcile_and_advance(job_id, reason="test", user_initiated=True)

    assert (await _title(parked)).state == TitleState.QUEUED


@pytest.mark.asyncio
async def test_watchdog_advance_still_spares_orphaned_queued_title(tmp_path):
    """The watchdog keeps its rule (queued is never stuck); only a user Force reaps."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, state=JobState.MATCHING)
    queued = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    assert await job_manager.reconcile_and_advance(job_id, reason="watchdog")

    assert (await _title(queued)).state == TitleState.QUEUED


@pytest.mark.asyncio
async def test_advance_rejects_terminal(tmp_path):
    job_id = await _make_job(tmp_path, state=JobState.COMPLETED)
    assert await job_manager.reconcile_and_advance(job_id) is False


@pytest.mark.asyncio
async def test_skip_title_to_review(tmp_path):
    f = tmp_path / "disc_t02.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 2, TitleState.MATCHING, output=str(f))

    assert await job_manager.skip_title(job_id, tid) is True

    assert (await _title(tid)).state == TitleState.REVIEW
    assert (await _job(job_id)).state == JobState.REVIEW_NEEDED


@pytest.mark.asyncio
async def test_skip_queued_title_to_review(tmp_path):
    """A user can manually skip a track still waiting in the match queue."""
    f = tmp_path / "disc_t02.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    tid = await _add_title(job_id, 2, TitleState.QUEUED, output=str(f))

    assert await job_manager.skip_title(job_id, tid) is True
    assert (await _title(tid)).state == TitleState.REVIEW


@pytest.mark.asyncio
async def test_skip_title_already_resolved_returns_false(tmp_path):
    job_id = await _make_job(tmp_path, state=JobState.MATCHING)
    tid = await _add_title(job_id, 0, TitleState.MATCHED)

    assert await job_manager.skip_title(job_id, tid) is False


# --- watchdog: queue-aware (does not punish waiting tracks) ----------------


@pytest.mark.asyncio
async def test_watchdog_does_not_force_review_queued_tracks(tmp_path):
    """A MATCHING job whose tracks are QUEUED (waiting for a slot) is not 'stuck'.

    Reproduces the import-storm bug: many jobs queued behind the global match
    semaphore made no progress, so the per-job watchdog clock went stale and
    force-advanced every waiting track to REVIEW. Queued work must reset the
    clock instead.
    """
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)
    t0 = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))
    t1 = await _add_title(job_id, 1, TitleState.QUEUED, output=str(f))

    cfg = AppConfig()
    cfg.timeout_matching_seconds = 1
    # Stale clock: last activity far beyond the timeout.
    job_manager._last_activity[job_id] = time.monotonic() - 9999

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    assert (await _title(t0)).state == TitleState.QUEUED
    assert (await _title(t1)).state == TitleState.QUEUED
    # Clock refreshed so the next sweep also leaves the draining queue alone.
    assert job_manager._last_activity[job_id] > time.monotonic() - 5


@pytest.mark.asyncio
async def test_watchdog_advances_genuinely_stale_ripping_job(tmp_path):
    """The watchdog still force-advances a non-matching phase that truly stalls."""
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.RIPPING)
    stuck = await _add_title(job_id, 0, TitleState.RIPPING)  # no file → FAILED on advance

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1
    job_manager._last_activity[job_id] = time.monotonic() - 9999

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    assert (await _title(stuck)).state == TitleState.FAILED


@pytest.mark.asyncio
async def test_watchdog_restarts_the_clock_for_a_rip_resumed_after_review(tmp_path, monkeypatch):
    """A rip that starts after hours in review is not stalled on its first check.

    The disc went IDENTIFYING -> REVIEW_NEEDED through the state machine, which
    started the clock. Hours later a re-identify resumed it into RIPPING by
    writing ``job.state``, so no transition reset the clock, and the next
    watchdog check failed a rip 20 seconds old for "no progress after 1200s".
    """
    job_id = await _make_job(tmp_path, content_type=ContentType.MOVIE, state=JobState.RIPPING)
    ripping = await _add_title(job_id, 0, TitleState.RIPPING)

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1200
    now = time.monotonic()
    # The review step started the clock 3.5 hours before the rip began.
    with monkeypatch.context() as m:
        m.setattr(time, "monotonic", lambda: now - 12_600)
        job_manager._note_activity_on_transition(
            job_id, JobState.REVIEW_NEEDED, JobState.IDENTIFYING
        )
    assert job_manager.stall_state(job_id, JobState.RIPPING, now) == (None, False)

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, now)

    assert (await _title(ripping)).state == TitleState.RIPPING
    assert (await _job(job_id)).state == JobState.RIPPING
    assert job_manager._last_activity[job_id] == now

    # Timed from the rip's start, a rip that then truly stalls is still caught.
    await job_manager._watchdog_check_job(job, cfg, now + 1201)
    assert (await _title(ripping)).state == TitleState.FAILED


@pytest.mark.asyncio
async def test_watchdog_trusts_a_clock_moved_since_the_phase_change(tmp_path):
    """Progress noted after the phase change is the job's real clock, stale or not."""
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.RIPPING)
    stuck = await _add_title(job_id, 0, TitleState.RIPPING)

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1
    job_manager._note_activity_on_transition(job_id, JobState.REVIEW_NEEDED, JobState.IDENTIFYING)
    job_manager._last_activity[job_id] = time.monotonic() - 9999

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    assert (await _title(stuck)).state == TitleState.FAILED


# --- watchdog × identity gate (walk-away B4) --------------------------------


@pytest.mark.asyncio
async def test_watchdog_leaves_healthy_identity_pending_rip_alone(tmp_path):
    """(B4a) During a healthy rip with titles parked QUEUED behind an identity
    prompt, the watchdog must not advance: RIPPING liveness is measured by rip
    output growth (the fs monitor calls _note_activity on active file growth),
    not by title-state advancement — so parked titles never make a live rip
    look stale, and no QUEUED exemption is needed for the RIPPING phase."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(
        tmp_path, state=JobState.RIPPING, identity_prompt_json=_IDENTITY_PROMPT
    )
    parked = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))
    active = await _add_title(job_id, 1, TitleState.RIPPING)

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1
    # Fresh clock — what the fs monitor maintains while rip output grows.
    job_manager._last_activity[job_id] = time.monotonic()

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    assert (await _title(parked)).state == TitleState.QUEUED
    assert (await _title(active)).state == TitleState.RIPPING
    assert (await _job(job_id)).state == JobState.RIPPING


@pytest.mark.asyncio
async def test_stale_rip_force_advance_spares_parked_queued_titles(tmp_path):
    """(B4a residual) A genuinely stale RIPPING job with identity pending IS
    still force-advanced (rip stall detection stays live), but its parked
    QUEUED titles survive untouched — reconcile_and_advance excludes QUEUED, so
    the review flow / answer endpoints keep owning them."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(
        tmp_path, state=JobState.RIPPING, identity_prompt_json=_IDENTITY_PROMPT
    )
    parked = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))
    stuck = await _add_title(job_id, 1, TitleState.RIPPING)  # no file → FAILED

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1
    job_manager._last_activity[job_id] = time.monotonic() - 9999

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    assert (await _title(parked)).state == TitleState.QUEUED
    assert (await _title(stuck)).state == TitleState.FAILED
    # The prompt is untouched — answering it later still releases the parked
    # title via dispatch_pending_matches.
    assert (await _job(job_id)).identity_prompt_json == _IDENTITY_PROMPT


@pytest.mark.asyncio
async def test_watchdog_review_needed_is_resting_state(tmp_path):
    """(B4b) REVIEW_NEEDED has no phase timeout: even with a stale clock the
    watchdog never advances a job parked in review — the post-rip identity
    convergence lands jobs in a genuine resting state."""
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, state=JobState.REVIEW_NEEDED)
    parked = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    cfg = AppConfig()
    job_manager._last_activity[job_id] = time.monotonic() - 9999

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
    assert (await _title(parked)).state == TitleState.QUEUED


# --- watchdog config helper ------------------------------------------------


def test_phase_timeout_reads_config():
    cfg = AppConfig()
    assert job_manager._phase_timeout(cfg, JobState.IDENTIFYING) == cfg.timeout_identifying_seconds
    assert job_manager._phase_timeout(cfg, JobState.BACKING_UP) == cfg.timeout_backing_up_seconds
    assert job_manager._phase_timeout(cfg, JobState.RIPPING) == cfg.timeout_ripping_seconds
    assert job_manager._phase_timeout(cfg, JobState.MATCHING) == cfg.timeout_matching_seconds
    assert job_manager._phase_timeout(cfg, JobState.ORGANIZING) == cfg.timeout_organizing_seconds
    # Resting / untimed states have no ceiling.
    assert job_manager._phase_timeout(cfg, JobState.REVIEW_NEEDED) is None
    assert job_manager._phase_timeout(cfg, JobState.IDLE) is None


# --- ORGANIZING restart recovery -------------------------------------------


@pytest.mark.asyncio
async def test_cleanup_stale_jobs_spares_organizing(tmp_path):
    """A job interrupted mid-move (ORGANIZING) must NOT be failed on startup —
    _recover_organizing_jobs re-drives it instead."""
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.ORGANIZING)

    await job_manager._cleanup_stale_jobs()

    assert (await _job(job_id)).state == JobState.ORGANIZING


@pytest.mark.asyncio
async def test_cleanup_stale_jobs_still_fails_matching(tmp_path):
    """Regression guard: non-resumable phases (MATCHING) are still failed on restart."""
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.MATCHING)

    await job_manager._cleanup_stale_jobs()

    assert (await _job(job_id)).state == JobState.FAILED


@pytest.mark.asyncio
async def test_cleanup_stale_jobs_clears_identity_prompt(tmp_path):
    """An active job with an identity prompt is FAILED on restart and its
    identity_prompt_json is cleared.

    The REST contract says identity_prompt_json is cleared when the answer
    becomes moot. A FAILED row is terminal — the prompt is meaningless and must
    not be served to the frontend.
    """
    job_id = await _make_job(
        tmp_path,
        content_type=ContentType.TV,
        state=JobState.RIPPING,
        identity_prompt_json=_IDENTITY_PROMPT,
    )
    # Confirm the prompt is set before cleanup.
    assert (await _job(job_id)).identity_prompt_json == _IDENTITY_PROMPT

    await job_manager._cleanup_stale_jobs()

    j = await _job(job_id)
    assert j.state == JobState.FAILED
    assert j.identity_prompt_json is None


@pytest.mark.asyncio
async def test_recover_organizing_redrives_tv(tmp_path, monkeypatch):
    """A stranded TV ORGANIZING job re-runs the idempotent finalize (in the background)."""
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.ORGANIZING)

    called: list[int] = []

    async def fake_finalize(jid):
        called.append(jid)

    monkeypatch.setattr(job_manager._finalization, "finalize_disc_job", fake_finalize)

    await job_manager._recover_organizing_jobs()

    task = job_manager._active_jobs.get(job_id)
    assert task is not None
    # gather() (a call) rather than a bare `await task` (a name) so CodeQL's
    # ineffectual-statement heuristic doesn't flag the await as having no effect.
    await asyncio.gather(task)
    job_manager._active_jobs.pop(job_id, None)

    assert called == [job_id]


@pytest.mark.asyncio
async def test_recover_organizing_fails_movie(tmp_path, monkeypatch):
    """A stranded movie ORGANIZING job is failed (no idempotent re-organize path)."""
    job_id = await _make_job(tmp_path, content_type=ContentType.MOVIE, state=JobState.ORGANIZING)

    called: list[int] = []

    async def fake_finalize(jid):
        called.append(jid)

    monkeypatch.setattr(job_manager._finalization, "finalize_disc_job", fake_finalize)

    await job_manager._recover_organizing_jobs()

    assert (await _job(job_id)).state == JobState.FAILED
    assert called == []  # finalize never invoked for a movie


# --- watchdog B5: RIPPING + dead rip task clock-refresh branch ---------------


@pytest.mark.asyncio
async def test_watchdog_ripping_dead_task_no_prompt_queued_refreshes_clock(tmp_path):
    """(B5a) RIPPING + dead rip task + no identity prompt + QUEUED titles → clock
    refreshed, no reconcile/force-advance.

    After a stale-rip reconcile cancels the rip task, mid-rip answer dispatches
    matching while the job is still RIPPING. The watchdog must not force those
    in-flight QUEUED tracks to review; the queue-drain clock-refresh absorbs them.
    """
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.RIPPING)
    t0 = await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1
    # Stale clock — but the rip task is already dead (not in _active_jobs).
    job_manager._last_activity[job_id] = time.monotonic() - 9999

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    # Title untouched — watchdog refreshed the clock and returned.
    assert (await _title(t0)).state == TitleState.QUEUED
    assert (await _job(job_id)).state == JobState.RIPPING
    assert job_manager._last_activity[job_id] > time.monotonic() - 5


@pytest.mark.asyncio
async def test_watchdog_ripping_dead_task_blocking_prompt_does_not_refresh(tmp_path):
    """(B5b) RIPPING + dead rip task + BLOCKING prompt still pending + QUEUED titles
    → clock NOT refreshed, job not advanced either.

    The accepted B4 residual: with an unanswered identity prompt the QUEUED titles
    are parked (not progressing), so we preserve the stale clock so reconcile
    keeps re-firing until the user answers. We do NOT advance here because
    _identity_pending makes queue_draining False, so the normal stale-timeout path
    decides what to do (stale clock >= timeout -> reconcile).
    """
    f = tmp_path / "disc_t00.mkv"
    f.write_bytes(b"x")
    job_id = await _make_job(
        tmp_path,
        content_type=ContentType.TV,
        state=JobState.RIPPING,
        identity_prompt_json=_IDENTITY_PROMPT,
    )
    await _add_title(job_id, 0, TitleState.QUEUED, output=str(f))

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1
    stale_ts = time.monotonic() - 9999
    job_manager._last_activity[job_id] = stale_ts

    job = await _job(job_id)
    # Use a snapshot of now so the stale-timeout check fires.
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    # Clock was NOT refreshed by the queue-drain branch.
    assert job_manager._last_activity[job_id] == stale_ts


@pytest.mark.asyncio
async def test_watchdog_ripping_dead_task_no_prompt_no_queued_times_out(tmp_path):
    """(B5c) RIPPING + dead rip task + no identity prompt + ZERO queued/matching
    titles -> falls through to the stale-timeout path (clock NOT refreshed by the
    queue-drain branch), and the timeout fires -> reconcile_and_advance.
    """
    job_id = await _make_job(tmp_path, content_type=ContentType.TV, state=JobState.RIPPING)
    stuck = await _add_title(job_id, 0, TitleState.RIPPING)  # no file -> FAILED on advance

    cfg = AppConfig()
    cfg.timeout_ripping_seconds = 1
    job_manager._last_activity[job_id] = time.monotonic() - 9999

    job = await _job(job_id)
    await job_manager._watchdog_check_job(job, cfg, time.monotonic())

    # Stale timeout fired -> reconcile_and_advance ran -> stuck title failed.
    assert (await _title(stuck)).state == TitleState.FAILED
