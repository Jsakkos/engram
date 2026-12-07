"""Shared helpers for ripping coordination.

Extracted from job_manager.py to eliminate duplicate implementations of
SpeedCalculator, title resolution, and title list building.
"""

import logging
import time
from collections import deque
from pathlib import Path

from sqlmodel import select

from app.core.extractor import title_index_from_filename
from app.core.media_formats import glob_media
from app.core.security import sanitize_log_value
from app.models.disc_job import DiscJob, DiscTitle

logger = logging.getLogger(__name__)


class SpeedCalculator:
    """Calculates transfer speed and ETA using windowed averaging."""

    def __init__(self, total_bytes: int) -> None:
        self._total_bytes = total_bytes
        self._start_time = time.time()
        self._last_update = self._start_time
        self._bytes_history: deque[int] = deque(maxlen=10)
        self._time_history: deque[float] = deque(maxlen=10)
        self._current_speed: float = 0.0

    def update(self, current_bytes: int) -> None:
        now = time.time()
        if self._bytes_history and (now - self._last_update < 0.5):
            return

        self._bytes_history.append(current_bytes)
        self._time_history.append(now)

        if len(self._bytes_history) > 1:
            bytes_diff = self._bytes_history[-1] - self._bytes_history[0]
            time_diff = self._time_history[-1] - self._time_history[0]
            if time_diff > 0:
                self._current_speed = bytes_diff / time_diff

        self._last_update = now

    @property
    def speed_str(self) -> str:
        if self._current_speed == 0:
            return "0.0x (0.0 M/s)"
        mb_s = self._current_speed / (1024 * 1024)
        x_speed = mb_s / 4.5
        return f"{x_speed:.1f}x ({mb_s:.1f} M/s)"

    @property
    def eta_seconds(self) -> int:
        if self._current_speed == 0:
            return 0
        if self._bytes_history:
            current = self._bytes_history[-1]
            remaining = max(0, self._total_bytes - current)
            return int(remaining / self._current_speed)
        return 0


def expected_native_index(title) -> int:
    """The disc-native "_tNN" number expected in this title's ripped filename.

    Prefers ``output_index`` (MakeMKV's actual native number, captured at scan
    time); falls back to ``title_index`` for rows/stand-ins without it. Takes
    a duck-typed object (not strictly ``DiscTitle``) via ``getattr`` so test
    doubles (``SimpleNamespace``) that don't define ``output_index`` still work.
    """
    output_index = getattr(title, "output_index", None)
    return output_index if output_index is not None else title.title_index


def title_owns_output(title, name: str) -> bool:
    """Whether a ripped file called *name* is this title's output.

    The one recogniser every site that maps a MakeMKV output file onto a title
    goes through. MakeMKV names files from a user-editable template whose
    ``_tNN`` part is optional, so a title may be written as ``Show_t03.mkv``,
    a bare ``t03.mkv``, or with no number at all (``B1.mkv``, #958):

    1. The scan-time suggested filename (TINFO attr 27,
       ``DiscTitle.suggested_filename``) names the file exactly. Compared
       case-insensitively, since Windows and macOS filesystems are.
    2. When that suggestion carries no number, nothing else can identify the
       file, so the ``title_index`` fallback number is NOT tried: it would let
       an unnumbered title claim another title's ``..._t00.mkv``.
    3. Otherwise the disc-native number (``expected_native_index``) is matched,
       which also covers a label that differs between scan and rip and legacy
       rows recorded before the suggestion was stored.

    Takes a duck-typed title, like ``expected_native_index``.
    """
    suggested = getattr(title, "suggested_filename", None)
    if suggested:
        if name.casefold() == Path(suggested).name.casefold():
            return True
        if title_index_from_filename(suggested) is None:
            return False
    native = title_index_from_filename(name)
    return native is not None and native == expected_native_index(title)


def duplicate_suggested_names(names) -> set[str]:
    """Suggested filenames that more than one title shares (case-insensitive).

    MakeMKV adds ``_tNN`` itself when its template would give two titles the
    same name, so a duplicate means a configuration Engram cannot map files
    from by name: ``title_owns_output`` would say yes for every title sharing
    it. Returned so the scan can warn about it (#958 review).
    """
    seen: dict[str, str] = {}
    dupes: set[str] = set()
    for name in names:
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            dupes.add(seen[key])
        else:
            seen[key] = name
    return dupes


def find_title_output(directory: Path, title) -> Path | None:
    """This title's ripped ``.mkv`` in *directory*, or None (see ``title_owns_output``)."""
    for p in sorted(glob_media(directory, "*.mkv")):
        if title_owns_output(title, p.name):
            return p
    return None


