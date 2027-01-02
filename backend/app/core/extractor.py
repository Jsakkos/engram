"""Extractor - MakeMKV CLI Wrapper.

Handles disc scanning and extraction using makemkvcon.
"""

import asyncio
import concurrent.futures
import contextlib
import hashlib
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.core.analyst import TitleInfo
from app.core.disc_source import NOSCAN, DiscSource, SourceKind
from app.core.errors import MakeMKVLicenseError, MakeMKVScanCrashError, MakeMKVScanFailedError
from app.core.languages import normalize_language
from app.core.makemkv_command import makemkvcon_argv, source_paths
from app.core.media_formats import describe_staging_contents, glob_media, is_hidden_file
from app.core.playlist_obfuscation import MAIN_FEATURE_COMMENT
from app.core.security import sanitize_log_value

logger = logging.getLogger(__name__)

# Matches a robot-mode MSG line announcing a created .mkv file, e.g. ... "Show_t00.mkv" ...
_CREATED_MKV_PATTERN = re.compile(r'["\']([^"\']+\.mkv)["\']')

# Single source of truth for the user-facing stall reason, shared by the watchdog
# callback and the job_manager fallback so the live update and History agree.
STALL_FAILURE_REASON = "Ripping stalled — no progress; the disc may be dirty or damaged."

# MakeMKV emits MSG:3032 when the drive's region setting does not match the
# inserted disc. It retries internally ("trying to work around...") and can hang
# there indefinitely, so the rip reads as a generic stall. Detecting the code
# lets us name the real cause instead of blaming the disc.
REGION_MISMATCH_FAILURE_REASON = (
    "Ripping stalled: the drive's region setting does not match this disc's "
    "region, so MakeMKV could not open the disc. Set the drive's region to match "
    "the disc, or use a region-free drive."
)

LICENSE_KEY_EXPIRED_MESSAGE = (
    "MakeMKV's key has expired, so it will not open discs. Copy the current beta key "
    "from the MakeMKV forum into Settings, or enter a purchased key."
)
LICENSE_VERSION_EXPIRED_MESSAGE = (
    "This MakeMKV version is too old and has expired, so it will not open discs. "
    "Update MakeMKV to the latest version, then try again."
)

# The ONLY place licence failures are recognized. makemkvcon reports both as an
# MSG line whose first quoted field is the human text (see _MSG_TEXT_RE), but the
# numeric code is shared with unrelated messages, so we match the English text.
# Reconstructed from forum reports (#714): "Evaluation period has expired. Please
# purchase the license key..." (expired key/trial) and "This application version is
# too old. Please download the latest version..." (expired beta build).
_LICENSE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"evaluation period has expired|key (?:has )?expired", re.I),
        LICENSE_KEY_EXPIRED_MESSAGE,
    ),
    (
        re.compile(r"application version is too old|version is too old", re.I),
        LICENSE_VERSION_EXPIRED_MESSAGE,
    ),
)

# Consecutive stable-size polls required before declaring in-flight title completion.
# Each poll is ~3 s apart, so STABLE_CHECKS_REQUIRED=3 means ~9 s of write-silence.
# Post-process force checks bypass this requirement (process exit guarantees write done).
STABLE_CHECKS_REQUIRED = 3

# Consecutive stalled commands, with nothing written by any of them, after which
# a rip gives up instead of re-opening the disc once per remaining title. A disc
# that has failed this many times in a row at disc-open is not going to succeed
# on the next title, and each retry costs a full ripping_stall_timeout.
# Abandoning is safe because every skipped title still routes to REVIEW as
# re-rippable (see route_rip_failure_to_review).
ZERO_OUTPUT_STALL_LIMIT = 2

# Seconds between stall-watchdog polls. A module constant so tests can shorten it;
# production behaviour is unchanged at 5 s.
STALL_POLL_INTERVAL = 5.0

# Seconds between output-directory polls in the rip reader loop. A module
# constant so tests can shorten it; production behaviour is unchanged at 3 s.
FS_POLL_INTERVAL = 3.0


def _as_source(source: DiscSource | str) -> DiscSource:
    """Coerce a source argument into a DiscSource.

    Call sites still pass a bare ``job.drive_id`` string, so every entry point
    that takes a source accepts either form and normalizes here.
    """
    return source if isinstance(source, DiscSource) else DiscSource.parse(source)


def _to_source_spec(source: DiscSource | str) -> str:
    """Normalize a source into the argument makemkvcon accepts.

    Accepts a DiscSource, a bare drive identifier, or an already-schemed spec,
    so existing call sites that pass ``job.drive_id`` keep working unchanged.

    Raises:
        ValueError: if *source* is a string that is not a recognized scheme
            (``dev:``, ``disc:``, ``file:``, ``iso:``) and not a bare drive
            identifier either.
    """
    return _as_source(source).makemkv_arg


def _is_stalled(now: float, last_progress: float, timeout: float) -> bool:
    """Whether a rip is stalled: no progress for `timeout` seconds.

    "Progress" is any liveness signal — output-file growth OR MakeMKV stdout
    activity — recorded in ``last_progress``. A tiny track that has finished
    writing but is still emitting progress lines is therefore NOT stalled.
    """
    return (now - last_progress) >= timeout


def _should_abandon_zero_output_rip(stall_count: int, completed_outputs: int) -> bool:
    """Whether to stop issuing rip commands because the disc is unreadable.

    True only when this invocation has stalled ``ZERO_OUTPUT_STALL_LIMIT`` times
    **and** produced no completed output at all. Requiring zero output is what
    keeps the "one bad title, rest of the disc fine" case working: as soon as a
    single file lands, the rip is partially succeeding and every remaining title
    is still worth attempting.
    """
    if completed_outputs > 0:
        return False
    return stall_count >= ZERO_OUTPUT_STALL_LIMIT


def _extract_created_mkv(line: str, output_dir: Path) -> Path | None:
    """Extract the created .mkv path from a MakeMKV output line, if present."""
    if ".mkv" not in line or "created" not in line:
        return None
    match = _CREATED_MKV_PATTERN.search(line)
    if not match:
        return None
    return output_dir / Path(match.group(1)).name


def _is_region_mismatch(line: str) -> bool:
    """Whether *line* is MakeMKV's MSG:3032 region-mismatch warning.

    Robot mode emits ``MSG:3032,0,2,"Region setting of drive ..."``. The trailing
    comma in the prefix keeps this from matching unrelated codes that merely
    contain the digits (e.g. ``MSG:13032``).
    """
    return line.startswith("MSG:3032,")


