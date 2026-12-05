"""Put the FFmpeg Engram found on the process PATH (#946).

Engram locates FFmpeg off PATH: a path set in Settings, or one of the common
install folders ``detect_ffmpeg`` searches (``C:\\ffmpeg\\bin``, scoop, winget,
...). But ffprobe and ffmpeg are run by bare name in several places (duration
and audio-stream probes, ASR audio extraction), and a bare name only resolves
through PATH. With FFmpeg found but its folder not on PATH, every one of those
calls raised ``FileNotFoundError: [WinError 2]`` and no track could be matched,
while the dashboard reported FFmpeg as found.

FFmpeg builds ship ffprobe beside ffmpeg, so adding the folder of the known
ffmpeg binary to PATH makes every bare call resolve, including any added later,
without threading a path through each call site. It is prepended so the binary
Engram validated wins over a different copy further along PATH.
"""

import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def expose_ffmpeg_dir(ffmpeg_path: str | None) -> bool:
    """Prepend the folder of *ffmpeg_path* to PATH. Returns True if PATH changed.

    A no-op for an unset path, a path that is not a file, or a folder already on
    PATH, so it is safe to call on every startup and every config change.
    """
    if not ffmpeg_path or not ffmpeg_path.strip():
        return False
    binary = Path(ffmpeg_path.strip())
    if not binary.is_file():
        return False
    folder = str(binary.parent)
    current = os.environ.get("PATH", "")
    entries = [e for e in current.split(os.pathsep) if e]
    changed = False
    if not any(_same_dir(e, folder) for e in entries):
        os.environ["PATH"] = os.pathsep.join([folder, *entries])
        logger.info(f"Added the FFmpeg folder to PATH so ffprobe and ffmpeg resolve: {folder}")
        changed = True
    # Say so now rather than at the first match: a lone ffmpeg binary with no
    # ffprobe beside it (and none elsewhere on PATH) cannot probe any rip.
    if shutil.which("ffprobe") is None:
        logger.warning(
            f"ffprobe was not found beside {binary} or on PATH; episode matching needs it. "
            f"Install a full FFmpeg build or add ffprobe's folder to PATH."
        )
    return changed
