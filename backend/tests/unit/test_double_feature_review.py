"""Filing two films from one disc in review (#1012).

One job, two films: a title carries its own film, and the review files each under
its own name. Nothing may delete, or file as an extra, a film still waiting.
"""

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import routes
from app.core.errors import OrganizationError
from app.core.movie_films import Film
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.identification_coordinator import _drop_moot_title_films
from app.services.job_manager import job_manager
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_movie_bonus_disc import _job, _library_cfg, _seed, _titles, cfg  # noqa: F401
from tests.unit.test_movie_review_conflict import (
    _make_coord,
    _patch_session_and_ws,  # noqa: F401 (autouse fixture)
    job_manager_module,  # noqa: F401 (pytest fixture)
)

OWN = "The Dark Knight (2008)"
OTHER = Film("Batman Begins", 2005, 272, True)
OTHER_DIR = "Batman Begins (2005)"
pytestmark = pytest.mark.usefixtures("cfg")


async def _update(title_id, **fields):
    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title_id)
        for key, value in fields.items():
            setattr(title, key, value)
        await session.commit()


async def _two_films(tmp_path, *, held_extra=False, mark=True):
    """Title 0 is the job's film, title 1 another one, title 2 a bonus clip."""
    specs = [
        (0, 152.0, 3000, TitleState.MATCHED, False, True),
        (1, 140.0, 2900, TitleState.MATCHED, False, False),
    ]
    if held_extra:
        specs.append((2, 20.0, 200, TitleState.REVIEW, True, False))
    job_id, ids = await _seed(tmp_path, state=JobState.REVIEW_NEEDED, specs=specs)
    if mark:
        await _make_coord().set_title_film(job_id, ids[1], OTHER)
    return job_id, ids


class TestSetFilm:
    async def test_records_the_film_and_moves_nothing(self, tmp_path):
        job_id, ids = await _two_films(tmp_path)
        _own, other = await _titles(ids)
        assert (other.film_title, other.film_year, other.film_tmdb_id) == OTHER[:3]
        assert other.organized_to is None
        assert (tmp_path / "BONUS_t01.mkv").exists()
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

    async def test_naming_the_jobs_own_film_or_none_clears_it(self, tmp_path):
        job_id, ids = await _two_films(tmp_path)
        coord = _make_coord()
        for film in (Film("Any spelling", None, 155, True), None):
            await coord.set_title_film(job_id, ids[1], OTHER)
            await coord.set_title_film(job_id, ids[1], film)
            assert (await _titles(ids))[1].film_title is None

    async def test_it_undoes_an_extras_ruling_and_keeps_other_details(self, tmp_path):
        job_id, ids = await _two_films(tmp_path, mark=False)
        ruling = {"auto_sorted": "extras", "action": "skipped", "reason": "Not the main feature"}
        await _update(
            ids[1],
            is_extra=True,
            state=TitleState.COMPLETED,
            match_details=json.dumps(ruling | {"disc_films": ["A", "B"]}),
        )
        await _make_coord().set_title_film(job_id, ids[1], OTHER)
        other = (await _titles(ids))[1]
        assert other.is_extra is False and other.state == TitleState.REVIEW
        assert json.loads(other.match_details) == {"disc_films": ["A", "B"]}

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({"organized_to": "/lib/x.mkv"}, "settled"),
            ({"state": TitleState.FAILED}, "settled"),
            ({"output_filename": None}, "ripped"),
        ],
    )
    async def test_refused_for_a_title_with_nothing_to_file(self, tmp_path, fields, message):
        job_id, ids = await _two_films(tmp_path, mark=False)
        await _update(ids[1], **fields)
        with pytest.raises(ValueError, match=message):
            await _make_coord().set_title_film(job_id, ids[1], OTHER)

    async def test_refused_outside_review(self, tmp_path):
        job_id, ids = await _seed(
            tmp_path,
            state=JobState.RIPPING,
            specs=[(0, 152.0, 30, TitleState.MATCHED, False, True)],
        )
        with pytest.raises(ValueError, match="review"):
            await _make_coord().set_title_film(job_id, ids[0], OTHER)


