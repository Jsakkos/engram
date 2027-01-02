"""Unit tests for FinalizationCoordinator's conflict resolution + completion routing.

The escalation ladder and conflict helpers are covered by
test_auto_conflict_escalation.py; this file targets finalize_disc_job's
ranking/reassignment loop and organize routing, plus check_job_completion's
decision branches. The organizer and websocket layers are stubbed.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.matcher.episode_identification import snap_to_lattice_level
from app.matcher.subtitle_utils import REFERENCES_UNREADABLE_ERROR_CODE
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.finalization_coordinator import (
    FinalizationCoordinator,
    _detect_wrong_show,
    _full_coverage_points,
)
from app.services.job_state_machine import JobStateMachine
from tests.unit.conftest import _unit_session_factory

FRASIER_CANDS = json.dumps(
    [
        {"tmdb_id": 3452, "name": "Frasier", "year": "1993", "popularity": 75.6},
        {"tmdb_id": 195241, "name": "Frasier", "year": "2023", "popularity": 5.7},
    ]
)

EUREKA_CANDS = json.dumps(
    [
        {"tmdb_id": 4620, "name": "Eureka", "year": "2006", "popularity": 60.0},
        {"tmdb_id": 153312, "name": "Eureka!", "year": "2022", "popularity": 4.0},
    ]
)


@pytest.fixture(autouse=True)
def _patch_session_and_ws(monkeypatch):
    # finalize_disc_job opens its own session; point it at the test DB.
    monkeypatch.setattr(
        "app.services.finalization_coordinator.async_session", _unit_session_factory
    )

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(ws_manager, "broadcast_job_update", _noop)
    monkeypatch.setattr(ws_manager, "broadcast_title_update", _noop)


@pytest.fixture
def mock_organize(monkeypatch):
    """Stub tv_organizer.organize to a success result by default."""
    import app.core.organizer as org

    m = Mock(return_value={"success": True, "final_path": "/lib/tv/Show/ep.mkv"})
    monkeypatch.setattr(org.tv_organizer, "organize", m)
    return m


def _make_coord() -> FinalizationCoordinator:
    broadcaster = MagicMock()
    broadcaster.broadcast_job_completed = AsyncMock()
    broadcaster.broadcast_job_failed = AsyncMock()
    broadcaster.broadcast_job_state_changed = AsyncMock()
    return FinalizationCoordinator(broadcaster, JobStateMachine(broadcaster))


async def _seed_job(
    titles,
    staging,
    *,
    content_type=ContentType.TV,
    state=JobState.MATCHING,
    match_details_by_idx=None,
    tmdb_id=None,
    candidates_json=None,
    duration=1380,
    subtitle_status="completed",
    detected_season=1,
    identity_prompt_json=None,
) -> int:
    """Seed a job with the given (title_index, episode, output_filename, title_state)
    titles. Each tuple may carry an optional 5th element, output_index."""
    md = match_details_by_idx or {}
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="E:",
            volume_label="SHOW_S1D1",
            content_type=content_type,
            state=state,
            detected_title="Some Show",
            detected_season=detected_season,
            staging_path=staging,
            tmdb_id=tmdb_id,
            candidates_json=candidates_json,
            subtitle_status=subtitle_status,
            identity_prompt_json=identity_prompt_json,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        for entry in titles:
            idx, ep, outfn, tstate, *rest = entry
            output_index = rest[0] if rest else None
            session.add(
                DiscTitle(
                    job_id=job.id,
                    title_index=idx,
                    output_index=output_index,
                    duration_seconds=duration,
                    matched_episode=ep,
                    match_confidence=0.8,
                    state=tstate,
                    output_filename=outfn,
                    match_details=md.get(idx),
                )
            )
        await session.commit()
        return job.id


async def _load(job_id):
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
        titles = (
            (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
            .scalars()
            .all()
        )
        return job, {t.title_index: t for t in titles}


@pytest.mark.unit
class TestFinalizeDiscJob:
    async def test_no_conflict_organizes_all_and_completes(self, tmp_path, mock_organize):
        f0 = tmp_path / "show_t00.mkv"
        f1 = tmp_path / "show_t01.mkv"
        f0.write_text("")
        f1.write_text("")
        job_id = await _seed_job(
            [
                (0, "S01E01", str(f0), TitleState.MATCHED),
                (1, "S01E02", str(f1), TitleState.MATCHED),
            ],
            staging=str(tmp_path),
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert job.state == JobState.COMPLETED
        assert all(t.state == TitleState.COMPLETED for t in titles.values())
        assert mock_organize.call_count == 2

    async def test_passes_through_organizing_before_completed(self, tmp_path, mock_organize):
        """The auto-finalize path must broadcast ORGANIZING (before COMPLETED) so the
        UI reflects the file move, and fire a watchdog heartbeat per organized title."""
        f0 = tmp_path / "show_t00.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(0, "S01E01", str(f0), TitleState.MATCHED)], staging=str(tmp_path)
        )

        coord = _make_coord()
        events: list[str] = []
        coord._broadcaster.broadcast_job_state_changed.side_effect = lambda jid, state: (
            events.append(f"state:{state.value}")
        )
        coord._broadcaster.broadcast_job_completed.side_effect = lambda jid: events.append(
            "completed"
        )
        notes: list[int] = []
        coord._note_activity = lambda jid: notes.append(jid)

        await coord.finalize_disc_job(job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.COMPLETED
        assert "state:organizing" in events
        assert events.index("state:organizing") < events.index("completed")
        # One watchdog heartbeat per organized title.
        assert notes == [job_id]

    async def test_conflict_reassigns_loser_via_runner_up(self, tmp_path, mock_organize):
        f0 = tmp_path / "show_t00.mkv"
        f1 = tmp_path / "show_t01.mkv"
        f0.write_text("")
        f1.write_text("")
        job_id = await _seed_job(
            [
                (0, "S01E05", str(f0), TitleState.MATCHED),
                (1, "S01E05", str(f1), TitleState.MATCHED),
            ],
            staging=str(tmp_path),
            match_details_by_idx={
                0: json.dumps({"score": 0.9, "vote_count": 10, "file_cov": 0.9, "runner_ups": []}),
                1: json.dumps(
                    {
                        "score": 0.5,
                        "vote_count": 2,
                        "file_cov": 0.5,
                        "runner_ups": [{"episode": "S01E06", "score": 0.8, "confidence": 0.85}],
                    }
                ),
            },
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        # Lower-voted title is bumped to its runner-up episode and both organize.
        assert titles[0].matched_episode == "S01E05"
        assert titles[1].matched_episode == "S01E06"
        assert titles[1].match_confidence == 0.85
        assert all(t.state == TitleState.COMPLETED for t in titles.values())
        assert job.state == JobState.COMPLETED

    async def test_conflict_without_runner_up_defers_to_review(self, tmp_path, mock_organize):
        f0 = tmp_path / "show_t00.mkv"
        f1 = tmp_path / "show_t01.mkv"
        f0.write_text("")
        f1.write_text("")
        job_id = await _seed_job(
            [
                (0, "S01E05", str(f0), TitleState.MATCHED),
                (1, "S01E05", str(f1), TitleState.MATCHED),
            ],
            staging=str(tmp_path),
            match_details_by_idx={
                0: json.dumps({"vote_count": 10, "score": 0.9, "runner_ups": []}),
                1: json.dumps({"vote_count": 2, "score": 0.5, "runner_ups": []}),
            },
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert titles[1].state == TitleState.REVIEW
        # Winner is held (not organized) while the disc has an unresolved title.
        assert titles[0].state == TitleState.MATCHED
        assert job.state == JobState.REVIEW_NEEDED
        mock_organize.assert_not_called()

    async def test_missing_source_file_marks_review(self, tmp_path, mock_organize):
        job_id = await _seed_job(
            [(0, "S01E01", None, TitleState.MATCHED)],
            staging=str(tmp_path),  # empty dir, no glob match
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert titles[0].state == TitleState.REVIEW
        assert job.state == JobState.REVIEW_NEEDED
        mock_organize.assert_not_called()

    async def test_resolves_source_file_via_output_index_when_numbering_offset(
        self, tmp_path, mock_organize
    ):
        """Issue #517: disc has no "t00" — MakeMKV's native numbering starts at 1.

        Title scan-index 0 has output_index=1 (its suggested filename was
        "..._t01.mkv"). No output_filename was recorded, so the organize-time
        glob fallback in _resolve_source_file must consult output_index, not
        title_index, to find the staged file.
        """
        f0 = tmp_path / "show_t01.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(0, "S01E01", None, TitleState.MATCHED, 1)],  # 5th element = output_index
            staging=str(tmp_path),
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert titles[0].state == TitleState.COMPLETED
        assert job.state == JobState.COMPLETED
        mock_organize.assert_called_once()

    async def test_organize_failure_marks_review(self, tmp_path, monkeypatch):
        import app.core.organizer as org

        monkeypatch.setattr(
            org.tv_organizer,
            "organize",
            Mock(return_value={"success": False, "error": "disk full"}),
        )
        f0 = tmp_path / "show_t00.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(0, "S01E01", str(f0), TitleState.MATCHED)], staging=str(tmp_path)
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert titles[0].state == TitleState.REVIEW
        assert job.state == JobState.REVIEW_NEEDED

    async def test_extra_title_routes_to_extras_folder(self, tmp_path, monkeypatch):
        """A MATCHED title tagged ``matched_episode == "extra"`` must land in the
        season's Extras/ folder (via organize_tv_extras) with is_extra=True — the
        same handling as the review path, not the regular-episode path.

        Mirrors test_review_batch.py::test_batch_review_organizes_extras_without_collision
        by redirecting the TV library to a tmp dir through get_config_sync.
        """
        from app.models import AppConfig

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        # destination_mode defaults to "library", so _library_path_for_job returns
        # None and organize_tv_extras falls back to get_config_sync().library_tv_path.
        fake_config = AppConfig(library_tv_path=str(tv_lib))
        monkeypatch.setattr("app.services.config_service.get_config_sync", lambda: fake_config)

        f0 = tmp_path / "show_t03.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(3, "extra", str(f0), TitleState.MATCHED)],
            staging=str(tmp_path),
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert titles[3].state == TitleState.COMPLETED
        assert titles[3].is_extra is True
        extras_dir = tv_lib / "Some Show" / "Season 01" / "Extras"
        organized = list(extras_dir.glob("*.mkv"))
        assert len(organized) == 1, f"expected the extra under Extras/, got {organized}"
        assert job.state == JobState.COMPLETED

    @pytest.mark.parametrize("detected_season", [0, None])
    @pytest.mark.parametrize("path", ["finalize", "review", "process_matched"])
    async def test_a_specials_disc_files_its_extras_under_season_zero(
        self, tmp_path, monkeypatch, detected_season, path
    ):
        from app.models import AppConfig

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        fake_config = AppConfig(library_tv_path=str(tv_lib))
        monkeypatch.setattr("app.services.config_service.get_config_sync", lambda: fake_config)

        special = tmp_path / "show_t00.mkv"
        extra = tmp_path / "show_t01.mkv"
        special.write_text("")
        extra.write_text("")
        job_id = await _seed_job(
            [
                (0, "S00E01", str(special), TitleState.MATCHED),
                (1, "extra", str(extra), TitleState.MATCHED),
            ],
            staging=str(tmp_path),
            detected_season=detected_season,
            state=JobState.MATCHING if path == "finalize" else JobState.REVIEW_NEEDED,
        )

        coord = _make_coord()
        if path == "finalize":
            await coord.finalize_disc_job(job_id)
        elif path == "review":
            _, titles = await _load(job_id)
            await coord.apply_review(job_id, titles[1].id, episode_code="extra")
        else:
            await coord.process_matched_titles(job_id)

        extras = [p.parent.parent.name for p in tv_lib.rglob("Extras/*.mkv")]
        assert extras == ["Season 00"]

    @pytest.mark.parametrize(
        "enabled, filed_as", [(True, "Song & Story.mkv"), (False, "Some Show Disc 1 Extra t01.mkv")]
    )
    @pytest.mark.parametrize("path", ["finalize", "review", "process_matched"])
    async def test_an_extra_is_filed_under_its_discdb_name(
        self, tmp_path, monkeypatch, path, enabled, filed_as
    ):
        """#1010: every path that files a TV extra honours ``keep_extra_names``."""
        from app.models import AppConfig

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        fake_config = AppConfig(library_tv_path=str(tv_lib), keep_extra_names=enabled)
        monkeypatch.setattr("app.services.config_service.get_config_sync", lambda: fake_config)
        episode, extra = tmp_path / "show_t00.mkv", tmp_path / "show_t01.mkv"
        episode.write_text("")
        extra.write_text("")
        job_id = await _seed_job(
            [
                (0, "S01E01", str(episode), TitleState.MATCHED),
                (1, "extra", str(extra), TitleState.MATCHED),
            ],
            staging=str(tmp_path),
            state=JobState.MATCHING if path == "finalize" else JobState.REVIEW_NEEDED,
        )
        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)
            job.discdb_mappings_json = json.dumps(
                [{"index": 1, "title_type": "Featurette", "episode_title": "Song & Story"}]
            )
            session.add(job)
            await session.commit()

        coord = _make_coord()
        if path == "finalize":
            await coord.finalize_disc_job(job_id)
        elif path == "review":
            _, titles = await _load(job_id)
            await coord.apply_review(job_id, titles[1].id, episode_code="extra")
        else:
            await coord.process_matched_titles(job_id)

        assert [p.name for p in tv_lib.rglob("Extras/*.mkv")] == [filed_as]

    async def test_multiple_extras_organize_without_false_conflict(self, tmp_path, monkeypatch):
        """Several ``"extra"``-tagged MATCHED titles share the synthetic "extra"
        code but are NOT an episode collision: each must organize to a distinct
        Extras/ file and none may be bounced to review by conflict resolution.
        """
        from app.models import AppConfig

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        fake_config = AppConfig(library_tv_path=str(tv_lib))
        monkeypatch.setattr("app.services.config_service.get_config_sync", lambda: fake_config)

        f0 = tmp_path / "show_t03.mkv"
        f1 = tmp_path / "show_t04.mkv"
        f0.write_text("")
        f1.write_text("")
        job_id = await _seed_job(
            [
                (3, "extra", str(f0), TitleState.MATCHED),
                (4, "extra", str(f1), TitleState.MATCHED),
            ],
            staging=str(tmp_path),
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert all(t.state == TitleState.COMPLETED for t in titles.values())
        assert all(t.is_extra is True for t in titles.values())
        extras_dir = tv_lib / "Some Show" / "Season 01" / "Extras"
        organized = sorted(p.name for p in extras_dir.glob("*.mkv"))
        assert len(organized) == 2, f"expected 2 distinct extras, got {organized}"
        assert len(set(organized)) == 2
        assert job.state == JobState.COMPLETED

    async def test_extra_organize_failure_keeps_is_extra(self, tmp_path, monkeypatch):
        """When organize_tv_extras fails (e.g. destination already exists), the
        extra is sent to REVIEW but must keep is_extra=True so the episode
        re-match loop skips it. _is_rematchable_review guards on is_extra; leaving
        it False would feed the extra into audio re-match — wasted passes that
        can't yield a valid episode code for an extra.
        """
        from app.models import AppConfig
        from app.services.finalization_coordinator import _is_rematchable_review

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        fake_config = AppConfig(library_tv_path=str(tv_lib))
        monkeypatch.setattr("app.services.config_service.get_config_sync", lambda: fake_config)

        # Pre-create the exact destination so organize_tv_extras returns FILE_EXISTS.
        dest_dir = tv_lib / "Some Show" / "Season 01" / "Extras"
        dest_dir.mkdir(parents=True)
        (dest_dir / "Some Show Disc 1 Extra t03.mkv").write_text("existing")

        f0 = tmp_path / "show_t03.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(3, "extra", str(f0), TitleState.MATCHED)],
            staging=str(tmp_path),
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert titles[3].state == TitleState.REVIEW
        assert titles[3].is_extra is True
        assert _is_rematchable_review(titles[3]) is False
        # The conflict is now surfaced as a structured review reason (the Inspector
        # renders the "File exists" badge + message from match_details.error).
        assert json.loads(titles[3].match_details)["error"] == "file_exists"
        assert job.state == JobState.REVIEW_NEEDED

    async def test_episode_organize_file_exists_surfaces_structured_error(
        self, tmp_path, monkeypatch
    ):
        """Regression for the silent re-match bug: a non-extra MATCHED title whose
        episode already exists in the library is routed to REVIEW with a structured
        match_details.error == "file_exists" (previously the finalize_disc_job loop
        only logged the failure and re-broadcast unchanged match_details, so the UI
        never showed why)."""
        import app.core.organizer as org
        from app.models import AppConfig
        from app.services.finalization_coordinator import _is_rematchable_review

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        fake_config = AppConfig(library_tv_path=str(tv_lib))
        monkeypatch.setattr("app.services.config_service.get_config_sync", lambda: fake_config)

        # organize_tv_episode reports the destination already exists.
        monkeypatch.setattr(
            org,
            "organize_tv_episode",
            Mock(
                return_value={
                    "success": False,
                    "error_code": "FILE_EXISTS",
                    "error": "File already exists: .../Some Show - S01E09.mkv",
                }
            ),
        )

        f0 = tmp_path / "show_t02.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(2, "S01E09", str(f0), TitleState.MATCHED)],
            staging=str(tmp_path),
        )

        await _make_coord().finalize_disc_job(job_id)

        job, titles = await _load(job_id)
        assert titles[2].state == TitleState.REVIEW
        assert titles[2].is_extra is False
        details = json.loads(titles[2].match_details)
        assert details["error"] == "file_exists"
        assert "message" in details
        # A file_exists review is NOT a low-confidence miss → escalation must skip it.
        assert _is_rematchable_review(titles[2]) is False
        assert job.state == JobState.REVIEW_NEEDED