async def resolve_title_from_filename(
    path: Path,
    sorted_titles: list[DiscTitle],
    rip_index: int,
    job_id: int,
    session,
) -> DiscTitle | None:
    """Resolve a ripped .mkv file to a DiscTitle record.

    Matches using:
    1. ``title_owns_output``: the scan-time suggested filename, then the
       title number in the name (e.g. B1_t03.mkv → index 3)
    2. Fallback: sequential rip_index mapped to sorted titles, only for a name
       that is neither numbered nor any title's suggested name
    """
    title = None
    # path.name derives from the disc volume label (user-controlled), so sanitize
    # it before it reaches any log sink (py/log-injection).
    safe_name = sanitize_log_value(path.name)

    # The exact name MakeMKV announced for a title at scan time is the most
    # direct evidence, and the only one for a name without "_tNN" (#958). A
    # name that some title of the JOB suggested, but none of this rip's subset,
    # is another title's file: foreign, never positionally mapped.
    for st in sorted_titles:
        if title_owns_output(st, path.name):
            title = await session.get(DiscTitle, st.id)
            logger.debug(
                f"Mapped {safe_name} to title_index="
                f"{sanitize_log_value(title.title_index if title else '?')} "
                f"(Title DB id={sanitize_log_value(st.id)}, Job {sanitize_log_value(job_id)})"
            )
            return title

    # Try to extract the MakeMKV title index from the filename (e.g.
    # B1_t00.mkv -> 0). MakeMKV's _tNN suffix is its own disc-native title
    # number, which is NOT guaranteed to equal DiscTitle.title_index (the
    # 0-based scan-order position) — some discs number titles starting at 1
    # or with gaps (issue #517). Prefer the native number recorded at scan
    # time (DiscTitle.output_index); fall back to title_index for rows that
    # predate that field (output_index is None) so legacy behavior is unchanged.
    title_index = title_index_from_filename(path.name)

    if title_index is not None:
        # The filename names a real title number that isn't among the titles
        # this rip produced: it's a foreign file (e.g. another title's
        # already-finished output sitting in the staging dir during a
        # single-title re-rip). Do NOT positionally fall back: that would
        # mis-attribute it onto the wrong (subset) title and stamp it with
        # the wrong filename. Treat it as unresolved.
        logger.debug(
            f"Ripped file {safe_name} has native title number "
            f"{sanitize_log_value(title_index)} not in this rip's title set; "
            f"ignoring as foreign (Job {sanitize_log_value(job_id)})"
        )
        return None

    # A subset rip only knows its own titles' suggested names, so an unnumbered
    # file another title of the job owns is caught here rather than mapped by
    # position onto the subset.
    if any(getattr(st, "suggested_filename", None) for st in sorted_titles):
        rows = await session.execute(
            select(DiscTitle.suggested_filename).where(DiscTitle.job_id == job_id)
        )
        known = {n.casefold() for n in rows.scalars().all() if n}
        if path.name.casefold() in known:
            logger.debug(
                f"Ripped file {safe_name} is another title's suggested output; "
                f"ignoring as foreign (Job {sanitize_log_value(job_id)})"
            )
            return None

    # Fallback: map by sequential rip order — only when the filename carried no
    # parseable title index and matched no suggested name (an odd disc naming
    # scheme, or rows scanned before suggested names were stored).
    if 0 <= (rip_index - 1) < len(sorted_titles):
        st = sorted_titles[rip_index - 1]
        title = await session.get(DiscTitle, st.id)
        logger.debug(
            f"Fallback mapping: rip_index={rip_index} → "
            f"title_index={st.title_index} (Title DB id={st.id}, Job {job_id})"
        )

    if not title:
        logger.warning(f"Could not map ripped file {safe_name} to any title (Job {job_id})")

    return title


def find_staging_file(job: DiscJob, title: DiscTitle) -> Path | None:
    """Locate the staging .mkv file for a title.

    Tries, in order:
    1. The recorded ``output_filename`` path directly.
    2. ``staging_path / output_filename.name`` (file moved/renamed staging dir).
    3. The title's own output within ``staging_path`` (``find_title_output``:
       its suggested filename, or its ``_tNN`` number).
    4. ``organized_to`` — the library path, for re-matching an already-organized
       title (e.g. from a completed job).
    """
    if title.output_filename:
        p = Path(title.output_filename)
        if p.exists():
            return p
        if job.staging_path:
            p2 = Path(job.staging_path) / p.name
            if p2.exists():
                return p2

    if job.staging_path:
        found = find_title_output(Path(job.staging_path), title)
        if found is not None:
            return found

    organized_to = getattr(title, "organized_to", None)
    if organized_to:
        p = Path(organized_to)
        if p.exists():
            return p

    return None


def build_title_list(titles, *, include_video_resolution: bool = False) -> list[dict]:
    """Build a title list dict for WebSocket broadcast.

    Used by titles_discovered broadcasts to send title metadata to the frontend.
    The dashboard replaces its title rows with this list, so each row carries
    its real state and the fields that explain it. Identification can already
    have decided a row before the rip (a Play All row is COMPLETED + extra, a
    short track auto-SKIPPED); reporting those as "pending" put a SKIP button
    on a track the server had no rip left to skip, and skip-rip answered 400
    (issue #754).
    """
    result = []
    for t in titles:
        entry = {
            "id": t.id,
            "title_index": t.title_index,
            "duration_seconds": t.duration_seconds,
            "file_size_bytes": t.file_size_bytes,
            "chapter_count": t.chapter_count,
            "state": t.state.value if t.state else "pending",
            "is_selected": t.is_selected,
            "is_extra": t.is_extra,
            "match_details": t.match_details,
        }
        if include_video_resolution and hasattr(t, "video_resolution") and t.video_resolution:
            entry["video_resolution"] = t.video_resolution
        # The playlist or clip the title comes from (e.g. "00802.mpls"): what a
        # "Same video as title N" skip reason refers to.
        if getattr(t, "source_filename", None):
            entry["source_filename"] = t.source_filename
        result.append(entry)
    return result
