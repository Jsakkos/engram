"""Post-organize encoding hook (formerly the "AV1 hook").

Engram files rips as untouched MakeMKV output (MPEG-2 for DVD, MPEG-2/VC-1 for
BD). This module re-encodes a just-organized file (AV1, or x265 where the codec
classifier routes it) and moves the result to the curator's staging
directory, so the existing CT104 curator imports it and
remains the single filing authority.

Design constraints, each deliberate:

* **Never in-place.** The source file is left untouched until the encode is
  verified. A failed encode must not cost the rip.
* **Track-preserving.** Every audio and subtitle stream is copied through
  (``-map 0:a? -map 0:s? -c:a copy -c:s copy``), matching ARM's ``--all-audio``
  / ``--all-subtitles`` contract. A track-count mismatch aborts the swap.
* **Idempotent.** A sidecar marker records the source's size+mtime, so a retried
  job does not re-encode an already-converted file.
* **Fail-open.** Any error logs and returns; the rip stays in the library as
  Engram filed it. Losing a transcode is recoverable, losing a rip is not.
* **Unmeasured is not classified.** A classifier probe that could not run,
  timed out or was killed (``ProbeInterrupted``) records a failed row and encodes
  nothing; it never falls back to the fixed settings, which would encode a
  source nobody measured (and without its deinterlace filter).
* **Off by default.** Enabled only when ``ENGRAM_ENCODE_HOOK=1`` in the container
  environment, so a rebuild without the setting behaves exactly as upstream.

Codec choice is made per file by ``codec_classifier`` (see CODEC-CLASSIFIER.md):
the media is probed and classified, and the Engram identification context is a
hint only.  ``ENGRAM_CODEC_CLASSIFIER=0`` restores the original fixed CRF/preset
encoding arguments byte-for-byte.  The same fixed command is the fallback whenever the
classifier or its encoder pre-check fails, so a classifier fault never costs the
transcode, let alone the rip -- except an interrupted probe, which is not a
classifier fault (see "Unmeasured is not classified").

Configuration (environment):
    ENGRAM_ENCODE_HOOK       "1" to enable; anything else disables.
    ENGRAM_ENCODE_STAGING    destination dir (default /staging/encode-out)
    ENGRAM_ENCODE_PUBLISH_DIR
                             optional shared dir a finished encode is copied to;
                             the marker then records that path rather than the
                             container-local one (default unset = no publish)
    ENGRAM_ENCODE_THREADS    encoder thread count, SVT ``lp`` / x265 ``pools``
                             (default 4; applies on every path)
    ENGRAM_CODEC_CLASSIFIER  "0" disables the classifier (fixed CRF/preset).
                             (Deinterlacing is not configurable: an interlaced or
                             undecided source always gets bwdif, a progressive one
                             never does.  The old ENGRAM_CODEC_INTERLACED is ignored.)
    ENGRAM_ENCODE_CRF        fixed-path SVT-AV1 CRF (default 22)      } fallback
    ENGRAM_ENCODE_PRESET     fixed-path SVT-AV1 preset (default 6)    } path only
    ENGRAM_ENCODE_MAX_CONCURRENT
                             max simultaneous ffmpeg encodes across the whole
                             process, any codec (default 1 = strictly serial;
                             0, negative or non-integer = unlimited).
    ENGRAM_ENCODE_HWACCEL    "1" lets an eligible AV1 plan encode on the GPU
                             (``av1_vaapi``); "0" or unset keeps every encode on
                             libsvtav1.  Default OFF in code; the deployment opts
                             in.  The CRF -> VAAPI quality mapping was checked on
                             real hardware for live_action_clean (SPEC-048; see
                             "Hardware AV1" below and BUILD-NOTES-ENC-01.md).
    ENGRAM_ENCODE_VAAPI_DEVICE
                             VA-API render node (default /dev/dri/renderD128).

Hardware AV1: an AV1 *classifier* plan may run on ``av1_vaapi`` instead of
libsvtav1, but only when the hardware can carry what the plan requires (no
film-grain synthesis, not HDR), ``av1_vaapi`` is listed by ``ffmpeg -encoders``
and a probe encode on the render node succeeds.  Today that is ``interlaced``,
``animation`` and ``live_action_clean`` (no grain synthesis since SPEC-048); a
plan that requires ``film-grain`` > 0 is still refused, never stripped.  Anything else, including the
fixed command and the kill switch, stays on libsvtav1.  A hardware encode that
fails is re-run once on the libsvtav1 arguments, already probed before the
hardware attempt, so the CPU path is a live fallback rather than a dead branch.

Encode concurrency: every job's organize sweep is its own asyncio task, so
several sweeps can reach ``transcode_file`` at once.  On a small host that
starved the CPU and memory (four parallel encodes took the API down), so the
ffmpeg encode (plus verification probe of its output) is gated by a
process-wide ``threading.Semaphore``.  ``after_organize`` already runs in a
worker thread, so blocking is correct.  The gate sits above the codec choice
and is therefore codec-agnostic; probing/classification never holds a permit.

Encode progress: ffmpeg runs with ``-progress pipe:1 -nostats``; a reader thread
parses the key=value stream into percent/ETA, keeps it in an in-memory registry
(``encoding_snapshot()``, served by ``GET /api/encoding``) and, when the caller
passed its event loop, publishes throttled ``encode_progress`` WebSocket
messages through a publisher the coordinator registers with
``set_progress_publisher``.  The registry is deliberately process-local: a
restart kills the encode, so a persisted row would only ever be a lie.

Failures and retry: an encode that fails (``transcode_file`` returns None)
is recorded in a bounded in-memory ring buffer (``FAILURE_BUFFER_SIZE``,
``failures_snapshot()``), served next to the active rows by
``encoding_status()``.  ``retry_encode`` re-runs ``after_organize`` for such a
source after stripping its marker's done record; it goes through the same
``_encode_slot`` permit and ``_ENCODING`` registry as any other encode, so the
concurrency cap holds and the panel shows the retried file.

Codec-class override: an operator may pin one of :data:`OFFERED_CLASSES` for a
source (``set_override``) or force one on a retry.  The pin lives in the marker
under ``override`` (with the source's size/mtime, so a changed source makes it
stale and ignored), survives a completed encode and a retry, and is never held
only in memory.  ``hdr`` and ``interlaced`` are never accepted from an operator.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Deliberately still "av1" although the hook also writes x265, and so is the
# marker's "av1" JSON key (the output path).  Every file already encoded carries
# a marker with this suffix; renaming it (or the key) would make every one of
# them look unconverted and re-trigger a re-encode of the whole library.
# Guarded by test_marker_suffix_is_frozen.
MARKER_SUFFIX = ".engram-av1.json"
# 24 h, not 6: a grainy 1080i BD source classified live_action_grainy encodes
# with x265 -crf 21 -preset slow at ~0.09x, i.e. ~9 h for a ~48-min episode (and
# up to ~14 h for a full-length one).  The old 6 h ceiling guaranteed those runs
# were killed at 100% of the work spent and nothing kept.  This is a backstop for
# a wedged ffmpeg, not a schedule: the slot is held for the whole encode, so a
# run that genuinely hangs still ties up the encoder until this fires.
ENCODE_TIMEOUT_SECONDS = 24 * 60 * 60
PROGRESS_PUBLISH_INTERVAL = 2.0  # seconds between encode_progress messages per file
FAILURE_BUFFER_SIZE = 20  # recently-failed encodes kept for the panel's Retry rows


def _cfg(name: str, default: str) -> str:
    return os.environ.get(name, default)


STALE_ENV_PREFIX = "ENGRAM_AV1_"
CURRENT_ENV_PREFIX = "ENGRAM_ENCODE_"


class StaleEncodeEnvError(RuntimeError):
    """Pre-rename ``ENGRAM_AV1_*`` variables are set; the hook refuses to run on them."""


def stale_env_keys(environ: dict[str, str] | None = None) -> list[str]:
    """Sorted ``ENGRAM_AV1_*`` keys present in ``environ`` (``os.environ`` by default)."""
    env = os.environ if environ is None else environ
    return sorted(k for k in env if k.startswith(STALE_ENV_PREFIX))


def check_stale_env(environ: dict[str, str] | None = None) -> None:
    """Raise ``StaleEncodeEnvError`` if any pre-rename ``ENGRAM_AV1_*`` key is set.

    Every ``ENGRAM_AV1_*`` setting became ``ENGRAM_ENCODE_*``.  The hook defaults
    to off, so a deployment still on the old names (``ENGRAM_AV1_HOOK=1`` with no
    ``ENGRAM_ENCODE_HOOK``) would otherwise run with encoding silently disabled.
    Called from the app's startup, not at import, so importing the module (and
    the fast tests) never depends on the environment.
    """
    stale = stale_env_keys(environ)
    if not stale:
        return
    renames = ", ".join(f"{k} -> {CURRENT_ENV_PREFIX}{k[len(STALE_ENV_PREFIX) :]}" for k in stale)
    message = (
        "Encoding hook: refusing to start: renamed environment variable(s) still set: "
        f"{renames}. Rename them in the deployment's .env (see CODEC-CLASSIFIER.md, "
        '"Renaming ENGRAM_AV1_* to ENGRAM_ENCODE_*"); the old names are ignored, '
        "so leaving them would run with encoding disabled."
    )
    for key in stale:
        logger.error(
            "Encoding hook: stale variable %s was renamed to %s%s",
            key,
            CURRENT_ENV_PREFIX,
            key[len(STALE_ENV_PREFIX) :],
        )
    raise StaleEncodeEnvError(message)


def _max_concurrent() -> int:
    """Parse ``ENGRAM_ENCODE_MAX_CONCURRENT``.  0 means unlimited; never raises.

    Invalid or negative values mean unlimited (the pre-gate behaviour) rather than
    an error: a typo in an env var must not stop transcoding or the job.
    """
    raw = _cfg("ENGRAM_ENCODE_MAX_CONCURRENT", "1").strip()
    try:
        value = int(raw)
    except ValueError:
        return 0
    return max(value, 0)


_gate_lock = threading.Lock()
_gate_limit: int | None = None
_gate_sem: threading.Semaphore | None = None
_gate_busy = 0  # encodes currently holding a permit (for the queued log line)


def _get_gate(limit: int) -> threading.Semaphore:
    """Return the process-wide semaphore for ``limit``, rebuilding if the limit changed."""
    global _gate_limit, _gate_sem
    with _gate_lock:
        if _gate_sem is None or _gate_limit != limit:
            _gate_sem = threading.Semaphore(limit)
            _gate_limit = limit
        return _gate_sem


@contextmanager
def _encode_slot(name: str) -> Iterator[None]:
    """Hold an encode permit for the duration of the block, blocking if none is free.

    Acquired BEFORE the encode timeout starts, so queue wait never consumes the
    encode budget.  Always released, including on exceptions.  No-op when unlimited.
    """
    global _gate_busy
    limit = _max_concurrent()
    if limit == 0:
        yield
        return
    sem = _get_gate(limit)
    if not sem.acquire(blocking=False):
        with _gate_lock:
            busy = _gate_busy
        logger.info("Encoding hook: waiting for encode slot (%d/%d busy) for %s", busy, limit, name)
        sem.acquire()
    with _gate_lock:
        _gate_busy += 1
    try:
        yield
    finally:
        with _gate_lock:
            _gate_busy -= 1
        sem.release()


# ---------------------------------------------------------------------------
# Encode progress: parser, registry, publishing
# ---------------------------------------------------------------------------

_ENCODING: dict[str, dict[str, Any]] = {}
# key: destination path (str) - unique per file, survives queueing
# value: {file, destination_folder, percent, eta, speed, codec, codec_class, forced,
#         started_at}
_encoding_lock = threading.Lock()

# Coroutine function ``(**fields) -> Awaitable`` broadcasting one progress sample.
# Registered by the finalization coordinator so this module never imports the API layer.
_progress_publisher: Callable[..., Any] | None = None


def set_progress_publisher(publisher: Callable[..., Any] | None) -> None:
    """Register the coroutine function used to broadcast ``encode_progress``."""
    global _progress_publisher
    _progress_publisher = publisher


def encoding_snapshot() -> list[dict[str, Any]]:
    """Copy of every encode currently holding a permit, oldest first."""
    with _encoding_lock:
        rows = [dict(v) for v in _ENCODING.values()]
    rows.sort(key=lambda r: (r.get("started_at") or 0.0, r.get("file") or ""))
    return rows


# ---------------------------------------------------------------------------
# Failure ring buffer
# ---------------------------------------------------------------------------

# Newest last.  Entries: {file, source, destination_folder, reason, codec_class,
# forced, failed_at}.
# ``source`` is the absolute source path a Retry posts back.  Guarded by
# ``_encoding_lock`` like the active registry.
_FAILED: deque[dict[str, Any]] = deque(maxlen=FAILURE_BUFFER_SIZE)


def _forget_failure_locked(source: str) -> None:
    """Drop every buffered failure for ``source``.  Caller holds ``_encoding_lock``."""
    for stale in [e for e in _FAILED if e.get("source") == source]:
        _FAILED.remove(stale)


def _record_failure(
    src: Path, dest: Path, reason: str, *, codec_class: str | None = None, forced: bool = False
) -> None:
    """Remember a failed encode for the panel, one row per source.  Never raises."""
    try:
        entry = {
            "file": src.name,
            "source": str(src),
            "destination_folder": str(dest.parent),
            "reason": reason,
            "codec_class": codec_class,
            "forced": forced,
            "failed_at": time.time(),
        }
        with _encoding_lock:
            _forget_failure_locked(str(src))
            _FAILED.append(entry)
    except Exception:  # noqa: BLE001 - fail-open: the buffer is cosmetic
        logger.debug("Encoding hook: could not record failure for %s", src, exc_info=True)


def failures_snapshot() -> list[dict[str, Any]]:
    """Copy of the recently-failed encodes, newest first."""
    with _encoding_lock:
        rows = [dict(e) for e in _FAILED]
    rows.reverse()
    return rows


def encoding_status() -> dict[str, list[dict[str, Any]]]:
    """``GET /api/encoding`` payload: in-flight encodes and recent failures."""
    return {"active": encoding_snapshot(), "failed": failures_snapshot()}


def dismiss_failure(source: str | None = None) -> int:
    """Drop buffered failure rows for ``source`` (all of them when None).

    Returns the number of rows removed.  The buffer is process-local and purely
    cosmetic, so a stale row — one whose source is no longer in Engram's domain,
    or a failure the operator has decided not to retry — can simply be cleared
    instead of waiting for the ring buffer to age out.
    """
    with _encoding_lock:
        if source is None:
            removed = len(_FAILED)
            _FAILED.clear()
            return removed
        stale = [e for e in _FAILED if e.get("source") == source]
        for entry in stale:
            _FAILED.remove(entry)
        return len(stale)


def _parse_speed(raw: str | None) -> float | None:
    """``"0.216x"`` -> 0.216; absent, ``N/A``, zero or garbage -> None (unknown)."""
    if not raw:
        return None
    try:
        value = float(raw.strip().rstrip("x"))
    except ValueError:
        return None
    return value if value > 0 else None


def _parse_out_time_seconds(block: dict[str, str]) -> float | None:
    # out_time_ms is microseconds too (a long-standing ffmpeg quirk): fallback only.
    for key in ("out_time_us", "out_time_ms"):
        raw = block.get(key)
        if raw is None:
            continue
        try:
            return max(int(raw), 0) / 1e6
        except ValueError:
            continue
    return None


def compute_progress(
    out_time_seconds: float | None, speed: float | None, duration_seconds: float | None
) -> tuple[float | None, int | None]:
    """Return ``(percent, eta_seconds)``; either is None when it cannot be known.

    percent is clamped to 0..100 and eta to >= 0.  ETA needs a known speed: a
    missing or ``N/A`` speed omits it rather than showing a wrong one.
    """
    if out_time_seconds is None or not duration_seconds or duration_seconds <= 0:
        return None, None
    percent = min(max(out_time_seconds / duration_seconds * 100.0, 0.0), 100.0)
    eta = None
    if speed is not None and speed > 0:
        eta = int(round(max(duration_seconds - out_time_seconds, 0.0) / speed))
    return round(percent, 1), eta


def iter_progress(lines: Iterable[str], duration_seconds: float | None) -> Iterator[dict[str, Any]]:
    """Parse an ffmpeg ``-progress`` stream, yielding one sample per ``progress=`` line.

    Each sample is ``{percent, eta, speed, done}``.  ``speed`` is ffmpeg's raw
    string (e.g. ``"0.216x"``) or None when unknown.  ``done`` marks
    ``progress=end``, where percent is forced to 100 and eta to 0.
    """
    block: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if key != "progress":
            block[key] = value
            continue
        speed = _parse_speed(block.get("speed"))
        percent, eta = compute_progress(_parse_out_time_seconds(block), speed, duration_seconds)
        done = value == "end"
        if done:
            percent, eta = 100.0, 0
        yield {
            "percent": percent,
            "eta": eta,
            "speed": block.get("speed") if speed is not None else None,
            "done": done,
        }
        block = {}


def _publish(loop, entry: dict[str, Any], *, done: bool = False) -> None:
    """Fire-and-forget one ``encode_progress`` message.  Never raises.

    ``done`` marks the file's last message (encode finished, failed or timed
    out); it carries percent 100 so a client drops the row.
    """
    publisher = _progress_publisher
    if loop is None or publisher is None:
        return
    try:
        if loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(
            publisher(
                file=entry["file"],
                destination_folder=entry["destination_folder"],
                percent=100.0 if done else entry["percent"],
                eta=0 if done else entry["eta"],
                speed=entry["speed"],
                codec=entry["codec"],
                done=done,
            ),
            loop,
        )
    except Exception:  # noqa: BLE001 - fail-open: progress is cosmetic
        logger.debug("Encoding hook: could not publish encode progress", exc_info=True)


def _consume_progress(fd: int, key: str, duration: float | None, loop) -> None:
    """Reader thread: drain ffmpeg's progress pipe into the registry.  Never raises.

    Reads to EOF even after an internal error, so ffmpeg can never block on a
    full stdout pipe.  Publishes at most once per ``PROGRESS_PUBLISH_INTERVAL``.
    """
    last_publish: float | None = None
    try:
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
            try:
                for sample in iter_progress(stream, duration):
                    with _encoding_lock:
                        entry = _ENCODING.get(key)
                        if entry is None:
                            continue
                        if sample["percent"] is not None:
                            entry["percent"] = sample["percent"]
                        entry["eta"] = sample["eta"]
                        entry["speed"] = sample["speed"]
                        snapshot = dict(entry)
                    now = time.monotonic()
                    if last_publish is None or now - last_publish >= PROGRESS_PUBLISH_INTERVAL:
                        last_publish = now
                        _publish(loop, snapshot)
            except Exception:  # noqa: BLE001 - fail-open: keep draining the pipe
                logger.debug("Encoding hook: progress parse failed for %s", key, exc_info=True)
                for _ in stream:
                    pass
    except Exception:  # noqa: BLE001 - fail-open: progress is cosmetic
        logger.debug("Encoding hook: progress reader failed for %s", key, exc_info=True)


def _run_encode(
    cmd: list[str], *, key: str, duration: float | None, loop
) -> subprocess.CompletedProcess:
    """Run ffmpeg with its ``-progress`` stream on a pipe drained by a reader thread.

    stdout goes to our own pipe (progress); stderr is captured by ``run`` and
    drained concurrently by ``communicate``, so neither stream can deadlock the
    encode and the failure log keeps its ``-v error`` text.  ``run`` keeps the
    timeout/kill semantics; ``subprocess.TimeoutExpired`` propagates as before.
    """
    read_fd, write_fd = os.pipe()
    reader = threading.Thread(
        target=_consume_progress,
        args=(read_fd, key, duration, loop),
        name="encode-progress",
        daemon=True,
    )
    try:
        reader.start()
    except Exception:  # noqa: BLE001 - no progress, but the encode still runs
        os.close(read_fd)
        logger.debug("Encoding hook: could not start progress reader", exc_info=True)
    try:
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=write_fd,
            stderr=subprocess.PIPE,
            text=True,
            timeout=ENCODE_TIMEOUT_SECONDS,
        )
    finally:
        os.close(write_fd)  # the reader hits EOF once ffmpeg has exited as well
        if reader.is_alive():
            reader.join(timeout=5)


def _duration_seconds(probe: dict) -> float | None:
    try:
        value = float((probe.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def classifier_enabled() -> bool:
    """Kill switch: ``ENGRAM_CODEC_CLASSIFIER=0`` restores the fixed CRF/preset path."""
    return _cfg("ENGRAM_CODEC_CLASSIFIER", "1").strip() != "0"


def _load_classifier():
    """Import ``codec_classifier`` without depending on ``app.services`` importing.

    ``app.services.__init__`` pulls in the ASR stack; a codec decision must not
    depend on that being importable, and this module is also imported directly.
    Returns the module, or None (-> fixed path).
    """
    mod = sys.modules.get("codec_classifier") or sys.modules.get("app.services.codec_classifier")
    if mod is not None:
        return mod
    try:
        path = Path(__file__).with_name("codec_classifier.py")
        spec = importlib.util.spec_from_file_location("codec_classifier", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["codec_classifier"] = mod  # dataclasses needs it registered
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001 - fail-open: fall back to the fixed path
        sys.modules.pop("codec_classifier", None)
        logger.exception("Encoding hook: could not load codec_classifier; using fixed settings")
        return None


def is_enabled() -> bool:
    return _cfg("ENGRAM_ENCODE_HOOK", "0") == "1"


def _probe(path: Path) -> dict:
    """Return codec/dimension/track counts for a media file, or {} on failure."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        "stream=index,codec_type,codec_name,width,height,pix_fmt,color_transfer"
        ":stream_disposition=default:format=duration",
        str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if out.returncode != 0:
            return {}
        return json.loads(out.stdout or "{}")
    except (subprocess.SubprocessError, ValueError):
        return {}