class TestFiling:
    async def test_select_files_both_films_and_the_kept_extra(self, tmp_path):
        job_id, ids = await _two_films(tmp_path, held_extra=True)
        library = tmp_path / "lib"
        with _library_cfg(library):
            await _make_coord().apply_review(job_id, ids[0])

        own, other, extra = await _titles(ids)
        assert own.organized_to == str(library / OWN / f"{OWN}.mkv")
        assert other.organized_to == str(library / OTHER_DIR / f"{OTHER_DIR}.mkv")
        assert extra.organized_to == str(library / OWN / "Extras" / "Extra 1.mkv")
        for title in (own, other, extra):
            assert title.state == TitleState.COMPLETED
        assert (library / OTHER_DIR / f"{OTHER_DIR}.mkv").stat().st_size == 2900
        job = await _job(job_id)
        assert job.state == JobState.COMPLETED
        assert job.final_path == own.organized_to

    async def test_a_kept_extra_keeps_its_name_beside_the_jobs_film(self, tmp_path):
        """``keep_extra_names`` (#1010) names the extra; each film still gets its own folder."""
        job_id, ids = await _two_films(tmp_path, held_extra=True)
        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)
            job.discdb_mappings_json = json.dumps(
                [{"index": 2, "title_type": "Extra", "episode_title": "Gotham: Uncovered"}]
            )
            await session.commit()
        library = tmp_path / "lib"
        with _library_cfg(library) as get_sync:
            get_sync.return_value.keep_extra_names = True
            await _make_coord().apply_review(job_id, ids[0])
        assert {p.relative_to(library).as_posix() for p in library.rglob("*.mkv")} == {
            f"{OWN}/{OWN}.mkv",
            f"{OTHER_DIR}/{OTHER_DIR}.mkv",
            f"{OWN}/Extras/Gotham Uncovered.mkv",
        }

    async def test_select_still_removes_an_unchosen_cut(self, tmp_path):
        job_id, ids = await _seed(
            tmp_path,
            state=JobState.REVIEW_NEEDED,
            specs=[
                (0, 152.0, 3000, TitleState.MATCHED, False, True),
                (1, 140.0, 2900, TitleState.MATCHED, False, False),
                (2, 150.0, 2800, TitleState.MATCHED, False, False),
            ],
        )
        coord = _make_coord()
        await coord.set_title_film(job_id, ids[1], OTHER)
        with _library_cfg(tmp_path / "lib"):
            await coord.apply_review(job_id, ids[0])
        assert not (tmp_path / "BONUS_t02.mkv").exists()
        assert (await _titles(ids))[2].state == TitleState.FAILED

    async def test_filing_only_the_other_film_leaves_the_job_in_review(self, tmp_path):
        job_id, ids = await _two_films(tmp_path, held_extra=True)
        with _library_cfg(tmp_path / "lib"):
            await _make_coord().apply_review(job_id, ids[1])
        own, other, extra = await _titles(ids)
        assert other.organized_to
        assert own.organized_to is None and extra.state == TitleState.REVIEW
        assert (tmp_path / "BONUS_t00.mkv").exists() and (tmp_path / "BONUS_t02.mkv").exists()
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

    @pytest.mark.parametrize("discard_first", [True, False])
    async def test_the_job_finishes_when_only_the_other_film_is_kept(self, tmp_path, discard_first):
        job_id, ids = await _two_films(tmp_path)
        coord = _make_coord()
        steps = [(ids[0], "skip"), (ids[1], None)]
        with _library_cfg(tmp_path / "lib"):
            for title_id, code in steps if discard_first else reversed(steps):
                await coord.apply_review(job_id, title_id, code)
        job = await _job(job_id)
        assert job.state == JobState.COMPLETED
        assert job.final_path == (await _titles(ids))[1].organized_to

    async def test_discarding_both_films_files_nothing_and_stays_in_review(self, tmp_path):
        job_id, ids = await _two_films(tmp_path)
        coord = _make_coord()
        for title_id in ids:
            await coord.apply_review(job_id, title_id, "skip")
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

    async def test_a_repeated_select_moves_nothing_twice(self, tmp_path):
        job_id, ids = await _two_films(tmp_path)
        coord = _make_coord()
        with _library_cfg(tmp_path / "lib"):
            await coord.apply_review(job_id, ids[1])
            await coord.apply_review(job_id, ids[1])
        assert [p.name for p in (tmp_path / "lib").rglob("*.mkv")] == [f"{OTHER_DIR}.mkv"]


class TestConflictsAndFailures:
    async def _conflict(self, tmp_path):
        job_id, ids = await _two_films(tmp_path, held_extra=True)
        existing = tmp_path / "lib" / OTHER_DIR / f"{OTHER_DIR}.mkv"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"old")
        return job_id, ids, existing

    async def test_a_conflict_on_the_other_film_stops_before_anything_is_deleted(self, tmp_path):
        job_id, ids, existing = await self._conflict(tmp_path)
        coord = _make_coord()
        with _library_cfg(tmp_path / "lib"):
            await coord.apply_review(job_id, ids[0])
            own, other, _extra = await _titles(ids)
            assert json.loads(other.match_details)["error"] == "file_exists"
            assert own.organized_to is None
            assert len(list(tmp_path.glob("BONUS_*.mkv"))) == 3
            assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

            # "Replace" answers that film only; the disc's own is still to come.
            await coord.apply_review(job_id, ids[1], conflict_resolution="overwrite")
            assert existing.stat().st_size == 2900
            assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
            await coord.apply_review(job_id, ids[0])
        assert (await _job(job_id)).state == JobState.COMPLETED
        assert all(t.organized_to for t in await _titles(ids))

    async def test_skip_keeps_the_library_copy_and_the_rip(self, tmp_path):
        job_id, ids, existing = await self._conflict(tmp_path)
        coord = _make_coord()
        with _library_cfg(tmp_path / "lib"):
            await coord.apply_review(job_id, ids[1], conflict_resolution="skip")
            await coord.apply_review(job_id, ids[0])
        assert existing.read_bytes() == b"old"
        assert (tmp_path / "BONUS_t01.mkv").exists()
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_a_conflict_on_the_jobs_film_keeps_its_extras_for_the_retry(self, tmp_path):
        job_id, ids = await _two_films(tmp_path, held_extra=True)
        existing = tmp_path / "lib" / OWN / f"{OWN}.mkv"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"old")
        coord = _make_coord()
        with _library_cfg(tmp_path / "lib"):
            await coord.apply_review(job_id, ids[0])
            assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
            await coord.apply_review(job_id, ids[0], conflict_resolution="overwrite")
        own, other, extra = await _titles(ids)
        assert own.organized_to and other.organized_to and extra.organized_to
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_a_missing_rip_is_reported_before_any_film_moves(self, tmp_path):
        job_id, ids = await _two_films(tmp_path)
        (tmp_path / "BONUS_t01.mkv").unlink()
        with _library_cfg(tmp_path / "lib"), pytest.raises(ValueError, match="Discard that title"):
            await _make_coord().apply_review(job_id, ids[0])
        assert (tmp_path / "BONUS_t00.mkv").exists()
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

    async def test_a_failed_move_leaves_the_job_in_review(self, tmp_path, monkeypatch):
        job_id, ids = await _two_films(tmp_path)
        coord = _make_coord()
        failed = AsyncMock(return_value={"success": False, "error": "disk full"})
        monkeypatch.setattr(coord, "_organize_movie_title_alone", failed)
        with pytest.raises(OrganizationError, match="disk full"):
            await coord.apply_review(job_id, ids[0])
        assert (tmp_path / "BONUS_t00.mkv").exists()
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED


