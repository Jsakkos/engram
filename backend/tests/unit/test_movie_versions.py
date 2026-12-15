"""Keeping a second version of a movie beside the feature (#966).

A disc with a 4:3 and a 16:9 copy of the film: the reviewer files one as a
version with its own edition tag, then Selects the other as the feature.
"""

import json

import pytest

from app.models import JobState
from app.models.disc_job import DiscTitle, TitleState
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_movie_bonus_disc import _job, _library_cfg, _seed, _titles, cfg  # noqa: F401
from tests.unit.test_movie_review_conflict import (
    _make_coord,
    _patch_session_and_ws,  # noqa: F401 (autouse fixture)
    job_manager_module,  # noqa: F401 (pytest fixture)
)

FOLDER = "The Dark Knight (2008)"
pytestmark = pytest.mark.usefixtures("cfg")


async def _two_cuts(tmp_path, state=JobState.REVIEW_NEEDED, title_state=TitleState.REVIEW):
    return await _seed(
        tmp_path,
        state=state,
        specs=[
            (0, 152.0, 3000, title_state, False, True),
            (1, 152.0, 2900, title_state, False, False),
        ],
    )


class TestKeepMovieVersion:
    async def test_files_the_version_with_its_edition_and_stays_in_review(self, tmp_path):
        job_id, ids = await _two_cuts(tmp_path)
        library = tmp_path / "lib"

        with _library_cfg(library):
            path = await _make_coord().keep_movie_version(job_id, ids[1], " 4x3 ")

        expected = library / FOLDER / f"{FOLDER} {{edition-4x3}}.mkv"
        assert path == str(expected) and expected.exists()
        _main, version = await _titles(ids)
        assert version.state == TitleState.COMPLETED
        assert version.edition == "4x3"
        assert version.organized_to == str(expected)
        assert json.loads(version.match_details)["kept_version"] is True
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
        # Nothing else moved: the other cut is still waiting in staging.
        assert (tmp_path / "BONUS_t00.mkv").exists()

    async def test_select_afterwards_files_the_feature_and_keeps_the_version(self, tmp_path):
        job_id, ids = await _two_cuts(tmp_path)
        library = tmp_path / "lib"

        with _library_cfg(library):
            coord = _make_coord()
            await coord.keep_movie_version(job_id, ids[1], "4x3")
            await coord.apply_review(job_id, ids[0])

        main, version = await _titles(ids)
        assert main.state == TitleState.COMPLETED
        assert main.organized_to == str(library / FOLDER / f"{FOLDER}.mkv")
        assert version.state == TitleState.COMPLETED  # not marked unselected
        assert "Unselected" not in (version.match_details or "")
        assert (library / FOLDER / f"{FOLDER} {{edition-4x3}}.mkv").exists()
        assert not (library / FOLDER / "Extras").exists()
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_ripped_cuts_are_completed_and_still_work(self, tmp_path):
        """On a movie job COMPLETED means "ripped": the version can still be kept,
        and the Select cleanup still deletes a third cut nobody kept."""
        job_id, ids = await _seed(
            tmp_path,
            state=JobState.REVIEW_NEEDED,
            specs=[
                (0, 152.0, 3000, TitleState.COMPLETED, False, True),
                (1, 152.0, 2900, TitleState.COMPLETED, False, True),
                (2, 150.0, 2800, TitleState.COMPLETED, False, True),
            ],
        )
        library = tmp_path / "lib"
        with _library_cfg(library):
            coord = _make_coord()
            await coord.keep_movie_version(job_id, ids[1], "4x3")
            await coord.apply_review(job_id, ids[0])

        main, version, dropped = await _titles(ids)
        assert main.organized_to == str(library / FOLDER / f"{FOLDER}.mkv")
        assert version.organized_to == str(library / FOLDER / f"{FOLDER} {{edition-4x3}}.mkv")
        assert dropped.state == TitleState.FAILED
        assert not (tmp_path / "BONUS_t02.mkv").exists()

    async def test_a_kept_version_cannot_be_kept_twice(self, tmp_path):
        job_id, ids = await _two_cuts(tmp_path)
        library = tmp_path / "lib"
        with _library_cfg(library):
            coord = _make_coord()
            await coord.keep_movie_version(job_id, ids[1], "4x3")
            with pytest.raises(ValueError, match="already filed"):
                await coord.keep_movie_version(job_id, ids[1], "16x9")

    async def test_edition_already_in_title_is_not_suppressed(self, tmp_path):
        # The Select path drops an edition the title already spells out; a version
        # cannot, or it would be filed onto the feature's own path.
        job_id, ids = await _two_cuts(tmp_path)
        library = tmp_path / "lib"
        with _library_cfg(library):
            path = await _make_coord().keep_movie_version(job_id, ids[1], "Dark")
        assert path.endswith("{edition-Dark}.mkv")

    async def test_blank_edition_is_refused(self, tmp_path):
        job_id, ids = await _two_cuts(tmp_path)
        with pytest.raises(ValueError, match="edition"):
            await _make_coord().keep_movie_version(job_id, ids[1], "  ")

    async def test_refused_outside_review(self, tmp_path):
        job_id, ids = await _two_cuts(tmp_path, state=JobState.RIPPING)
        with pytest.raises(ValueError, match="review"):
            await _make_coord().keep_movie_version(job_id, ids[1], "4x3")

    async def test_refused_without_a_rip(self, tmp_path):
        job_id, ids = await _two_cuts(tmp_path)
        (tmp_path / "BONUS_t01.mkv").unlink()
        with pytest.raises(ValueError, match="ripped"):
            await _make_coord().keep_movie_version(job_id, ids[1], "4x3")

    async def test_library_conflict_is_reported_not_parked(self, tmp_path):
        job_id, ids = await _two_cuts(tmp_path)
        library = tmp_path / "lib"
        existing = library / FOLDER / f"{FOLDER} {{edition-4x3}}.mkv"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"already here")
        with _library_cfg(library), pytest.raises(ValueError, match="already exists"):
            await _make_coord().keep_movie_version(job_id, ids[1], "4x3")
        _main, version = await _titles(ids)
        assert version.state == TitleState.REVIEW
        assert existing.read_bytes() == b"already here"

    async def test_title_of_another_job_is_refused(self, tmp_path):
        job_id, _ids = await _two_cuts(tmp_path)
        async with _unit_session_factory() as session:
            stray = DiscTitle(
                job_id=job_id + 999, title_index=5, duration_seconds=60, file_size_bytes=1
            )
            session.add(stray)
            await session.commit()
            await session.refresh(stray)
        with pytest.raises(ValueError, match="not found"):
            await _make_coord().keep_movie_version(job_id, stray.id, "4x3")