def _track_counts(probe: dict) -> tuple[int, int]:
    streams = probe.get("streams", [])
    audio = sum(1 for s in streams if s.get("codec_type") == "audio")
    subs = sum(1 for s in streams if s.get("codec_type") == "subtitle")
    return audio, subs


def _video_stream(probe: dict) -> dict:
    for s in probe.get("streams", []):
        if s.get("codec_type") == "video":
            return s
    return {}


def _video_codec(probe: dict) -> str | None:
    return _video_stream(probe).get("codec_name")


def _marker_path(src: Path) -> Path:
    return src.with_name(src.name + MARKER_SUFFIX)


def _already_done(src: Path) -> bool:
    """True when the marker's *done record* matches this exact source revision.

    Reads only the top-level ``size``/``mtime``.  The ``override`` pin carries its
    own size/mtime (for staleness) and must never count as "done", or a pin set
    on a fresh rip would make the hook skip the very encode it is meant to steer.

    A record of the old "interlaced, left untouched" skip (class ``interlaced``,
    no output) is not done: interlaced sources are now deinterlaced and encoded,
    so such a file is encoded the next time the hook sees it.
    """
    data = _read_marker(src)
    if not data:
        return False
    if data.get("codec_class") == "interlaced" and data.get("av1") is None:
        return False
    try:
        st = src.stat()
    except OSError:
        return False
    return data.get("size") == st.st_size and data.get("mtime") == int(st.st_mtime)


