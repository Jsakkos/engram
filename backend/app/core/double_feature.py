"""Recognizing a disc that holds more than one film from its name (#1012).

MakeMKV's disc name can list them: "Atlantis: The Lost Empire, Atlantis: Milo's
Return". This module has the rules; the TMDB lookups stay with the caller. Nothing here
decides to file anything: a listed film only holds the disc for a person.
"""

import re
from collections.abc import Callable, Iterator, Sequence
from itertools import permutations
from typing import NamedTuple

from app.core.movie_films import Film

SEPARATORS = (", ", " / ", " + ", " & ")
# A direct-to-video second film is often shorter than the 80 minute feature floor.
SHORT_FILM_MIN_SECONDS = 40 * 60
# Pre-fill only when every other way to pair titles with films is this much worse.
PAIRING_MARGIN_MIN = 10
MAX_PAIRED_FILMS = 4

_NAME_TAIL = re.compile(
    r"[\s\-:(\[]*\b(?:double feature|blu-?ray(?: disc)?|dvd|dis[ck]\s*\d+)[)\]]*\s*$", re.IGNORECASE
)


class DiscFilm(NamedTuple):
    film: Film
    runtime_minutes: int | None
    is_jobs: bool


def split_disc_name(
    disc_name: str, job_film: str, similar: Callable[[str, str], bool]
) -> Iterator[list[tuple[str, bool]]]:
    """Ways to read ``disc_name`` as a list of films, as ``(name, is the job's)`` pairs.

    Only readings where exactly one name is the job's film. None at all when the whole
    name is that film's ("Crouching Tiger, Hidden Dragon"). A reading is still a guess:
    the caller checks that each name is a real film.
    """
    name = (disc_name or "").strip()
    while (shorter := _NAME_TAIL.sub("", name).strip()) != name:
        name = shorter
    if not name or similar(name, job_film):
        return
    for separator in SEPARATORS:
        parts = [part.strip() for part in name.split(separator)]
        if len(parts) < 2 or not all(parts):
            continue
        reading = [(part, similar(part, job_film)) for part in parts]
        if sum(is_jobs for _, is_jobs in reading) == 1:
            yield reading


def candidate_titles(
    titles: Sequence[tuple[int, int]], film_count: int, *, min_feature_seconds: int
) -> list[int]:
    """Indices of the ``(index, seconds)`` titles that may be one of the films.

    Every feature-length one. With fewer of those than films, the longest others of at
    least 40 minutes make up the number.
    """
    by_length = sorted(titles, key=lambda t: t[1], reverse=True)
    features = [index for index, seconds in by_length if seconds >= min_feature_seconds]
    shorter = [
        index
        for index, seconds in by_length
        if SHORT_FILM_MIN_SECONDS <= seconds < min_feature_seconds
    ]
    return features + shorter[: max(0, film_count - len(features))]


def pair_titles(
    titles: Sequence[tuple[int, int]], runtimes: Sequence[int | None]
) -> dict[int, int]:
    """Which film each title is, as title index -> film position, by length.

    Empty unless the counts agree, every runtime is known, and the best pairing beats
    the next by a clear margin.
    """
    if not 2 <= len(titles) == len(runtimes) <= MAX_PAIRED_FILMS or not all(runtimes):
        return {}

    def error(order: tuple[int, ...]) -> float:
        return sum(
            abs(seconds / 60 - runtimes[film])
            for (_, seconds), film in zip(titles, order, strict=True)
        )

    best, runner_up = sorted(permutations(range(len(runtimes))), key=error)[:2]
    if error(runner_up) - error(best) < PAIRING_MARGIN_MIN:
        return {}
    return {index: film for (index, _), film in zip(titles, best, strict=True)}
