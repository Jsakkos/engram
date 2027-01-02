"""Organizer - File organization and library management.

Moves ripped files from staging to the library with proper naming conventions:
- Movies: Library/Movies/Movie Name (Year)/Movie Name (Year).mkv
- TV: Library/TV/Show Name/Season XX/Show Name - SXXEXX.mkv

Files are moved untouched, so the destination keeps the SOURCE's extension
(``library_suffix``): a manual import of an MP4 lands as ``.mp4``, never as an
MP4 wearing a ``.mkv`` name. Rips are always ``.mkv``.
"""

import contextlib
import errno
import logging
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from app.core.media_formats import (
    IMPORTABLE_VIDEO_EXTENSIONS,
    describe_staging_contents,
    is_macos_metadata_file,
    library_suffix,
    list_video_files,
)

logger = logging.getLogger(__name__)

# Allowed placeholders for naming format strings
ALLOWED_TV_PLACEHOLDERS = {
    "show",
    "season",
    "episode",
}  # season folder (episode validation uses ALLOWED_EPISODE_PLACEHOLDERS once routes are wired)
# Show *folder* format — adds year/tmdb_id for same-name disambiguation
# (Plex "{tmdb-NNNN}" / Jellyfin "[tmdbid-NNNN]").
ALLOWED_TV_SHOW_PLACEHOLDERS = {"show", "year", "tmdb_id"}
# Episode *filename* format — widened so the year can opt into the filename too.
# {episode_title} is the TMDB/TheTVDB episode name (#826); empty when unknown.
ALLOWED_EPISODE_PLACEHOLDERS = {"show", "season", "episode", "year", "tmdb_id", "episode_title"}
# Movie *folder* format. Mirrors ALLOWED_TV_SHOW_PLACEHOLDERS so movies can carry
# the same Plex "{tmdb-NNNN}" / Jellyfin "[tmdbid-NNNN]" disambiguation tags (#576).
ALLOWED_MOVIE_PLACEHOLDERS = {"title", "year", "tmdb_id"}
# Movie *filename* format. Adds {edition} because Plex reads the edition tag off
# the FILE, not the folder (#576).
ALLOWED_MOVIE_FILE_PLACEHOLDERS = {"title", "year", "tmdb_id", "edition"}


def format_season_folder(fmt: str, season: int) -> str:
    """Format a season folder name from a config format string."""
    # format_map (not format(**...)) so a user-supplied format with an unknown
    # placeholder raises KeyError → caught below → safe fallback. Equivalent to
    # format(**mapping) but keeps CodeQL's missing-named-argument check from
    # flagging the intentionally-dynamic, user-controlled format string.
    try:
        result = fmt.format_map({"season": season})
    except (KeyError, ValueError, IndexError):
        result = f"Season {season:02d}"
    return sanitize_filename(result)


def _append_extra_episodes(stem: str, episode: int, extra_episodes) -> str:
    """Extend a rendered stem's episode token into a Plex/Jellyfin range.

    ``"The Office - S01E01"`` + ``[2, 3]`` → ``"The Office - S01E01-E03"``. A
    contiguous run collapses to the compact first-to-last range — the form Plex
    and Jellyfin document, and the one hand-organized libraries use. A gapped set
    (E01 + E03, no E02) uses the run-on form ``"S01E01E03"`` instead: writing it
    as a hyphenated range would claim an episode the file doesn't contain, and
    the two forms are indistinguishable once written.

    The tail is spliced in after the *episode* token (matched on the rendered
    number, padded or not) rather than appended blindly, so a format that puts
    something after the number — ``"{show} - S{season:02d}E{episode:02d} [{year}]"``
    — still yields a filename scanners can parse. If the number can't be located
    (an exotic custom format), the tail goes at the end: a slightly odd name is
    better than a file that claims only its first episode.
    """
    extras = [int(e) for e in extra_episodes]
    if not extras:
        tail = ""
    elif extras == list(range(episode + 1, episode + 1 + len(extras))):
        tail = f"-E{extras[-1]:02d}"
    else:
        tail = "".join(f"E{e:02d}" for e in extras)
    if not tail:
        return stem
    matches = list(re.finditer(rf"E0*{episode}(?!\d)", stem, re.IGNORECASE))
    if not matches:
        return stem + tail
    end = matches[-1].end()
    return stem[:end] + tail + stem[end:]


# Stands in for {episode_title} while the rest of the stem is built, so the title
# text itself never meets the empty-group strip or the E-token splice (a title like
# "E1 Rising" would otherwise be mistaken for the episode token).
_TITLE_MARK = "\x00"
_TITLE_SEPARATORS = " -_.,"
MAX_EPISODE_TITLE_LENGTH = 100


def clean_episode_title(title: str | None) -> str:
    """A TMDB/TheTVDB episode title made safe for a filename (``""`` when nothing is left).

    Same character policy as show and movie names (``sanitize_filename``), plus:
    control characters go (a newline in a title would be a path hazard, and NUL
    is the template sentinel), whitespace left by removed characters is collapsed,
    and the result is capped at ``MAX_EPISODE_TITLE_LENGTH`` so a very long title
    cannot push the path past the OS limit.
    """
    text = re.sub(r"[\x00-\x1f\x7f]", "", title or "")
    text = sanitize_filename(text)
    text = re.sub(r"\s+", " ", text)
    return text[:MAX_EPISODE_TITLE_LENGTH].strip(". ")


def _drop_title_mark(stem: str) -> str:
    """Remove the title sentinel, and the separator it leaves dangling, from ``stem``.

    A group holding nothing else (``({title})``, ``[{title}]``, a Plex or Jellyfin
    ``{ep-{title}}`` tag) goes whole. Otherwise the separator run before the
    placeholder goes with it (``"Show - S01E01 - "`` -> ``"Show - S01E01"``), or,
    when nothing precedes it, the run after it.
    """
    mark = re.escape(_TITLE_MARK)
    stem = re.sub(
        rf"\s*\(\s*{mark}\s*\)"
        rf"|\s*\[\s*{mark}\s*\]"
        rf"|\s*\{{[^{{}}]*-\s*{mark}\s*\}}"
        rf"|\s*\[[^\[\]]*-\s*{mark}\s*\]",
        "",
        stem,
    )
    while _TITLE_MARK in stem:
        before, _, after = stem.partition(_TITLE_MARK)
        if before.strip(_TITLE_SEPARATORS):
            before = before.rstrip(_TITLE_SEPARATORS)
        else:
            after = after.lstrip(_TITLE_SEPARATORS)
        stem = before + after
    return stem