# Serialises every read-modify-write of a marker.  The marker now holds a user
# choice (the pin) next to the done record, so a PUT racing an encode's final
# ``_write_marker`` must not lose either half.
_marker_lock = threading.RLock()

# Top-level keys of the done record.  ``override`` is the only other key.
_DONE_FIELDS = ("size", "mtime", "av1", "codec_class", "forced", "published")


def _read_marker(src: Path) -> dict[str, Any]:
    """The marker as a dict; {} when missing, unreadable or not a JSON object."""
    try:
        data = json.loads(_marker_path(src).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _store_marker(src: Path, data: dict[str, Any]) -> None:
    """Atomically replace the marker with ``data`` (temp + ``os.replace``).

    An empty ``data`` deletes the marker instead.  Raises ``OSError``.
    """
    marker = _marker_path(src)
    if not data:
        marker.unlink(missing_ok=True)
        return
    tmp = marker.with_name(marker.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data))
        os.replace(tmp, marker)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _override_fresh(override: Any, st: os.stat_result) -> bool:
    """True when a pin was set on this exact source revision (D5)."""
    return (
        isinstance(override, dict)
        and override.get("size") == st.st_size
        and override.get("mtime") == int(st.st_mtime)
    )


def _publish_dir():
    """The shared directory a finished encode is copied to, or None.

    ``ENGRAM_ENCODE_STAGING`` is container-local: the curator runs on a
    different host and cannot see it, so a marker recording that path is
    unresolvable and a finished encode reads as "never ran".  This directory is
    a bind mount both sides can read, so the curator can resolve the marker.

    Unset or empty = no publish, exactly the previous behaviour.
    """
    raw = (_cfg("ENGRAM_ENCODE_PUBLISH_DIR", "") or "").strip()
    return Path(raw) if raw else None


_HASH_CHUNK = 8 * 1024 * 1024


def _sha256_file(path: Path) -> str:
    """Streamed sha256 of ``path`` (8 MiB chunks; never loads the file whole)."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class PublishedEncode:
    """A publish whose NAS copy was verified: equal size AND equal sha256."""

    path: Path
    size: int
    sha256: str

    def record(self) -> dict[str, Any]:
        return {"path": str(self.path), "size": self.size, "sha256": self.sha256}


def _verified_copy(local: Path, remote: Path, local_size: int, local_hash: str) -> bool:
    """True when ``remote`` matches ``local`` byte-for-byte (size, then sha256)."""
    if remote.stat().st_size != local_size:
        return False
    return _sha256_file(remote) == local_hash


def _publish_encode(dest: Path) -> PublishedEncode | None:
    """Copy a finished encode into the shared publish dir and VERIFY it (SPEC-052).

    Returns a :class:`PublishedEncode` only when the NAS copy has the same size
    and the same sha256 as the local encode.  Anything else (publish dir unset,
    copy error, mismatch) returns None; the caller then keeps the local file and
    records the local path.  A same-size file already on the NAS is NOT trusted
    on size alone: it is hashed, and re-copied when the hash differs.
    """
    publish = _publish_dir()
    if publish is None:
        return None
    try:
        publish.mkdir(parents=True, exist_ok=True)
        target = publish / dest.name
        local_size = dest.stat().st_size
        local_hash = _sha256_file(dest)
        if target.exists() and target.stat().st_size == local_size:
            if _verified_copy(dest, target, local_size, local_hash):
                logger.info(
                    "Encoding hook: publish verified, already present: %s (%d bytes, sha256 %s)",
                    target,
                    local_size,
                    local_hash,
                )
                return PublishedEncode(target, local_size, local_hash)
            logger.warning(
                "Encoding hook: %s on the NAS has the right size but a different sha256; "
                "re-copying",
                target,
            )
        tmp = target.with_name(target.name + ".partial")
        shutil.copyfile(dest, tmp)
        os.replace(tmp, target)
        if not _verified_copy(dest, target, local_size, local_hash):
            logger.error(
                "Encoding hook: published copy %s does NOT match local encode %s "
                "(size/sha256 differ); keeping the local file",
                target,
                dest,
            )
            return None
        logger.info(
            "Encoding hook: published and verified %s (%d bytes, sha256 %s)",
            target,
            local_size,
            local_hash,
        )
        return PublishedEncode(target, local_size, local_hash)
    except (OSError, shutil.Error):
        logger.error(
            "Encoding hook: could not publish %s to %s; keeping the local file",
            dest.name,
            publish,
            exc_info=True,
        )
        try:
            (publish / (dest.name + ".partial")).unlink(missing_ok=True)
        except OSError:
            pass
        return None


# ---------------------------------------------------------------------------
# Verified local deletion (SPEC-052 requirement 3)
# ---------------------------------------------------------------------------

# The library is never Engram's to delete from, whatever the config says.
_FORBIDDEN_DELETE_ROOTS = ("/media/tv", "/media/movies")


def _config_paths() -> tuple[str | None, list[str]]:
    """``(local staging root, library paths)`` from the app config.

    Returns ``(None, [])`` when the config cannot be read; deletion callers
    treat a missing staging root as "only ENGRAM_ENCODE_STAGING is allowed".
    """
    try:
        from app.services.config_service import get_config_sync

        cfg = get_config_sync()
    except Exception:  # noqa: BLE001 - config unavailable means the narrowest roots
        logger.warning("Encoding hook: could not read config for delete guards", exc_info=True)
        return None, []
    libs = [p for p in (cfg.library_tv_path, cfg.library_movies_path) if p]
    return (cfg.staging_path or None), libs


def deletion_roots(
    staging_root: str | os.PathLike[str] | None, library_paths: Iterable[str | None]
) -> tuple[list[Path], list[Path]]:
    """``(allowed, forbidden)`` roots for a local deletion."""
    allowed = [_staging_dir()]
    if staging_root:
        allowed.append(Path(staging_root))
    forbidden = [Path(p) for p in _FORBIDDEN_DELETE_ROOTS]
    forbidden += [Path(p) for p in library_paths if p]
    return allowed, forbidden


def guarded_unlink(path: Path, allowed: Iterable[Path], forbidden: Iterable[Path]) -> bool:
    """Delete ``path`` only when it resolves inside ``allowed`` and outside ``forbidden``.

    An out-of-domain request is a logged ERROR and deletes nothing.  Returns
    True when the file is gone (deleted now or already absent).
    """
    try:
        resolved = Path(path).resolve(strict=False)
    except (OSError, RuntimeError):
        logger.error("Encoding hook: refusing to delete %s: path cannot be resolved", path)
        return False
    if _within(resolved, forbidden) or not _within(resolved, allowed):
        logger.error(
            "Encoding hook: REFUSING out-of-domain deletion of %s (allowed roots: %s; "
            "never inside: %s)",
            resolved,
            [str(r) for r in allowed],
            [str(r) for r in forbidden],
        )
        return False
    try:
        resolved.unlink(missing_ok=True)
        return True
    except OSError:
        logger.error("Encoding hook: could not delete %s", resolved, exc_info=True)
        return False


def _guarded_rmdir_if_empty(path: Path, allowed: list[Path], forbidden: list[Path]) -> None:
    """Remove an emptied directory that is strictly inside an allowed root."""
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return
    if any(resolved == r.resolve(strict=False) for r in allowed):
        return  # never a root itself
    if _within(resolved, forbidden) or not _within(resolved, allowed):
        logger.error("Encoding hook: REFUSING out-of-domain rmdir of %s", resolved)
        return
    try:
        resolved.rmdir()  # only succeeds when empty
        logger.info("Encoding hook: removed emptied folder %s", resolved)
    except OSError:
        pass


def _delete_local_encode(dest: Path, published: PublishedEncode) -> None:
    """Delete the local encode (and its partials) after a VERIFIED publish."""
    staging_root, libs = _config_paths()
    allowed, forbidden = deletion_roots(staging_root, libs)
    # transcode_file's temp is ".<stem>.partial.mkv"; the publish temp shape
    # "<name>.partial" is swept too in case one was left beside the encode.
    partials = [
        dest.parent / f".{dest.stem}.partial.mkv",
        dest.with_name(dest.name + ".partial"),
    ]
    if guarded_unlink(dest, allowed, forbidden):
        logger.info(
            "Encoding hook: deleted local encode %s (%d bytes, sha256 %s) after verified "
            "publish to %s",
            dest,
            published.size,
            published.sha256,
            published.path,
        )
        for partial in partials:
            if partial.exists():
                guarded_unlink(partial, allowed, forbidden)
        _guarded_rmdir_if_empty(dest.parent, allowed, forbidden)


def published_copy_verifies(marker: dict[str, Any]) -> bool:
    """True when the marker's ``published`` record still verifies on the NAS."""
    record = marker.get("published")
    if not isinstance(record, dict):
        return False
    try:
        path = Path(str(record["path"]))
        size = int(record["size"])
        sha = str(record["sha256"])
        return path.is_file() and _verified_copy(path, path, size, sha)
    except (KeyError, TypeError, ValueError, OSError):
        return False


