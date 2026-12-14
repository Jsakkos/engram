"""Publish curated, encoded media into the Jellyfin library (SPEC-055).

Replaces the CT104 curator handoff. Engram still organizes into its staging
library roots (``library_movies_path`` / ``library_tv_path``, inside
``/media/_staging``) because the encode hook only encodes there. Once a
file's encode is recorded in its ``.engram-av1.json`` marker, this copies the
encode (or the source, for a passthrough) to the SAME relative path under the
Jellyfin root named by the env var:

    ENGRAM_LIBRARY_PUBLISH_MOVIES   Jellyfin movies root (e.g. /media/movies)
    ENGRAM_LIBRARY_PUBLISH_TV       Jellyfin TV root (e.g. /media/tv)

Unset = disabled (today's behaviour). Guarantees: never publishes a file with
no encode record (the surviving half of the boundary law), never overwrites a
library file, never re-publishes a movie already in the library (by TMDB id or
normalized title+year, no bypass), never deletes anything, never raises.
"""

import logging
import os
import re
import shutil
import threading
from pathlib import Path

from app.services import encode_hook

logger = logging.getLogger(__name__)

ENV_MOVIES = "ENGRAM_LIBRARY_PUBLISH_MOVIES"
ENV_TV = "ENGRAM_LIBRARY_PUBLISH_TV"

# Movie folders created by THIS process run. Extras published after their
# feature must not be mistaken for a re-submission of a pre-existing title;
# a folder created in an earlier run is not here, so a re-rip stays refused.
_fresh_movie_folders: set[Path] = set()
_fresh_lock = threading.Lock()


def _env_root(name: str) -> Path | None:
    raw = (os.environ.get(name, "") or "").strip()
    return Path(raw) if raw else None


def is_enabled() -> bool:
    return _env_root(ENV_MOVIES) is not None or _env_root(ENV_TV) is not None


def _roots_for(src: Path, movies_lib: str | None, tv_lib: str | None) -> tuple[Path, Path] | None:
    resolved = src.resolve(strict=False)
    for lib, env in ((movies_lib, ENV_MOVIES), (tv_lib, ENV_TV)):
        target = _env_root(env)
        if not lib or target is None:
            continue
        lib_root = Path(lib).resolve(strict=False)
        if resolved.is_relative_to(lib_root):
            return lib_root, target
    return None


_TMDB_TAG_RE = re.compile(r"\[tmdbid-(\d+)\]", re.IGNORECASE)
_PAREN_YEAR_RE = re.compile(r"\(\d{4}\)")


def _norm_title(s: str) -> str:
    """Casefold and drop everything that is not a letter or digit."""
    return re.sub(r"[^a-z0-9]+", "", s.casefold())


def _entry_matches(entry_name: str, identity: dict) -> bool:
    """True when an existing library folder is this same title."""
    tmdb = identity.get("tmdb_id")
    tag = _TMDB_TAG_RE.search(entry_name)
    if tmdb and tag and int(tag.group(1)) == int(tmdb):
        return True
    title = identity.get("detected_title") or ""
    if not title:
        return False
    base = _PAREN_YEAR_RE.sub(" ", _TMDB_TAG_RE.sub(" ", entry_name))
    if _norm_title(base) != _norm_title(title):
        return False
    year = identity.get("tmdb_year")
    return year is None or f"({year})" in entry_name


def _already_in_library(publish_root: Path, identity: dict | None) -> bool:
    """True when this movie already exists in the library (no-resubmission rule).

    Only movies are matched by identity. For an episode/extra of a show, an
    existing series folder is expected and gap fills are allowed; the exact-path
    no-overwrite check in publish_after_encode still protects the episode itself.
    """
    if not identity:
        return False
    if str(identity.get("content_type") or "").lower() == "tv":
        return False
    if not publish_root.is_dir():
        return False
    for entry in publish_root.iterdir():
        if not entry.is_dir():
            continue
        with _fresh_lock:
            if entry.resolve() in _fresh_movie_folders:
                continue  # created by this run: its extras may follow the feature
        if _entry_matches(entry.name, identity):
            return True
    return False


def publish_after_encode(
    src_path: str,
    library_movies_path: str | None,
    library_tv_path: str | None,
    identity: dict | None = None,
) -> Path | None:
    """Copy ``src_path``'s encode into the Jellyfin library; the destination or None."""
    try:
        src = Path(src_path)
        roots = _roots_for(src, library_movies_path, library_tv_path)
        if roots is None:
            return None
        lib_root, publish_root = roots
        if not encode_hook._already_done(src):
            logger.warning("Library publish: not published, no encode record for %s", src.name)
            return None
        av1 = encode_hook._read_marker(src).get("av1")
        chosen = Path(av1) if av1 else src
        if not chosen.is_file():
            logger.warning("Library publish: encode output missing for %s: %s", src.name, chosen)
            return None
        if _already_in_library(publish_root, identity):
            logger.warning(
                "Library publish: not published, title already in library: %s",
                identity.get("detected_title"),
            )
            return None
        rel = src.resolve(strict=False).relative_to(lib_root).with_suffix(chosen.suffix)
        dest = publish_root / rel
        if dest.exists():
            logger.warning("Library publish: not published, destination exists: %s", dest)
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".partial")
        shutil.copyfile(chosen, tmp)
        if tmp.stat().st_size != chosen.stat().st_size:
            tmp.unlink(missing_ok=True)
            logger.error("Library publish: size mismatch copying %s, aborted", chosen.name)
            return None
        os.replace(tmp, dest)
        if (
            identity
            and str(identity.get("content_type") or "").lower() != "tv"
            and len(rel.parts) >= 2
        ):
            # The movie folder now exists because we just created it, so its own
            # extras (published next) are not a re-submission.
            with _fresh_lock:
                _fresh_movie_folders.add((publish_root / rel.parts[0]).resolve())
        logger.info("Library publish: %s -> %s", chosen.name, dest)
        return dest
    except Exception:  # noqa: BLE001 - fail-open: the staging copy is untouched
        logger.exception("Library publish: unexpected error for %s", src_path)
        return None