class TestOtherActions:
    async def test_file_as_extras_waits_for_the_other_film(self, tmp_path):
        job_id, ids = await _two_films(tmp_path)
        with _library_cfg(tmp_path / "lib"):
            with pytest.raises(ValueError, match="Batman Begins"):
                await _make_coord().file_movie_as_extras(job_id)
        assert (tmp_path / "BONUS_t01.mkv").exists()

    async def test_picking_a_playlist_to_rip_keeps_the_other_film(self, tmp_path):
        job_id, ids = await _two_films(tmp_path, mark=False)
        for title_id in ids:
            await _update(title_id, state=TitleState.PENDING, output_filename=None)
        await _update(ids[1], film_title=OTHER.title, film_tmdb_id=OTHER.tmdb_id)
        coord = _make_coord()
        coord._start_ripping = AsyncMock()
        with pytest.raises(ValueError, match="another film"):
            await coord.apply_review(job_id, ids[1])
        await coord.apply_review(job_id, ids[0])
        assert [t.state for t in await _titles(ids)] == [TitleState.PENDING] * 2

    @pytest.mark.parametrize(
        ("content_type", "tmdb_id", "left"),
        [
            (ContentType.MOVIE, 272, [None, "Third"]),
            (ContentType.MOVIE, 999, ["Batman Begins", "Third"]),
            (ContentType.TV, 999, [None, None]),
        ],
    )
    async def test_reidentify_drops_films_that_no_longer_differ(
        self, tmp_path, content_type, tmdb_id, left
    ):
        job_id, ids = await _two_films(tmp_path)
        await _update(ids[0], film_title="Third", film_tmdb_id=3)
        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)
            job.content_type, job.tmdb_id = content_type, tmdb_id
            await _drop_moot_title_films(session, job)
            await session.commit()
        own, other = await _titles(ids)
        assert [other.film_title, own.film_title] == left


class TestFilmRoutes:
    @pytest.fixture
    def job(self):
        return DiscJob(id=1, drive_id="E:", volume_label="X", state=JobState.REVIEW_NEEDED)

    async def test_put_sets_and_delete_clears(self, job, monkeypatch):
        called = AsyncMock()
        monkeypatch.setattr(job_manager, "set_title_film", called)
        request = routes.TitleFilmRequest(title=" Batman Begins ", year=2005, tmdb_id=272)
        await routes.set_title_film(2, request, job)
        called.assert_awaited_with(1, 2, OTHER)
        await routes.clear_title_film(2, job)
        called.assert_awaited_with(1, 2, None)

    async def test_a_refusal_is_a_400(self, job, monkeypatch):
        monkeypatch.setattr(job_manager, "set_title_film", AsyncMock(side_effect=ValueError("no")))
        with pytest.raises(HTTPException) as info:
            await routes.clear_title_film(2, job)
        assert info.value.status_code == 400
        job.state = JobState.RIPPING
        with pytest.raises(HTTPException) as info:
            await routes.clear_title_film(2, job)
        assert info.value.status_code == 400

    async def test_a_failed_move_during_select_is_a_500(self, job, monkeypatch):
        failed = AsyncMock(side_effect=OrganizationError("disk"))
        monkeypatch.setattr(job_manager, "apply_review", failed)
        with pytest.raises(HTTPException) as info:
            await routes.submit_review(routes.ReviewRequest(title_id=2), job)
        assert info.value.status_code == 500

    def test_a_blank_title_is_refused(self):
        with pytest.raises(ValidationError):
            routes.TitleFilmRequest(title="  ")