def prune_job_staging(
    job_dir: str | os.PathLike[str],
    *,
    staging_root: str | os.PathLike[str] | None,
    skipped_files: Iterable[str | os.PathLike[str]] = (),
    library_paths: Iterable[str | None] = (),
) -> bool:
    """Delete a job's local raw-rip folder only when EVERY MKV in it is accounted for.

    An MKV is accounted for when (a) its marker's ``published`` record verifies
    byte-for-byte on the NAS, or (b) it is listed in ``skipped_files`` (a
    skipped/unselected title).  A passthrough marker (``av1`` None) has no NAS
    copy, so it blocks, as does any unverified file; the whole folder is kept
    and the blocking file is logged.  Returns True when the folder was pruned.
    """
    job_dir = Path(job_dir)
    allowed, forbidden = deletion_roots(staging_root, library_paths)
    if not staging_root:
        logger.error("Encoding hook: no local staging root configured; not pruning %s", job_dir)
        return False
    local_root = Path(staging_root)
    try:
        resolved_dir = job_dir.resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    if resolved_dir == local_root.resolve(strict=False) or not _within(resolved_dir, [local_root]):
        logger.error(
            "Encoding hook: REFUSING to prune %s: not a job folder inside the local staging "
            "root %s",
            resolved_dir,
            local_root,
        )
        return False
    if _within(resolved_dir, forbidden):
        logger.error("Encoding hook: REFUSING to prune %s: inside the library", resolved_dir)
        return False
    if not resolved_dir.is_dir():
        return False

    skipped = set()
    for raw in skipped_files:
        try:
            skipped.add(Path(raw).resolve(strict=False))
        except (OSError, RuntimeError):
            continue

    mkvs = sorted(p for p in resolved_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".mkv")
    for mkv in mkvs:
        if mkv.resolve(strict=False) in skipped:
            continue
        marker = _read_marker(mkv)
        if marker and marker.get("av1") is None and "size" in marker:
            logger.info(
                "Encoding hook: keeping %s: %s is a passthrough (no NAS copy; principal's "
                "decision)",
                resolved_dir,
                mkv.name,
            )
            return False
        if not published_copy_verifies(marker):
            logger.info(
                "Encoding hook: keeping %s: %s has no verified NAS copy", resolved_dir, mkv.name
            )
            return False

    for mkv in mkvs:
        size = mkv.stat().st_size
        if not guarded_unlink(mkv, allowed, forbidden):
            logger.error("Encoding hook: prune of %s stopped at %s", resolved_dir, mkv)
            return False
        marker = _marker_path(mkv)
        if marker.exists():
            guarded_unlink(marker, allowed, forbidden)
        logger.info("Encoding hook: pruned local rip %s (%d bytes)", mkv, size)
    for sub in sorted(
        (p for p in resolved_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True
    ):
        _guarded_rmdir_if_empty(sub, allowed, forbidden)
    _guarded_rmdir_if_empty(resolved_dir, allowed, forbidden)
    return not resolved_dir.exists()


def _write_marker(
    src: Path,
    dest: Path | None,
    codec_class: str | None = None,
    *,
    forced: bool = False,
    published: PublishedEncode | None = None,
) -> bool:
    """Record that ``src`` has been dealt with.  ``dest`` is None for a passthrough.

    Merges: a fresh ``override`` pin already in the marker is kept, so a
    successful encode does not erase the operator's choice.  A stale pin (the
    source changed since it was set) is dropped here.

    ``published`` (a verified NAS copy) is recorded as ``{"path", "size",
    "sha256"}`` so a later prune can re-verify it.  Returns True when the
    marker was written; a caller must not delete anything on False.
    """
    try:
        with _marker_lock:
            st = src.stat()
            data: dict[str, Any] = {
                "size": st.st_size,
                "mtime": int(st.st_mtime),
                "av1": str(dest) if dest is not None else None,
            }
            if codec_class:
                data["codec_class"] = codec_class
            if forced:
                data["forced"] = True
            if published is not None:
                data["published"] = published.record()
            override = _read_marker(src).get("override")
            if _override_fresh(override, st):
                data["override"] = override
            _store_marker(src, data)
        return True
    except OSError:
        logger.warning("Encoding hook: could not write marker for %s", src)
        return False


def _strip_done(src: Path) -> None:
    """Drop the done record, keeping only the ``override`` pin.  Raises ``OSError``.

    A marker left with nothing in it is deleted.  This is what a retry does
    instead of unlinking the marker, which would delete the pin it is applying.
    """
    with _marker_lock:
        override = _read_marker(src).get("override")
        _store_marker(src, {"override": override} if isinstance(override, dict) else {})


def _store_override(src: Path, codec_class: str) -> dict[str, Any]:
    """Persist a pin for the current revision of ``src``.  Raises ``OSError``."""
    with _marker_lock:
        st = src.stat()
        override = {
            "codec_class": codec_class,
            "set_at": time.time(),
            "size": st.st_size,
            "mtime": int(st.st_mtime),
        }
        data = _read_marker(src)
        data["override"] = override
        _store_marker(src, data)
        return override


# ---------------------------------------------------------------------------
# Forced codec class (operator override)
# ---------------------------------------------------------------------------

# The only classes the API/UI may offer or accept.  ``interlaced`` is decided
# from the source by the classifier's idet probe, and ``hdr`` is unreachable
# for DVD / 1080p Blu-ray (both SDR) and invites a washed-out publish, so
# neither is ever accepted from an operator.  ``codec_classifier.CLASSES``
# keeps all six internally.
OFFERED_CLASSES: tuple[str, ...] = (
    "passthrough",
    "animation",
    "live_action_grainy",
    "live_action_clean",
)
_HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})  # PQ, HLG


def forced_class_problem(codec_class: str | None, probe: dict) -> str | None:
    """Why ``codec_class`` may not be forced on a source with ``probe``; None if it may."""
    if codec_class not in OFFERED_CLASSES:
        return (
            f"Codec class {codec_class!r} cannot be forced; "
            f"choose one of: {', '.join(OFFERED_CLASSES)}"
        )
    if codec_class == "passthrough":
        return None
    video = _video_stream(probe)
    if not video:
        return "Could not probe the source's video stream"
    if str(video.get("codec_name") or "").lower() == "av1":
        return "Source is already AV1; re-encoding would add a second lossy generation"
    if str(video.get("color_transfer") or "").lower() in _HDR_TRANSFERS:
        return "Source is HDR; only passthrough may be forced on it"
    return None


def forced_plan(
    src: Path, codec_class: str, probe: dict | None = None, interlace: dict | None = None
):
    """A ``CodecPlan`` for ``codec_class`` with the source's own properties.

    The class picks codec / CRF / preset.  Resolution and bit depth come from
    ``probe`` (probed from ``src`` when not given).  Deinterlacing comes from
    ``interlace`` -- the classifier's cheap idet probe, run on ``src`` here
    unless given -- so an interlaced source gets ``bwdif`` whichever class was
    forced or pinned.  ``passthrough`` encodes nothing and skips the idet probe.
    Returns None when the classifier module cannot be loaded.  Raises
    ``ValueError`` for a class outside :data:`OFFERED_CLASSES`, and
    :class:`ProbeInterrupted` when the idet probe could not run or was killed.
    """
    if codec_class not in OFFERED_CLASSES:
        raise ValueError(f"codec class {codec_class!r} cannot be forced")
    mod = _load_classifier()
    if mod is None:
        return None
    video = _video_stream(probe if probe is not None else _probe(src))
    facts: dict[str, Any] = {}
    if codec_class != "passthrough":
        if interlace is None:
            try:
                interlace = mod.probe_interlace(str(src))
            except Exception as exc:
                _reraise_if_aborted(mod, exc)
                raise
        facts.update(interlace)
    # The full probe's stream fields win over the interlace probe's copies.
    facts.update({k: video[k] for k in ("width", "height", "pix_fmt") if video.get(k)})
    return mod.forced_class_plan(
        codec_class,
        facts,
        reason=f"forced by operator ({codec_class})",
    )


class ProbeInterrupted(RuntimeError):
    """The classifier could not measure the source: a probe never ran, timed out
    or was killed (``codec_classifier.ProbeAborted``).

    Not a reason to fall back to the fixed settings: that command has no
    deinterlace filter and the class it stands in for was never measured.  The
    hook records a failed row (with Retry) and encodes nothing.
    """


def _reraise_if_aborted(mod, exc: BaseException) -> None:
    """Raise :class:`ProbeInterrupted` from ``exc`` if it is the classifier's ProbeAborted."""
    aborted = getattr(mod, "ProbeAborted", None)
    if isinstance(aborted, type) and isinstance(exc, aborted):
        raise ProbeInterrupted(str(exc)) from exc


def _plan_forced(plan) -> bool:
    return plan is not None and bool((getattr(plan, "evidence", None) or {}).get("forced"))


def encode_destination(src: Path, staging_dir: Path) -> Path:
    """Where ``src``'s encode lands: a per-rip subdirectory of ``staging_dir``.

    ``dest = staging_dir / src.name`` was the old shape and it collided: nothing
    in the path identified the *job*, so two rips whose first track carried the
    same disc label (two "Reef Diary" tracks from one box set, or two discs whose
    episode names match) resolved to the same path and the second
    ``tmp.replace(dest)`` destroyed the first one's output.

    The component is derived from the source's parent directory, which is where
    Engram puts each rip (``.../not identified_<id>/`` or the curator's per-disc
    folder).  That keeps the destination:

    * unique per rip, which is the point;
    * **stable** across a retry and across a process restart — a PID, a temp dir
      or a uuid would orphan the previous output and make resume impossible;
    * still inside ``ENGRAM_ENCODE_STAGING``, so the curator's scan finds it.

    Deterministic on purpose: ``sha1`` here is a name shortener, not a security
    primitive, and the readable stem is kept as a prefix.
    """
    try:
        parent = src.resolve(strict=False).parent
    except (OSError, RuntimeError):  # cannot tell: fall back to the flat shape
        return staging_dir / src.name
    if parent.resolve(strict=False) == staging_dir.resolve(strict=False):
        # A source sitting directly in the staging root has no job component to
        # derive; the in-place guard refuses it, so this path is only a fallback.
        return staging_dir / src.name
    digest = hashlib.sha1(str(parent).encode("utf-8")).hexdigest()[:12]
    stem = _slug(parent.name) or "rip"
    return staging_dir / f"{stem}-{digest}" / src.name


def _slug(text: str, limit: int = 48) -> str:
    """Filesystem-safe, human-readable slug.  Never returns a path separator."""
    cleaned = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in text)
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    return cleaned[:limit].strip("-.")


def _would_encode_in_place(src: Path, staging_dir: Path) -> bool:
    """True when the encode's destination is the source itself.

    ``dest = encode_destination(src, staging_dir)`` and ``tmp.replace(dest)``:
    for a source sitting directly in ``ENGRAM_ENCODE_STAGING`` that overwrites
    the original.  A source in a subdirectory of the staging root is safe — the
    output goes to a *sibling* job directory — so only the root level is refused.
    """
    try:
        dest = encode_destination(src, staging_dir).resolve(strict=False)
        return dest == src.resolve(strict=False)
    except (OSError, RuntimeError):
        return True  # cannot tell: fail closed


def _legacy_video_args(threads: str) -> list[str]:
    """The original fixed-settings video arguments.  Kill-switch / fallback path.

    Deliberately unchanged from the pre-classifier hook (including the absence of
    ``-pix_fmt`` and ``film-grain-denoise``): ``ENGRAM_CODEC_CLASSIFIER=0`` must
    reproduce the old command exactly.
    """
    crf = _cfg("ENGRAM_ENCODE_CRF", "22")
    preset = _cfg("ENGRAM_ENCODE_PRESET", "6")
    return [
        "-c:v",
        "libsvtav1",
        "-crf",
        crf,
        "-preset",
        preset,
        "-svtav1-params",
        f"tune=0:lp={threads}",
    ]


_ENCODER_PROBE_INPUT = ("-f", "lavfi", "-i", "testsrc=size=128x128:rate=24:duration=0.5")
_ENCODER_PROBE_TIMEOUT = 60
# How each encoder wrapper reports an encoder parameter it would not take.  All
# three are *warnings* and ffmpeg still exits 0 and encodes without the
# parameter, which is why a return code can never detect them.  Measured on
# ffmpeg 7.1.5: libsvtav1 (SVT-AV1 2.3.0) "Error parsing option tf-strength: 1.";
# libx265 "Unknown option: bogus." and "Invalid value for aq-mode: banana.".
_REJECTED_PARAM_RE = re.compile(
    r"Error parsing option ([^\s:]+):|Unknown option: ([^\s.]+)\.|Invalid value for ([^\s:]+):"
)
_SVT_VERSION_RE = re.compile(r"SVT-AV1 Encoder Lib (v[\w.+-]+)")
_EXPLODE = ("-err_detect:v", "explode")


