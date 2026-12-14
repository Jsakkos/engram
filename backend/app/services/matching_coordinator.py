"""Matching Coordinator - Episode matching, subtitle download, and DiscDB assignment.

Extracted from JobManager to isolate matching concerns.
"""

import asyncio
import inspect
import json
import logging
import re
import subprocess
import time
import weakref
from collections import defaultdict
from collections.abc import Coroutine
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.core.curator import curator as episode_curator
from app.core.discdb_classifier import DiscDbTitleMapping
from app.core.episode_codes import (
    episode_parts,
    format_episode_code,
    is_multi_episode,
    parse_episode_code,
)
from app.core.episode_namespace import from_tmdb_code, namespace_context
from app.core.episode_runtime import (
    EPISODE_DURATION_OVER_TOLERANCE_MIN,
    EPISODE_DURATION_UNDER_TOLERANCE_MIN,
    conjoined_episode_count,
    duration_matches_episode_runtime,
    matches_disc_episode_group,
    matches_sibling_episode_duration,
)
from app.core.errors import MatchingError
from app.core.languages import language_name
from app.core.log_context import job_log_context
from app.core.match_language import current_match_language, match_language_context
from app.core.security import sanitize_log_value
from app.database import async_session
from app.matcher.audio_streams import (
    AudioPlan,
    follows_auto_pick,
    plan_audio,
    probe_audio_streams,
)
from app.matcher.numbering_scheme import SCHEME_DIVERGENT, SCHEME_TMDB_AIRED
from app.matcher.subtitle_utils import (
    AUDIO_LANGUAGE_ERROR_CODE,
    REFERENCES_UNREADABLE_ERROR_CODE,
    language_refusal_details,
)
from app.models import DiscJob, JobState
from app.models.disc_job import DiscTitle, TitleState
from app.services.event_broadcaster import EventBroadcaster
from app.services.identity_prompts import prompt_kind
from app.services.job_state_machine import JobStateMachine
from app.services.ripping_helpers import find_staging_file

logger = logging.getLogger(__name__)

# Stricter matcher parameters for the "deep re-match" conflict path: sample more
# audio chunks (vs the default 10) for more robust votes + a clearer score gap,
# and require more matched chunks before accepting (vs the default 2).
# Deep re-match depths must be lattice levels (see canonical_scan_points):
# canonical_scan_points snaps ANY requested depth to a lattice level, so a
# non-lattice constant silently realizes onto a different grid — requested !=
# realized — causing ladder dedup/exhaustion bookkeeping and pass counters to lie.
STRICT_SCAN_POINTS = 37
STRICT_MIN_VOTES = 4

# The episode-runtime windows (and why they are asymmetric) live in
# app.core.episode_runtime, shared with the pre-rip short-title filter so a track
# that filter keeps is judged by the same windows here.
_duration_matches_episode_runtime = duration_matches_episode_runtime
_conjoined_episode_count = conjoined_episode_count


async def matched_episode_sibling_minutes(session, job_id: int, title_id: int) -> list[float]:
    """Durations (minutes) of the job's OTHER tracks already matched to an episode.

    Feeds ``matches_sibling_episode_duration``: the extras pre-filter must not call
    a track an extra on runtime grounds when it is as long as tracks on the same
    disc that are known episodes (#770).
    """
    result = await session.execute(
        select(DiscTitle).where(DiscTitle.job_id == job_id, DiscTitle.id != title_id)
    )
    return [
        t.duration_seconds / 60
        for t in result.scalars().all()
        if t.state in (TitleState.MATCHED, TitleState.COMPLETED)
        and not t.is_extra
        and t.duration_seconds
        and parse_episode_code(t.matched_episode)
    ]


async def disc_title_durations(session, job_id: int) -> list[tuple[int, int]]:
    """``(title_id, duration_seconds)`` for every track of the job.

    Feeds ``matches_disc_episode_group``: unlike the matched-sibling evidence this
    needs no track to have matched yet, which is the first-pass case where TMDB's
    runtime is wrong for the whole disc (#801).
    """
    result = await session.execute(
        select(DiscTitle.id, DiscTitle.duration_seconds).where(DiscTitle.job_id == job_id)
    )
    return [(title_id, seconds) for title_id, seconds in result.all() if seconds]


# Scan depth for a track the runtime pre-filter admitted as conjoined. A confident
# multi-episode verdict needs more than MIN_SCAN_POINTS_PER_RUN * runs + 1 scan points
# (see app.matcher.multi_episode), so the default 10 confirms at most two runs and a
# three-segment cartoon track never confirms. 19 is the next scan-lattice level, so
# the first 10 transcripts are reused.
CONJOINED_SCAN_POINTS = 19


def _scan_points_for_hint(num_points: int | None, conjoined_hint: int | None) -> int | None:
    """Deepen the scan for a hinted conjoined track; never make a requested scan shallower."""
    if not conjoined_hint:
        return num_points
    if num_points is None or num_points < CONJOINED_SCAN_POINTS:
        return CONJOINED_SCAN_POINTS
    return num_points


# ASR-preferred episode precedence: ASR always runs and is authoritative at or
# above this confidence. Only below it do we defer to a DiscDB episode mapping —
# DiscDB numbers episodes by physical disc order, not aired order, so it is a
# last-resort fallback, never a competitor to a usable ASR match.
DISCDB_FALLBACK_ASR_FLOOR = 0.5

# Season component of a matched_episode code ("S03E07" → 3). Used via
# ``.match`` — PREFIX-anchored only: non-episode values like "extra"/None don't
# parse and are ignored by the season-pin convergence rule, but a string that
# merely STARTS with an episode code would (matched_episode is matcher-emitted,
# so that's fine in practice). Tolerant of zero-padding, same as
# _same_episode_code below and the shared parser in app/core/episode_codes.py.
_SEASON_FROM_EP_CODE_RE = re.compile(r"[Ss](\d{1,3})[Ee]\d{1,3}")


def _same_episode_code(a: str | None, b: str | None) -> bool:
    """True if two codes claim any episode in common, tolerant of zero-padding.

    The matcher emits canonical "S01E09" but user/discdb codes may be unpadded
    ("S1E9"), so compare parsed ``(season, episode)`` pairs rather than strings.

    Overlap, not equality, because a code can name several episodes. "S01E02" and
    "S01E01-E03" are not the same code, but they do claim E02 between them, and
    the caller is asking "has another track on this disc already taken this?".
    A prefix-anchored regex compared only the FIRST episode of each, so a
    combined track hid every episode after its first from that question.
    """
    if not a or not b:
        return False
    pa = parse_episode_code(a)
    pb = parse_episode_code(b)
    if pa is None or pb is None:
        return a.strip().upper() == b.strip().upper()
    if pa[0] != pb[0]:
        return False
    return bool(set(pa[1]) & set(pb[1]))


# Module-level cache for fpcalc detection results.
# `detect_fpcalc()` is deterministic within a process (the binary doesn't appear
# or disappear mid-run), but each invocation runs up to 6 subprocess probes with
# 10s timeouts each. Without caching, a 22-title disc with semaphore=3 would
# trigger up to 66 parallel probe storms. `None` means "no path detected".
# Sentinel value `_UNSET` distinguishes "haven't tried yet" from "tried and got None".
_UNSET: object = object()
_fpcalc_path_cache: str | None | object = _UNSET
_ffmpeg_path_cache: str | None | object = _UNSET


async def _resolve_fpcalc_path(cfg_path: str | None) -> str | None:
    """Return the fpcalc binary path, preferring explicit config over auto-detect.

    Auto-detect results are cached at module level so a multi-title rip doesn't
    re-run the (blocking, multi-subprocess) probe for every title.
    """
    if cfg_path:
        return cfg_path
    global _fpcalc_path_cache
    if _fpcalc_path_cache is not _UNSET:
        return _fpcalc_path_cache  # type: ignore[return-value]
    from app.api.validation import detect_fpcalc

    detected = await asyncio.to_thread(detect_fpcalc)
    _fpcalc_path_cache = detected.path if detected.found else None
    return _fpcalc_path_cache  # type: ignore[return-value]


async def _resolve_ffmpeg_path(cfg_path: str | None) -> str | None:
    """Return the ffmpeg binary path (backs the chromaprint pre-decode fallback).

    Prefers explicit config over auto-detect; caches the detect result at module
    level so a multi-title rip doesn't re-probe per title (same rationale as
    `_resolve_fpcalc_path`).
    """
    if cfg_path:
        return cfg_path
    global _ffmpeg_path_cache
    if _ffmpeg_path_cache is not _UNSET:
        return _ffmpeg_path_cache  # type: ignore[return-value]
    from app.api.validation import detect_ffmpeg

    detected = await asyncio.to_thread(detect_ffmpeg)
    _ffmpeg_path_cache = detected.path if detected.found else None
    # NOTE: the cache is frozen for the process lifetime. If detection misses here
    # (ffmpeg absent at first probe), a later config change that sets ffmpeg_path
    # takes effect only after a restart — same limitation as _fpcalc_path_cache.
    return _ffmpeg_path_cache  # type: ignore[return-value]


# Maps DiscTitle.match_source (the internal label, e.g. "engram", "discdb",
# "ai_llm") onto FingerprintContribution.match_source, which is constrained to
# the documented set 'engram_asr' | 'engram_discdb' | 'bootstrap' | 'user_review'.
_MATCH_SOURCE_TO_CONTRIB: dict[str, str] = {
    "engram": "engram_asr",
    "engram_chromaprint": "engram_chromaprint_corroboration",
    "discdb": "engram_discdb",
    "ai_llm": "engram_asr",
    "user": "user_review",
}


class FileWaitResult(StrEnum):
    """Outcome of waiting for a ripped title file to finalize on disk."""

    READY = "ready"  # Complete, or stable at a plausible size — safe to match.
    TRUNCATED = "truncated"  # Stable far below the scanned size — an aborted rip.
    TIMEOUT = "timeout"  # Never stabilized within the timeout budget.


# A ripped file that has stopped growing for this long is treated as final by
# the ripper even if it is smaller than the disc-scan size estimate. Comfortably
# longer than MakeMKV's longest mid-title write pause (a few seconds while it
# retries a marginal sector) but a tiny fraction of the old size-proportional
# timeout that let a truncated title wedge a job for hours.
TRUNCATED_STABLE_GRACE_SECONDS = 90.0

# Fast path: once a stable file reaches this fraction of the scanned size we
# accept it as complete without waiting out the grace window.
READY_SIZE_RATIO = 0.85

# A file that stops growing below this fraction of the scanned size is judged a
# truncated/aborted rip (e.g. an uncorrectable disc read error) rather than a
# legitimately small title.
TRUNCATED_SIZE_RATIO = 0.5

# The size ratios above compare against MakeMKV's scan size, which on a Blu-ray
# is the source m2ts: a transport stream muxed at a fixed rate and padded with
# null packets that the MKV remux drops. A low-bitrate title (animation) can
# remux to half its scan size or less (Bluey S2: 440s titles scan at ~1.84 GB
# and rip to ~880 MB, #912), so size alone cannot tell a complete rip from an
# aborted one. Instead the file is asked for media near the end of the scanned
# duration: a stable file with packets past COMPLETE_DURATION_RATIO of it is
# complete, whatever its size.
#
# The header's Duration is no evidence (ffprobe's format=duration reports the
# full length for a file cut off at 40%), so the probe seeks to
# PROBE_SEEK_RATIO of the scanned duration and reads real packet timestamps. A
# truncated file cannot seek there and lands where its data ends instead.
PROBE_SEEK_RATIO = 0.9
COMPLETE_DURATION_RATIO = 0.8


def _probe_timestamp_near(path: Path, seek_seconds: float) -> float | None:
    """Furthest packet timestamp ffprobe reads after seeking to ``seek_seconds``.

    Returns None when ffprobe is missing, fails, or yields no timestamps.
    Never raises: the caller then falls back to the size heuristics.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-read_intervals",
        f"{max(seek_seconds, 0.0):.3f}%+#50",
        "-show_entries",
        "packet=pts_time",
        "-of",
        "csv=p=0",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug(f"[MATCH] ffprobe could not read packets of {path.name}: {e}")
        return None
    if result.returncode != 0:
        return None
    furthest: float | None = None
    for line in result.stdout.splitlines():
        try:
            pts = float(line.strip().strip(","))
        except ValueError:
            continue  # "N/A" or an empty line
        if furthest is None or pts > furthest:
            furthest = pts
    return furthest


INCOMPLETE_RIP_MESSAGE = (
    "Incomplete rip: the ripped file is far smaller than the disc-scan size "
    "estimate, which usually means an uncorrectable disc read error aborted the "
    "rip. Clean the disc and re-rip this title."
)

# Automatic re-rip attempt cap (Feature C). After this many auto/manual re-rips a
# title stays in review but stops auto-triggering on reinsert (rerip_eligible=False).
RERIP_MAX_ATTEMPTS = 2

# match_details["error"] codes that mean "the rip itself failed" — these titles
# are eligible for single-track re-rip after a clean & reinsert.
RIP_FAILURE_ERROR_CODES = frozenset({"incomplete_rip", "rip_stalled", "rip_ejected"})

# A track that is, or might be, several conjoined episodes. Parked for a human:
# auto-organizing it under one of its codes would silently lose the others. A
# confirmed verdict pre-fills the combined code (S01E01-E03) for them to confirm.
MULTI_EPISODE_ERROR_CODE = "multi_episode_detected"

# A match against a reference season the pack marks as numbered differently from
# TMDB (broadcast half-hours instead of segments) that no crosswalk translated.
# Its code is in the pack's numbering, which TMDB uses for an unrelated episode,
# so it is held for a human rather than filed (#760).
NUMBERING_DIVERGENT_ERROR_CODE = "numbering_divergent"

# REVIEW reasons a deeper matcher pass cannot fix: never auto re-match these.
# Defined here rather than in finalization_coordinator because that module imports
# this one, and both the conflict re-match below and the review escalation there
# need the rule. One definition, no import cycle.
_NON_REMATCHABLE_REVIEW_ERRORS = {
    "file_exists",
    "subtitle_download_failed",
    # A conjoined multi-episode track: re-matching cannot change what the file
    # holds, and the rerun would overwrite the reviewer-facing message (#622).
    MULTI_EPISODE_ERROR_CODE,
    # The matcher refused the title: too few reference subtitles held any text. A
    # deeper scan against the same references cannot change that.
    REFERENCES_UNREADABLE_ERROR_CODE,
    # A deeper scan against the same half-hour corpus returns the same half-hour
    # number; only a person (or a crosswalked pack) can translate it.
    NUMBERING_DIVERGENT_ERROR_CODE,
    # The track's audio is another language (or absent): a deeper scan of the same
    # audio cannot change that (#241).
    AUDIO_LANGUAGE_ERROR_CODE,
} | set(RIP_FAILURE_ERROR_CODES)


def _is_rematchable_review(t) -> bool:
    """A REVIEW title whose low confidence a denser matcher pass could plausibly fix.

    Excludes extras (not episodes) and titles parked in REVIEW for non-matching
    reasons (organization conflicts, missing reference subtitles): re-running the
    audio matcher on those just wastes a pass.
    """
    if t.state != TitleState.REVIEW or t.is_extra:
        return False
    if t.match_details:
        try:
            details = json.loads(t.match_details)
        except (json.JSONDecodeError, TypeError):
            details = None
        if isinstance(details, dict):
            if details.get("error") in _NON_REMATCHABLE_REVIEW_ERRORS:
                return False
            if details.get("auto_sorted") == "extras":
                return False
            # Force-advanced (watchdog) or user-skipped: a deliberate hand-to-human,
            # and re-matching would undo it and risk re-entering a stuck state.
            if details.get("forced_review"):
                return False
            # A confident match held only because its script is uncalibrated: a
            # deeper scan would find the same episode and still be held.
            if details.get("uncalibrated_language"):
                return False
    return True


# A confident ASR match the disc's own TheDiscDB / disc-network mapping
# contradicts: another episode, or an episode for a title the mapping does not
# list as one. Held for a person with both candidates. Re-matchable on purpose:
# a denser pass that comes back agreeing with the mapping settles it.
DISCDB_DISAGREEMENT_ERROR_CODE = "discdb_disagreement"

# TheDiscDB title types that name content. Any other type says "not an
# episode": an extra, a title the contributor left untyped (duplicate
# playlists, menus, bonus material), or a type this list doesn't know.
DISCDB_CONTENT_TYPES = frozenset({"Episode", "MainMovie"})


def _mapping_source(mapping) -> str:
    """A mapping's provenance: "discdb" (TheDiscDB) or "network_disc" (disc network).

    Old persisted mappings predate the field; getattr keeps them on "discdb".
    """
    return getattr(mapping, "source", "discdb") or "discdb"


def _discdb_origin(source: str) -> str:
    """The reviewer-facing name of a mapping's provenance."""
    return "disc network" if source == "network_disc" else "TheDiscDB"