def format_episode_filename(
    fmt: str,
    show: str,
    season: int,
    episode: int,
    *,
    year: int | None = None,
    tmdb_id: str | int | None = None,
    extra_episodes: list[int] | tuple[int, ...] = (),
    episode_title: str | None = None,
) -> str:
    """Format an episode filename from a config format string.

    ``year``/``tmdb_id`` are optional placeholders ({year}, {tmdb_id}). When the
    chosen format omits them they are ignored; when year is missing, an empty
    ``()`` left behind is stripped (mirrors ``format_movie_folder``). The default
    format ("{show} - SxxExx") is unaffected.

    ``extra_episodes`` carries the additional episodes of a combined track (one
    file holding several episodes); they extend the episode token into the
    ``S01E01-E03`` range form. The format string itself stays single-episode, so a
    user's custom format needs no change to support combined tracks.

    ``episode_title`` fills ``{episode_title}`` (for a combined track, the titles
    already joined). It is sanitized and capped here; when it is missing or empty
    the placeholder is removed together with its surrounding separator. The title
    is inserted last, after the empty-group strip and the range splice, so its
    text can never be taken for part of the episode code.
    """
    # format_map keeps an unknown placeholder raising KeyError → safe fallback,
    # while avoiding CodeQL's missing-named-argument false positive on the
    # user-controlled format string (see format_season_folder).
    try:
        result = fmt.format_map(
            {
                "show": show,
                "season": season,
                "episode": episode,
                "year": year if year is not None else "",
                "tmdb_id": tmdb_id if tmdb_id is not None else "",
                "episode_title": _TITLE_MARK,
            }
        )
    except (KeyError, ValueError, IndexError):
        result = f"{show} - S{season:02d}E{episode:02d}"
    title = clean_episode_title(episode_title)
    if not title:
        result = _drop_title_mark(result)
    result = _strip_empty_name_groups(result)
    result = _append_extra_episodes(result, episode, extra_episodes)
    if title:
        result = result.replace(_TITLE_MARK, title)
    return sanitize_filename(result)


def _strip_trailing_year(title: str, year: int | None) -> str:
    """Drop a trailing "(YEAR)" / "[YEAR]" that equals the year about to be added.

    A movie imported from an already-organized folder ("Name (2023)") arrives
    with the year in its title, and the default "{title} ({year})" format added
    it again, one more "(2023)" per import (#937). Only the same year, and only
    in brackets, so a title that merely ends in a number ("Blade Runner 2049") or
    a different bracketed year is left alone.
    """
    if year is None:
        return title
    stripped = re.sub(rf"(?:\s*[\(\[]\s*{int(year)}\s*[\)\]])+\s*$", "", title)
    return stripped or title


def format_movie_folder(
    fmt: str, title: str, year: int | None, tmdb_id: str | int | None = None
) -> str:
    """Format a movie folder name from a config format string.

    Mirrors ``format_tv_show_folder``: ``{tmdb_id}`` lets same-name movies coexist
    (Plex ``{tmdb-NNNN}`` / Jellyfin ``[tmdbid-NNNN]``). Empty groups are stripped
    when year/id are missing, so a stable id tag never degrades to ``Blade Runner
    {tmdb-}``. ``format_map`` (not ``format(**...)``) keeps an unknown placeholder
    raising KeyError into the safe fallback while avoiding CodeQL's
    missing-named-argument false positive (see ``format_season_folder``). A falsy
    or whitespace-only ``fmt`` falls back to the bare title, matching
    ``format_tv_show_folder``.
    """
    fmt = (fmt or "").strip()
    if not fmt:
        return sanitize_filename(title)
    if "{year}" in fmt:
        title = _strip_trailing_year(title, year)
    try:
        result = fmt.format_map(
            {
                "title": title,
                "year": year if year is not None else "",
                "tmdb_id": tmdb_id if tmdb_id is not None else "",
            }
        )
    except (KeyError, ValueError, IndexError):
        result = f"{title} ({year})" if year else title
    return sanitize_filename(_strip_empty_name_groups(result))


def format_movie_filename(
    fmt: str,
    title: str,
    year: int | None,
    tmdb_id: str | int | None = None,
    edition: str | None = None,
) -> str:
    """Format a movie filename (no extension) from a config format string.

    Mirrors ``format_movie_folder`` but adds ``{edition}`` for Plex's
    ``{edition-Director's Cut}`` convention, which belongs on the file rather than
    the folder. Empty groups are stripped, so a movie with no edition renders
    byte-identically to the bare folder format and pre-#576 libraries are
    untouched.

    Unlike ``format_movie_folder``, a blank ``fmt`` is intentionally NOT
    special-cased here: an empty movie filename format means "reuse the folder
    format", and that fallback is applied at the call site rather than in this
    formatter.
    """
    # `edition` is free text from the review queue and gets embedded inside a
    # literal "{edition-...}" tag, so it needs shielding the other placeholders
    # (numeric ids, titles) do not:
    #   - braces would break out of the tag ("Weird}Name" -> "{edition-Weird}Name}")
    #   - a trailing hyphen makes _strip_empty_name_groups see "{edition-Cut-}" as
    #     an EMPTY tag and delete the whole thing, losing the edition silently
    if edition:
        edition = edition.replace("{", "").replace("}", "").strip().rstrip("-").strip()
    if "{year}" in fmt:
        title = _strip_trailing_year(title, year)
    try:
        result = fmt.format_map(
            {
                "title": title,
                "year": year if year is not None else "",
                "tmdb_id": tmdb_id if tmdb_id is not None else "",
                "edition": edition if edition is not None else "",
            }
        )
    except (KeyError, ValueError, IndexError):
        result = f"{title} ({year})" if year else title
    return sanitize_filename(_strip_empty_name_groups(result))


def _strip_empty_name_groups(name: str) -> str:
    """Remove empty (), {..-}, [..-] groups left when year/tmdb_id are absent,
    consuming the whitespace that preceded each removed group so no double space
    is left behind. Does NOT collapse other internal whitespace — so a bare
    default format ("{show}") yields a byte-identical folder to pre-feature
    behavior (e.g. a sanitized "Tom  Jerry" double space is preserved).

    A populated tag like "{tmdb-3452}" is preserved (the char before '}' is a
    digit, not '-'); genuinely non-empty parens like "(US)" are preserved too.
    """
    name = re.sub(r"\s*\(\s*\)", "", name)  # empty parens (+ leading ws)
    name = re.sub(r"\s*\{[^{}]*-\s*\}", "", name)  # empty Plex tag, e.g. {tmdb-}
    name = re.sub(r"\s*\[[^\[\]]*-\s*\]", "", name)  # empty Jellyfin tag, e.g. [tmdbid-]
    return _strip_dangling_separators(name.strip())