def _encoder_probe(
    video_args: tuple[str, ...],
    *,
    loglevel: str,
    probe_input: tuple[str, ...] = _ENCODER_PROBE_INPUT,
) -> subprocess.CompletedProcess:
    """Encode six synthetic frames with ``video_args``.

    Raises :class:`ProbeInterrupted` when the probe could not run, timed out or
    was killed: that says nothing about the encoder, and treating it as a
    rejection would silently degrade the encode to the fixed settings.
    ``probe_input`` lets the hardware check use a frame size a GPU encoder is
    sure to accept (some have a minimum above the 128x128 CPU probe).
    """
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-v",
        loglevel,
        "-y",
        *probe_input,
        *video_args,
        "-frames:v",
        "6",
        "-f",
        "null",
        "-",
    ]
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=_ENCODER_PROBE_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise ProbeInterrupted(f"encoder check timed out after {_ENCODER_PROBE_TIMEOUT}s") from exc
    except (subprocess.SubprocessError, OSError) as exc:
        raise ProbeInterrupted(f"encoder check could not run: {exc}") from exc
    if run.returncode < 0 or run.returncode == _FFMPEG_INTERRUPTED_RC:
        raise ProbeInterrupted(f"encoder check interrupted (ffmpeg exited {run.returncode})")
    return run


@lru_cache(maxsize=32)
def _encoder_accepts(
    video_args: tuple[str, ...], probe_input: tuple[str, ...] = _ENCODER_PROBE_INPUT
) -> bool:
    """True if this ffmpeg/encoder build accepts ``video_args`` on a tiny synthetic clip.

    Encoders differ by build (an older SVT-AV1 may reject newer parameters), and
    a rejected parameter would otherwise surface only after minutes of encoding.
    Cached per process, so it costs well under a second once per distinct command.
    Only a *fatal* rejection shows here; parameters an encoder merely ignores
    are :func:`_rejected_params`'s.  Raises :class:`ProbeInterrupted` (never
    cached) when the check itself was interrupted.
    """
    if probe_input == _ENCODER_PROBE_INPUT:
        # Called exactly as before for every CPU check (tests stub this signature).
        return _encoder_probe(video_args, loglevel="error").returncode == 0
    run = _encoder_probe(video_args, loglevel="error", probe_input=probe_input)
    return run.returncode == 0


@dataclass(frozen=True)
class _EncoderParamCheck:
    rejected: frozenset[str]
    encoder: str  # e.g. "SVT-AV1 v2.3.0", for the log line


@lru_cache(maxsize=32)
def _rejected_params(video_args: tuple[str, ...]) -> _EncoderParamCheck:
    """The encoder-parameter keys in ``video_args`` this host's encoder refuses.

    Read from the encoder's own warnings, so it follows whatever SVT-AV1 /
    x265 is installed: nothing here lists which parameters a version knows, so
    an upgrade that adds one starts emitting it and a downgrade that loses one
    stops, with a WARNING either way.  ``-err_detect:v explode`` is left out of
    this probe so every rejected key is reported in one run rather than the
    first one only.  Cached per command; raises :class:`ProbeInterrupted`
    (never cached) when the check was interrupted.
    """
    args = list(video_args)
    for i in range(len(args) - 1):
        if (args[i], args[i + 1]) == _EXPLODE:
            del args[i : i + 2]
            break
    run = _encoder_probe(tuple(args), loglevel="warning")
    stderr = run.stderr or ""
    rejected = frozenset(
        next(g for g in m.groups() if g) for m in _REJECTED_PARAM_RE.finditer(stderr)
    )
    version = _SVT_VERSION_RE.search(stderr)
    if version:
        encoder = f"SVT-AV1 {version.group(1)}"
    elif "libx265" in video_args:
        encoder = "x265"
    else:
        encoder = "the encoder"
    return _EncoderParamCheck(rejected, encoder)


def _drop_rejected_params(plan, threads: str):
    """``plan`` without the parameters this host's encoder would ignore.

    Only the rejected keys go: the rest of the tuning (and the plan's filters)
    is kept, so one unknown parameter does not cost all the others.
    """
    if plan is None or getattr(plan, "is_passthrough", True):
        return plan
    check = _rejected_params(tuple(plan.video_args(threads)))
    if not check.rejected:
        return plan
    required = plan.svt_required if plan.codec == "av1" else plan.x265_required
    lost = sorted(check.rejected & {k for k, _ in required})
    logger.warning(
        "Encoding hook: %s rejects %s; not emitting %s for class=%s",
        check.encoder,
        ", ".join(sorted(check.rejected)),
        "them" if len(check.rejected) > 1 else "it",
        plan.class_name,
    )
    if lost:
        logger.error(
            "Encoding hook: %s cannot apply required setting(s) %s for class=%s; "
            "the encode runs without them",
            check.encoder,
            ", ".join(lost),
            plan.class_name,
        )
    return plan.without_params(check.rejected)


def _select_video_args(plan, threads: str) -> tuple[list[str], str, object | None]:
    """Choose the video arguments, degrading gracefully.

    First the parameters this host's encoder would silently ignore are dropped
    (:func:`_rejected_params`).  Then, in order: the plan's full parameter set,
    only its essential parameters (drops tuning extras an older encoder fails
    on), then the fixed legacy command.  Returns (args, expected output
    codec_name, plan-or-None).  Raises :class:`ProbeInterrupted` when an
    encoder check was interrupted: that is not a verdict on the encoder.

    The plan's video filters (``bwdif`` on an interlaced source) belong to the
    source, not to the settings, so they survive the fall to the fixed command:
    an encoder rejecting a tuning parameter must not leave combing in.
    """
    if plan is not None:
        plan = _drop_rejected_params(plan, threads)
        for optional in (True, False):
            args = plan.video_args(threads, optional=optional)
            if _encoder_accepts(tuple(args)):
                if not optional:
                    logger.warning(
                        "Encoding hook: encoder rejected tuning extras for class=%s; "
                        "using essential parameters only",
                        plan.class_name,
                    )
                return args, plan.output_codec_name or "av1", plan
        logger.warning(
            "Encoding hook: encoder rejected class=%s settings; using fixed settings",
            plan.class_name,
        )
        filters = list(getattr(plan, "video_filters", None) or [])
        if filters:
            return ["-vf", ",".join(filters), *_legacy_video_args(threads)], "av1", None
    return _legacy_video_args(threads), "av1", None


# ---------------------------------------------------------------------------
# Hardware AV1 (VAAPI)
# ---------------------------------------------------------------------------

DEFAULT_VAAPI_DEVICE = "/dev/dri/renderD128"
VAAPI_ENCODER = "av1_vaapi"
# Default OFF, deliberately (SPEC-ENC-01 asked for "1").  The CRF -> CQP mapping
# below is derived from SVT-AV1's measured behaviour but has not been checked
# against av1_vaapi output on the real GPU; until it is, turning the hardware on
# by default would change encode quality unmeasured.  Flip with the env var.
HWACCEL_DEFAULT = "0"
# The hardware probe encodes 640x480: GPU encoders have minimum frame sizes and
# 128x128 (the CPU probe) is not guaranteed to clear them.
_HW_PROBE_INPUT = ("-f", "lavfi", "-i", "testsrc=size=640x480:rate=24:duration=0.5")
_ENCODERS_LIST_TIMEOUT = 30
_AV1_MAX_QINDEX = 255

# CRF -> VAAPI quality, and why.
#
# av1_vaapi has no CRF.  Its ``-global_quality`` means the AV1 ``base_q_idx``
# (0..255) in CQP mode, but an *ICQ quality factor* in ICQ mode, and with
# ``-rc_mode auto`` the driver decides which.  So the mode is pinned to CQP and
# the factors that derive the I/B quantizers from the P one are passed
# explicitly (they are ffmpeg's own defaults today; pinning them stops the
# mapping drifting if those defaults ever change):
#     IDR q_idx = 0.8 * q,   P q_idx = q,   B q_idx = 1.25 * q + 1.25
#
# What SVT-AV1 does with a CRF, measured with ffmpeg 7.1.5 / SVT-AV1 2.3.0 on a
# 720x480 synthetic clip (``-bsf:v trace_headers``, 96 frames, CRF 22 preset 6):
# the top, non-reference temporal layer (48/96 frames) sits at exactly
# q_idx 88 = 4 * CRF, the AV1 quantizer->qindex table; every reference frame is
# finer (key frame 20, middle layers 23..81, mean over all frames ~77).
#
# So ``4 * CRF`` is SVT's *coarsest* quantizer, not a typical one, and CQP at
# q = 4 * CRF would put every VAAPI P frame at SVT's worst level and its B
# frames worse still (1.25 * 88 + 1.25 = 111).  Instead the coarsest VAAPI
# frame (B) is pinned to SVT's coarsest (4 * CRF):
#     q = floor((4 * CRF - B_QOFFSET) / B_QFACTOR)   (CRF 22 -> 69: I 55, P 69, B 88)
# P frames then land inside SVT's reference-layer range.  Two known gaps, both
# reasons the hardware path is off by default until measured on the GPU: the
# key frame (55 vs SVT's 20) is coarser, and CQP has no adaptive quantization
# (SVT's AQ / variance boost redistribute bits per block).  At a matched
# quantizer, distortion is broadly matched and a hardware encoder's weaker
# decisions cost bits (larger files), which is the safe direction.
#
# SVT's ``-preset`` is a speed/efficiency lever with no av1_vaapi counterpart;
# it is not part of the quality target and is not mapped.
VAAPI_RC_MODE = "CQP"
VAAPI_I_QFACTOR = 0.8
VAAPI_I_QOFFSET = 0.0
VAAPI_B_QFACTOR = 1.25
VAAPI_B_QOFFSET = 1.25

_TIMED_OUT = "Encode timed out"


def hwaccel_enabled() -> bool:
    """``ENGRAM_ENCODE_HWACCEL``: "0" (the default) keeps every encode on the CPU."""
    return _cfg("ENGRAM_ENCODE_HWACCEL", HWACCEL_DEFAULT).strip() != "0"


def vaapi_device() -> str:
    return _cfg("ENGRAM_ENCODE_VAAPI_DEVICE", DEFAULT_VAAPI_DEVICE).strip() or DEFAULT_VAAPI_DEVICE


def vaapi_quality(crf: int) -> int:
    """The CQP ``-global_quality`` (P-frame q_idx) standing in for an SVT-AV1 CRF.

    See the comment block above for the derivation.  Floored, not rounded:
    ffmpeg rounds the derived B q_idx half-up, and with ``round`` here CRF 23
    would give q 73 -> B 93, one step coarser than SVT's 92.  With floor the
    B frame never exceeds ``4 * CRF`` for any CRF.
    """
    q = math.floor((4 * int(crf) - VAAPI_B_QOFFSET) / VAAPI_B_QFACTOR)
    return max(1, min(_AV1_MAX_QINDEX, q))


def _fmt_factor(x: float) -> str:
    return f"{x:g}"


