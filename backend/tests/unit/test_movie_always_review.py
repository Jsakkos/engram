"""``always_review`` holds movie discs too (#937).

TV discs reach the ``always_review`` gate in ``check_job_completion``; a movie never
does, because its tail is ``JobManager._finalize_ripped_movie`` (shared by disc rips
and imports). These pin that a movie with the setting on parks in REVIEW_NEEDED
before anything moves, and that the review page can then finish it.
"""

import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.models import DiscJob, JobState
from app.models.app_config import AppConfig
from app.models.disc_job import ContentType, DiscTitle, TitleState
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_movie_review_conflict import (
    _make_coord,
    _patch_session_and_ws,  # noqa: F401 (autouse fixture)
    job_manager_module,  # noqa: F401 (pytest fixture)
)

organizer_module = importlib.import_module("app.core.organizer")
config_service_module = importlib.import_module("app.services.config_service")


@pytest.fixture
def cfg(monkeypatch):
    cfg = SimpleNamespace(
        always_review=True,
        conflict_resolution_default="ask",
        extras_policy="keep",
        analyst_movie_min_duration=4800,
        tmdb_api_key="",
    )

    async def _cfg():
        return cfg

    monkeypatch.setattr(config_service_module, "get_config", _cfg)
    return cfg


def _organize_ok(monkeypatch, main: Path, mapping: dict | None = None) -> Mock:
    m = Mock(
        return_value={
            "success": True,
            "main_file": main,
            "extras": list((mapping or {}).values()),
            "extras_mapping": mapping or {},
            "error": None,
        }
    )
    monkeypatch.setattr(organizer_module.movie_organizer, "organize", m)
    monkeypatch.setattr(organizer_module, "organize_movie", m)
    return m


async def _seed(tmp_path, *, drive_id="/dev/sr0", state=JobState.RIPPING, specs):
    """specs: (index, minutes, is_extra). Every title is ripped and MATCHED."""
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id=drive_id,
            volume_label="AP_MAN_OF_MYSTERY_BD01",
            content_type=ContentType.MOVIE,
            state=state,
            detected_title="Austin Powers: International Man of Mystery",
            tmdb_name="Austin Powers: International Man of Mystery",
            tmdb_year=1997,
            staging_path=str(tmp_path),
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        titles = []
        for index, minutes, is_extra in specs:
            f = tmp_path / f"title_t{index:02d}.mkv"
            f.write_bytes(b"x")
            t = DiscTitle(
                job_id=job.id,
                title_index=index,
                duration_seconds=int(minutes * 60),
                file_size_bytes=int(minutes * 60 * 4_000_000),
                is_selected=True,
                is_extra=is_extra,
                output_filename=str(f),
                state=TitleState.MATCHED,
            )
            session.add(t)
            titles.append(t)
        await session.commit()
        for t in titles:
            await session.refresh(t)
        return job.id, [t.id for t in titles]


async def _titles(ids):
    async with _unit_session_factory() as session:
        return [await session.get(DiscTitle, i) for i in ids]


async def _job(job_id):
    async with _unit_session_factory() as session:
        return await session.get(DiscJob, job_id)


async def _finalize(jm, job_id, tmp_path, monkeypatch, **kwargs):
    monkeypatch.setattr(jm.job_manager._matching, "get_discdb_mappings", lambda _job_id: [])
    await jm.job_manager._finalize_ripped_movie(
        job_id,
        tmp_path,
        "AP_MAN_OF_MYSTERY_BD01",
        "Austin Powers: International Man of Mystery",
        **kwargs,
    )