def _apply_discdb_disagreement(
    title: "DiscTitle", disagreement: dict, conjoined_hint: int | None = None
) -> None:
    """Write a mapping disagreement into a held title's match_details.

    An error the matcher already set keeps the error slot (and its message); the
    two candidates are recorded either way. When the mapping names an episode it
    is kept in discdb_match_details too, the plain form try_discdb_assignment
    stores, so the review's match-source toggle can apply it; but not for a
    conjoined track, which a single episode code must never be committed for
    (as with the disc-order fallback).
    """
    details = _title_details(title)
    if details.get("error"):
        details["discdb_disagreement"] = disagreement["discdb_disagreement"]
    else:
        details.update(disagreement)
    title.match_details = json.dumps(details)
    record = disagreement["discdb_disagreement"]
    if record.get("discdb_episode") and not conjoined_hint:
        title.discdb_match_details = json.dumps(
            {
                "source": record["discdb_source"],
                "episode_title": record.get("discdb_episode_title"),
                "matched_episode": record["discdb_episode"],
            }
        )


def _combined_mapping_review_details(details: dict, origin: str, episode_code: str) -> dict:
    """Review note for a DiscDB or network mapping that claims several episodes.

    Carries the mapping's own keys and adds the multi-episode error, which is in
    the finalizer's non-rematchable set, so escalation and conflict detection leave
    the pre-filled combined code for a person to confirm.
    """
    parsed = parse_episode_code(episode_code)
    count = len(parsed[1]) if parsed else 0
    return {
        **details,
        "error": MULTI_EPISODE_ERROR_CODE,
        "message": (
            f"{origin} lists this track as {count} episodes ({episode_code}). "
            "Confirm the combined assignment, or assign it differently."
        ),
    }


def _is_multi_episode_result(match_details: dict | None) -> bool:
    """True when the ASR verdict says this file holds several conjoined episodes.

    Reads the matcher's own result dict rather than the persisted column, so
    callers can consult it before ``title.match_details`` is written and after a
    fallback has overwritten it.
    """
    if not isinstance(match_details, dict):
        return False
    verdict = match_details.get("multi_episode")
    return bool(isinstance(verdict, dict) and verdict.get("is_multi_episode"))


def _contribution_season_episode(job, matched_episode: str | None) -> tuple[int, int] | None:
    """(season, episode) in TMDB numbering for a fingerprint contribution, or None.

    The network is TMDB-keyed, so a TheTVDB-numbered job's code is translated through
    its persisted crosswalk first; None means no 1:1 TMDB equivalent (skip).
    """
    from app.core.episode_namespace import to_tmdb_code

    code = to_tmdb_code(
        getattr(job, "episode_namespace", None),
        getattr(job, "episode_crosswalk_json", None),
        matched_episode,
    )
    parsed = parse_episode_code(code) if code else None
    return (parsed[0], parsed[1][0]) if parsed else None


def _may_contribute_fingerprint(
    matched_episode: str | None, conjoined_hint: int | None, match_details: dict | None
) -> bool:
    """Whether a matched track may be published to the fingerprint network.

    A fingerprint row names exactly one episode. A track that holds several has no
    honest single-episode label, and publishing it under one code would teach every
    other user that this audio IS that episode. Three signals can say so: the
    runtime pre-filter hint, the chunk-vote verdict, and a combined code already in
    matched_episode. Keeping them in one rule means a future writer of a combined
    code before the enqueue cannot slip past it.

    A match held as ``numbering_divergent`` is refused too: its code is in the
    pack's half-hour numbering, which TMDB uses for an unrelated segment, and the
    enqueue runs before the hold (#760).
    """
    return bool(
        matched_episode
        and not conjoined_hint
        and not _is_multi_episode_result(match_details)
        and not is_multi_episode(matched_episode)
        and not _is_untranslated_segmented_result(match_details)
    )


def _is_untranslated_segmented_result(details: dict | None) -> bool:
    """A match against a segmented half-hour pack that no crosswalk translated."""
    return (
        isinstance(details, dict)
        and details.get("numbering_scheme") == SCHEME_DIVERGENT
        and details.get("numbering_segmented") is True
    )


def _title_details(title: "DiscTitle") -> dict:
    """The title's persisted match_details as a dict ({} when absent or unparseable)."""
    if not title.match_details:
        return {}
    try:
        parsed = json.loads(title.match_details)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _apply_unreadable_references_review(title: "DiscTitle") -> bool:
    """Park a title the matcher refused for lack of usable references. True if it did.

    The matcher refuses a season with fewer than two reference subtitles that hold
    any text. There were no votes, so neither an episode suggestion nor a
    runtime-based multi-episode message describes the track; the reviewer needs to
    know the references are the problem, and which way: a season with too few
    subtitles to tell episodes apart, or subtitles that could not be read.
    """
    details = _title_details(title)
    if details.get("error") != REFERENCES_UNREADABLE_ERROR_CODE:
        return False
    title.state = TitleState.REVIEW
    usable = details.get("usable_references")
    total = details.get("total_references")
    counts_known = isinstance(usable, int) and isinstance(total, int)
    if counts_known and usable == total:
        noun = "subtitle is" if usable == 1 else "subtitles are"
        details["message"] = (
            f"Only {usable} reference {noun} available for this season, too few to "
            "tell its episodes apart, so this track could not be matched by its "
            "dialogue. Assign the episode by hand."
        )
    else:
        counts = f" (only {usable} of {total} had any text)" if counts_known else ""
        details["message"] = (
            f"The reference subtitles for this season could not be read{counts}, so "
            "this track could not be matched by its dialogue. Assign the episode by hand."
        )
    title.match_details = json.dumps(details)
    return True


_RIP_LEFT_OUT_HINT = (
    " The disc also has {language} audio, but MakeMKV's language settings left it out of the rip."
)


def _rip_left_out_hint(language: str) -> str:
    return _RIP_LEFT_OUT_HINT.format(language=language_name(language))


def _plan_file_audio(file_path: Path) -> AudioPlan:
    """The English audio plan for a ripped file (same memoized probe the matcher uses)."""
    return plan_audio(probe_audio_streams(file_path), "en")


def _may_fingerprint(plan: AudioPlan) -> bool:
    """Whether fpcalc on the whole file fingerprints the stream lookups now use.

    fpcalc picks its own stream (the default-flagged one), while matching and the
    chromaprint lookup windows use the planned stream. On a disc whose default
    track is a dub they differ, and contributing would teach the shared network
    the dub's fingerprint under an episode every lookup sends English for (#241).
    """
    return follows_auto_pick(plan)


def _chromaprint_is_current(title: "DiscTitle", file_path: Path) -> bool:
    """Whether the stored fingerprint was taken from this file as it now stands.

    The conflict ladder re-matches a track several times, and every pass that lands
    MATCHED reached the extraction again: a DTS-HD track costs a full ffmpeg decode
    each time (#976). A file written after the extraction (a re-rip under the same
    name) is fingerprinted afresh.
    """
    extracted_at = getattr(title, "chromaprint_extracted_at", None)
    if not (getattr(title, "chromaprint_blob", None) and extracted_at):
        return False
    if extracted_at.tzinfo is None:  # SQLite hands datetimes back naive
        extracted_at = extracted_at.replace(tzinfo=UTC)
    try:
        modified = datetime.fromtimestamp(file_path.stat().st_mtime, tz=UTC)
    except OSError:
        return False
    return modified <= extracted_at


def _chromaprint_skip_reason(
    title: "DiscTitle",
    file_path: Path,
    *,
    pseudonym: str | None,
    contributions_enabled: bool,
) -> str | None:
    """Why the whole-file chromaprint is not taken now, or None to take it (#976).

    The fingerprint's only readers are the contribution enqueue after a match and
    the re-contribution after a review correction, so taking one that can never be
    uploaded ties up a match slot for nothing. A track refused for contribution as
    matched (conjoined, half-hour numbered) is still fingerprinted: a reviewer may
    correct it to one episode, and the re-contribution needs the fingerprint.
    """
    # A set pseudonym is what both readers check (startup replaces an invalid one).
    if not contributions_enabled or not pseudonym:
        return "fingerprint contributions are off"
    if _chromaprint_is_current(title, file_path):
        return "this file is already fingerprinted"
    return None


def _apply_language_review(title: "DiscTitle") -> bool:
    """Park a title the curator refused for its audio. True if it did (issue #241).

    The curator cannot see the disc scan, so the one fact only the database holds is
    added here: when the scan listed English audio that the ripped file lacks,
    MakeMKV's own language settings dropped it, and saying so is the actionable fix.
    """
    details = _title_details(title)
    if details.get("error") != AUDIO_LANGUAGE_ERROR_CODE:
        return False
    title.state = TitleState.REVIEW
    disc_languages = title.audio_language_list() or []
    message = details.get("message") or ""
    # What the file can be transcribed from: an English commentary is not English
    # dialogue, so it must not suppress the hint. Older refusals lack the usable
    # list; fall back to every stream.
    file_languages = details.get("usable_audio_languages")
    if file_languages is None:
        file_languages = details.get("audio_languages") or []
    # A show matched in another language names that language first: its stream
    # is the one matching would have used.
    for language in dict.fromkeys((details.get("match_language") or "en", "en")):
        hint = _rip_left_out_hint(language)
        if hint in message:
            break
        if language in disc_languages and language not in file_languages:
            details["message"] = message + hint
            title.match_details = json.dumps(details)
            break
    return True


def _route_unconfirmable_title(title: "DiscTitle", conjoined_hint: int | None) -> str | None:
    """Apply the review routing that overrides a matcher result, most specific first.

    Unusable audio and unusable references come first: either way there is no vote
    evidence at all, so a runtime-based multi-episode message would bury the cause.
    Returns the error code the title was routed under, or None if it was not.
    """
    if _apply_language_review(title):
        return AUDIO_LANGUAGE_ERROR_CODE
    if _apply_unreadable_references_review(title):
        return REFERENCES_UNREADABLE_ERROR_CODE
    if _apply_multi_episode_review(title, conjoined_hint):
        return MULTI_EPISODE_ERROR_CODE
    if _apply_divergent_numbering_review(title):
        return NUMBERING_DIVERGENT_ERROR_CODE
    return None


def _apply_divergent_numbering_review(title: "DiscTitle") -> bool:
    """Hold a match whose code is in a half-hour numbering no crosswalk translated.

    Keyed on the pack saying the season is ``segmented``, never on ``divergent``
    alone or the reference/roster count heuristic: a pack or scraped corpus that is
    merely incomplete also has fewer references than the roster, its codes are real
    TMDB coordinates, and holding every such match would bury ordinary seasons in
    review. A crosswalked result is stamped ``tmdb_aired`` and never reaches this
    branch. The matched code stays as the reviewer's pre-fill. Returns True if it
    held the title.
    """
    matched = getattr(title, "matched_episode", None)
    if not matched or title.state not in (TitleState.MATCHED, TitleState.REVIEW):
        return False
    details = _title_details(title)
    if not _is_untranslated_segmented_result(details) or details.get("error"):
        return False
    title.state = TitleState.REVIEW
    details["error"] = NUMBERING_DIVERGENT_ERROR_CODE
    details["message"] = _divergent_numbering_message(f"{matched} may name the wrong episode")
    title.match_details = json.dumps(details)
    return True


def _divergent_numbering_message(claim: str) -> str:
    """The reviewer-facing explanation for codes in a half-hour pack's numbering."""
    return (
        "The reference subtitles for this season are numbered differently from TMDB "
        f"(usually by broadcast half-hour instead of by segment), so {claim}. Check it "
        "and assign the TMDB episode(s) this track holds."
    )


def _combined_code(codes: list) -> str | None:
    """The combined code for a verdict's playback-ordered codes, or None.

    None when a code does not parse, fewer than two episodes remain, or the codes
    span seasons: a filename carries one season, so there is no honest combined
    name for a track that crosses one.

    A code that is itself combined contributes every episode it holds. References
    translated through a half-hour crosswalk are combined codes (#760), so a long
    track can vote "S02E11-E12" then "S02E13"; that is S02E11-E13, not a refusal.
    """
    seasons: set[int] = set()
    episodes: list[int] = []
    for code in codes:
        parsed = parse_episode_code(code if isinstance(code, str) else None)
        if parsed is None:
            return None
        seasons.add(parsed[0])
        episodes.extend(e for e in parsed[1] if e not in episodes)
    if len(seasons) != 1 or len(episodes) < 2:
        return None
    return format_episode_code(seasons.pop(), episodes)


def numbering_schemes_agree(details: dict) -> bool | None:
    """Whether the reference corpus is numbered like the TMDB roster for this season.

    Two consumers ask this: the #200 ordering projection, which must not
    dereference a code that is not a canonical coordinate, and the conjoined
    hint, whose runtime estimate is computed against the TMDB roster while the
    verdict that would confirm it is voted over the reference corpus.

    Segment-format shows are where the two diverge: TMDB catalogues each
    ~7-minute short (38 entries for Dexter's Laboratory season 1) while the
    subtitle corpus is numbered by 22-minute broadcast half-hours (13).

    Answered in two ways, in this order:

    1. ``numbering_scheme``, the marker the published pack records for the
       season. This is the pack's own statement, made at build time against a
       known roster, and it is the only source that does not have to infer.
    2. Failing that, equal ``reference_count`` and ``roster_size``. A proxy, not
       a proof, but a corpus that disagrees with the roster on how many episodes
       a season HAS cannot be speaking the roster's language.

    The fallback is not vestigial: it is the answer for packs published before
    the marker existed, for seasons the builder could not resolve a roster for,
    and for scraped-SRT seasons that never came from a pack at all.

    Returns None when neither source can answer, so callers keep their prior
    behaviour rather than inferring agreement.
    """
    scheme = details.get("numbering_scheme")
    if scheme == SCHEME_TMDB_AIRED:
        return True
    if scheme == SCHEME_DIVERGENT:
        return False

    reference_count = details.get("reference_count")
    roster_size = details.get("roster_size")
    if not isinstance(reference_count, int) or not isinstance(roster_size, int):
        return None
    if reference_count <= 0 or roster_size <= 0:
        return None
    return reference_count == roster_size


def numbering_disagreement_reason(details: dict) -> str:
    """Explain, for a log line, WHY the numbering was judged not to agree.

    Both consumers of ``numbering_schemes_agree`` print a reason when it returns
    False, and both must name the source that actually decided. That is not the
    same as "is a marker present": a marker of ``unknown`` is present but does
    NOT decide, because it falls through to the count heuristic. Branching on
    truthiness would credit the marker for the heuristic's verdict and quote a
    build-time roster that an unknown season usually does not carry, rendering
    "a None-episode roster".

    Shared rather than duplicated at the two call sites so the two sentences
    cannot come to disagree about which source they are reporting.
    """
    # Only DIVERGENT credits the marker. It is the one scheme that makes
    # numbering_schemes_agree return False; TMDB_AIRED makes it return True, so
    # this function is never asked to explain it, and if it were, "records this
    # season as tmdb_aired numbering" would be offered as the reason for a
    # DISAGREEMENT, which is backwards.
    if details.get("numbering_scheme") == SCHEME_DIVERGENT:
        return (
            f"the published subtitle cache records this season as divergent numbering "
            f"against a {details.get('pack_roster_size')}-episode TMDB roster"
        )
    return (
        f"its episode code came from a {details.get('reference_count')}-episode reference "
        f"corpus against a {details.get('roster_size')}-episode TMDB roster"
    )