def _vaapi_video_args(plan, *, low_power: bool = False) -> list[str]:
    """The av1_vaapi video arguments for an eligible AV1 ``plan``.

    The plan's own filters (bwdif / IVTC) run first on the CPU, then the frame is
    converted to the hardware surface format at the plan's bit depth (``p010``
    for 10-bit; the spec's fixed ``nv12`` would truncate a 10-bit source) and
    uploaded.  ``-init_hw_device`` / ``-filter_hw_device`` are global options;
    ffmpeg accepts them after the input (checked on 7.1.5), so these arguments
    slot into the same place as the libsvtav1 ones.
    """
    sw_format = "p010" if plan.pix_fmt == "yuv420p10le" else "nv12"
    chain = [*plan.video_filters, f"format={sw_format}", "hwupload"]
    args = [
        "-init_hw_device",
        f"vaapi=va:{vaapi_device()}",
        "-filter_hw_device",
        "va",
        "-vf",
        ",".join(chain),
        "-c:v",
        VAAPI_ENCODER,
    ]
    if low_power:
        args += ["-low_power", "1"]
    args += [
        "-rc_mode",
        VAAPI_RC_MODE,
        "-global_quality",
        str(vaapi_quality(plan.crf)),
        "-i_qfactor",
        _fmt_factor(VAAPI_I_QFACTOR),
        "-i_qoffset",
        _fmt_factor(VAAPI_I_QOFFSET),
        "-b_qfactor",
        _fmt_factor(VAAPI_B_QFACTOR),
        "-b_qoffset",
        _fmt_factor(VAAPI_B_QOFFSET),
    ]
    return args


def _hardware_ineligible(plan) -> str | None:
    """Why ``plan`` cannot go to av1_vaapi without changing what it asks for; None if it can.

    * Fixed settings (kill switch, classifier fault, rejected class settings):
      the proven command stays the proven command.
    * HEVC plans are not AV1.
    * HDR: av1_vaapi exposes no option to write the mastering-display /
      content-light metadata an HDR plan carries.
    * ``film-grain`` > 0: grain synthesis is a libsvtav1 feature; a hardware
      encode would silently drop a *required* parameter.  (``film-grain-denoise=0``
      means "do not denoise", which a hardware encoder honours by not doing it;
      ``tune`` and the variance-boost extras are SVT rate-distortion tuning
      with no VAAPI meaning, like ``-preset``.)
    """
    if plan is None:
        if not classifier_enabled():
            return "codec classifier disabled (ENGRAM_CODEC_CLASSIFIER=0)"
        return "fixed settings (no usable classifier plan)"
    if plan.codec != "av1":
        return f"class={plan.class_name} is {plan.codec}, not av1"
    if plan.hdr:
        return f"class={plan.class_name} is HDR; av1_vaapi cannot write its mastering metadata"
    effective = {
        k: v
        for k, v in list(plan.svt_required) + list(plan.svt_optional)
        if k not in plan.rejected_params
    }
    grain = effective.get("film-grain", "0")
    if str(grain) != "0":
        return (
            f"class={plan.class_name} requires film-grain={grain} synthesis, "
            "which av1_vaapi cannot do"
        )
    if plan.crf is None:
        return f"class={plan.class_name} has no CRF to map"
    return None


_ENCODER_LINE_RE = re.compile(r"^\s*V\S*\s+" + VAAPI_ENCODER + r"\s", re.MULTILINE)


@lru_cache(maxsize=1)
def _vaapi_encoder_listed() -> bool:
    """True if this ffmpeg lists ``av1_vaapi`` in ``ffmpeg -encoders``.  Never raises."""
    try:
        run = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=_ENCODERS_LIST_TIMEOUT,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return run.returncode == 0 and bool(_ENCODER_LINE_RE.search(run.stdout or ""))


def _hardware_video_args(plan) -> tuple[list[str] | None, str]:
    """(av1_vaapi args, "") when the hardware path is usable for ``plan``, else (None, why).

    Never raises: every way the hardware can be unavailable is a reason to stay
    on the CPU, including an interrupted probe (that one is not cached, so the
    next encode asks again).  The normal mode is tried first, then
    ``-low_power 1``: on recent Intel GPUs AV1 is only exposed through the
    low-power (VDEnc) entrypoint.  Each verdict is cached per process.
    """
    if not hwaccel_enabled():
        return None, "ENGRAM_ENCODE_HWACCEL=0"
    why = _hardware_ineligible(plan)
    if why is not None:
        return None, why
    if not _vaapi_encoder_listed():
        return None, f"{VAAPI_ENCODER} is not listed by ffmpeg -encoders"
    device = vaapi_device()
    if not os.path.exists(device):
        return None, f"{device} is not present in the container"
    for low_power in (False, True):
        args = _vaapi_video_args(plan, low_power=low_power)
        try:
            if _encoder_accepts(tuple(args), _HW_PROBE_INPUT):
                return args, ""
        except ProbeInterrupted as exc:
            return None, f"hardware check interrupted: {exc}"
    return None, f"{VAAPI_ENCODER} probe encode failed on {device}"


def _cpu_encoder_name(video_args: list[str]) -> str:
    try:
        return video_args[video_args.index("-c:v") + 1]
    except (ValueError, IndexError):
        return "unknown"


# Encoder chatter that is never the failure.  Only *info* banners: an
# ``Svt[error]:`` / ``x265 [error]:`` line is a genuine encoder fault and must survive.
_STDERR_NOISE = re.compile(
    r"^svt\[(info|warn)\]"
    r"|-{10,}"
    r"|^x265 \[(info|warning)\]"
    r"|options: cpuid="
    r"|frame=.*\bfps=",
    re.IGNORECASE,
)
_STDERR_ERROR = re.compile(
    r"error|invalid|no such file|permission denied|cannot|failed|unable|unknown"
    r"|not found|unrecognized",
    re.IGNORECASE,
)
# fftools/ffmpeg.c exits 255 when it caught SIGINT/SIGTERM (it reports
# "received signal" only at info level, which ``-v error`` hides).
_FFMPEG_INTERRUPTED_RC = 255


def _signal_label(num: int) -> str:
    """Name a POSIX signal number via ``codec_classifier.posix_signal_name``.

    One host-independent table for both modules (Windows' ``signal.Signals``
    has no SIGKILL).  If the classifier cannot load, the bare number is still
    an honest answer.
    """
    mod = _load_classifier()
    return mod.posix_signal_name(num) if mod is not None else str(num)


def _failure_reason(returncode: int | None, stderr: str | None) -> str:
    """Pick the panel's failure reason from ffmpeg's exit status and stderr.

    The *last* stderr line is the wrong choice: when ffmpeg is interrupted the
    tail is SVT-AV1's startup banner, which reads like a codec fault.  Banner
    noise is dropped, the first error-looking line wins, else the first line
    that survived.  A signal death (negative return code) is named as such.
    """
    if returncode is not None and returncode < 0:
        head = f"ffmpeg killed by signal {_signal_label(-returncode)}"
    elif returncode == _FFMPEG_INTERRUPTED_RC:
        head = f"ffmpeg exited {returncode} (interrupted by a signal)"
    else:
        head = f"ffmpeg exited {returncode}"

    lines = [ln.strip() for ln in (stderr or "").splitlines()]
    lines = [ln for ln in lines if ln and not _STDERR_NOISE.search(ln)]
    pick = next((ln for ln in lines if _STDERR_ERROR.search(ln)), lines[0] if lines else "")
    return f"{head}: {pick[:200]}" if pick else head


def _encode_and_verify(
    cmd: list[str],
    src: Path,
    tmp: Path,
    *,
    key: str,
    duration: float | None,
    loop,
    expect_codec: str,
    active,
) -> str | None:
    """Run the encode and verify ``tmp``.

    Returns None when ``tmp`` may be published, otherwise a short human-readable
    failure reason (shown on the panel's failed row).  Called with the encode
    permit held.  On any failure ``tmp`` is removed.
    """
    try:
        run = _run_encode(cmd, key=key, duration=duration, loop=loop)
    except subprocess.TimeoutExpired:
        logger.error("Encoding hook: encode timed out for %s", src.name)
        tmp.unlink(missing_ok=True)
        return _TIMED_OUT

    if run.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        stderr = (run.stderr or "").strip()
        # The log keeps the raw tail; only the panel's reason is cleaned.
        logger.error("Encoding hook: encode failed for %s: %s", src.name, stderr[-500:])
        tmp.unlink(missing_ok=True)
        return _failure_reason(run.returncode, stderr)

    # Verify before publishing: codec must be what was asked for and track counts must match.
    src_probe = _probe(src)
    out_probe = _probe(tmp)
    if _video_codec(out_probe) != expect_codec:
        logger.error("Encoding hook: output is not %s for %s", expect_codec, src.name)
        tmp.unlink(missing_ok=True)
        return f"Output is not {expect_codec}"
    if active is not None:
        out_v, src_v = _video_stream(out_probe), _video_stream(src_probe)
        if out_v.get("pix_fmt") != active.pix_fmt:
            logger.error(
                "Encoding hook: output pix_fmt %s is not %s for %s",
                out_v.get("pix_fmt"),
                active.pix_fmt,
                src.name,
            )
            tmp.unlink(missing_ok=True)
            return f"Output pixel format is not {active.pix_fmt}"
        # An HDR title that loses its transfer tag plays back washed out: refuse the swap.
        if active.hdr and src_v.get("color_transfer") != out_v.get("color_transfer"):
            logger.error(
                "Encoding hook: HDR transfer not preserved for %s (src=%s out=%s)",
                src.name,
                src_v.get("color_transfer"),
                out_v.get("color_transfer"),
            )
            tmp.unlink(missing_ok=True)
            return "HDR transfer not preserved"
    if _track_counts(out_probe) != _track_counts(src_probe):
        logger.error(
            "Encoding hook: track mismatch for %s (src=%s out=%s) — keeping original",
            src.name,
            _track_counts(src_probe),
            _track_counts(out_probe),
        )
        tmp.unlink(missing_ok=True)
        return "Audio/subtitle track count mismatch"
    return None