def _strip_dangling_separators(name: str) -> str:
    """Drop a " - " separator an empty placeholder left dangling.

    "{title} ({year}) - {edition}" is the form Jellyfin needs to group movie
    versions, and with no edition it rendered "Movie (2001) -". Only a separator
    with whitespace on its open side is touched: at the end (" -"), at the start
    ("- "), doubled (" -  - ") where an empty middle placeholder sat, or before
    another part ("{title} - {edition} ({year})" -> "Movie -  (2001)", spotted by
    the two spaces the empty placeholder leaves after the hyphen). A hyphen inside
    a word ("Spider-Man") or a single spaced separator mid-name
    ("X-Men - Days of Future Past") never matches, so a name without an empty
    placeholder is returned unchanged. Known limit: a title that itself ends in
    " -" or starts with "- " loses it. Only the ASCII hyphen is handled.
    """
    name = re.sub(r"\s+-(?:\s+-)+(?=\s)", " -", name)  # doubled " -  - " -> " -"
    name = re.sub(r"\s+-\s{2,}(?=\S)", " ", name)  # " -  (2001)" -> " (2001)"
    name = re.sub(r"(?:\s+-)+$", "", name)  # trailing " -"
    name = re.sub(r"^(?:-\s+)+", "", name)  # leading "- "
    return name


def format_tv_show_folder(fmt: str, show: str, year: int | None, tmdb_id: str | int | None) -> str:
    """Format the show *directory* name from a config format string.

    Mirrors ``format_movie_folder`` but adds a ``{tmdb_id}`` placeholder for
    media-server disambiguation (Plex ``{tmdb-NNNN}`` / Jellyfin ``[tmdbid-NNNN]``).
    Empty groups are stripped when year/id are missing, so the stable id tag never
    degrades to ``Frasier {tmdb-}``. A falsy/empty/whitespace-only ``fmt`` (e.g. an
    existing DB that backfilled '') falls back to the bare show name == current
    behavior — a whitespace-only format must NOT collapse the show-folder level.
    """
    fmt = (fmt or "").strip()
    if not fmt:
        return sanitize_filename(show)
    try:
        result = fmt.format_map(
            {
                "show": show,
                "year": year if year is not None else "",
                "tmdb_id": tmdb_id if tmdb_id is not None else "",
            }
        )
    except (KeyError, ValueError, IndexError):
        result = show
    return sanitize_filename(_strip_empty_name_groups(result))


def _format_uses(fmt: str, field: str) -> bool:
    """Whether the format string references ``{field}`` (False for a malformed format)."""
    import string

    try:
        return any(name == field for _, name, _, _ in string.Formatter().parse(fmt) if name)
    except (ValueError, IndexError):
        return False


def validate_naming_format(fmt: str, allowed: set[str]) -> str | None:
    """Validate a naming format string. Returns error message or None if valid."""
    import string

    try:
        formatter = string.Formatter()
        fields = [name for _, name, _, _ in formatter.parse(fmt) if name is not None]
    except (ValueError, IndexError) as e:
        return f"Invalid format string: {e}"

    unknown = set(fields) - allowed
    if unknown:
        return f"Unknown placeholders: {unknown}. Allowed: {allowed}"

    # Check for path traversal
    if ".." in fmt or fmt.startswith("/") or fmt.startswith("\\"):
        return "Format must not contain path traversal characters"

    return None


def clean_movie_name(raw_name: str) -> str:
    """Clean up a movie name from volume label or filename.

    Converts: "THE_SOCIAL_NETWORK" -> "The Social Network"
    """
    # Replace underscores and dashes with spaces
    name = raw_name.replace("_", " ").replace("-", " ")

    # Remove common disc identifiers
    patterns_to_remove = [
        r"\s*disc\s*\d+",  # "Disc 1", "Disc 2"
        r"\s*d\d+",  # "D1", "D2"
        r"\s*cd\s*\d+",  # "CD1", "CD2"
        r"\s*dvd\s*\d+",  # "DVD1"
        r"\s*bluray",  # "BLURAY"
        r"\s*blu-ray",  # "Blu-ray"
        r"\s*bd\s*\d*",  # "BD", "BD50"
        r"\s*uhd",  # "UHD"
        r"\s*4k",  # "4K"
        r"\s*hdr",  # "HDR"
        r"\s*dolby\s*vision",  # "Dolby Vision"
    ]

    for pattern in patterns_to_remove:
        name = re.sub(pattern, "", name, flags=re.IGNORECASE)

    # Clean up extra spaces
    name = re.sub(r"\s+", " ", name).strip()

    # Title case
    name = name.title()

    # Fix common title case issues (articles, conjunctions)
    small_words = [
        "a",
        "an",
        "the",
        "and",
        "but",
        "or",
        "for",
        "nor",
        "on",
        "at",
        "to",
        "by",
        "of",
        "in",
    ]
    words = name.split()
    for i, word in enumerate(words):
        if i > 0 and word.lower() in small_words:
            words[i] = word.lower()
    name = " ".join(words)

    return name


def _existing_media(dest_file: Path) -> Path | None:
    """The file already occupying ``dest_file``'s library slot, if any.

    The slot is the name WITHOUT its container: ``Show - S01E01.mkv`` and
    ``Show - S01E01.mp4`` are the same episode to Plex/Jellyfin, which would list
    both. So an existing file under the same stem with any other importable video
    extension is a conflict too, not only an exact-name match.
    """
    if dest_file.exists():
        return dest_file
    for suffix in sorted(IMPORTABLE_VIDEO_EXTENSIONS):
        if suffix == dest_file.suffix.lower():
            continue
        sibling = dest_file.with_suffix(suffix)
        if sibling.exists():
            return sibling
    return None


def resolve_conflict(dest_file: Path, conflict_resolution: str) -> tuple[Path | None, dict | None]:
    """Resolve a destination-file conflict according to the chosen strategy.

    Returns a (resolved_path, early_return) tuple:
    - ("overwrite") deletes the existing file and returns (dest_file, None)
    - ("rename") picks the next free "(vN)" path and returns (versioned, None)
    - ("skip") returns (None, {"skipped": True})
    - ("ask"/unknown) returns (None, {...}) with FILE_EXISTS conflict details

    "Exists" means the slot is taken in any video container (``_existing_media``),
    so overwrite replaces an ``.mkv`` with an incoming ``.mp4`` rather than leaving
    both. When the slot is free, returns (dest_file, None) unchanged.
    The early_return dict carries only conflict-specific keys; callers merge it
    with their own result shape.
    """
    existing = _existing_media(dest_file)
    if existing is None:
        return dest_file, None

    if conflict_resolution == "overwrite":
        logger.info(f"Overwriting existing file: {existing}")
        existing.unlink()
        return dest_file, None

    if conflict_resolution == "rename":
        # Find next available version
        counter = 2
        while True:
            versioned = dest_file.with_stem(f"{dest_file.stem} (v{counter})")
            if _existing_media(versioned) is None:
                logger.info(f"Renaming to avoid conflict: {versioned}")
                return versioned, None
            counter += 1

    if conflict_resolution == "skip":
        logger.info(f"Skipping file due to conflict: {existing}")
        return None, {"success": True, "skipped": True}

    # "ask" or unknown — return conflict info for user review
    return None, {
        "success": False,
        "error": f"File already exists: {existing}",
        "error_code": "FILE_EXISTS",
        "existing_path": str(existing),
    }


