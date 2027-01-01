"""Split a DVD title that holds several episodes end to end into its episodes.

Some TV DVDs, older anime above all, have no title per episode: one title of
hours plays them all, with chapters at the opening, the episode and the ending
of each. MakeMKV's segment map groups those chapters by episode ("1-3,4-6,7-9"),
so the cuts need no guessing. Where the map does not fit, as on a disc with two
versions of the video interleaved, chapters that repeat from one episode to the
next (an opening and an ending of one length) give the cuts instead. The split
copies the streams, never re-encodes.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from app.core.media_formats import glob_media
from app.core.security import sanitize_log_value

logger = logging.getLogger(__name__)

# ffmpeg cuts at the first keyframe at or after the time it is given, and a
# rounded chapter time can fall just past its own keyframe.
_CUT_LEAD_SECONDS = 0.1

# A title can end in chapters of a moment's black, which belong to no episode.
_LEFTOVER_SECONDS = 5.0

# A chapter at the same place in every episode, such as the opening, is a mark:
# at least this long, and equal to this within rounding.
_MARK_MIN_SECONDS = 20.0
_MARK_TOLERANCE = 1.0
# Chapters at fixed intervals would all be marks, and prove nothing.
_MARK_MIN_VARIETY = 60.0

_PROBE_TIMEOUT = 60
_COPY_TIMEOUT = 1800

# Between the title's name and a random ending, so two runs never share one.
PARTS_FOLDER = "_episodes-"

_PART_NAME_RE = re.compile(r"_part\d{2}\.mkv$", re.IGNORECASE)


# What a person can do about a long title that stays whole, by the buttons' names.
WHOLE_TITLE_HELP = (
    'If it is a film, press "Wrong title?" (or "Edit ID") on the dashboard and make it a movie. '
    'If it is episodes, Engram cannot tell where each starts: press "Split…" in review and '
    "give the chapters."
)


# The same, said before the rip.
WHOLE_DISC_HELP = (
    'If it is a film, press "Wrong title?" (or "Edit ID") on the dashboard and make it a movie. '
    "If it is episodes, confirm the series. Engram cannot tell where each one starts: once the "
    'disc is ripped and matched, press "Split…" in review and give the chapters.'
)


# For a file whose chapters are not known, as an imported one's.
NO_CHAPTERS_HELP = (
    'If it is a film, press "Wrong title?" (or "Edit ID") on the dashboard and make it a movie. '
    "If it is episodes, Engram cannot tell where each starts: split the file by hand, import "
    "the parts from a folder of their own, then cancel this disc."
)


# Said before the rip, when only the file's chapters can tell.
UNMAPPED_TITLE_HELP = (
    'If it is a film, press "Wrong title?" (or "Edit ID") on the dashboard and make it a movie. '
    "If it is episodes, confirm the series: Engram then looks in the ripped file for chapters "
    "that repeat in every episode, and splits it there."
)


SPLITTING_OFF_HELP = (
    'If it is a film, press "Wrong title?" (or "Edit ID") on the dashboard and make it a movie. '
    "If it is episodes, turn on the split_joined_episodes setting, then press "
    '"Re-match all" once the disc is ripped.'
)


class SplitError(Exception):
    """The title looked like joined episodes, but splitting it failed."""


@dataclass(frozen=True)
class EpisodePart:
    """One episode cut out of a joined title."""

    path: Path
    duration_seconds: int
    chapter_count: int


def is_episode_part(title) -> bool:
    """Whether a title row is a part this module made, not a title of the disc."""
    return bool(_PART_NAME_RE.search(getattr(title, "suggested_filename", None) or ""))


def split_parts(staging: Path) -> list[Path]:
    """Episodes split from titles of this staging folder that are gone from it.

    While a title is still there, its parts may be a split cut short.
    """
    return [
        part
        for part in glob_media(staging, f"*{PARTS_FOLDER}*/*_part*.mkv")
        if not (staging / f"{_PART_NAME_RE.sub('', part.name)}.mkv").exists()
    ]


def episode_chapter_groups(title, config) -> list[tuple[int, int]]:
    """First and last chapter of each episode in a joined title, or ``[]``.

    Reads a scanned title (``segment_map``, ``chapter_count``,
    ``source_filename``, ``duration_seconds``). Only a map whose groups cover every chapter once, in
    order, qualifies. A Blu-ray's map lists clips, not chapters.
    """
    if not config.split_joined_episodes or is_episode_part(title):
        return []
    if (title.source_filename or "").lower().endswith((".mpls", ".m2ts")):
        return []
    groups: list[tuple[int, int]] = []
    for part in (title.segment_map or "").split(","):
        match = re.fullmatch(r"\s*(\d+)(?:-(\d+))?\s*", part)
        if not match:
            return []
        first, last = int(match[1]), int(match[2] or match[1])
        if first != (groups[-1][1] + 1 if groups else 1) or last < first:
            return []
        groups.append((first, last))
    # The map can list a last moment that MakeMKV leaves out of the chapters.
    while groups and groups[-1][0] > (title.chapter_count or 0):
        groups.pop()
    if len(groups) < config.split_min_episodes or groups[-1][1] != title.chapter_count:
        return []
    # An ordinary episode can have chapter groups too, for its acts.
    shortest = max(config.split_min_title_duration, len(groups) * config.analyst_tv_min_duration)
    if title.duration_seconds < shortest:
        return []
    return groups


def may_hold_episodes(title, config) -> bool:
    """Whether a title is worth checking for joined episodes once it is ripped.

    Wider than :func:`episode_chapter_groups`: without a usable map, only the
    chapter times in the file can tell.
    """
    if episode_chapter_groups(title, config):
        return True
    if not config.split_joined_episodes or is_episode_part(title):
        return False
    if (title.source_filename or "").lower().endswith((".mpls", ".m2ts")):
        return False
    episodes = config.split_min_episodes
    shortest = max(config.split_min_title_duration, episodes * config.analyst_tv_min_duration)
    return title.duration_seconds >= shortest and (title.chapter_count or 0) >= 3 * episodes


def _lengths(groups, chapters) -> list[float]:
    starts = [chapters[first - 1][0] for first, _ in groups]
    ends = [*starts[1:], chapters[-1][1]]
    return [end - start for start, end in zip(starts, ends, strict=True)]


def _marks(groups, chapters) -> set[int]:
    """The places in a group whose chapter has one length in every group."""
    sizes = {last - first + 1 for first, last in groups}
    if len(sizes) != 1:
        return set()
    rows = [[end - start for start, end in chapters[first - 1 : last]] for first, last in groups]
    if any(max(row) - min(row) < _MARK_MIN_VARIETY for row in rows):
        return set()
    return {
        place
        for place, column in enumerate(zip(*rows, strict=True))
        if min(column) >= _MARK_MIN_SECONDS and max(column) - min(column) <= _MARK_TOLERANCE
    }


def _find_episodes(chapters, groups, mapped_exactly, min_episodes, alike):
    """The episodes' chapter groups: the map's, or repeating ones without a map, or ``[]``."""
    count = len(chapters)
    if mapped_exactly:
        fitted = [(first, min(last, count)) for first, last in groups if first <= count]
        return fitted if len(fitted) >= min_episodes and alike(fitted) else []
    if groups:
        fitted = [(first, last) for first, last in groups if first <= count]
        # A chapter missing from the middle would shift every later cut; episodes
        # that all start with the same opening rule that out.
        fits = (
            len(fitted) >= min_episodes
            and fitted[-1][1] == count
            and alike(fitted)
            and 0 in _marks(fitted, chapters)
        )
        return fitted if fits else []
    for size in range(2, count // min_episodes + 1):
        if count % size:
            continue
        repeating = [(n + 1, n + size) for n in range(0, count, size)]
        marks = _marks(repeating, chapters)
        if marks:
            # The smallest repeat is the episode: a larger one is several. Marks
            # at both ends show that the groups start where the episodes do.
            return repeating if {0, size - 1} <= marks and alike(repeating) else []
    return []


def _run(cmd: list[str], timeout: int, cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout, cwd=cwd
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise SplitError(f"{cmd[0]} could not run: {e}") from e
    if result.returncode != 0:
        lines = (result.stderr or "").strip().splitlines()
        raise SplitError(f"{cmd[0]} failed: {lines[-1] if lines else result.returncode}")
    return result.stdout


def _probe(path: Path, *entries: str) -> dict:
    out = _run(["ffprobe", "-v", "error", *entries, "-of", "json", str(path)], _PROBE_TIMEOUT)
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise SplitError(f"ffprobe gave no usable answer for {path.name}") from e


def count_chapters(path: Path) -> int:
    """How many chapters a file has. Raises :class:`SplitError` if it can't be read."""
    return len(_probe(path, "-show_chapters").get("chapters", []))