def transcode_file(src: Path, staging_dir: Path, plan=None, *, loop=None) -> Path | None:
    """Encode ``src`` in ``staging_dir``.  Returns the output path or None.

    With ``plan`` (a ``codec_classifier.CodecPlan``) the codec and settings come
    from the classifier; with ``plan=None`` the fixed legacy settings are used.
    Despite the name, a plan may select HEVC (grainy live action); the output is
    verified against whatever codec was actually requested.

    ``loop`` is the caller's running event loop; with it, progress is published
    over the WebSocket.  None (e.g. a direct call) skips publishing silently.
    """
    threads = _cfg("ENGRAM_ENCODE_THREADS", "4")

    # Never in-place, on every path (classifier, forced, and the kill switch).
    if _would_encode_in_place(src, staging_dir):
        logger.error(
            "Encoding hook: refusing to encode %s in place (destination is the source)", src
        )
        return None

    dest = encode_destination(src, staging_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)

    # Encode to a temp name, then rename, so a partial file is never mistaken
    # for a finished one by the curator's settle check.  The temp file lives in
    # the destination's own job directory, so two concurrent jobs never share a
    # ``.partial`` name either.
    tmp = dest.parent / f".{src.stem}.partial.mkv"

    if plan is None:
        video_args, expect_codec, active = _legacy_video_args(threads), "av1", None
    else:
        try:
            video_args, expect_codec, active = _select_video_args(plan, threads)
        except ProbeInterrupted as exc:
            # Not a verdict on the encoder, so not a reason for the fixed command.
            logger.error("Encoding hook: not encoding %s: %s", src.name, exc)
            _record_failure(
                src,
                dest,
                f"Encoder check interrupted, nothing encoded: {exc}",
                codec_class=plan.class_name,
                forced=_plan_forced(plan),
            )
            return None

    # Hardware AV1 is decided after the CPU arguments, which are therefore
    # already probed and ready if the hardware encode fails (see below).
    hw_args, hw_why = _hardware_video_args(active)
    cpu_encoder = _cpu_encoder_name(video_args)
    if hw_args is not None:
        logger.info("Encoding hook: encoder=%s (hardware) for %s", VAAPI_ENCODER, src.name)
    elif cpu_encoder == "libsvtav1":
        logger.info("Encoding hook: encoder=libsvtav1 (fallback: %s) for %s", hw_why, src.name)
    else:
        logger.info("Encoding hook: encoder=%s (%s) for %s", cpu_encoder, hw_why, src.name)
    # Each attempt: (encoder name, video args).  The CPU one is always last.
    attempts = [(VAAPI_ENCODER, hw_args)] if hw_args is not None else []
    attempts.append((cpu_encoder, video_args))

    def _cmd(args: list[str]) -> list[str]:
        return [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-nostats",
            "-progress",
            "pipe:1",
            "-y",
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-map",
            "0:s?",
            *args,
            "-c:a",
            "copy",
            "-c:s",
            "copy",
            str(tmp),
        ]

    codec_class = active.class_name if active is not None else None
    forced = _plan_forced(active)
    if active is not None:
        logger.info(
            "Encoding hook: encoding %s -> %s (class=%s%s)",
            src.name,
            dest.name,
            active.class_name,
            ", forced" if forced else "",
        )
    else:
        logger.info(
            "Encoding hook: encoding %s -> %s (class=fixed crf=%s preset=%s)",
            src.name,
            dest.name,
            _cfg("ENGRAM_ENCODE_CRF", "22"),
            _cfg("ENGRAM_ENCODE_PRESET", "6"),
        )
    # Duration for progress: probed before the encode and outside the permit
    # (probing never holds one).  The post-encode verification probes are separate.
    duration = _duration_seconds(_probe(src))
    key = str(dest)

    # Permit first, then the subprocess with its own timeout; released before publishing.
    with _encode_slot(src.name):
        # Registered only once the permit is held (a queued file is not encoding)
        # and removed in ``finally`` so a failed or timed-out encode leaves no row.
        entry: dict[str, Any] = {
            "file": src.name,
            "source": str(src),
            "destination_folder": str(dest.parent),
            "percent": 0.0,
            "eta": None,
            "speed": None,
            "codec": expect_codec,
            "codec_class": codec_class,
            "forced": forced,
            "started_at": time.time(),
        }
        with _encoding_lock:
            _ENCODING[key] = entry
        _publish(loop, dict(entry))
        failure: str | None = "Encode did not complete"
        try:
            for i, (encoder, args) in enumerate(attempts):
                failure = _encode_and_verify(
                    _cmd(args),
                    src,
                    tmp,
                    key=key,
                    duration=duration,
                    loop=loop,
                    expect_codec=expect_codec,
                    active=active,
                )
                if failure is None or i == len(attempts) - 1:
                    break
                if failure == _TIMED_OUT:
                    # 24 h already spent; a CPU re-run would hold the slot for another day.
                    break
                # A hardware encode that fails must not cost the encode: the CPU
                # arguments were probed before it started.
                logger.warning(
                    "Encoding hook: %s encode failed for %s (%s); re-encoding with %s",
                    encoder,
                    src.name,
                    failure,
                    attempts[-1][0],
                )
                with _encoding_lock:
                    if key in _ENCODING:
                        _ENCODING[key].update(percent=0.0, eta=None, speed=None)
        finally:
            # Recorded before the terminal publish, so a client that re-fetches
            # GET /api/encoding on ``done`` already sees the failed row.
            if failure is not None:
                _record_failure(src, dest, failure, codec_class=codec_class, forced=forced)
            with _encoding_lock:
                final = _ENCODING.pop(key, entry)
            _publish(loop, dict(final), done=True)
        if failure is not None:
            return None

    tmp.replace(dest)
    with _encoding_lock:
        _forget_failure_locked(str(src))
    logger.info(
        "Encoding hook: %s -> %s (%.1f MB -> %.1f MB)",
        src.name,
        dest.name,
        src.stat().st_size / 1e6,
        dest.stat().st_size / 1e6,
    )
    return dest


def _classify(src: Path, context: dict | None):
    """Return a CodecPlan, or None to use the fixed settings.

    Raises only :class:`ProbeInterrupted`: an unmeasured source is not handed
    to the fixed settings.
    """
    if not classifier_enabled():
        return None
    mod = _load_classifier()
    if mod is None:
        return None
    try:
        # Deinterlacing is the source's (codec_classifier.needs_deinterlace);
        # no setting turns it on or off.
        plan = mod.plan_for_file(str(src), context)
        logger.info("Encoding hook: codec_classifier: %s (%s)", plan.describe(), src.name)
        return plan
    except Exception as exc:  # noqa: BLE001 - fail-open: fixed settings
        _reraise_if_aborted(mod, exc)
        logger.exception("Encoding hook: classifier failed for %s; using fixed settings", src.name)
        return None


def _pinned_class(src: Path) -> str | None:
    """The marker's pinned class when the pin matches this source revision.  Never raises."""
    override = _read_marker(src).get("override")
    if not isinstance(override, dict):
        return None
    try:
        st = src.stat()
    except OSError:
        return None
    if not _override_fresh(override, st):
        logger.info(
            "Encoding hook: ignoring stale codec-class pin for %s (source changed)", src.name
        )
        return None
    cls = override.get("codec_class")
    return cls if isinstance(cls, str) else None


def after_organize(
    final_path: str | None,
    *,
    context: dict | None = None,
    loop=None,
    forced_class: str | None = None,
) -> None:
    """Entry point called once a title has been filed.

    ``context`` is the optional Engram identification context (content_type,
    is_extra, duration_seconds, video_resolution, ...).  The classifier treats it
    as a hint only; media probes win.  ``loop`` is the caller's running event
    loop, captured in async context *before* ``asyncio.to_thread``; it is used
    only to publish encode progress and may be None.  Never raises: a hook failure must not fail
    the job.

    ``forced_class`` (one of :data:`OFFERED_CLASSES`) replaces the classifier's
    decision and takes precedence over a pin stored in the marker; without it a
    fresh pin applies.  Either is ignored under ``ENGRAM_CODEC_CLASSIFIER=0``,
    which keeps the fixed command.  A forced class still probes the source for
    its resolution, and is refused (nothing encoded, no marker) on an AV1 or
    HDR source unless it is ``passthrough``.
    """
    if not is_enabled():
        return
    if not final_path:
        return

    try:
        src = Path(final_path)
        if not src.is_file():
            logger.warning("Encoding hook: filed path is not a file: %s", final_path)
            return
        if src.suffix.lower() != ".mkv":
            return
        if not in_domain(src):
            logger.warning(
                "Encoding hook: refusing to encode %s — outside Engram's domain "
                "(only rips in staging and their encoded output are Engram's)",
                src,
            )
            return
        if _already_done(src):
            logger.info("Encoding hook: already converted, skipping %s", src.name)
            _retry_pending_publish(src)
            return

        staging = _staging_dir()
        if _would_encode_in_place(src, staging):
            logger.error(
                "Encoding hook: refusing to encode %s in place (it is in ENGRAM_ENCODE_STAGING)",
                src,
            )
            return

        cls = forced_class or _pinned_class(src)
        if cls is not None and not classifier_enabled():
            logger.warning(
                "Encoding hook: ignoring forced class=%s for %s: ENGRAM_CODEC_CLASSIFIER=0 "
                "keeps the fixed settings",
                cls,
                src.name,
            )
            cls = None

        forced = cls is not None
        try:
            if forced:
                probe = _probe(src)
                problem = forced_class_problem(cls, probe)
                if problem is not None:
                    logger.error(
                        "Encoding hook: refusing forced class=%s for %s: %s", cls, src.name, problem
                    )
                    return
                plan = forced_plan(src, cls, probe)
                if plan is None:
                    logger.error(
                        "Encoding hook: classifier unavailable; cannot force class=%s for %s",
                        cls,
                        src.name,
                    )
                    return
                logger.info("Encoding hook: codec class forced: %s (%s)", plan.describe(), src.name)
            else:
                plan = _classify(src, context)
        except ProbeInterrupted as exc:
            # Visible, retryable, and nothing encoded: no marker is written, so
            # the next organize pass (or Retry) probes the source again.
            logger.error("Encoding hook: not encoding %s: %s", src.name, exc)
            _record_failure(
                src,
                staging / src.name,
                f"Source probe interrupted, nothing encoded: {exc}",
                codec_class=cls,
                forced=forced,
            )
            return

        if plan is not None and plan.is_passthrough:
            logger.info("Encoding hook: leaving %s untouched (%s)", src.name, plan.reason)
            _write_marker(src, None, plan.class_name, forced=forced)
            return

        dest = transcode_file(src, staging, plan, loop=loop)
        if dest is not None:
            _publish_and_record(src, dest, plan.class_name if plan is not None else None, forced)
    except Exception:  # noqa: BLE001 - fail-open by design
        logger.exception("Encoding hook: unexpected error for %s", final_path)


def _publish_and_record(
    src: Path, dest: Path, codec_class: str | None, forced: bool
) -> PublishedEncode | None:
    """Publish ``dest``, record the marker, and delete the local encode if verified.

    The marker points at the NAS copy only after verification; otherwise it
    keeps the local path and nothing is deleted (the next organize pass or a
    Retry re-attempts the publish, see :func:`_retry_pending_publish`).  The
    marker is written BEFORE the local file is deleted, and a failed marker
    write blocks the deletion.
    """
    published = _publish_encode(dest)
    if published is None:
        if _publish_dir() is not None:
            logger.error(
                "Encoding hook: %s was not verified on the NAS; local encode kept at %s",
                src.name,
                dest,
            )
        _write_marker(src, dest, codec_class, forced=forced)
        return None
    if not _write_marker(src, published.path, codec_class, forced=forced, published=published):
        logger.error(
            "Encoding hook: marker for %s not written; keeping local encode %s", src.name, dest
        )
        return published
    _delete_local_encode(dest, published)
    return published


def _retry_pending_publish(src: Path) -> None:
    """Re-attempt the publish of an encode whose earlier publish failed.

    Only for a done marker that still points at an existing local encode inside
    ``ENGRAM_ENCODE_STAGING`` with no verified ``published`` record, while a
    publish dir is configured.  Never re-encodes.
    """
    if _publish_dir() is None:
        return
    data = _read_marker(src)
    raw = data.get("av1")
    if not raw or isinstance(data.get("published"), dict):
        return
    local = Path(str(raw))
    if not local.is_file() or not _within(local.resolve(strict=False), [_staging_dir()]):
        return
    logger.info("Encoding hook: retrying the unverified publish of %s", local)
    _publish_and_record(src, local, data.get("codec_class"), bool(data.get("forced")))


# ---------------------------------------------------------------------------
# Retry
# ---------------------------------------------------------------------------


class RetryError(Exception):
    """A retry request was refused.  ``status`` is the HTTP code the route answers."""

    status = 400


class RetryNotFound(RetryError):
    """The path is not an existing ``.mkv`` inside the allowed roots."""

    status = 404


class RetryConflict(RetryError):
    """The file is already encoding, a retry for it is queued, or the hook is off."""

    status = 409


class RetryInvalid(RetryError):
    """The request is well-formed but unsafe: a class that may not be forced on
    this source, a class outside :data:`OFFERED_CLASSES`, or a source inside
    ``ENGRAM_ENCODE_STAGING`` (where the encode would overwrite it)."""

    status = 422


# Destination keys of accepted retries that have not finished yet.  A queued
# retry is not in ``_ENCODING`` (that lists permit holders only), so without
# this a double-click would start two encodes of one file.
_RETRY_PENDING: set[str] = set()


