"""Split a DVD title that holds several episodes end to end into its episodes.

Some TV DVDs, older anime above all, have no title per episode: one title of
hours plays them all, with chapters at the opening, the episode and the ending
of each. MakeMKV's segment map groups those chapters by episode ("1-3,4-6,7-9"),
so the cuts need no guessing. The split copies the streams, never re-encodes.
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

_PROBE_TIMEOUT = 60
_COPY_TIMEOUT = 1800

# Between the title's name and a random ending, so two runs never share one.
PARTS_FOLDER = "_episodes-"

_PART_NAME_RE = re.compile(r"_part\d{2}\.mkv$", re.IGNORECASE)


# What a person can do about a long title that stays whole, by the buttons' names.
WHOLE_TITLE_HELP = (
    'If it is a film, press "Wrong title?" (or "Edit ID") on the dashboard and make it a movie. '
    "If it is episodes, Engram cannot tell where each starts: split the file by hand, import "
    "the parts from a folder of their own, then cancel this disc."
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
    if len(groups) < config.split_min_episodes or groups[-1][1] != title.chapter_count:
        return []
    # An ordinary episode can have chapter groups too, for its acts.
    shortest = max(config.split_min_title_duration, len(groups) * config.analyst_tv_min_duration)
    if title.duration_seconds < shortest:
        return []
    return groups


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


def split_episodes(
    source: Path,
    groups: list[tuple[int, int]],
    *,
    min_seconds: float,
    max_seconds: float,
    max_spread: float,
    stop: threading.Event | None = None,
) -> list[EpisodePart]:
    """Cut ``source`` at its episode groups, leaving ``source`` in place.

    The episodes go to a folder of their own beside ``source``: the disc may
    still be ripping, and a new file next to it would pass for a ripped title.

    Returns ``[]``, having written nothing, when the groups are not alike and
    episode-length. Raises :class:`SplitError` when a split fails, or ``stop``
    was set meanwhile; no part is left behind then.
    """
    chapters = [
        (float(c["start_time"]), float(c["end_time"]))
        for c in _probe(source, "-show_chapters").get("chapters", [])
    ]
    if len(chapters) != groups[-1][1]:
        logger.info(
            f"{sanitize_log_value(source.name)}: chapters do not fit the disc's segment map; not splitting"
        )
        return []
    starts = [chapters[first - 1][0] for first, _ in groups]
    ends = [*starts[1:], chapters[-1][1]]
    lengths = [end - start for start, end in zip(starts, ends, strict=True)]
    if (
        min(lengths) < min_seconds
        or max(lengths) > max_seconds
        or max(lengths) - min(lengths) > max_spread
    ):
        logger.info(
            f"{sanitize_log_value(source.name)}: chapter groups are not alike and episode-length; not splitting"
        )
        return []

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
            info = _probe(part, "-show_entries", "format=duration").get("format", {})
            length = float(info.get("duration", 0))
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
