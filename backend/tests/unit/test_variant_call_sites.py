"""Every TV organize sweep hands a title's variant label to the organizer (#966).

A TV title's ``edition`` is its variant label ("Special Edition", "Commentary",
a hand-labelled ``pt1`` half). The organizer appends it to the filename, so a
sweep that forgets it files the second version onto the first one's path, where
it lands in FILE_EXISTS instead of beside it.
"""

import importlib
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from app.api.websocket import manager as ws_manager
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.finalization_coordinator import FinalizationCoordinator
from app.services.job_state_machine import JobStateMachine
from tests.unit.conftest import _unit_session_factory

organizer_module = importlib.import_module("app.core.organizer")


@pytest.fixture(autouse=True)
def _patch_session_and_ws(monkeypatch):
    monkeypatch.setattr(
        "app.services.finalization_coordinator.async_session", _unit_session_factory
    )

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(ws_manager, "broadcast_job_update", _noop)
    monkeypatch.setattr(ws_manager, "broadcast_title_update", _noop)


def _succeed(src, show, ep, *a, **k):
    return {"success": True, "final_path": f"/library/tv/{show}/{ep}.mkv", "error": None}


@pytest.fixture(params=["library", "default"])
def organize(request, monkeypatch, tmp_path) -> Mock:
    """The TV organize call a sweep makes: ``organize_tv_episode`` when the job has a
    library path, ``tv_organizer.organize`` otherwise. The mock records its kwargs.

    The library root lives under ``tmp_path``: finalize runs a writability preflight on it,
    and a hard-coded ``/library`` is writable on Windows but not on a Linux runner."""
    library = tmp_path / "library" / "tv"
    library.mkdir(parents=True)
    m = Mock(side_effect=_succeed)
    monkeypatch.setattr(organizer_module.tv_organizer, "organize", m)
    monkeypatch.setattr(organizer_module, "organize_tv_episode", m)
    monkeypatch.setattr(
        "app.services.finalization_coordinator._library_path_for_job",
        lambda job, kind: library if request.param == "library" else None,
    )
    return m


def _make_coord() -> FinalizationCoordinator:
    broadcaster = MagicMock()
    broadcaster.broadcast_job_completed = AsyncMock()
    broadcaster.broadcast_job_failed = AsyncMock()
    broadcaster.broadcast_job_state_changed = AsyncMock()
    return FinalizationCoordinator(broadcaster, JobStateMachine(broadcaster))


async def _seed(tmp_path, *, state, job_state, edition=None):
    staged = tmp_path / "show_t00.mkv"
    staged.write_text("")
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="E:",
            volume_label="SHOW_S1D1",
            content_type=ContentType.TV,
            state=job_state,
            detected_title="Some Show",
            detected_season=1,
            staging_path=str(tmp_path),
            subtitle_status="completed",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        title = DiscTitle(
            job_id=job.id,
            title_index=0,
            duration_seconds=1380,
            matched_episode="S01E03" if state != TitleState.REVIEW else None,
            match_confidence=0.8,
            state=state,
            output_filename=str(staged),
            edition=edition,
        )
        session.add(title)
        await session.commit()
        await session.refresh(title)
        return job.id, title.id


async def _load_title(title_id):
    async with _unit_session_factory() as session:
        return await session.get(DiscTitle, title_id)


@pytest.mark.unit
@pytest.mark.parametrize("edition", [None, "Special Edition"])
class TestSweepsForwardTheVariant:
    async def test_automatic_finalize(self, tmp_path, organize, edition):
        job_id, _ = await _seed(
            tmp_path, state=TitleState.MATCHED, job_state=JobState.MATCHING, edition=edition
        )
        await _make_coord().finalize_disc_job(job_id)
        assert organize.call_args.kwargs["variant"] == edition

    async def test_process_matched_titles(self, tmp_path, organize, edition):
        job_id, _ = await _seed(
            tmp_path, state=TitleState.MATCHED, job_state=JobState.REVIEW_NEEDED, edition=edition
        )
        await _make_coord().process_matched_titles(job_id)
        assert organize.call_args.kwargs["variant"] == edition

    async def test_review_batch_finalize(self, tmp_path, organize, edition):
        job_id, title_id = await _seed(
            tmp_path, state=TitleState.REVIEW, job_state=JobState.REVIEW_NEEDED
        )
        decision = {"title_id": title_id, "episode_code": "S01E03"}
        if edition:
            decision["edition"] = edition
        await _make_coord().apply_review_batch(job_id, [decision])
        assert organize.call_args.kwargs["variant"] == edition


@pytest.mark.unit
class TestReviewDecisionVariantLabel:
    async def test_empty_label_clears_a_tv_variant(self, tmp_path, organize):
        job_id, title_id = await _seed(
            tmp_path,
            state=TitleState.REVIEW,
            job_state=JobState.REVIEW_NEEDED,
            edition="Commentary",
        )
        await _make_coord().apply_review_batch(
            job_id, [{"title_id": title_id, "episode_code": "S01E03", "edition": ""}]
        )
        assert organize.call_args.kwargs["variant"] is None
        assert (await _load_title(title_id)).edition is None

    def test_label_is_trimmed_for_tv(self):
        t = DiscTitle(job_id=1, title_index=0)
        FinalizationCoordinator._apply_decision_fields(t, "S01E01", "  pt1 ", is_tv=True)
        assert t.edition == "pt1"

    @pytest.mark.parametrize("label", ["   ", "{}", "???"])
    def test_label_naming_no_variant_is_stored_as_none(self, label):
        t = DiscTitle(job_id=1, title_index=0, edition="Commentary")
        FinalizationCoordinator._apply_decision_fields(t, "S01E01", label, is_tv=True)
        assert t.edition is None

    def test_no_label_leaves_a_tv_variant_alone(self):
        t = DiscTitle(job_id=1, title_index=0, edition="Commentary")
        FinalizationCoordinator._apply_decision_fields(t, "S01E01", None, is_tv=True)
        assert t.edition == "Commentary"

    def test_empty_label_leaves_a_movie_edition_alone(self):
        t = DiscTitle(job_id=1, title_index=0, edition="Extended")
        FinalizationCoordinator._apply_decision_fields(t, None, "", is_tv=False)
        assert t.edition == "Extended"

    def test_changing_the_label_clears_a_stale_conflict_choice(self):
        t = DiscTitle(
            job_id=1, title_index=0, matched_episode="S01E01", conflict_resolution="overwrite"
        )
        FinalizationCoordinator._apply_decision_fields(t, "S01E01", "Commentary", is_tv=True)
        assert t.conflict_resolution is None