def _copy_metadata_best_effort(src: Path, dest: Path) -> None:
    """Carry mode bits and timestamps over to ``dest``, if the filesystem allows it.

    Network and ACL-managed mounts refuse ``chmod``/``utime`` from a user that may
    still write the file (EPERM, EACCES, ENOTSUP). The file is complete either way,
    so a refusal is logged and ignored rather than failing the organize (#957).
    """
    try:
        shutil.copystat(str(src), str(dest))
    except OSError as e:
        logger.warning(
            f"Copied {src.name} to {dest}, but the library filesystem would not take "
            f"its permissions/timestamps ({e}); keeping the file with the defaults."
        )


def move_media_file(src: Path, dest: Path, *, attempts: int = 3, delay: float = 0.5) -> None:
    """Move ``src`` onto ``dest``, leaving nothing behind when it fails.

    ``shutil.move`` catches a bare ``OSError`` around ``os.rename`` and then
    silently degrades to copy-then-delete. On Windows an open handle on the
    source (the transcript prewarmer's ffmpeg, or a review track opened in an
    external player) fails the rename AND the post-copy unlink, so the copy is
    left sitting in the library while the caller sees an exception. The next
    retry then reports FILE_EXISTS against our own orphan, and discarding the
    episode is the only way out (#642).

    So: retry the atomic rename first, because these locks are transient, and
    if the copy fallback cannot remove the source afterwards, roll the copy
    back. A failed organize must leave the filesystem unchanged so that a
    retry is clean.

    Raises OSError when the move could not be completed.
    """
    last: OSError | None = None
    for attempt in range(1, attempts + 1):
        try:
            # os.replace, not os.rename: the caller has already run
            # resolve_conflict, so an existing dest is intentional
            # ("overwrite"), and replace is atomic where rename is not.
            os.replace(src, dest)
            return
        except OSError as e:
            last = e
            # A cross-device move can never succeed via rename. Fall through
            # to the copy path immediately instead of sleeping out the budget.
            if e.errno == errno.EXDEV:
                break
            if attempt < attempts:
                logger.warning(
                    f"Rename attempt {attempt}/{attempts} failed for {src.name} "
                    f"({e}); retrying in {delay}s"
                )
                time.sleep(delay)

    # Rename is not going to work (cross-device, or the handle outlived our
    # budget). Copy, then delete. Both halves clean up after themselves.
    try:
        # Data first, metadata second, and only the data is required. shutil.copy2
        # treats a refused chmod as a failed copy, but NFS, SMB and ZFS-ACL library
        # mounts routinely let the container write a file and not change its mode,
        # which failed every organize with the movie already in place (#957).
        shutil.copyfile(str(src), str(dest))
        _copy_metadata_best_effort(src, dest)
        # The staging rip is the only other copy, so it is deleted below only once
        # the library copy is known to be whole.
        src_size, dest_size = os.stat(src).st_size, os.stat(dest).st_size
        if src_size != dest_size:
            raise OSError(
                errno.EIO,
                f"Copy of {src} to {dest} is incomplete ({dest_size} of {src_size} bytes)",
            )
    except OSError:
        # A partial copy is worse than no copy: it looks like a real library
        # file to every later run.
        try:
            os.unlink(dest)
        except FileNotFoundError:
            pass  # nothing was created, so there is nothing to clean up
        except OSError:
            logger.error(
                f"Could not remove the partial copy at {dest} after a failed "
                "copy; it has to be deleted by hand before a retry can succeed."
            )
        raise

    try:
        os.unlink(src)
    except OSError as e:
        # The rollback can itself fail: an antivirus or indexer briefly holding
        # the copy we just made, or a delete-restricted ACL on the library. Say
        # which case this is, because "retry me" and "there is an orphan in the
        # library" need opposite responses from the caller, and claiming the
        # first while the second is true recreates #642 with a reassuring
        # message on top of it.
        rolled_back = True
        try:
            os.unlink(dest)
        except OSError:
            rolled_back = False
        detail = (
            "The copy was rolled back, so this is safe to retry."
            if rolled_back
            else f"The copy at {dest} could NOT be removed either, so it has to "
            "be deleted by hand before a retry can succeed."
        )
        raise OSError(
            f"Could not remove {src} after copying it to {dest}; the file is "
            f"in use. {detail} Original error: {e}"
        ) from (last or e)


def check_library_writable(library_path: Path | str | None, *, create: bool = True) -> str | None:
    """Return a human-readable reason ``library_path`` is unusable, or None.

    Probes the root with a touch/unlink so a permissions or mount problem is
    reported BEFORE a job enters ORGANIZING (#563). Docker users hit this
    constantly via PUID/volume mismatches, and the failure was previously
    invisible until after the rip.

    ``create=False`` makes the check non-destructive: a path that does not
    exist yet is accepted rather than created. Use it for settings-time
    validation, where creating directories as a side effect of *validating*
    would be surprising, and where a not-yet-mounted share must not be
    rejected. The organize path (which is about to create the tree anyway)
    uses the default.
    """
    if not library_path or str(library_path).strip() in ("", "."):
        return "Path is not configured. Set it in Settings."

    root = Path(library_path).expanduser()
    if not create and not root.exists():
        return None

    # Unique probe name per call: two jobs organizing into the same library root
    # concurrently would otherwise unlink each other's probe, and the resulting
    # FileNotFoundError would report a perfectly writable path as broken.
    probe = root / f".engram-write-test-{uuid.uuid4().hex}"
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe.touch()
    except OSError as e:
        return f"{root} is not writable: {e}"
    finally:
        # Never leave the probe behind, and never fail the check on cleanup:
        # the write already proved what we were asking.
        with contextlib.suppress(OSError):
            probe.unlink()
    return None


def find_main_movie_file(staging_dir: Path) -> Path | None:
    """Find the main movie file (largest video file) in a staging directory."""
    mkv_files = list_video_files(staging_dir)

    if not mkv_files:
        return None

    # Return the largest file (main movie)
    return max(mkv_files, key=lambda f: f.stat().st_size)