@pytest.mark.unit
class TestApplyReviewDecisionMovie:
    """Test the post-rip movie review path in apply_review."""

    async def test_organized_fields_set_on_movie_review_success(self, tmp_path, monkeypatch):
        """title.organized_from/organized_to are persisted and broadcast after a movie review."""
        import app.core.organizer as org

        source = tmp_path / "INCEPTION_2010_t00.mkv"
        source.write_bytes(b"x" * 1024)
        dest = tmp_path / "movies" / "Inception (2010)" / "Inception (2010).mkv"

        monkeypatch.setattr(
            org.movie_organizer,
            "organize",
            Mock(return_value={"success": True, "main_file": dest}),
        )

        job_id = await _seed_job(
            [(0, None, str(source), TitleState.REVIEW)],
            staging=str(tmp_path),
            content_type=ContentType.MOVIE,
            state=JobState.REVIEW_NEEDED,
        )
        _, titles = await _load(job_id)
        title_id = titles[0].id

        broadcast_spy = AsyncMock()
        monkeypatch.setattr(ws_manager, "broadcast_title_update", broadcast_spy)

        await _make_coord().apply_review(job_id, title_id)

        _, titles = await _load(job_id)
        t = titles[0]
        assert t.organized_from == source.name
        assert t.organized_to == str(dest)

        broadcast_spy.assert_called_once_with(
            job_id,
            title_id,
            TitleState.COMPLETED.value,
            organized_from=source.name,
            organized_to=str(dest),
            output_filename=str(source),
        )