def _video_seconds(path: Path) -> float:
    """How long the video runs; a file's own length counts a last subtitle's display time."""
    info = _probe(path, "-select_streams", "v:0", "-show_entries", "stream_tags=DURATION")
    tags = (info.get("streams") or [{}])[0].get("tags", {})
    try:
        hours, minutes, seconds = tags["DURATION"].split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (KeyError, ValueError) as e:
        raise SplitError(f"could not tell how long {path.name} is") from e


def split_episodes(
    source: Path,
    groups: list[tuple[int, int]],
    *,
    min_seconds: float,
    max_seconds: float,
    max_spread: float,
    min_episodes: int = 3,
    starts_at: list[int] | None = None,
    stop: threading.Event | None = None,
) -> list[EpisodePart]:
    """Cut ``source`` at its episode groups, leaving ``source`` in place.

    ``groups`` are the disc's map, or ``[]`` without a usable one: chapters that
    repeat from episode to episode are looked for then. ``starts_at`` are the
    chapters a person chose for the second episode on to start at: those are
    the cuts, whatever the lengths.

    The episodes go to a folder of their own beside ``source``: the disc may
    still be ripping, and a new file next to it would pass for a ripped title.

    Returns ``[]``, having written nothing, when no groups are alike and
    episode-length. Raises :class:`SplitError` when a split fails, or ``stop``
    was set meanwhile; no part is left behind then.
    """
    try:
        probed = _probe(source, "-show_chapters").get("chapters", [])
    except SplitError as e:
        if groups or starts_at:
            raise
        # Nothing says the title holds episodes, so it is matched as usual.
        logger.warning(f"{sanitize_log_value(source.name)}: chapters not read: {e}")
        return []
    chapters = [(float(c["start_time"]), float(c["end_time"])) for c in probed]
    mapped_exactly = bool(groups) and len(chapters) == groups[-1][1]
    if starts_at and starts_at[-1] > len(chapters):
        raise SplitError(f"there is no chapter {starts_at[-1]}: the file has {len(chapters)}")
    leftover = min(_LEFTOVER_SECONDS, min_seconds / 20)
    title_end = chapters[-1][1] if chapters else 0.0
    # A chapter a person chose is never a leftover.
    fewest = max(starts_at or [1])
    while len(chapters) > fewest and chapters[-1][1] - chapters[-1][0] < leftover:
        chapters.pop()

    def alike(found) -> bool:
        lengths = _lengths(found, chapters)
        return (
            min(lengths) >= min_seconds
            and max(lengths) <= max_seconds
            and max(lengths) - min(lengths) <= max_spread
        )

    if starts_at:
        firsts = [1, *starts_at]
        lasts = [n - 1 for n in starts_at] + [len(chapters)]
        groups = list(zip(firsts, lasts, strict=True))
    else:
        groups = _find_episodes(chapters, groups, mapped_exactly, min_episodes, alike)
    if not groups:
        logger.info(
            f"{sanitize_log_value(source.name)}: no chapter groups alike and episode-length; "
            "not splitting"
        )
        return []
    chapters[-1] = (chapters[-1][0], title_end)
    starts = [chapters[first - 1][0] for first, _ in groups]
    lengths = _lengths(groups, chapters)

    names = [f"{source.stem}_part{n:02d}.mkv" for n in range(1, len(groups) + 1)]
    try:
        work = Path(tempfile.mkdtemp(prefix=f"{source.stem}{PARTS_FOLDER}", dir=source.parent))
    except OSError as e:
        raise SplitError(str(e)) from e
    kept = False
    try:
        cuts = ",".join(f"{start - _CUT_LEAD_SECONDS:.3f}" for start in starts[1:])
        _run(
            ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source.absolute())]
            + ["-map", "0", "-c", "copy", "-f", "segment", "-segment_format", "matroska"]
            + ["-segment_times", cuts, "-reset_timestamps", "1", "cut%02d.mkv"],
            _COPY_TIMEOUT,
            cwd=work,  # a "%" in the folder's own name would be read as a pattern
        )
        cut = sorted(glob_media(work, "cut*.mkv"))
        if len(cut) != len(groups):
            raise SplitError(f"expected {len(groups)} episodes, ffmpeg cut {len(cut)}")
        for i, (piece, (first, last)) in enumerate(zip(cut, groups, strict=True)):
            part = work / names[i]
            _write_with_chapters(piece, part, chapters[first - 1 : last])
            piece.unlink()
            length = _video_seconds(part)
            if abs(length - lengths[i]) > 2:
                raise SplitError(
                    f"episode {i + 1} came out {length:.0f} s long, expected {lengths[i]:.0f} s"
                )
        for leftover in work.glob("*.chapters"):
            leftover.unlink()
        if stop is not None and stop.is_set():
            raise SplitError("cancelled")
        kept = True
    except OSError as e:
        raise SplitError(str(e)) from e
    finally:
        if not kept:
            shutil.rmtree(work, ignore_errors=True)
    return [
        EpisodePart(work / name, round(length), last - first + 1)
        for name, length, (first, last) in zip(names, lengths, groups, strict=True)
    ]


def _write_with_chapters(piece: Path, target: Path, chapters: list[tuple[float, float]]) -> None:
    """Copy ``piece`` with its own chapters; ffmpeg's segments carry none."""
    offset = chapters[0][0]
    lines = [";FFMETADATA1"]
    for n, (start, end) in enumerate(chapters, 1):
        lines += ["[CHAPTER]", "TIMEBASE=1/1000"]
        lines += [f"START={round((start - offset) * 1000)}", f"END={round((end - offset) * 1000)}"]
        lines += [f"title=Chapter {n:02d}"]
    meta = piece.with_suffix(".chapters")
    meta.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(piece)]
        + ["-f", "ffmetadata", "-i", str(meta), "-map", "0", "-map_metadata", "0"]
        + ["-map_chapters", "1", "-c", "copy", str(target)],
        _COPY_TIMEOUT,
    )