def find_extras(staging_dir: Path, main_file: Path) -> list[Path]:
    """Find extra/bonus content files (all video files except the main movie)."""
    mkv_files = list_video_files(staging_dir)
    return [f for f in mkv_files if f != main_file]


def _movie_library_root(library_path: Path | None) -> tuple[Path | None, str | None]:
    """The movies library root, created if needed, or ``(None, error)``."""
    # Imported function-locally to avoid a circular import with config_service.
    from app.services.config_service import get_config_sync

    if library_path is None:
        library_path = Path(get_config_sync().library_movies_path)
    if not library_path or str(library_path) in ("", ".", "./library/movies"):
        return None, "Library path not configured. Please set Movies Library path in Settings."
    try:
        library_path = Path(library_path)
        library_path.mkdir(parents=True, exist_ok=True)
        logger.info(f"Ensured library path exists: {library_path}")
    except Exception as e:
        return None, f"Cannot create library directory {library_path}: {e}"
    return library_path, None


def _enabled_extra_names(cfg, names: dict[Path, str] | None) -> dict[Path, str]:
    """``names`` when the user wants extras named after them (#1010), else none."""
    return names if names and getattr(cfg, "keep_extra_names", False) else {}


def _free_extra_path(extras_dir: Path, name: str, suffix: str) -> Path:
    """``name`` in ``extras_dir``, or ``name (2)``, ``(3)``... when it is taken."""
    dest = extras_dir / f"{name}{suffix}"
    n = 2
    while _existing_media(dest) is not None:
        dest = extras_dir / f"{name} ({n}){suffix}"
        n += 1
    return dest


def _move_extras(
    extras: list[Path], extras_dir: Path, names: dict[Path, str] | None = None
) -> dict[str, Path]:
    """Move ``extras`` into ``extras_dir``, returning name -> destination.

    An extra listed in ``names`` is filed under that name, every other one as
    ``Extra N``. Numbering continues past extras already in the folder, so a second disc of
    the same movie (or a bonus disc) adds to them instead of overwriting them:
    ``move_media_file`` replaces whatever sits at its destination.
    """
    extras_dir.mkdir(parents=True, exist_ok=True)
    mapping: dict[str, Path] = {}
    i = 1
    for extra in extras:
        suffix = library_suffix(extra)
        name = (names or {}).get(extra)
        if name:
            extra_dest = _free_extra_path(extras_dir, name, suffix)
        else:
            while _existing_media(extras_dir / f"Extra {i}{suffix}") is not None:
                i += 1
            extra_dest = extras_dir / f"Extra {i}{suffix}"
            i += 1
        logger.info(f"Moving extra: {extra.name} -> {extra_dest}")
        move_media_file(extra, extra_dest)
        mapping[extra.name] = extra_dest
    return mapping


def organize_movie_extras(
    files: list[Path],
    movie_name: str,
    year: int | None = None,
    library_path: Path | None = None,
    *,
    tmdb_id: str | int | None = None,
    already_clean: bool = False,
    extra_names: dict[Path, str] | None = None,
) -> dict:
    """File every one of ``files`` under the movie's ``Extras/``, with no feature.

    For a disc that carries only bonus content for a movie (#813): the folder is
    named exactly as ``organize_movie`` names it, so the extras land beside the
    film whether or not it is in the library yet. ``extra_names`` is as in
    ``organize_movie``.

    Returns:
        dict with 'success', 'extras_dir', 'moved', 'error' keys. 'moved' maps each
        source path (``str``, the full path: an import can hold two files of the same
        name in different folders) to its destination. On a failed move it still
        lists the files already moved.
    """
    from app.services.config_service import get_config_sync

    library_path, error = _movie_library_root(library_path)
    if error:
        return {"success": False, "extras_dir": None, "moved": {}, "error": error}

    clean_name = movie_name if already_clean else clean_movie_name(movie_name)
    cfg = get_config_sync()
    folder_name = format_movie_folder(cfg.naming_movie_format, clean_name, year, tmdb_id)
    names = _enabled_extra_names(cfg, extra_names)
    extras_dir = library_path / folder_name / "Extras"
    moved: dict[str, Path] = {}
    try:
        for f in files:
            moved[str(f)] = _move_extras([f], extras_dir, names)[f.name]
    except Exception as e:
        logger.exception("Error filing movie extras")
        return {"success": False, "extras_dir": extras_dir, "moved": moved, "error": str(e)}
    return {"success": True, "extras_dir": extras_dir, "moved": moved, "error": None}