DEFAULT_ENCODE_STAGING = "/staging/encode-out"


def _staging_dir() -> Path:
    # Retiring output left under an older default is a manual runbook step
    # (CODEC-CLASSIFIER.md), never something the app does on its own.
    return Path(_cfg("ENGRAM_ENCODE_STAGING", DEFAULT_ENCODE_STAGING))


# Engram's domain: the only places a file may be encoded from.  A rip lands in
# the curator's staging root (``library_tv_path``/``library_movies_path``); an
# encode's output lands under ``ENGRAM_ENCODE_STAGING``.  Nothing else on the NAS is
# Engram's to touch — the library holds files Engram never produced (legacy rips,
# downloads, anime releases), and re-encoding those silently rewrites the
# principal's collection with a different codec and a lossy generation.
_DOMAIN_ROOTS = ("/media/_staging",)


def domain_roots(library_paths: Iterable[str | None] = ()) -> list[Path]:
    """Roots a file must live under for Engram to encode it.

    Deliberately *not* ``/media/tv`` or ``/media/movies``: those are the library,
    which is read-only as far as the hook is concerned.  ``library_paths`` are
    honoured only when they resolve inside :data:`_DOMAIN_ROOTS`, so a
    misconfigured ``library_tv_path` cannot widen the domain back to the library.
    """
    roots: list[Path] = [Path(p) for p in _DOMAIN_ROOTS if Path(p).is_dir()]
    for raw in library_paths:
        if not raw:
            continue
        candidate = Path(raw)
        if candidate.is_dir() and _within(candidate, roots):
            roots.append(candidate)
    staging = _staging_dir()
    if staging.is_dir():
        roots.append(staging)
    return roots


def in_domain(path: str | os.PathLike[str], library_paths: Iterable[str | None] = ()) -> bool:
    """True when ``path`` is a file Engram is allowed to encode."""
    try:
        return _within(Path(path).resolve(strict=False), domain_roots(library_paths))
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def default_retry_roots(library_paths: Iterable[str | None]) -> list[Path]:
    """Roots a retried source may live under.  See :func:`domain_roots`.

    Kept as the name the route calls; the policy it encodes is now "Engram's
    domain only", not "anywhere Jellyfin reads from".
    """
    return domain_roots(library_paths)


def library_scan_roots(library_paths: Iterable[str | None] = ()) -> list[Path]:
    """Roots to *read* when cataloguing what Engram has already encoded.

    Deliberately wider than :func:`domain_roots`, and **read-only**.  The hook
    writes a source's marker next to the source, and the curator then files
    that source (marker and all) into the library — so the durable record of
    every past encode ends up *in the library*, which ``domain_roots``
    correctly refuses to encode from.  Cataloguing therefore needs the library
    roots too, or it would find nothing.

    This must never be used to authorise an encode: re-encode keeps going
    through ``default_retry_roots``/``domain_roots`` and stays staging-only.
    Passing these roots to ``retry_encode`` would re-open the exact hole
    ``domain_roots`` exists to close.
    """
    roots = domain_roots(library_paths)
    for raw in library_paths:
        if not raw:
            continue
        candidate = Path(raw)
        if candidate.is_dir() and not _within(candidate, roots):
            roots.append(candidate)
    return roots


def _within(path: Path, roots: Iterable[Path]) -> bool:
    """True if resolved ``path`` sits inside one of the resolved ``roots``."""
    for root in roots:
        try:
            path.relative_to(Path(root).resolve(strict=False))
            return True
        except (ValueError, OSError):
            continue
    return False


def _run_retry(src: Path, key: str, loop) -> None:
    """Worker-thread body of a retry.  Never raises."""
    try:
        after_organize(str(src), loop=loop)
    except Exception:  # noqa: BLE001 - after_organize is fail-open; belt and braces
        logger.exception("Encoding hook: retry failed for %s", src)
    finally:
        with _encoding_lock:
            _RETRY_PENDING.discard(key)


def _resolve_source(
    path: str | os.PathLike[str], roots: Iterable[str | os.PathLike[str]] | None
) -> Path:
    """Resolve ``path`` to an existing ``.mkv`` inside ``roots`` or raise ``RetryNotFound``.

    ``roots`` None means Engram's domain only (fail closed).
    """
    try:
        src = Path(path).resolve(strict=False)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        raise RetryNotFound(f"Not a file: {path}") from exc
    allowed = [Path(r) for r in roots] if roots is not None else default_retry_roots(())
    if not _within(src, allowed):
        logger.warning("Encoding hook: refusing request outside Engram's domain: %s", src)
        raise RetryNotFound(f"Not a file in Engram's domain: {path}")
    if not src.is_file() or src.suffix.lower() != ".mkv":
        raise RetryNotFound(f"Not an existing .mkv file: {path}")
    return src


def _refuse_in_place(src: Path) -> None:
    if _would_encode_in_place(src, _staging_dir()):
        raise RetryInvalid(
            f"{src.name} is in ENGRAM_ENCODE_STAGING; encoding it would overwrite the source"
        )


def _validate_forced(src: Path, codec_class: str) -> None:
    """Raise ``RetryInvalid`` unless ``codec_class`` may be forced on ``src``.  Probes."""
    if codec_class not in OFFERED_CLASSES:  # before the probe: no ffprobe for junk input
        raise RetryInvalid(forced_class_problem(codec_class, {}))
    problem = forced_class_problem(codec_class, _probe(src))
    if problem is not None:
        raise RetryInvalid(problem)


def retry_encode(
    path: str | os.PathLike[str],
    *,
    loop=None,
    roots: Iterable[str | os.PathLike[str]] | None = None,
    codec_class: str | None = None,
) -> None:
    """Force a re-encode of ``path`` in the background.

    Validates synchronously and raises ``RetryNotFound`` (404),
    ``RetryConflict`` (409) or ``RetryInvalid`` (422) so the route stays thin.
    Once accepted it strips the marker's done record (so ``_already_done`` no
    longer short-circuits) while keeping its ``override`` pin, and runs
    ``after_organize`` on its own daemon thread, returning immediately: an
    encode takes over an hour, and a dedicated thread keeps it off the default
    executor.  The encode is the ordinary ``after_organize`` ->
    ``transcode_file`` path, so it takes the same ``_encode_slot`` permit and
    shows in ``_ENCODING`` like any other; there is no second code path.

    ``codec_class`` (one of :data:`OFFERED_CLASSES`) is persisted as the pin
    before the encode is queued, so the choice is on disk, never only in
    memory: the worker reads it back from the marker.  Refused with 409 under
    ``ENGRAM_CODEC_CLASSIFIER=0``.

    ``roots``: the source must resolve inside one of these.  The route passes
    ``default_retry_roots(library paths)``.  None means the encode staging parent
    only, so a caller that forgets the roots fails closed.

    May run ffprobe (with ``codec_class``); call it off the event loop.
    """
    src = _resolve_source(path, roots)
    if not is_enabled():
        raise RetryConflict("The encoding hook is disabled (ENGRAM_ENCODE_HOOK is not 1)")
    _refuse_in_place(src)
    if codec_class is not None:
        if not classifier_enabled():
            raise RetryConflict(
                "The codec classifier is disabled (ENGRAM_CODEC_CLASSIFIER=0); "
                "a codec class cannot be forced"
            )
        _validate_forced(src, codec_class)

    key = str(encode_destination(src, _staging_dir()))
    with _encoding_lock:
        if key in _ENCODING or key in _RETRY_PENDING:
            raise RetryConflict(f"Already encoding {src.name}")
        _RETRY_PENDING.add(key)
        # Leave the failed list now; a new failure re-adds the row.
        _forget_failure_locked(str(src))

    try:
        with _marker_lock:
            if codec_class is not None:
                _store_override(src, codec_class)
            _strip_done(src)
        threading.Thread(
            target=_run_retry, args=(src, key, loop), name="encode-retry", daemon=True
        ).start()
    except Exception:
        with _encoding_lock:
            _RETRY_PENDING.discard(key)
        raise
    logger.info(
        "Encoding hook: retry queued for %s%s",
        src.name,
        f" (class={codec_class}, forced)" if codec_class else "",
    )


# ---------------------------------------------------------------------------
# Codec-class pin (override)
# ---------------------------------------------------------------------------


def override_status(
    path: str | os.PathLike[str],
    *,
    roots: Iterable[str | os.PathLike[str]] | None = None,
) -> dict[str, Any]:
    """``GET /api/encoding/override`` payload for ``path``.

    Outside the domain this answers ``in_domain: false`` without reading any
    marker.  Inside it, a missing file raises ``RetryNotFound``.  ``override``
    is the stored pin plus ``stale`` (True when the source changed since it
    was set; a stale pin is ignored and dropped by the next encode).
    """
    status: dict[str, Any] = {
        "file": str(path),
        "in_domain": False,
        "done": False,
        "applied_class": None,
        "forced": False,
        "override": None,
        "classifier_enabled": classifier_enabled(),
        "classes": list(OFFERED_CLASSES),
    }
    try:
        _resolve_source(path, roots)
    except RetryNotFound:
        try:
            resolved = Path(path).resolve(strict=False)
            allowed = [Path(r) for r in roots] if roots is not None else default_retry_roots(())
            inside = _within(resolved, allowed)
        except (OSError, ValueError, TypeError, RuntimeError):
            inside = False
        if inside:
            raise  # in the domain but not an existing .mkv
        return status
    src = Path(path).resolve(strict=False)
    status["file"] = str(src)
    status["in_domain"] = True
    data = _read_marker(src)
    done = _already_done(src)
    status["done"] = done
    if done:
        status["applied_class"] = data.get("codec_class")
        status["forced"] = bool(data.get("forced"))
    override = data.get("override")
    if isinstance(override, dict):
        try:
            stale = not _override_fresh(override, src.stat())
        except OSError:
            stale = True
        status["override"] = {
            "codec_class": override.get("codec_class"),
            "set_at": override.get("set_at"),
            "size": override.get("size"),
            "mtime": override.get("mtime"),
            "stale": stale,
        }
    return status


def set_override(
    path: str | os.PathLike[str],
    codec_class: str,
    *,
    roots: Iterable[str | os.PathLike[str]] | None = None,
) -> dict[str, Any]:
    """Pin ``codec_class`` for ``path``.  Records only: never starts an encode (D2).

    The pin applies to the next encode of this source revision (a retry, or
    the first ``after_organize`` if the file has not been encoded yet).
    Raises ``RetryNotFound`` (404) or ``RetryInvalid`` (422).  Probes the source.
    """
    src = _resolve_source(path, roots)
    _refuse_in_place(src)
    _validate_forced(src, codec_class)
    _store_override(src, codec_class)
    logger.info("Encoding hook: codec class pinned: class=%s for %s", codec_class, src.name)
    return override_status(src, roots=roots)


def clear_override(
    path: str | os.PathLike[str],
    *,
    roots: Iterable[str | os.PathLike[str]] | None = None,
) -> bool:
    """Remove the pin for ``path``; the classifier decides again.  Returns whether one existed.

    A marker that held nothing but the pin is deleted.  Raises ``RetryNotFound``
    (404) outside the domain.
    """
    src = _resolve_source(path, roots)
    with _marker_lock:
        data = _read_marker(src)
        if "override" not in data:
            return False
        data.pop("override")
        _store_marker(src, data)
    logger.info("Encoding hook: codec class pin cleared for %s", src.name)
    return True