class TestKeepVersionFailures:
    async def test_a_failed_move_is_a_server_error_not_a_review_answer(self, tmp_path, monkeypatch):
        from app.core import organizer
        from app.core.errors import OrganizationError

        job_id, ids = await _two_cuts(tmp_path)
        monkeypatch.setattr(
            organizer,
            "organize_movie",
            lambda *a, **k: {"success": False, "error": "[Errno 28] No space left on device"},
        )
        with pytest.raises(OrganizationError, match="No space"):
            await _make_coord().keep_movie_version(job_id, ids[1], "4x3")
        _main, version = await _titles(ids)
        assert version.state == TitleState.REVIEW


class TestKeepVersionRoute:
    async def test_errors_map_to_400_and_500(self, monkeypatch):
        from fastapi import HTTPException

        from app.api import routes
        from app.core.errors import OrganizationError
        from app.models import DiscJob
        from app.services.job_manager import job_manager

        job = DiscJob(id=1, drive_id="E:", volume_label="X", state=JobState.REVIEW_NEEDED)
        request = routes.KeepVersionRequest(title_id=2, edition="4x3")
        for exc, status in ((ValueError("no rip"), 400), (OrganizationError("disk"), 500)):

            async def _raise(*a, exc=exc, **k):
                raise exc

            monkeypatch.setattr(job_manager, "keep_movie_version", _raise)
            with pytest.raises(HTTPException) as info:
                await routes.keep_movie_version(request, job)
            assert info.value.status_code == status


class TestKeepVersionRequest:
    def test_blank_edition_fails_validation(self):
        from pydantic import ValidationError

        from app.api.routes import KeepVersionRequest

        with pytest.raises(ValidationError):
            KeepVersionRequest(title_id=1, edition="   ")
        assert KeepVersionRequest(title_id=1, edition=" 4x3 ").edition == "4x3"
