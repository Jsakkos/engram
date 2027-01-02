"""The film a movie title is filed as (#1012): its own, else the job's."""

import ast
import json
from pathlib import Path

import pytest

from app.core.movie_films import (
    DISC_FILMS_MARKER,
    awaits_own_filing,
    film_for,
    listed_films,
    other_film_names,
)
from app.models import DiscJob
from app.models.disc_job import DiscTitle, TitleState

SERVICES = Path(__file__).parents[2] / "app" / "services"
ORGANIZE_CALLS = {"organize_movie", "organize_movie_extras"}


def _job(**kw) -> DiscJob:
    return DiscJob(drive_id="E:", volume_label="ATLANTIS", **kw)


def _title(**kw) -> DiscTitle:
    return DiscTitle(job_id=1, title_index=kw.pop("index", 0), **kw)


def test_a_title_without_its_own_film_is_the_jobs():
    job = _job(
        detected_title="Atlantis: The Lost Empire",
        tmdb_name="Atlantis: The Lost Empire",
        tmdb_year=2001,
        tmdb_id=10865,
    )
    for title in (None, _title()):
        assert film_for(job, title) == ("Atlantis: The Lost Empire", 2001, 10865, True)


def test_the_jobs_name_is_canonical_only_when_it_is_tmdbs():
    assert film_for(_job(), None) == ("ATLANTIS", None, None, False)
    renamed = _job(detected_title="Typed by hand", tmdb_name="Atlantis")
    assert film_for(renamed, None).canonical is False


def test_a_titles_own_film_wins_and_is_never_cleaned_as_a_label():
    job = _job(detected_title="Atlantis: The Lost Empire", tmdb_year=2001, tmdb_id=10865)
    film = film_for(job, _title(film_title="Spider-Man", film_year=2002, film_tmdb_id=557))
    assert film == ("Spider-Man", 2002, 557, True)
    assert film.label == "Spider-Man (2002)"


@pytest.mark.parametrize(
    ("kw", "pending"),
    [
        ({}, False),
        ({"film_title": "B", "state": TitleState.MATCHED}, True),
        ({"film_title": "B", "state": TitleState.COMPLETED}, True),  # ripped, not filed
        ({"film_title": "B", "state": TitleState.COMPLETED, "organized_to": "/x.mkv"}, False),
        ({"film_title": "B", "matched_episode": "skip"}, False),
        ({"film_title": "B", "state": TitleState.FAILED}, False),
        ({"film_title": "B", "state": TitleState.SKIPPED}, False),
    ],
)
def test_awaits_own_filing(kw, pending):
    assert awaits_own_filing(_title(**kw)) is pending


def test_other_film_names_are_distinct_in_disc_order_without_discarded():
    titles = [
        _title(index=5, film_title="C"),
        _title(index=1, film_title="B"),
        _title(index=2, film_title="B", organized_to="/b.mkv"),
        _title(index=3, film_title="D", matched_episode="skip", state=TitleState.FAILED),
        _title(index=4),
    ]
    assert other_film_names(titles) == ["B", "C"]


@pytest.mark.parametrize("raw", [None, "", "not json", "[1]", '{"disc_films": "x"}'])
def test_listed_films_reads_nothing_from_unmarked_details(raw):
    assert listed_films(_title(match_details=raw)) == []


def test_listed_films_reads_the_marker():
    assert listed_films(_title(match_details=json.dumps({DISC_FILMS_MARKER: ["A", "B"]}))) == [
        "A",
        "B",
    ]


@pytest.mark.parametrize("module", ["job_manager.py", "finalization_coordinator.py"])
def test_every_movie_organize_call_names_the_file_from_film_for(module):
    """A call that reads the job's title itself would misfile a second film."""
    calls = []
    for node in ast.walk(ast.parse((SERVICES / module).read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and ast.unparse(node.func) == "asyncio.to_thread"):
            continue
        target = ast.unparse(node.args[0]).removeprefix("organizer.")
        if target in ORGANIZE_CALLS or target == "movie_organizer.organize":
            calls.append(node)
    assert calls
    for node in calls:
        source = ast.unparse(node)
        assert "ilm.title" in source and "already_clean=" in source, source
        assert "ilm.canonical" in source and "ilm.tmdb_id" in source, source