def organize_movie(
    staging_dir: Path,
    movie_name: str,
    year: int | None = None,
    library_path: Path | None = None,
    move_extras: bool = True,
    conflict_resolution: str = "ask",
    *,
    tmdb_id: str | int | None = None,
    edition: str | None = None,
    already_clean: bool = False,
    extra_files: list[Path] | None = None,
    extra_names: dict[Path, str] | None = None,
) -> dict:
    """Organize a ripped movie into the library.

    Args:
        staging_dir: Path to the staging directory with MKV files
        movie_name: Clean movie name (will be further sanitized)
        year: Optional release year for folder naming
        library_path: Override for library path (defaults to settings)
        move_extras: Whether to move extra content as well
        conflict_resolution: How to handle file conflicts: "ask", "overwrite", "rename", "skip"
        tmdb_id: TMDB movie id, used only when the configured folder/filename
            format includes ``{tmdb_id}``.
        edition: Edition label (e.g. "Final Cut"). Rendered via the ``{edition}``
            placeholder in the FILENAME format; Plex reads the tag off the file.
            Passed as a real argument rather than concatenated into ``movie_name``
            so ``clean_movie_name`` cannot flatten it (#576).
        already_clean: True when ``movie_name`` is a canonical TMDB title that must
            not be run through ``clean_movie_name`` (which is built for volume
            labels and would turn "Spider-Man" into "Spider Man").
        extra_files: The exact files to treat as extras, instead of every other MKV
            in the main file's folder. A manual import's folder belongs to the user
            and may hold MKVs the job never scanned; sweeping those into Extras/
            would move files nobody asked Engram to touch (#676). ``None`` keeps
            the folder scan, which is right for Engram's own staging directory.
        extra_names: Descriptive names by source file (``extra_names_by_file``), used
            instead of ``Extra N`` when the ``keep_extra_names`` setting is on (#1010).

    Returns:
        dict with 'success', 'main_file', 'extras', 'extras_mapping', 'error' keys
    """
    # Imported function-locally to avoid a circular import with config_service.
    from app.services.config_service import get_config_sync

    library_path, error = _movie_library_root(library_path)
    if error:
        return {
            "success": False,
            "main_file": None,
            "extras": [],
            "extras_mapping": {},
            "error": error,
        }

    # Check if input is a file (manual selection) or directory (auto-detect)
    if staging_dir.is_file():
        main_file = staging_dir
        staging_dir = main_file.parent  # Update staging_dir for extras search
        logger.info(f"Using selected main movie file: {main_file.name}")
    else:
        # Find the main movie file in directory
        main_file = find_main_movie_file(staging_dir)
        if not main_file:
            return {
                "success": False,
                "main_file": None,
                "extras": [],
                "extras_mapping": {},
                "error": (
                    "No video files found in staging directory: "
                    f"{describe_staging_contents(staging_dir)}"
                ),
            }

    # Clean the movie name unless the caller says it is already canonical.
    # clean_movie_name is built for volume labels (THE_SOCIAL_NETWORK) and would
    # corrupt a TMDB title (Spider-Man -> Spider Man, Se7en -> Se7En).
    clean_name = movie_name if already_clean else clean_movie_name(movie_name)

    # Load naming formats from config
    cfg = get_config_sync()
    folder_name = format_movie_folder(cfg.naming_movie_format, clean_name, year, tmdb_id)
    # A blank filename format (the default) means "reuse the folder format", which
    # is exactly the pre-#576 behavior: the folder name was used verbatim as the
    # filename. Inheriting rather than hardcoding a shape keeps a customized folder
    # format propagating to the file instead of the two silently disagreeing.
    file_fmt = (getattr(cfg, "naming_movie_file_format", "") or "").strip()
    if not file_fmt:
        # Inherit the folder format. Fall back to the bare title when that is
        # itself blank, so a cleared folder format cannot leave the filename with
        # nothing but an edition tag ("{edition-Final Cut}.mkv").
        file_fmt = (cfg.naming_movie_format or "").strip() or "{title}"
        # Plex reads the edition tag off the FILE, so an inherited format still
        # earns the tag when there is an edition. Appended only when one exists,
        # so a no-edition movie stays byte-identical to its folder name.
        if edition:
            file_fmt = file_fmt + " {{edition-{edition}}}"
    file_stem = format_movie_filename(file_fmt, clean_name, year, tmdb_id, edition)
    # `format_movie_filename` has no blank-format guard of its own because blank
    # means "inherit", which is resolved above. But the INHERITED format can itself
    # be blank (a user who cleared naming_movie_format), which would otherwise file
    # the movie as a bare ".mkv". Fall back to the folder name, which has its own
    # guard and degrades to the bare title.
    file_name = f"{file_stem or folder_name}{library_suffix(main_file)}"

    # Create destination directory
    dest_dir = library_path / folder_name
    dest_dir.mkdir(parents=True, exist_ok=True)

    dest_file = dest_dir / file_name

    logger.info(f"Moving main movie: {main_file.name} -> {dest_file}")

    # Check if destination exists and handle conflict
    dest_file, early = resolve_conflict(dest_file, conflict_resolution)
    if early:
        return {**early, "main_file": None, "extras": [], "extras_mapping": {}}

    try:
        # Move main movie
        move_media_file(main_file, dest_file)

        extras_mapping: dict[str, Path] = {}

        # Move extras if requested
        if move_extras:
            if extra_files is None:
                extras = find_extras(staging_dir, main_file)
            else:
                extras = [f for f in extra_files if f != main_file and f.exists()]
            if extras:
                extras_mapping = _move_extras(
                    extras, dest_dir / "Extras", _enabled_extra_names(cfg, extra_names)
                )
        moved_extras = list(extras_mapping.values())

        # Clean up empty staging directory
        try:
            if _is_engram_staging_subdir(staging_dir, cfg):
                entries = list(staging_dir.iterdir())
                leftovers = [p for p in entries if p.is_file() and is_macos_metadata_file(p)]
                if len(leftovers) == len(entries):
                    for p in leftovers:
                        p.unlink()
                    staging_dir.rmdir()
                    logger.info(f"Cleaned up empty staging dir: {staging_dir}")
        except Exception as e:
            logger.warning(f"Could not clean staging dir: {e}")

        return {
            "success": True,
            "main_file": dest_file,
            "extras": moved_extras,
            "extras_mapping": extras_mapping,
            "error": None,
        }

    except Exception as e:
        logger.exception("Error organizing movie")
        return {
            "success": False,
            "main_file": None,
            "extras": [],
            "extras_mapping": {},
            "error": str(e),
        }


def _resolved(path: str | Path | None) -> Path | None:
    if not path:
        return None
    try:
        return Path(path).resolve()
    except OSError:
        return None


def _is_engram_staging_subdir(directory: Path, cfg) -> bool:
    """True when ``directory`` lies strictly inside the configured ``staging_path``.

    Only such directories (Engram's ``job_*`` rip folders) are Engram's to tidy;
    anything else is a folder the user picked for import. The import watch
    folder and everything in it stay the user's even when it sits inside
    ``staging_path``.
    """
    staging_root = _resolved(getattr(cfg, "staging_path", None))
    target = _resolved(directory)
    if staging_root is None or target is None or target == staging_root:
        return False
    watch = _resolved(getattr(cfg, "import_watch_path", None))
    if watch is not None and target.is_relative_to(watch):
        return False
    return target.is_relative_to(staging_root)


def sanitize_filename(name: str) -> str:
    """Remove invalid filename characters."""
    # Remove characters not allowed in Windows filenames
    invalid_chars = '<>:"/\\|?*'
    for char in invalid_chars:
        name = name.replace(char, "")

    # Also remove leading/trailing spaces and dots
    name = name.strip(". ")

    return name


# Longest variant label kept in a filename; a label is a short tag, not a title.
VARIANT_LABEL_MAX_LENGTH = 64


def sanitize_variant_label(label: str | None) -> str:
    """A TV variant label as it goes into a filename, or "" for none (#966).

    Invalid filename characters and braces are dropped (braces carry meaning in
    Plex tags), whitespace is collapsed, and the result is capped at
    ``VARIANT_LABEL_MAX_LENGTH``. A label that empties out means "no variant", so
    the file keeps its plain episode name.
    """
    if not label:
        return ""
    cleaned = label.replace("{", "").replace("}", "")
    cleaned = sanitize_filename(re.sub(r"\s+", " ", cleaned))
    return cleaned[:VARIANT_LABEL_MAX_LENGTH].strip(". ")


