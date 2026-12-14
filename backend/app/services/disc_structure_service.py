"""Persist a disc's own playlist structure per job (SPEC-058, stage 2).

``app.core.disc_structure`` reads ``BDMV/PLAYLIST/*.mpls``; this module turns
what it read into ``DiscPlaylist`` rows tied to the job's scanned titles. The
rows are evidence: nothing reads them to select, discard or file a title, and
a disc whose structure cannot be read simply has no rows.

**Title to playlist.** MakeMKV's source file for a Blu-ray title (TINFO 16)
names either the playlist the title was ripped from (``00002.mpls``) or a bare
clip (``00002.m2ts``), and clip and playlist ids share one number space without
naming the same thing: playlist ``00002`` may play clips 33 and 10 while clip
``00002`` is another title altogether. So a title maps to a playlist by its own
playlist id first. Only a title without one (a bare clip, or a playlist that
did not parse) falls back to its clips, the bare clip plus the Blu-ray segment
map, and then only onto a playlist that plays exactly that clip set: a single
clip also lives inside every play-all that strings it together, and naming the
play-all as "this title" would be wrong evidence. These are the same title
sources ``disc_structure.coverage_gaps`` counts as covering a playlist.

Each playlist names at most one title and each title at most one playlist;
playlist-id joins are made before clip joins, lower title indices first.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.analyst import TitleInfo
from app.core.disc_source import DiscSource
from app.core.disc_structure import (
    _CLIP_SUFFIX,
    _PLAYLIST_SUFFIX,
    DiscStructure,
    PlaylistInfo,
    _segment_clips,
    mount_disc_readonly,
    read_bdmv,
    unmount_disc,
)
from app.models.disc_job import DiscPlaylist

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlmodel import Session

    from app.models.disc_job import DiscJob, DiscTitle


@dataclass(frozen=True)
class _TitleRef:
    """The fields of a scanned title the mapping reads.

    Accepts both shapes a caller may hold: an analyst ``TitleInfo`` (``index``,
    string fields) or a persisted ``DiscTitle`` (``title_index``, nullable
    string fields), so the hook can run before or after titles are stored.
    """

    index: int
    source_filename: str
    segment_map: str

    @classmethod
    def of(cls, title: Any) -> _TitleRef | None:
        index = getattr(title, "title_index", None)
        if index is None:
            index = getattr(title, "index", None)
        if not isinstance(index, int):
            return None
        return cls(
            index=index,
            source_filename=(getattr(title, "source_filename", None) or "").strip(),
            segment_map=(getattr(title, "segment_map", None) or "").strip(),
        )

    @property
    def playlist_id(self) -> str | None:
        source = Path(self.source_filename)
        return source.stem if source.suffix.lower() == _PLAYLIST_SUFFIX else None

    @property
    def clips(self) -> frozenset[str]:
        """Every clip this title is known to play: its bare clip and segment map."""
        clips = set(_segment_clips(self))  # Blu-ray titles only; DVD cells are local
        source = Path(self.source_filename)
        if source.suffix.lower() == _CLIP_SUFFIX:
            clips.add(source.stem)
        return frozenset(clips)


def _map_titles(structure: DiscStructure, titles: Iterable[Any]) -> dict[str, int]:
    """``{playlist_id: title_index}`` for every playlist a title can be pinned to."""
    refs = sorted(
        (ref for ref in map(_TitleRef.of, titles) if ref is not None), key=lambda r: r.index
    )
    known = {p.playlist_id for p in structure.playlists}
    mapped: dict[str, int] = {}
    joined: set[int] = set()

    # 1. The title's own playlist id: the join key whenever MakeMKV gives one.
    for ref in refs:
        playlist_id = ref.playlist_id
        if playlist_id in known and playlist_id not in mapped:
            mapped[playlist_id] = ref.index
            joined.add(ref.index)

    # 2. Otherwise its clips, onto the first playlist playing exactly those clips.
    for ref in refs:
        if ref.index in joined or not ref.clips:
            continue
        for playlist in structure.playlists:
            if playlist.playlist_id not in mapped and frozenset(playlist.clip_ids) == ref.clips:
                mapped[playlist.playlist_id] = ref.index
                joined.add(ref.index)
                break

    return mapped


def structure_to_rows(
    job_id: int, structure: DiscStructure, titles: Iterable[Any]
) -> list[DiscPlaylist]:
    """One unsaved ``DiscPlaylist`` per playlist, in structure order.

    ``titles`` are the job's scanned titles (``TitleInfo`` or ``DiscTitle``);
    a playlist no title can be pinned to gets ``mapped_title_index=None``.
    """
    mapped = _map_titles(structure, titles)
    return [
        DiscPlaylist(
            job_id=job_id,
            playlist_id=playlist.playlist_id,
            source=structure.source,
            duration_seconds=playlist.duration_seconds,
            clip_ids=json.dumps(list(playlist.clip_ids)),
            redundant_of=playlist.redundant_of,
            mapped_title_index=mapped.get(playlist.playlist_id),
        )
        for playlist in structure.playlists
    ]


def _structure_roots(job: DiscJob, mount_root: Path | None) -> list[tuple[str, Path]]:
    """Where this job's disc tree can be read, most trustworthy first (SPEC-058 C4).

    A completed backup is a byte copy that outlives the drive; the mounted disc
    is the caller's to provide (stage 3) and to unmount. ``DiscSource`` has no
    mount root of its own, so nothing is derived from it.
    """
    roots: list[tuple[str, Path]] = []
    if getattr(job, "backup_status", None) == "completed" and getattr(job, "backup_path", None):
        roots.append(("backup", Path(job.backup_path)))
    if mount_root is not None:
        roots.append(("mounted disc", Path(mount_root)))
    return roots


def _rollback_quietly(session: Session) -> None:
    try:
        session.rollback()
    except SQLAlchemyError:
        logger.opt(exception=True).debug("Rollback after a failed structure capture failed too")


def capture(
    session: Session, job: DiscJob, titles: Iterable[Any], mount_root: Path | None = None
) -> int:
    """Read the job's disc structure and store it; returns the rows written.

    Synchronous by design (the stage-3 hook runs it in ``asyncio.to_thread``),
    so ``session`` is a synchronous ``sqlmodel.Session``, not the request's
    ``AsyncSession``. The job's earlier rows are replaced, so a re-scan does
    not stack a second copy. Returns 0, having logged why, when the job has no
    id, no tree can be read, or anything at all goes wrong: the structure is
    evidence and is never worth failing a scan, so this never raises.
    """
    job_id = getattr(job, "id", None)
    try:
        return _capture(session, job, job_id, titles, mount_root)
    except Exception:  # evidence capture must never fail the scan that called it
        logger.opt(exception=True).warning(
            f"Disc structure capture failed for job {job_id}; nothing was recorded"
        )
        _rollback_quietly(session)
        return 0


def _capture(
    session: Session,
    job: DiscJob,
    job_id: int | None,
    titles: Iterable[Any],
    mount_root: Path | None,
) -> int:
    if job_id is None:
        logger.info("Disc structure not captured: the job has no id yet")
        return 0

    roots = _structure_roots(job, mount_root)
    for kind, root in roots:
        structure = read_bdmv(root)
        if structure is None:
            continue
        rows = structure_to_rows(job_id, structure, titles)
        if not rows:
            continue
        session.exec(delete(DiscPlaylist).where(DiscPlaylist.job_id == job_id))
        session.add_all(rows)
        session.commit()
        pinned = sum(row.mapped_title_index is not None for row in rows)
        fragments = sum(row.redundant_of is not None for row in rows)
        logger.info(
            f"Disc structure for job {job_id}: {len(rows)} playlist(s) from the {kind} "
            f"at {root}, {pinned} tied to a title, {fragments} fragment(s)"
        )
        return len(rows)

    tried = ", ".join(f"{kind} at {root}" for kind, root in roots) or "no backup or mounted disc"
    logger.info(f"Disc structure unavailable for job {job_id} (tried: {tried})")
    return 0


def capture_for_job(job_id: int, titles: Iterable[Any]) -> int:
    """The scan-time hook's thread body (SPEC-058 T7): capture with a session of its own.

    Runs inside ``asyncio.to_thread``, so everything here is synchronous: the
    ``structure_capture_enabled`` gate is read with ``get_config_sync`` (how
    worker-thread code reads config), and a ``Session`` is opened on the shared
    sync engine rather than borrowing the caller's ``AsyncSession`` (C12); the
    job is re-read there. ``titles`` are the scan's ``TitleInfo`` objects.
    Never raises; returns the rows written, 0 when nothing was.
    """
    try:
        from sqlmodel import Session

        from app.models.disc_job import DiscJob
        from app.services.config_service import _get_sync_engine, get_config_sync

        if getattr(get_config_sync(), "structure_capture_enabled", False) is not True:
            logger.debug(f"Disc structure capture is disabled; skipped for job {job_id}")
            return 0

        with Session(_get_sync_engine()) as session:
            job = session.get(DiscJob, job_id)
            if job is None:
                logger.info(f"Disc structure not captured: job {job_id} is not in the database")
                return 0
            device = None if _has_usable_backup(job) else _mountable_device(job)
            if device is None:
                return capture(session, job, titles)
            mount_root = None
            try:
                mount_root = mount_disc_readonly(device)
                return capture(session, job, titles, mount_root)
            finally:
                if mount_root is not None:
                    unmount_disc()
    except Exception:  # evidence capture must never fail the scan that called it
        logger.opt(exception=True).warning(
            f"Disc structure capture failed for job {job_id}; nothing was recorded"
        )
        return 0


def _has_usable_backup(job: DiscJob) -> bool:
    """A completed backup whose playlist folder is there to read (C4's first root)."""
    if getattr(job, "backup_status", None) != "completed" or not getattr(job, "backup_path", None):
        return False
    return (Path(job.backup_path) / "BDMV" / "PLAYLIST").is_dir()


def _mountable_device(job: DiscJob) -> str | None:
    """The job's optical device path, when it reads from one (``/dev/srN``).

    A backup folder, an ISO, a manual import or a Windows drive letter has
    nothing to mount here, so the capture just finds no tree.
    """
    try:
        source = DiscSource.from_job(job)
    except ValueError:
        return None
    if source.is_physical and source.value.startswith("/dev/"):
        return source.value
    return None


# --- reading the stored map back (SPEC-058 stage 4) -------------------------


async def load_playlist_rows(session: AsyncSession, job_id: int) -> list[DiscPlaylist]:
    """The job's stored playlist rows in playlist-id order; ``[]`` when it has none."""
    result = await session.execute(
        select(DiscPlaylist)
        .where(DiscPlaylist.job_id == job_id)
        .order_by(DiscPlaylist.playlist_id, DiscPlaylist.id)
    )
    return list(result.scalars().all())


def row_clip_ids(row: DiscPlaylist) -> list[str]:
    """A row's ``clip_ids`` JSON as a list of clip stems; ``[]`` when unreadable."""
    try:
        clips = json.loads(row.clip_ids) if row.clip_ids else []
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(clips, list):
        return []
    return [str(clip) for clip in clips]


def rows_to_structure(rows: Iterable[DiscPlaylist]) -> DiscStructure | None:
    """Rebuild the ``DiscStructure`` the rows were written from; ``None`` for no rows.

    ``redundant_of`` comes back as stored, not recomputed.
    """
    rows = list(rows)
    playlists = [
        PlaylistInfo(
            playlist_id=row.playlist_id,
            duration_seconds=row.duration_seconds or 0,
            clip_ids=tuple(row_clip_ids(row)),
            redundant_of=row.redundant_of,
        )
        for row in rows
    ]
    if not playlists:
        return None
    source = next((row.source for row in rows if row.source), "bdmv")
    return DiscStructure(source=source, playlists=playlists)


def playlist_by_title(rows: Iterable[DiscPlaylist]) -> dict[int, DiscPlaylist]:
    """``{title_index: row}`` for every row the capture pinned to a title."""
    return {row.mapped_title_index: row for row in rows if row.mapped_title_index is not None}


def title_info_of(title: DiscTitle, playlist_id: str = "") -> TitleInfo:
    """The analyst's view of a stored title, with the fields the structure reads."""
    return TitleInfo(
        index=title.title_index,
        duration_seconds=title.duration_seconds or 0,
        size_bytes=title.file_size_bytes or 0,
        chapter_count=title.chapter_count or 0,
        source_filename=title.source_filename or "",
        segment_count=title.segment_count or 0,
        segment_map=title.segment_map or "",
        audio_languages=title.audio_language_list() or [],
        playlist_id=playlist_id,
    )


def title_infos(titles: Iterable[DiscTitle], rows: Iterable[DiscPlaylist] = ()) -> list[TitleInfo]:
    """``title_info_of`` for each title, ``playlist_id`` filled from the pinned rows."""
    pinned = playlist_by_title(rows)
    return [
        title_info_of(
            t,
            pinned[t.title_index].playlist_id if t.title_index in pinned else "",
        )
        for t in titles
    ]