def _apply_multi_episode_review(title: "DiscTitle", conjoined_hint: int | None) -> bool:
    """Park a conjoined (or possibly-conjoined) track in REVIEW. Returns True if it did.

    A track the chunk votes show is several conjoined episodes must not be
    auto-organized under a single code: the other episodes would vanish from the
    library. The same applies to a track the DURATION admitted as conjoined whose
    votes could NOT confirm it (too few scan points for the run count, sparse
    coverage) -- ASR still returns one confident episode, so the silent-drop risk is
    identical. Only the reviewer-facing message differs.
    """
    details = _title_details(title)
    multi_detail = details.get("multi_episode")
    if not isinstance(multi_detail, dict):
        multi_detail = {}
    confirmed_multi = bool(multi_detail.get("is_multi_episode"))
    if not (confirmed_multi or conjoined_hint):
        return False

    # A reference translated through the pack's half-hour crosswalk already names
    # every segment its broadcast holds (#760). The runtime hint is a LOWER bound
    # (conjoined_episode_count returns the smallest fitting n: a 22-minute
    # Dexter's Laboratory track against 7-minute segments reads as 2), so a code
    # holding at least that many answers the hint rather than contradicting it:
    # nothing would vanish from the library, so there is nothing to ask a reviewer.
    if (
        not confirmed_multi
        and details.get("numbering_crosswalk")
        and len(episode_parts(title.matched_episode)) >= conjoined_hint
    ):
        logger.info(
            f"Title {sanitize_log_value(getattr(title, 'id', None))}: runtime hint of "
            f"~{conjoined_hint} conjoined episodes is explained by its crosswalked code "
            f"{sanitize_log_value(title.matched_episode)}. Leaving the match as-is."
        )
        return False

    # A runtime-only hint against a corpus numbered differently from the roster is
    # not evidence: the hint fires on every track of the disc and no verdict can
    # ever clear it, so parking hands the reviewer a question the matcher already
    # knows it cannot answer. A CONFIRMED verdict is exempt -- observed vote runs
    # are direct evidence about this file whatever the corpus is numbered in.
    if not confirmed_multi and numbering_schemes_agree(details) is False:
        why = numbering_disagreement_reason(details)
        logger.info(
            f"Title {sanitize_log_value(getattr(title, 'id', None))}: runtime hint of "
            f"~{conjoined_hint} conjoined episodes not actionable: {why}, so the two use "
            f"different episode numbering and no vote run could confirm the hint. "
            f"Leaving the match as-is."
        )
        return False
    codes = multi_detail.get("codes") or []
    title.state = TitleState.REVIEW

    # A prior pass may already have written a warning here -- on the advisory
    # (manual re-match) path a track can be flagged "file_exists" because a
    # sibling already organized the same episode code. Multi-episode takes the
    # error slot because it drives the non-rematchable routing, but the earlier
    # message is CARRIED FORWARD rather than dropped: both facts are true of the
    # track, and a reviewer who loses the duplicate warning has no other hint
    # that a sibling already claimed the code.
    prior_error = details.get("error")
    prior_message = details.get("message")

    details["error"] = MULTI_EPISODE_ERROR_CODE
    if confirmed_multi:
        combined = _combined_code(codes)
        if combined:
            # Pre-fill the assignment the review page opens with. The title stays
            # in REVIEW (set above), so nothing is filed until a person confirms.
            title.matched_episode = combined
            message = (
                f"This track appears to contain {len(codes)} episodes "
                f"({', '.join(codes)}). It is pre-filled as {combined}, which files it "
                "as one combined episode. Confirm it, or assign it differently."
            )
        else:
            message = (
                f"This track appears to contain {len(codes)} episodes "
                f"({', '.join(codes)}), but they are not all from one season, so it "
                "cannot be filed as one combined episode. Assign it by hand."
            )
    else:
        message = (
            f"This track's runtime suggests about {conjoined_hint} episodes joined "
            "together, but the audio match could not confirm it "
            f"({multi_detail.get('reason', 'no verdict')}). "
            "Check it before assigning an episode."
        )
    if _is_untranslated_segmented_result(details):
        # This routing takes the error slot before the numbering hold can, so it
        # carries that warning itself: the codes above are half-hour numbers.
        message = (
            f"{message} {_divergent_numbering_message('these codes may name the wrong episodes')}"
        )
    if prior_error and prior_error != MULTI_EPISODE_ERROR_CODE and prior_message:
        message = f"{message} Also: {prior_message}"
        details["superseded_error"] = prior_error
    details["message"] = message
    title.match_details = json.dumps(details)
    return True


# Shown verbatim in the review queue for a track the user's mid-rip eject cut
# short (or never reached). Deliberately states that nothing was lost, because
# the alarming case is a user who thinks ejecting discarded the whole disc.
EJECTED_RIP_MESSAGE = (
    "You ejected the disc before this track finished ripping. "
    "Nothing else was lost: reinsert the disc and use Re-rip to recover it."
)


def _no_references_message(show_name: str, os_error: str | None, *, any_season: bool) -> str:
    """The job's subtitle message when no season yielded reference subtitles.

    ``os_error`` is the OpenSubtitles failure behind the empty result, if any.
    Naming it matters: the usual cause is a spent daily download quota, where the
    fix is to retry later ("Re-match all" re-runs a failed download), and the
    generic "add an API key" advice would send the user after a key that is fine.
    """
    where = " in any season" if any_season else ""
    alternatives = (
        "drop .srt files into the show's cache folder, or assign episodes manually in Review."
    )
    if os_error:
        return (
            f"No reference subtitles found for '{show_name}'{where}: OpenSubtitles failed "
            f"({os_error}) and no other subtitle source had them. If the daily download "
            "quota ran out, use Re-match all in Review once it resets; otherwise check the "
            f"OpenSubtitles account in Settings. You can also {alternatives}"
        )
    return (
        f"No reference subtitles found for '{show_name}'{where}. Episode matching can't run "
        f"without them: add an OpenSubtitles API key in Settings, {alternatives}"
    )


