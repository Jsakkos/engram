"""Which video files a manual import accepts, and how they are named and served.

A disc Engram rips itself always comes out of MakeMKV as ``.mkv``, so the rip,
backup and staging paths keep their ``*.mkv`` globs. A *manual import* is
different: it files media the user already has, which is often an MP4 from
HandBrake or a transport stream from a DVR. Matching reads any container through
ffmpeg/ffprobe/fpcalc, so the container only matters in three places, all of
which go through this module:

- the import scanner and folder browser, which decide what is importable;
- the organizer, which must keep the source's extension (an MP4 renamed to
  ``.mkv`` is a mislabelled file, not a converted one);
- the review media endpoint, which reports a Content-Type to the player.

Engram never remuxes or transcodes an import. ffmpeg is auto-detected but not
bundled, so a conversion step could not be depended on.

``.vob`` is deliberately absent: a DVD title spans several VOBs and its
structure lives in the IFOs, so loose VOBs are not episodes. ``VIDEO_TS``
folder import (via MakeMKV) is the supported route for them.
"""

from __future__ import annotations

from pathlib import Path

IMPORTABLE_VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mkv", ".mp4", ".m4v", ".ts", ".m2ts"})

# Everything Engram rips itself is Matroska, so an unknown or missing suffix
# falls back to the historical name rather than producing an extensionless file.
DEFAULT_SUFFIX = ".mkv"

_MEDIA_TYPES: dict[str, str] = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
}


def is_hidden_file(name: str | Path) -> bool:
    """Whether *name* is a hidden dot-file rather than real media.

    macOS writes an AppleDouble sidecar ``._<name>`` (4 KB of Finder metadata)
    next to every file it creates on a volume without native extended
    attributes (exFAT, FAT32, SMB shares). ``._Show_t00.mkv`` matches every
    ``*.mkv`` glob and carries a title-index suffix, so without this check the
    rip's completion detector reports it as a finished title (its size never
    changes while the real file grows) and the 4 KB stub is handed to the
    matcher as that title's output. MakeMKV never writes a dot-file, so every
    one is skipped.
    """
    return Path(name).name.startswith(".")


def is_macos_metadata_file(name: str | Path) -> bool:
    """Whether *name* is a file macOS itself litters: ``._<name>`` or ``.DS_Store``.

    Narrower than ``is_hidden_file`` on purpose. That one decides what to
    *ignore*; this one decides what may be *deleted*, and a user's own dot-file
    (``.plexmatch``, ``.stignore``) in an imported folder is not ours to remove.
    """
    base = Path(name).name
    return base.startswith("._") or base == ".DS_Store"


def glob_media(directory: Path, pattern: str) -> list[Path]:
    """``directory.glob(pattern)`` without hidden dot-files (see above)."""
    return [p for p in directory.glob(pattern) if not is_hidden_file(p.name)]


def rglob_media(directory: Path, pattern: str) -> list[Path]:
    """``directory.rglob(pattern)`` without hidden dot-files (see above)."""
    return [p for p in directory.rglob(pattern) if not is_hidden_file(p.name)]


def is_importable_video(name: str | Path) -> bool:
    """Whether a file name has an extension a manual import accepts (any case).

    Hidden dot-files (macOS ``._`` sidecars) are never importable.
    """
    return not is_hidden_file(name) and Path(name).suffix.lower() in IMPORTABLE_VIDEO_EXTENSIONS


def library_suffix(source: str | Path) -> str:
    """The extension an organized copy of ``source`` must carry.

    The source's own (lowercased) extension when it is a known video container,
    otherwise ``.mkv``. Organizing moves the file untouched, so the name has to
    describe the bytes that are actually in it.
    """
    suffix = Path(source).suffix.lower()
    return suffix if suffix in IMPORTABLE_VIDEO_EXTENSIONS else DEFAULT_SUFFIX


def media_type_for(path: str | Path) -> str:
    """The Content-Type to serve a video file with (Matroska when unknown)."""
    return _MEDIA_TYPES.get(Path(path).suffix.lower(), _MEDIA_TYPES[DEFAULT_SUFFIX])


def list_video_files(directory: Path) -> list[Path]:
    """Importable video files directly inside ``directory``, sorted by path."""
    try:
        return sorted(p for p in directory.iterdir() if p.is_file() and is_importable_video(p))
    except OSError:
        return []


def describe_staging_contents(output_dir: Path, limit: int = 5) -> str:
    """What sits in a folder that holds no video, for an error message (#932).

    Names the folder by its last component only: the message reaches the
    dashboard, History and Discord notifications, and the full path would
    carry the user's home directory into a chat channel. The job's log has
    the full path.
    """
    folder = output_dir.name or str(output_dir)
    if not output_dir.exists():
        return f"the staging folder {folder} does not exist"
    try:
        names = sorted(p.name for p in output_dir.iterdir())
    except OSError as e:
        return f"the staging folder {folder} could not be read ({e.strerror or type(e).__name__})"
    if not names:
        return f"the staging folder {folder} is empty"
    shown = ", ".join(names[:limit])
    more = f" and {len(names) - limit} more" if len(names) > limit else ""
    return f"the staging folder {folder} holds {len(names)} other entries: {shown}{more}"