def title_index_from_filename(name: str) -> int | None:
    """Parse MakeMKV's disc-native title number out of an output filename, or None.

    MakeMKV names each output ``{label}_t{NN}.mkv`` (or ``title_NN.mkv``) where
    ``NN`` is MakeMKV's own disc-native title number. This is USUALLY the same
    as the scan-order ``DiscTitle.title_index``, but not guaranteed — some
    discs number titles starting at 1 (no "t00") or with gaps (issue #517).
    Callers that need to map a ripped filename back to a specific
    ``DiscTitle`` row should prefer matching against ``DiscTitle.output_index``
    (the native number recorded at scan time), falling back to ``title_index``
    only for legacy rows without it — see
    ``app.services.ripping_helpers.expected_native_index``, which most
    resolution sites call directly. ``finalization_coordinator._resolve_source_file``
    applies the same precedence inline (it works over a DB-free dict snapshot,
    not a title object, so it can't call the helper directly).

    ``_files_to_ignore`` is the one real gap: it has no DB access to consult
    ``output_index``, so on an offset-numbered disc it can disagree with
    ``resolve_title_from_filename`` whenever ``rip_titles`` is called with a
    real subset of titles — the manual single-track re-rip path
    (``job_manager.rerip_titles``), and also the automatic one-pass-stalled
    fallback that re-rips individually-missing titles after a failed 'all'
    pass. In practice this is bounded: a stale sibling file typically earns
    ``TitleCompletionDetector``'s deletion-protection within
    ``STABLE_CHECKS_REQUIRED`` polls (~9s), well inside the default stall
    timeout, so the risk is redundant reprocessing rather than data loss. This
    is a documented, narrow gap (see issue #517's fix plan, Follow-up
    section), not an oversight.

    The suffix is optional. MakeMKV builds the name from a user-editable
    template (default ``{NAME1}{-:CMNT1}{-:DT}{title:+DFLT}{_t:N2}``), so a
    title can be written as ``B1.mkv`` with no number at all (#958), or as a
    bare ``t00.mkv`` when the disc has no name. Only ``_tNN`` or a whole-name
    ``tNN`` counts: a ``t`` followed by digits inside a word (``Part1.mkv``) is
    not MakeMKV's numbering. A name without a number is recognised by its exact
    suggested filename instead (``ripping_helpers.title_owns_output``).
    """
    m = re.search(r"(?:^|_)t(\d+)\.mkv$", name, re.IGNORECASE)
    if not m:
        m = re.search(r"title[_]?(\d+)\.mkv$", name, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _files_to_ignore(
    output_dir: Path,
    title_indices: list[int] | None,
    own_names: set[str] | None = None,
) -> set[str]:
    """``*.mkv`` files already in *output_dir* that this rip must not touch.

    A single-title re-rip writes into a staging dir that still holds the disc's
    other, already-finished titles. A fresh ``TitleCompletionDetector`` has no
    memory of those files, so without this it would (a) re-report them as freshly
    "completed" — mis-attributing them to the title being re-ripped — and (b) on
    a stall, delete them as "incomplete", wiping good episodes. Return the
    pre-existing files that belong to a title we are *not* (re-)ripping.

    A leftover partial of a title we ARE ripping is deliberately excluded (it
    will be overwritten and re-detected normally). When ``title_indices`` is
    falsy (None for a full ``rip all``, or an empty list) nothing is ignored —
    the dir is fresh.

    ``own_names`` are the exact filenames the titles being ripped will be
    written as (their scan-time suggested names). A name in it is never
    ignored, which is the only way to recognise a title MakeMKV writes without
    a ``_tNN`` suffix (``B1.mkv``, #958): without it such a title's leftover
    stub would be ignored and its fresh rip never reported complete.
    """
    if not title_indices:  # None → full "rip all"; [] → same (no titles to re-rip)
        return set()
    ripping = set(title_indices)
    own = {n.casefold() for n in own_names or ()}
    ignore: set[str] = set()
    for p in glob_media(output_dir, "*.mkv"):
        if p.name.casefold() in own:
            continue
        idx = title_index_from_filename(p.name)
        if idx is None or idx not in ripping:
            ignore.add(p.name)
    return ignore


# MakeMKV's own default for ``--minlength``: titles shorter than this many seconds
# are hidden from a scan and never ripped. Configurable as
# ``AppConfig.makemkv_min_title_length`` (#771) for discs whose specials run short.
DEFAULT_MIN_TITLE_LENGTH = 120


def _minlength_flag(min_length: int) -> str:
    """The ``--minlength`` switch. Every scan, rip and backup carries the same one:
    MakeMKV numbers titles AFTER this filter, so a scan and a rip run with different
    minimums would disagree about which title index is which."""
    return f"--minlength={int(min_length)}"


# "Saving N titles into directory X". With a profile in use MakeMKV prints MSG:5015
# ("... using profile P from file F") instead (checked against makemkvcon 1.18.3).
_SAVING_WITHOUT_PROFILE = "MSG:5014,"


def _profile_flag(profile_path: str) -> str | None:
    """The ``--profile`` switch for a custom ``.mmcp.xml`` profile (#993)."""
    cleaned = profile_path.strip()
    return f"--profile={cleaned}" if cleaned else None


def _usable_profile(makemkv_path: str, profile_path: str) -> tuple[str, str | None]:
    """``(profile to pass, why the configured one can't be)``; either may be empty.

    makemkvcon ignores a ``--profile`` file it can't open: it exits 0 and applies
    its own track selection without a word. So a profile that was moved, deleted or
    imported from another machine is left out here, where the reason can be given.
    One the MakeMKV Flatpak can't be granted is left out too: as a grant it would
    make ``makemkvcon_argv`` raise, which would fail every scan and rip.
    """
    cleaned = profile_path.strip()
    if not cleaned:
        return "", None
    if not os.path.isfile(cleaned):
        return "", f"Profile file not found: {cleaned}"
    try:
        makemkvcon_argv(makemkv_path, [cleaned])
    except ValueError as e:
        return "", str(e)
    return cleaned, None


def _build_rip_commands(
    makemkv_path: str,
    drive_spec: str,
    output_dir: str,
    title_indices: list[int] | None,
    *,
    min_length: int = DEFAULT_MIN_TITLE_LENGTH,
    profile_path: str = "",
) -> list[tuple[int | None, list[str]]]:
    """Build ``(title_index, argv)`` rip commands.

    ``title_index`` is None for the single full-disc "all" pass (which rips
    every title in one MakeMKV invocation and cannot drop an individual title);
    otherwise each command carries the specific title index so the rip loop can
    consult the live skip-set before starting it.
    """
    cleaned_profile = profile_path.strip()
    grants = [*source_paths(drive_spec), output_dir]
    if cleaned_profile:
        grants.append(cleaned_profile)
    base = [
        *makemkvcon_argv(makemkv_path, grants),
        "-r",
        NOSCAN,
        _minlength_flag(min_length),
    ]
    if profile_flag := _profile_flag(cleaned_profile):
        base.append(profile_flag)
    base.extend(["--progress=-same", "mkv", drive_spec])
    if not title_indices:
        return [(None, [*base, "all", output_dir])]
    return [(idx, [*base, str(idx), output_dir]) for idx in title_indices]


def _build_scan_command(
    makemkv_path: str,
    source_spec: str,
    *,
    min_length: int = DEFAULT_MIN_TITLE_LENGTH,
    profile_path: str = "",
) -> list[str]:
    """Build the argv for a robot-mode disc scan.

    ``--progress=-same`` is what makes a working scan distinguishable from a hung
    one: without it ``info`` prints only MSG lines, which can be minutes apart.
    """
    cleaned_profile = profile_path.strip()
    grants = list(source_paths(source_spec))
    if cleaned_profile:
        grants.append(cleaned_profile)
    cmd = [
        *makemkvcon_argv(makemkv_path, grants),
        "-r",
        NOSCAN,
        _minlength_flag(min_length),
    ]
    if profile_flag := _profile_flag(cleaned_profile):
        cmd.append(profile_flag)
    cmd.extend(["--progress=-same", "info", source_spec])
    return cmd


# PRGV:current,total,max is MakeMKV's global progress line. `current` is the
# current operation's bar and `total` the overall one, both on the same `max`
# scale (a fixed 65536 in practice): see the rip reader loop, which reads these
# lines for liveness only and deliberately derives no per-title progress from
# them.
_PRGV_RE = re.compile(r"^PRGV:(\d+),(\d+),(\d+)")

# MSG:code,flags,count,"message","format","param0",...: the already-formatted
# human message is the FIRST quoted field, not the format string after it.
_MSG_TEXT_RE = re.compile(r'^MSG:\d+,\d+,\d+,"([^"]*)"')


def _build_backup_command(
    makemkv_path: str,
    source_spec: str,
    dest: str,
    *,
    min_length: int = DEFAULT_MIN_TITLE_LENGTH,
) -> list[str]:
    """Build the argv for a full decrypted disc backup.

    ``makemkvcon backup`` accepts only a ``disc:N`` source, never ``dev:`` and
    never ``file:``. Rejecting anything else here turns a 40-minute mystery into
    an immediate, named fallback.
    """
    if not source_spec.startswith("disc:"):
        raise ValueError(
            f"makemkvcon backup requires a disc:N source, got {source_spec!r}. "
            f"Resolve it with disc_source.resolve_disc_index() first."
        )
    return [
        # makemkvcon creates ``dest`` itself, so the grant is its parent folder.
        *makemkvcon_argv(makemkv_path, [str(Path(dest).parent)]),
        "-r",
        NOSCAN,
        # A backup copies the whole disc regardless. The flag rides along for
        # consistency: what must match the scan is the later extract from the
        # backup, which goes through _build_rip_commands with the same value.
        _minlength_flag(min_length),
        "--progress=-same",
        "--decrypt",
        "backup",
        source_spec,
        dest,
    ]


def _parse_backup_progress(line: str) -> float | None:
    """Percentage from a PRGV line, or None if the line carries no progress.

    Reads ``total/max``, the overall bar. ``current/max`` is the current
    sub-operation and would sawtooth back to 0 repeatedly across one backup.
    """
    m = _PRGV_RE.match(line.strip())
    if not m:
        return None
    _current, total, maximum = (int(g) for g in m.groups())
    if maximum <= 0:
        return None
    return min(100.0, total / maximum * 100.0)


# Windows reports a process killed by an unhandled exception through its exit
# code, as the NTSTATUS value (0xC0000005 arrives as 3221225477). Only the
# system-facility error range counts: exit(-1) arrives as 0xFFFFFFFF, which also
# has the top bits set but is an ordinary error exit.
_NTSTATUS_CRASH_RANGE = range(0xC0000000, 0xC1000000)
# STATUS_CONTROL_C_EXIT: the process was interrupted, it did not crash.
_NTSTATUS_NOT_CRASHES = frozenset({0xC000013A})
# POSIX signals that mean the process faulted. SIGTERM/SIGKILL/SIGINT are a stop
# (Engram's own cancel, the OOM killer, a user), not a MakeMKV bug. Names are
# looked up so platforms lacking one (Windows has no SIGBUS) simply skip it.
_CRASH_SIGNAL_NAMES = ("SIGSEGV", "SIGABRT", "SIGBUS", "SIGILL", "SIGFPE")
_NTSTATUS_NAMES = {
    0xC0000005: "access violation",
    0xC000001D: "illegal instruction",
    0xC00000FD: "stack overflow",
    0xC0000374: "heap corruption",
}

# MSG:1005 is makemkvcon's start line: "MakeMKV v2.0.0 win(x64-release) started".
_VERSION_RE = re.compile(r'^MSG:1005,[^"]*"MakeMKV v(\d+(?:\.\d+)+)', re.MULTILINE)

# makemkvcon 2.0.0 crashes opening backup folders and ISOs, in the GUI and on the
# command line, on Windows, macOS and Linux, while 1.18.4 opens the same backups
# (MakeMKV forum, "MakeMKV fatal error when opening a BD backup it created",
# Nov 2026; no fixed release yet). The hint is limited to exactly that version
# because it is the only one with evidence behind it: a later 2.0.x may fix it.
_BACKUP_CRASH_VERSIONS = frozenset({"2.0.0"})


def _crash_signal_name(signum: int) -> str | None:
    import signal

    for name in _CRASH_SIGNAL_NAMES:
        if getattr(signal, name, None) == signum:
            return name
    return None


def describe_crash_exit(returncode: int) -> str | None:
    """Name an exit code that means the process crashed, or None for an ordinary exit.

    Handles the Windows NTSTATUS form (unsigned, or the signed int32 some APIs
    surface), the POSIX death-by-signal form subprocess reports as ``-signum``,
    and the ``128 + signum`` form a wrapper script re-exits with. Only faults
    count: an interrupt or a kill is a stop, not a crash.
    """
    code = returncode + 2**32 if -(2**31) <= returncode < -255 else returncode
    if code in _NTSTATUS_CRASH_RANGE and code not in _NTSTATUS_NOT_CRASHES:
        name = _NTSTATUS_NAMES.get(code)
        hex_code = f"0x{code:08X}"
        return f"{name}, {hex_code}" if name else f"Windows exception {hex_code}"
    if code < 0:
        signum = -code
    elif 128 < code < 160:
        signum = code - 128
    else:
        return None
    name = _crash_signal_name(signum)
    return f"killed by signal {signum} ({name})" if name else None


def makemkv_version_from_output(output: str) -> str | None:
    """The MakeMKV version from a robot-mode start line, e.g. ``"2.0.0"``."""
    match = _VERSION_RE.search(output or "")
    return match.group(1) if match else None


def _scan_crash_message(source: DiscSource, crash: str, version: str | None) -> str:
    """A user-facing error for a makemkvcon crash during a scan."""
    message = f"MakeMKV crashed while scanning {source.spec} ({crash})."
    if not source.is_physical and version in _BACKUP_CRASH_VERSIONS:
        message += (
            f" MakeMKV {version} has been reported to crash when opening disc backups"
            " and ISOs, while MakeMKV 1.18.4 opens them. Install 1.18.4 and retry"
            " the import."
        )
    else:
        message += " The raw MakeMKV output is in this job's diagnostics bundle (scan.log)."
    return message


SCAN_LOG_HINT = "The raw MakeMKV output is in this job's diagnostics bundle (scan.log)."


def _scan_failure_message(source: DiscSource, returncode: int, stdout: str, stderr: str) -> str:
    """A user-facing error for a scan makemkvcon ended with an ordinary error exit."""
    lines = (stdout or "").splitlines() + (stderr or "").splitlines()
    tail = makemkv_message_tail(lines)
    message = f"MakeMKV could not read {source.spec} (exit code {returncode})"
    message += (": " + " ".join(t.rstrip(".") + "." for t in tail)) if tail else "."
    return f"{message} {SCAN_LOG_HINT}"


# "This disc requires Java runtime (JRE), but none was found."
_JAVA_MISSING_RE = re.compile(r"^MSG:3345,", re.MULTILINE)


def _format_scan_log(cmd: list[str], returncode: int, stdout: str, stderr: str) -> str:
    """The scan.log body for a scan that failed: the argv, exit code, then the output."""
    header = [f"# argv: {' '.join(cmd)}", f"# exit code: {returncode}"]
    crash = describe_crash_exit(returncode)
    if crash:
        header.append(f"# crash: {crash}")
    parts = ["\n".join(header), stdout or ""]
    if stderr:
        parts.append("# stderr:\n" + stderr)
    return "\n".join(parts)


# Overall limit on one scan, however busy it looks: a drive retrying bad sectors can
# keep MakeMKV reporting progress for hours. Ordinary scans take well under a minute.
SCAN_MAX_SECONDS = 3600.0
# How often a running scan is checked against its limits and for a cancel.
SCAN_POLL_SECONDS = 1.0
# How long to wait for the rest of the output once MakeMKV has exited.
SCAN_DRAIN_SECONDS = 30.0

# Progress lines: the overall task, the current step, and the bars (see _PRGV_RE).
_PROGRESS_PREFIXES = ("PRGT:", "PRGC:", "PRGV:")
_PROGRESS_STEP_RE = re.compile(r'^PRGC:\d+,\d+,"([^"]*)"')


class _ScanOutput:
    """What a running scan has printed so far, and when it last got anywhere.

    Fed by the pipe-reader threads and read by the thread enforcing the limits.
    Each field has a single writer, so no lock is needed.
    """

    def __init__(self, on_progress: Callable[[], None]) -> None:
        self._on_progress = on_progress
        self.started = self.last_progress = time.monotonic()
        # (seconds into the scan, line), without the PRGV bars: there can be
        # thousands, and only the latest says anything.
        self.timeline: list[tuple[float, str]] = []
        self.stderr: list[str] = []
        self.step: str | None = None
        self.last_bar: str | None = None

    def read_stdout(self, pipe) -> None:
        for line in pipe:
            now = time.monotonic()
            if line.startswith("PRGV:"):
                if line == self.last_bar:
                    continue  # a bar repeated at the same value is not progress
                self.last_bar = line
            else:
                self.timeline.append((now - self.started, line))
                if m := _PROGRESS_STEP_RE.match(line):
                    self.step = m.group(1)
            self.last_progress = now
            self._on_progress()

    def read_stderr(self, pipe) -> None:
        for line in pipe:
            self.stderr.append(line)

    def stdout(self) -> str:
        """The output as a scan without progress reporting prints it.

        scan.log is submitted to TheDiscDB, so progress lines must not reach it.
        """
        return "".join(ln for _, ln in self.timeline if not ln.startswith(_PROGRESS_PREFIXES))


def _describe_seconds(seconds: float) -> str:
    """``"10 minutes"`` for whole minutes, else ``"90 seconds"``."""
    value, unit = (seconds / 60, "minute") if seconds >= 60 else (seconds, "second")
    if value != int(value):
        value, unit = seconds, "second"
    return f"{value:.0f} {unit}" + ("" if round(value) == 1 else "s")


def _scan_timeout_message(
    source_spec: str, limit: float, step: str | None, *, stalled: bool
) -> str:
    """A user-facing error for a scan Engram stopped. States only what was observed:
    the reason a scan is slow is not known here."""
    if stalled:
        what = f"MakeMKV reported no progress for {_describe_seconds(limit)}"
    else:
        what = f"MakeMKV was still working but had not finished after {_describe_seconds(limit)}"
    where = f' (last step: "{step}")' if step else ""
    return f"Disc scan of {source_spec} stopped: {what}{where}. {SCAN_LOG_HINT}"


def _format_scan_timeout_log(cmd: list[str], output: _ScanOutput, reason: str) -> str:
    """The scan.log body for a scan Engram stopped: why, then the timed output."""
    now = time.monotonic()
    header = [
        f"# argv: {' '.join(cmd)}",
        f"# {reason}",
        f"# ran for: {now - output.started:.1f}s",
        f"# since last progress: {now - output.last_progress:.1f}s",
        f"# last progress: {(output.last_bar or 'none').strip()}",
        "# each line below starts with the seconds since the scan began",
    ]
    body = "".join(f"[{at:8.1f}] {line.rstrip()}\n" for at, line in list(output.timeline))
    text = "\n".join(header) + "\n" + body
    if output.stderr:
        text += "# stderr:\n" + "".join(output.stderr)
    return text


def detect_license_failure(*outputs: str) -> str | None:
    """A user-facing licence error if *output* has a MakeMKV licence MSG line, else None.

    Only MSG lines count, so disc-supplied text (TINFO/CINFO) cannot trigger it.
    """
    for line in (ln for out in outputs for ln in out.splitlines()):
        m = _MSG_TEXT_RE.match(line.strip())
        if not m:
            continue
        for pattern, message in _LICENSE_PATTERNS:
            if pattern.search(m.group(1)):
                return message
    return None


def _last_msg_text(output: str) -> str | None:
    """The text of the last MSG line in MakeMKV output, for error reporting."""
    last = None
    for line in output.splitlines():
        m = _MSG_TEXT_RE.match(line.strip())
        if m:
            last = m.group(1)
    return last


# "Backup done but %1 files failed hash check": files that could not be read, or that
# do not match the disc's own hashes. MakeMKV still exits 0, so only this message tells.
_BACKUP_INCOMPLETE_CODE = "5079"
# "Failed to save title <file on the disc> to file <path>".
_BACKUP_UNSAVED_FILE_RE = re.compile(r'^MSG:5003,\d+,\d+,"[^"]*","[^"]*","([^"]*)"', re.MULTILINE)
# How many unsaved files the failure names.
_BACKUP_UNSAVED_FILES_SHOWN = 3


def _incomplete_backup_reason(output: str) -> str | None:
    """MakeMKV's report that files of a backup are missing or damaged, or None."""
    text = None
    for line in output.splitlines():
        if line.startswith(f"MSG:{_BACKUP_INCOMPLETE_CODE},"):
            text = _last_msg_text(line) or "Backup done but some files failed hash check"
    if text is None:
        return None
    unsaved = list(dict.fromkeys(_BACKUP_UNSAVED_FILE_RE.findall(output)))
    if not unsaved:
        return text
    shown = ", ".join(unsaved[:_BACKUP_UNSAVED_FILES_SHOWN])
    more = len(unsaved) - _BACKUP_UNSAVED_FILES_SHOWN
    return f"{text} (not copied: {shown}{f' and {more} more' if more > 0 else ''})"


# Robot-mode line prefixes. Anything else in a rip's output is plain text, which
# (with stderr merged into stdout) is where a crash or library error lands.
_ROBOT_PREFIXES = (
    "MSG:",
    "PRGV:",
    "PRGC:",
    "PRGT:",
    "DRV:",
    "TCOUNT:",
    "CINFO:",
    "TINFO:",
    "SINFO:",
)
# MSG:1005 is the "MakeMKV vX started" banner: true of every run, never the reason.
_UNINFORMATIVE_MSG_CODES = frozenset({"1005"})
# How many trailing messages a rip failure quotes.
RIP_FAILURE_MESSAGE_TAIL = 3
RIP_LOG_HINT = "The raw MakeMKV output is in this job's diagnostics bundle (rip.log)."


def makemkv_message_tail(lines: list[str], limit: int = RIP_FAILURE_MESSAGE_TAIL) -> list[str]:
    """The last ``limit`` distinct things MakeMKV said, oldest first.

    Reads the human text of MSG lines plus any plain (non-robot) line, which is
    stderr output once it is merged into stdout. With ``-r`` makemkvcon reports
    every error on stdout as a MSG line, so stderr alone is nearly always empty
    (#939). The last messages before an exit are the ones that explain it
    ("Failed to save title ...", "Copy complete. 0 titles saved, 1 failed.").
    """
    texts: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("MSG:"):
            code = line[4:].split(",", 1)[0]
            m = _MSG_TEXT_RE.match(line)
            if not m or code in _UNINFORMATIVE_MSG_CODES:
                continue
            text = m.group(1).strip()
        elif line.startswith(_ROBOT_PREFIXES) or line.startswith("#"):
            continue
        else:
            text = line
        if text:
            texts.append(text)
    tail: list[str] = []
    for text in reversed(texts):
        if text not in tail:
            tail.append(text)
        if len(tail) >= limit:
            break
    return list(reversed(tail))


def _rip_target(title_index: int | None) -> str:
    return "the disc (all titles)" if title_index is None else f"title {title_index}"


def describe_rip_exit(returncode: int) -> str:
    """``exit code N``, naming the crash when the code means one."""
    crash = describe_crash_exit(returncode)
    return f"exit code {returncode}, {crash}" if crash else f"exit code {returncode}"


def format_rip_failure(title_index: int | None, returncode: int, lines: list[str]) -> str:
    """A user-facing error for a makemkvcon rip command that exited non-zero."""
    message = f"MakeMKV could not rip {_rip_target(title_index)} ({describe_rip_exit(returncode)})"
    tail = makemkv_message_tail(lines)
    message += f". MakeMKV said: {' | '.join(tail)}" if tail else ", with no message"
    return f"{message}. {RIP_LOG_HINT}"


def format_no_output_failure(
    title_indices: list[int] | None, returncode: int, lines: list[str], output_dir: Path
) -> str:
    """A user-facing error for a rip that ended without writing any video file.

    makemkvcon can exit 0 having saved nothing (a title it would not open, a
    write it could not make). Reporting that as success sent movies on to the
    organizer, which failed with a bare "No video files found" (#932).
    """
    if title_indices:
        target = "title(s) " + ", ".join(str(i) for i in title_indices)
    else:
        target = _rip_target(None)
    message = (
        f"MakeMKV finished ripping {target} ({describe_rip_exit(returncode)}) "
        f"without writing any video file: {describe_staging_contents(output_dir)}"
    )
    tail = makemkv_message_tail(lines)
    if tail:
        message += f". MakeMKV said: {' | '.join(tail)}"
    return f"{message}. {RIP_LOG_HINT}"


def should_abort_all_pass(
    opened_native: int,
    disc_title_map: dict[int, int] | None,
    skipped_indices: set[int],
) -> bool:
    """Whether a full-disc 'all' pass should stop at the title just opened.

    True when the title MakeMKV just opened is one the user skipped. That is
    a title boundary: the previous title has finished and the file just
    created is still a stub, so stopping throws nothing away. The caller then
    re-rips every title that is still wanted one at a time (the one-pass +
    per-title fallback in ``job_manager``), which is the same path a skip
    made before the rip started takes. Letting the pass run on instead ripped
    each skipped title in full only to delete it (issue #765). Killing the
    process mid-title is never done: that threw away the rip in flight, which
    is why skipping a *later* track used to stop the *current* one (#580).

    The opened title is the highest newly-appeared native number, because
    MakeMKV saves titles in ascending disc-native order.

    ``opened_native`` is MakeMKV's disc-native title number, parsed from the
    output filename. ``disc_title_map`` maps that number to the scan-order
    ``DiscTitle.title_index`` the skip set is keyed on; the two diverge on some
    discs (issue #517). An absent or empty map means the caller could not tell
    us what is on the disc, so we never abort.
    """
    if not disc_title_map:
        return False
    opened = disc_title_map.get(opened_native)
    return opened is not None and opened in skipped_indices


def _safe_callback(cb: Callable, *args, label: str) -> None:
    """Invoke a user-supplied callback, logging (but not raising) any exception.

    CancelledError is not caught here — it is not an ``Exception`` subclass.
    """
    try:
        cb(*args)
    except Exception as e:
        logger.exception(f"Error in {label}: {e}")


def _terminate_proc(proc: subprocess.Popen, timeout: float = 5.0, *, label: str = "") -> None:
    """Terminate a subprocess, escalating to SIGKILL if it ignores SIGTERM.

    Blocking (calls ``proc.wait``) — run via ``asyncio.to_thread`` from async
    callers so the event loop is never blocked. Guarantees a hung makemkvcon
    cannot be left orphaned.
    """
    name = label or f"pid {proc.pid}"
    try:
        proc.terminate()
    except (ProcessLookupError, PermissionError) as e:
        logger.debug(f"terminate() failed for {name}: {e}")
        return
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        logger.warning(f"Process {name} did not exit within {timeout}s; sending SIGKILL")
    try:
        proc.kill()
        proc.wait(timeout=timeout)
    except (ProcessLookupError, PermissionError) as e:
        logger.debug(f"kill() failed for {name}: {e}")
    except subprocess.TimeoutExpired:
        logger.error(f"Process {name} survived SIGKILL after {timeout}s")


# Callback types
TitleCompleteCallback = Callable[[int, Path], None]
TitleErrorCallback = Callable[[int, str], None]  # (command_idx, error_reason)


@dataclass
class RipResult:
    """Result of a ripping operation."""

    success: bool
    output_files: list[Path]
    error_message: str | None = None
    stalled_titles: list[int] | None = None  # Command indices that were skipped due to stall
    # Specific reason for a stall, when one is known (e.g. a region mismatch).
    # None means the generic STALL_FAILURE_REASON applies. Callers routing
    # stalled titles to review read this so the live update and History agree.
    failure_reason: str | None = None
    # True when a full-disc "all" pass was terminated early because the user
    # skipped a title mid-rip (a single MakeMKV invocation cannot drop one
    # title). Not a failure: titles ripped before the abort are kept, and the
    # caller re-rips the remaining not-skipped titles individually — where the
    # live skip-set IS honored (issue #538).
    aborted_for_skip: bool = False
    # True when a rip was terminated because the user ejected the disc from the
    # dashboard. Like aborted_for_skip this is NOT a failure: titles that
    # finished before the abort are kept and continue to matching, and the
    # caller routes every unfinished title to REVIEW as re-rippable. Unlike
    # aborted_for_skip there is no per-title fallback pass afterward, because
    # the disc is no longer in the drive.
    aborted_for_eject: bool = False
    # Why the configured custom MakeMKV profile was not applied (#993). None when
    # it was, or when none is configured.
    profile_note: str | None = None


@dataclass
class BackupResult:
    """Result of a full-disc backup operation."""

    success: bool
    dest: Path | None = None
    error_message: str | None = None
    # True when dest already existed and this run did not create it. The caller
    # still has a usable backup at dest, but this run did not verify it: it is
    # whatever was on disk already.
    already_existed: bool = False


# SINFO attr-1 (stream type) codes in MakeMKV robot output.
_SINFO_AUDIO = "6202"
_SINFO_SUBTITLES = "6203"


class ScanTimeoutError(Exception):
    """Engram stopped a scan that stalled or ran too long. ``str()`` is user-facing."""


class TitleCompletionDetector:
    """Decides, from output-file sizes alone, when MakeMKV has finished a title.

    MakeMKV writes one title at a time and emits no reliable per-title "done"
    signal on stdout (its PRGC/PRGV codes carry no title index), so completion
    is inferred from the ``*.mkv`` files in the output directory. The detector
    is fed a ``{filename: size}`` snapshot on each poll and reports which files
    have *newly* finished.

    A file is reported complete only when MakeMKV has **demonstrably moved on**:

    * ``force`` — the process exited, so every non-empty file is final; or
    * its size has been stable for ``stable_required`` polls **and a different
      file is now the one growing** (MakeMKV started the next title).

    Size-stability *alone* is deliberately not trusted. MakeMKV pauses writes
    mid-title on slow or dirty discs, holding a file's size constant for many
    seconds. Treating such a pause as completion hands a still-ripping file to
    the matcher; the filesystem progress monitor then keeps re-broadcasting the
    same title as RIPPING when growth resumes, so the job UI flickers between
    the red RIPPING state and the green matched/idle state for the rest of the
    rip (issue #381). Because a paused title is always the *most-recently-grown*
    file, the "another file is growing" gate makes that false positive
    impossible: the last/only title of a rip is finalized by the post-process
    ``force`` check instead.

    Not internally synchronized — callers serialize access (the rip loop holds
    its filesystem lock around every ``poll``/``seed``).
    """

    def __init__(
        self,
        stable_required: int = STABLE_CHECKS_REQUIRED,
        *,
        ignore: set[str] | None = None,
    ) -> None:
        self._stable_required = stable_required
        self._known: dict[str, int] = {}  # filename -> last polled size
        self._stable_counts: dict[str, int] = {}  # consecutive unchanged polls
        self._completed: set[str] = set()
        self._active: str | None = None  # most-recently-growing file
        # Files that predate this rip (a subset re-rip into a populated staging
        # dir). Never reported complete, never counted, never deleted on stall.
        self._ignored: set[str] = set(ignore or ())

    def seed(self, fname: str) -> None:
        """Record a file MakeMKV announced as 'created' (no bytes written yet)."""
        self._known.setdefault(fname, 0)

    def is_known(self, fname: str) -> bool:
        """Whether *fname* has been seen (seeded or polled) before."""
        return fname in self._known

    def is_completed(self, fname: str) -> bool:
        """Whether *fname* has already been reported complete."""
        return fname in self._completed

    def should_preserve(self, fname: str) -> bool:
        """Whether *fname* must NOT be deleted as 'incomplete' on a stall.

        True for a title this rip completed *and* for a pre-existing (ignored)
        file from a prior rip — the latter is another title's good episode that
        a re-rip must never delete.
        """
        return fname in self._completed or fname in self._ignored

    @property
    def completed_count(self) -> int:
        """Total number of titles reported complete so far."""
        return len(self._completed)

    def files_incomplete_at_abort(self, sizes: dict[str, int]) -> list[str]:
        """Files to delete when the rip process was killed mid-pass.

        Used only on an abort (e.g. a skip that stopped a full-disc "all" pass
        at a title boundary): the ``force`` promotion path is unsafe here
        because the process did not exit naturally, so the file MakeMKV was
        actively writing is genuinely truncated. MakeMKV writes titles
        sequentially, so at a kill at most one file is partial: the one whose
        size **grew since the last poll** (or a zero-byte stub, or one never
        polled at all).

        "Since the last poll" is what couples this to the caller: the answer is
        only correct while the recorded sizes are current. ``_boundary_abort_stub``
        is therefore evaluated immediately after a completion poll and nowhere
        else — at a boundary the just-created file is then provably a stub while
        the title that just finished still matches its last-polled size. Called
        against a reading up to ``FS_POLL_INTERVAL`` seconds stale, this would
        condemn the finished title along with the stub. The converse gap — a
        stub that stopped growing before the snapshot, and so reads as finished
        — is closed by the caller adding the abort's stub by name. A title
        that already finished has a size equal to its last-polled value — even
        if its "a later title started growing" completion gate never fired
        because it was the most recent title when the kill landed — and MUST be
        preserved rather than needlessly re-ripped. ``_completed`` and
        pre-existing (``_ignored``) files are always preserved.

        Reading ``_active`` instead would be wrong: it is the most-recently-grown
        file and is never cleared, so between one title finishing and the next
        starting it points at the already-finished title.
        """
        doomed: list[str] = []
        for fname, size in sizes.items():
            if fname in self._completed or fname in self._ignored:
                continue
            prev = self._known.get(fname)
            # size<=0: never-valid stub. prev is None: never polled — in a
            # sequential rip that is the just-opened current title. size>prev:
            # still growing when killed. Otherwise (size == prev > 0) the title
            # had stopped writing, i.e. it is finished.
            if size <= 0 or prev is None or size > prev:
                doomed.append(fname)
        return doomed

    def poll(self, sizes: dict[str, int], *, force: bool = False) -> list[tuple[str, int]]:
        """Feed the current ``{filename: size}`` snapshot.

        Returns ``(filename, ordinal)`` for each file that finished writing on
        this poll, in the order the snapshot iterates them. ``ordinal`` is the
        1-based count of titles completed so far *at the moment that file was
        marked done* — so when a single ``force`` poll finalizes several files
        at once, each gets a distinct sequential ordinal rather than all sharing
        the final total (the value the rip loop passes through as the callback's
        sequential index). Updates the detector's internal tracking state in
        place.
        """
        # Defense in depth: a macOS ``._`` sidecar is never a title, whoever
        # built the snapshot (see ``media_formats.is_hidden_file``).
        sizes = {f: n for f, n in sizes.items() if not is_hidden_file(f)}
        # Pass 1: advance the "active" pointer to whatever grew this poll, so a
        # completion decision in pass 2 sees an up-to-date view of which file
        # MakeMKV is currently writing. A file that just appeared with bytes is
        # also "active" — MakeMKV opened the next title and started writing it
        # (this is what supersedes the previous title). A growing/new file
        # resets its own stability counter.
        for fname, size in sizes.items():
            if size <= 0 or fname in self._completed or fname in self._ignored:
                continue
            prev = self._known.get(fname)
            if prev is None or size > prev:
                self._active = fname
                self._stable_counts[fname] = 0

        # Pass 2: decide completion, then record the new sizes.
        newly: list[tuple[str, int]] = []
        for fname, size in sizes.items():
            if fname in self._ignored:
                continue
            prev = self._known.get(fname)
            self._known[fname] = size
            if fname in self._completed or size <= 0 or prev is None:
                continue
            if force:
                # Process exited: the write is guaranteed finished.
                self._mark_complete(fname)
                newly.append((fname, len(self._completed)))
            elif size == prev:
                self._stable_counts[fname] = self._stable_counts.get(fname, 0) + 1
                # Complete only once MakeMKV has provably moved on to another
                # title — a stable size while THIS file is still the active one
                # is just a mid-rip write pause, not completion.
                if (
                    self._stable_counts[fname] >= self._stable_required
                    and self._active is not None
                    and self._active != fname
                ):
                    self._mark_complete(fname)
                    newly.append((fname, len(self._completed)))
            # A shrinking size (rare) is ignored beyond updating _known above.
        return newly

    def _mark_complete(self, fname: str) -> None:
        self._completed.add(fname)
        self._stable_counts.pop(fname, None)


def _save_makemkv_log(log_path: Path, content: str, *, append: bool = False) -> None:
    """Save MakeMKV output to a per-job log file (collected by the diagnostics bundle)."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if append and log_path.exists():
            with log_path.open("a", encoding="utf-8") as f:
                f.write("\n" + content)
        else:
            log_path.write_text(content, encoding="utf-8")
        logger.debug(f"Saved MakeMKV log to {log_path}")
    except OSError as e:
        logger.warning(f"Failed to save MakeMKV log to {log_path}: {e}")


def _find_linux_mount_point(device: str) -> Path | None:
    """Find the mount point for a block device on Linux by parsing /proc/mounts."""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == device:
                    return Path(parts[1])
    except (OSError, PermissionError) as e:
        logger.debug(f"Could not read /proc/mounts: {e}")
    return None


def compute_content_hash(source: DiscSource | str) -> str | None:
    """Compute TheDiscDB-compatible ContentHash for a disc.

    The hash is MD5 of concatenated Int64 file sizes from BDMV/STREAM/*.m2ts
    (Blu-ray) or VIDEO_TS/* (DVD), sorted by filename. This matches the
    algorithm used by TheDiscDB's ImportBuddy tool.

    A ``file:`` source (a MakeMKV backup folder) holds exactly that structure
    with exactly those file sizes, so hashing the copy yields the same value as
    hashing the disc it came from: an imported backup gets a TheDiscDB lookup
    like any inserted disc. An ISO would have to be mounted first, so it
    degrades to None.

    Args:
        source: A DiscSource, or a drive letter (e.g., "E:" or "E") on Windows
                / a device path (e.g., "/dev/sr0") on Linux. On Linux the disc
                must be mounted for the hash to be computed; returns None if
                not mounted. A physical DiscSource is read through its own
                value, which is the drive for every source ``from_job`` builds;
                a source resolved to a bare ``disc:N`` index has no readable
                path and returns None.

    Returns:
        Uppercase hex MD5 hash string, or None if disc structure not found
    """
    if isinstance(source, DiscSource):
        if source.kind is SourceKind.ISO:
            logger.debug(f"ContentHash is not computable for an ISO source: {source}")
            return None
        if source.kind is SourceKind.BACKUP:
            root = Path(source.value)
            return _hash_disc_structure(root / "BDMV" / "STREAM", root / "VIDEO_TS", str(source))
        drive = source.value
    else:
        drive = source

    if sys.platform != "win32":
        mount_point = _find_linux_mount_point(drive)
        if mount_point is None:
            logger.debug(f"Device {drive} is not mounted; cannot compute ContentHash.")
            return None
        bdmv_path = mount_point / "BDMV" / "STREAM"
        dvd_path = mount_point / "VIDEO_TS"
    else:
        clean_drive = drive.rstrip(":\\")
        bdmv_path = Path(f"{clean_drive}:\\BDMV\\STREAM")
        dvd_path = Path(f"{clean_drive}:\\VIDEO_TS")

    return _hash_disc_structure(bdmv_path, dvd_path, drive)


def _hash_disc_structure(bdmv_path: Path, dvd_path: Path, label: str) -> str | None:
    """MD5 the Int64 sizes of a disc structure's stream files.

    ``label`` names the source in the log lines only. Shared by the drive and
    backup-folder paths of :func:`compute_content_hash`: the structure is
    identical either way, which is exactly why a backup hashes to the same
    value as the disc it was copied from.
    """
    target_path = None
    pattern = "*"

    if bdmv_path.is_dir():
        target_path = bdmv_path
        pattern = "*.m2ts"
    elif dvd_path.is_dir():
        target_path = dvd_path
    else:
        logger.debug(f"No BDMV/STREAM or VIDEO_TS found on {label}")
        return None

    try:
        files = sorted(glob_media(target_path, pattern), key=lambda f: f.name)
        if not files:
            return None

        md5 = hashlib.md5()
        for f in files:
            size = f.stat().st_size
            # Pack as Int64 little-endian (matches C# BitConverter.GetBytes(long))
            md5.update(struct.pack("<q", size))

        content_hash = md5.hexdigest().upper()
        logger.info(f"Computed ContentHash for {label}: {content_hash}")
        return content_hash
    except (OSError, PermissionError) as e:
        logger.warning(f"Could not compute ContentHash for {label}: {e}")
        return None


def _delete_partials_at_abort(
    output_dir: Path,
    completion: TitleCompletionDetector,
    extra_stub: str | None,
    *,
    # Quoted deliberately. threading.Lock is a factory FUNCTION until CPython
    # 3.13 made it a real type, so an unquoted `threading.Lock | None` is
    # evaluated at def time and raises TypeError on 3.11 and 3.12, which this
    # project supports and which the Docker image runs. Do not unquote it.
    lock: "threading.Lock | None",
    reason: str,
) -> None:
    """Delete the files MakeMKV was mid-write on when a pass was terminated.

    Titles that already finished are kept so the caller need not re-rip them.
    Two sources of doom: files that grew since the last completion poll (still
    being written), plus a named stub. The stub is named explicitly because
    growth detection cannot see a file that stopped growing inside the
    terminate -> wait window; it would read as finished and survive.

    **Precondition:** ``completion`` must have been polled immediately before
    the terminate that preceded this call. ``files_incomplete_at_abort``
    answers "grew since the last poll", so against a stale reading it condemns
    a title that finished during the staleness window. See that method's
    docstring; the skip path satisfies this via ``_boundary_abort_stub`` and
    the eject path via the registered eject preparer.

    ``lock`` is the rip's filesystem lock, so the size snapshot stays
    consistent with the concurrent completion polls; pass None only from
    outside a live rip (tests). ``reason`` names the abort cause for the log,
    so a diagnostics bundle shows why a user's file was deleted.

    Shared by the skip-abort and eject-abort paths.
    """
    with lock or contextlib.nullcontext():
        abort_sizes: dict[str, int] = {}
        for mkv in glob_media(output_dir, "*.mkv"):
            try:
                abort_sizes[mkv.name] = mkv.stat().st_size
            except OSError as e:
                logger.debug(f"Could not stat {mkv.name} on abort: {e}")
        doomed = completion.files_incomplete_at_abort(abort_sizes)
        if extra_stub and extra_stub not in doomed:
            doomed.append(extra_stub)
    for fname in doomed:
        try:
            (output_dir / fname).unlink()
            logger.info(f"Deleted partial file from {reason}: {fname}")
        except FileNotFoundError:
            logger.debug(f"Partial file already gone: {fname}")
        except OSError as e:
            logger.warning(f"Failed to delete partial file {fname}: {e}")


class MakeMKVExtractor:
    """Wrapper for MakeMKV command-line interface."""

    def __init__(
        self,
        makemkv_path: Path | None = None,
        *,
        min_title_length: int | None = None,
        profile_path: str | None = None,
        scan_stall_timeout: float | None = None,
    ) -> None:
        self._makemkv_path_override = makemkv_path
        self._min_title_length_override = min_title_length
        self._profile_path_override = profile_path
        self._scan_stall_timeout_override = scan_stall_timeout
        # Told the job id whenever a scan makes progress, from a reader thread.
        # JobManager points it at the watchdog clock, which would otherwise fail
        # a long scan that is still working.
        self.on_scan_activity: Callable[[int], None] | None = None
        # Per-job process tracking for multi-drive cancel isolation.
        # Each running job registers its subprocess here so cancel() only
        # terminates the correct process.
        self._processes: dict[int, subprocess.Popen] = {}  # job_id -> process
        # Per-job hook run by eject_abort just BEFORE the subprocess is killed,
        # while MakeMKV is still writing. The eject cleanup reads the completion
        # detector, whose "grew since the last poll" answer is only correct
        # against a fresh reading; the detector and the rip's filesystem lock are
        # locals of the rip, so the rip registers a closure here rather than
        # exposing them. Same per-job registry shape as _processes.
        self._eject_preparers: dict[int, Callable[[], None]] = {}
        self._cancelled_jobs: set[int] = set()
        # Jobs whose last scan said MakeMKV wanted Java and found none (MSG:3345).
        self._java_missing_jobs: set[int] = set()
        # Jobs the user ejected mid-rip. Distinct from _cancelled_jobs so the
        # return path can report a salvageable eject rather than a cancel;
        # eject_abort populates BOTH so the existing reader-loop terminate
        # check needs no change.
        self._ejected_jobs: set[int] = set()
        # Per-job set of title_index values to skip. Checked before each
        # per-title rip command so a queued-but-not-yet-ripped title can be
        # dropped mid-rip. A full-disc "all" pass honors it at the next title
        # boundary (should_abort_all_pass); a title that was already being
        # written when it was skipped is deleted downstream once it finishes.
        # Single-writer per job under the rip thread + async skip calls; set
        # mutation is atomic under the GIL.
        self._skipped_indices: dict[int, set[int]] = {}
        # Per-source locks prevent concurrent MakeMKV operations on one source.
        # Two makemkvcon processes fighting over one drive causes both to stall.
        self._source_locks: dict[str, asyncio.Lock] = {}

    @property
    def makemkv_path(self) -> Path:
        """Get MakeMKV path, lazy-loading from DB config if not explicitly set."""
        if self._makemkv_path_override is not None:
            return self._makemkv_path_override
        from app.services.config_service import get_config_sync

        return Path(get_config_sync().makemkv_path)

    @property
    def min_title_length(self) -> int:
        """MakeMKV ``--minlength`` in seconds, read from config unless set explicitly."""
        if self._min_title_length_override is not None:
            return self._min_title_length_override
        from app.services.config_service import get_config_sync

        configured = get_config_sync().makemkv_min_title_length
        return DEFAULT_MIN_TITLE_LENGTH if configured is None else configured

    @property
    def profile_path(self) -> str:
        """Custom MakeMKV profile (``.mmcp.xml``) for ``--profile``, or empty."""
        if self._profile_path_override is not None:
            return self._profile_path_override
        from app.services.config_service import get_config_sync

        configured = get_config_sync().makemkv_profile_path
        return configured or ""

    async def _resolve_profile(self, job_id: int) -> tuple[str, str | None]:
        """The profile to pass to makemkvcon, and why the configured one isn't."""
        # In a thread: the profile may sit on a network share that is slow or gone.
        profile, problem = await asyncio.to_thread(
            _usable_profile, str(self.makemkv_path), self.profile_path
        )
        if problem:
            logger.warning(
                f"Job {sanitize_log_value(job_id)}: custom MakeMKV profile not applied, "
                f"using MakeMKV's own track selection. {sanitize_log_value(problem)}"
            )
        return profile, problem

    @property
    def scan_stall_timeout(self) -> float:
        """Seconds a scan may go without progress before it is stopped (0 = no limit).

        The same setting the watchdog applies to an identifying job, so the two
        cannot disagree about when a scan is stuck.
        """
        if self._scan_stall_timeout_override is not None:
            return self._scan_stall_timeout_override
        from app.services.config_service import get_config_sync

        return get_config_sync().timeout_identifying_seconds or 0

    def _get_source_lock(self, source: DiscSource | str) -> asyncio.Lock:
        """Get or create the per-source lock serializing MakeMKV operations.

        Two makemkvcon processes fighting over one optical drive stall both, so
        every physical drive form keys to one lock. A backup or ISO keys on its
        own path instead: reading a backup does not touch the drive, and making
        it wait for the drive lock would silently serialize work that is now
        genuinely independent.
        """
        return self._lock_for(_as_source(source).lock_key)

    def _lock_for(self, key: str) -> asyncio.Lock:
        """Get or create the lock registered under ``key``."""
        if key not in self._source_locks:
            self._source_locks[key] = asyncio.Lock()
        return self._source_locks[key]

    def _get_dest_lock(self, dest: Path) -> asyncio.Lock:
        """Get or create the per-destination lock for a backup.

        The source lock is not enough here. A backup destination is derived from
        content identity (title, year, season, disc slug) with nothing
        drive-specific in it, so two jobs in two different drives backing up the
        same disc compute the SAME destination while taking DIFFERENT source
        locks. The second one's stale-partial recovery cannot tell "debris from
        an earlier failure" from "another job writing here right now", and would
        rename a live ``.partial`` out from under a running makemkvcon.

        Always taken after the source lock, never before, so the two orderings
        cannot deadlock against each other.
        """
        return self._lock_for("dest:" + str(dest))

    async def scan_disc(
        self, source: DiscSource | str, log_dir: Path | None = None, *, job_id: int = 0
    ) -> tuple[list[TitleInfo], str]:
        """Scan a source and return title information and the disc display name.

        Args:
            source: A DiscSource, a drive letter (e.g., "E:"), a disc index
                (e.g., "disc:0") or a backup/ISO spec (e.g., "file:/backups/x")
            log_dir: Optional directory for saving MakeMKV scan logs

        Returns:
            (titles, disc_name) - list of titles and the CINFO:2 disc display name
            (disc_name is empty string when not present in MakeMKV output)
        """
        lock = self._get_source_lock(source)
        if lock.locked():
            logger.warning(
                f"Source {source} is already in use by another MakeMKV operation, "
                f"waiting for it to finish"
            )

        async with lock:
            return await self._scan_disc_unlocked(source, log_dir=log_dir, job_id=job_id)

    def _run_scan_process(
        self, cmd: list[str], source_spec: str, job_id: int, log_dir: Path | None
    ) -> subprocess.CompletedProcess:
        """Run a scan to completion, or stop it and raise :class:`ScanTimeoutError`.

        Runs in a thread (Windows asyncio subprocess workaround). Its output is
        read as it arrives, because that is the only sign that a slow scan is
        still working. On a timeout scan.log is written here rather than by the
        awaiting coroutine, which the watchdog may already have cancelled.
        """
        stall_timeout = self.scan_stall_timeout
        max_seconds = max(SCAN_MAX_SECONDS, stall_timeout)

        # Once this returns, the job may fail and drop its watchdog clock, but a
        # reader can outlive a stopped scan (a wrapper's child may hold the pipe).
        # The lock makes `reporting = False` final: no report is still under way.
        report_lock = threading.Lock()
        reporting = self.on_scan_activity is not None and job_id != 0

        def note_activity() -> None:
            with report_lock:
                if reporting and job_id not in self._cancelled_jobs:
                    _safe_callback(self.on_scan_activity, job_id, label="scan activity callback")

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"
        )
        self._processes[job_id] = proc
        output = _ScanOutput(note_activity)
        # Both limits start here, so the watchdog's clock does too.
        note_activity()
        readers = [
            threading.Thread(target=read, args=(pipe,), name=f"scan-{job_id}", daemon=True)
            for read, pipe in (
                (output.read_stdout, proc.stdout),
                (output.read_stderr, proc.stderr),
            )
        ]
        timeout_message: str | None = None
        try:
            for reader in readers:
                reader.start()
            while True:
                try:
                    proc.wait(timeout=SCAN_POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass  # still running: check it against the limits below
                if job_id in self._cancelled_jobs:
                    # cancel() already asked it to stop; make sure that it does.
                    break
                now = time.monotonic()
                if stall_timeout > 0 and _is_stalled(now, output.last_progress, stall_timeout):
                    timeout_message = _scan_timeout_message(
                        source_spec, stall_timeout, output.step, stalled=True
                    )
                elif now - output.started >= max_seconds:
                    timeout_message = _scan_timeout_message(
                        source_spec, max_seconds, output.step, stalled=False
                    )
                if timeout_message:
                    # Stopping it can take seconds: do not let the watchdog fail
                    # the job with a vaguer reason in the meantime.
                    note_activity()
                    if log_dir:
                        _save_makemkv_log(
                            log_dir / "scan.log",
                            _format_scan_timeout_log(cmd, output, timeout_message),
                        )
                    break
        finally:
            try:
                if proc.poll() is None:
                    _terminate_proc(proc, label=f"scan job {job_id}")
            finally:
                self._processes.pop(job_id, None)
                with report_lock:
                    reporting = False

        if timeout_message:
            raise ScanTimeoutError(timeout_message)
        for reader in readers:
            reader.join(timeout=SCAN_DRAIN_SECONDS)
            if reader.is_alive():
                logger.warning(f"Output of scan job {job_id} did not close; it may be incomplete")
        return subprocess.CompletedProcess(
            cmd, proc.returncode, output.stdout(), "".join(output.stderr)
        )

    async def _scan_disc_unlocked(
        self, source: DiscSource | str, log_dir: Path | None = None, *, job_id: int = 0
    ) -> tuple[list[TitleInfo], str]:
        """Internal scan implementation (caller must hold the source lock)."""
        source_spec = _to_source_spec(source)

        profile, _ = await self._resolve_profile(job_id)
        cmd = _build_scan_command(
            str(self.makemkv_path),
            source_spec,
            min_length=self.min_title_length,
            profile_path=profile,
        )

        start = time.monotonic()
        logger.info(f"Scanning disc: {' '.join(cmd)}")

        self._cancelled_jobs.discard(job_id)

        try:
            # Run in thread to avoid blocking event loop
            result = await asyncio.to_thread(
                self._run_scan_process, cmd, source_spec, job_id, log_dir
            )

            elapsed = time.monotonic() - start
            logger.debug(f"MakeMKV stdout: {result.stdout[:500] if result.stdout else 'empty'}")
            if result.stderr:
                logger.debug(f"MakeMKV stderr: {result.stderr[:500]}")

            if result.returncode != 0 and log_dir:
                # Written before any raise below: a failed scan is exactly when
                # the raw output is needed, and the diagnostics bundle picks
                # scan.log up from here (#901).
                _save_makemkv_log(
                    log_dir / "scan.log",
                    _format_scan_log(cmd, result.returncode, result.stdout, result.stderr),
                )

            license_error = detect_license_failure(result.stdout or "", result.stderr or "")
            if license_error:
                logger.error(f"MakeMKV scan refused by licence check: {license_error}")
                raise MakeMKVLicenseError(license_error)

            if result.returncode != 0:
                # Robot mode writes everything to stdout and leaves stderr empty,
                # so the tail of stdout is what explains the failure.
                tail = "\n".join((result.stdout or "").splitlines()[-10:])
                logger.error(
                    f"MakeMKV scan failed after {elapsed:.1f}s "
                    f"(exit code {result.returncode}) on {source_spec}:\n"
                    f"{tail}" + (f"\nstderr: {result.stderr}" if result.stderr else "")
                )
                # A scan Engram stopped itself is a cancel, whatever code the
                # platform reports for it.
                if job_id in self._cancelled_jobs:
                    return [], ""
                crash = describe_crash_exit(result.returncode)
                if crash:
                    raise MakeMKVScanCrashError(
                        _scan_crash_message(
                            _as_source(source),
                            crash,
                            makemkv_version_from_output(result.stdout or ""),
                        )
                    )
                # An ordinary error exit (drive held by another program, disc
                # MakeMKV cannot open) is named with MakeMKV's own words, not
                # reported as an empty disc (#996).
                raise MakeMKVScanFailedError(
                    _scan_failure_message(
                        _as_source(source), result.returncode, result.stdout, result.stderr
                    )
                )

            titles, disc_name = self._parse_disc_info(result.stdout or "")
            if _JAVA_MISSING_RE.search(result.stdout or ""):
                self._java_missing_jobs.add(job_id)
                logger.warning("MakeMKV needs Java for this disc and found none")
            else:
                self._java_missing_jobs.discard(job_id)
            logger.info(
                f"Scan completed in {elapsed:.1f}s, found {len(titles)} titles"
                + (f", disc name: '{disc_name}'" if disc_name else "")
            )

            # Save scan log for TheDiscDB contributions
            if log_dir and result.stdout:
                _save_makemkv_log(log_dir / "scan.log", result.stdout)

            return titles, disc_name

        except (MakeMKVLicenseError, MakeMKVScanCrashError, MakeMKVScanFailedError):
            raise
        except FileNotFoundError as e:
            # Popen's: _save_makemkv_log swallows its own OSErrors. Every disc
            # would otherwise read as empty with a wrong MakeMKV path (#996).
            logger.error(f"MakeMKV not found at: {self.makemkv_path}", exc_info=True)
            raise MakeMKVScanFailedError(
                f"MakeMKV was not found at {self.makemkv_path}. Check the MakeMKV path "
                "in Settings (Tools & License)."
            ) from e
        except ScanTimeoutError as e:
            logger.error(f"After {time.monotonic() - start:.1f}s: {e}")
            raise
        except Exception as e:
            logger.exception(f"Error scanning disc: {e}")
            if job_id in self._cancelled_jobs:
                return [], ""
            raise MakeMKVScanFailedError(
                f"Engram could not scan {source_spec} ({type(e).__name__}: {e}). "
                "The details are in the Engram log."
            ) from e

    async def rip_titles(
        self,
        source: DiscSource | str,
        output_dir: Path,
        title_indices: list[int] | None = None,
        title_complete_callback: TitleCompleteCallback | None = None,
        stall_timeout: float | None = None,
        title_error_callback: TitleErrorCallback | None = None,
        log_dir: Path | None = None,
        *,
        job_id: int = 0,
        disc_title_map: dict[int, int] | None = None,
        log_append: bool = False,
        own_names: set[str] | None = None,
    ) -> RipResult:
        """Rip selected titles from a disc.

        Args:
            source: A DiscSource, a drive letter, a disc index, or a backup/ISO spec
            output_dir: Directory to save MKV files
            title_indices: List of title indices to rip, or None for all
            title_complete_callback: Optional callback when a title finishes ripping
            stall_timeout: Seconds of no file growth before killing the process
                and skipping to the next title. None or 0 disables detection.
            title_error_callback: Optional callback when a title fails (e.g., stall
                detected). Called with (command_idx, error_reason).
            log_dir: Optional directory for saving MakeMKV rip logs
            disc_title_map: ``{native title number: DiscTitle.title_index}`` for
                every title a full-disc 'all' pass will produce. Used only in
                all-pass mode, to decide at a title boundary whether the user's
                skips have left no wanted title on the disc (see
                ``should_abort_all_pass``). Ignored when ``title_indices`` is
                given — a per-title pass drops skipped indices command-by-command.
            log_append: Append this rip's output to an existing ``rip.log``
                instead of replacing it, so a recovery pass keeps the first
                pass's output beside its own.
            own_names: Exact filenames (scan-time suggested names) of the
                titles in ``title_indices``. A subset rip into a populated
                staging dir uses them to tell its own output from other
                titles' files when the names carry no ``_tNN`` (#958).

        Returns:
            RipResult with success status and output files
        """
        lock = self._get_source_lock(source)
        if lock.locked():
            logger.warning(
                f"Source {source} is already in use by another MakeMKV operation, "
                f"waiting for it to finish"
            )

        async with lock:
            return await self._rip_titles_unlocked(
                source,
                output_dir,
                title_indices,
                title_complete_callback,
                stall_timeout=stall_timeout,
                title_error_callback=title_error_callback,
                log_dir=log_dir,
                job_id=job_id,
                disc_title_map=disc_title_map,
                log_append=log_append,
                own_names=own_names,
            )

    async def _rip_titles_unlocked(
        self,
        source: DiscSource | str,
        output_dir: Path,
        title_indices: list[int] | None = None,
        title_complete_callback: TitleCompleteCallback | None = None,
        stall_timeout: float | None = None,
        title_error_callback: TitleErrorCallback | None = None,
        log_dir: Path | None = None,
        *,
        job_id: int = 0,
        disc_title_map: dict[int, int] | None = None,
        log_append: bool = False,
        own_names: set[str] | None = None,
    ) -> RipResult:
        """Internal rip implementation (caller must hold the source lock)."""
        self._cancelled_jobs.discard(job_id)
        self._ejected_jobs.discard(job_id)
        output_dir.mkdir(parents=True, exist_ok=True)

        source_spec = _to_source_spec(source)

        # Prepare commands to run
        profile, profile_problem = await self._resolve_profile(job_id)
        # Single-element list: the reader loop below, in another thread, sets it
        # when MakeMKV turns out to have ignored the profile it was given.
        profile_note = [profile_problem]
        commands = _build_rip_commands(
            str(self.makemkv_path),
            source_spec,
            str(output_dir),
            title_indices,
            min_length=self.min_title_length,
            profile_path=profile,
        )
        if not title_indices:
            logger.info("Ripping ALL titles")
        else:
            logger.info(f"Ripping {len(title_indices)} specific title(s): {title_indices}")

        # State tracking for progress
        current_title_idx = 0  # 0-based absolute index for progress reporting

        output_lines: list[str] = []
        output_files: list[Path] = []
        # rip.log body: each command's argv, its output and its exit code, so a
        # failure is diagnosable from the diagnostics bundle alone (#939).
        log_sections: list[str] = []
        # Commands that actually started a makemkvcon process (a user skip of
        # every queued title starts none, and is not a "wrote nothing" failure).
        commands_run = [0]

        # Filesystem-based title completion detection. The detector reports a
        # title complete only when MakeMKV has provably moved on (a later file
        # is growing, or the process exited via force) — a stable size alone is
        # a mid-rip write pause, not completion (issue #381). See
        # ``TitleCompletionDetector``.
        #
        # A single-title re-rip writes into a staging dir that still holds the
        # disc's other, already-finished titles. Ignore those pre-existing files
        # so the detector neither re-reports them as fresh completions (which
        # mis-attributes them to the title being re-ripped) nor deletes them on
        # a stall.
        completion = TitleCompletionDetector(
            STABLE_CHECKS_REQUIRED,
            ignore=_files_to_ignore(output_dir, title_indices, own_names),
        )
        _fs_lock = threading.Lock()

        # Set when MakeMKV reports a region mismatch (MSG:3032). Single-element
        # list so the watchdog thread sees writes from the reader loop, matching
        # the last_progress pattern below. Declared out here (not inside
        # run_rip_with_streaming) because the RipResult returns below also read it.
        region_mismatch = [False]

        # Set by the reader loop when a full-disc "all" pass is stopped at a title
        # boundary because the title just opened is user-skipped. The RipResult
        # returns below read it, so — like region_mismatch — it lives out here
        # rather than inside run_rip_with_streaming.
        aborted_for_skip = [False]

        # Filename of the stub the boundary abort stopped on. Deleted
        # unconditionally below: files_incomplete_at_abort infers "was still
        # being written" from growth since the last poll, and a file that
        # happened not to grow in the terminate -> wait window reads as
        # finished. That file is by construction a title the user skipped, so
        # keeping it could only hand a truncated MKV to matching.
        aborted_stub: list[str | None] = [None]

        # Native numbers whose output file has already appeared. Seeded from any
        # pre-existing output so a re-rip into a populated staging dir cannot
        # mistake last run's files for "MakeMKV just opened this title" and abort
        # the pass mid-write. A number entering this set later means MakeMKV
        # opened that title, which is the only title boundary an 'all' pass
        # exposes.
        seen_native: set[int] = {
            n
            for n in (title_index_from_filename(p.name) for p in glob_media(output_dir, "*.mkv"))
            if n is not None
        }

        def _stall_reason() -> str:
            """The most specific reason we can give for a stall."""
            return REGION_MISMATCH_FAILURE_REASON if region_mismatch[0] else STALL_FAILURE_REASON

        def _fire_title_complete(fname: str, size: int, ordinal: int) -> None:
            """Record output file and invoke the title callback (lock held).

            ``ordinal`` is this file's 1-based completion index, used by the
            callback's sequential title-resolution fallback. It comes per-file
            from the detector so a multi-file ``force`` batch yields 1, 2, …, N
            rather than every callback seeing the final total.
            """
            filepath = output_dir / fname
            output_files.append(filepath)
            logger.info(f"Title file completed: {fname} ({size / 1024 / 1024:.0f} MB)")
            if title_complete_callback:
                _safe_callback(
                    title_complete_callback,
                    ordinal,
                    filepath,
                    label="title complete callback",
                )

        def _check_for_completed_files(force: bool = False) -> None:
            """Scan output dir and fire the callback for newly completed files.

            In-flight (``force=False``): a file must be stable for
            *STABLE_CHECKS_REQUIRED* consecutive polls **and** superseded by a
            later growing title before it is declared complete — so a brief
            MakeMKV write pause mid-title can't be mistaken for completion.

            Post-process (``force=True``): fires immediately for any non-zero
            file not yet complete. Called after ``process.wait()`` returns so
            the write is guaranteed finished (this finalizes the last/only
            title, which has no successor to supersede it in-flight).
            """
            with _fs_lock:
                try:
                    current_sizes: dict[str, int] = {}
                    for mkv in glob_media(output_dir, "*.mkv"):
                        try:
                            current_sizes[mkv.name] = mkv.stat().st_size
                        except OSError as e:
                            logger.debug(f"Could not stat {mkv.name}: {e}")
                    for fname, ordinal in completion.poll(current_sizes, force=force):
                        _fire_title_complete(fname, current_sizes[fname], ordinal)
                except OSError as e:
                    logger.exception(f"Error checking for completed files: {e}")

        def _boundary_abort_stub() -> str | None:
            """Name of a just-opened stub the full-disc pass should stop on.

            The FILESYSTEM is the reliable title-boundary signal. MakeMKV's
            robot-mode stdout carries no "file created" line on real discs (zero
            of 187 recorded rip logs contain one), so ``_extract_created_mkv``
            never fires in production and cannot drive this decision.

            **Call this only immediately after a completion poll.** The abort
            path deletes partial output via ``files_incomplete_at_abort``, which
            infers "was still growing" from the detector's last recorded size.
            At any other moment that reading is up to ``FS_POLL_INTERVAL``
            seconds stale, and the title that had just *finished* would be
            condemned along with the stub — a milder form of the very bug this
            boundary rule exists to fix.

            The discovery loop runs on EVERY call, before the skip-set is even
            consulted, so ``seen_native`` stays current while nothing is skipped.
            Short-circuiting on an empty skip-set instead would leave every title
            ripped so far unrecorded, and the first call after the user's first
            skip would then treat a title already half-written as freshly opened
            — killing the pass mid-write, the exact failure this rule prevents.

            Returns the stub's filename when the pass should stop, else None.
            """
            if not disc_title_map:
                return None

            with _fs_lock:
                names = [p.name for p in glob_media(output_dir, "*.mkv")]

            newest: tuple[int, str] | None = None
            for name in names:
                native = title_index_from_filename(name)
                # Known limit (#958): a name MakeMKV wrote without "_tNN"
                # ("B1.mkv") has no number to place it on the disc, so it never
                # counts as a boundary and a skip does not stop the pass early.
                # The skipped title's file is still deleted when it lands
                # (_on_title_ripped's SKIPPED path).
                if native is None or native in seen_native:
                    continue
                seen_native.add(native)
                if newest is None or native > newest[0]:
                    newest = (native, name)

            if newest is None:
                return None
            skipped = self._skipped_indices.get(job_id, set())
            if not skipped:
                return None
            native, name = newest
            return name if should_abort_all_pass(native, disc_title_map, skipped) else None

        def run_rip_with_streaming() -> tuple[int, str, set[int]]:
            """Run ripping commands in sequence."""
            nonlocal current_title_idx

            last_fs_check = time.monotonic()
            combined_stderr = ""
            final_returncode = 0
            # Tracks which commands were terminated due to stall detection
            stalled_commands: set[int] = set()
            # Liveness timestamp shared with the stdout reader. It is bumped both on
            # MakeMKV progress lines (see PRGC/PRGV parsing below) and on output-file
            # growth, so a small/fast track that has finished writing but is still
            # being finalized — while MakeMKV keeps emitting progress — is not flagged
            # as stalled. Single-element list write/read is atomic under the GIL.
            last_progress = [time.monotonic()]

            def _stall_watchdog(proc, watch_dir, timeout, poll_interval=5.0):
                """Terminate MakeMKV if it shows no liveness for `timeout` seconds.

                Runs in a daemon thread alongside each MakeMKV subprocess. Liveness
                is output-file growth OR MakeMKV stdout activity (recorded in
                ``last_progress`` by the reader loop). Using stdout — not file growth
                alone — avoids false positives on tiny tracks that finish writing in
                one burst while MakeMKV is still emitting progress.
                """

                def _scan_sizes() -> dict[str, int]:
                    sizes: dict[str, int] = {}
                    try:
                        for mkv in glob_media(watch_dir, "*.mkv"):
                            try:
                                sizes[mkv.name] = mkv.stat().st_size
                            except OSError:
                                pass  # transient stat race — skip this file
                    except OSError:
                        pass  # dir unreadable this tick — return what we have
                    return sizes

                # Seed with the files already present so a re-rip's pre-existing
                # titles (a subset re-rip writes into a populated staging dir)
                # don't register as first-poll "growth" from 0 → real size, which
                # would briefly reset the stall clock and delay detection.
                prev_sizes: dict[str, int] = _scan_sizes()

                while proc.poll() is None:
                    time.sleep(poll_interval)
                    if proc.poll() is not None:
                        break

                    current_sizes: dict[str, int] = {}
                    try:
                        for mkv in glob_media(watch_dir, "*.mkv"):
                            try:
                                current_sizes[mkv.name] = mkv.stat().st_size
                            except OSError:
                                pass
                    except OSError:
                        continue

                    # File growth counts as liveness.
                    for name, size in current_sizes.items():
                        if size > prev_sizes.get(name, 0):
                            last_progress[0] = time.monotonic()
                            break

                    if _is_stalled(time.monotonic(), last_progress[0], timeout):
                        logger.warning(
                            f"Ripping stall detected: no progress for "
                            f"{timeout:.0f}s. Terminating MakeMKV process "
                            f"(command {current_title_idx}/{len(commands)})"
                        )
                        stalled_commands.add(current_title_idx)
                        # Fire error callback immediately so the UI
                        # shows the title as FAILED right away
                        if title_error_callback:
                            _safe_callback(
                                title_error_callback,
                                current_title_idx,
                                _stall_reason(),
                                label="title_error_callback",
                            )
                        try:
                            proc.terminate()
                        except (ProcessLookupError, PermissionError):
                            # Process already gone (raced its own exit) — nothing to kill.
                            pass
                        return

                    prev_sizes = current_sizes

            def _prepare_eject_abort() -> None:
                """Freeze a fresh view of the rip before the eject terminate.

                Runs on the ejecting caller's thread while the rip thread is
                still live. ``files_incomplete_at_abort`` compares against the
                detector's last poll, so it is only correct while those sizes
                are current; without this final poll the cleanup below would
                condemn a title that finished during the up-to-FS_POLL_INTERVAL
                staleness window. After an eject that is unrecoverable, because
                the disc is leaving the drive.

                No lock is taken here: _check_for_completed_files acquires
                _fs_lock itself, and threading.Lock is not reentrant.
                """
                _check_for_completed_files()

            try:
                self._cancelled_jobs.discard(job_id)
                self._ejected_jobs.discard(job_id)
                self._eject_preparers[job_id] = _prepare_eject_abort

                for title_index, cmd in commands:
                    if job_id in self._cancelled_jobs:
                        break

                    current_title_idx += 1

                    # Live skip: a queued title the user skipped before MakeMKV
                    # reached it is dropped here. (The "all" pass has
                    # title_index None and cannot be skipped this way; it stops
                    # at the skipped title's boundary instead, see
                    # should_abort_all_pass.)
                    if title_index is not None and title_index in self._skipped_indices.get(
                        job_id, set()
                    ):
                        logger.info(
                            f"Skipping title {title_index} (command "
                            f"{current_title_idx}/{len(commands)}) - user-skipped"
                        )
                        continue

                    logger.info(
                        f"Executing rip command {current_title_idx}/{len(commands)}: "
                        f"{' '.join(cmd)}"
                    )

                    # stderr is merged into stdout: it is read in the same loop,
                    # so it can neither fill an unread pipe nor be lost when a
                    # failure is reported, and it lands in rip.log in order. An
                    # explicit UTF-8 decode keeps a non-UTF-8 locale (or a disc
                    # name in another encoding) from killing the reader.
                    process = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,  # Line buffered
                    )
                    self._processes[job_id] = process
                    commands_run[0] += 1
                    cmd_output_start = len(output_lines)

                    # Start stall watchdog thread if timeout is configured
                    watchdog_thread = None
                    if stall_timeout and stall_timeout > 0:
                        # Fresh liveness baseline for this title's watchdog.
                        last_progress[0] = time.monotonic()
                        watchdog_thread = threading.Thread(
                            target=_stall_watchdog,
                            args=(process, output_dir, stall_timeout, STALL_POLL_INTERVAL),
                            daemon=True,
                        )
                        watchdog_thread.start()

                    # Read stdout line by line
                    for line in iter(process.stdout.readline, ""):
                        if job_id in self._cancelled_jobs:
                            process.terminate()
                            break

                        line = line.strip()
                        if not line:
                            continue

                        output_lines.append(line)

                        # MakeMKV progress codes are liveness — feed the stall
                        # watchdog so a tiny track being finalized isn't killed.
                        #
                        # We deliberately do NOT derive per-title progress from
                        # PRGC/PRGV. Their robot-mode format is:
                        #   PRGC:code,id,"name"   PRGT:code,id,"name"
                        #   PRGV:current,total,max
                        # `code` is a *message code* (e.g. 5017 "Saving to MKV
                        # file"), NOT a title index, and `max` is a fixed 65536
                        # scale (per-bar % is value/max, never current/total).
                        # Per-title progress and completion are owned by the
                        # filesystem (stable output-file size) via
                        # _check_for_completed_files + the job's fs monitor, the
                        # only signal that reliably maps to a specific title.
                        if line.startswith(("PRGV:", "PRGC:", "PRGT:")):
                            last_progress[0] = time.monotonic()

                        # A region mismatch makes MakeMKV retry disc-open forever;
                        # remember it so the stall is reported with its real cause.
                        if _is_region_mismatch(line):
                            region_mismatch[0] = True

                        # Only MSG:5015 says the saving uses a profile.
                        if (
                            profile
                            and profile_note[0] is None
                            and line.startswith(_SAVING_WITHOUT_PROFILE)
                        ):
                            profile_note[0] = f"MakeMKV could not use the profile: {profile}"
                            logger.warning(
                                f"Job {sanitize_log_value(job_id)}: MakeMKV ignored the custom "
                                f"profile (is it valid XML?): {sanitize_log_value(profile)}"
                            )

                        # Catch robot-mode MSG lines about file creation
                        filepath = _extract_created_mkv(line, output_dir)
                        if filepath is not None:
                            # Track the file for stable-size detection but do NOT
                            # fire title_complete_callback — the file was just created,
                            # not finished writing. Let _check_for_completed_files
                            # detect true completion via stable file size.
                            with _fs_lock:
                                if not completion.is_known(filepath.name):
                                    completion.seed(filepath.name)
                                    logger.info(f"MakeMKV created output file: {filepath.name}")

                        # Also check filesystem periodically from the thread
                        now = time.monotonic()
                        if now - last_fs_check >= FS_POLL_INTERVAL:
                            _check_for_completed_files()
                            last_fs_check = now

                            # Title boundary, all-pass only. Evaluated here and
                            # nowhere else so the detector's sizes are fresh —
                            # see _boundary_abort_stub. A per-title pass drops
                            # skipped indices before starting each command and
                            # must never take this path.
                            if title_index is None:
                                stub = _boundary_abort_stub()
                                if stub is not None:
                                    logger.info(
                                        f"Job {job_id}: {stub} is user-skipped; "
                                        f"stopping the full-disc pass at its "
                                        f"boundary"
                                    )
                                    aborted_for_skip[0] = True
                                    aborted_stub[0] = stub
                                    process.terminate()
                                    break

                    # End of process loop
                    process.wait()

                    # Join watchdog thread if it was started
                    if watchdog_thread is not None:
                        watchdog_thread.join(timeout=2.0)

                    cmd_lines = output_lines[cmd_output_start:]
                    log_sections.append(
                        "\n".join(
                            [
                                f"# argv: {' '.join(cmd)}",
                                *cmd_lines,
                                f"# exit code: {process.returncode}",
                            ]
                        )
                    )

                    if aborted_for_skip[0]:
                        # The 'all' pass was terminated to honor a mid-rip skip.
                        # Delete only the title MakeMKV was actively writing plus
                        # the stub the abort stopped on, so neither is handed to
                        # matching; finished titles are kept so the caller doesn't
                        # needlessly re-rip them. The post-process force poll below
                        # then finalizes those kept titles.
                        _delete_partials_at_abort(
                            output_dir,
                            completion,
                            aborted_stub[0],
                            lock=_fs_lock,
                            reason="skip-aborted 'all' pass",
                        )
                        break

                    if job_id in self._ejected_jobs:
                        # The user ejected the disc. Same salvage as a skip abort:
                        # drop the truncated in-flight file, keep everything that
                        # finished. The sizes this compares against are fresh
                        # because eject_abort ran _prepare_eject_abort before
                        # killing MakeMKV.
                        #
                        # No stub is named here, unlike the skip path. A stub can
                        # only be identified by growth, and at an arbitrary eject
                        # moment "grew since the last poll" cannot distinguish a
                        # title still being written from one that finished just
                        # after that poll. Naming a growing file would therefore
                        # risk deleting a good title, which an eject makes
                        # unrecoverable; the residual gap (MakeMKV paused
                        # mid-title exactly across the eject, so its truncated
                        # file reads as finished) is deliberately left to the
                        # caller's REVIEW routing. See _boundary_abort_stub for
                        # why the skip path CAN name one: a title boundary proves
                        # the new file is a stub.
                        _delete_partials_at_abort(
                            output_dir,
                            completion,
                            None,
                            lock=_fs_lock,
                            reason="disc eject",
                        )
                        break

                    if process.returncode != 0:
                        was_stall = current_title_idx in stalled_commands

                        if was_stall:
                            # Stall detected — delete incomplete file, continue
                            logger.warning(
                                f"Command {current_title_idx}/{len(commands)} "
                                f"terminated due to stall. Skipping to next title."
                            )
                            # Delete incomplete .mkv files created by this command.
                            # should_preserve also shields pre-existing files from
                            # a prior rip (another title's good episode in the
                            # staging dir during a single-title re-rip).
                            for mkv in glob_media(output_dir, "*.mkv"):
                                if not completion.should_preserve(mkv.name):
                                    try:
                                        size_mb = mkv.stat().st_size / 1024 / 1024
                                        mkv.unlink()
                                        logger.info(
                                            f"Deleted incomplete file: {mkv.name} "
                                            f"({size_mb:.0f} MB)"
                                        )
                                    except OSError as e:
                                        logger.warning(
                                            f"Failed to delete incomplete file {mkv.name}: {e}"
                                        )
                            # Give up rather than re-opening a disc that has
                            # already failed at disc-open this many times with
                            # nothing written. Each retry costs a full
                            # stall_timeout, which is what made a region-locked
                            # disc take ~26 minutes to resolve (issue #506).
                            if _should_abandon_zero_output_rip(
                                len(stalled_commands), len(output_files)
                            ):
                                remaining = list(range(current_title_idx + 1, len(commands) + 1))
                                if remaining:
                                    logger.warning(
                                        f"Abandoning rip after {len(stalled_commands)} "
                                        f"stalled command(s) with no output. Skipping "
                                        f"{len(remaining)} remaining command(s)."
                                    )
                                # Report the untried commands as stalled too, so every
                                # title still reaches review instead of being stranded.
                                for skipped_idx in remaining:
                                    stalled_commands.add(skipped_idx)
                                    if title_error_callback:
                                        _safe_callback(
                                            title_error_callback,
                                            skipped_idx,
                                            _stall_reason(),
                                            label="title_error_callback",
                                        )
                                break

                            # Don't break — continue to next command
                            continue

                        logger.warning(
                            f"Rip command failed with {describe_rip_exit(process.returncode)}: "
                            f"{' '.join(cmd)}"
                        )
                        # Assigned, not appended: the loop below breaks on the
                        # first failure, so this is the one failure to report.
                        # A future writer must append to it instead.
                        combined_stderr = format_rip_failure(
                            title_index, process.returncode, cmd_lines
                        )
                        final_returncode = process.returncode
                        # If one fails in a loop, should we stop? Yes, probably.
                        if len(commands) > 1:
                            break

                    # Final fs check for this command.  process.wait() has
                    # returned (success *or* error exit) so MakeMKV is no longer
                    # writing; bypass the stability counter.
                    _check_for_completed_files(force=True)

                # End of all commands
                return (final_returncode, combined_stderr, stalled_commands)

            except Exception as e:
                logger.exception("Error in rip subprocess")
                proc = self._processes.get(job_id)
                if proc:
                    try:
                        proc.terminate()
                    except (ProcessLookupError, PermissionError) as term_err:
                        logger.debug(f"Could not terminate MakeMKV process: {term_err}")
                return (-1, str(e), set())
            finally:
                self._processes.pop(job_id, None)
                self._eject_preparers.pop(job_id, None)
                self._skipped_indices.pop(job_id, None)

        try:
            # Start ripping in thread
            last_async_fs_check = time.monotonic()

            with concurrent.futures.ThreadPoolExecutor() as executor:
                future = executor.submit(run_rip_with_streaming)

                # Poll the filesystem for title completion while ripping. This
                # runs even if MakeMKV stdout is block-buffered, and is the sole
                # signal that maps completion to a specific title.
                # Deliberately NOT FS_POLL_INTERVAL: this cadence is independent
                # of the reader loop's, and only the reader loop's poll may be
                # followed by a boundary abort. Tests shorten FS_POLL_INTERVAL
                # and leave this at 3 s, so the boundary decision is never raced
                # by an async poll. Unifying the two would couple them.
                while not future.done():
                    now = time.monotonic()
                    if now - last_async_fs_check >= 3.0:
                        await asyncio.to_thread(_check_for_completed_files)
                        last_async_fs_check = now

                    await asyncio.sleep(0.1)  # Yield to other tasks

                # Final filesystem check after process exits — force mode so
                # any title not yet fired by the stability counter is caught.
                await asyncio.to_thread(lambda: _check_for_completed_files(force=True))

                returncode, stderr, stalled = future.result()

            logger.debug(f"Rip completed with return code {returncode}")

            # Save the rip log for the diagnostics bundle.
            if log_dir and log_sections:
                _save_makemkv_log(log_dir / "rip.log", "\n".join(log_sections), append=log_append)

            # Checked before _cancelled_jobs: eject_abort populates BOTH sets, so
            # a cancel-first check would misreport every eject as a cancel.
            if job_id in self._ejected_jobs:
                # Not a failure: the user chose this. Titles that finished are
                # returned for matching; the caller routes the rest to REVIEW as
                # re-rippable and skips the per-title fallback.
                if not output_files:
                    output_files = list(glob_media(output_dir, "*.mkv"))
                logger.info(
                    f"Job {sanitize_log_value(job_id)}: rip stopped for disc eject; "
                    f"{len(output_files)} title(s) already ripped"
                )
                return RipResult(
                    success=True,
                    output_files=output_files,
                    aborted_for_eject=True,
                    profile_note=profile_note[0],
                )

            if job_id in self._cancelled_jobs:
                return RipResult(
                    success=False,
                    output_files=[],
                    error_message="Ripping cancelled by user",
                )

            if aborted_for_skip[0]:
                # Not a failure: the titles finished before the abort are kept,
                # and the caller's one-pass + per-title fallback re-rips the
                # still-missing (not-skipped) titles individually.
                if not output_files:
                    output_files = list(glob_media(output_dir, "*.mkv"))
                logger.info(
                    f"'all' pass aborted for a user skip: {len(output_files)} "
                    f"title(s) already ripped; remaining titles re-ripped per-title"
                )
                return RipResult(
                    success=True,
                    output_files=output_files,
                    aborted_for_skip=True,
                    profile_note=profile_note[0],
                )

            # Fallback: parse output_lines if thread didn't track any files
            if not output_files:
                for line in output_lines:
                    filepath = _extract_created_mkv(line, output_dir)
                    if filepath is not None:
                        output_files.append(filepath)

            stalled_list = sorted(stalled) if stalled else None

            if returncode != 0 and not stalled:
                license_error = detect_license_failure(*output_lines, stderr)
                return RipResult(
                    success=False,
                    output_files=output_files,
                    error_message=license_error or stderr or "Unknown error during ripping",
                    stalled_titles=stalled_list,
                    failure_reason=REGION_MISMATCH_FAILURE_REASON if region_mismatch[0] else None,
                )

            # Find all MKV files in output directory if none tracked
            if not output_files:
                output_files = list(glob_media(output_dir, "*.mkv"))

            if not output_files and not stalled and commands_run[0]:
                # makemkvcon exited cleanly having written nothing. That is a
                # failed rip, not a successful one with zero titles (#932).
                #
                # Deliberately "staging holds no MKV at all", not "this run
                # added nothing": the caller fails the whole job on a
                # non-stalled failure, so a per-title fallback or re-rip that
                # wrote nothing beside titles an earlier pass DID rip must stay
                # a success here. Those titles are still caught downstream
                # (reconcile_stuck_titles marks a fileless title FAILED, and a
                # re-rip routes it to review) without discarding the good ones.
                message = format_no_output_failure(
                    title_indices, returncode, output_lines, output_dir
                )
                logger.warning(f"Rip produced no output: {message}")
                return RipResult(success=False, output_files=[], error_message=message)

            if stalled:
                logger.warning(f"Ripping complete with {len(stalled)} stalled title(s) skipped")

            logger.info(f"Ripping complete: {len(output_files)} files created")
            return RipResult(
                success=True,
                output_files=output_files,
                stalled_titles=stalled_list,
                failure_reason=REGION_MISMATCH_FAILURE_REASON if region_mismatch[0] else None,
                profile_note=profile_note[0],
            )

        except Exception as e:
            logger.exception("Error during ripping")
            return RipResult(
                success=False,
                output_files=[],
                error_message=str(e),
            )

    def _run_backup_process(
        self, cmd: list[str], on_line: Callable[[str], None], job_id: int
    ) -> tuple[int, str]:
        """Run makemkvcon backup, streaming stdout to ``on_line``.

        A separate seam so tests can substitute it without a real subprocess.
        Runs in a thread (Windows asyncio subprocess workaround), matching how
        scan_disc and rip_titles already invoke MakeMKV.

        The process is registered in ``self._processes`` for the duration, so
        ``cancel()`` (and ``shutdown()``) can terminate a multi-hour backup the
        same way they terminate a rip.
        """
        collected: list[str] = []
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._processes[job_id] = proc
        try:
            for line in proc.stdout or []:
                if job_id in self._cancelled_jobs:
                    _terminate_proc(proc, label=f"backup job {job_id}")
                    break
                collected.append(line)
                on_line(line)
        finally:
            try:
                proc.wait()
            finally:
                self._processes.pop(job_id, None)
        return proc.returncode, "".join(collected)

    async def backup_disc(
        self,
        source: DiscSource | str,
        dest: Path,
        progress_callback: Callable[[float], None] | None = None,
        log_dir: Path | None = None,
        *,
        job_id: int = 0,
    ) -> BackupResult:
        """Write a full decrypted copy of the disc to ``dest``.

        Writes to ``<dest>.partial`` and renames on success, so a killed or
        crashed backup never leaves something that looks complete. A copy
        MakeMKV reports missing or damaged files in is a failure too. On failure
        the ``.partial`` is left in place: a partial backup of a dying disc has
        salvage value, and discarding it is the user's call.

        Every attempt starts from a clean ``<dest>.partial`` working directory,
        and this is REQUIRED, not merely tidy. Verified against MakeMKV 1.18.3
        on real hardware: a target directory that already exists is refused
        outright, even when it is empty, with ``MSG:5068 "Folder ... already
        contains a backup, please choose another folder"`` followed by
        ``Backup failed``. So a stale ``.partial`` left by a previous failed
        attempt is moved aside to ``<dest>.partial.previous`` before MakeMKV is
        launched; without that, every retry of a failed backup would die
        instantly on 5068. It also follows that this method must never
        pre-create the ``.partial`` itself: only ``dest.parent`` is created
        here. That keeps the most recent failed attempt
        around for salvage while dropping the older one: a disc that fails
        repeatedly would otherwise accumulate tens of gigabytes per attempt
        without bound. This debris is from a *failed* attempt, not a completed
        backup, so Engram's "never delete a backup" rule (which is about
        completed backups under the backup root) does not apply to it.

        Deliberately has no stall watchdog, unlike ``rip_titles``. A backup is
        a single sequential read of the whole disc with no per-title boundary
        to skip to, so the rip's "kill it and move to the next title" recovery
        has no analogue here. Cancellation is the escape hatch for an
        interactive user, and the job-level phase watchdog
        (``timeout_backing_up_seconds``) is the unattended backstop.
        """
        spec = _to_source_spec(source)
        # Every value interpolated into a log line below is user-influenced:
        # job_id arrives on an API path, and the paths derive from the
        # configured backup root and the disc's own metadata. A volume label
        # can carry CR/LF, which would let a crafted disc forge log entries
        # (py/log-injection), so they are sanitised once here and the safe
        # locals are what the log calls use.
        safe_job = sanitize_log_value(job_id)
        safe_spec = sanitize_log_value(spec)
        safe_dest = sanitize_log_value(dest)

        # Built before the lock is taken: an unusable source is a caller bug,
        # and there is no reason to make it queue behind a live drive operation.
        try:
            cmd = _build_backup_command(
                str(self.makemkv_path),
                spec,
                str(dest) + ".partial",
                min_length=self.min_title_length,
            )
        except ValueError as e:
            logger.error(f"Job {safe_job}: cannot back up from {safe_spec}: {e}")
            return BackupResult(success=False, error_message=str(e))

        partial = dest.with_name(dest.name + ".partial")

        lock = self._get_source_lock(source)
        if lock.locked():
            logger.warning(
                f"Source {source} is already in use by another MakeMKV operation, "
                f"waiting for it to finish"
            )

        # Source AND destination: see _get_dest_lock for why the source lock
        # alone lets two drives race on one .partial. Source first, always, so
        # the lock ordering is consistent everywhere.
        dest_lock = self._get_dest_lock(dest)
        if dest_lock.locked():
            logger.warning(
                f"Backup destination {safe_dest} is already being written by "
                f"another job, waiting for it to finish"
            )

        async with lock, dest_lock:
            self._cancelled_jobs.discard(job_id)

            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                logger.error(
                    f"Job {safe_job}: could not create {sanitize_log_value(dest.parent)}: {e}",
                    exc_info=True,
                )
                return BackupResult(success=False, error_message=str(e))

            previous = dest.with_name(dest.name + ".partial.previous")
            if partial.exists():
                if previous.exists():
                    if previous.is_dir():
                        shutil.rmtree(previous)
                    else:
                        previous.unlink()  # a DVD's partial is one image file
                    logger.info(
                        f"Job {safe_job}: discarding older stale partial: "
                        f"{sanitize_log_value(previous)}"
                    )
                partial.rename(previous)
                logger.info(
                    f"Job {safe_job}: moved stale partial "
                    f"{sanitize_log_value(partial)} aside to {sanitize_log_value(previous)}"
                )

            logger.info(f"Job {safe_job}: backing up disc: {sanitize_log_value(' '.join(cmd))}")

            def on_line(line: str) -> None:
                pct = _parse_backup_progress(line)
                if pct is not None and progress_callback is not None:
                    _safe_callback(progress_callback, pct, label="backup progress callback")

            try:
                returncode, output = await asyncio.to_thread(
                    self._run_backup_process, cmd, on_line, job_id
                )
            except FileNotFoundError:
                logger.error(f"MakeMKV not found at: {self.makemkv_path}")
                return BackupResult(
                    success=False, error_message=f"MakeMKV not found at {self.makemkv_path}"
                )
            except Exception as e:
                logger.exception(f"Job {safe_job}: error during disc backup")
                return BackupResult(success=False, error_message=str(e))

            if log_dir is not None and output:
                # Same per-job log directory the scan and rip paths write into.
                _save_makemkv_log(Path(log_dir) / "backup.log", output)

            if job_id in self._cancelled_jobs:
                self._cancelled_jobs.discard(job_id)
                logger.info(f"Job {safe_job}: backup cancelled by user")
                return BackupResult(success=False, error_message="Backup cancelled by user")

            incomplete = _incomplete_backup_reason(output)
            if returncode != 0 or incomplete or not partial.exists():
                reason = (
                    incomplete or _last_msg_text(output) or f"makemkvcon backup exited {returncode}"
                )
                kept_note = ""
                if partial.exists():
                    kept_note = (
                        f" The partial backup at {sanitize_log_value(partial)} "
                        f"was kept for salvage."
                    )
                logger.error(
                    f"Job {safe_job}: backup failed: {sanitize_log_value(reason)}.{kept_note}"
                )
                return BackupResult(success=False, error_message=reason)

            try:
                if dest.exists():
                    # Destination appeared while we were copying (another attempt
                    # finished first). Keep the existing directory as the usable
                    # backup and leave ours at `partial` untouched: it is not
                    # deleted, per the "most recent stale partial is preserved"
                    # rule above, and the next attempt will move it aside.
                    logger.warning(
                        f"Job {safe_job}: {safe_dest} already exists; keeping it. "
                        f"Our own copy is orphaned at {sanitize_log_value(partial)}."
                    )
                    return BackupResult(success=True, dest=dest, already_existed=True)
                if partial.is_file():
                    # MakeMKV writes a DVD's backup as one ISO file, with the
                    # name it was given, and opens a file as an image only when
                    # it is named .iso. A backup is a folder everywhere else
                    # (reuse, relocation, imports), so the image goes in one,
                    # filled before it takes the final name: a crash here never
                    # leaves an empty folder that looks like a backup.
                    folder = dest.with_name(dest.name + ".partial.folder")
                    folder.mkdir(exist_ok=True)
                    partial.rename(folder / f"{dest.name}.iso")
                    folder.rename(dest)
                else:
                    partial.rename(dest)
            except OSError as e:
                logger.error(f"Job {safe_job}: could not finalize backup: {e}", exc_info=True)
                return BackupResult(success=False, error_message=str(e))

            logger.info(f"Job {safe_job}: backup complete at {safe_dest}")
            return BackupResult(success=True, dest=dest)

    def skip_title_index(self, job_id: int, title_index: int) -> None:
        """Register a title_index to skip in the per-title rip loop for a job."""
        self._skipped_indices.setdefault(job_id, set()).add(title_index)

    def unskip_title_index(self, job_id: int, title_index: int) -> None:
        """Remove a previously-registered skip (no-op if absent)."""
        s = self._skipped_indices.get(job_id)
        if s:
            s.discard(title_index)

    def cancel(self, job_id: int) -> None:
        """Cancel ripping for a specific job."""
        self._cancelled_jobs.add(job_id)
        proc = self._processes.get(job_id)
        if proc:
            try:
                proc.terminate()
            except (ProcessLookupError, PermissionError) as e:
                logger.debug(f"Could not terminate MakeMKV process for job {job_id}: {e}")

    def eject_abort(self, job_id: int) -> None:
        """Stop ripping because the user ejected the disc, keeping finished titles.

        Blocking (the preparer globs and stats the staging dir under the rip's
        filesystem lock, which the rip thread holds during its own polls): run
        via ``asyncio.to_thread`` from async callers so the event loop is never
        blocked.

        Runs the job's registered eject preparer FIRST, before cancel() kills
        MakeMKV: the preparer takes a final completion poll while the rip is
        still writing, which the cleanup path depends on to tell a title that
        just finished from one that is still being written. Polling after the
        kill would be useless, because by then nothing is distinguishable.

        Then adds the job to _ejected_jobs (read by the return path) and to
        _cancelled_jobs (read by the reader loop, which already terminates the
        subprocess and breaks out of the command loop). The caller is
        responsible for the physical eject and for routing unfinished titles
        to REVIEW.
        """
        prepare = self._eject_preparers.get(job_id)
        if prepare is not None:
            prepare()
        self._ejected_jobs.add(job_id)
        self.cancel(job_id)

    async def shutdown(self, grace: float = 5.0) -> None:
        """Drain all tracked MakeMKV subprocesses on server shutdown.

        Marks every active job cancelled, then terminates (escalating to SIGKILL)
        each subprocess off the event loop so no makemkvcon survives shutdown.
        """
        # Snapshot first: the rip thread's finally-block pops from _processes
        # concurrently, and its .pop(..., None) already tolerates a missing key.
        procs = list(self._processes.items())
        if not procs:
            return
        logger.info(f"Draining {len(procs)} MakeMKV subprocess(es) on shutdown")
        for job_id, _ in procs:
            self._cancelled_jobs.add(job_id)
        await asyncio.gather(
            *(
                asyncio.to_thread(_terminate_proc, proc, grace, label=f"job {job_id}")
                for job_id, proc in procs
            )
        )
        self._processes.clear()
        self._cancelled_jobs.clear()
        self._ejected_jobs.clear()
        self._skipped_indices.clear()

    def java_was_missing(self, job_id: int) -> bool:
        """Whether this job's last scan needed a Java runtime MakeMKV could not find."""
        return job_id in self._java_missing_jobs

    def _parse_disc_info(self, output: str) -> tuple[list[TitleInfo], str]:
        """Parse MakeMKV robot-mode output to extract title information and disc name.

        MakeMKV output format (robot mode):
            CINFO:2,0,"Disc display name"   (disc-level title, attr 2)
            TINFO:0,2,0,"Title name"
            TINFO:0,9,0,"1:30:45"  (duration)
            TINFO:0,10,0,"12.5 GB"  (size)
            TINFO:0,8,0,"24"  (chapter count)
            TINFO:0,27,0,"Show - Season 3_t00.mkv"  (suggested output filename)

        Returns:
            (titles, disc_name) where disc_name is the CINFO:2 value (empty string if absent)
        """
        titles: dict[int, TitleInfo] = {}
        disc_name = ""
        # (title, stream) -> {"type": SINFO attr-1 code, "lang": attr-3 value}. Filled
        # per line and classified after the loop: attr order is not guaranteed.
        streams: dict[tuple[int, int], dict[str, str]] = {}

        for line in output.split("\n"):
            line = line.strip()

            # Stream info: SINFO:<title>,<stream>,<attr>,<code>,"<value>"
            if line.startswith("SINFO:"):
                match = re.match(r"SINFO:(\d+),(\d+),(\d+),(\d+),\"(.*)\"", line)
                if match:
                    key = (int(match.group(1)), int(match.group(2)))
                    attr_id = int(match.group(3))
                    if attr_id == 1:  # Stream type, keyed on its numeric code
                        streams.setdefault(key, {})["type"] = match.group(4)
                    elif attr_id == 3:  # Stream language code (ISO 639-2)
                        streams.setdefault(key, {})["lang"] = match.group(5)
                continue

            # Capture disc display name from CINFO attr 2
            if line.startswith("CINFO:"):
                match = re.match(r"CINFO:(\d+),\d+,\"(.*)\"", line)
                if match and int(match.group(1)) == 2:
                    disc_name = match.group(2)
                continue

            # Parse TINFO lines
            if line.startswith("TINFO:"):
                match = re.match(r"TINFO:(\d+),(\d+),\d+,\"(.*)\"", line)
                if match:
                    title_idx = int(match.group(1))
                    attr_id = int(match.group(2))
                    value = match.group(3)

                    if title_idx not in titles:
                        titles[title_idx] = TitleInfo(
                            index=title_idx,
                            duration_seconds=0,
                            size_bytes=0,
                            chapter_count=0,
                        )

                    title = titles[title_idx]

                    if attr_id == 2:  # Name
                        title.name = value
                    elif attr_id == 9:  # Duration (H:MM:SS)
                        title.duration_seconds = self._parse_duration(value)
                    elif attr_id == 10:  # Size, rounded for display (e.g., "7.0 GB")
                        if not title.size_bytes:
                            title.size_bytes = self._parse_size(value)
                    elif attr_id == 11:  # Size in exact bytes; wins over the rounded attr 10
                        try:
                            title.size_bytes = int(value)
                        except ValueError:
                            # Malformed exact size: keep whatever attr 10 set.
                            pass
                    elif attr_id == 8:  # Chapter count
                        try:
                            title.chapter_count = int(value)
                        except ValueError:
                            pass
                    elif attr_id == 16:  # Source filename (e.g., "00001.m2ts")
                        title.source_filename = value
                    elif attr_id == 19:  # Video resolution name (e.g., "1920x1080")
                        title.video_resolution = self._parse_resolution(value)
                    elif attr_id == 25:  # Segment count
                        try:
                            title.segment_count = int(value)
                        except ValueError:
                            pass
                    elif attr_id == 26:  # Segment map (e.g., "1,2,3,4,5")
                        title.segment_map = value
                    elif attr_id == 27:  # Suggested output filename (e.g., "Show - S3_t00.mkv")
                        title.disc_title = value
                    elif attr_id == 49:  # Comment; other comments exist, so match exactly
                        title.makemkv_pick = value == MAIN_FEATURE_COMMENT
                    # attr 28 is MakeMKV's METADATA language, not the audio language:
                    # a title whose only audio is Osage still reports "eng" there. The
                    # audio language comes from SINFO attr 3 above (issue #241).

        for (title_idx, _stream_idx), stream in sorted(streams.items()):
            title = titles.get(title_idx)
            if title is None:
                continue
            lang = normalize_language(stream.get("lang"))
            if stream.get("type") == _SINFO_AUDIO:
                title.audio_languages.append(lang)
            elif stream.get("type") == _SINFO_SUBTITLES:
                title.subtitle_languages.append(lang)

        return list(titles.values()), disc_name

    def _parse_resolution(self, res_str: str) -> str:
        """Parse resolution string to standard label."""
        if not res_str:
            return ""

        # MakeMKV often returns "1920x1080 (16:9)" or just "1920x1080"
        match = re.search(r"(\d+)x(\d+)", res_str)
        if match:
            width = int(match.group(1))
            height = int(match.group(2))

            if width >= 3800 or height >= 2100:
                return "4K"
            if width >= 1900 or height >= 1000:
                return "1080p"
            if width >= 1200 or height >= 700:
                return "720p"
            if height >= 570 or height == 480:
                return "480p"  # DVD
            if height == 576:
                return "576p"  # PAL DVD

        return "Unknown"

    def _parse_duration(self, duration_str: str) -> int:
        """Parse duration string (H:MM:SS) to seconds."""
        parts = duration_str.split(":")
        try:
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            return int(parts[0])
        except ValueError:
            return 0

    def _parse_size(self, size_str: str) -> int:
        """Parse size string (e.g., '12.5 GB') to bytes."""
        match = re.match(r"([\d.]+)\s*(GB|MB|KB|B)", size_str, re.IGNORECASE)
        if not match:
            return 0

        value = float(match.group(1))
        unit = match.group(2).upper()

        # MakeMKV reports sizes in decimal SI units (1 GB = 10^9 bytes, not 2^30)
        multipliers = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3}
        return int(value * multipliers.get(unit, 1))