@pytest.mark.unit
class TestCheckJobCompletion:
    async def test_active_title_returns_without_finalizing(self, tmp_path):
        job_id = await _seed_job([(0, "S01E01", None, TitleState.RIPPING)], staging=str(tmp_path))
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.MATCHING  # unchanged
        coord.finalize_disc_job.assert_not_called()

    async def test_review_title_transitions_to_review(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, "S01E01", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        coord.finalize_disc_job.assert_not_called()

    async def test_deferred_extra_held_when_other_title_needs_review(self, tmp_path):
        """A deferred extra (MATCHED + "extra") must not finalize while another
        title still needs review -- the whole disc holds in staging unorganized."""
        job_id = await _seed_job(
            [
                (0, "extra", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, titles = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert titles[0].state == TitleState.MATCHED
        assert titles[0].matched_episode == "extra"
        assert titles[0].organized_to is None
        coord.finalize_disc_job.assert_not_called()

    async def test_multiple_deferred_extras_do_not_trigger_conflict_escalation(self, tmp_path):
        """Two+ deferred extras share the synthetic "extra" code but must NOT be
        treated as an episode conflict. Otherwise conflict escalation burns ASR
        re-match passes on every bonus track before the ladder exhausts. The disc
        should finalize directly."""
        job_id = await _seed_job(
            [
                (0, "extra", None, TitleState.MATCHED),
                (1, "extra", None, TitleState.MATCHED),
                (2, "S01E01", None, TitleState.MATCHED),
            ],
            staging=str(tmp_path),
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        # Non-None so _maybe_escalate_conflicts actually inspects conflicts (the
        # bug path); a fake "extra" collision would dispatch through this mock.
        coord._rematch_conflict = AsyncMock(return_value={"dispatched": [1], "skipped": []})

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        coord.finalize_disc_job.assert_awaited_once_with(job_id)
        coord._rematch_conflict.assert_not_awaited()

    async def test_all_matched_invokes_finalize(self, tmp_path):
        job_id = await _seed_job([(0, "S01E01", None, TitleState.MATCHED)], staging=str(tmp_path))
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        coord.finalize_disc_job.assert_awaited_once_with(job_id)

    async def test_all_failed_transitions_to_failed(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.FAILED),
                (1, None, None, TitleState.FAILED),
            ],
            staging=str(tmp_path),
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.FAILED
        coord.finalize_disc_job.assert_not_called()

    async def test_already_completed_job_skips_finalization(self, tmp_path):
        """check_job_completion must not call finalize on an already-COMPLETED job.

        Regression guard for the watchdog-race bug (job 228): when a concurrent
        reconcile_and_advance races the normal completion path, check_job_completion
        can be called after the job is already terminal.  Without the guard it would
        see has_matched=True and call finalize_disc_job on a dead job.
        """
        job_id = await _seed_job([(0, "S01E01", None, TitleState.MATCHED)], staging=str(tmp_path))
        async with _unit_session_factory() as s:
            job = await s.get(DiscJob, job_id)
            job.state = JobState.COMPLETED
            await s.commit()

        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)
        coord.finalize_disc_job.assert_not_called()

    async def test_already_failed_job_skips_finalization(self, tmp_path):
        """check_job_completion must not call finalize on an already-FAILED job.

        Same watchdog-race guard: a FAILED job with some MATCHED titles (e.g.
        deferred extras) must not re-enter finalize_disc_job.
        """
        job_id = await _seed_job([(0, "S01E01", None, TitleState.MATCHED)], staging=str(tmp_path))
        async with _unit_session_factory() as s:
            job = await s.get(DiscJob, job_id)
            job.state = JobState.FAILED
            await s.commit()

        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)
        coord.finalize_disc_job.assert_not_called()

    async def test_conflict_escalation_short_circuits_finalize(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, "S01E05", None, TitleState.MATCHED),
                (1, "S01E05", None, TitleState.MATCHED),
            ],
            staging=str(tmp_path),
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async def fake_rematch(jid, ep, num_points=None, min_vote_count=None):
            return {"dispatched": [1], "skipped": []}

        coord._rematch_conflict = fake_rematch

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        # Escalation dispatched a re-match, so finalization is deferred.
        coord.finalize_disc_job.assert_not_called()
        assert coord._conflict_passes.get(job_id) == 37


SEASON_PROMPT = json.dumps(
    {
        "kind": "season",
        "reason": (
            "Identified as 'Some Show' but the season could not be detected "
            "from the disc label — select a season to continue."
        ),
    }
)
NAME_PROMPT = json.dumps({"kind": "name", "reason": "Disc label was unreadable"})


@pytest.mark.unit
class TestSeasonPromptRetirementOnReviewPark:
    """Walk-away B6: when a matching outcome parks the job in REVIEW_NEEDED
    (cross-season matching inconclusive), the review flow owns season selection
    — check_job_completion retires a kind=season CTA in the same commit and
    broadcasts the "" clear. Blocking kinds are never touched here."""

    async def test_review_park_clears_season_prompt(self, tmp_path, monkeypatch):
        broadcast = AsyncMock()
        monkeypatch.setattr(ws_manager, "broadcast_job_update", broadcast)
        job_id = await _seed_job(
            [
                (0, "S01E01", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            detected_season=None,
            identity_prompt_json=SEASON_PROMPT,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert job.identity_prompt_json is None
        # ONE combined message: new state + review_reason + the "" CTA clear
        # (transition broadcasts with broadcast=False, so no separate clear).
        broadcast.assert_awaited_once_with(
            job_id,
            JobState.REVIEW_NEEDED.value,
            review_reason="1 title(s) need manual episode assignment",
            identity_prompt_json="",
        )

    async def test_no_subtitles_park_clears_season_prompt(self, tmp_path, monkeypatch):
        broadcast = AsyncMock()
        monkeypatch.setattr(ws_manager, "broadcast_job_update", broadcast)
        # subtitle_status="failed" + zero matches → the #370 honest-review park.
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            detected_season=None,
            subtitle_status="failed",
            identity_prompt_json=SEASON_PROMPT,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert job.identity_prompt_json is None
        # ONE combined message carrying the #370 honest-review reason + "" clear.
        broadcast.assert_awaited_once()
        args, kwargs = broadcast.call_args
        assert args[0] == job_id
        assert args[1] == JobState.REVIEW_NEEDED.value
        assert kwargs["identity_prompt_json"] == ""
        assert "no reference subtitles" in kwargs["review_reason"]

    async def test_review_park_leaves_name_prompt_for_answer_endpoints(self, tmp_path, monkeypatch):
        # Blocking prompts belong to the B4/B5 stall-path machinery — the
        # matching-outcome park must not clear them.
        broadcast = AsyncMock()
        monkeypatch.setattr(ws_manager, "broadcast_job_update", broadcast)
        job_id = await _seed_job(
            [
                (0, "S01E01", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            detected_season=None,
            identity_prompt_json=NAME_PROMPT,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert job.identity_prompt_json == NAME_PROMPT
        broadcast.assert_not_awaited()

    async def test_review_park_with_malformed_prompt_json_leaves_it_and_does_not_crash(
        self, tmp_path, monkeypatch
    ):
        # prompt_kind() returns None for unparseable JSON, so _park_in_review
        # treats it like "no season CTA": the park proceeds, the payload is
        # left for the fail-closed B4/B5 machinery, and no extra clear is sent.
        broadcast = AsyncMock()
        monkeypatch.setattr(ws_manager, "broadcast_job_update", broadcast)
        job_id = await _seed_job(
            [
                (0, "S01E01", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            detected_season=None,
            identity_prompt_json="{not valid json",
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert job.identity_prompt_json == "{not valid json"
        broadcast.assert_not_awaited()

    async def test_review_park_without_prompt_broadcasts_nothing_extra(self, tmp_path, monkeypatch):
        # Scope: asserts _park_in_review itself emits no EXTRA broadcast (the
        # patched ws_manager.broadcast_job_update used for the "" CTA clear).
        # The transition_to_review state change broadcasts through the state
        # machine's own broadcaster, which is not patched or asserted here.
        broadcast = AsyncMock()
        monkeypatch.setattr(ws_manager, "broadcast_job_update", broadcast)
        job_id = await _seed_job(
            [
                (0, "S01E01", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        broadcast.assert_not_awaited()


@pytest.mark.unit
class TestDetectWrongShow:
    """The pure wrong-show signal: a whole TV disc that matched NOTHING against
    its reference, plus a same-name twin, means the disc was identified as the
    wrong same-named show (e.g. Frasier 1993 corpus vs a 2023-revival disc)."""

    def _job(self, **kw):
        base = dict(
            drive_id="E:",
            volume_label="FRASIER_S1D1",
            content_type=ContentType.TV,
            tmdb_id=3452,
            tmdb_name="Frasier",
            candidates_json=FRASIER_CANDS,
            subtitle_status="completed",
        )
        base.update(kw)
        return DiscJob(**base)

    def _ttl(self, idx, matched_episode=None, is_extra=False, is_selected=True):
        return DiscTitle(
            job_id=1,
            title_index=idx,
            duration_seconds=1380,
            matched_episode=matched_episode,
            is_extra=is_extra,
            is_selected=is_selected,
            state=TitleState.REVIEW,
        )

    def test_all_zero_match_with_twin_detects_and_names_twin(self):
        titles = [self._ttl(0), self._ttl(1), self._ttl(2)]
        res = _detect_wrong_show(self._job(), titles)
        assert res is not None
        assert res["twin"]["tmdb_id"] == 195241
        assert res["twin"]["year"] == "2023"
        assert res["unmatched"] == 3

    def test_none_when_any_title_matched(self):
        titles = [self._ttl(0), self._ttl(1, matched_episode="S01E02"), self._ttl(2)]
        assert _detect_wrong_show(self._job(), titles) is None

    def test_none_without_persisted_twin(self):
        titles = [self._ttl(0), self._ttl(1)]
        assert _detect_wrong_show(self._job(candidates_json=None), titles) is None

    def test_none_when_only_one_episode_candidate(self):
        titles = [self._ttl(0)]
        assert _detect_wrong_show(self._job(), titles) is None

    def test_excludes_extras_from_candidate_count(self):
        # 1 real episode candidate + 2 extras -> below the >=2 episode floor.
        titles = [self._ttl(0), self._ttl(1, is_extra=True), self._ttl(2, is_extra=True)]
        assert _detect_wrong_show(self._job(), titles) is None

    def test_none_for_movie(self):
        titles = [self._ttl(0), self._ttl(1)]
        assert _detect_wrong_show(self._job(content_type=ContentType.MOVIE), titles) is None

    def test_none_when_subtitles_never_delivered(self):
        # #370 (Eureka D3): the download never started -> status None. With no
        # reference corpus, all-unmatched is the expected outcome for the RIGHT
        # show too — naming the twin would mislead.
        titles = [self._ttl(0), self._ttl(1), self._ttl(2)]
        assert _detect_wrong_show(self._job(subtitle_status=None), titles) is None

    def test_none_when_subtitle_download_failed(self):
        titles = [self._ttl(0), self._ttl(1)]
        assert _detect_wrong_show(self._job(subtitle_status="failed"), titles) is None

    def test_partial_download_still_detects(self):
        # A partial corpus is still a corpus — the aggregate signal stands.
        titles = [self._ttl(0), self._ttl(1)]
        assert _detect_wrong_show(self._job(subtitle_status="partial"), titles) is not None

    def test_none_when_every_title_was_refused_for_references(self):
        titles = [self._ttl(0), self._ttl(1), self._ttl(2)]
        refusal = {
            "error": REFERENCES_UNREADABLE_ERROR_CODE,
            "usable_references": 1,
            "total_references": 1,
        }
        for t in titles:
            t.match_details = json.dumps(refusal)
        assert _detect_wrong_show(self._job(), titles) is None

    def test_still_detects_when_only_some_titles_were_refused(self):
        titles = [self._ttl(0), self._ttl(1), self._ttl(2)]
        titles[0].match_details = json.dumps({"error": REFERENCES_UNREADABLE_ERROR_CODE})
        assert _detect_wrong_show(self._job(), titles) is not None


@pytest.mark.unit
class TestWrongShowRoutingInCompletion:
    """check_job_completion must surface the wrong-show review (naming the twin)
    instead of the generic "needs manual episode assignment" message."""

    async def test_all_zero_match_with_twin_routes_to_wrong_show_review(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
                (2, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=3452,
            candidates_json=FRASIER_CANDS,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "Frasier" in job.review_reason
        assert "2023" in job.review_reason
        assert "re-identify" in job.review_reason.lower()
        coord.finalize_disc_job.assert_not_called()

    async def test_wrong_show_clears_review_pass_counter(self, tmp_path):
        # The wrong-show branch fires only after the review-escalation ladder is
        # EXHAUSTED, where _maybe_escalate_reviews intentionally leaves
        # _review_passes pinned at max (so re-entries bail). REVIEW_NEEDED isn't
        # terminal, so reset_conflict_passes never fires — the wrong-show block
        # must clear it, else a re-identify to the right show skips deep re-match.
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=3452,
            candidates_json=FRASIER_CANDS,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        # A non-None rematch callback so _maybe_escalate_reviews doesn't take its
        # early "no callback" branch (which clears the counter itself); a pinned
        # counter forces the exhausted-ladder branch that LEAVES it set.
        coord._rematch_title = AsyncMock()
        coord._review_passes[job_id] = 999

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        coord._rematch_title.assert_not_awaited()  # ladder exhausted, no dispatch
        assert job_id not in coord._review_passes

    async def test_partial_match_keeps_generic_review_reason(self, tmp_path):
        # One title matched -> not a wrong-show disc; keep the generic message.
        job_id = await _seed_job(
            [
                (0, "S01E01", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=3452,
            candidates_json=FRASIER_CANDS,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "manual episode assignment" in job.review_reason

    async def test_true_wrong_show_does_single_full_pass_not_three(self, tmp_path):
        # A genuine same-name wrong-show disc: every selected episode candidate
        # matched NOTHING (wrong reference corpus) and a same-name twin is
        # persisted. The old flow burned the whole 37→73→full review-escalation
        # ladder against that wrong corpus before the wrong-show branch fired —
        # up to 3 wasted ASR passes. The new flow does ONE decisive full-coverage
        # confirming pass; if it STILL matches nothing, wrong-show fires.
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=3452,
            candidates_json=FRASIER_CANDS,
            duration=3000,  # raw full = 101; snapped UP to lattice = 145, distinct from 37/73
        )
        _, seeded = await _load(job_id)
        # snap UP (coverage floor — pass must see ~everything).
        full = snap_to_lattice_level(_full_coverage_points(list(seeded.values())))

        depths: list[int] = []

        async def fake_rematch(
            jid, tid, source_preference=None, num_points=None, min_vote_count=None
        ):
            # Wrong corpus: the re-match finds nothing, so the title stays
            # unmatched in REVIEW (we deliberately don't resolve it).
            depths.append(num_points)

        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        coord._rematch_title = fake_rematch

        # Pass 1: a single full-coverage confirming dispatch, NOT the shallow
        # 37/73 tiers the ladder would have wasted first.
        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)
        job, _ = await _load(job_id)
        assert job.state == JobState.MATCHING  # held for the confirming pass
        assert depths == [full, full]

        # Re-entry: the confirming pass still matched nothing → wrong-show fires.
        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)
        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "2023" in job.review_reason
        assert "re-identify" in job.review_reason.lower()
        # No further escalation, and never the wasteful shallow tiers.
        assert depths == [full, full]
        assert 37 not in depths and 73 not in depths
        coord.finalize_disc_job.assert_not_called()

    async def test_legit_hard_twin_disc_resolves_on_confirming_pass(self, tmp_path):
        # The false-positive the after-escalation placement guards against: a
        # LEGITIMATE but hard disc of a twin-having show whose initial match left
        # every episode unmatched. The confirming full-coverage pass DOES match
        # (it really is this show, just hard), so wrong-show must NOT fire — and
        # the disc must still get its deep re-match (approaches that simply skip
        # escalation would deny it).
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=3452,
            candidates_json=FRASIER_CANDS,
            duration=3000,
        )
        _, seeded = await _load(job_id)
        # snap UP (coverage floor — pass must see ~everything).
        full = snap_to_lattice_level(_full_coverage_points(list(seeded.values())))

        depths: list[int] = []

        async def fake_rematch(
            jid, tid, source_preference=None, num_points=None, min_vote_count=None
        ):
            depths.append(num_points)

        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        coord._rematch_title = fake_rematch

        # Pass 1: single full-coverage confirming dispatch (deep re-match, not denied).
        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)
        job, _ = await _load(job_id)
        assert job.state == JobState.MATCHING
        assert depths == [full, full]
        coord.finalize_disc_job.assert_not_called()

        # The confirming pass found the right episodes (it really is this show).
        async with _unit_session_factory() as session:
            titles = (
                (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
                .scalars()
                .all()
            )
            for i, t in enumerate(titles):
                t.state = TitleState.MATCHED
                t.matched_episode = f"S01E0{i + 1}"
            await session.commit()

        # Re-entry: no longer all-None → wrong-show must NOT fire; disc finalizes.
        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)
        job, titles = await _load(job_id)
        assert job.state != JobState.REVIEW_NEEDED
        coord.finalize_disc_job.assert_awaited()
        # It got exactly its one deep pass — never re-escalated, never the
        # shallow tiers.
        assert depths == [full, full]
        assert 37 not in depths and 73 not in depths
        assert all(t.state == TitleState.MATCHED for t in titles.values())


@pytest.mark.unit
class TestNoReferenceSubtitlesRouting:
    """All-unmatched + the subtitle pipeline never delivered references (#370):
    route straight to review with an honest, actionable reason — no twin
    advisory, no deep re-match escalation against an empty corpus."""

    async def test_routes_to_honest_review_reason(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=4620,
            candidates_json=EUREKA_CANDS,
            subtitle_status=None,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "no reference subtitles" in job.review_reason.lower()
        # No misleading twin advisory…
        assert "2022" not in (job.review_reason or "")
        # …and no escalation pass was dispatched against the empty corpus.
        assert coord._review_passes.get(job_id) is None
        coord.finalize_disc_job.assert_not_called()

    async def test_failed_download_also_gets_honest_reason(self, tmp_path):
        job_id = await _seed_job(
            [(0, None, None, TitleState.REVIEW), (1, None, None, TitleState.REVIEW)],
            staging=str(tmp_path),
            subtitle_status="failed",
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "no reference subtitles" in job.review_reason.lower()

    async def test_completed_subtitles_keep_normal_review_routing(self, tmp_path):
        # With a delivered corpus and no twin, the generic review path is intact.
        job_id = await _seed_job(
            [(0, None, None, TitleState.REVIEW), (1, None, None, TitleState.REVIEW)],
            staging=str(tmp_path),
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "manual episode assignment" in job.review_reason


@pytest.mark.unit
class TestEpisodeOrderingProjection:
    """The #200 invariant: output ordering changes the FILENAME on disk only.
    matched_episode (the canonical identity + fingerprint-network key source)
    must stay in TMDB aired order through finalization."""

    async def test_dvd_ordering_projects_file_but_keeps_matched_episode_canonical(
        self, tmp_path, monkeypatch
    ):
        from app.models import AppConfig, ShowOrderingPreference

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        # get_config_sync (sync DB) drives the organizer's library path + naming.
        monkeypatch.setattr(
            "app.services.config_service.get_config_sync",
            lambda: AppConfig(library_tv_path=str(tv_lib), tmdb_api_key="k"),
        )
        # Stand in for the TMDB projection: canonical S01E11 ("Serenity") -> DVD S01E01.
        monkeypatch.setattr(
            "app.core.episode_ordering.project_episode",
            lambda show_id, ordering, s, e, key: (1, 1) if (s, e) == (1, 11) else (s, e),
        )

        f0 = tmp_path / "show_t00.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(0, "S01E11", str(f0), TitleState.MATCHED)],
            staging=str(tmp_path),
            tmdb_id=1437,
        )
        # Pin the show to DVD ordering; group pre-resolved so no TMDB call fires.
        async with _unit_session_factory() as session:
            session.add(
                ShowOrderingPreference(tmdb_id=1437, ordering="dvd", episode_group_id="grp_dvd")
            )
            await session.commit()

        await _make_coord().finalize_disc_job(job_id)

        _job, titles = await _load(job_id)
        t = titles[0]
        assert t.state == TitleState.COMPLETED
        # INVARIANT: canonical identity is untouched (fingerprint key stays aired).
        assert t.matched_episode == "S01E11"
        # ...but the file on disk uses the DVD number.
        assert (tv_lib / "Some Show" / "Season 01" / "Some Show - S01E01.mkv").exists()
        assert t.organized_to.endswith("Some Show - S01E01.mkv")
        # Audit records what was applied.
        assert t.episode_ordering == "dvd"
        assert t.episode_group_id == "grp_dvd"

    async def test_aired_default_files_canonically_without_projecting(self, tmp_path, monkeypatch):
        from unittest.mock import Mock

        from app.models import AppConfig

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        monkeypatch.setattr(
            "app.services.config_service.get_config_sync",
            lambda: AppConfig(library_tv_path=str(tv_lib)),
        )
        proj = Mock()
        monkeypatch.setattr("app.core.episode_ordering.project_episode", proj)

        f0 = tmp_path / "show_t00.mkv"
        f0.write_text("")
        # tmdb_id set, but no per-show pref and global default is "aired".
        job_id = await _seed_job(
            [(0, "S01E11", str(f0), TitleState.MATCHED)],
            staging=str(tmp_path),
            tmdb_id=1437,
        )

        await _make_coord().finalize_disc_job(job_id)

        _job, titles = await _load(job_id)
        t = titles[0]
        assert t.matched_episode == "S01E11"
        assert (tv_lib / "Some Show" / "Season 01" / "Some Show - S01E11.mkv").exists()
        assert t.episode_ordering is None
        # aired is the identity path — the projection is never invoked.
        assert proj.call_count == 0

    @pytest.mark.parametrize(
        ("code", "picked_for_show", "filed_as"),
        [
            # #1008: a global DVD default must not turn a retail volume into a season.
            ("S03E13", False, ("Season 03", "S03E13")),
            ("S03E25", False, ("Season 03", "S03E25")),
            # Picked for this show in review, the volume numbering is what was asked for.
            ("S03E13", True, ("Season 04", "S04E01")),
        ],
    )
    async def test_volume_based_dvd_group_needs_a_per_show_choice(
        self, tmp_path, monkeypatch, code, picked_for_show, filed_as
    ):
        from app.models import AppConfig, ShowOrderingPreference
        from tests.fixtures.volume_dvd_group import TMNT, patch_tmdb

        tv_lib = tmp_path / "TV"
        tv_lib.mkdir()
        monkeypatch.setattr(
            "app.services.config_service.get_config_sync",
            lambda: AppConfig(library_tv_path=str(tv_lib), tmdb_api_key="k"),
        )
        patch_tmdb(monkeypatch)

        f0 = tmp_path / "B1_t00.mkv"
        f0.write_text("")
        job_id = await _seed_job(
            [(0, code, str(f0), TitleState.MATCHED)], staging=str(tmp_path), tmdb_id=TMNT
        )
        async with _unit_session_factory() as session:
            config = (await session.execute(select(AppConfig).limit(1))).scalar_one_or_none()
            if config is None:
                config = AppConfig()
                session.add(config)
            config.tmdb_api_key = "k"
            config.episode_ordering_preference = "dvd"
            if picked_for_show:
                session.add(ShowOrderingPreference(tmdb_id=TMNT, ordering="dvd"))
            await session.commit()

        await _make_coord().finalize_disc_job(job_id)

        _job, titles = await _load(job_id)
        season, number = filed_as
        assert titles[0].matched_episode == code
        assert (tv_lib / "Some Show" / season / f"Some Show - {number}.mkv").exists()
        assert titles[0].episode_ordering == ("dvd" if picked_for_show else None)


@pytest.mark.unit
class TestApplyDecisionFields:
    def test_clears_is_extra_on_real_episode(self):
        t = DiscTitle(job_id=1, title_index=0, is_extra=True, matched_episode="extra")
        FinalizationCoordinator._apply_decision_fields(t, "S01E03", None)
        assert t.matched_episode == "S01E03"
        assert t.is_extra is False

    def test_keeps_is_extra_for_extra_code(self):
        t = DiscTitle(job_id=1, title_index=0, matched_episode=None)
        FinalizationCoordinator._apply_decision_fields(t, "extra", None)
        assert t.is_extra is True


@pytest.mark.unit
class TestOrderingProjectionNamespaceGuard:
    """The episode-ordering projection (#200) is the only code that DEREFERENCES a
    matched episode code: it looks the canonical (season, episode) up in a TMDB
    episode group. That is only sound when the code really is a canonical TMDB
    coordinate.

    Dexter's Laboratory is the counter-example. The matcher returned S01E01 from a
    13-entry half-hour corpus, the projection read it as canonical segment 1 of a
    38-entry season, and the DVD group mapped that to position 19 -- so a track the
    review page called S01E01 was filed as S01E19.mkv. When the corpus and the
    roster disagree on the season's size, the code is not a coordinate in the
    group's space and the projection must not run.
    """

    def _details(self, **extra) -> str:
        return json.dumps({"episode": "S1E1", **extra})

    def test_tvdb_pref_on_tmdb_numbered_job_records_aired(self):
        from app.services.finalization_coordinator import _ordering_for_title

        assert _ordering_for_title(self._details(), "tvdb", "tmdb") == "aired"
        assert _ordering_for_title(self._details(), "tvdb", "tvdb") == "tvdb"

    def test_tvdb_job_is_never_projected_even_if_the_show_now_prefers_dvd(self):
        """A TVDB-numbered job's codes are TheTVDB coordinates; a TMDB episode
        group cannot resolve them, whatever the show preference says later."""
        from app.services.finalization_coordinator import _ordering_for_title

        assert _ordering_for_title(self._details(), "dvd", "tvdb") == "tvdb"
        assert _ordering_for_title(self._details(), "aired", "tvdb") == "tvdb"

    def test_mismatched_namespace_falls_back_to_aired(self):
        from app.services.finalization_coordinator import _ordering_for_title

        assert _ordering_for_title(self._details(reference_count=13, roster_size=38), "dvd") == (
            "aired"
        )

    def test_matching_namespace_keeps_the_chosen_ordering(self):
        from app.services.finalization_coordinator import _ordering_for_title

        assert _ordering_for_title(self._details(reference_count=26, roster_size=26), "dvd") == (
            "dvd"
        )

    def test_unknown_counts_keep_the_chosen_ordering(self):
        # Results predating the counts must not silently lose the user's ordering.
        from app.services.finalization_coordinator import _ordering_for_title

        assert _ordering_for_title(self._details(), "dvd") == "dvd"

    def test_aired_is_unaffected(self):
        from app.services.finalization_coordinator import _ordering_for_title

        assert _ordering_for_title(self._details(reference_count=13, roster_size=38), "aired") == (
            "aired"
        )

    def test_malformed_details_keep_the_chosen_ordering(self):
        from app.services.finalization_coordinator import _ordering_for_title

        assert _ordering_for_title("not json", "dvd") == "dvd"
        assert _ordering_for_title(None, "dvd") == "dvd"


@pytest.mark.unit
class TestDetectWrongSeason:
    """The pure wrong-season signal: a whole TV disc that matched NOTHING against
    the season its LABEL claimed.

    A disc's "Season 3" is the publisher's season, not TMDB's. For a show whose
    DVD structure diverges from its broadcast structure (Dexter's Laboratory: DVD
    season 3 is canonically season 2, episodes 37-75) the labelled season sends
    matching at a reference corpus holding entirely different episodes, and every
    track comes back at the noise floor.
    """

    def _job(self, **kw):
        base = dict(
            drive_id="import",
            volume_label="SEASON_3",
            content_type=ContentType.TV,
            tmdb_id=4229,
            tmdb_name="Dexter's Laboratory",
            detected_season=3,
            subtitle_status="partial",
        )
        base.update(kw)
        return DiscJob(**base)

    def _ttl(self, idx, matched_episode=None, is_extra=False, match_details=None):
        return DiscTitle(
            job_id=1,
            title_index=idx,
            duration_seconds=1340,
            matched_episode=matched_episode,
            is_extra=is_extra,
            is_selected=True,
            match_details=match_details,
            state=TitleState.REVIEW,
        )

    def test_whole_disc_unmatched_against_labelled_season_is_detected(self):
        from app.services.finalization_coordinator import _detect_wrong_season

        assert _detect_wrong_season(self._job(), [self._ttl(0), self._ttl(1), self._ttl(2)])

    def test_not_detected_when_any_title_matched(self):
        from app.services.finalization_coordinator import _detect_wrong_season

        titles = [self._ttl(0), self._ttl(1, matched_episode="S03E02"), self._ttl(2)]
        assert not _detect_wrong_season(self._job(), titles)

    def test_not_detected_without_a_pinned_season(self):
        # Already searching every season: there is nothing left to unpin.
        from app.services.finalization_coordinator import _detect_wrong_season

        titles = [self._ttl(0), self._ttl(1)]
        assert not _detect_wrong_season(self._job(detected_season=None), titles)

    def test_not_detected_for_movie(self):
        from app.services.finalization_coordinator import _detect_wrong_season

        titles = [self._ttl(0), self._ttl(1)]
        assert not _detect_wrong_season(self._job(content_type=ContentType.MOVIE), titles)

    def test_not_detected_when_subtitles_never_delivered(self):
        # No corpus at all: zero matches is expected for the RIGHT season too, so
        # re-matching against every season would just burn passes (#370).
        from app.services.finalization_coordinator import _detect_wrong_season

        titles = [self._ttl(0), self._ttl(1)]
        assert not _detect_wrong_season(self._job(subtitle_status=None), titles)

    def test_not_detected_when_every_title_was_refused_for_references(self):
        from app.services.finalization_coordinator import _detect_wrong_season

        refused = json.dumps({"error": REFERENCES_UNREADABLE_ERROR_CODE})
        titles = [self._ttl(0, match_details=refused), self._ttl(1, match_details=refused)]
        assert not _detect_wrong_season(self._job(), titles)

    def test_not_detected_with_a_single_episode_candidate(self):
        from app.services.finalization_coordinator import _detect_wrong_season

        assert not _detect_wrong_season(self._job(), [self._ttl(0)])

    def test_extras_are_excluded_from_the_candidate_count(self):
        from app.services.finalization_coordinator import _detect_wrong_season

        titles = [self._ttl(0), self._ttl(1, is_extra=True), self._ttl(2, is_extra=True)]
        assert not _detect_wrong_season(self._job(), titles)


@pytest.mark.unit
class TestWrongSeasonRetryInCompletion:
    """A disc that matched nothing against its labelled season is re-matched across
    every season before being handed to a human. The cross-season path already
    exists for unknown-season discs; the label was simply never allowed to be wrong.
    """

    async def _exhausted_coord(self, job_id):
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        coord._rematch_title = AsyncMock()
        # The season retry sits AFTER the review-escalation ladder, so pin the
        # ladder as exhausted to reach it (mirrors the real sequence: deeper
        # passes against the labelled season first, then question the season).
        coord._review_passes[job_id] = 999
        return coord

    async def test_unmatched_disc_unpins_season_and_redispatches(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
                (2, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=4229,
            detected_season=3,
        )
        coord = await self._exhausted_coord(job_id)

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, titles = await _load(job_id)
        assert job.detected_season is None
        assert job.state == JobState.MATCHING
        assert coord._rematch_title.await_count == 3
        coord.finalize_disc_job.assert_not_called()
        # The ladder is reset so the cross-season results get their own passes.
        assert job_id not in coord._review_passes

    async def test_retry_happens_once_per_job(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=4229,
            detected_season=3,
        )
        coord = await self._exhausted_coord(job_id)

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)
        coord._rematch_title.reset_mock()
        coord._review_passes[job_id] = 999

        # Cross-season matching also came back empty: hand it to a human rather
        # than looping. detected_season is already None, so the detector is silent.
        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        coord._rematch_title.assert_not_awaited()

    async def test_partially_matched_disc_is_not_retried(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, "S03E01", None, TitleState.MATCHED),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=4229,
            detected_season=3,
        )
        coord = await self._exhausted_coord(job_id)

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.detected_season == 3
        coord._rematch_title.assert_not_awaited()


@pytest.mark.unit
class TestWrongSeasonVsWrongShowPrecedence:
    """Both detectors fire on the same observation (zero matches disc-wide). The
    one carrying a corroborating artifact -- a persisted same-name twin -- wins.
    """

    async def test_persisted_twin_takes_wrong_show_not_a_season_sweep(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=3452,
            candidates_json=FRASIER_CANDS,
            detected_season=1,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        coord._rematch_title = AsyncMock()
        coord._review_passes[job_id] = 999

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "re-identify" in job.review_reason.lower()
        # The season was never distrusted: the show is the better explanation.
        assert job.detected_season == 1
        coord._rematch_title.assert_not_awaited()
        assert job_id not in coord._season_retries


@pytest.mark.unit
class TestWrongSeasonRetryClearsBeforeDispatch:
    """The cleared season must be COMMITTED before the first title is dispatched.

    ``rematch_single_title`` is fire-and-forget: it awaits a commit and a
    websocket broadcast before it reaches ``asyncio.create_task``, so those awaits
    are suspension points. A task created for title N can therefore start running
    -- and take its own fresh read of ``detected_season`` -- while the loop is
    still dispatching title N+1. Clearing the season after the loop would leave
    the first titles matching against the very season that matched nothing, which
    is the bug this retry exists to fix.
    """

    async def test_every_dispatch_sees_the_cleared_season(self, tmp_path):
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
                (2, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=4229,
            detected_season=3,
        )
        seen: list[int | None] = []

        async def _spy_rematch(jid, tid, **kw):
            # Stand in for the background match task's first fresh read of the
            # job row, and yield the way the real dispatch does.
            await asyncio.sleep(0)
            async with _unit_session_factory() as s:
                job = await s.get(DiscJob, jid)
                seen.append(job.detected_season)

        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        coord._rematch_title = _spy_rematch
        coord._review_passes[job_id] = 999

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        assert seen == [None, None, None], f"a dispatched title read a stale season: {seen}"

    async def test_season_is_restored_when_nothing_could_be_dispatched(self, tmp_path):
        # Every title's staging file is gone. The sweep achieved nothing, so the
        # job must look exactly as it did before rather than losing its season.
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            tmdb_id=4229,
            detected_season=3,
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()
        coord._rematch_title = AsyncMock(side_effect=ValueError("staging file missing"))
        coord._review_passes[job_id] = 999

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.detected_season == 3
        assert job.state == JobState.REVIEW_NEEDED


@pytest.mark.unit
class TestLanguageRefusedDisc:
    """A disc of language-refused tracks is not a wrong show or season (#241)."""

    _job = TestDetectWrongShow._job

    @staticmethod
    def _refused_title(idx, langs=("ja",)):
        from app.matcher.subtitle_utils import AUDIO_LANGUAGE_ERROR_CODE

        return DiscTitle(
            job_id=1,
            title_index=idx,
            duration_seconds=1380,
            state=TitleState.REVIEW,
            match_details=json.dumps(
                {"error": AUDIO_LANGUAGE_ERROR_CODE, "audio_languages": list(langs)}
            ),
        )

    def test_all_foreign_disc_is_not_wrong_show(self):
        titles = [self._refused_title(i) for i in range(3)]
        assert _detect_wrong_show(self._job(), titles) is None

    def test_all_foreign_disc_is_not_cross_season_rerun(self):
        from app.services.finalization_coordinator import _detect_wrong_season

        titles = [self._refused_title(i) for i in range(3)]
        assert _detect_wrong_season(self._job(detected_season=1), titles) is False

    def test_review_reason_names_language(self):
        from app.services.finalization_coordinator import _language_review_summary

        plain = DiscTitle(job_id=1, title_index=2, duration_seconds=1380, state=TitleState.REVIEW)
        titles = [self._refused_title(0), self._refused_title(1, ("ja", "en")), plain]
        assert _language_review_summary(titles) == "2 have no English audio (Japanese)."

    def test_review_reason_without_known_language(self):
        from app.services.finalization_coordinator import _language_review_summary

        assert _language_review_summary([self._refused_title(0, ())]) == ("1 has no English audio.")

    def test_no_summary_when_nothing_refused(self):
        from app.services.finalization_coordinator import _language_review_summary

        plain = DiscTitle(job_id=1, title_index=0, duration_seconds=1380, state=TitleState.REVIEW)
        assert _language_review_summary([plain]) is None

    async def test_completion_review_reason_names_language(self, tmp_path, monkeypatch):
        from app.matcher.subtitle_utils import AUDIO_LANGUAGE_ERROR_CODE

        broadcast = AsyncMock()
        monkeypatch.setattr(ws_manager, "broadcast_job_update", broadcast)
        refusal = json.dumps({"error": AUDIO_LANGUAGE_ERROR_CODE, "audio_languages": ["ja"]})
        job_id = await _seed_job(
            [
                (0, None, None, TitleState.REVIEW),
                (1, None, None, TitleState.REVIEW),
                (2, None, None, TitleState.REVIEW),
            ],
            staging=str(tmp_path),
            match_details_by_idx={0: refusal, 1: refusal},
        )
        coord = _make_coord()
        coord.finalize_disc_job = AsyncMock()

        async with _unit_session_factory() as session:
            await coord.check_job_completion(session, job_id)

        job, _ = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert job.review_reason == (
            "3 title(s) need manual episode assignment. 2 have no English audio (Japanese)."
        )