# Convenience instance
class MovieOrganizer:
    """High-level interface for organizing movies."""

    def organize(
        self,
        staging_dir: Path,
        volume_label: str,
        detected_name: str | None = None,
        year: int | None = None,
        *,
        tmdb_id: str | int | None = None,
        edition: str | None = None,
        already_clean: bool = False,
        conflict_resolution: str = "ask",
        move_extras: bool = True,
        extra_names: dict[Path, str] | None = None,
    ) -> dict:
        """Organize a movie from staging to library.

        Uses detected_name if provided, otherwise falls back to volume_label.
        """
        movie_name = detected_name or volume_label
        return organize_movie(
            staging_dir,
            movie_name,
            year,
            move_extras=move_extras,
            conflict_resolution=conflict_resolution,
            tmdb_id=tmdb_id,
            edition=edition,
            already_clean=already_clean,
            extra_names=extra_names,
        )


movie_organizer = MovieOrganizer()


def organize_tv_episode(
    source_file: Path,
    show_name: str,
    episode_code: str,
    library_path: Path | None = None,
    conflict_resolution: str = "ask",
    *,
    year: int | None = None,
    tmdb_id: str | None = None,
    ordering: str = "aired",
    episode_group_id: str | None = None,
    episode_namespace: str | None = None,
    variant: str | None = None,
) -> dict:
    """Organize a ripped TV episode into the library.

    Args:
        source_file: Path to the MKV file to move
        show_name: Name of the TV show (e.g., "The Office")
        episode_code: CANONICAL (TMDB aired-order) episode code (e.g., "S01E01").
            Always the canonical identity — never a projected number. May be a
            multi-episode code ("S01E01-E03") when one track holds several
            episodes (segment-format shows); the file is then named with the
            Plex/Jellyfin range form so both scanners resolve every episode.
        library_path: Override for library path (defaults to settings)
        conflict_resolution: How to handle file conflicts: "ask", "overwrite", "rename", "skip"
        tmdb_id: Show's TMDB id; required to project a non-aired ordering.
        ordering: Output ordering for the FILENAME only ("aired" = identity).
            The canonical episode_code is unchanged; only the on-disk numbers
            are projected, so matched_episode and the fingerprint key stay
            canonical (#200).
        episode_group_id: Resolved TMDB group id for ``ordering`` (unused here;
            accepted so callers can pass the resolver's full result for audit).
        year: First-air year used for same-name show disambiguation in the folder
            name (e.g. Frasier 1993 vs 2023). Only affects the show folder when
            the configured ``naming_tv_show_format`` includes ``{year}``.
        episode_namespace: The job's episode numbering (``tmdb`` | ``tvdb``). Only read
            when the episode format uses ``{episode_title}``, so the title comes from the
            same catalogue as ``episode_code``. ``None`` keeps the ambient namespace.
        variant: The title's variant label (``DiscTitle.edition`` on a TV title, #966),
            appended as ``<stem> - <label>`` so a second version of one episode
            ("Special Edition", "Commentary", or a hand-labelled ``pt1`` half) gets
            its own library slot. Blank or ``None`` leaves the name untouched.

    Returns:
        dict with 'success', 'final_path', 'error' keys
    """
    # Imported function-locally to avoid a circular import with config_service.
    from app.core.episode_codes import parse_episode_code
    from app.services.config_service import get_config_sync

    if library_path is None:
        library_path = Path(get_config_sync().library_tv_path)

    # Validate library path
    if not library_path or str(library_path) in ("", ".", "./library/tv"):
        return {
            "success": False,
            "final_path": None,
            "error": "Library path not configured. Please set TV Library path in Settings.",
        }

    # Parse episode code to extract the season and its episode number(s). Anchored
    # parsing: a multi-episode code yields every part, so a combined track can
    # never be silently filed under its first episode alone.
    parsed = parse_episode_code(episode_code)
    if not parsed:
        return {
            "success": False,
            "final_path": None,
            "error": f"Invalid episode code format: {episode_code}",
        }

    season_num, episode_nums = parsed

    # Load naming format from config
    cfg = get_config_sync()

    # Project the CANONICAL (aired) number to the chosen output ordering for the
    # filename only (#200). This is the one and only projection seam: matched_episode
    # in the DB and the fingerprint key stay canonical. Aired/no-tmdb_id is a no-op.
    # Every part of a multi-episode code is projected, so a range stays contiguous
    # in the output ordering rather than mixing orderings within one filename.
    # A TheTVDB-numbered job ("tvdb") is never projected: its code is already the
    # output number.
    out_season, out_episodes = season_num, list(episode_nums)
    was_projected = False
    projected_code: str | None = None
    if ordering not in ("aired", "tvdb") and tmdb_id:
        from app.core.episode_ordering import project_episode

        projected: list[int] = []
        seasons: set[int] = set()
        for episode_num in episode_nums:
            projected_season, projected_episode = project_episode(
                tmdb_id, ordering, season_num, episode_num, cfg.tmdb_api_key
            )
            seasons.add(projected_season)
            projected.append(projected_episode)
        # A filename carries ONE season number. If the chosen ordering scatters a
        # combined track's episodes across seasons there is no honest projection
        # of it, and taking whichever season the loop happened to end on would
        # file the whole file under a season most of its episodes are not in.
        # Fall back to the canonical numbering, which at least describes the file.
        if len(seasons) == 1:
            out_season = seasons.pop()
            out_episodes = projected
            if (out_season, out_episodes) != (season_num, list(episode_nums)):
                was_projected = True
                projected_code = f"S{out_season:02d}E{out_episodes[0]:02d}" + "".join(
                    f"-E{e:02d}" for e in out_episodes[1:]
                )
                logger.info(f"Projected {episode_code} -> {projected_code} (ordering={ordering})")
        else:
            logger.warning(
                f"{ordering} ordering splits {episode_code} across seasons "
                f"{sorted(seasons)}; keeping the aired numbering for the filename "
                f"so it names one season honestly."
            )

    # Clean and sanitize names
    clean_show = sanitize_filename(show_name.strip())
    show_folder = format_tv_show_folder(cfg.naming_tv_show_format, clean_show, year, tmdb_id)
    season_folder = format_season_folder(cfg.naming_season_format, out_season)
    # The title belongs to the CANONICAL episode(s), so it is looked up from the
    # untouched ``episode_code`` even when the filename number was projected above.
    # Only formats that ask for it pay for the (cached) roster fetch.
    episode_title = None
    if _format_uses(cfg.naming_episode_format, "episode_title"):
        from app.core.episode_titles import episode_title_for_code

        episode_title = episode_title_for_code(
            episode_code, tmdb_id, episode_namespace, cfg.tmdb_api_key
        )
    ep_stem = format_episode_filename(
        cfg.naming_episode_format,
        clean_show,
        out_season,
        out_episodes[0],
        year=year,
        tmdb_id=tmdb_id,
        extra_episodes=out_episodes[1:],
        episode_title=episode_title,
    )
    label = sanitize_variant_label(variant)
    if label:
        ep_stem = f"{ep_stem} - {label}"
    filename = f"{ep_stem}{library_suffix(source_file)}"

    # Build destination path. The show folder may carry year/tmdb-id so same-name
    # shows (Frasier 1993 vs 2023) coexist; default "{show}" == bare clean_show.
    library_path = Path(library_path)
    dest_dir = library_path / show_folder / season_folder
    dest_file = dest_dir / filename

    logger.info(f"Organizing TV episode: {source_file.name} -> {dest_file}")

    # Check if destination exists and handle conflict
    dest_file, early = resolve_conflict(dest_file, conflict_resolution)
    if early:
        if was_projected and early.get("error_code") == "FILE_EXISTS":
            early = {
                **early,
                "error": (
                    f"{early['error']} "
                    f"(projected from {episode_code} to {projected_code} via {ordering} ordering)"
                ),
            }
        return {**early, "final_path": None}

    try:
        # Ensure directory exists
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Move the file
        move_media_file(source_file, dest_file)

        logger.info(f"Successfully organized: {dest_file}")

        return {"success": True, "final_path": dest_file, "error": None}

    except Exception as e:
        logger.exception(f"Error organizing TV episode {source_file}")
        return {"success": False, "final_path": None, "error": str(e)}


