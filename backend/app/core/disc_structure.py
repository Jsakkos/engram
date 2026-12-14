"""Read a Blu-ray's own playlist structure (SPEC-058, phase 1).

MakeMKV reports titles; the disc itself says which playlist (``BDMV/PLAYLIST/*.mpls``)
plays which clips (``BDMV/STREAM/*.m2ts``) in which order. This module reads that
map so later stages can tie titles to playlists. It is evidence only: nothing here
selects, discards or files anything, and every reader fails soft (``None`` / ``[]``)
so an unreadable disc behaves exactly as if the structure had never been read.

Pure stdlib. Beyond reading the playlist files, the only I/O is the optional
read-only mount of the drive (``mount_disc_readonly`` / ``unmount_disc``), used
when no disc backup exists to read the tree from.

MPLS layout (libbluray ``mpls_parse.c``):

* header, 40 bytes: ``"MPLS"``, 4-byte version, ``u32 playlist_start``,
  ``u32 mark_start``, ``u32 extension_start``, 20 reserved bytes;
* ``PlayList()`` at ``playlist_start``: ``u32 length``, 2 reserved bytes,
  ``u16 number_of_PlayItems``, ``u16 number_of_SubPaths``, then the items;
* each ``PlayItem``: ``u16 length`` then a body of that many bytes whose first
  20 are clip stem (5 ASCII digits), codec id (``M2TS``/``FMTS``), reserved (1),
  multi-angle/connection condition (1), ``ref_to_STC_id`` (1), ``IN_time`` (u32),
  ``OUT_time`` (u32), in 45 kHz ticks.
"""

from __future__ import annotations

import logging
import os
import struct
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.analyst import TitleInfo

logger = logging.getLogger(__name__)

TICKS_PER_SECOND = 45000

_MAGIC = b"MPLS"
_VERSIONS = frozenset({b"0100", b"0200", b"0300"})
_HEADER_LEN = 40
# PlayList(): u32 length + 2 reserved + u16 items + u16 subpaths
_PLAYLIST_FIXED_LEN = 10
# PlayItem body up to and including OUT_time
_PLAYITEM_MIN_BODY = 20
_CODECS = frozenset({b"M2TS", b"FMTS"})


@dataclass(frozen=True)
class PlaylistInfo:
    """One ``.mpls``: its clips in playback order and their summed runtime."""

    playlist_id: str
    duration_seconds: int
    clip_ids: tuple[str, ...]
    # Set when this playlist's clip run plays inside a longer playlist
    # (menu loop, one episode of a play-all, one segment of a feature).
    redundant_of: str | None = None

    @property
    def is_redundant(self) -> bool:
        return self.redundant_of is not None