class MatchingCoordinator:
    """Coordinates episode matching: subtitle download, audio fingerprinting, DiscDB assignment."""

    def __init__(
        self,
        event_broadcaster: EventBroadcaster,
        state_machine: JobStateMachine,
    ) -> None:
        self._broadcaster = event_broadcaster
        self._state_machine = state_machine

        # Shared state (moved from JobManager)
        self._discdb_mappings: dict[int, list] = {}
        self._episode_runtimes: dict[int, list[int]] = {}
        # Per-job lock guarding the runtimes cache population. Collapses the
        # cold-window stampede where many titles of one job fetch runtimes at
        # once (see _episode_runtimes_for_job). defaultdict creates each lock
        # synchronously on first access, so there is no create-time race on the
        # single event loop. asyncio.Lock() binds to the loop lazily (py3.11),
        # so constructing it here (no running loop) is safe.
        self._episode_runtimes_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._subtitle_ready: dict[int, asyncio.Event] = {}
        self._subtitle_tasks: dict[int, asyncio.Task] = {}
        self._match_semaphore: asyncio.Semaphore | None = None
        # Match coroutines built per title id (see has_live_match). A QUEUED
        # title with an unfinished one is waiting on _match_semaphore; one
        # without is orphaned (#776). A set, since a re-match can overlap the
        # tail of the previous match for the same title; weak, so a coroutine
        # nobody scheduled does not pin its title as live.
        self._live_matches: defaultdict[int, weakref.WeakSet] = defaultdict(weakref.WeakSet)

        # Cross-coordinator callbacks
        self._check_job_completion: callable = None
        self._note_activity: callable | None = None

    def set_callbacks(self, *, check_job_completion, note_activity=None) -> None:
        """Set cross-coordinator callbacks."""
        self._check_job_completion = check_job_completion
        self._note_activity = note_activity

    def init_semaphore(self, concurrency: int) -> None:
        """Initialize the match semaphore with the given concurrency."""
        self._match_semaphore = asyncio.Semaphore(concurrency)

    async def clear_job_caches(self, job_id: int, _state) -> None:
        """Clear per-job caches to prevent memory leaks. Called on terminal states.

        ``_state`` is unused but kept to satisfy the JobStateMachine
        ``on_terminal_state`` callback signature.
        """
        self._episode_runtimes.pop(job_id, None)
        self._episode_runtimes_locks.pop(job_id, None)
        self._discdb_mappings.pop(job_id, None)
        self._subtitle_ready.pop(job_id, None)
        task = self._subtitle_tasks.pop(job_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _job_namespace(self, job_id: int) -> str:
        """The job's episode namespace. Read fresh each time (one PK lookup) so
        a switch from the review page is seen without cache invalidation."""
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            return (job.episode_namespace if job else None) or "tmdb"

    async def _job_match_language(self, job_id: int) -> str:
        """The job's match language, read fresh like ``_job_namespace``."""
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            return (job.match_language if job else None) or "en"

    def forget_episode_runtimes(self, job_id: int) -> None:
        """Drop the cached runtimes after a namespace switch (24 vs 26 episodes)."""
        self._episode_runtimes.pop(job_id, None)

    def get_discdb_mappings(self, job_id: int) -> list:
        """Get DiscDB mappings for a job."""
        return self._discdb_mappings.get(job_id, [])

    def set_discdb_mappings(self, job_id: int, mappings: list) -> None:
        """Set DiscDB mappings for a job."""
        self._discdb_mappings[job_id] = mappings

    def start_subtitle_download(
        self, job_id: int, show_name: str, season: int, tmdb_id: int | None = None
    ) -> None:
        """Start background subtitle download with tracking."""
        self._subtitle_ready[job_id] = asyncio.Event()
        self._subtitle_tasks[job_id] = asyncio.create_task(
            self.download_subtitles(job_id, show_name, season, tmdb_id)
        )

    def start_subtitle_download_all_seasons(
        self, job_id: int, show_name: str, seasons: list[int], tmdb_id: int | None = None
    ) -> None:
        """Start a background download spanning multiple seasons (unknown season)."""
        self._subtitle_ready[job_id] = asyncio.Event()
        self._subtitle_tasks[job_id] = asyncio.create_task(
            self.download_subtitles_all_seasons(job_id, show_name, seasons, tmdb_id=tmdb_id)
        )

    async def cancel_subtitle_download(self, job_id: int) -> None:
        """Cancel an in-flight subtitle download and clear its stale DB status.

        Shared by ``restart_subtitle_download`` and the mid-rip re-identify path:
        a corrected show must not keep the previous show's download — or its
        stale ``subtitle_status`` (a lingering "failed" would gate matching for
        the new show) — alive. Awaiting cancellation prevents the old task's DB
        write from racing past whatever starts next.
        """
        from sqlalchemy import update

        old_task = self._subtitle_tasks.get(job_id)
        if old_task is not None and not old_task.done():
            old_task.cancel()
            try:
                await old_task
            except (asyncio.CancelledError, Exception):
                pass

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job is None:
                return
            update_values: dict = {"subtitle_status": None, "subtitle_error_message": None}
            # Only wipe the catch-all error_message if it came from the subtitle
            # pipeline's exception path (the actionable "no subtitles" detail lives
            # on subtitle_error_message, cleared unconditionally above).
            if job.error_message and (
                job.error_message.startswith("Subtitle download")
                or job.error_message.startswith("Download error")
            ):
                update_values["error_message"] = None
            await session.execute(
                update(DiscJob).where(DiscJob.id == job_id).values(**update_values)
            )
            await session.commit()

        # Clear the persistent UI banner immediately; whatever starts next emits
        # its own progress events.
        await ws_manager.broadcast_subtitle_event(job_id, "downloading", downloaded=0, total=0)

    async def restart_subtitle_download(
        self, job_id: int, show_name: str, season: int, tmdb_id: int | None = None
    ) -> None:
        """Cancel any in-flight subtitle download and start a fresh one.

        Used after re-identification corrects the show title.
        """
        await self.cancel_subtitle_download(job_id)
        self.start_subtitle_download(job_id, show_name, season, tmdb_id)

    def _discdb_mapping_for_title(
        self, job_id: int, title: "DiscTitle"
    ) -> DiscDbTitleMapping | None:
        """The job's TheDiscDB / disc-network mapping for this title, or None.

        Mappings exist only for a disc identified by content hash (or a
        canonical disc-network hit), bound to this scan's title indices.
        """
        mappings = self._discdb_mappings.get(job_id) or []
        return next((m for m in mappings if m.index == title.title_index), None)

    def _discdb_episode_for_title(
        self, job_id: int, title: "DiscTitle", job: DiscJob | None
    ) -> tuple[DiscDbTitleMapping, str, str] | None:
        """The episode TheDiscDB (or the disc network) maps this title to, or None.

        Returns ``(mapping, source, episode_code)``, the code in the job's own
        numbering. None when the job has no mapping for this title, the mapping
        names no episode, or a TheTVDB job cannot translate it 1:1.
        """
        mapping = self._discdb_mapping_for_title(job_id, title)
        if not mapping or not mapping.season or not mapping.episode:
            return None

        if mapping.title_type not in ("Episode", "MainMovie"):
            return None

        source = _mapping_source(mapping)
        # A DiscDB title can claim several episodes (a combined block); build the
        # code from the whole claim rather than its first number. getattr keeps
        # mappings persisted before `episodes` existed working off `episode`.
        _eps = getattr(mapping, "episodes", None) or [mapping.episode]
        episode_code = format_episode_code(mapping.season, _eps)
        # DiscDB and the disc network publish TMDB numbering. A TheTVDB job
        # takes the hint only when it maps 1:1; otherwise the matcher decides.
        if job is not None and (job.episode_namespace or "tmdb") != "tmdb":
            translated = from_tmdb_code(
                job.episode_namespace, job.episode_crosswalk_json, episode_code
            )
            if translated is None:
                logger.info(
                    "Job %s: dropping %s hint %s for title %s; it has no 1:1 TheTVDB equivalent",
                    sanitize_log_value(job_id),
                    sanitize_log_value(_discdb_origin(source)),
                    sanitize_log_value(episode_code),
                    sanitize_log_value(title.title_index),
                )
                return None
            episode_code = translated
        return mapping, source, episode_code

    def _discdb_disagreement(
        self,
        job_id: int,
        title: "DiscTitle",
        job: DiscJob,
        result,
    ) -> dict | None:
        """Both candidates when the ASR match contradicts the disc's own mapping.

        A content-hash match (or a canonical disc-network hit) maps this exact
        disc's titles. ASR still decides, but when it names a different episode,
        or names one for a title the mapping does not list as an episode (an
        extra, or a title left untyped), one of the two is wrong and neither can
        be filed silently. Returns the review details (``error``, ``message`` and
        both candidates under ``discdb_disagreement``), or None when there is
        nothing to compare or the two agree.

        Left alone, as elsewhere in this file: a multi-episode match (its own
        multi-episode review), a match in a half-hour pack's numbering (not a TMDB
        coordinate; held by the numbering review), and a mapping that cannot be
        put in the job's numbering (a TheTVDB job without a 1:1 crosswalk entry).
        """
        # On the match itself, not the runtime hint: a hinted title the
        # multi-episode review then doesn't hold would be filed unchecked.
        if _is_multi_episode_result(result.match_details):
            return None
        if _is_untranslated_segmented_result(result.match_details):
            return None
        asr_code = result.episode_code
        asr_parsed = parse_episode_code(asr_code)
        if asr_parsed is None:
            return None
        mapping = self._discdb_mapping_for_title(job_id, title)
        if mapping is None:
            return None
        source = _mapping_source(mapping)
        origin = _discdb_origin(source)
        asr_claim = f"The audio match says {asr_code} ({result.confidence:.0%} confidence)"
        record = {"asr_episode": asr_code, "asr_confidence": result.confidence}

        title_type = mapping.title_type or ""
        if title_type not in DISCDB_CONTENT_TYPES:
            listed = {"Extra": "an extra", "": "a title with no episode"}.get(
                title_type, f"a {title_type} title"
            )
            return {
                "error": DISCDB_DISAGREEMENT_ERROR_CODE,
                "message": (
                    f"{asr_claim}, but {origin} lists this track on this disc as {listed}, "
                    "not an episode. Check it before assigning an episode, or mark it as "
                    "an extra."
                ),
                "discdb_disagreement": {
                    **record,
                    "discdb_episode": None,
                    "discdb_title_type": title_type,
                    "discdb_source": source,
                },
            }

        mapped = self._discdb_episode_for_title(job_id, title, job)
        if mapped is None:
            return None
        _, _, discdb_code = mapped
        discdb_parsed = parse_episode_code(discdb_code)
        if discdb_parsed is None:
            return None
        # Same season and the same episodes: a mapping that claims E01-E02 does
        # not agree with a match on E01 alone, or E02 would leave the library.
        if discdb_parsed[0] == asr_parsed[0] and set(discdb_parsed[1]) == set(asr_parsed[1]):
            return None

        named = f" ({mapping.episode_title})" if mapping.episode_title else ""
        return {
            "error": DISCDB_DISAGREEMENT_ERROR_CODE,
            "message": (
                f"{asr_claim}, but {origin} lists this track on this disc as "
                f"{discdb_code}{named}. Check which episode it is before assigning it."
            ),
            "discdb_disagreement": {
                **record,
                "discdb_episode": discdb_code,
                "discdb_episode_title": mapping.episode_title,
                "discdb_title_type": mapping.title_type,
                "discdb_source": source,
            },
        }

    async def try_discdb_assignment(self, job_id: int, title: "DiscTitle", session) -> bool:
        """Apply a DiscDB disc-order episode mapping as a post-ASR low-confidence fallback.

        Called only after ASR has already run and returned a confidence below
        DISCDB_FALLBACK_ASR_FLOOR. Returns True if a mapping was applied, False if
        no usable mapping exists (and the caller should proceed to REVIEW).
        """
        job = await session.get(DiscJob, job_id)
        mapped = self._discdb_episode_for_title(job_id, title, job)
        if mapped is None:
            return False
        mapping, source, episode_code = mapped
        origin = _discdb_origin(source)
        logger.info(
            f"Job {job_id}: {origin} applying disc-order fallback mapping for title "
            f"{title.title_index}: {episode_code} ({mapping.episode_title!r})"
        )

        details = {
            "source": source,
            "episode_title": mapping.episode_title,
            "matched_episode": episode_code,
        }
        title.matched_episode = episode_code
        title.match_confidence = 0.99
        title.match_source = source
        # discdb_match_details keeps the plain mapping so a later restore rebuilds
        # the review from the source data rather than from a prior review note.
        title.discdb_match_details = json.dumps(details)
        if is_multi_episode(episode_code):
            # A combined claim is parked for a person instead of auto-matched:
            # conflict detection groups whole codes, so S02E17-E18 would never
            # collide with a sibling's S02E18 and the library would hold E18 twice.
            title.match_details = json.dumps(
                _combined_mapping_review_details(details, origin, episode_code)
            )
            title.state = TitleState.REVIEW
        else:
            title.match_details = title.discdb_match_details
            title.state = TitleState.MATCHED
        session.add(title)
        await session.commit()

        await ws_manager.broadcast_title_update(
            job_id,
            title.id,
            title.state.value,
            matched_episode=episode_code,
            match_confidence=0.99,
        )

        return True

    async def rematch_conflict(
        self,
        job_id: int,
        episode_code: str,
        num_points: int | None = None,
        min_vote_count: int | None = None,
    ) -> dict:
        """Re-run audio matching for every title currently claiming ``episode_code``.

        Used to break a same-episode collision: each contested title is re-matched
        (engram) with stricter parameters so the tie can resolve either way.
        Returns ``{"dispatched": [ids], "skipped": [{"title_id", "reason"}]}`` so
        callers can tell the user which titles could not be re-matched (e.g. their
        ripped file is no longer in staging).
        """
        async with async_session() as session:
            result = await session.execute(
                select(DiscTitle).where(DiscTitle.job_id == job_id).order_by(DiscTitle.title_index)
            )
            # Overlap, not string equality: the caller sends the ONE contested
            # episode, and a combined claimant ("S01E01-E03") holds it without
            # spelling it. Comparing whole codes missed the combined side of the
            # collision, and two overlapping combined codes matched nothing at all.
            # A title parked in REVIEW for a reason no denser pass can fix is left
            # alone, as the conflict grouping already leaves it alone.
            title_ids = [
                t.id
                for t in result.scalars().all()
                if _same_episode_code(t.matched_episode, episode_code)
                and not (t.state == TitleState.REVIEW and not _is_rematchable_review(t))
            ]

        dispatched: list[int] = []
        skipped: list[dict] = []
        for tid in title_ids:
            try:
                await self.rematch_single_title(
                    job_id,
                    tid,
                    source_preference="engram",
                    num_points=num_points,
                    min_vote_count=min_vote_count,
                )
                dispatched.append(tid)
            except Exception as e:
                # e.g. staging file missing (ValueError) or a transient DB/IO
                # error — skip this title rather than failing the whole conflict
                # re-match, and report it. Catching broadly (but NOT BaseException,
                # so asyncio.CancelledError still propagates) keeps the auto-
                # escalation caller from leaving its pass counter unset, which
                # would otherwise re-dispatch the same depth indefinitely.
                logger.warning(f"Conflict re-match: skipping title {tid} (job {job_id}): {e}")
                skipped.append({"title_id": tid, "reason": str(e)})
        return {"dispatched": dispatched, "skipped": skipped}

    async def rematch_single_title(
        self,
        job_id: int,
        title_id: int,
        source_preference: str | None = None,
        num_points: int | None = None,
        min_vote_count: int | None = None,
        advisory: bool = False,
    ) -> None:
        """Re-match a single title with the specified source preference.

        source_preference:
            "discdb" — restore from stored discdb_match_details
            "engram" — clear match and re-run audio fingerprinting
            None — try discdb first if available, else engram

        ``num_points``/``min_vote_count`` override the matcher scan density and
        vote gate for the engram path (deep re-match); None keeps defaults.

        ``advisory`` marks a user-initiated re-match: the result is surfaced in
        review for manual confirmation and is NEVER auto-organized (the title is
        held in REVIEW with ``forced_review`` regardless of confidence). Only the
        manual per-track button sets this; pipeline/escalation/conflict callers
        leave it False so they keep auto-finalizing.
        """
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            title = await session.get(DiscTitle, title_id)
            if not job or not title or title.job_id != job_id:
                raise ValueError(f"Job {job_id} or title {title_id} not found")

            use_discdb = False
            if source_preference == "discdb":
                use_discdb = True
            elif source_preference is None and title.discdb_match_details:
                use_discdb = True

            if use_discdb and title.discdb_match_details:
                # Restore from stored DiscDB match details
                details = json.loads(title.discdb_match_details)
                title.match_details = title.discdb_match_details
                title.match_source = "discdb"
                title.match_confidence = 0.99

                # Restore episode code from stored details or in-memory mappings
                if "matched_episode" in details:
                    title.matched_episode = details["matched_episode"]
                else:
                    mappings = self._discdb_mappings.get(job_id, [])
                    for m in mappings:
                        if m.index == title.title_index and m.season and m.episode:
                            _eps = getattr(m, "episodes", None) or [m.episode]
                            # The mappings are TMDB-numbered; translate into the
                            # job's numbering, and skip a code with no 1:1 match.
                            _code = from_tmdb_code(
                                job.episode_namespace,
                                job.episode_crosswalk_json,
                                format_episode_code(m.season, _eps),
                            )
                            if _code is not None:
                                title.matched_episode = _code
                            break
                if is_multi_episode(title.matched_episode):
                    # Same rule as try_discdb_assignment: a combined code escapes
                    # whole-code conflict detection, so it is parked for review.
                    _origin = (
                        "disc network"
                        if isinstance(details, dict) and details.get("source") == "network_disc"
                        else "TheDiscDB"
                    )
                    title.match_details = json.dumps(
                        _combined_mapping_review_details(
                            details if isinstance(details, dict) else {},
                            _origin,
                            title.matched_episode,
                        )
                    )
                    title.state = TitleState.REVIEW
                else:
                    title.state = TitleState.MATCHED
                session.add(title)
                await session.commit()

                await ws_manager.broadcast_title_update(
                    job_id,
                    title.id,
                    title.state.value,
                    matched_episode=title.matched_episode,
                    match_confidence=title.match_confidence,
                    match_source="discdb",
                )
                return

            # Engram re-match: validate staging file exists
            file_path = find_staging_file(job, title)
            if not file_path:
                raise ValueError(
                    f"Staging file not found for title {title_id} "
                    f"(output_filename={title.output_filename}, staging={job.staging_path})"
                )

            # Reset match fields
            title.state = TitleState.MATCHING
            title.matched_episode = None
            title.match_confidence = 0.0
            title.match_details = None
            title.match_source = None
            session.add(title)
            await session.commit()

            await ws_manager.broadcast_title_update(job_id, title.id, TitleState.MATCHING.value)

        # Reset the stale-job watchdog clock at dispatch so a (deep) re-match —
        # especially an auto-escalation that holds the job in MATCHING — isn't
        # force-advanced during the setup window before the first progress signal.
        if self._note_activity:
            self._note_activity(job_id)

        # Fire-and-forget: matching runs in background, progress via WebSocket
        match_task = asyncio.create_task(
            self.match_single_file(
                job_id, title_id, file_path, num_points, min_vote_count, advisory=advisory
            )
        )
        match_task.add_done_callback(
            lambda t, jid=job_id, tid=title_id: self.on_match_task_done(t, jid, tid)
        )

    def match_single_file(
        self,
        job_id: int,
        title_id: int,
        file_path: Path,
        num_points: int | None = None,
        min_vote_count: int | None = None,
        advisory: bool = False,
    ) -> Coroutine[None, None, None]:
        """Run matching for a single ripped file, tagging logs with the job id.

        A plain function returning the match coroutine, so the title counts as
        having a live match from the moment a caller builds the coroutine for
        ``create_task``, not from the task's first step (see ``has_live_match``).
        Every match task in the app is built here, which is what makes the
        registry complete.

        Self-tags so every matching log line carries ``job=<id>`` regardless of
        how this is reached — task spawn, direct ``await`` from an API handler
        (deep re-match / conflict resolution), or via the injected callback used
        by the identification/finalization coordinators.

        ``advisory`` (manual per-track re-match) holds the result in REVIEW for
        confirmation instead of auto-organizing — see ``rematch_single_title``.

        The episode namespace is bound later, in ``_run_match_single_file``
        after the subtitle-ready wait, because imports and ``rerun_matching``
        dispatch matches before ``decide_job_namespace`` has committed.
        """
        coro = self._tracked_match(
            job_id, title_id, file_path, num_points, min_vote_count, advisory
        )
        # Drop titles whose matches are all gone, so the map stays bounded.
        for tid in [tid for tid, coros in self._live_matches.items() if not coros]:
            del self._live_matches[tid]
        self._live_matches[title_id].add(coro)
        return coro

    async def _tracked_match(
        self,
        job_id: int,
        title_id: int,
        file_path: Path,
        num_points: int | None,
        min_vote_count: int | None,
        advisory: bool,
    ) -> None:
        with job_log_context(job_id):
            await self._run_match_single_file(
                job_id, title_id, file_path, num_points, min_vote_count, advisory=advisory
            )

    def has_live_match(self, title_id: int) -> bool:
        """Whether a match task exists for this title, running or waiting for a slot.

        Read from the coroutines themselves rather than a counter kept by their
        body: one cancelled before its first step, or closed without ever being
        scheduled, never runs its body but does end ``CORO_CLOSED``, and one
        that is dropped unscheduled is garbage-collected out of the weak set.
        """
        coros = self._live_matches.get(title_id, ())
        return any(inspect.getcoroutinestate(c) != inspect.CORO_CLOSED for c in coros)

    async def _llm_fallback_without_subtitles(
        self,
        job_id: int,
        title_id: int,
        file_path: Path,
        series_name: str | None,
        season: int | None,
        transcript: str | None = None,
    ) -> dict | None:
        """AI episode-matching fallback for the no-subtitles case.

        When ``ai_episode_matching_enabled`` is on (and the provider is usable —
        a key for the hosted ones, nothing for a local server) and the season is
        known, match the episode's dialogue against the TMDB synopsis — no
        reference subtitles required. The dialogue is ``transcript`` when given
        (text read from the file's own embedded subtitle track), otherwise an
        ASR transcript of the ripped file. Returns enriched
        ``match_details`` carrying an ``llm_suggestion`` for the Review UI, or
        ``None`` when AI matching is disabled/unconfigured, the show/season is
        unknown, or no suggestion was produced (the caller then keeps the plain
        manual-review path). Never raises — the whole body is guarded so a
        fallback failure can't leave the title stuck; control always falls
        through to the caller's manual-review hand-off.
        """
        if not series_name or not season:
            return None

        # The entire body is wrapped: get_config() and the MATCHING-transition
        # commit/broadcast sit above the LLM call, and an exception in any of
        # them must not escape to _run_match_single_file (whose failed-subtitle
        # branch has no handler) — that would leave the title stuck in MATCHING
        # with REVIEW never set and _check_job_completion never called.
        try:
            from app.services.config_service import get_config

            config = await get_config()
            if not config or not config.ai_episode_matching_enabled:
                return None
            from app.core.ai_client import ai_is_configured

            if not ai_is_configured(config.ai_provider, config.ai_api_key):
                return None

            source = "on-disc subtitle dialogue" if transcript else "ASR transcript"
            logger.info(
                f"[MATCH] Title {title_id} (Job {job_id}): no reference subtitles — attempting AI "
                f"episode-matching fallback ({source} + TMDB synopsis)."
            )

            # Surface activity while the (slow) full-file transcription runs.
            async with async_session() as session:
                title = await session.get(DiscTitle, title_id)
                if title:
                    title.state = TitleState.MATCHING
                    session.add(title)
                    await session.commit()
                    await ws_manager.broadcast_title_update(
                        job_id, title_id, TitleState.MATCHING.value
                    )

            # Bound concurrent Whisper runs the same way the main matcher does —
            # this gate sits *before* the normal semaphore acquire, so failed
            # titles would otherwise transcribe unbounded.
            acquired = False
            try:
                if self._match_semaphore is not None:
                    await self._match_semaphore.acquire()
                    acquired = True
                llm_kwargs: dict = {"transcript": transcript} if transcript else {}
                enriched = await episode_curator.suggest_episode_via_llm(
                    file_path=file_path,
                    series_name=series_name,
                    season=season,
                    **llm_kwargs,
                )
            finally:
                if acquired and self._match_semaphore is not None:
                    self._match_semaphore.release()
        except Exception as e:  # never let the fallback break the review hand-off
            logger.warning(
                f"[MATCH] Title {title_id} (Job {job_id}): AI fallback failed: {e}",
                exc_info=True,
            )
            return None

        if enriched and enriched.get("llm_suggestion"):
            logger.info(
                f"[MATCH] Title {title_id} (Job {job_id}): AI fallback produced a suggestion "
                f"(episode {enriched['llm_suggestion'].get('episode')!r}) for review."
            )
            return enriched
        return None

    async def _llm_fallback_from_on_disc_dialogue(
        self,
        job_id: int,
        title_id: int,
        file_path: Path,
        series_name: str | None,
        season: int | None,
    ) -> dict | None:
        """AI fallback fed by the ripped file's embedded subtitle dialogue.

        Returns enriched ``match_details`` carrying the ``llm_suggestion`` plus
        ``transcript_source``/``transcript_stream``, or ``None`` when the AI
        fallback is not usable, the file has no subtitle stream that yields
        enough dialogue, or the AI produced nothing. ``None`` leaves the caller
        on today's path unchanged. Never raises.

        Extraction (which may OCR a bitmap track for minutes) only runs when the
        AI fallback could use its result.
        """
        if not series_name or not season:
            return None
        try:
            from app.core.ai_client import ai_is_configured
            from app.services.config_service import get_config

            config = await get_config()
            if not config or not config.ai_episode_matching_enabled:
                return None
            if not ai_is_configured(config.ai_provider, config.ai_api_key):
                return None

            from app.matcher.embedded_subtitles import (
                extract_on_disc_dialogue,
                ffprobe_path_for,
            )
            from app.matcher.llm_episode_matcher import MIN_TRANSCRIPT_CHARS

            # The user's ffmpeg, not the bare name: on Windows/macOS it is often
            # configured or detected off PATH, where the extraction would fail
            # silently. ffprobe is taken from its directory.
            ffmpeg_path = await _resolve_ffmpeg_path(getattr(config, "ffmpeg_path", None))

            # Extraction runs ffmpeg/tesseract and can write hundreds of PNGs:
            # bound it by max_concurrent_matches like any other match work. The
            # semaphore is released before the AI call below, which takes it again.
            acquired = False
            try:
                if self._match_semaphore is not None:
                    await self._match_semaphore.acquire()
                    acquired = True
                dialogue = await asyncio.to_thread(
                    extract_on_disc_dialogue,
                    file_path,
                    ffmpeg_path=ffmpeg_path or "ffmpeg",
                    ffprobe_path=ffprobe_path_for(ffmpeg_path),
                    min_chars=MIN_TRANSCRIPT_CHARS,
                    language_hint=current_match_language(),
                )
            finally:
                if acquired and self._match_semaphore is not None:
                    self._match_semaphore.release()
        except Exception as e:  # extraction is best-effort; today's path follows
            logger.warning(
                f"[MATCH] Title {sanitize_log_value(title_id)} "
                f"(Job {sanitize_log_value(job_id)}): on-disc subtitle extraction "
                f"failed: {sanitize_log_value(type(e).__name__)}"
            )
            return None
        if dialogue is None or len(dialogue.text) < MIN_TRANSCRIPT_CHARS:
            return None

        logger.info(
            f"[MATCH] Title {sanitize_log_value(title_id)} "
            f"(Job {sanitize_log_value(job_id)}): read {len(dialogue.text)} chars of "
            f"dialogue from embedded subtitle stream "
            f"{sanitize_log_value(dialogue.stream_index)} "
            f"({sanitize_log_value(dialogue.codec_name)}, "
            f"{sanitize_log_value(dialogue.method)})."
        )
        enriched = await self._llm_fallback_without_subtitles(
            job_id, title_id, file_path, series_name, season, transcript=dialogue.text
        )
        if not enriched:
            return None
        enriched = dict(enriched)
        enriched["transcript_source"] = "on_disc_subtitles"
        enriched["transcript_stream"] = dialogue.stream_index
        return enriched

    async def _run_match_single_file(
        self,
        job_id: int,
        title_id: int,
        file_path: Path,
        num_points: int | None = None,
        min_vote_count: int | None = None,
        advisory: bool = False,
    ) -> None:
        """Run matching for a single ripped file.

        ``num_points``/``min_vote_count`` override the matcher's scan density and
        vote gate (deep re-match); None keeps defaults. ``advisory`` surfaces the
        result in review instead of auto-organizing (manual per-track re-match).
        """
        logger.info(
            f"[MATCH] Title {title_id} (Job {job_id}): match task started for {file_path.name}"
        )

        # 1. Wait for subtitles to be ready before matching
        logger.debug(
            f"[MATCH] Title {title_id} (Job {job_id}): _match_single_file entered. "
            f"subtitle_ready event exists: {job_id in self._subtitle_ready}"
        )
        if job_id in self._subtitle_ready:
            logger.info(
                f"[MATCH] Title {title_id} (Job {job_id}): waiting for subtitle download..."
            )
            try:
                await asyncio.wait_for(self._subtitle_ready[job_id].wait(), timeout=300)
                logger.info(f"[MATCH] Title {title_id} (Job {job_id}): subtitle event received")
            except TimeoutError:
                logger.warning(
                    f"[MATCH] Title {title_id} (Job {job_id}): subtitle download timed out "
                    f"after 300s"
                )
            except Exception as e:
                logger.error(
                    f"[MATCH] Title {title_id} (Job {job_id}): error waiting for subtitles: {e}"
                )

        # Bind the namespace and match language only now: the subtitle download
        # decides them before setting the ready event, and a match dispatched
        # earlier (imports, rerun_matching) must see that decision. On a timeout
        # this binds whatever is stored. Nothing above reads references, runtimes
        # or rosters.
        namespace = await self._job_namespace(job_id)
        language = await self._job_match_language(job_id)
        with namespace_context(namespace), match_language_context(language):
            await self._match_after_subtitle_wait(
                job_id, title_id, file_path, num_points, min_vote_count, advisory=advisory
            )

    async def _match_after_subtitle_wait(
        self,
        job_id: int,
        title_id: int,
        file_path: Path,
        num_points: int | None = None,
        min_vote_count: int | None = None,
        advisory: bool = False,
    ) -> None:
        """Everything after the subtitle wait, run under the job's namespace."""
        # 2. Check subtitle status from database - BLOCK matching if failed
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            subtitle_status = job.subtitle_status if job else None
            detected_title = job.detected_title if job else None
            detected_season = job.detected_season if job else None

        # Gate matching based on subtitle status
        if subtitle_status == "failed":
            logger.warning(
                f"[MATCH] Title {title_id} (Job {job_id}): subtitle download failed. "
                f"No reference files available. Title needs manual episode assignment."
            )
            # Last resort before manual assignment: when AI episode matching is
            # enabled, transcribe the ripped file (ASR) and match the transcript
            # against the TMDB synopsis — this needs no reference subtitles. Any
            # result is a REVIEW suggestion only (never auto-organized).
            # First choice: dialogue read from the file's own subtitle track. It
            # needs no audio, so it also reaches tracks the language gate below
            # refuses. The text is a query for the AI matcher only; it is never
            # written into the reference corpus.
            enriched = await self._llm_fallback_from_on_disc_dialogue(
                job_id, title_id, file_path, detected_title, detected_season
            )
            if enriched is not None:
                refused = False
            else:
                # The fallback transcribes in English too, so a track with no English
                # audio skips it and is parked with the language reason (#241).
                plan = await asyncio.to_thread(_plan_file_audio, file_path)
                refused = plan.verdict in ("foreign", "no_audio")
                enriched = (
                    None
                    if refused
                    else await self._llm_fallback_without_subtitles(
                        job_id, title_id, file_path, detected_title, detected_season
                    )
                )
            async with async_session() as session:
                title = await session.get(DiscTitle, title_id)
                if title:
                    title.state = TitleState.REVIEW
                    title.match_confidence = 0.0
                    if refused:
                        title.match_details = json.dumps(language_refusal_details(plan))
                        _apply_language_review(title)
                    elif enriched:
                        title.match_details = json.dumps(enriched)
                    else:
                        title.match_details = json.dumps(
                            {
                                "error": "subtitle_download_failed",
                                "message": "Subtitle download failed, cannot auto-match. Manual episode assignment needed.",
                            }
                        )
                    session.add(title)
                    await session.commit()
                    await ws_manager.broadcast_title_update(
                        job_id,
                        title.id,
                        title.state.value,
                        matched_episode=None,
                        match_confidence=0.0,
                    )
                    await self._check_job_completion(session, job_id)
            return

        elif subtitle_status == "partial":
            logger.warning(
                f"[MATCH] Title {title_id} (Job {job_id}): subtitle download partially succeeded. "
                f"Matching will proceed with available reference files."
            )

        elif subtitle_status in ("completed", None):
            logger.info(
                f"[MATCH] Title {title_id} (Job {job_id}): subtitles ready, proceeding with matching"
            )

        else:
            logger.warning(
                f"[MATCH] Title {title_id} (Job {job_id}): unknown subtitle status '{subtitle_status}', "
                f"attempting match anyway"
            )

        # 3. Wait for the file to be fully written before matching
        wait_result = await self._wait_for_file_ready(file_path, title_id, job_id)
        if await self._handle_file_wait_result(wait_result, job_id, title_id, file_path):
            return

        # 4. Duration pre-filter. Fetch episode runtimes WITHOUT a DB connection
        # held: the lookup can hit TMDB over the network, and holding a pooled
        # connection across that round-trip — across every title of every active
        # job — is what exhausted the connection pool. Mirror the rip path: read
        # the scalars under a brief session, release it, do the network work,
        # then reopen only to act on the result.
        conjoined_hint: int | None = None
        roster_size: int | None = None
        try:
            job_tmdb_id: int | None = None
            job_detected_title: str | None = None
            job_detected_season: int | None = None
            title_duration: float | None = None
            sibling_minutes: list[float] = []
            disc_durations: list[tuple[int, int]] = []
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                title = await session.get(DiscTitle, title_id)
                if job and title and job.detected_season:
                    job_tmdb_id = job.tmdb_id
                    job_detected_title = job.detected_title
                    job_detected_season = job.detected_season
                    title_duration = title.duration_seconds
                    sibling_minutes = await matched_episode_sibling_minutes(
                        session, job_id, title_id
                    )
                    disc_durations = await disc_title_durations(session, job_id)

            if job_detected_season:
                # No connection held across this (possibly networked) lookup.
                runtimes = await self._episode_runtimes_for_job(
                    job_id, job_tmdb_id, job_detected_title, job_detected_season
                )
                roster_size = len(runtimes) or None
                if runtimes and title_duration:
                    title_minutes = title_duration / 60
                    if not _duration_matches_episode_runtime(title_minutes, runtimes):
                        # Before filing this as an extra, check whether it looks
                        # like several conjoined episodes (cartoon segment discs).
                        # If so it is ADMITTED to matching, not filed: the
                        # positional vote runs decide what it actually holds.
                        conjoined_hint = _conjoined_episode_count(title_minutes, runtimes)
                        if matches_sibling_episode_duration(title_minutes, sibling_minutes):
                            # TMDB's runtime is a broadcast slot; tracks on this very
                            # disc that matched episodes are the better yardstick (#770).
                            conjoined_hint = None
                            logger.info(
                                f"[MATCH] Title {sanitize_log_value(title_id)} "
                                f"(Job {sanitize_log_value(job_id)}): duration "
                                f"{title_minutes:.0f}min matches no TMDB runtime {runtimes} "
                                f"but matches episodes already matched on this disc. "
                                f"Proceeding with matching, not filing as an extra."
                            )
                        elif matches_disc_episode_group(title_id, disc_durations, runtimes):
                            # No track has matched yet, but TMDB's runtime fits no
                            # group of similar tracks on this disc while this track
                            # sits in the disc's episode group: TMDB is the likelier
                            # error. Let the matcher decide; a miss goes to review,
                            # not silently into Extras (#801). Clearing the conjoined
                            # hint loses nothing: the group check returns False whenever
                            # a disc group fits a conjoined runtime.
                            conjoined_hint = None
                            logger.info(
                                f"[MATCH] Title {sanitize_log_value(title_id)} "
                                f"(Job {sanitize_log_value(job_id)}): duration "
                                f"{title_minutes:.0f}min matches no TMDB runtime {runtimes} "
                                f"but matches this disc's episode-length group, which no "
                                f"TMDB runtime fits. Proceeding with matching, not filing "
                                f"as an extra."
                            )
                        elif conjoined_hint:
                            # ids are sanitized because CodeQL traces them back to
                            # HTTP path params (py/log-injection). FastAPI coerces
                            # them to int so they cannot actually carry CR/LF, but
                            # the barrier is cheap and matches how the rest of the
                            # codebase clears this taint.
                            logger.info(
                                f"[MATCH] Title {sanitize_log_value(title_id)} "
                                f"(Job {sanitize_log_value(job_id)}): duration "
                                f"{title_minutes:.0f}min matches no single episode runtime "
                                f"but fits ~{conjoined_hint} conjoined episodes. Proceeding "
                                f"with matching; vote runs will confirm."
                            )
                        else:
                            # Re-fetch under a fresh session: _handle_extras writes.
                            async with async_session() as session:
                                job = await session.get(DiscJob, job_id)
                                title = await session.get(DiscTitle, title_id)
                                if job and title:
                                    handled = await self._handle_extras(
                                        job_id,
                                        title_id,
                                        title,
                                        job,
                                        file_path,
                                        title_minutes,
                                        runtimes,
                                        session,
                                    )
                                    if handled:
                                        return
        except Exception as e:
            # Surface the full traceback: a silently-failing TMDB runtime
            # fetch here disables automatic extras detection (the pre-filter
            # is the only thing that flags non-episode bonus tracks before
            # the matcher tries to force them onto an episode).
            logger.warning(
                f"[MATCH] Title {title_id} (Job {job_id}): duration pre-filter failed: {e}. "
                f"Proceeding with matching normally.",
                exc_info=True,
            )

        # 5. Acquire semaphore to limit concurrent matching
        if self._match_semaphore is not None:
            logger.info(f"[MATCH] Title {title_id} (Job {job_id}): waiting for match semaphore...")
            await self._match_semaphore.acquire()
            logger.info(f"[MATCH] Title {title_id} (Job {job_id}): acquired match semaphore")

        # 6. Transition title to MATCHING
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if title:
                title.state = TitleState.MATCHING
                session.add(title)
                await session.commit()
                await ws_manager.broadcast_title_update(
                    job_id,
                    title.id,
                    title.state.value,
                    duration_seconds=title.duration_seconds,
                    file_size_bytes=title.file_size_bytes,
                )

            # Belt-and-suspenders: make sure the job itself reflects MATCHING the
            # moment a real per-title match begins (see _converge_job_to_matching).
            await self._converge_job_to_matching(session, job_id)

        # A hinted conjoined track needs a deeper scan before its vote runs can
        # confirm more than two episodes.
        num_points = _scan_points_for_hint(num_points, conjoined_hint)

        # 7. Run matching
        try:
            await self._match_single_file_inner(
                job_id,
                title_id,
                file_path,
                num_points,
                min_vote_count,
                advisory=advisory,
                conjoined_hint=conjoined_hint,
                roster_size=roster_size,
            )
        except Exception as e:
            logger.exception(
                f"[MATCH] Title {title_id} (Job {job_id}): error in _match_single_file_inner: {e}"
            )
            raise
        finally:
            if self._match_semaphore is not None:
                self._match_semaphore.release()
                logger.info(f"[MATCH] Title {title_id} (Job {job_id}): released match semaphore")

    async def _episode_runtimes_for_job(
        self,
        job_id: int,
        tmdb_id: int | None,
        detected_title: str | None,
        detected_season: int | None,
    ) -> list[int]:
        """Episode runtimes (minutes) for the job's season, cached per job.

        Takes scalars rather than a ``DiscJob`` so the caller can release its DB
        session before this (network) TMDB lookup: holding a pooled connection
        across the round-trip, across every title of every active job, is what
        exhausted the connection pool. Backs the duration pre-filter that flags
        non-episode bonus tracks as extras before the matcher forces them onto an
        episode.
        """
        if job_id in self._episode_runtimes:
            return self._episode_runtimes[job_id]

        # Collapse the cold-window stampede: in a multi-season import, every
        # title of a job hits this at once. The lock makes only the first caller
        # perform the (network) TMDB fetch; the rest await it and read the
        # populated cache via the double-check below. Because the caller already
        # released its DB session, a title waiting on this lock holds no pooled
        # connection — without that ordering the lock would merely convert a
        # connection-per-fetch storm into a connection-per-waiter storm.
        async with self._episode_runtimes_locks[job_id]:
            if job_id in self._episode_runtimes:
                return self._episode_runtimes[job_id]

            from app.matcher.tmdb_client import (
                fetch_season_episode_runtimes,
                fetch_show_id,
            )

            # Prefer the job's authoritative tmdb_id (e.g. set when the user
            # re-identified a same-name collision in review). Re-resolving by name
            # here would return the dominant same-name twin (Frasier 1993 #3452,
            # 24×23min) instead of the re-identified revival (#195241, 10 eps),
            # whose real episodes would then fail the duration filter and be
            # misclassified as extras. Sibling to PR #282's curator/chromaprint/LLM
            # threading.
            if tmdb_id:
                show_id = str(tmdb_id)
            else:
                show_id = await asyncio.to_thread(fetch_show_id, detected_title)
            if show_id:
                from app.core.episode_namespace import (
                    NAMESPACE_TVDB,
                    current_namespace,
                    season_runtimes,
                )

                if current_namespace() == NAMESPACE_TVDB:
                    from app.services.config_service import get_config

                    # get_config opens and releases its own short session, so
                    # no pooled connection is held across the roster fetch.
                    cfg = await get_config()
                    runtimes = await asyncio.to_thread(
                        season_runtimes, show_id, detected_season, cfg.tmdb_api_key
                    )
                else:
                    runtimes = await asyncio.to_thread(
                        fetch_season_episode_runtimes, show_id, detected_season
                    )
            else:
                runtimes = []
            self._episode_runtimes[job_id] = runtimes
            return runtimes

    async def _converge_job_to_matching(self, session, job_id: int) -> None:
        """Ensure the parent job reflects MATCHING the moment a title starts matching.

        Belt-and-suspenders for the import-folder dashboard: the job-level MATCHING
        broadcast is normally emitted once by identify_from_staging (or the rip path)
        when it kicks off matching. If that transition was ever skipped or raced, the
        card would stay on the scanning radar while titles match in the background —
        the exact import-watch-folder symptom PR #307 fixed. Converging here, at the
        point real matching begins, makes "a title is matching ⇒ the job shows
        matching" a local invariant instead of relying solely on a remote one-shot.

        Acts ONLY on a job still in IDENTIFYING, so the REVIEW_NEEDED deep-rematch
        path and an already-MATCHING job are untouched (no duplicate broadcasts, no
        wrong transitions). Idempotent: the first title converges the job, the rest
        no-op.
        """
        job = await session.get(DiscJob, job_id)
        if job and job.state == JobState.IDENTIFYING:
            if await self._state_machine.transition(
                job, JobState.MATCHING, session, broadcast=False
            ):
                await ws_manager.broadcast_job_update(job_id, JobState.MATCHING.value)

    async def _maybe_pin_converged_season(self, session, job_id: int) -> None:
        """Pin ``job.detected_season`` once cross-season matching converges (B6).

        A gate-D unknown-season disc matches every title across ALL seasons
        (``detected_season is None`` → the matcher's season-unknown path),
        which is expensive: TF-IDF against every season's references, per
        title. Physical discs are season-coherent in practice, so once two
        MATCHED titles agree on a season — with zero MATCHED disagreement —
        the disc's season is effectively known. Pinning it makes subsequent
        title dispatches take the cheap single-season path (each title
        re-reads the job row in its own fresh session, both for the duration
        pre-filter and for the matcher call) and re-engages the chromaprint
        prepass (curator.match_single_file only runs the prepass when
        ``season`` is truthy — the season-unknown branch returns before it).
        Matches already in flight keep the season value they captured; they
        finish their cross-season scan undisturbed.

        Only MATCHED titles vote: REVIEW-state titles (low-confidence guesses)
        and unparseable ``matched_episode`` values ("extra", None) are never
        counted, on either side of the agree/disagree rule.

        CONSTRAINT — imports must never pin: a flat watch-folder import
        (``drive_id == "import"``) legitimately mixes episodes from MANY
        seasons in one job, and its early titles can easily land same-season
        by chance; pinning would then force every later title through the
        wrong single-season scan. The zero-disagreement rule protects discs
        (a genuinely mixed disc accrues a disagreeing MATCHED title and never
        reaches 0-disagree), but it cannot protect an import's first two
        titles — so imports are excluded outright.

        Concurrency: parallel titles can commit MATCHED near-simultaneously
        and both evaluate this. Double-pinning DIFFERENT seasons is
        impossible: the MATCHED set only grows during matching, and a pin
        requires every parsed MATCHED season to agree — a later evaluation
        sees a superset that still contains the first pin's agreeing titles,
        so conflicting evidence fails the zero-disagree rule instead. The
        worst race residue is a duplicate pin of the SAME season (an
        idempotent re-commit plus a duplicate broadcast).

        Also retires a ``kind="season"`` identity CTA in the same commit —
        the question answered itself. Blocking kinds (name/reidentify) are
        left alone: they shouldn't coexist with MATCHED titles (blocking
        prompts park titles QUEUED), but if one ever does, only the answer
        endpoints may clear it.
        """
        job = await session.get(DiscJob, job_id)
        if not job:
            return
        # Fresh read: this session loaded the job before the (long) match ran,
        # and a sibling title's pin commits in ANOTHER session — with
        # expire_on_commit=False, session.get alone would hand back that stale
        # snapshot and re-run a pin that already happened.
        await session.refresh(job)
        if job.detected_season is not None:
            return
        if job.drive_id == "import":
            return
        matched_titles = (
            (
                await session.execute(
                    select(DiscTitle).where(
                        DiscTitle.job_id == job_id,
                        DiscTitle.state == TitleState.MATCHED,
                    )
                )
            )
            .scalars()
            .all()
        )
        seasons: list[int] = []
        for t in matched_titles:
            m = _SEASON_FROM_EP_CODE_RE.match((t.matched_episode or "").strip())
            if m:
                seasons.append(int(m.group(1)))
        if len(seasons) < 2 or len(set(seasons)) != 1:
            return

        season = seasons[0]
        job.detected_season = season
        # Drop any runtime roster cached while the season was a DIFFERENT value.
        # Normally there is none (an unpinned job skips the duration pre-filter
        # entirely), but a job that was unpinned by the cross-season retry left one
        # behind for the season that matched nothing — and the pre-filter reads
        # this cache by job id alone, so the next title would size itself against
        # the wrong season's episodes.
        self._episode_runtimes.pop(job_id, None)
        cleared = prompt_kind(job.identity_prompt_json) == "season"
        if cleared:
            job.identity_prompt_json = None
        session.add(job)
        await session.commit()
        logger.info(
            f"[MATCH] Job {job_id}: {len(seasons)} matched titles agree on season "
            f"{season} with zero disagreement — pinning detected_season so remaining "
            f"titles take the single-season path" + (" (season prompt retired)" if cleared else "")
        )
        # state=None → "unchanged" on the frontend merge; "" clears the CTA
        # (the enumerated-WS clear pattern), None leaves it untouched.
        await ws_manager.broadcast_job_update(
            job_id,
            None,
            detected_season=season,
            identity_prompt_json="" if cleared else None,
        )

    async def _match_single_file_inner(
        self,
        job_id: int,
        title_id: int,
        file_path: Path,
        num_points: int | None = None,
        min_vote_count: int | None = None,
        advisory: bool = False,
        conjoined_hint: int | None = None,
        roster_size: int | None = None,
    ) -> None:
        """Inner matching logic, called under the match semaphore.

        ``advisory`` (manual per-track re-match): a confident result is held in
        REVIEW with ``forced_review`` and the contribution enqueue is skipped, so
        nothing is auto-organized and an unconfirmed match never poisons the
        fingerprint corpus.

        ``conjoined_hint`` is the episode count the duration pre-filter admitted this
        track on (see ``_conjoined_episode_count``), or None for an ordinary track. A
        hinted track is parked for review even when the vote runs cannot confirm it,
        because ASR still returns one confident episode and naming the file after it
        would silently drop the rest.
        """
        match_start = time.monotonic()

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            title = await session.get(DiscTitle, title_id)
            if not job or not title:
                logger.warning(
                    f"[MATCH] Title {title_id} (Job {job_id}): DB record not found, aborting"
                )
                return

            file_size_mb = 0
            try:
                file_size_mb = file_path.stat().st_size / 1024 / 1024
            except OSError:
                pass

            logger.info(
                f"[MATCH] Title {title_id} (Job {job_id}): starting episode matching — "
                f"file={file_path.name} ({file_size_mb:.0f} MB), "
                f"series={job.detected_title!r}, season={job.detected_season}"
            )

            try:
                # Define progress callback
                loop = asyncio.get_running_loop()
                _json_dumps = json.dumps

                def on_progress(stage: str, percent: float, vote_data: list | None = None):
                    if self._note_activity:
                        try:
                            self._note_activity(job_id)
                        except Exception:
                            # Best-effort watchdog heartbeat; never let it disrupt matching.
                            pass
                    try:
                        details = None
                        if vote_data:
                            best = vote_data[0]
                            details = _json_dumps(
                                {
                                    "score": best["score"],
                                    "vote_count": best["vote_count"],
                                    "target_votes": best.get("target_votes", 5),
                                    "runner_ups": vote_data,
                                }
                            )
                        coro = ws_manager.broadcast_title_update(
                            job_id,
                            title_id,
                            TitleState.MATCHING.value,
                            match_stage=stage,
                            match_progress=percent,
                            match_details=details,
                        )
                        fut = asyncio.run_coroutine_threadsafe(coro, loop)

                        def _log_broadcast_error(f) -> None:
                            try:
                                f.result()
                            except Exception as exc:
                                logger.warning(
                                    f"[MATCH] Title {title_id}: progress broadcast failed: {exc}"
                                )

                        fut.add_done_callback(_log_broadcast_error)
                    except Exception as e:
                        logger.warning(f"[MATCH] Title {title_id}: progress callback error: {e}")

                # Attach a process-shared PackCache to the curator (idempotent).
                # EpisodeCurator._chromaprint_prepass reads getattr(self, "_pack_cache", None);
                # wiring it here ensures the cache survives across titles in the same process.
                if not hasattr(episode_curator, "_pack_cache"):
                    from app.services.fingerprint_pack_cache import PackCache

                    episode_curator._pack_cache = PackCache()

                # Run the episode matcher
                logger.info(
                    f"[MATCH] Title {title_id} (Job {job_id}): calling episode_curator.match_single_file for {file_path.name}"
                )
                # Queue-aware safety net: bound a single match by the per-track
                # ceiling (reuses timeout_matching_seconds; 0/None = no limit). The
                # clock starts here — i.e. only once a slot is acquired and matching
                # is underway — so a track merely waiting in the QUEUED line is never
                # penalized. On timeout, wait_for cancels the matcher coroutine, which
                # unwinds to _run_match_single_file's `finally` and releases the
                # semaphore so the next QUEUED track gets the freed slot. (If the
                # matcher offloaded blocking ASR to a thread, the slot still frees;
                # the orphaned thread runs to process exit — acceptable.)
                from app.services.config_service import get_config

                _cfg = await get_config()
                match_ceiling = _cfg.timeout_matching_seconds if _cfg else 0
                _match_coro = episode_curator.match_single_file(
                    file_path,
                    series_name=job.detected_title,
                    season=job.detected_season,
                    progress_callback=on_progress,
                    num_points=num_points,
                    min_vote_count=min_vote_count,
                    tmdb_id=job.tmdb_id,
                )
                try:
                    if match_ceiling and match_ceiling > 0:
                        result = await asyncio.wait_for(_match_coro, timeout=match_ceiling)
                    else:
                        result = await _match_coro
                except TimeoutError:
                    logger.warning(
                        f"[MATCH] Title {title_id} (Job {job_id}): match timed out after "
                        f"{match_ceiling}s — routing to review. The forced_review flag stops "
                        f"review-escalation from re-dispatching it into a timeout loop."
                    )
                    title.state = TitleState.REVIEW
                    # Merge, don't overwrite: a concurrent skip_title may have stamped
                    # its own forced_review reason while this match was running. Preserve
                    # it (setdefault) so the audit trail isn't rewritten to "timed out".
                    # Mirrors JobManager._forced_review_details.
                    _md: dict = {}
                    if title.match_details:
                        try:
                            parsed = json.loads(title.match_details)
                            if isinstance(parsed, dict):
                                _md = parsed
                        except (json.JSONDecodeError, TypeError):
                            _md = {}
                    _md["forced_review"] = True
                    _md.setdefault("reason", f"match timed out after {match_ceiling}s")
                    title.match_details = json.dumps(_md)
                    session.add(title)
                    await session.commit()
                    await ws_manager.broadcast_title_update(
                        job_id,
                        title_id,
                        title.state.value,
                        match_details=title.match_details,
                    )
                    await self._check_job_completion(session, job_id)
                    return

                elapsed = time.monotonic() - match_start

                # Race guard: if the title was force-advanced or per-track-skipped
                # while this match was running, respect that decision — don't clobber
                # match_details (which would wipe the forced_review flag and let the
                # review-escalation re-dispatch the title, manifesting as
                # "Skip/Force does nothing").
                if title.match_details:
                    try:
                        existing = json.loads(title.match_details)
                    except (json.JSONDecodeError, TypeError):
                        existing = None
                    if isinstance(existing, dict) and existing.get("forced_review"):
                        logger.info(
                            f"[MATCH] Title {title_id} (Job {job_id}): force-advanced during "
                            f"match ({elapsed:.1f}s) — leaving title untouched."
                        )
                        await self._check_job_completion(session, job_id)
                        return

                # Update title with match result. These in-memory writes are
                # provisional: on the DiscDB-fallback path below, try_discdb_assignment
                # overwrites both fields with the DiscDB episode (conf 0.99) and commits
                # before returning, so no stale ASR value reaches the DB. The ordering
                # matters — keep DiscDB's pre-commit work (dict lookups + formatting,
                # which can't raise the caught exception types) failure-free so the outer
                # error handler can never persist this stale ASR code to REVIEW.
                title.matched_episode = result.episode_code
                title.match_confidence = result.confidence

                # Set when the disc's TheDiscDB mapping contradicts ASR; written into
                # match_details below, after the matcher's own details.
                disagreement: dict | None = None

                if result.needs_review or advisory:
                    # ASR-preferred precedence: a very low-confidence ASR result
                    # (not a deliberate manual re-match) defers to a DiscDB episode
                    # mapping when one exists, instead of going to review. DiscDB
                    # numbers by disc order (not aired order), so it is trusted only
                    # when ASR could not produce a usable match.
                    # Invariant: the curator always sets needs_review=True for a
                    # low-confidence result, so a confidence below the floor implies
                    # we are inside this branch. The fallback can therefore only
                    # auto-organize via a DiscDB mapping, never by confidence alone.
                    #
                    # A conjoined track must never take the DiscDB disc-order
                    # fallback. That mapping reflects the DiscDB title layout, not
                    # this track's audio: a single-episode mapping would be committed
                    # MATCHED at 0.99 (a combined one is parked in review) and either
                    # way match_details is overwritten, destroying the verdict on the
                    # way out. Worse,
                    # the bypass is CORRELATED with what it would bypass: a conjoined
                    # track splits its votes between two episodes, and that split is
                    # exactly what drags confidence below this floor. Skipping the
                    # fallback leaves the track to the review routing below.
                    if (
                        not advisory
                        and not conjoined_hint
                        and not _is_multi_episode_result(result.match_details)
                        and result.confidence < DISCDB_FALLBACK_ASR_FLOOR
                    ):
                        if await self.try_discdb_assignment(job_id, title, session):
                            logger.info(
                                f"[MATCH] Title {title_id} (Job {job_id}): ASR confidence "
                                f"{result.confidence:.2f} < {DISCDB_FALLBACK_ASR_FLOOR}; "
                                f"assigned episode from DiscDB mapping (disc-order fallback)."
                            )
                            await self._check_job_completion(session, job_id)
                            return

                    # A low-confidence result always goes to REVIEW — even when the
                    # matcher emits a best-guess episode code. Auto-organizing a
                    # borderline guess silently mis-files content (e.g. a bonus
                    # track that slipped past the duration pre-filter lands on the
                    # wrong episode instead of being flagged as an extra). The
                    # auto review-escalation deep re-matches it next; if it still
                    # can't resolve, the user decides. matched_episode is kept as
                    # the inspector's starting suggestion.
                    #
                    # ``advisory`` (manual per-track re-match) forces this branch
                    # even for a confident result: a user-initiated re-match must
                    # surface its candidate for confirmation, never auto-organize.
                    title.state = TitleState.REVIEW
                    # Already held: record a contradicting mapping so the review
                    # page shows it beside the matcher's guess, a manual re-match's
                    # candidate included.
                    disagreement = self._discdb_disagreement(job_id, title, job, result)

                    _why = (
                        "advisory (manual re-match)"
                        if advisory and not result.needs_review
                        else "needs review"
                    )
                    logger.info(
                        f"[MATCH] Title {title_id} (Job {job_id}): {_why} — "
                        f"episode={result.episode_code}, confidence={result.confidence:.2f}, "
                        f"state={title.state.value}, elapsed={elapsed:.1f}s"
                    )
                elif disagreement := self._discdb_disagreement(job_id, title, job, result):
                    # A confident ASR match the disc's own mapping contradicts. Held
                    # before the fingerprint work below, so a match that may be
                    # wrong is never contributed to the network.
                    title.state = TitleState.REVIEW
                    # TheDiscDB's listing and the match are external data: keep them
                    # from splitting the log line.
                    discdb_episode = disagreement["discdb_disagreement"].get("discdb_episode")
                    logger.info(
                        sanitize_log_value(
                            f"[MATCH] Title {title_id} (Job {job_id}): held for review — "
                            f"episode={result.episode_code}, "
                            f"confidence={result.confidence:.2f} "
                            f"contradicts the disc's mapping ({discdb_episode!r}), "
                            f"elapsed={elapsed:.1f}s"
                        )
                    )
                else:
                    title.state = TitleState.MATCHED
                    logger.info(
                        f"[MATCH] Title {title_id} (Job {job_id}): matched (deferred) — "
                        f"episode={result.episode_code}, confidence={result.confidence:.2f}, "
                        f"elapsed={elapsed:.1f}s"
                    )

                    # Phase 1: extract chromaprint fingerprint (best-effort; failure does not block match)
                    try:
                        from app.matcher.chromaprint_extractor import ChromaprintExtractor
                        from app.services.config_service import get_config

                        cfg = await get_config()
                        skip_reason = _chromaprint_skip_reason(
                            title,
                            file_path,
                            pseudonym=cfg.contribution_pseudonym,
                            contributions_enabled=cfg.enable_fingerprint_contributions,
                        )
                        fpcalc_path = (
                            None if skip_reason else await _resolve_fpcalc_path(cfg.fpcalc_path)
                        )
                        fingerprint_plan = (
                            await asyncio.to_thread(_plan_file_audio, file_path)
                            if fpcalc_path
                            else None
                        )
                        if skip_reason:
                            logger.debug(
                                f"Skipping chromaprint for title {title.id}: {skip_reason}"
                            )
                        elif fpcalc_path and not _may_fingerprint(fingerprint_plan):
                            logger.info(
                                f"Skipping chromaprint for title {title.id}: the disc's "
                                "default audio is not the stream matching used"
                            )
                        elif fpcalc_path:
                            ffmpeg_path = await _resolve_ffmpeg_path(cfg.ffmpeg_path)
                            extractor = ChromaprintExtractor(
                                fpcalc_path=fpcalc_path, ffmpeg_path=ffmpeg_path
                            )
                            fp_result = await extractor.extract(str(file_path))
                            title.chromaprint_blob = fp_result.to_blob()
                            title.chromaprint_extracted_at = datetime.now(UTC)
                        else:
                            logger.debug(
                                f"fpcalc not configured; skipping chromaprint extraction for title {title.id}"
                            )
                    except Exception as e:
                        # Graceful degradation: matching already succeeded; log and continue
                        logger.warning(
                            f"Chromaprint extraction failed for title {title.id}: {e}",
                            exc_info=True,
                        )

                    # Tag the source as chromaprint when the cascade accepted via
                    # chromaprint so the contribution enqueue maps to
                    # "engram_chromaprint_corroboration" rather than "engram_asr".
                    if (result.match_details or {}).get("chromaprint_accepted"):
                        title.match_source = "engram_chromaprint"

                    # Phase 1: enqueue contribution if extraction produced a
                    # fingerprint. Never contribute a conjoined track: its
                    # fingerprint spans two episodes but would be published under
                    # the single winning code, poisoning the shared corpus for every
                    # other user. Mirrors the advisory path, which skips the enqueue
                    # for the weaker reason that the match is merely unconfirmed.
                    if title.chromaprint_blob and _may_contribute_fingerprint(
                        title.matched_episode, conjoined_hint, result.match_details
                    ):
                        try:
                            from app.services.config_service import get_config as _get_config
                            from app.services.contribution_queue import ContributionQueue

                            _cfg = await _get_config()
                            if _cfg.contribution_pseudonym:
                                _se = _contribution_season_episode(job, title.matched_episode)
                                season_num = _se[0] if _se else None
                                episode_num = _se[1] if _se else None
                                disc_hash = None
                                if getattr(job, "content_hash", None):
                                    try:
                                        disc_hash = bytes.fromhex(job.content_hash)
                                    except (TypeError, ValueError):
                                        disc_hash = None
                                tmdb_id_val = 0
                                if getattr(job, "tmdb_id", None):
                                    try:
                                        tmdb_id_val = int(job.tmdb_id)
                                    except (TypeError, ValueError):
                                        tmdb_id_val = 0
                                if _se is None:
                                    # TheTVDB-numbered code with no 1:1 TMDB equivalent
                                    # (or unparseable): the network is TMDB-keyed.
                                    logger.debug(
                                        f"Skipping contribution for title {title.id}: "
                                        "episode code has no TMDB equivalent"
                                    )
                                elif tmdb_id_val == 0:
                                    # Skip enqueue rather than poison Phase 2 with
                                    # un-attributable contributions. The chromaprint
                                    # is still stored on DiscTitle for diagnostic use.
                                    logger.debug(
                                        f"Skipping contribution for title {title.id}: "
                                        "no usable tmdb_id on parent job"
                                    )
                                else:
                                    # Map DiscTitle.match_source onto FingerprintContribution's
                                    # documented value set (engram_asr / engram_discdb /
                                    # bootstrap / user_review). The raw "engram" value used
                                    # internally for ASR matches is not a documented
                                    # contribution source.
                                    _contrib_source = _MATCH_SOURCE_TO_CONTRIB.get(
                                        title.match_source or "", "engram_asr"
                                    )
                                    await ContributionQueue().enqueue(
                                        session=session,
                                        title_id=title.id,
                                        chromaprint_blob=title.chromaprint_blob,
                                        tmdb_id=tmdb_id_val,
                                        season=season_num,
                                        episode=episode_num,
                                        match_confidence=float(title.match_confidence or 0.0),
                                        match_source=_contrib_source,
                                        disc_content_hash=disc_hash,
                                        pseudonym=_cfg.contribution_pseudonym,
                                        show_title=getattr(job, "tmdb_name", None)
                                        or getattr(job, "detected_title", None),
                                        contributions_enabled=_cfg.enable_fingerprint_contributions,
                                    )
                        except Exception as e:
                            logger.warning(
                                f"Failed to enqueue contribution for title {title.id}: {e}",
                                exc_info=True,
                            )

                # Stamp the roster size the duration pre-filter measured this title
                # against, beside the corpus size the matcher recorded. Both live in
                # match_details so every later reader -- the conjoined-hint gate
                # below, the ordering projection at organize time -- can tell whether
                # the episode code is a coordinate in the same numbering scheme TMDB
                # uses, without re-deriving either number.
                if roster_size and isinstance(result.match_details, dict):
                    result.match_details.setdefault("roster_size", roster_size)

                if result.match_details:
                    try:
                        title.match_details = json.dumps(result.match_details)
                    except Exception as e:
                        logger.error(f"Failed to dump match_details: {e}")
                elif _title_details(title).get("error") == REFERENCES_UNREADABLE_ERROR_CODE:
                    # A re-match that returned no details must not resurface an
                    # earlier refusal and its "could not be read" message.
                    title.match_details = None

                if disagreement:
                    _apply_discdb_disagreement(title, disagreement, conjoined_hint)

                if advisory:
                    # Stamp the user-initiated re-match as a deliberate
                    # hand-to-human: ``forced_review`` makes _is_rematchable_review
                    # skip it, so the auto review/conflict escalation never
                    # re-dispatches the surfaced candidate behind the user's back.
                    try:
                        _md = json.loads(title.match_details) if title.match_details else {}
                        if not isinstance(_md, dict):
                            _md = {}
                    except (json.JSONDecodeError, TypeError):
                        _md = {}
                    _md["forced_review"] = True

                    # Warn right in review if this candidate is already organized by
                    # another track on the SAME disc — the "an extra got force-matched
                    # to an episode that already ripped" case the user hit. (Cross-job
                    # / library duplicates can't be known without organizing; they
                    # surface at confirm time via the organizer's FILE_EXISTS handling.)
                    if result.episode_code:
                        siblings = (
                            (
                                await session.execute(
                                    select(DiscTitle).where(
                                        DiscTitle.job_id == job_id,
                                        DiscTitle.id != title_id,
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        if any(
                            s.state == TitleState.COMPLETED
                            and _same_episode_code(s.matched_episode, result.episode_code)
                            for s in siblings
                        ):
                            _md["error"] = "file_exists"
                            _md["message"] = (
                                f"{result.episode_code} is already organized by another "
                                "track on this disc — likely a duplicate or extra. "
                                "Reassign the episode or mark it as an Extra."
                            )

                    title.match_details = json.dumps(_md)

                # Neither a title the matcher refused (unusable references) nor a
                # conjoined track may be auto-organized under a single code.
                routed = _route_unconfirmable_title(title, conjoined_hint)
                if routed:
                    # ids sanitized for the same reason as the pre-filter log above.
                    logger.info(
                        f"[MATCH] Title {sanitize_log_value(title_id)} "
                        f"(Job {sanitize_log_value(job_id)}): routed to review "
                        f"as {routed} (hint={conjoined_hint})"
                    )

                # Only attribute the match to Engram when an episode match was
                # actually recorded. A title routed to REVIEW with no episode must
                # not carry the "ENGRAM" provider badge — that implies a confident
                # auto-match the matcher never made.
                # Preserve "engram_chromaprint" if already set above (chromaprint
                # cascade path) — it must not be overwritten with the generic label.
                if title.state == TitleState.MATCHED and title.match_source != "engram_chromaprint":
                    title.match_source = "engram"

                # Extract match stats for broadcast
                matches_found = 1
                matches_rejected = 0

                if title.match_details:
                    try:
                        details = json.loads(title.match_details)
                        runner_ups = details.get("runner_ups", [])
                        matches_found += len(runner_ups)
                        matches_rejected = len(
                            [r for r in runner_ups if r.get("confidence", 0) < 0.5]
                        )
                    except (json.JSONDecodeError, KeyError, TypeError):
                        pass

                session.add(title)
                await session.commit()

                # Broadcast update
                await self._broadcaster.broadcast_job_state_changed(job_id, job.state)
                await ws_manager.broadcast_title_update(
                    job_id,
                    title.id,
                    title.state.value,
                    matched_episode=title.matched_episode,
                    match_confidence=title.match_confidence,
                    duration_seconds=title.duration_seconds,
                    file_size_bytes=title.file_size_bytes,
                    matches_found=matches_found,
                    matches_rejected=matches_rejected,
                    match_details=title.match_details,
                )

                # Walk-away B6: this MATCHED commit may be the one that converges
                # an unknown-season disc — evaluate the season pin now so the next
                # dispatched title already takes the single-season path. Best-effort
                # in its own guard: the match above is committed, and a pin failure
                # must not trip the outer except into re-marking the title REVIEW.
                if title.state == TitleState.MATCHED:
                    try:
                        await self._maybe_pin_converged_season(session, job_id)
                    except Exception as e:
                        logger.warning(
                            f"[MATCH] Job {job_id}: season-pin evaluation failed: {e}",
                            exc_info=True,
                        )

                # Check if ALL titles are done
                await self._check_job_completion(session, job_id)

            except (MatchingError, OSError, ValueError):
                elapsed = time.monotonic() - match_start
                logger.exception(
                    f"[MATCH] Title {title_id} (Job {job_id}): matching error after "
                    f"{elapsed:.1f}s — {file_path.name}. Needs manual assignment."
                )
                title.state = TitleState.REVIEW
                session.add(title)
                await session.commit()
                await self._check_job_completion(session, job_id)

    async def _handle_extras(
        self,
        job_id,
        title_id,
        title,
        job,
        file_path,
        title_minutes,
        runtimes,
        session,
    ):
        """Handle extras based on policy. Returns True if title was handled."""
        logger.info(
            f"[MATCH] Title {title_id} (Job {job_id}): duration {title_minutes:.0f}min "
            f"doesn't match any episode runtime {runtimes} "
            f"(window -{EPISODE_DURATION_UNDER_TOLERANCE_MIN}/"
            f"+{EPISODE_DURATION_OVER_TOLERANCE_MIN}min). "
            f"Detected as extra."
        )

        from app.services.config_service import get_config as get_db_config

        db_config = await get_db_config()
        extras_policy = db_config.extras_policy

        if extras_policy == "skip":
            logger.info(f"[MATCH] Title {title_id}: extras policy is 'skip', discarding.")
            title.state = TitleState.COMPLETED
            title.is_extra = True
            title.match_details = json.dumps(
                {
                    "auto_sorted": "extras",
                    "action": "skipped",
                    "reason": f"Duration {title_minutes:.0f}min doesn't match episode runtimes",
                }
            )
            session.add(title)
            await session.commit()
            await ws_manager.broadcast_title_update(
                job_id,
                title.id,
                title.state.value,
                is_extra=title.is_extra,
                match_details=title.match_details,
            )
            await self._check_job_completion(session, job_id)
            return True

        if extras_policy == "ask":
            logger.info(f"[MATCH] Title {title_id}: extras policy is 'ask', sending to review.")
            title.state = TitleState.REVIEW
            title.is_extra = True
            title.match_details = json.dumps(
                {
                    "auto_sorted": "extras",
                    "action": "review",
                    "reason": f"Duration {title_minutes:.0f}min doesn't match episode runtimes",
                }
            )
            session.add(title)
            await session.commit()
            await ws_manager.broadcast_title_update(
                job_id,
                title.id,
                title.state.value,
                is_extra=title.is_extra,
                match_details=title.match_details,
            )
            await self._check_job_completion(session, job_id)
            return True

        # Default: "keep" — defer organization to end-of-disc finalize.
        # The extra rides the normal MATCHED -> finalize path like any other
        # track: a cleanly-matched disc files it into Extras/ at finalize and
        # auto-completes, while a disc that goes to review shows it as an
        # ordinary, reassignable track (pre-labelled "extra"). Organizing here
        # would set COMPLETED early and freeze it in the review UI's read-only
        # "Processed" list — the bug this fixes.
        title.state = TitleState.MATCHED
        title.is_extra = True
        title.matched_episode = "extra"
        # Deliberate classification, not a low-confidence ASR guess. A high
        # confidence keeps the review page's first-unresolved-title focus from
        # landing on an already-decided extra instead of a real REVIEW title.
        title.match_confidence = 1.0
        title.match_details = json.dumps(
            {
                "auto_sorted": "extras",
                "action": "deferred",
                "reason": f"Duration {title_minutes:.0f}min doesn't match episode runtimes",
            }
        )
        session.add(title)
        await session.commit()
        await ws_manager.broadcast_title_update(
            job_id,
            title.id,
            title.state.value,
            matched_episode=title.matched_episode,
            match_confidence=title.match_confidence,
            is_extra=title.is_extra,
            match_details=title.match_details,
        )
        await self._check_job_completion(session, job_id)
        return True

    async def _handle_file_wait_result(
        self,
        wait_result: FileWaitResult,
        job_id: int,
        title_id: int,
        file_path: Path,
    ) -> bool:
        """Act on a `_wait_for_file_ready` outcome.

        Returns True if the title was routed to review/failed and the caller
        must stop processing it; False to proceed with matching. Any value that
        is not TRUNCATED or TIMEOUT (e.g. a legacy ``True`` from older test
        stubs) is treated as READY.
        """
        if wait_result == FileWaitResult.TRUNCATED:
            # Route to REVIEW with the rip-failure code so the title is
            # re-rippable (Feature C) and the rest of the disc can finish.
            await self.route_rip_failure_to_review(
                job_id, title_id, "incomplete_rip", INCOMPLETE_RIP_MESSAGE
            )
            return True

        if wait_result == FileWaitResult.TIMEOUT:
            logger.error(
                f"[MATCH] Title {title_id} (Job {job_id}): file never became ready, "
                f"skipping match for {file_path.name}"
            )
            async with async_session() as session:
                title = await session.get(DiscTitle, title_id)
                if title:
                    title.state = TitleState.FAILED
                    session.add(title)
                    await session.commit()
                    await ws_manager.broadcast_title_update(
                        job_id, title_id, TitleState.FAILED.value
                    )
                await self._check_job_completion(session, job_id)
            return True

        return False

    async def _wait_for_file_ready(
        self,
        file_path: Path,
        title_id: int,
        job_id: int,
        timeout: float | None = None,
    ) -> FileWaitResult:
        """Wait until a ripped file is finalized on disk.

        Returns READY when the file is complete (or has stopped growing at a
        plausible size), TRUNCATED when it has clearly stopped far below the
        scanned size (an aborted rip), or TIMEOUT if it never stabilized.
        """
        from app.services.config_service import get_config

        config = await get_config()
        check_interval = config.ripping_file_poll_interval
        required_stable = config.ripping_stability_checks

        # Expected (disc-scan estimate) size and duration from the DB.
        expected_size = 0
        expected_duration = 0
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if title and title.file_size_bytes:
                expected_size = title.file_size_bytes
            if title and title.duration_seconds:
                expected_duration = title.duration_seconds

        # How far into the file ffprobe could read, for the size it was measured
        # at; re-probed only if the file changes size afterwards.
        probed_at_size = -1
        probed_duration: float | None = None

        async def _plays_full_length(size: int) -> bool | None:
            """True/False once ffprobe has read the file's tail, None if it cannot."""
            nonlocal probed_at_size, probed_duration
            if expected_duration <= 0:
                return None
            if probed_at_size != size:
                probed_duration = await asyncio.to_thread(
                    _probe_timestamp_near, file_path, expected_duration * PROBE_SEEK_RATIO
                )
                probed_at_size = size
            if probed_duration is None:
                return None
            return probed_duration >= expected_duration * COMPLETE_DURATION_RATIO

        if timeout is None:
            if expected_size > 0:
                base_timeout = (expected_size / (1024 * 1024)) * 2
                timeout = max(config.ripping_file_ready_timeout, base_timeout)
            else:
                timeout = config.ripping_file_ready_timeout

        last_size = -1
        stable_count = 0  # fast-path only (size_ratio >= READY_SIZE_RATIO)
        start = time.monotonic()
        last_growth_time = start  # slow-path: updated whenever file size changes

        logger.info(
            f"[MATCH] Title {title_id} (Job {job_id}): waiting for file to finish "
            f"writing: {file_path.name} (expected ~{expected_size / 1024 / 1024:.0f} MB, "
            f"timeout {timeout:.0f}s)"
        )

        def _readable() -> bool:
            try:
                with open(file_path, "rb") as _f:
                    _f.read(1)
                return True
            except PermissionError:
                logger.debug(
                    f"[MATCH] Title {title_id} (Job {job_id}): size stable but file "
                    f"still locked ({file_path.name}) — waiting..."
                )
                return False

        async def _broadcast(progress: float, actual: int) -> None:
            await ws_manager.broadcast_title_update(
                job_id,
                title_id,
                TitleState.QUEUED.value,
                match_stage="waiting_for_file",
                match_progress=progress,
                expected_size_bytes=expected_size,
                actual_size_bytes=actual,
            )

        while time.monotonic() - start < timeout:
            if not file_path.exists():
                logger.debug(
                    f"[MATCH] Title {title_id} (Job {job_id}): file not yet on disk, "
                    f"waiting... ({file_path.name})"
                )
                await _broadcast(0.0, 0)
                await asyncio.sleep(check_interval)
                continue

            try:
                current_size = file_path.stat().st_size
            except OSError as e:
                logger.debug(
                    f"[MATCH] Title {title_id} (Job {job_id}): cannot stat file ({e}), retrying..."
                )
                await asyncio.sleep(check_interval)
                continue

            if current_size > 0 and current_size == last_size:
                stable_count += 1
                size_ratio = current_size / expected_size if expected_size > 0 else 1.0
                elapsed_idle = time.monotonic() - last_growth_time

                if size_ratio >= READY_SIZE_RATIO:
                    size_info = f"check {stable_count}/{required_stable}"
                else:
                    size_info = f"{elapsed_idle:.0f}s/{TRUNCATED_STABLE_GRACE_SECONDS:.0f}s idle"
                logger.debug(
                    f"[MATCH] Title {title_id} (Job {job_id}): file size stable "
                    f"({current_size / 1024 / 1024:.0f} MB) — {size_info}"
                    + (
                        f" — {size_ratio * 100:.1f}% of expected {expected_size / 1024 / 1024:.0f} MB"
                        if expected_size > 0
                        else ""
                    )
                )

                # Fast path: complete-enough and briefly stable.
                if stable_count >= required_stable and size_ratio >= READY_SIZE_RATIO:
                    if await asyncio.to_thread(_readable):
                        logger.info(
                            f"[MATCH] Title {title_id} (Job {job_id}): file ready "
                            f"({current_size / 1024 / 1024:.0f} MB, stable for "
                            f"{stable_count * check_interval:.0f}s): {file_path.name}"
                        )
                        return FileWaitResult.READY
                    stable_count = 0

                # Duration path (#912): smaller than the scan size, but it plays
                # the scanned length, so the scan size overstated the output
                # (padded Blu-ray transport stream) rather than the rip stopping
                # early. Accept it now instead of waiting out the grace window.
                elif (
                    stable_count >= required_stable
                    and await _plays_full_length(current_size) is True
                ):
                    if await asyncio.to_thread(_readable):
                        # title_id/job_id can arrive from a route path param (the
                        # re-match endpoints), so sanitize like the rest of the
                        # module does (py/log-injection).
                        logger.info(
                            "[MATCH] Title %s (Job %s): file ready at %.0f MB (%.1f%% of the "
                            "scan size) and has media at %.0fs of %ss: %s",
                            sanitize_log_value(title_id),
                            sanitize_log_value(job_id),
                            current_size / 1024 / 1024,
                            size_ratio * 100,
                            probed_duration,
                            expected_duration,
                            sanitize_log_value(file_path.name),
                        )
                        return FileWaitResult.READY
                    stable_count = 0

                # Slow path: file hasn't grown for TRUNCATED_STABLE_GRACE_SECONDS.
                # Uses elapsed_idle (time since last write) so intermittent slow
                # writes by MakeMKV don't restart the 90-second window from scratch.
                elif elapsed_idle >= TRUNCATED_STABLE_GRACE_SECONDS:
                    if await asyncio.to_thread(_readable):
                        if expected_size > 0 and size_ratio < TRUNCATED_SIZE_RATIO:
                            media_end = (
                                f", media ends near {probed_duration:.0f}s of {expected_duration}s"
                                if probed_duration is not None
                                else ""
                            )
                            logger.warning(
                                "[MATCH] Title %s (Job %s): file stopped at %.0f MB "
                                "(%.1f%% of expected %.0f MB), %.0fs since last write%s"
                                " — treating as a truncated/incomplete rip: %s",
                                sanitize_log_value(title_id),
                                sanitize_log_value(job_id),
                                current_size / 1024 / 1024,
                                size_ratio * 100,
                                expected_size / 1024 / 1024,
                                elapsed_idle,
                                media_end,
                                sanitize_log_value(file_path.name),
                            )
                            return FileWaitResult.TRUNCATED
                        logger.warning(
                            f"[MATCH] Title {title_id} (Job {job_id}): file stable at "
                            f"{current_size / 1024 / 1024:.0f} MB "
                            + (
                                f"({size_ratio * 100:.1f}% of expected) "
                                if expected_size > 0
                                else ""
                            )
                            + f"{elapsed_idle:.0f}s since last write — proceeding "
                            f"with match: {file_path.name}"
                        )
                        return FileWaitResult.READY
                    # File still locked; last_growth_time unchanged — just wait for
                    # the lock to clear without restarting the grace window.
                    logger.debug(
                        f"[MATCH] Title {title_id} (Job {job_id}): grace window elapsed but "
                        f"file still locked ({file_path.name}) — waiting for lock to clear..."
                    )
            else:
                last_growth_time = time.monotonic()
                if stable_count > 0:
                    logger.debug(
                        f"[MATCH] Title {title_id} (Job {job_id}): file size changed "
                        f"({last_size} -> {current_size}), resetting stability counter"
                    )
                stable_count = 0

            last_size = current_size

            if expected_size > 0:
                wait_progress = min(99.0, (current_size / expected_size) * 100.0)
            else:
                wait_progress = min(99.0, (stable_count / required_stable) * 100.0)
            await _broadcast(wait_progress, current_size)

            await asyncio.sleep(check_interval)

        elapsed = time.monotonic() - start
        logger.warning(
            f"[MATCH] Title {title_id} (Job {job_id}): timed out waiting for file "
            f"after {elapsed:.0f}s: {file_path.name}"
        )
        return FileWaitResult.TIMEOUT

    def on_match_task_done(self, task: asyncio.Task, job_id: int, title_id: int) -> None:
        """Handle matching task completion/failure."""
        if task.cancelled():
            logger.warning(f"[MATCH] Title {title_id} (Job {job_id}): task cancelled")
            asyncio.ensure_future(self._handle_match_failure(job_id, title_id, "Task cancelled"))
        elif exc := task.exception():
            logger.error(
                f"[MATCH] Title {title_id} (Job {job_id}): task failed: {exc}",
                exc_info=exc,
            )
            asyncio.ensure_future(self._handle_match_failure(job_id, title_id, str(exc)))

    async def route_rip_failure_to_review(
        self, job_id: int, title_id: int, error_code: str, message: str
    ) -> None:
        """Route a rip-level failure (truncated/stall) to REVIEW, not FAILED.

        Writes a structured ``match_details`` carrying the error code, the
        current attempt count, and a ``rerip_eligible`` flag (False once the
        retry cap is reached). Keeping rip failures in REVIEW holds the job in
        REVIEW_NEEDED so COMPLETED means every title succeeded (Feature C).
        """
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            active_states = (
                TitleState.PENDING,
                TitleState.RIPPING,
                TitleState.QUEUED,
                TitleState.MATCHING,
            )
            if title and title.state in active_states:
                attempts = title.rerip_attempts or 0
                eligible = attempts < RERIP_MAX_ATTEMPTS
                detail_msg = message
                if not eligible:
                    detail_msg = (
                        f"{message} Automatic re-rip stopped after {attempts} attempt(s) — "
                        "clean or replace the disc and use Re-rip, or skip this title."
                    )
                title.state = TitleState.REVIEW
                title.match_details = json.dumps(
                    {
                        "error": error_code,
                        "message": detail_msg,
                        "rerip_eligible": eligible,
                        "rerip_attempts": attempts,
                    }
                )
                session.add(title)
                await session.commit()
                await ws_manager.broadcast_title_update(
                    job_id,
                    title_id,
                    title.state.value,
                    match_details=title.match_details,
                )
            await self._check_job_completion(session, job_id)

    async def _handle_match_failure(self, job_id: int, title_id: int, error: str) -> None:
        """Clean up after a matching task fails unexpectedly."""
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            active_states = (
                TitleState.PENDING,
                TitleState.RIPPING,
                TitleState.QUEUED,
                TitleState.MATCHING,
            )
            if title and title.state in active_states:
                title.state = TitleState.REVIEW
                title.match_details = json.dumps(
                    {"error": "matching_task_failed", "message": error}
                )
                session.add(title)
                await session.commit()
                await ws_manager.broadcast_title_update(
                    job_id,
                    title_id,
                    title.state.value,
                    match_details=title.match_details,
                )
            await self._check_job_completion(session, job_id)

    async def download_subtitles_all_seasons(
        self, job_id: int, show_name: str, seasons: list[int], tmdb_id: int | None = None
    ) -> None:
        """Download references for every candidate season (unknown season).

        Seasons already covered by the precomputed cache or prior downloads are cheap
        no-ops. Results aggregate into a single ``subtitle_status`` ("completed" if any
        season yielded references, else "failed") and one ``_subtitle_ready`` event, so
        the existing per-job matching gate works without change. Failure BLOCKS matching.
        """
        from sqlalchemy import update

        try:
            from app.services.episode_namespace_service import decide_job_namespace

            # Same decision as download_subtitles (#876), over the seasons this
            # download fetches, and BEFORE the loop: the namespace read below
            # must be the decided one, since it picks the reference folder and
            # whether the precomputed pack may be used. Never raises.
            await decide_job_namespace(job_id, seasons)

            async with async_session() as session:
                await session.execute(
                    update(DiscJob)
                    .where(DiscJob.id == job_id)
                    .values(subtitle_status="downloading")
                )
                await session.commit()

            logger.info(
                f"Starting background subtitle download for {show_name} across "
                f"seasons {seasons} (season unknown)"
            )
            await ws_manager.broadcast_subtitle_event(job_id, "downloading", downloaded=0, total=0)

            from app.matcher.testing_service import download_subtitles

            # Same binding as download_subtitles: the STORED namespace (what
            # matching reads), not decide's return value. It picks the reference
            # folder, and TVDB-numbered references must never be served from
            # the TMDB-numbered precomputed pack.
            namespace = await self._job_namespace(job_id)

            canonical_name: str | None = None
            os_error: str | None = None
            downloaded_total = 0
            failed_total = 0
            episode_total = 0
            for season in seasons:
                try:
                    with namespace_context(namespace):
                        result = await asyncio.to_thread(
                            download_subtitles,
                            show_name,
                            season,
                            tmdb_id=tmdb_id,
                            use_precomputed=namespace != "tvdb",
                        )
                except Exception as e:  # noqa: BLE001 — one season failing must not abort the rest
                    logger.warning(f"Subtitle download failed for {show_name} S{season}: {e}")
                    continue

                episodes = result.get("episodes") or []
                downloaded_total += sum(
                    1 for ep in episodes if ep["status"] in ("downloaded", "cached", "precomputed")
                )
                failed_total += sum(1 for ep in episodes if ep["status"] in ("not_found", "failed"))
                episode_total += len(episodes)
                # First non-None canonical name wins (deterministic across seasons).
                if result.get("show_name") and canonical_name is None:
                    canonical_name = result["show_name"]
                if result.get("os_error") and os_error is None:
                    os_error = result["os_error"]
                # Per-season progress so the UI isn't silent during a cold multi-season fetch.
                await ws_manager.broadcast_subtitle_event(
                    job_id,
                    "downloading",
                    downloaded=downloaded_total,
                    total=episode_total,
                    failed_count=failed_total,
                )

            status = "completed" if downloaded_total > 0 else "failed"
            error_msg = None
            if status == "failed":
                error_msg = _no_references_message(show_name, os_error, any_season=True)

            async with async_session() as session:
                update_values: dict = {
                    "subtitle_status": status,
                    "subtitle_error_message": error_msg,
                }
                if canonical_name and canonical_name != show_name:
                    logger.info(f"Updating job {job_id} title to canonical: {canonical_name}")
                    update_values["detected_title"] = canonical_name
                await session.execute(
                    update(DiscJob).where(DiscJob.id == job_id).values(**update_values)
                )
                await session.commit()

            await ws_manager.broadcast_subtitle_event(
                job_id,
                status,
                downloaded=downloaded_total,
                total=episode_total,
                failed_count=failed_total,
            )

        except Exception as e:
            logger.exception(
                f"Unexpected error in all-season subtitle download for {show_name}: {e}"
            )
            async with async_session() as session:
                await session.execute(
                    update(DiscJob)
                    .where(DiscJob.id == job_id)
                    .values(
                        subtitle_status="failed",
                        subtitle_error_message=f"Download error: {str(e)}",
                    )
                )
                await session.commit()
            await ws_manager.broadcast_subtitle_event(job_id, "failed")

        finally:
            if job_id in self._subtitle_ready:
                self._subtitle_ready[job_id].set()

    async def _download_in_show_language(
        self, show_name: str, season: int, tmdb_id: int | None, namespace: str
    ) -> dict | None:
        """Fetch the season in the show's own language when that is not English.

        Lands in the language's own folder (``<id>@de``), where
        ``decide_job_match_language`` counts it. None for an English or unknown
        language, or on failure: the English download still runs either way.
        """
        from app.matcher.testing_service import download_subtitles
        from app.services.match_language_service import show_language

        language = await show_language(tmdb_id)
        if not language or language == "en":
            return None
        # The show name and season come from the request and the language from
        # TMDB: all are sanitized so none can split a log line.
        safe_show = sanitize_log_value(show_name)
        safe_language = sanitize_log_value(language)
        safe_season = sanitize_log_value(season)
        logger.info(f"Downloading {safe_language} subtitles for {safe_show} S{safe_season}")
        try:
            with namespace_context(namespace), match_language_context(language):
                return await asyncio.to_thread(
                    download_subtitles, show_name, season, tmdb_id=tmdb_id, use_precomputed=False
                )
        except Exception as e:  # noqa: BLE001 - the decision falls back to English
            logger.warning(
                f"{safe_language} subtitle download failed for {safe_show} S{safe_season}: "
                f"{sanitize_log_value(e)}",
                exc_info=True,
            )
            return None

    async def download_subtitles(
        self, job_id: int, show_name: str, season: int, tmdb_id: int | None = None
    ) -> None:
        """Download subtitles in background. Failure BLOCKS matching."""
        from sqlalchemy import update

        try:
            from app.services.episode_namespace_service import decide_job_namespace
            from app.services.match_language_service import decide_job_match_language

            # Never raise and manage their own short sessions; awaited outside
            # any session block because they make network calls. The language
            # reads the namespace's folder, so it is decided second, after the
            # season was fetched in the show's own language.
            await decide_job_namespace(job_id)
            # Bind the STORED namespace, not decide's return value: matching
            # reads the column (_job_namespace), so download and matching agree
            # on the reference folder even when the decision did not persist.
            namespace = await self._job_namespace(job_id)
            language_result = await self._download_in_show_language(
                show_name, season, tmdb_id, namespace
            )
            language = await decide_job_match_language(job_id)

            async with async_session() as session:
                await session.execute(
                    update(DiscJob)
                    .where(DiscJob.id == job_id)
                    .values(subtitle_status="downloading")
                )
                await session.commit()

            logger.info(f"Starting background subtitle download for {show_name} S{season}")
            await ws_manager.broadcast_subtitle_event(job_id, "downloading", downloaded=0, total=0)

            from app.matcher.testing_service import download_subtitles

            # asyncio.to_thread copies this context, so the matcher's cache paths
            # and precomputed reads see the namespace (episode_namespace.py).
            with namespace_context(namespace):
                result = await asyncio.to_thread(
                    download_subtitles,
                    show_name,
                    season,
                    tmdb_id=tmdb_id,
                    use_precomputed=namespace != "tvdb",
                )
            # English references stay for tracks with only English audio, but a
            # job matched in its own language reports, and is gated on, those.
            if language != "en" and language_result is not None:
                result = language_result

            episodes = result["episodes"]
            # The precomputed vector cache covered the whole season, so no SRTs
            # were downloaded — matching will read those vectors directly.
            using_precomputed = bool(episodes) and all(
                ep["status"] == "precomputed" for ep in episodes
            )
            downloaded = sum(
                1 for ep in episodes if ep["status"] in ("downloaded", "cached", "precomputed")
            )
            failed = sum(1 for ep in episodes if ep["status"] in ("not_found", "failed"))
            total = len(episodes)

            status = "completed" if failed == 0 else ("partial" if downloaded > 0 else "failed")

            error_msg = None
            if status == "failed":
                error_msg = _no_references_message(
                    show_name, result.get("os_error"), any_season=False
                )

            if using_precomputed:
                logger.info(
                    f"Subtitle references for {show_name} S{season} served from "
                    f"precomputed vector cache ({total} episodes); skipped download"
                )
            else:
                logger.info(
                    f"Subtitle download complete for {show_name} S{season}: "
                    f"{status} ({downloaded} downloaded/cached, {failed} failed)"
                )

            async with async_session() as session:
                # Always assign subtitle_error_message: the actionable string on
                # failure, None on success/partial so a stale banner from a prior
                # attempt is cleared. Kept off the catch-all error_message.
                update_values = {"subtitle_status": status, "subtitle_error_message": error_msg}

                if result.get("show_name") and result["show_name"] != show_name:
                    logger.info(f"Updating job {job_id} title to canonical: {result['show_name']}")
                    update_values["detected_title"] = result["show_name"]

                await session.execute(
                    update(DiscJob).where(DiscJob.id == job_id).values(**update_values)
                )
                await session.commit()

            await ws_manager.broadcast_subtitle_event(
                job_id,
                status,
                downloaded=downloaded,
                total=total,
                failed_count=failed,
            )

        except Exception as e:
            if isinstance(e, ValueError):
                logger.error(
                    f"Subtitle download ValueError for {show_name} S{season}: {e}", exc_info=True
                )
                subtitle_error = str(e)
            else:
                logger.exception(
                    f"Unexpected error in subtitle download for {show_name} S{season}: {e}"
                )
                subtitle_error = f"Download error: {str(e)}"

            # Route subtitle-pipeline failures to subtitle_error_message — the
            # clearable field the success/restart paths reset — NOT the catch-all
            # error_message. Writing here keeps the banner from surviving a later
            # successful re-download (Mad Men S3 "O Hristos xanastavronetai"
            # regression: a stale show-not-found error stuck on error_message).
            async with async_session() as session:
                await session.execute(
                    update(DiscJob)
                    .where(DiscJob.id == job_id)
                    .values(subtitle_status="failed", subtitle_error_message=subtitle_error)
                )
                await session.commit()
            await ws_manager.broadcast_subtitle_event(job_id, "failed")

        finally:
            if job_id in self._subtitle_ready:
                self._subtitle_ready[job_id].set()