def organize_tv_extras(
    source_file: Path,
    show_name: str,
    season: int,
    library_path: Path | None = None,
    disc_number: int = 1,
    extra_index: int = 1,
    title_index: int | None = None,
    *,
    year: int | None = None,
    tmdb_id: str | None = None,
    extra_name: str | None = None,
) -> dict:
    """Organize a ripped TV extra/bonus content into the library Extras folder.

    Args:
        source_file: Path to the MKV file to move
        show_name: Name of the TV show (e.g., "The Office")
        season: Season number
        library_path: Override for library path (defaults to settings)
        disc_number: Disc number for multi-disc sets (default: 1)
        extra_index: Index of this extra on the disc (default: 1)
        title_index: MakeMKV title index for unique naming (e.g., t03)
        year: First-air year for show-folder disambiguation (e.g. Frasier 1993 vs 2023).
            Only affects the folder when ``naming_tv_show_format`` includes ``{year}``.
        tmdb_id: Show's TMDB id for show-folder disambiguation. Only affects the folder
            when ``naming_tv_show_format`` includes ``{tmdb_id}``.
        extra_name: Descriptive name for this extra (``extra_name_for``), used when the
            ``keep_extra_names`` setting is on (#1010). When it is taken, the disc and
            title number are added, so a second disc's extra is kept beside the first.

    Returns:
        dict with 'success', 'final_path', 'error' keys
    """
    # Imported function-locally to avoid a circular import with config_service.
    from app.services.config_service import get_config_sync

    if library_path is None:
        library_path = Path(get_config_sync().library_tv_path)

    # Validate library path
    if not library_path or str(library_path) in ("", ".", "./library/tv"):
        return {
            "success": False,
            "final_path": None,
            "error": "Library path not configured. Please set TV Library path in Settings.",
        }

    # Load naming format from config
    cfg = get_config_sync()

    # Clean and sanitize names
    clean_show = sanitize_filename(show_name.strip())
    # Use the SAME disambiguated show folder as organize_tv_episode so an extra
    # and its episodes land under one show folder (TV-organize-paths-sync hazard).
    show_folder = format_tv_show_folder(cfg.naming_tv_show_format, clean_show, year, tmdb_id)
    season_folder = format_season_folder(cfg.naming_season_format, season)

    suffix = library_suffix(source_file)
    number = f"t{title_index:02d}" if title_index is not None else str(extra_index)

    # Build destination path
    library_path = Path(library_path)
    dest_dir = library_path / show_folder / season_folder / "Extras"
    if extra_name and getattr(cfg, "keep_extra_names", False):
        dest_file = dest_dir / f"{extra_name}{suffix}"
        taken = _existing_media(dest_file)
        if taken is not None and taken != source_file:
            dest_file = dest_dir / f"{extra_name} (Disc {disc_number} {number}){suffix}"
    else:
        dest_file = dest_dir / f"{clean_show} Disc {disc_number} Extra {number}{suffix}"

    logger.info(f"Organizing TV extra: {source_file.name} -> {dest_file}")

    existing = _existing_media(dest_file)
    if existing is not None:
        return {
            "success": False,
            "final_path": None,
            "error": f"Destination file already exists: {existing}",
            "error_code": "FILE_EXISTS",
        }

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        move_media_file(source_file, dest_file)
        logger.info(f"Successfully organized extra: {dest_file}")
        return {"success": True, "final_path": dest_file, "error": None}
    except Exception as e:
        logger.exception(f"Error organizing TV extra {source_file}")
        return {"success": False, "final_path": None, "error": str(e)}


class TVOrganizer:
    """High-level interface for organizing TV episodes."""

    def organize(
        self,
        source_file: Path,
        show_name: str,
        episode_code: str,
        *,
        tmdb_id: str | None = None,
        ordering: str = "aired",
        episode_group_id: str | None = None,
        year: int | None = None,
        conflict_resolution: str = "ask",
        episode_namespace: str | None = None,
        variant: str | None = None,
    ) -> dict:
        """Organize a TV episode from staging to library.

        Forwards the output-ordering controls AND show disambiguation (year/tmdb_id)
        to organize_tv_episode so the library-mode path (no explicit library_path)
        also honors them. episode_code stays canonical; only the filename is projected.
        """
        return organize_tv_episode(
            source_file,
            show_name,
            episode_code,
            conflict_resolution=conflict_resolution,
            tmdb_id=tmdb_id,
            ordering=ordering,
            episode_group_id=episode_group_id,
            year=year,
            episode_namespace=episode_namespace,
            variant=variant,
        )

    def organize_batch(
        self,
        files: list[tuple[Path, str]],
        show_name: str,
        *,
        year: int | None = None,
        tmdb_id: str | None = None,
    ) -> list[dict]:
        """Organize multiple TV episodes.

        Args:
            files: List of (file_path, episode_code) tuples
            show_name: Name of the TV show
            year: First-air year for show-folder disambiguation (threaded to organize).
            tmdb_id: Show's TMDB id for show-folder disambiguation.

        Returns:
            List of result dicts for each file
        """
        results = []
        for source_file, episode_code in files:
            result = self.organize(source_file, show_name, episode_code, year=year, tmdb_id=tmdb_id)
            results.append(result)
        return results


tv_organizer = TVOrganizer()
