"""Which film a movie title is, when a disc holds more than one (#1012).

A job has one film. A title that is a different film carries its own in
``film_title`` / ``film_year`` / ``film_tmdb_id``; NULL ``film_title`` means "the job's
film". Every call that files a movie title asks :func:`film_for` for the name, never
the job directly.
"""

import json
from collections.abc import Iterable
from typing import NamedTuple

from app.models.disc_job import DiscJob, DiscTitle, TitleState

# ``match_details`` key set at scan time on the titles that may be one of the films
# the disc's name lists. Value: every film's name, the job's own first.
DISC_FILMS_MARKER = "disc_films"


class Film(NamedTuple):
    title: str
    year: int | None
    tmdb_id: int | None
    # The name is a proper title, so the organizer must not clean it as a disc label.
    canonical: bool

    @property
    def label(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


def film_for(job: DiscJob, title: DiscTitle | None) -> Film:
    """The film ``title`` is filed as: its own, else the job's."""
    if title is not None and title.film_title:
        return Film(title.film_title, title.film_year, title.film_tmdb_id, True)
    name = job.detected_title or job.volume_label
    return Film(name, job.tmdb_year, job.tmdb_id, bool(job.tmdb_name) and name == job.tmdb_name)


def has_own_film(title: DiscTitle) -> bool:
    return bool(getattr(title, "film_title", None))


def awaits_own_filing(title: DiscTitle) -> bool:
    """A different film that is still to be filed: not filed yet, and not discarded."""
    return (
        has_own_film(title)
        and not title.organized_to
        and title.matched_episode != "skip"
        and title.state not in (TitleState.FAILED, TitleState.SKIPPED)
    )


def listed_films(title: DiscTitle) -> list[str]:
    """The films the disc's name lists, when ``title`` may be one of them."""
    try:
        films = json.loads(title.match_details or "{}").get(DISC_FILMS_MARKER)
    except (ValueError, TypeError, AttributeError):
        return []
    return films if isinstance(films, list) else []


def other_film_names(titles: Iterable[DiscTitle]) -> list[str]:
    """The disc's other films by name, in disc order, without discarded ones."""
    ordered = sorted(titles, key=lambda t: t.title_index)
    return list(
        dict.fromkeys(
            t.film_title
            for t in ordered
            if has_own_film(t) and (t.organized_to or awaits_own_filing(t))
        )
    )