@dataclass
class DiscStructure:
    """Every readable playlist on a disc, in playlist-id order."""

    source: str  # "bdmv" (later: "ifo")
    playlists: list[PlaylistInfo]

    def by_clip(self, clip_id: str) -> PlaylistInfo | None:
        """The first playlist (in list order) that plays ``clip_id``, if any."""
        for playlist in self.playlists:
            if clip_id in playlist.clip_ids:
                return playlist
        return None


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from(">H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def parse_mpls_bytes(data: bytes, playlist_id: str) -> PlaylistInfo | None:
    """Parse one ``.mpls`` file's bytes; ``None`` for anything malformed.

    Duration is the sum of ``OUT_time - IN_time`` over the PlayItems, floored
    to whole seconds. Sub-paths, marks and extensions are not read.
    """
    try:
        return _parse_mpls(data, playlist_id)
    except (struct.error, ValueError):
        return None


def _parse_mpls(data: bytes, playlist_id: str) -> PlaylistInfo | None:
    if len(data) < _HEADER_LEN or data[:4] != _MAGIC or data[4:8] not in _VERSIONS:
        return None

    start = _u32(data, 8)
    if start < _HEADER_LEN or start + _PLAYLIST_FIXED_LEN > len(data):
        return None
    end = start + 4 + _u32(data, start)
    if end > len(data) or end < start + _PLAYLIST_FIXED_LEN:
        return None
    item_count = _u16(data, start + 6)
    if item_count == 0:
        return None

    pos = start + _PLAYLIST_FIXED_LEN
    clips: list[str] = []
    ticks = 0
    for _ in range(item_count):
        if pos + 2 > end:
            return None
        length = _u16(data, pos)
        body_start = pos + 2
        if length < _PLAYITEM_MIN_BODY or body_start + length > end:
            return None
        body = data[body_start : body_start + length]
        clip = body[0:5]
        if not (clip.isascii() and clip.isdigit()) or body[5:9] not in _CODECS:
            return None
        in_time = _u32(body, 12)
        out_time = _u32(body, 16)
        if out_time < in_time:
            return None
        clips.append(clip.decode("ascii"))
        ticks += out_time - in_time
        pos = body_start + length

    return PlaylistInfo(
        playlist_id=playlist_id,
        duration_seconds=ticks // TICKS_PER_SECOND,
        clip_ids=tuple(clips),
    )


def _contains_run(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    n = len(needle)
    return any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


def mark_redundant(playlists: list[PlaylistInfo]) -> list[PlaylistInfo]:
    """Tag each playlist whose clip run plays contiguously inside a longer one.

    "Longer" means more clips, so two playlists playing the same run tag
    neither, and the longest playlist of a chain is never tagged. When several
    longer playlists contain the run, the one with the most clips (then the
    longest runtime, then the lowest id) is named. Returns new objects in the
    input order; any previous ``redundant_of`` is recomputed.
    """
    result: list[PlaylistInfo] = []
    for playlist in playlists:
        run = playlist.clip_ids
        containers = [
            other
            for other in playlists
            if run
            and len(other.clip_ids) > len(run)
            and run[0] in other.clip_ids
            and _contains_run(other.clip_ids, run)
        ]
        container = min(
            containers,
            key=lambda o: (-len(o.clip_ids), -o.duration_seconds, o.playlist_id),
            default=None,
        )
        redundant_of = container.playlist_id if container is not None else None
        result.append(replace(playlist, redundant_of=redundant_of))
    return result


def read_bdmv(root: Path) -> DiscStructure | None:
    """Read every playlist under ``root/BDMV/PLAYLIST``.

    ``root`` is a disc mount or a MakeMKV backup folder (the directory that
    holds ``BDMV``). Every playlist that parses is kept, ``00000`` included
    (it can be the feature itself); only files that cannot be read or parsed
    are skipped, and ``None`` comes back when no playlist survives. Deciding
    whether a short logo/warning playlist counts as content is the consumer's
    job (``coverage_gaps``' ``min_seconds``). Playlists come back in id order
    with ``redundant_of`` already tagged.
    """
    playlist_dir = Path(root) / "BDMV" / "PLAYLIST"
    try:
        entries = sorted(playlist_dir.iterdir()) if playlist_dir.is_dir() else []
    except OSError:
        return None

    playlists: list[PlaylistInfo] = []
    for path in entries:
        if path.suffix.lower() != ".mpls":
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        info = parse_mpls_bytes(data, path.stem)
        if info is not None:
            playlists.append(info)

    if not playlists:
        return None
    return DiscStructure(source="bdmv", playlists=mark_redundant(playlists))


# --- reading the disc in the drive ------------------------------------------

_MOUNT_POINT = Path("/mnt/engram-disc")
# A UDF mount of a spinning disc takes seconds; anything far beyond that is a
# drive in trouble, and the structure is not worth waiting on.
_MOUNT_TIMEOUT_SECONDS = 30
# One mount point serves the whole process, so a second drive's capture must
# not mount over (or unmount) the first one's.
_mount_lock = threading.Lock()
_mounted_by_us = False


def _run(argv: list[str]) -> None:
    subprocess.run(argv, check=True, capture_output=True, timeout=_MOUNT_TIMEOUT_SECONDS)


def _why(exc: BaseException) -> str:
    stderr = getattr(exc, "stderr", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    return (stderr or str(exc)).strip()


def mount_disc_readonly(device: str = "/dev/sr0") -> Path | None:
    """Mount ``device`` read-only at ``_MOUNT_POINT`` and return the mount root.

    ``None``, having logged why, whenever it cannot: not a device path, no
    medium, a disc the kernel cannot mount, no permission to mount, or the
    mount point already in use (by another capture, or by a mount this process
    did not make, which is left alone). Never raises. Pair every non-``None``
    return with ``unmount_disc()``.
    """
    global _mounted_by_us
    if not device.startswith("/dev/"):
        logger.info(f"Disc structure: {device!r} is not a device path; not mounting it")
        return None
    with _mount_lock:
        if _mounted_by_us:
            logger.info(f"Disc structure: {_MOUNT_POINT} is held by another capture")
            return None
        try:
            _MOUNT_POINT.mkdir(parents=True, exist_ok=True)
            if os.path.ismount(_MOUNT_POINT):
                logger.info(f"Disc structure: {_MOUNT_POINT} is already mounted; not touching it")
                return None
            _run(["mount", "-o", "ro", device, str(_MOUNT_POINT)])
        except (OSError, subprocess.SubprocessError) as exc:
            logger.info(f"Disc structure: could not mount {device} read-only: {_why(exc)}")
            return None
        _mounted_by_us = True
        return _MOUNT_POINT


def unmount_disc() -> None:
    """Unmount what ``mount_disc_readonly`` mounted; a no-op otherwise. Never raises.

    Falls back to a lazy unmount so a busy mount still lets go of the drive.
    When even that fails the mount is remembered, so the next call retries it.
    """
    global _mounted_by_us
    with _mount_lock:
        if not _mounted_by_us:
            return
        for argv in (["umount", str(_MOUNT_POINT)], ["umount", "-l", str(_MOUNT_POINT)]):
            try:
                _run(argv)
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning(f"Disc structure: {' '.join(argv)} failed: {_why(exc)}")
                continue
            _mounted_by_us = False
            return


# --- titles against the structure -------------------------------------------

# MakeMKV's source file (TINFO 16) for a Blu-ray title: the playlist it was
# ripped from, or a bare clip.
_PLAYLIST_SUFFIX = ".mpls"
_CLIP_SUFFIX = ".m2ts"


@dataclass(frozen=True)
class LanguageVariant:
    """Titles carrying the same content with different audio languages.

    Members are in title-index order; ``languages[i]`` is the audio stream
    languages of ``title_indices[i]`` as the scan reported them.
    """

    title_indices: tuple[int, ...]
    languages: tuple[tuple[str | None, ...], ...]


def _is_blu_ray_title(t: TitleInfo) -> bool:
    return t.source_filename.lower().endswith((_PLAYLIST_SUFFIX, _CLIP_SUFFIX))


def _segment_clips(t: TitleInfo) -> frozenset[str]:
    """A Blu-ray title's clip ids from its segment map ("1,2" or "1-3,7").

    Only Blu-ray segment maps name disc-global clips; a DVD's lists cells local
    to its own program chain (#634), so DVD titles get an empty set. Malformed
    maps also give an empty set.
    """
    if not _is_blu_ray_title(t):
        return frozenset()
    clips: set[str] = set()
    for part in t.segment_map.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                lo, hi = part.split("-", 1)
                numbers = range(int(lo), int(hi) + 1)
            else:
                numbers = range(int(part), int(part) + 1)
        except ValueError:
            return frozenset()
        clips.update(f"{n:05d}" for n in numbers)
    return frozenset(clips)


def _variant_key(t: TitleInfo) -> tuple:
    clips = _segment_clips(t)
    if clips:
        return ("clips", clips)
    return ("runtime", round(t.duration_seconds / 2))


def _language_set(t: TitleInfo) -> frozenset[str]:
    return frozenset(lang for lang in t.audio_languages if lang)


def find_language_variants(titles: Sequence[TitleInfo]) -> list[LanguageVariant]:
    """Group titles that are one content in several audio languages.

    Content is the Blu-ray clip set when the segment map names one, else the
    runtime to within about two seconds. A group is a variant only when its
    members carry at least two different non-empty audio-language sets, so
    duplicates in the same language (or untagged audio) are left alone.
    """
    groups: dict[tuple, list[TitleInfo]] = {}
    for t in titles:
        groups.setdefault(_variant_key(t), []).append(t)

    variants: list[LanguageVariant] = []
    for members in groups.values():
        distinct = {_language_set(t) for t in members} - {frozenset()}
        if len(distinct) < 2:
            continue
        ordered = sorted(members, key=lambda t: t.index)
        variants.append(
            LanguageVariant(
                title_indices=tuple(t.index for t in ordered),
                languages=tuple(tuple(t.audio_languages) for t in ordered),
            )
        )
    return sorted(variants, key=lambda v: v.title_indices)


def coverage_gaps(
    structure: DiscStructure, titles: Sequence[TitleInfo], min_seconds: int = 300
) -> list[PlaylistInfo]:
    """Playlists with real content that no scanned title accounts for.

    A playlist is covered when a title was ripped from it (source ``NNNNN.mpls``)
    or when any of its clips is a title's bare clip (``NNNNN.m2ts``), lies in a
    Blu-ray title's segment map, or is played by a playlist a title was ripped
    from. Fragments (``redundant_of``) and playlists shorter than
    ``min_seconds`` are never gaps. Returned in structure order.
    """
    by_id = {p.playlist_id: p for p in structure.playlists}
    covered_playlists: set[str] = set()
    covered_clips: set[str] = set()
    for t in titles:
        source = Path(t.source_filename)
        suffix = source.suffix.lower()
        if suffix == _PLAYLIST_SUFFIX:
            covered_playlists.add(source.stem)
            if source.stem in by_id:
                covered_clips.update(by_id[source.stem].clip_ids)
        elif suffix == _CLIP_SUFFIX:
            covered_clips.add(source.stem)
        covered_clips.update(_segment_clips(t))

    return [
        p
        for p in structure.playlists
        if not p.is_redundant
        and p.duration_seconds >= min_seconds
        and p.playlist_id not in covered_playlists
        and not covered_clips.intersection(p.clip_ids)
    ]
