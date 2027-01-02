"""Recognizing two films on one disc, and holding it for review (#1012).

The reported disc holds "Atlantis: The Lost Empire" (title 18, 95.7 min) and "Atlantis:
Milo's Return" (title 15, 80.4 min; TMDB says 70). The rip-end feature pick called the
second film an extra of the first: "skip" never filed it, and its rip went with staging;
"keep" filed it under the first film's Extras/.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.services.config_service as config_service
import app.services.identification_coordinator as idc
from app.core import tmdb_classifier
from app.core.analyst import TitleInfo
from app.core.double_feature import candidate_titles, pair_titles, split_disc_name
from app.core.movie_films import Film
from app.core.tmdb_classifier import find_movie_by_name, is_same_title
from app.models import JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_identify_rip_first_gates import (
    _bare_coord,
    _job_titles,
    _make_analysis,
    _reload_job,
    _seed_identifying_job,
    gate_env,  # noqa: F401 (pytest fixture)
)
from tests.unit.test_movie_always_review import _finalize
from tests.unit.test_movie_bonus_disc import _library_cfg
from tests.unit.test_movie_review_conflict import (
    _make_coord,
    _patch_session_and_ws,  # noqa: F401 (autouse fixture)
    job_manager_module,  # noqa: F401 (pytest fixture)
)

MIN = 80 * 60
EMPIRE = "Atlantis: The Lost Empire"
MILO = "Atlantis: Milo's Return"
DISC_NAME = f"{EMPIRE}, {MILO}"
MILO_FILM = Film(MILO, 2003, 8965, True)
RUNTIMES = {"10865": 95, "8965": 70}


def _split(disc_name, job_film):
    return [
        [name for name, _ in reading]
        for reading in split_disc_name(disc_name, job_film, is_same_title)
    ]


class TestSplitDiscName:
    @pytest.mark.parametrize(
        ("disc_name", "job_film", "expected"),
        [
            (DISC_NAME, EMPIRE, [EMPIRE, MILO]),
            (DISC_NAME, MILO, [EMPIRE, MILO]),
            (f"{DISC_NAME} - Disc 1", EMPIRE, [EMPIRE, MILO]),
            (f"{EMPIRE} / {MILO} (Double Feature)", EMPIRE, [EMPIRE, MILO]),
            ("Mulan & Mulan II Blu-ray", "Mulan", ["Mulan", "Mulan II"]),
            (
                "Lilo & Stitch / Stitch Has a Glitch",
                "Lilo & Stitch",
                ["Lilo & Stitch", "Stitch Has a Glitch"],
            ),
            ("Alien + Aliens + Alien 3", "Aliens", ["Alien", "Aliens", "Alien 3"]),
        ],
    )
    def test_reads_a_list_of_films(self, disc_name, job_film, expected):
        assert expected in _split(disc_name, job_film)

    @pytest.mark.parametrize(
        ("disc_name", "job_film"),
        [
            ("", EMPIRE),
            (EMPIRE, EMPIRE),
            ("Crouching Tiger, Hidden Dragon", "Crouching Tiger, Hidden Dragon"),
            ("The Good, the Bad and the Ugly", "The Good, the Bad and the Ugly"),
            ("Blade Runner: The Final Cut", "Blade Runner"),
            (DISC_NAME, "Treasure Planet"),  # the job's film is not in the list
            ("Heat, Heat", "Heat"),  # one film named twice
        ],
    )
    def test_reads_nothing_into_a_single_film(self, disc_name, job_film):
        assert _split(disc_name, job_film) == []


class TestCandidatesAndPairing:
    def test_feature_length_titles_are_candidates(self):
        titles = [(18, 5743), (15, 4824), (3, 1200)]
        assert candidate_titles(titles, 2, min_feature_seconds=MIN) == [18, 15]

    def test_a_short_second_film_makes_up_the_number(self):
        titles = [(1, 5743), (2, 4200), (3, 2500), (4, 1200)]
        assert candidate_titles(titles, 2, min_feature_seconds=MIN) == [1, 2]
        assert candidate_titles([(1, 5743), (4, 1200)], 2, min_feature_seconds=MIN) == [1]

    def test_the_reported_disc_pairs_although_tmdb_is_ten_minutes_off(self):
        assert pair_titles([(18, 5743), (15, 4824)], [95, 70]) == {18: 0, 15: 1}
        assert pair_titles([(18, 5743), (15, 4824)], [70, 95]) == {18: 1, 15: 0}

    @pytest.mark.parametrize(
        ("titles", "runtimes"),
        [
            ([(1, 5700), (2, 5640)], [95, 94]),  # either way round fits
            ([(1, 5700), (2, 4200)], [95, None]),
            ([(1, 5700), (2, 5900), (3, 4200)], [95, 70]),  # two cuts of one of them
            ([(1, 5700)], [95, 70]),
        ],
    )
    def test_no_guess_when_the_lengths_do_not_settle_it(self, titles, runtimes):
        assert pair_titles(titles, runtimes) == {}


class TestFindMovieByName:
    def _search(self, monkeypatch, results):
        response = Mock(status_code=200, json=lambda: {"results": results})
        monkeypatch.setattr(tmdb_classifier.requests, "get", lambda *a, **k: response)

    def test_takes_the_best_known_movie_of_that_exact_name(self, monkeypatch):
        self._search(
            monkeypatch,
            [
                {"id": 1, "title": "Milo's Return to Atlantis Island", "popularity": 90},
                {"id": 2, "title": MILO, "popularity": 1, "release_date": ""},
                {"id": 8965, "title": MILO, "popularity": 9, "release_date": "2003-05-20"},
            ],
        )
        assert find_movie_by_name("Atlantis Milos Return", "key") == MILO_FILM

    def test_a_loose_match_is_no_match(self, monkeypatch):
        self._search(monkeypatch, [{"id": 1, "title": "Hidden Dragon Rising", "popularity": 9}])
        assert find_movie_by_name("Hidden Dragon", "key") is None


@pytest.fixture
def cfg(gate_env, monkeypatch):  # noqa: F811
    cfg = SimpleNamespace(
        extras_policy="keep",
        backup_before_rip=False,
        backup_path=None,
        analyst_movie_min_duration=MIN,
        always_review=False,
        conflict_resolution_default="ask",
        tmdb_api_key="key",
    )
    monkeypatch.setattr(config_service, "get_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(idc.ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(idc, "_resolve_year", lambda *a: 2001)
    monkeypatch.setattr(
        idc, "find_movie_by_name", lambda name, key: MILO_FILM if name == MILO else None
    )
    monkeypatch.setattr(
        "app.matcher.tmdb_client.fetch_movie_runtime", lambda movie_id, key: RUNTIMES.get(movie_id)
    )
    return cfg


ATLANTIS = ((18, 5743, 19), (15, 4824, 10), (3, 1260, 4), (4, 600, 2))


async def _identify(specs=ATLANTIS, *, disc_name=DISC_NAME, mappings=()):
    titles = [
        TitleInfo(index=i, duration_seconds=s, size_bytes=s * 4_000_000, chapter_count=c)
        for i, s, c in specs
    ]
    job_id = await _seed_identifying_job("ATLANTIS_THE_LOST_EMPIRE")
    analysis = _make_analysis(ContentType.MOVIE, EMPIRE, tmdb_id=10865)
    coord = _bare_coord(analysis, titles, disc_name)
    coord._get_discdb_mappings = lambda _job_id: list(mappings)
    await coord.identify_disc(job_id)
    return job_id, {t.title_index: t for t in await _job_titles(job_id)}


def _films(rows):
    return {i: t.film_title for i, t in rows.items() if t.film_title}


def _marked(rows):
    return {i for i, t in rows.items() if "disc_films" in (t.match_details or "")}


@pytest.mark.unit
class TestIdentify:
    async def test_the_second_film_is_prefilled_on_its_title(self, cfg):
        _job_id, rows = await _identify()
        milo = rows[15]
        assert (milo.film_title, milo.film_year, milo.film_tmdb_id) == MILO_FILM[:3]
        assert _films(rows) == {15: MILO} and _marked(rows) == {15, 18}
        assert json.loads(rows[18].match_details)["disc_films"] == [
            f"{EMPIRE} (2001)",
            f"{MILO} (2003)",
        ]

    async def test_a_short_second_film_is_ripped_although_extras_are_skipped(self, cfg):
        cfg.extras_policy = "skip"
        _job_id, rows = await _identify(((18, 5743, 19), (15, 4200, 10), (3, 1260, 4)))
        assert rows[15].state == TitleState.PENDING and rows[15].film_title == MILO
        assert rows[3].state == TitleState.SKIPPED

    async def test_two_cuts_plus_a_film_are_held_without_a_guess(self, cfg):
        _job_id, rows = await _identify(((18, 5743, 19), (19, 6000, 20), (15, 4824, 10)))
        assert _films(rows) == {} and _marked(rows) == {15, 18, 19}

    @pytest.mark.parametrize(
        "disc_name",
        ["", EMPIRE, f"{EMPIRE}, Bonus Features", f"{EMPIRE} (Extended Edition)"],
    )
    async def test_a_disc_of_one_film_is_left_alone(self, cfg, disc_name):
        """Theatrical and extended cuts share one film, so nothing here fires."""
        _job_id, rows = await _identify(disc_name=disc_name)
        assert _films(rows) == {} and _marked(rows) == set()

    async def test_thediscdbs_main_movie_wins(self, cfg):
        main = SimpleNamespace(index=18, title_type="MainMovie")
        _job_id, rows = await _identify(mappings=[main])
        assert _marked(rows) == set()

    async def test_no_tmdb_key_or_a_failed_lookup_changes_nothing(self, cfg, monkeypatch):
        cfg.tmdb_api_key = ""
        assert _marked((await _identify())[1]) == set()
        cfg.tmdb_api_key = "key"
        broken = Mock(side_effect=tmdb_classifier.TmdbAuthError("rejected"))
        monkeypatch.setattr(idc, "find_movie_by_name", broken)
        job_id, rows = await _identify()
        assert _marked(rows) == set()
        assert (await _reload_job(job_id)).state != JobState.FAILED


async def _ripped(tmp_path, *, specs=ATLANTIS, disc_name=DISC_NAME):
    """The identified disc after the rip: a file per title that was not skipped."""
    job_id, rows = await _identify(specs, disc_name=disc_name)
    async with _unit_session_factory() as session:
        for row in rows.values():
            title = await session.get(DiscTitle, row.id)
            if title.state == TitleState.SKIPPED:
                continue
            f = tmp_path / f"t{title.title_index:02d}.mkv"
            f.write_bytes(b"x" * title.title_index)
            title.output_filename, title.state = str(f), TitleState.MATCHED
        await session.commit()
    job = await _reload_job(job_id)
    assert job.state == JobState.RIPPING
    return job_id


@pytest.mark.unit
class TestRipEnd:
    @pytest.mark.parametrize("policy", ["skip", "keep", "ask"])
    async def test_the_second_film_is_held_then_filed_as_itself(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        policy,
        job_manager_module,  # noqa: F811
    ):
        """The data loss: under "skip" it was deleted, under "keep" it became an extra."""
        cfg.extras_policy = policy
        job_id = await _ripped(tmp_path)
        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)

        job = await _reload_job(job_id)
        rows = {t.title_index: t for t in await _job_titles(job_id)}
        assert job.state == JobState.REVIEW_NEEDED
        assert job.review_reason == (
            f"This disc's name lists 2 films: {EMPIRE} (2001), {MILO} (2003). "
            "Check each title, then file them."
        )
        assert not rows[18].is_extra and not rows[15].is_extra
        assert rows[15].film_title == MILO

        library = tmp_path / "lib"
        with _library_cfg(library):
            await _make_coord().apply_review(job_id, rows[18].id)
        filed = {str(p.relative_to(library).as_posix()) for p in library.rglob("*.mkv")}
        films = {
            "Atlantis The Lost Empire (2001)/Atlantis The Lost Empire (2001).mkv",
            "Atlantis Milo's Return (2003)/Atlantis Milo's Return (2003).mkv",
        }
        assert {f.replace(" - ", " ") for f in filed if "Extras" not in f} == films
        assert sum("Extras" in f for f in filed) == (0 if policy == "skip" else 2)
        assert (await _reload_job(job_id)).state == JobState.COMPLETED

    async def test_held_without_a_guess_every_candidate_stays_selectable(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        cfg.extras_policy = "skip"
        job_id = await _ripped(tmp_path, specs=((18, 5743, 1), (19, 6000, 1), (15, 4824, 1)))
        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
        assert (await _reload_job(job_id)).state == JobState.REVIEW_NEEDED
        rows = await _job_titles(job_id)
        assert not any(t.is_extra for t in rows)
        assert {t.state for t in rows} == {TitleState.MATCHED}

    async def test_a_lone_ripped_title_is_held_too(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        job_id = await _ripped(tmp_path, specs=((15, 4824, 10),))
        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
        assert (await _reload_job(job_id)).state == JobState.REVIEW_NEEDED

    @pytest.mark.parametrize("keep_library_copy", [False, True])
    async def test_a_selected_film_ripped_again_is_not_held_twice(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        keep_library_copy,
        job_manager_module,  # noqa: F811
    ):
        """File the other film, then select the job's own, whose rip has gone missing.

        Select rips it again, and that rip ends where the disc was first held. The
        reviewer has answered by then. Nor may the other film's rip, left in staging when
        the library's copy was kept, be swept into this film's Extras/.
        """
        job_id = await _ripped(tmp_path)
        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
        rows = {t.title_index: t for t in await _job_titles(job_id)}
        library = tmp_path / "lib"
        rip = Path(rows[18].output_filename)
        coord = _make_coord()
        coord._run_ripping, coord._active_jobs, coord._on_task_done = AsyncMock(), {}, Mock()
        with _library_cfg(library) as get_sync:
            get_sync.return_value.keep_extra_names = True
            if keep_library_copy:
                copy = library / "Atlantis Milo's Return (2003)"
                copy.mkdir(parents=True)
                (copy / f"{copy.name}.mkv").write_bytes(b"library")
            await coord.apply_review(
                job_id, rows[15].id, conflict_resolution="skip" if keep_library_copy else None
            )
            rip.unlink()
            await coord.apply_review(job_id, rows[18].id)
            assert (await _reload_job(job_id)).state == JobState.RIPPING
            coord._run_ripping.assert_called_once_with(job_id)

            rip.write_bytes(b"ripped again")
            await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)

        job = await _reload_job(job_id)
        assert job.state == JobState.COMPLETED, job.review_reason
        rows = {t.title_index: t for t in await _job_titles(job_id)}
        assert Path(rows[18].organized_to).read_bytes() == b"ripped again"
        filed = {p.parent.name for p in library.rglob("*.mkv") if p.stat().st_size == 15}
        assert filed == (set() if keep_library_copy else {"Atlantis Milo's Return (2003)"})
        assert Path(rows[15].output_filename).exists() == keep_library_copy
        # The held extras go with the job's film, as they do from Select.
        extras = [t for i, t in rows.items() if i not in (15, 18)]
        assert extras and all(Path(t.organized_to).parent.name == "Extras" for t in extras)

    async def test_a_second_full_rip_is_refused_once_a_film_is_filed(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        """A film with no rip on record cannot start one either, so it cannot be held again."""
        job_id = await _ripped(tmp_path)
        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
        rows = {t.title_index: t for t in await _job_titles(job_id)}
        async with _unit_session_factory() as session:
            own = await session.get(DiscTitle, rows[18].id)
            own.output_filename, own.state = None, TitleState.PENDING
            await session.commit()
        coord = _make_coord()
        with _library_cfg(tmp_path / "lib"):
            await coord.apply_review(job_id, rows[15].id)
            with pytest.raises(ValueError, match="already been ripped"):
                await coord.apply_review(job_id, rows[18].id)
        assert (await _reload_job(job_id)).state == JobState.REVIEW_NEEDED

    async def test_theatrical_and_extended_cuts_still_ask_for_the_version(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        job_id = await _ripped(
            tmp_path, specs=((1, 5743, 19), (2, 6600, 21), (3, 1260, 4)), disc_name=EMPIRE
        )
        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
        job = await _reload_job(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "select the correct version" in job.review_reason

        rows = {t.title_index: t for t in await _job_titles(job_id)}
        library = tmp_path / "lib"
        with _library_cfg(library):
            await _make_coord().apply_review(job_id, rows[2].id, edition="Extended")
        main = [p for p in library.rglob("*.mkv") if p.parent.name != "Extras"]
        assert len(main) == 1 and "{edition-Extended}" in main[0].name
        assert not (tmp_path / "t01.mkv").exists()  # the cut nobody chose

    async def test_a_movie_with_a_long_documentary_still_finishes_by_itself(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        job_id = await _ripped(tmp_path, disc_name=EMPIRE)
        with _library_cfg(tmp_path / "lib"):
            await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)
        assert (await _reload_job(job_id)).state == JobState.COMPLETED


@pytest.mark.unit
class TestAlwaysReviewWithSkip:
    """A disc whose name says nothing: the reviewer still gets to see the long title."""

    async def _finish(self, jm, tmp_path, monkeypatch, cfg, always_review):
        cfg.extras_policy, cfg.always_review = "skip", always_review
        job_id = await _ripped(tmp_path, disc_name=EMPIRE)
        with _library_cfg(tmp_path / "lib"):
            await _finalize(jm, job_id, tmp_path, monkeypatch)
        return await _reload_job(job_id), {t.title_index: t for t in await _job_titles(job_id)}

    async def test_a_feature_length_extra_is_held(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        job, rows = await self._finish(job_manager_module, tmp_path, monkeypatch, cfg, True)
        assert job.state == JobState.REVIEW_NEEDED
        assert rows[15].state == TitleState.REVIEW and rows[15].is_extra

        coord = _make_coord()
        await coord.set_title_film(job.id, rows[15].id, MILO_FILM)
        with _library_cfg(tmp_path / "lib"):
            await coord.apply_review(job.id, rows[18].id)
        assert all(t.organized_to for t in await _job_titles(job.id) if t.title_index in (15, 18))

    async def test_without_always_review_skip_means_skip(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        job_manager_module,  # noqa: F811
    ):
        job, rows = await self._finish(job_manager_module, tmp_path, monkeypatch, cfg, False)
        assert job.state == JobState.COMPLETED
        assert rows[15].organized_to is None
