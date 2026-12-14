"""Dialogue from a ripped file's own subtitle track, for no-reference identification.

When a TV disc's reference subtitles cannot be downloaded, the TF-IDF matcher has
no corpus and the only identifier left is the AI/TMDB-synopsis fallback, which
needs a transcript. A disc whose audio Engram cannot transcribe — no English
track, or a language the English ASR plan refuses — still often carries a
subtitle stream in its own language. This module turns the opening
``window_seconds`` of that stream into plain dialogue text. It is language
agnostic: the language is taken from the stream's tag, else the file's audio
language, else the show's match language, and never assumed.

The text is a QUERY only. It is the very episode being identified, so it must
never be written into the reference corpus (``cache/data/<corpus>``): that would
make the episode match itself and poison every later match for the show. Nothing
here writes outside a ``tempfile.TemporaryDirectory`` that is removed on exit.

Text streams (SubRip, ASS, mov_text, WebVTT) are converted by ffmpeg. Bitmap
streams (DVD VobSub, Blu-ray PGS) are rendered to PNG frames and OCR'd with
``tesseract`` when it is installed; without it that stage is skipped with a
warning. All work is bounded: a time window, a frame cap, per-call timeouts and
a deadline for the whole OCR stage, which also caps every OCR-stage call's
timeout. ``extract_on_disc_dialogue`` never raises.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from app.core.languages import normalize_language
from app.core.security import sanitize_log_value
from app.matcher.srt_utils import clean_text, is_watermark_block, iter_srt_cues

TEXT_CODECS = ("subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text")
BITMAP_CODECS = ("dvd_subtitle", "dvdsub", "hdmv_pgs_subtitle", "pgssub")

PROBE_TIMEOUT_SECONDS = 30
CALL_TIMEOUT_SECONDS = 120
MAX_OCR_FRAMES = 400
# Deadline for the whole bitmap stage (all streams). Checked before every
# OCR-stage call, and each call's timeout is capped at the time left, so the
# stage cannot overrun it.
OCR_SOFT_DEADLINE_SECONDS = 300
# Canvas rate for rendering bitmap cues: 10 fps resolves a cue to 0.1 s.
_RENDER_FPS = 10
# Canvas sizes by codec family. DVD subpictures are authored for 720x480/576;
# a 576-line canvas holds either. PGS is authored for the 1080-line frame.
_DVD_CANVAS = (720, 576)
_PGS_CANVAS = (1920, 1080)

# 639-1 code -> tesseract traineddata name, for the languages the image ships
# data for (see the Dockerfile: adding a language here means adding its
# tesseract-ocr-<lang> package there too). A stream in any other language is not
# OCR'd rather than read with unrelated data; an untagged one is read in the
# file's audio language, else in the language the show is matched in, and skipped
# when neither is available.
_TESSERACT_LANGS = {
    "es": "spa",
    "en": "eng",
    "de": "deu",
    "fr": "fra",
    "it": "ita",
    "ja": "jpn",
    "pt": "por",
    "nl": "nld",
}

_warned_no_tesseract = False


@dataclass(frozen=True)
class EmbeddedDialogue:
    text: str  # cleaned, newline-joined dialogue; >= min_chars when accepted
    stream_index: int  # ffprobe (absolute) stream index it came from
    codec_name: str  # e.g. "subrip", "dvd_subtitle", "hdmv_pgs_subtitle"
    language: str | None  # ffprobe tags.language, normalized or None
    method: str  # "text" | "ocr"


@dataclass(frozen=True)
class _SubStream:
    index: int
    codec_name: str
    language: str | None


def ffprobe_path_for(ffmpeg_path: str | None) -> str:
    """The ffprobe that sits beside ``ffmpeg_path``, else the bare name.

    Engram locates ffmpeg (config, else auto-detect) but never ffprobe: the two
    ship in the same directory, while on Windows and macOS installs the binary is
    often an absolute path that is not on ``PATH``. Falling back to the bare name
    keeps the PATH case working when the sibling is absent.
    """
    if not ffmpeg_path:
        return "ffprobe"
    name = "ffprobe.exe" if ffmpeg_path.lower().endswith(".exe") else "ffprobe"
    beside = Path(ffmpeg_path).parent / name
    return str(beside) if beside.exists() else name


def extract_on_disc_dialogue(
    video_path: Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    ffprobe_path: str = "ffprobe",
    min_chars: int = 500,
    max_chars: int = 20000,
    window_seconds: int = 300,
    language_hint: str | None = None,
) -> EmbeddedDialogue | None:
    """Dialogue from the first subtitle stream of ``video_path`` that yields enough.

    Text streams are tried before bitmap ones; a stream is chosen by what it
    renders, never by its language tag or position alone, though a stream in the
    language the disc is expected to be in is tried before the others.

    A bitmap stream is OCR'd in one language only, decided by its own tag, else
    by the file's audio language, else by ``language_hint`` (the language the
    show is matched in). A stream whose language cannot be justified that way is
    skipped: reading it with unrelated data yields confident-looking garbage that
    reaches the AI matcher as dialogue.

    Returns ``None`` when nothing reaches ``min_chars`` cleaned characters, or on
    any failure. Never raises.
    """
    name = sanitize_log_value(Path(video_path).name)
    try:
        streams = _probe_subtitle_streams(Path(video_path), ffprobe_path, name)
        if not streams:
            return None

        # The audio language is the strongest evidence for an untagged subtitle
        # track (common on European DVDs whose audio is tagged), and it also
        # decides which stream to try first.
        audio_language = (
            None
            if all(s.language for s in streams)
            else _probe_audio_language(Path(video_path), ffprobe_path, name)
        )
        ordered = _expected_language_first(streams, audio_language, language_hint)

        for stream in ordered:
            if stream.codec_name not in TEXT_CODECS:
                continue
            lines = _extract_text_stream(
                Path(video_path), stream, ffmpeg_path, window_seconds, name
            )
            dialogue = _accept(lines, stream, "text", min_chars, max_chars)
            if dialogue is not None:
                return dialogue

        bitmap = [s for s in ordered if s.codec_name in BITMAP_CODECS]
        if not bitmap:
            return None
        tesseract = shutil.which("tesseract")
        if tesseract is None:
            _warn_no_tesseract(name)
            return None
        installed = _tesseract_languages(tesseract)
        deadline = time.monotonic() + OCR_SOFT_DEADLINE_SECONDS
        for stream in bitmap:
            if time.monotonic() >= deadline:
                logger.warning(f"[EMBEDDED-SUBS] OCR deadline reached for {name}")
                break
            lang = _ocr_language(
                stream.language,
                installed,
                audio_language=audio_language,
                hint=language_hint,
            )
            if lang is None:
                logger.warning(
                    f"[EMBEDDED-SUBS] no tesseract language data for stream {stream.index} "
                    f"of {name}; skipping OCR"
                )
                continue
            lines = _ocr_bitmap_stream(
                Path(video_path),
                stream,
                ffmpeg_path=ffmpeg_path,
                ffprobe_path=ffprobe_path,
                tesseract=tesseract,
                lang=lang,
                window_seconds=window_seconds,
                deadline=deadline,
                name=name,
            )
            dialogue = _accept(lines, stream, "ocr", min_chars, max_chars)
            if dialogue is not None:
                return dialogue
        return None
    except Exception as e:  # never let extraction break the review hand-off
        logger.warning(f"[EMBEDDED-SUBS] extraction failed for {name}: {type(e).__name__}")
        return None


def _probe_subtitle_streams(path: Path, ffprobe_path: str, name: str) -> list[_SubStream]:
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "s",
        "-show_entries",
        "stream=index,codec_name:stream_tags=language",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"[EMBEDDED-SUBS] ffprobe failed on {name}: {type(e).__name__}")
        return []
    if result.returncode != 0:
        logger.warning(f"[EMBEDDED-SUBS] ffprobe exited {result.returncode} on {name}")
        return []
    try:
        raw = json.loads(result.stdout or "")
    except (json.JSONDecodeError, TypeError):
        logger.warning(f"[EMBEDDED-SUBS] ffprobe returned unreadable JSON for {name}")
        return []
    entries = raw.get("streams") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    streams: list[_SubStream] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        index = entry.get("index")
        codec = entry.get("codec_name")
        if not isinstance(index, int) or isinstance(index, bool) or not isinstance(codec, str):
            continue
        tags = entry.get("tags") if isinstance(entry.get("tags"), dict) else {}
        language = tags.get("language") if isinstance(tags.get("language"), str) else None
        streams.append(_SubStream(index, codec.lower(), normalize_language(language)))
    return streams


def _probe_audio_language(path: Path, ffprobe_path: str, name: str) -> str | None:
    """The file's first audio-track language as a 639-1 code, or ``None``.

    The fallback for an untagged subtitle track: a European DVD usually tags
    its audio track even when the subtitles come through untagged. Any failure
    is silent — the caller then keeps the default language.
    """
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream_tags=language",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        raw = json.loads(result.stdout or "")
    except (json.JSONDecodeError, TypeError):
        return None
    streams = raw.get("streams") if isinstance(raw, dict) else None
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        return None
    tags = streams[0].get("tags")
    if not isinstance(tags, dict):
        return None
    language = tags.get("language")
    return normalize_language(language) if isinstance(language, str) else None


def _cue_lines(srt_content: str) -> list[str]:
    """Cleaned, non-blank cue texts in order, watermark/ad cues dropped."""
    lines: list[str] = []
    for cue in iter_srt_cues(srt_content):
        if not cue.lines or is_watermark_block(cue.text, list(cue.lines), cue.start):
            continue
        cleaned = clean_text(cue.text)
        if cleaned:
            lines.append(cleaned)
    return lines


def _extract_text_stream(
    path: Path, stream: _SubStream, ffmpeg_path: str, window_seconds: int, name: str
) -> list[str]:
    # ``-map 0:<n>`` addresses ffprobe's absolute stream index; ``0:s:<n>``
    # would be the n-th subtitle stream, a different track.
    cmd = [
        ffmpeg_path,
        "-v",
        "error",
        "-nostdin",
        "-ss",
        "0",
        "-t",
        str(window_seconds),
        "-i",
        str(path),
        "-map",
        f"0:{stream.index}",
        "-f",
        "srt",
        "-c:s",
        "srt",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CALL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(
            f"[EMBEDDED-SUBS] ffmpeg could not read subtitle stream {stream.index} of {name}: "
            f"{type(e).__name__}"
        )
        return []
    if result.returncode != 0:
        logger.warning(
            f"[EMBEDDED-SUBS] ffmpeg exited {result.returncode} on subtitle stream "
            f"{stream.index} of {name}"
        )
        return []
    return _dedupe_consecutive(_cue_lines(result.stdout or ""))


def _ocr_bitmap_stream(
    path: Path,
    stream: _SubStream,
    *,
    ffmpeg_path: str,
    ffprobe_path: str,
    tesseract: str,
    lang: str,
    window_seconds: int,
    deadline: float,
    name: str,
) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="engram-subocr-") as tmp:
        tmp_dir = Path(tmp)
        sub_file = tmp_dir / "sub.mks"
        # 1. Copy only the subtitle stream out: rendering straight from the MKV
        #    would decode the video too and blow the timeout.
        copy_cmd = [
            ffmpeg_path,
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-ss",
            "0",
            "-t",
            str(window_seconds),
            "-i",
            str(path),
            "-map",
            f"0:{stream.index}",
            "-c:s",
            "copy",
            "-f",
            "matroska",
            str(sub_file),
        ]
        if _deadline_passed(deadline, f"copy of subtitle stream {stream.index}", name):
            return []
        if not _run_quiet(
            copy_cmd, f"copy of subtitle stream {stream.index}", name, deadline=deadline
        ):
            return []
        if not sub_file.exists():
            return []
        # The canvas must match the subpicture frame, or cues placed at the
        # bottom of a larger frame (an upscaled 1080-line VobSub) fall outside
        # it. The copied stream is tiny, so this probe is cheap.
        if _deadline_passed(deadline, f"canvas probe of subtitle stream {stream.index}", name):
            return []
        width, height = _canvas_size(sub_file, ffprobe_path, stream.codec_name, deadline=deadline)

        # 2. Render each distinct cue onto a black canvas, keep the lower part
        #    of the frame, upscale and invert (dark text on white reads best).
        render_cmd = [
            ffmpeg_path,
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s={width}x{height}:r={_RENDER_FPS}:d={window_seconds}",
            "-i",
            str(sub_file),
            "-filter_complex",
            "[0:v][1:s:0]overlay=eof_action=pass,mpdecimate,"
            "crop=iw:ih*0.4:0:ih*0.6,scale=iw*2:-2,negate",
            "-fps_mode",
            "vfr",
            "-frames:v",
            str(MAX_OCR_FRAMES),
            str(tmp_dir / "fr_%04d.png"),
        ]
        if _deadline_passed(deadline, f"render of subtitle stream {stream.index}", name):
            return []
        if not _run_quiet(
            render_cmd, f"render of subtitle stream {stream.index}", name, deadline=deadline
        ):
            return []

        # 3. OCR every frame (mpdecimate alternates cue and blank frames, so
        #    sampling could land only on blanks); drop empty results.
        frames = sorted(tmp_dir.glob("fr_*.png"))[:MAX_OCR_FRAMES]
        lines: list[str] = []
        for frame in frames:
            if _remaining(CALL_TIMEOUT_SECONDS, deadline) <= 0:
                logger.warning(
                    f"[EMBEDDED-SUBS] OCR deadline reached on stream {stream.index} of {name} "
                    f"after {len(lines)} cues"
                )
                break
            text = _ocr_frame(tesseract, frame, lang, deadline=deadline)
            if text:
                lines.append(text)
        return _dedupe_consecutive(lines)


def _canvas_size(
    sub_file: Path, ffprobe_path: str, codec_name: str, *, deadline: float | None = None
) -> tuple[int, int]:
    default = _PGS_CANVAS if "pgs" in codec_name else _DVD_CANVAS
    timeout = _remaining(PROBE_TIMEOUT_SECONDS, deadline)
    if timeout <= 0:
        return default
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "s:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "json",
        str(sub_file),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        streams = json.loads(result.stdout or "").get("streams") or []
        width, height = streams[0].get("width"), streams[0].get("height")
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, IndexError):
        return default
    if (
        isinstance(width, int)
        and isinstance(height, int)
        and 0 < width <= 4096
        and 0 < height <= 2160
    ):
        return width, height
    return default


def _ocr_frame(tesseract: str, frame: Path, lang: str, *, deadline: float | None = None) -> str:
    timeout = _remaining(CALL_TIMEOUT_SECONDS, deadline)
    if timeout <= 0:
        return ""
    cmd = [tesseract, str(frame), "stdout", "-l", lang, "--psm", "6"]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    # One frame is one cue; its (usually two) lines read as one line of dialogue.
    return clean_text(" ".join((result.stdout or "").split()))


def _remaining(timeout: float, deadline: float | None) -> float:
    """``timeout`` capped at the time left before ``deadline`` (never negative).

    ``deadline=None`` means no deadline: the fixed ``timeout`` applies.
    """
    if deadline is None:
        return timeout
    return max(0.0, min(timeout, deadline - time.monotonic()))


def _deadline_passed(deadline: float | None, what: str, name: str) -> bool:
    """True (with a warning) when no time is left before ``deadline`` for ``what``."""
    if _remaining(CALL_TIMEOUT_SECONDS, deadline) > 0:
        return False
    logger.warning(f"[EMBEDDED-SUBS] OCR deadline reached before {what} of {name}; skipping")
    return True


def _run_quiet(cmd: list[str], what: str, name: str, *, deadline: float | None = None) -> bool:
    timeout = _remaining(CALL_TIMEOUT_SECONDS, deadline)
    if timeout <= 0:
        logger.warning(f"[EMBEDDED-SUBS] OCR deadline reached before {what} of {name}; skipping")
        return False
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"[EMBEDDED-SUBS] ffmpeg {what} of {name} failed: {type(e).__name__}")
        return False
    if result.returncode != 0:
        logger.warning(f"[EMBEDDED-SUBS] ffmpeg {what} of {name} exited {result.returncode}")
        return False
    return True


def _tesseract_languages(tesseract: str) -> set[str] | None:
    """Installed traineddata names, or None when the list cannot be read."""
    try:
        result = subprocess.run(
            [tesseract, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    # The first line is a header ("List of available languages in ...").
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    return {
        line.strip()
        for line in output.splitlines()
        if line.strip() and " " not in line.strip() and not line.strip().endswith(":")
    }


def _expected_language_first(
    streams: list[_SubStream], audio_language: str | None, hint: str | None
) -> list[_SubStream]:
    """Streams in a stable order, those in the expected language moved first.

    A disc often carries a commentary or forced track before the main dialogue;
    the expected language (the file's audio language, else the show's) is better
    evidence than stream position. Everything still has to pass ``_accept``, so
    this only changes what is tried first, never what is offered.
    """
    expected = audio_language or hint
    if not expected:
        return list(streams)
    return [s for s in streams if s.language == expected] + [
        s for s in streams if s.language != expected
    ]


def _ocr_language(
    language: str | None,
    installed: set[str] | None,
    *,
    audio_language: str | None = None,
    hint: str | None = None,
) -> str | None:
    """The tesseract language for a stream, or None when it must not be read.

    A stream tagged with a language is read only with that language's data:
    OCR'ing (say) Japanese with Spanish data yields confident-looking garbage
    that would reach the AI matcher as dialogue. An untagged stream is read in
    the file's audio language, else in ``hint`` (the language the show is matched
    in). When none of those map onto data the image installs, the stream is
    skipped rather than guessed at — the language is never assumed.
    """
    if language:
        wanted = _TESSERACT_LANGS.get(language)
    elif audio_language:
        wanted = _TESSERACT_LANGS.get(audio_language)
    elif hint:
        wanted = _TESSERACT_LANGS.get(hint)
    else:
        wanted = None
    if wanted is None:
        return None
    if installed is None or wanted in installed:
        # Unknown inventory: try it, and let a failing tesseract call yield no text.
        return wanted
    return None


def _dedupe_consecutive(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        if not out or out[-1] != line:
            out.append(line)
    return out


def _accept(
    lines: list[str], stream: _SubStream, method: str, min_chars: int, max_chars: int
) -> EmbeddedDialogue | None:
    if not lines:
        return None
    text = "\n".join(lines)
    if len(text) < min_chars:
        return None
    if len(text) > max_chars:
        # Truncate on a cue boundary, never mid-line.
        kept: list[str] = []
        total = 0
        for line in lines:
            extra = len(line) + (1 if kept else 0)
            if total + extra > max_chars:
                break
            kept.append(line)
            total += extra
        text = "\n".join(kept)
        if len(text) < min_chars:
            return None
    return EmbeddedDialogue(
        text=text,
        stream_index=stream.index,
        codec_name=stream.codec_name,
        language=stream.language,
        method=method,
    )


def _warn_no_tesseract(name: str) -> None:
    global _warned_no_tesseract
    if not _warned_no_tesseract:
        logger.warning(
            "[EMBEDDED-SUBS] tesseract is not installed; bitmap subtitle tracks cannot be "
            f"read (first seen on {name}). Install tesseract-ocr to enable OCR."
        )
        _warned_no_tesseract = True
