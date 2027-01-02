"""Descriptive names for extras (#1010).

Only two places hold a name a person wrote for an extra: TheDiscDB's entry for
that title, and the user's own file name on an import. MakeMKV's names are never
used: they repeat the disc's name or carry authoring codes (``B1_t00``,
``Glass-SF_ES_1_VCOM_t02``), never what the extra is.

The names found here are only used when the ``keep_extra_names`` setting is on;
the organizer checks it, so callers pass them unconditionally.
"""

import json
import re
import unicodedata
from collections.abc import Iterable
from pathlib import Path

from app.models.disc_job import DiscJob, DiscTitle

MAX_NAME_LENGTH = 100
# Filesystems limit a name to 255 BYTES; this leaves room for a clash suffix and extension.
MAX_NAME_BYTES = 200

# TheDiscDB types whose title names an episode or the film, not an extra.
_NOT_EXTRA_TYPES = frozenset({"", "Episode", "MainMovie"})

_WINDOWS_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.IGNORECASE)
# MakeMKV ends its output names in the title number: "Glass_t01".
_MAKEMKV_SUFFIX = re.compile(r"(^|[_\W])t\d{2,}$", re.IGNORECASE)
_EPISODE_CODE = re.compile(r"(?<![a-z0-9])(s\d+\W?e\d+|\d+x\d+)", re.IGNORECASE)

# Words that label a file without describing it.
_GENERIC_WORDS = frozenset(
    "and bluray bonus chapter clip disc disk episode extra extras feature features file from "
    "main movie part playlist remux season series special the title titles track video volume "
    "with".split()
)


def clean_extra_name(raw: str | None) -> str | None:
    """``raw`` as a safe file stem, or None when nothing usable is left."""
    # Imported here: organizer is the heavier module and pulls in the config service.
    from app.core.organizer import sanitize_filename

    # Every "C" category: control, bidi override, surrogate, unassigned.
    text = "".join(c for c in raw or "" if not unicodedata.category(c).startswith("C"))
    text = re.sub(r"\s+", " ", sanitize_filename(text))[:MAX_NAME_LENGTH]
    text = text.encode("utf-8")[:MAX_NAME_BYTES].decode("utf-8", "ignore").strip(". ")
    if not text or _WINDOWS_RESERVED.match(text):
        return None
    return text


def _words(text: str | None) -> set[str]:
    return set(re.findall(r"[^\W_]+", (text or "").casefold()))


def _is_describing_word(word: str) -> bool:
    """A real word, as opposed to a number, a menu code or a short authoring tag."""
    if not word.isalpha() or word in _GENERIC_WORDS:
        return False
    return len(word) >= 4 if word.isascii() else len(word) >= 2


def import_extra_name(stem: str, known_titles: Iterable[str | None]) -> str | None:
    """An imported file's own name, when it says what the extra is.

    None for MakeMKV output (``..._tNN``), numbers and codes, an episode code, and
    a name that only repeats one of ``known_titles`` (the movie, show or disc).
    """
    if _MAKEMKV_SUFFIX.search(stem) or _EPISODE_CODE.search(stem):
        return None
    known = set().union(*(_words(t) for t in known_titles))
    if not any(_is_describing_word(w) for w in _words(stem) - known):
        return None
    return clean_extra_name(stem)


def _discdb_name(job: DiscJob, title_index: int) -> str | None:
    """TheDiscDB's name for this title, when it lists the title as an extra.

    Read from the persisted mappings: they are renumbered with the title rows,
    and they survive a restart.
    """
    try:
        mappings = json.loads(job.discdb_mappings_json or "[]")
    except ValueError:
        return None
    for m in mappings if isinstance(mappings, list) else []:
        if isinstance(m, dict) and m.get("index") == title_index:
            if (m.get("title_type") or "") in _NOT_EXTRA_TYPES:
                return None
            return clean_extra_name(m.get("episode_title"))
    return None


def extra_name_for(job: DiscJob, title: DiscTitle) -> str | None:
    """The descriptive name for ``title`` filed as an extra, or None to number it."""
    name = _discdb_name(job, title.title_index)
    if name:
        return name
    # ``suggested_filename`` is set when MakeMKV scanned the title (a disc or a disc
    # image) or Engram cut the file itself, so neither is the user's own name.
    if job.drive_id != "import" or title.suggested_filename or not title.output_filename:
        return None
    return import_extra_name(
        Path(title.output_filename).stem,
        [job.tmdb_name, job.detected_title, job.volume_label],
    )


def extra_names_by_file(job: DiscJob, titles: Iterable[DiscTitle]) -> dict[Path, str]:
    """``{output file: name}`` for the movie organizer, which files extras by path."""
    return {
        Path(t.output_filename): name
        for t in titles
        if t.output_filename and (name := extra_name_for(job, t))
    }