class TestRippedMovieHeld:
    async def test_single_title_disc_parks_instead_of_completing(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        """Job 77: one 5375s title, always_review on, went straight to COMPLETED."""
        organize = _organize_ok(monkeypatch, tmp_path / "lib" / "Austin Powers (1997).mkv")
        job_id, ids = await _seed(tmp_path, specs=[(0, 89.6, False)])

        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)

        organize.assert_not_called()
        job = await _job(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "Manual review" in (job.review_reason or "")
        (feature,) = await _titles(ids)
        # The feature stays selectable: not organized, not REVIEW (that would
        # read as a held extra or a conflict on the review page).
        assert feature.state == TitleState.MATCHED
        assert feature.organized_to is None
        assert Path(feature.output_filename).exists()

    async def test_setting_off_still_completes(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        cfg.always_review = False
        organize = _organize_ok(monkeypatch, tmp_path / "lib" / "Austin Powers (1997).mkv")
        job_id, _ = await _seed(tmp_path, specs=[(0, 89.6, False)])

        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)

        organize.assert_called_once()
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_kept_extras_are_held_so_review_files_them(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        """Under "keep" an extra is MATCHED; the review's Select deletes every
        other non-held rip, so the hold must mark extras as held (kept unless
        discarded) or confirming the feature would throw the extras away."""
        organize = _organize_ok(monkeypatch, tmp_path / "lib" / "Austin Powers (1997).mkv")
        job_id, ids = await _seed(tmp_path, specs=[(0, 89.6, False), (1, 15, False)])

        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)

        organize.assert_not_called()
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
        feature, extra = await _titles(ids)
        assert feature.is_selected and not feature.is_extra
        assert feature.state == TitleState.MATCHED
        assert extra.is_extra and extra.state == TitleState.REVIEW

    async def test_refused_transition_organizes_with_extras_untouched(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        """If REVIEW_NEEDED is refused, the disc organizes as if no hold ran: the
        extras must not be left REVIEW (they would miss Extras/) and the review
        reason must not stick to a job that never parked."""

        async def _refuse(job, session, reason=None, broadcast=True):
            return False

        monkeypatch.setattr(job_manager_module.state_machine, "transition_to_review", _refuse)
        organize = _organize_ok(monkeypatch, tmp_path / "lib" / "Austin Powers (1997).mkv")
        job_id, ids = await _seed(tmp_path, specs=[(0, 89.6, False), (1, 15, False)])

        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)

        organize.assert_called_once()
        assert organize.call_args.kwargs["move_extras"] is True
        job = await _job(job_id)
        assert job.state == JobState.COMPLETED
        assert job.review_reason is None
        _, extra = await _titles(ids)
        assert extra.is_extra
        assert extra.state == TitleState.COMPLETED

    async def test_review_page_finishes_the_held_disc(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        job_id, ids = await _seed(tmp_path, specs=[(0, 89.6, False), (1, 15, False)])
        _organize_ok(monkeypatch, tmp_path / "unused.mkv")
        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

        extra_file = tmp_path / "title_t01.mkv"
        main = tmp_path / "lib" / "Austin Powers (1997).mkv"
        extra_dest = tmp_path / "lib" / "Extras" / "Extra 1.mkv"
        _organize_ok(monkeypatch, main, {extra_file.name: extra_dest})

        await _make_coord().apply_review(job_id, ids[0])

        feature, extra = await _titles(ids)
        assert (await _job(job_id)).state == JobState.COMPLETED
        assert feature.state == TitleState.COMPLETED
        assert feature.organized_to == str(main)
        assert extra.state == TitleState.COMPLETED
        assert extra.organized_to == str(extra_dest)
        # The extra's rip was not deleted as an "unselected cut".
        assert extra_file.exists()


class TestImportedMovieHeld:
    async def test_import_parks_and_leaves_the_file_in_place(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        """Job 88: a manual movie import with always_review on completed unreviewed."""
        library = tmp_path / "Movies"
        job_id, ids = await _seed(
            tmp_path,
            drive_id="import",
            state=JobState.ORGANIZING,
            specs=[(0, 89.6, False)],
        )

        with patch(
            "app.services.config_service.get_config_sync",
            return_value=AppConfig(library_movies_path=str(library)),
        ):
            await _finalize(job_manager_module, job_id, tmp_path, monkeypatch, import_files=True)

        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
        (feature,) = await _titles(ids)
        assert feature.state == TitleState.MATCHED
        assert Path(feature.output_filename).exists()
        assert not library.exists()


@pytest.mark.unit
async def test_filing_a_movie_leaves_skipped_titles_skipped(
    job_manager_module,  # noqa: F811
    cfg,
    monkeypatch,
    tmp_path,
):
    """A playlist that was never ripped is not reported as completed (#1009)."""
    cfg.always_review = False
    job_id, (film, decoy) = await _seed(tmp_path, specs=[(0, 95, False), (1, 95, False)])
    async with _unit_session_factory() as session:
        row = await session.get(DiscTitle, decoy)
        row.state, row.is_selected, row.output_filename = TitleState.SKIPPED, False, None
        session.add(row)
        await session.commit()
    _organize_ok(monkeypatch, tmp_path / "movie.mkv")
    await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
    assert (await _job(job_id)).state == JobState.COMPLETED
    assert [t.state for t in await _titles([film, decoy])] == [
        TitleState.COMPLETED,
        TitleState.SKIPPED,
    ]
