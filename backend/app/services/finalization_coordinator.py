"""Finalization Coordinator - Conflict resolution, organization, and job completion.

Extracted from JobManager to isolate finalization concerns.
"""

import asyncio
import json
import logging
import math
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.core.episode_codes import (
    canonical_assignment_code,
    extras_season,
    normalize_episode_code,
)
from app.core.errors import OrganizationError
from app.core.extra_names import extra_name_for, extra_names_by_file
from app.core.joined_episodes import is_episode_part
from app.core.languages import language_name
from app.core.movie_films import DISC_FILMS_MARKER, Film, awaits_own_filing, film_for, has_own_film
from app.core.organizer import check_library_writable
from app.core.security import sanitize_log_value
from app.core.variants import is_kept_movie_version
from app.database import async_session
from app.matcher.subtitle_utils import AUDIO_LANGUAGE_ERROR_CODE, REFERENCES_UNREADABLE_ERROR_CODE
from app.models import DiscJob, JobState
from app.models.disc_job import (
    ContentType,
    DiscTitle,
    TitleState,
    is_unripped,
    start_rip_refusal,
)
from app.services.event_broadcaster import EventBroadcaster
from app.services.identity_prompts import prompt_kind
from app.services.job_state_machine import JobStateMachine
from app.services.matching_coordinator import (
    _is_rematchable_review,
    numbering_disagreement_reason,
    numbering_schemes_agree,
)
from app.services.ripping_helpers import find_title_output

logger = logging.getLogger(__name__)


_MATCHER_REFUSAL_CODES = {REFERENCES_UNREADABLE_ERROR_CODE, AUDIO_LANGUAGE_ERROR_CODE}


def _title_details(title) -> dict:
    try:
        details = json.loads(title.match_details) if title.match_details else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return details if isinstance(details, dict) else {}


def _refused_by_matcher(title) -> bool:
    """True when the matcher refused this title without matching it at all.

    Either the season's references were unusable, or the track's audio is another
    language (#241). Neither says anything about which show or season the disc is.
    """
    return _title_details(title).get("error") in _MATCHER_REFUSAL_CODES


def _language_review_summary(titles) -> str | None:
    """One review-reason sentence for the tracks parked for their audio language."""
    refused = [
        t
        for t in titles
        if t.state == TitleState.REVIEW
        and _title_details(t).get("error") == AUDIO_LANGUAGE_ERROR_CODE
    ]
    if not refused:
        return None
    names = list(
        dict.fromkeys(
            language_name(code)
            for t in refused
            for code in (_title_details(t).get("audio_languages") or [])
            if code and code != "en"
        )
    )
    verb = "has" if len(refused) == 1 else "have"
    languages = f" ({', '.join(names)})" if names else ""
    return f"{len(refused)} {verb} no English audio{languages}."


def _matched_candidates(titles) -> list:
    """The episode tracks the matcher was given: not a joined title or its parts."""
    return [
        t
        for t in titles
        if t.is_selected
        and not t.is_extra
        and not is_episode_part(t)
        and not _title_details(t).get("split_failed")
    ]


def _is_unconfirmed_part(title) -> bool:
    """A split episode whose number is still only suggested by the disc's order."""
    return (
        is_episode_part(title) and title.state == TitleState.REVIEW and title.match_confidence < 1
    )


SPLIT_FROM = "split from a long title"


def split_review_summary(job, titles) -> str | None:
    """One review-reason sentence for a joined title that was split, or was not."""
    failed = [
        d["reason"]
        for t in titles
        if t.state == TitleState.REVIEW and t.match_confidence < 1
        if (d := _title_details(t)).get("split_failed") and d.get("reason")
    ]
    if failed:
        return " ".join(failed)
    parts = [t for t in titles if _is_unconfirmed_part(t)]
    if not parts:
        return None
    saved = any(
        is_episode_part(t)
        and t.match_confidence >= 1
        and t.matched_episode not in ("skip", "extra")
        for t in titles
    )
    if any(t.matched_episode is None for t in parts):
        if saved:
            return f'Some episodes {SPLIT_FROM} have no number: pick it, then press "Save".'
        first = "the first one's number"
        if job.detected_season is None:
            first = f"the season and {first}"
        return (
            f"{len(parts)} episodes were {SPLIT_FROM}. Where disc {job.disc_number} starts in "
            f'the season is not known: pick {first} and press "Save". The others are then '
            "numbered in order for you to check."
        )
    if saved:
        return (
            f"{len(parts)} more episodes {SPLIT_FROM} are numbered by their order. "
            'Check the numbers, then press "Save".'
        )
    return (
        f"{len(parts)} episodes were {SPLIT_FROM} and numbered by their order, as disc "
        f'{job.disc_number} of the set. Check the numbers, then press "Save".'
    )


def _ordering_for_title(match_details, ordering: str, namespace: str | None = None) -> str:
    """The output ordering to project ONE title through: ``ordering``, or "aired".

    The projection looks a matched code up as a canonical TMDB ``(season, episode)``
    inside an episode group. That dereference is only sound when the code IS a
    canonical coordinate, and it is not when the reference corpus that produced it
    is numbered differently from the TMDB roster: a 13-entry half-hour corpus
    against a 38-entry segment season yields "S01E01" meaning "half-hour 1", which
    the group then resolves to a wholly unrelated segment (Dexter's Laboratory
    S01E01 filed as S01E19).

    Degrading to "aired" keeps the matcher's own number in the filename. That
    number is at least the one the review page showed, which is the property the
    user actually relies on; projecting it would be precise about the wrong thing.

    A TVDB-numbered job is never projected: its codes are TheTVDB coordinates,
    which a TMDB episode group cannot resolve, even if the show preference has
    since changed to "dvd" or "aired".
    """
    if namespace == "tvdb":
        return "tvdb"
    if ordering == "tvdb" and namespace is not None and namespace != "tvdb":
        # The show prefers TheTVDB numbering but this job fell back to TMDB numbering
        # (TheTVDB outage), so the files are TMDB-numbered: do not label them "tvdb".
        return "aired"
    if ordering == "aired":
        return ordering
    try:
        details = json.loads(match_details) if match_details else {}
    except (json.JSONDecodeError, TypeError):
        return ordering
    if not isinstance(details, dict):
        return ordering
    if numbering_schemes_agree(details) is False:
        why = numbering_disagreement_reason(details)
        logger.info(
            f"Keeping aired numbering for this title instead of the {ordering} ordering: "
            f"{why}, so it is not a canonical coordinate the episode group can resolve."
        )
        return "aired"
    return ordering


def _detect_wrong_season(job, titles) -> bool:
    """Detect a wrong LABELLED season from a wholesale match failure.

    Dexter's-Laboratory-class bug: a disc labelled "Season 3" whose content is
    canonically season 2 (the DVD boxset splits a 36-half-hour broadcast season
    across three "seasons"). ``detected_season`` comes from the disc label or the
    import folder and is then used as the TMDB aired season, so matching runs
    against a corpus of entirely different episodes and the WHOLE disc returns
    ``matched_episode is None``.

    Deliberately a weaker signal than :func:`_detect_wrong_show`, which additionally
    requires a persisted same-name twin. There is no equivalent corroborating
    artifact for a season, and none is needed: the remedy is to search every
    season instead of one, which costs matcher passes but cannot mis-file
    anything. The sibling detector demands more because its remedy is to tell a
    human they picked the wrong show.

    Pure -- no DB/IO. Gated on a delivered corpus for the same reason as
    :func:`_detect_wrong_show`: with nothing to match against, zero matches is the
    expected outcome for the RIGHT season too (#370).
    """
    if job.content_type != ContentType.TV:
        return False
    # Already searching every season -- there is no label left to distrust.
    if job.detected_season is None:
        return False
    if job.subtitle_status not in ("completed", "partial"):
        return False

    episode_candidates = _matched_candidates(titles)
    if len(episode_candidates) < 2:
        return False
    if not all(t.matched_episode is None for t in episode_candidates):
        return False
    # A disc of titles the matcher REFUSED says nothing about which season it is:
    # it was never matched against anything. Re-running across every season would
    # hit the same refusal once per season.
    if all(_refused_by_matcher(t) for t in episode_candidates):
        return False
    return True


def _detect_wrong_show(job, titles) -> dict | None:
    """Detect a same-name wrong-show pick from a wholesale match failure.

    Frasier-class bug: a disc identified as the dominant same-name twin (e.g. the
    1993 original #3452) when it's actually the other twin (the 2023 revival
    #195241). Every episode then matches the wrong reference corpus at noise floor,
    so the WHOLE disc returns ``matched_episode is None``. Combined with a persisted
    same-name twin (``candidates_json``), that is a confident wrong-show signal.

    Returns ``{"current", "twin", "unmatched"}`` (candidate dicts) when detected,
    else None. Pure — no DB/IO. The signal is AGGREGATE (all episode candidates
    matched nothing), never an absolute per-chunk score, so it's robust to the
    structurally-low chunk-cosine scale. A merely low-confidence disc still carries
    an episode code, so it is excluded here and handled by the normal review path.

    Gated on a delivered subtitle corpus (``subtitle_status`` completed/partial):
    see ``_no_reference_subtitles`` for the no-corpus sibling branch (#370).
    """
    if job.content_type != ContentType.TV:
        return None

    # A wholesale match failure only implicates the WRONG SHOW if matching had
    # a reference corpus to fail against. When the subtitle pipeline never
    # delivered anything (download never started, or found nothing), zero
    # matches is the expected outcome for the RIGHT show too (#370).
    if job.subtitle_status not in ("completed", "partial"):
        return None

    try:
        candidates = json.loads(job.candidates_json) if job.candidates_json else []
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(candidates, list) or len(candidates) < 2:
        return None

    # Episode-candidate titles = the selected, non-extra tracks we tried to match.
    episode_candidates = _matched_candidates(titles)
    if len(episode_candidates) < 2:
        return None
    if not all(t.matched_episode is None for t in episode_candidates):
        return None

    # A title the matcher refused (too few usable references) was never matched at
    # all, so a disc of refused titles says nothing about which show it is. Naming
    # the twin would send the user to re-identify instead of fixing the subtitles.
    if all(_refused_by_matcher(t) for t in episode_candidates):
        return None

    twin = next((c for c in candidates if str(c.get("tmdb_id")) != str(job.tmdb_id)), None)
    if not twin:
        return None
    current = next((c for c in candidates if str(c.get("tmdb_id")) == str(job.tmdb_id)), None)
    return {"current": current, "twin": twin, "unmatched": len(episode_candidates)}


def _wrong_show_review_reason(detection: dict, job) -> str:
    """Human-readable, actionable review reason naming the suspected correct twin."""

    def _label(cand, fallback_name):
        if not cand:
            return fallback_name
        year = cand.get("year")
        name = cand.get("name") or fallback_name
        return f"{name} ({year})" if year else name

    current = _label(detection.get("current"), job.tmdb_name or job.detected_title or "this show")
    twin = _label(detection.get("twin"), "another same-named show")
    return (
        f"Content doesn't resemble {current} — none of the "
        f"{detection['unmatched']} episodes matched its subtitles. This is likely a "
        f"different same-named show; did you mean {twin}? Re-identify to fix."
    )


def _no_reference_subtitles(job, titles) -> bool:
    """True when a TV disc's wholesale match failure is explained by the subtitle
    pipeline never delivering references (#370: download failed outright, or the
    all-seasons escape hatch found nothing for any season).

    Requires ALL episode candidates unmatched: a disc with even one successful
    match clearly had a usable corpus, whatever the status field says. Pure — no
    DB/IO.
    """
    if job.content_type != ContentType.TV:
        return False
    if job.subtitle_status in ("completed", "partial"):
        return False
    episode_candidates = _matched_candidates(titles)
    return bool(episode_candidates) and all(t.matched_episode is None for t in episode_candidates)


# Strategies a reviewer (or the configured default) can apply to a library
# conflict. "ask" is the absence of one: the organizer reports FILE_EXISTS.
CONFLICT_STRATEGIES = ("overwrite", "rename", "skip")


async def _movie_conflict_strategy(title_choice: str | None) -> str:
    """Pick the conflict strategy for a movie review organize (#685).

    The reviewer's explicit choice wins. Without one, the configured
    ``conflict_resolution_default`` applies; it was saved and shown in Settings
    but read by nothing, so a conflict could only ever re-park the job. Anything
    unrecognized degrades to "ask", which never touches the existing file.
    """
    if title_choice in CONFLICT_STRATEGIES:
        return title_choice
    from app.services.config_service import get_config as get_db_config

    configured = getattr(await get_db_config(), "conflict_resolution_default", None)
    return configured if configured in CONFLICT_STRATEGIES else "ask"


def _tv_conflict_strategy(title_choice: str | None) -> str:
    """Pick the conflict strategy for a TV episode organize.

    Only an explicit per-track choice counts; the configured default is
    deliberately NOT consulted. A TV FILE_EXISTS is usually a duplicate track or
    a mis-matched episode, so a blanket "overwrite" would replace a correct
    episode with a wrong one. "skip" never reaches here: apply_review turns it
    into a Discard. See docs/superpowers/specs/2026-09-23-tv-conflict-resolution.md.
    """
    return title_choice if title_choice in ("overwrite", "rename") else "ask"


def _library_path_for_job(job, content_type: str) -> "Path | None":
    """Return a library_path override for in_place jobs, or None for library mode."""
    if job.destination_mode != "in_place":
        return None

    root = None
    picked_is_show = False
    picked_is_season = False
    manifest_json = getattr(job, "import_manifest_json", None)
    if manifest_json:
        try:
            data = json.loads(manifest_json)
            root = data.get("root")
            picked_is_show = bool(data.get("picked_is_show", False))
            picked_is_season = bool(data.get("picked_is_season", False))
        except (ValueError, TypeError):
            root = None

    if not root:
        # Backward-compat for any pre-existing in_place job created before manual
        # import: fall back to the legacy global watch path (a library root).
        from app.services.config_service import get_config_sync

        cfg = get_config_sync()
        root = cfg.import_watch_path

    if not root:
        logger.warning("In-place import job %s has no manifest root; using library mode", job.id)
        return None

    base = Path(root)
    if picked_is_season:
        # The user pointed at a single "Season NN" folder. The organizer recreates
        # the canonical "Show (Year)/Season XX" under the returned base, so it must
        # be the season folder's grandparent (the show's parent) — landing files at
        # <grandparent>/Show (Year)/Season XX beside the original show folder,
        # rather than nesting a second show folder inside the picked season.
        return base.parent.parent
    if picked_is_show:
        # The user pointed at a single title's own folder. Organize next to it:
        # the organizer re-creates the canonical "Show (Year)/Season XX" (or
        # "Movie (Year)") under the parent, so files land in/beside the picked
        # folder instead of in a spurious TV/ or Movies/ subdir inside it.
        return base.parent

    # A parent-of-shows / library root: keep the TV vs Movies split underneath.
    return base / ("Movies" if content_type == "movie" else "TV")


# --- Automatic conflict escalation ---------------------------------------
# When two titles match the same episode, we re-run the audio matcher on the
# contested titles at progressively denser sampling before falling back to
# manual review. The ladder is depth-only: scan more points (more evidence),
# but keep the matcher's default vote gate so a genuinely-correct match on a
# hard episode isn't demoted straight to review.
_CHUNK_DURATION_S = 30  # mirrors EpisodeMatcher.chunk_duration
_MAX_SCAN_POINTS = 200  # bound the RAW count even for very long tracks (realized depth <= 145)
# First two tiers; the final tier is full coverage floored to the lattice. Tiers
# must be lattice levels (see canonical_scan_points): canonical_scan_points snaps
# ANY requested depth to a lattice level, so a non-lattice constant would silently
# realize onto a different grid — requested != realized — causing ladder dedup and
# exhaustion bookkeeping to operate on the wrong depth and pass counters to lie.
_CONFLICT_FIXED_DEPTHS = (37, 73)


def _normalize_episode_code(code: str | None) -> str:
    """Canonicalize ``SxxExx`` so padded/unpadded variants collide.

    The matcher's fallback path can emit unpadded codes ("S1E14") while its
    main path emits "S01E14"; without normalizing, a real collision would be
    grouped under two different keys and missed.

    Multi-episode codes ("S01E01-E03", a user-assigned combined track)
    canonicalize whole: they group as one distinct claim rather than collapsing
    onto their first episode, so the auto-resolver never treats a combined track
    as a rival for a single episode and re-matches it behind the user's back.
    Per-episode overlap is surfaced where the decision is made — the review
    roster's coverage strip.
    """
    return normalize_episode_code(code)


def _detect_conflicts(titles) -> dict[str, list]:
    """Group titles by canonical episode code, keeping only ties.

    Considers MATCHED titles AND REVIEW titles that still carry the matcher's
    borderline best-guess episode code. A confidently-matched title colliding
    with a low-confidence REVIEW title on the same episode IS a conflict the
    auto-resolution should break — handling only MATCHED-vs-MATCHED leaves the
    pair stuck (the borderline one re-matches alone via review-escalation while
    the confident one rides alongside, never resolving the collision).
    Excludes extras, force-advanced titles, and REVIEW titles parked for
    non-matching reasons (file_exists / subtitle_failed).
    """
    by_ep: dict[str, list] = {}
    for t in titles:
        if not t.matched_episode:
            continue
        # Deferred extras all carry the synthetic "extra" code and never collide
        # (multiple bonus tracks coexist on one disc). Without this guard two+
        # extras group as a fake "EXTRA" conflict and burn ASR re-match passes
        # before the ladder exhausts. Mirrors finalize_disc_job's own guard.
        if t.matched_episode == "extra":
            continue
        if t.state == TitleState.MATCHED:
            by_ep.setdefault(_normalize_episode_code(t.matched_episode), []).append(t)
        elif t.state == TitleState.REVIEW and _is_rematchable_review(t):
            by_ep.setdefault(_normalize_episode_code(t.matched_episode), []).append(t)
    return {ep: tl for ep, tl in by_ep.items() if len(tl) > 1}


def _full_coverage_points(titles) -> int:
    """Scan points needed to transcribe ~100% of the longest contested track."""
    longest = max((t.duration_seconds or 0 for t in titles), default=0)
    if longest <= 0:
        return _MAX_SCAN_POINTS  # duration unknown: go as deep as allowed
    return min(math.ceil(longest / _CHUNK_DURATION_S) + 1, _MAX_SCAN_POINTS)


def _conflict_scan_ladder(titles) -> list[int]:
    """Strictly-increasing escalation ladder of lattice scan depths.

    Every tier is a canonical lattice level (see ``canonical_scan_points``), so
    each pass realizes exactly at the requested depth and reuses the cached
    transcripts of every shallower pass. The final tier is full coverage FLOORED
    to the lattice — full coverage is a cost ceiling ("scan everything once");
    snapping UP past it would transcribe overlapping audio for no new evidence.
    Tiers at or above that ceiling are dropped (capping them would duplicate the
    final tier's grid), so for short episodes the ladder collapses (e.g. ``[19]``)
    while long tracks get the full ``[37, 73, 145]``. There is no "deeper" than
    the last tier, which is the natural termination point.
    """
    # Lazy: keep heavy matcher deps (sklearn/scipy) out of service import.
    from app.matcher.episode_identification import floor_to_lattice_level

    full_level = floor_to_lattice_level(_full_coverage_points(titles))
    ladder: list[int] = []
    for depth in (*_CONFLICT_FIXED_DEPTHS, full_level):
        depth = min(depth, full_level)
        if not ladder or depth > ladder[-1]:
            ladder.append(depth)
    return ladder


def _merge_match_details(existing: str | None, updates: dict) -> str:
    """Merge ``updates`` into an existing match_details JSON string.

    If ``existing`` is missing or unparseable, the result is just ``updates``.
    """
    merged: dict = {}
    if existing:
        try:
            parsed = json.loads(existing)
            if isinstance(parsed, dict):
                merged = parsed
        except (json.JSONDecodeError, TypeError):
            merged = {}
    merged.update(updates)
    return json.dumps(merged)


def _has_file_exists(existing: str | None) -> bool:
    """True when a title's match_details records an unresolved library conflict."""
    if not existing:
        return False
    try:
        parsed = json.loads(existing)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(parsed, dict) and parsed.get("error") == "file_exists"


# Marks a movie title whose rip the Select cleanup deleted. The review page's
# `isRemovedBySelect` (ReviewQueue/utils.ts) keys on the same string.
UNSELECTED_BY_USER_REASON = "Unselected by user"


def _is_unselected_by_cleanup(title: DiscTitle) -> bool:
    """True for a movie title whose file was deleted when another was selected."""
    if title.state != TitleState.FAILED or not title.match_details:
        return False
    try:
        parsed = json.loads(title.match_details)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(parsed, dict) and parsed.get("reason") == UNSELECTED_BY_USER_REASON


def _is_skipped_by_extras_policy(title: DiscTitle) -> bool:
    """True for a movie extra ``extras_policy`` "skip" settled without filing."""
    details = _title_details(title)
    return (
        title.state == TitleState.COMPLETED
        and details.get("auto_sorted") == "extras"
        and details.get("action") == "skipped"
    )


def _is_open_movie_title(title: DiscTitle) -> bool:
    """Whether a movie title in review still needs an answer.

    Not ``title.state`` alone: on a movie job COMPLETED also means "ripped".
    """
    return not (
        title.organized_to
        or title.matched_episode == "skip"
        or title.state in (TitleState.FAILED, TitleState.SKIPPED)
        or is_unripped(title)
        or _is_skipped_by_extras_policy(title)
    )


def _clear_file_exists(existing: str | None) -> str | None:
    """Drop a resolved FILE_EXISTS reason so the review badge does not stay lit."""
    if not _has_file_exists(existing):
        return existing
    parsed = json.loads(existing)
    parsed.pop("error", None)
    parsed.pop("message", None)
    return json.dumps(parsed) if parsed else None


def _organize_failure_details(existing: str | None, error: object) -> str:
    """Record an organize failure on a title so the UI can render the cause.

    Mirrors the FILE_EXISTS shape the Inspector already understands, but with
    an ``organize_failed`` code. Without this a permissions error left
    match_details untouched and the track looked like an ordinary unmatched
    one (#563).
    """
    return _merge_match_details(
        existing,
        {"error": "organize_failed", "message": str(error or "unknown error")},
    )


def _first_detail_message(match_details: str | None) -> str:
    """Pull the human-readable message out of a match_details JSON blob."""
    if not match_details:
        return "unknown error"
    try:
        parsed = json.loads(match_details)
    except (json.JSONDecodeError, TypeError):
        return "unknown error"
    if isinstance(parsed, dict):
        return str(parsed.get("message") or "unknown error")
    return "unknown error"


def _summarize_organize_failures(organize_errors: list[str], missing_files: list[str]) -> str:
    """Build the user-facing reason a TV organize sweep produced nothing.

    An unwritable library and a staging directory that vanished are different
    problems with different fixes, so they get different messages. Extra
    failures are counted rather than dropped, so "+N more" tells the user to
    check the log instead of implying a single isolated fault. The count spans
    BOTH buckets: a sweep with 2 organize errors and 1 missing file reports
    "+2 more", not "+1 more".
    """
    total = len(organize_errors) + len(missing_files)
    if not total:
        return "no files were available to organize"

    if organize_errors:
        detail = organize_errors[0]
    else:
        detail = f"source file missing from staging: {missing_files[0]}"

    if total > 1:
        detail = f"{detail} (+{total - 1} more)"
    return detail


class FinalizationCoordinator:
    """Coordinates conflict resolution, file organization, and job completion."""

    def __init__(
        self,
        event_broadcaster: EventBroadcaster,
        state_machine: JobStateMachine,
    ) -> None:
        self._broadcaster = event_broadcaster
        self._state_machine = state_machine
        # One "file as extras" per job at a time (see file_movie_as_extras).
        # Per-job lock shared by every movie review action that files titles
        # without Select (file_movie_as_extras, keep_movie_version), so two of them
        # never run for one job at once.
        self._file_as_extras_locks: dict[int, asyncio.Lock] = {}

        # Cross-coordinator callbacks (set by JobManager)
        self._run_ripping: callable = None
        self._on_task_done: callable = None
        self._active_jobs: dict = None
        self._match_single_file: callable = None
        self._rematch_conflict: callable = None
        self._rematch_title: callable = None
        # Watchdog heartbeat: reset a job's activity clock as each file organizes
        # so a long NAS move in ORGANIZING isn't force-advanced mid-move.
        self._note_activity: callable | None = None

        # Last scan depth attempted per job while auto-resolving. Transient (in
        # memory); cleared on resolution, exhaustion, or restart. Conflicts and
        # plain reviews escalate on separate counters so one can't stall the other.
        self._conflict_passes: dict[int, int] = {}
        self._review_passes: dict[int, int] = {}
        # Jobs whose labelled season has already been distrusted once. The
        # zero-matches precondition makes a second retry near-impossible on its
        # own (a re-pin needs matched titles, which is success), but the set makes
        # "at most one cross-season sweep per job" explicit rather than emergent.
        self._season_retries: set[int] = set()
        # Library paths of already-filed tracks that a re-match skipped, per job.
        self._left_as_filed: dict[int, list[str]] = {}

    def note_left_as_filed(self, job_id: int, organized_paths: list[str]) -> None:
        """Remember filed tracks a re-match skipped, for the completion check to report."""
        self._left_as_filed[job_id] = organized_paths

    def set_callbacks(
        self,
        *,
        run_ripping,
        on_task_done,
        active_jobs,
        start_ripping=None,
        match_single_file=None,
        rematch_conflict=None,
        rematch_title=None,
        note_activity=None,
    ) -> None:
        """Set cross-coordinator callbacks."""
        self._run_ripping = run_ripping
        self._start_ripping = start_ripping
        self._on_task_done = on_task_done
        self._active_jobs = active_jobs
        self._match_single_file = match_single_file
        self._rematch_conflict = rematch_conflict
        self._rematch_title = rematch_title
        self._note_activity = note_activity

    def reset_conflict_passes(self, job_id: int) -> None:
        """Forget any in-progress auto-escalation for ``job_id`` (conflict + review).

        Called from terminal-state hooks and from rerun-matching, where the whole
        escalation history is meant to be discarded. Intra-pass bail-outs in the
        finalization loop use the per-kind ``_clear_conflict_state`` /
        ``_clear_review_state`` helpers instead so the two escalations don't
        clobber each other's progress counter.
        """
        self._conflict_passes.pop(job_id, None)
        self._review_passes.pop(job_id, None)
        # Deliberate: a user-driven rerun of matching gets a fresh cross-season
        # budget too. The retry only fires on a total match failure, so restoring
        # it cannot make a job that is matching anything churn.
        self._season_retries.discard(job_id)
        self._left_as_filed.pop(job_id, None)

    async def on_terminal_clear_conflicts(self, job_id: int, _state) -> None:
        """Terminal-state hook: drop conflict-escalation tracking for the job.

        Also clears the persisted ``conflict_status`` so a job forced to a
        terminal state mid-escalation (e.g. finalization throws on a later
        pass) doesn't leave a stale "Resolving…" note in the DB.
        """
        self.reset_conflict_passes(job_id)
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job is not None and job.conflict_status is not None:
                job.conflict_status = None
                await session.commit()

    # Note prefixes used to identify whose escalation set ``conflict_status`` so
    # each clear path only wipes its own note (avoids the conflict path flickering
    # the review note off mid-pass when both are running in the same job).
    _CONFLICT_NOTE_PREFIX = "Resolving episode conflicts"
    _REVIEW_NOTE_PREFIX = "Deep re-matching low-confidence"

    async def _clear_conflict_state(self, session, job) -> None:
        """Drop only the conflict-escalation tracking + note for ``job``.

        Review-escalation state is intentionally left alone — wiping it from
        here was a bug that pinned review-escalation at pass 1 forever, because
        every check_job_completion re-entry first runs conflict-escalate (which
        clears, when no MATCHED collisions are present) and then review-escalate
        (which reads the now-zeroed counter and re-dispatches at the lowest depth).
        """
        self._conflict_passes.pop(job.id, None)
        if job.conflict_status and job.conflict_status.startswith(self._CONFLICT_NOTE_PREFIX):
            job.conflict_status = None
            await session.commit()

    async def _clear_review_state(self, session, job) -> None:
        """Drop only the review-escalation tracking + note for ``job``."""
        self._review_passes.pop(job.id, None)
        if job.conflict_status and job.conflict_status.startswith(self._REVIEW_NOTE_PREFIX):
            job.conflict_status = None
            await session.commit()

    async def _maybe_escalate_conflicts(self, session, job, titles) -> bool:
        """Deep re-match titles colliding on the same episode, escalating depth.

        Returns ``True`` if a re-match was dispatched (the job is held in
        MATCHING and the caller should return — completion re-entry will pick
        it back up). Returns ``False`` when there is nothing to escalate
        (no collision, ladder exhausted, or contested files missing), after
        clearing any transient state so the normal review/organize path runs.
        """
        job_id = job.id
        # Episode collisions only apply to TV; movies resolve file conflicts elsewhere.
        if job.content_type != ContentType.TV or self._rematch_conflict is None:
            await self._clear_conflict_state(session, job)
            return False

        conflicts = _detect_conflicts(titles)
        if not conflicts:
            await self._clear_conflict_state(session, job)
            return False

        contested = [t for group in conflicts.values() for t in group]
        ladder = _conflict_scan_ladder(contested)
        last_depth = self._conflict_passes.get(job_id, 0)
        next_depth = next((d for d in ladder if d > last_depth), None)

        if next_depth is None:
            logger.info(
                f"Job {job_id}: conflict re-match exhausted at {last_depth} scan points; "
                f"{list(conflicts)} still contested — handing to review"
            )
            # See _maybe_escalate_reviews: leave the counter at last_depth so
            # re-entries see "exhausted" and bail. Popping it caused an
            # infinite pass-1 loop when titles can't be untangled (e.g. all
            # contested titles match the same episode regardless of depth).
            if job.conflict_status and job.conflict_status.startswith(self._CONFLICT_NOTE_PREFIX):
                job.conflict_status = None
                await session.commit()
            return False

        # Re-match every distinct raw code in each tie (padded + unpadded), so
        # all contested titles are covered regardless of stored formatting.
        dispatched: list[int] = []
        for group in conflicts.values():
            for raw_code in {t.matched_episode for t in group if t.matched_episode}:
                result = await self._rematch_conflict(
                    job_id, raw_code, num_points=next_depth, min_vote_count=None
                )
                dispatched.extend(result.get("dispatched", []))

        if not dispatched:
            logger.warning(
                f"Job {job_id}: conflict re-match dispatched no titles (files missing); "
                f"handing {list(conflicts)} to review"
            )
            await self._clear_conflict_state(session, job)
            return False

        self._conflict_passes[job_id] = next_depth
        pass_no = ladder.index(next_depth) + 1
        job.conflict_status = f"Resolving episode conflicts — pass {pass_no} of {len(ladder)}"
        job.updated_at = datetime.now(UTC)
        # Hold the disc in MATCHING so the dashboard shows live re-match progress.
        if job.state != JobState.MATCHING:
            job.state = JobState.MATCHING
        await session.commit()
        await ws_manager.broadcast_job_update(
            job_id,
            JobState.MATCHING.value,
            content_type=job.content_type.value if job.content_type else None,
            detected_title=job.detected_title,
            detected_season=job.detected_season,
            conflict_status=job.conflict_status,
        )
        logger.info(
            f"Job {job_id}: deep re-match for conflicts {list(conflicts)} at "
            f"{next_depth} scan points (pass {pass_no}/{len(ladder)}, titles {dispatched})"
        )
        return True

    async def _maybe_retry_across_seasons(self, session, job, titles) -> bool:
        """Re-match a whole-disc failure across every season instead of the labelled one.

        The curator already searches every candidate season when
        ``detected_season`` is None (a flat import folder). That path was only ever
        reachable when the label was ABSENT; this makes it reachable when the label
        is WRONG, which is the same situation with worse information.

        Clearing ``detected_season`` is the entire mechanism: every downstream
        reader re-reads it from the job row at match time (the duration pre-filter
        and the curator both open their own session), so the re-dispatched titles
        take the cross-season path without any further plumbing.

        Returns ``True`` if a re-match was dispatched (job held in MATCHING; the
        caller should return and let completion re-entry pick it back up).
        """
        job_id = job.id
        if self._rematch_title is None or job_id in self._season_retries:
            return False
        if not _detect_wrong_season(job, titles):
            return False

        labelled = job.detected_season
        prior_state = job.state
        prior_status = job.conflict_status
        # Mark BEFORE dispatching: a re-entrant completion check (a title finishing
        # while the loop below is still dispatching) must not start a second sweep.
        self._season_retries.add(job_id)

        # Clear and COMMIT the season BEFORE dispatching anything. ``rematch_single_title``
        # is fire-and-forget: it awaits a commit and a websocket broadcast before it
        # reaches ``asyncio.create_task``, and those awaits are suspension points, so
        # a task created for title N can start running (and take its own fresh read of
        # this row) while the loop below is still dispatching title N+1. Clearing
        # afterwards would leave the earliest titles matching against the very season
        # that matched nothing, non-deterministically and invisibly.
        job.detected_season = None
        job.conflict_status = f"Re-matching across all seasons (season {labelled} matched nothing)"
        job.updated_at = datetime.now(UTC)
        if job.state != JobState.MATCHING:
            job.state = JobState.MATCHING
        session.add(job)
        await session.commit()

        candidates = _matched_candidates(titles)
        dispatched: list[int] = []
        for t in candidates:
            try:
                await self._rematch_title(job_id, t.id, source_preference="engram")
                dispatched.append(t.id)
            except Exception as e:
                # Same rationale as the escalation loop: a missing staging file
                # skips one title rather than aborting the sweep. Not
                # BaseException, so CancelledError still propagates.
                logger.warning(f"Cross-season re-match: skipping title {t.id} (job {job_id}): {e}")

        if not dispatched:
            # Nothing was re-dispatched (e.g. every staging file is gone), so the
            # sweep achieved nothing and the pre-commit above must be undone: a job
            # left season-less would show the user a disc with no season and send
            # any later re-match down the expensive cross-season path for no reason.
            job.detected_season = labelled
            job.conflict_status = prior_status
            job.state = prior_state
            session.add(job)
            await session.commit()
            await self._clear_review_state(session, job)
            return False

        # The ladder was exhausted against the WRONG corpus, so its verdict says
        # nothing about the right one. Reset it or the cross-season results would
        # be handed to a human without a single deep pass. Only after a dispatch
        # actually happened: dropping the counters on the no-op path above would
        # let the ladder re-run from pass 1 on the next completion re-entry.
        self._review_passes.pop(job_id, None)
        self._conflict_passes.pop(job_id, None)

        logger.info(
            f"Job {job_id}: every title failed to match against labelled season "
            f"{labelled} — unpinning it and re-matching {len(dispatched)} title(s) "
            f"across all seasons. A disc's season is the publisher's, not TMDB's."
        )
        # No detected_season in the payload: the broadcast treats None as
        # "unchanged" and has no clear sentinel for an int, and sending 0 would
        # render as "Season 0" on the card. The status line above carries the
        # news; the cleared value reaches the UI on the next job fetch.
        await ws_manager.broadcast_job_update(
            job_id, JobState.MATCHING.value, conflict_status=job.conflict_status
        )
        return True

    async def _maybe_escalate_reviews(
        self, session, job, titles, *, wrong_show_suspected: bool = False
    ) -> bool:
        """Deep re-match low-confidence REVIEW titles, escalating scan depth.

        Complements :meth:`_maybe_escalate_conflicts`: where that breaks same-
        episode ties, this gives a single low-confidence title (no collision)
        progressively deeper matcher passes before handing it to manual review.
        Depth-only ladder, capped at full coverage; a per-job pass counter
        (separate from the conflict counter) guarantees termination.

        ``wrong_show_suspected`` collapses the ladder to a SINGLE full-coverage
        confirming pass (see below) — the caller passes the pre-escalation
        :func:`_detect_wrong_show` verdict so a probable wrong-show disc doesn't
        burn the whole 37→73→full ladder against the wrong reference corpus.

        Returns ``True`` if a re-match was dispatched (job held in MATCHING; the
        caller should return and let completion re-entry pick it back up).
        """
        job_id = job.id
        # Episode re-matching only applies to TV.
        if job.content_type != ContentType.TV or self._rematch_title is None:
            await self._clear_review_state(session, job)
            return False

        review_titles = [t for t in titles if _is_rematchable_review(t)]
        if not review_titles:
            await self._clear_review_state(session, job)
            return False

        if wrong_show_suspected:
            # Suspected same-name wrong-show pick: every episode candidate matched
            # nothing AND a same-name twin is persisted. Don't climb the gradual
            # 37→73→full ladder against a corpus that's probably the wrong show —
            # that's up to 3 wasted ASR passes. Do ONE full-coverage confirming
            # pass instead: it's the strongest possible evidence, so a still-empty
            # result lets the wrong-show branch fire with confidence, while a
            # legitimately hard twin-having disc gets its densest matching shot in
            # a single pass rather than being flagged prematurely. The confirming
            # pass MUST be full coverage — a sparse tier matching nothing cannot
            # distinguish a wrong corpus from a disc that just needed denser
            # sampling, which is exactly the false positive we must avoid.
            # Full coverage is a FLOOR here (the pass must see ~everything), unlike the
            # ladder's cost ceiling — so snap UP to the lattice, never floor down.
            # Lazy — keep heavy matcher deps (sklearn/scipy) out of service import;
            # see _conflict_scan_ladder for the same pattern.
            from app.matcher.episode_identification import snap_to_lattice_level

            full = snap_to_lattice_level(_full_coverage_points(review_titles))
            ladder = [full]
        else:
            ladder = _conflict_scan_ladder(review_titles)
        last_depth = self._review_passes.get(job_id, 0)
        next_depth = next((d for d in ladder if d > last_depth), None)

        if next_depth is None:
            logger.info(
                f"Job {job_id}: review re-match exhausted at {last_depth} scan points; "
                f"{len(review_titles)} title(s) still unresolved — handing to review"
            )
            # Leave ``_review_passes[job_id]`` at last_depth so the next
            # ``check_job_completion`` re-entry sees the ladder as still
            # exhausted and bails. Popping it here lets pass 1 re-fire on the
            # very next recheck — an infinite loop when titles can never
            # match (e.g. precomputed cache gap). The counter is reset for
            # real via ``reset_conflict_passes`` on terminal-state transitions
            # and by the "no review titles" branch above when titles resolve.
            if job.conflict_status and job.conflict_status.startswith(self._REVIEW_NOTE_PREFIX):
                job.conflict_status = None
                await session.commit()
            return False

        dispatched: list[int] = []
        for t in review_titles:
            try:
                await self._rematch_title(
                    job_id,
                    t.id,
                    source_preference="engram",
                    num_points=next_depth,
                    min_vote_count=None,
                )
                dispatched.append(t.id)
            except Exception as e:
                # e.g. staging file missing (ValueError) — skip this title rather
                # than aborting the whole pass. Catch broadly (not BaseException,
                # so CancelledError still propagates).
                logger.warning(f"Review re-match: skipping title {t.id} (job {job_id}): {e}")

        if not dispatched:
            await self._clear_review_state(session, job)
            return False

        self._review_passes[job_id] = next_depth
        pass_no = ladder.index(next_depth) + 1
        job.conflict_status = (
            f"Deep re-matching low-confidence titles — pass {pass_no} of {len(ladder)}"
        )
        job.updated_at = datetime.now(UTC)
        if job.state != JobState.MATCHING:
            job.state = JobState.MATCHING
        await session.commit()
        await ws_manager.broadcast_job_update(
            job_id,
            JobState.MATCHING.value,
            content_type=job.content_type.value if job.content_type else None,
            detected_title=job.detected_title,
            detected_season=job.detected_season,
            conflict_status=job.conflict_status,
        )
        logger.info(
            f"Job {job_id}: deep review re-match at {next_depth} scan points "
            f"(pass {pass_no}/{len(ladder)}, titles {dispatched})"
        )
        return True

    async def _complete_tv_job(self, session, job) -> None:
        """Finalize a TV job: set progress, compute final_path, transition to COMPLETED."""
        from app.services.config_service import get_config as get_db_config

        job.progress_percent = 100.0
        job.error_message = None
        db_config = await get_db_config()
        _lib_path = _library_path_for_job(job, "tv")
        job.final_path = str(
            (_lib_path if _lib_path else Path(db_config.library_tv_path))
            / (job.detected_title or job.volume_label)
        )
        await self._state_machine.transition_to_completed(job, session)

    @staticmethod
    def _retire_season_prompt(job) -> bool:
        """Clear a ``kind="season"`` identity CTA ahead of a matching-outcome review park.

        Walk-away B6: when cross-season matching ends inconclusive and
        ``check_job_completion`` parks the job in REVIEW_NEEDED, the review
        flow (season-roster UI) owns season selection from there — a lingering
        season CTA would be a competing second control for the same question.
        Mutates the job in place WITHOUT committing, so the clear rides the
        same commit as the state transition. Returns True when a prompt was
        cleared; the caller then emits ONE combined broadcast (new state +
        review_reason + the ``identity_prompt_json=""`` clear) rather than a
        state broadcast followed by a separate clear.

        Blocking kinds (name/reidentify) are deliberately untouched: the B4
        stall path leaves them on review-parked jobs for the answer endpoints
        (see ``_converge_identity_pending_job``'s skip path), and this seam is
        only the matching-outcome transitions inside ``check_job_completion``
        — never the shared transition helper.
        """
        if prompt_kind(job.identity_prompt_json) != "season":
            return False
        job.identity_prompt_json = None
        return True

    async def _park_in_review(self, session, job, reason: str) -> None:
        """Matching-outcome review park: transition + retire any season CTA.

        Used by ``check_job_completion``'s review transitions only — other
        ``transition_to_review`` callers (rip-stall paths, B4 convergence)
        must keep their blocking prompts and call the state machine directly.
        """
        cleared = self._retire_season_prompt(job)
        if not cleared:
            await self._state_machine.transition_to_review(job, session, reason=reason)
            return
        # Season CTA retired: emit ONE atomic message (new state + reason + the
        # "" CTA clear) instead of a state broadcast followed by a separate
        # clear. The two-message form left a window where a client re-rendering
        # between them saw REVIEW_NEEDED with the season CTA still live and
        # could auto-open the season modal. Dropping the second message is NOT
        # an option: the frontend merge treats a missing/None
        # identity_prompt_json as "unchanged", so only the explicit "" clears
        # the CTA. Mirrors _converge_identity_pending_job (job_manager).
        succeeded = await self._state_machine.transition_to_review(
            job, session, reason=reason, broadcast=False
        )
        if succeeded:
            await ws_manager.broadcast_job_update(
                job.id, job.state.value, review_reason=reason, identity_prompt_json=""
            )

    async def check_job_completion(self, session, job_id: int):
        """Check if all titles in a job are processed, and if so, finalize."""
        session.expire_all()

        job = await session.get(DiscJob, job_id)
        if not job:
            return

        # Guard: never re-enter finalization logic on a terminal job. A concurrent
        # watchdog call or a late-completing match task can race the normal path
        # and call check_job_completion after the job is already COMPLETED/FAILED.
        # Without this guard, finalize_disc_job runs on a dead job, organizes
        # files, and then produces an "Invalid state transition: failed→completed"
        # warning when Phase 3 can't move the terminal state forward.
        if job.state in (JobState.COMPLETED, JobState.FAILED):
            logger.debug(
                f"Job {job_id}: already terminal ({job.state.value}), skipping completion check"
            )
            return

        statement = select(DiscTitle).where(DiscTitle.job_id == job_id)
        result = await session.execute(statement)
        titles = result.scalars().all()

        active_states = [
            TitleState.PENDING,
            TitleState.RIPPING,
            TitleState.QUEUED,
            TitleState.MATCHING,
        ]
        active_titles = [t for t in titles if t.state in active_states]

        # Diagnostic: log ALL title states every time this is called
        state_summary = ", ".join(
            f"t{t.title_index}={t.state.value}" for t in sorted(titles, key=lambda x: x.title_index)
        )
        logger.info(
            f"[COMPLETION-CHECK] Job {job_id}: {len(active_titles)} active / "
            f"{len(titles)} total — [{state_summary}]"
        )

        if active_titles:
            logger.debug(
                f"Job {job_id}: {len(active_titles)} still active "
                f"({', '.join(f'{t.id}:{t.state.value}' for t in active_titles[:5])})"
            )
            return

        # All titles are terminal
        logger.info(f"All titles for job {job_id} effectively processed. Finalizing...")

        # SKIPPED titles are user-excluded and neutral to the outcome. If nothing
        # else remains, the disc is done with nothing to organize.
        matchable = [t for t in titles if t.state != TitleState.SKIPPED]
        if not matchable:
            logger.info(
                f"Job {job_id}: all titles skipped by user, completing with nothing organized"
            )
            job.progress_percent = 100.0
            await self._state_machine.transition_to_completed(job, session)
            return

        has_matched = any(t.state == TitleState.MATCHED for t in matchable)
        has_review = any(t.state == TitleState.REVIEW for t in matchable)
        has_completed = any(t.state == TitleState.COMPLETED for t in matchable)
        all_failed = all(t.state == TitleState.FAILED for t in matchable)

        # Detect a same-name wrong-show pick up front (pure, no IO): EVERY episode
        # candidate matched nothing AND a same-name twin is persisted. Computed
        # before escalation so it can both (a) collapse review-escalation to a
        # single confirming pass and (b) route to the re-identify review once that
        # pass also comes back empty. Titles aren't mutated within this call, so
        # the verdict stays valid down to the branch below.
        wrong_show = _detect_wrong_show(job, matchable)

        # No reference subtitles ever arrived (#370): matching could not have
        # succeeded, and deep re-match escalation would just burn ASR passes
        # against an empty corpus. Route straight to review with an honest,
        # actionable reason (the wrong-show advisory above is already gated).
        # A still-"downloading" status lands here too, deliberately: titles only
        # go all-terminal mid-download via force-advance or the subtitle-wait
        # timeout, and in both cases "retry the download" is the right advice.
        if _no_reference_subtitles(job, matchable):
            show = job.tmdb_name or job.detected_title or "this show"
            reason = (
                f"Episode matching couldn't run: no reference subtitles were "
                f"available for {show}. Retry the subtitle download (or add an "
                f"OpenSubtitles API key in Settings), then re-match — or assign "
                f"episodes manually below."
            )
            logger.warning(f"Job {job_id}: {reason}")
            await self._clear_review_state(session, job)
            await self._park_in_review(session, job, reason)
            return

        # Auto-resolve same-episode collisions before any manual review: deep
        # re-match contested titles at escalating scan density until the tie
        # breaks or the whole track has been transcribed. Runs BEFORE the
        # has_review short-circuit so a pass that leaves one title unmatched
        # doesn't abort escalation of the titles still colliding.
        if await self._maybe_escalate_conflicts(session, job, matchable):
            return

        # Then give plain low-confidence reviews (no collision) escalating deep
        # re-match passes before surfacing them for manual assignment. When a
        # wrong-show pick is suspected, escalation collapses to ONE full-coverage
        # confirming pass instead of the full ladder — so a disc identified as the
        # wrong same-named show doesn't burn 3 ASR passes against the wrong corpus.
        if await self._maybe_escalate_reviews(
            session, job, matchable, wrong_show_suspected=bool(wrong_show)
        ):
            return

        # Deeper passes against the labelled season are now exhausted. If the disc
        # STILL matched nothing, question the season: a boxset's "Season 3" need
        # not be TMDB's season 3, and searching every season cannot mis-file
        # anything, it only costs passes.
        #
        # A wrong season and a wrong show present IDENTICALLY (zero matches
        # disc-wide), so the order matters. Wrong-show wins when it fires, because
        # it carries a corroborating artifact the season hypothesis has no
        # equivalent of: a persisted same-name twin. Sweeping every season of a
        # show the disc isn't would burn a pass per season against a corpus that
        # can never match, and would bury the actionable "you picked the wrong
        # Frasier" behind a delay.
        if not wrong_show and await self._maybe_retry_across_seasons(session, job, matchable):
            return

        # Wrong-show detector (Frasier 1993 vs 2023): if the full-coverage
        # confirming pass STILL left every episode candidate unmatched, the disc
        # was identified as the wrong same-named show. Surface an actionable
        # re-identify review instead of the generic "assign episodes" message.
        if wrong_show:
            reason = _wrong_show_review_reason(wrong_show, job)
            logger.warning(f"Job {job_id}: wrong-show suspected — {reason}")
            # We only get here after _maybe_escalate_reviews exhausted its (now
            # single-pass) ladder, so _review_passes is pinned at full coverage.
            # REVIEW_NEEDED isn't terminal, so reset_conflict_passes never fires —
            # clear it now or a re-identify to the correct show would skip deep
            # re-match for its low-confidence titles.
            await self._clear_review_state(session, job)
            await self._park_in_review(session, job, reason)
            return

        # An all-extras TV disc is a matching failure wearing a success costume.
        # Every track auto-sorted into Extras and nothing matched an episode means
        # the duration pre-filter (or the matcher) rejected the whole disc. That is
        # how a whole box set can file every one of its episodes into Extras/ and
        # report COMPLETED for each disc. Hold it for a human, who
        # can confirm "yes, this really is a bonus disc" in one click; the
        # alternative is discovering the mis-file weeks later in the library.
        # Runs regardless of always_review — this is the floor, not the override.
        if job.content_type == ContentType.TV and not has_review:
            extras = [t for t in matchable if t.is_extra]
            episodes = [
                t
                for t in matchable
                if not t.is_extra and t.matched_episode and t.matched_episode != "skip"
            ]
            if extras and not episodes:
                logger.warning(
                    f"Job {job_id}: all {len(extras)} track(s) were classified as extras and "
                    f"nothing matched an episode — routing to review instead of filing the "
                    f"whole disc into Extras/."
                )
                await self._park_in_review(
                    session,
                    job,
                    f"Every track on this disc ({len(extras)}) was classified as bonus "
                    f"content and none matched an episode. That usually means the episode "
                    f"match failed rather than the disc being a bonus disc — assign the "
                    f"episodes below, or organize as-is if it really is extras.",
                )
                return

        left_as_filed = self._left_as_filed.pop(job_id, None)
        if left_as_filed:
            folders = ", ".join(sorted({str(Path(p).parent) for p in left_as_filed}))
            filed_note = (
                f"{len(left_as_filed)} track(s) were already filed to {folders} and were "
                f"not re-matched. If that is the wrong season or show, move them by hand."
            )
            # Same gate as always_review below: park only if tracks are left to act on.
            # Filed tracks never count here: setting organized_to also sets COMPLETED.
            if has_review or has_matched:
                if has_review:
                    pending = sum(1 for t in matchable if t.state == TitleState.REVIEW)
                    reason = f"{pending} title(s) need manual episode assignment. {filed_note}"
                else:
                    reason = f"{filed_note} Confirm the remaining tracks below."
                await self._park_in_review(session, job, reason)
                return
            logger.warning(f"Job {sanitize_log_value(job_id)}: {sanitize_log_value(filed_note)}")

        # Manual-review override: hold every disc for confirmation, however
        # confident the matcher was. Placed AFTER the escalation ladders on
        # purpose — the user still wants the machine's best guess pre-filled,
        # they just want the last word before anything moves into the library.
        # Nothing here is unresolved by definition, so the review page opens with
        # every track already assigned and the user confirms or corrects.
        # Gated on has_matched — something is still waiting to be organized, so
        # there is a decision left to hold. A disc whose titles are already all
        # COMPLETED/FAILED has nothing left to confirm; parking it would strand a
        # job the review page can't finish.
        if not has_review and has_matched:
            from app.services.config_service import get_config as get_db_config

            if (await get_db_config()).always_review:
                logger.info(f"Job {job_id}: always_review enabled — holding disc for confirmation")
                await self._park_in_review(
                    session,
                    job,
                    "Manual review is on for every disc — confirm the assignments below, "
                    "then organize.",
                )
                return

        # Review takes priority: while ANY title still needs manual review, do
        # not organize anything — hold the whole disc in staging until it is
        # fully resolved. (finalize_disc_job also guards against conflicts it
        # creates mid-run; this avoids even starting finalization when the
        # matcher already flagged a title for review.)
        if has_review:
            reason = (
                f"{sum(1 for t in matchable if t.state == TitleState.REVIEW)} title(s) "
                "need manual episode assignment"
            )
            language_note = _language_review_summary(matchable)
            if language_note:
                reason = f"{reason}. {language_note}"
            reason = split_review_summary(job, matchable) or reason
            await self._park_in_review(session, job, reason)
        elif has_matched:
            try:
                await self.finalize_disc_job(job_id)
            except Exception as e:
                logger.exception(f"Job {job_id}: _finalize_disc_job failed: {e}")
                await self._state_machine.transition_to_failed(
                    job, session, error_message=f"Finalization failed: {e}"
                )
        elif all_failed and not has_completed:
            await self._state_machine.transition_to_failed(
                job, session, error_message="All titles failed to process"
            )
        else:
            job.progress_percent = 100.0
            await self._state_machine.transition_to_completed(job, session)

    async def finalize_disc_job(self, job_id: int):
        """Run conflict resolution with cascading reassignment and organize matches.

        Split into three phases so the (potentially long, blocking) file moves do
        NOT hold a DB connection — mirroring the movie path in ``job_manager``:

        * **Phase 1** (short session): resolve episode conflicts, enter ORGANIZING
          so the UI reflects the move, and capture what to organize as plain values.
        * **Phase 2** (no session): perform the blocking ``shutil.move``s, emitting a
          per-title update, a watchdog heartbeat, and count-based job progress.
        * **Phase 3** (short session): persist outcomes and decide the final state.
        """
        from app.core.organizer import organize_tv_episode, organize_tv_extras, tv_organizer
        from app.services.episode_ordering_service import resolve_show_ordering

        logger.info(f"Running conflict resolution for Job {job_id}")

        # --- Phase 1: conflict resolution + capture (short session) ---
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            statement = select(DiscTitle).where(DiscTitle.job_id == job_id)
            titles = (await session.execute(statement)).scalars().all()

            def _get_metrics(t):
                score = 0.0
                vote_count = 0
                file_cov = 0.0
                runner_ups = []
                if t.match_details:
                    try:
                        details = json.loads(t.match_details)
                        score = details.get("score", 0.0)
                        vote_count = details.get("vote_count", 0)
                        file_cov = details.get("file_cov", 0.0)
                        runner_ups = details.get("runner_ups", [])
                    except (json.JSONDecodeError, KeyError, TypeError) as e:
                        logger.debug(f"Could not parse match_details JSON: {e}")
                if score == 0.0:
                    # Fallback only fires for titles WITHOUT a raw ranked_voting
                    # score in match_details — i.e. DiscDB-assigned (match_confidence
                    # is a hardcoded 0.99 sentinel, intentionally outranking engram)
                    # or filename-parsed titles. Engram matches always carry a raw
                    # details["score"] (> match_threshold), so a calibrated
                    # match_confidence never reaches this comparison.
                    score = t.match_confidence
                return score, vote_count, file_cov, runner_ups

            # Iterative conflict resolution (max 3 rounds)
            for round_num in range(3):
                candidates = {}
                for t in titles:
                    if t.state == TitleState.MATCHED and t.matched_episode:
                        # Extras carry the synthetic "extra" code, not a real
                        # episode slot — multiple extras coexist on one disc and
                        # never collide. Skip them here so two extras aren't
                        # mistaken for an episode conflict (which would bounce one
                        # to review); they organize into the season's Extras/
                        # folder in the loop below.
                        if t.matched_episode == "extra":
                            continue
                        # Normalize so padded/unpadded variants of the same episode
                        # ("S1E3" vs "S01E03") group together — otherwise a real
                        # collision is missed and both files organize to one path.
                        candidates.setdefault(
                            _normalize_episode_code(t.matched_episode), []
                        ).append(t)

                conflicts = {ep: tlist for ep, tlist in candidates.items() if len(tlist) > 1}
                if not conflicts:
                    logger.info(
                        f"Conflict resolution round {round_num + 1}: no conflicts remaining"
                    )
                    break

                logger.info(
                    f"Conflict resolution round {round_num + 1}: "
                    f"{len(conflicts)} episode(s) have conflicts"
                )

                reassigned_any = False
                for ep_code, title_list in conflicts.items():
                    logger.info(f"Conflict for {ep_code}: titles {[t.id for t in title_list]}")

                    ranked = []
                    for t in title_list:
                        score, vote_count, file_cov, runner_ups = _get_metrics(t)
                        ranked.append(
                            {
                                "title": t,
                                "score": score,
                                "vote_count": vote_count,
                                "file_coverage": file_cov,
                                "runner_ups": runner_ups,
                            }
                        )

                    ranked.sort(
                        key=lambda x: (
                            x["vote_count"],
                            x["score"],
                            x["file_coverage"],
                        ),
                        reverse=True,
                    )

                    winner = ranked[0]
                    logger.info(
                        f"  Winner: Title {winner['title'].id} "
                        f"(votes={winner['vote_count']}, score={winner['score']:.3f})"
                    )

                    for cand in ranked[1:]:
                        loser = cand["title"]
                        reassigned = False

                        for ru in cand["runner_ups"]:
                            # Canonicalize to match the normalized candidates keys
                            # (and to store a consistent code on reassignment).
                            alt_ep = _normalize_episode_code(ru["episode"])
                            current_claimants = candidates.get(alt_ep, [])
                            if not current_claimants:
                                loser.matched_episode = alt_ep
                                # Ranking uses raw score; the stored confidence is
                                # the calibrated value (falls back to raw for old
                                # match_details that predate calibration).
                                loser.match_confidence = ru.get("confidence", ru["score"])
                                candidates.setdefault(alt_ep, []).append(loser)
                                reassigned = True
                                reassigned_any = True
                                logger.info(
                                    f"  Reassigned Title {loser.id}: {ep_code} -> {alt_ep} "
                                    f"(runner-up score={ru['score']:.3f})"
                                )
                                break
                            elif len(current_claimants) == 1:
                                claimant = current_claimants[0]
                                claimant_score, _, _, _ = _get_metrics(claimant)
                                if ru["score"] > claimant_score:
                                    loser.matched_episode = alt_ep
                                    loser.match_confidence = ru.get("confidence", ru["score"])
                                    candidates[alt_ep].append(loser)
                                    reassigned = True
                                    reassigned_any = True
                                    logger.info(
                                        f"  Reassigned Title {loser.id}: {ep_code} -> {alt_ep} "
                                        f"(beats claimant {claimant.id}: "
                                        f"{ru['score']:.3f} > {claimant_score:.3f})"
                                    )
                                    break

                        if not reassigned:
                            loser.state = TitleState.REVIEW
                            if loser.match_details:
                                try:
                                    details = json.loads(loser.match_details)
                                    details["conflict_reason"] = (
                                        f"Lost conflict for {ep_code}, no viable runner-up"
                                    )
                                    loser.match_details = json.dumps(details)
                                except (
                                    json.JSONDecodeError,
                                    KeyError,
                                    TypeError,
                                ) as e:
                                    logger.debug(f"Could not update conflict details: {e}")
                            session.add(loser)
                            logger.info(
                                f"  Title {loser.id}: no viable alternative, marked for REVIEW"
                            )

                if not reassigned_any:
                    break

            # Defer organization: if conflict resolution left any title needing
            # review, organize NOTHING — hold the entire disc in staging until
            # the user resolves the remaining title(s). Organizing only the
            # winners here would move files out from under an unresolved disc.
            if any(t.state == TitleState.REVIEW for t in titles):
                await session.commit()
                review_count = sum(1 for t in titles if t.state == TitleState.REVIEW)
                logger.info(
                    f"Job {job_id}: {review_count} title(s) need review — "
                    f"deferring organization until the disc is fully resolved"
                )
                # Direct call: organize-outcome park, not via _park_in_review —
                # that helper is check_job_completion-only (it retires season CTAs).
                await self._state_machine.transition_to_review(
                    job,
                    session,
                    reason=f"{review_count} title(s) need manual episode assignment",
                )
                return

            # Resolve the show's output ordering once for this sweep (#200).
            # Canonical (aired) for the common case; projected to the filename only.
            ordering, ordering_group_id = await resolve_show_ordering(job.tmdb_id, session)
            _tmdb_id_str = str(job.tmdb_id) if job.tmdb_id else None
            _tmdb_year = job.tmdb_year
            _namespace = job.episode_namespace
            _lib_path = _library_path_for_job(job, "tv")
            _staging_path = job.staging_path
            _detected_title = job.detected_title
            _volume_label = job.volume_label
            _extras_season = extras_season(job.detected_season, [t.matched_episode for t in titles])
            _disc_number = job.disc_number

            # Capture the MATCHED winners as plain values so the blocking move loop
            # (Phase 2) holds no DB connection or detached ORM objects. Built from
            # the post-conflict-resolution in-memory state (reassigned episodes
            # included).
            to_organize = [
                {
                    "id": t.id,
                    "title_index": t.title_index,
                    "output_index": t.output_index,
                    "suggested_filename": t.suggested_filename,
                    "matched_episode": t.matched_episode,
                    "output_filename": t.output_filename,
                    "match_confidence": t.match_confidence,
                    "match_details": t.match_details,
                    "conflict_resolution": t.conflict_resolution,
                    "variant": t.edition,
                    "extra_name": extra_name_for(job, t),
                }
                for t in titles
                if t.state == TitleState.MATCHED and t.matched_episode
            ]

            # Enter ORGANIZING before the blocking move so the UI reflects the
            # organize phase (a multi-episode move over a remote NAS can be slow)
            # and the watchdog clock is reset off this transition. Same-state (the
            # movie staging-import path is already ORGANIZING) re-broadcasts
            # harmlessly. The transition's commit also flushes the conflict-loop
            # reassignments. If the transition is rejected because the job is
            # already terminal (COMPLETED/FAILED), abort — organizing files for a
            # dead job produces the "failed→completed" invalid-transition warning
            # and moves files without updating the DB correctly.
            organizing_ok = await self._state_machine.transition_to_organizing(job, session)
            if not organizing_ok:
                if job.state in (JobState.COMPLETED, JobState.FAILED):
                    logger.warning(
                        f"Job {job_id}: job is already {job.state.value}; "
                        "aborting finalization to avoid organizing a terminal job"
                    )
                    return
                # Non-terminal fallback: still organize. REVIEW_NEEDED→ORGANIZING is
                # blocked by the state machine, but REVIEW_NEEDED→COMPLETED is valid,
                # so Phase 2 + 3 can close the job cleanly without entering ORGANIZING.
                logger.warning(
                    f"Job {job_id}: could not enter ORGANIZING from {job.state.value}; "
                    "organizing anyway"
                )

        # --- Phase 2: blocking file moves (no DB session held) ---
        def _resolve_source_file(cap: dict) -> Path | None:
            if cap["output_filename"]:
                p = Path(cap["output_filename"])
                if p.exists():
                    return p
            # The snapshot stands in for the title: find_title_output reads the
            # suggested name, output_index and title_index duck-typed (#958).
            return find_title_output(Path(_staging_path), SimpleNamespace(**cap))

        results: dict[int, dict] = {}
        extra_index = 1
        total = len(to_organize)
        for done, cap in enumerate(to_organize, start=1):
            tid = cap["id"]
            matched_episode = cap["matched_episode"]
            is_extra = matched_episode == "extra"

            source_file = _resolve_source_file(cap)
            if not source_file:
                logger.error(f"Could not find source file for title {cap['title_index']}")
                # Preserve parity with the original: leave is_extra unchanged
                # (None = don't touch) and do not broadcast for a missing source.
                results[tid] = {
                    "state": TitleState.REVIEW,
                    "is_extra": None,
                    "organized_from": None,
                    "organized_to": None,
                    "episode_ordering": None,
                    "episode_group_id": None,
                    "organize_failed": True,
                    "match_details": _organize_failure_details(
                        cap["match_details"],
                        f"source file missing from staging: {cap['output_filename']}",
                    ),
                }
                if self._note_activity:
                    self._note_activity(job_id)
                await ws_manager.broadcast_job_update(
                    job_id, None, progress=int(done / total * 100)
                )
                continue

            logger.info(f"Organizing Title {tid} ({source_file.name}) -> {matched_episode}")

            # Per title: a code from a corpus numbered unlike the TMDB roster is not
            # a coordinate the episode group can resolve, so it keeps aired numbering.
            _title_ordering = _ordering_for_title(cap["match_details"], ordering, _namespace)

            if is_extra:
                # Mirror the review path (apply_review / process_matched_titles):
                # extras go to the season's Extras/ folder with "Extra tNN" naming,
                # NOT through organize_tv_episode (which rejects the synthetic
                # "extra" code as an invalid episode format).
                org_result = await asyncio.to_thread(
                    organize_tv_extras,
                    source_file,
                    _detected_title or _volume_label,
                    _extras_season,
                    library_path=_lib_path,
                    disc_number=_disc_number or 1,
                    extra_index=extra_index,
                    title_index=cap["title_index"],
                    tmdb_id=_tmdb_id_str,
                    year=_tmdb_year,
                    extra_name=cap["extra_name"],
                )
            elif _lib_path:
                org_result = await asyncio.to_thread(
                    organize_tv_episode,
                    source_file,
                    _detected_title or _volume_label,
                    matched_episode,
                    _lib_path,
                    _tv_conflict_strategy(cap["conflict_resolution"]),
                    tmdb_id=_tmdb_id_str,
                    ordering=_title_ordering,
                    episode_group_id=ordering_group_id,
                    year=_tmdb_year,
                    episode_namespace=_namespace,
                    variant=cap["variant"],
                )
            else:
                org_result = await asyncio.to_thread(
                    tv_organizer.organize,
                    source_file,
                    _detected_title,
                    matched_episode,
                    tmdb_id=_tmdb_id_str,
                    ordering=_title_ordering,
                    episode_group_id=ordering_group_id,
                    year=_tmdb_year,
                    conflict_resolution=_tv_conflict_strategy(cap["conflict_resolution"]),
                    episode_namespace=_namespace,
                    variant=cap["variant"],
                )

            # Classification is independent of the file move: a failed extra still
            # IS an extra and must keep is_extra=True so the episode re-match loop
            # (_is_rematchable_review) skips it on the way to REVIEW.
            result: dict = {
                "state": None,
                "is_extra": is_extra,
                "organized_from": None,
                "organized_to": None,
                "episode_ordering": None,
                "episode_group_id": None,
                "organize_failed": False,
                "match_details": None,  # set on FILE_EXISTS / organize failure
            }

            if org_result["success"]:
                result["state"] = TitleState.COMPLETED
                result["organized_from"] = source_file.name
                result["organized_to"] = (
                    str(org_result.get("final_path")) if org_result.get("final_path") else None
                )
                # Audit which output ordering was applied (#200) — episodes only;
                # matched_episode itself stays canonical. Extras bypass projection.
                if not is_extra and _title_ordering != "aired":
                    result["episode_ordering"] = _title_ordering
                    result["episode_group_id"] = ordering_group_id
                # Advance the extras slot only on a confirmed write.
                if is_extra:
                    extra_index += 1
            elif org_result.get("error_code") == "FILE_EXISTS":
                # The target already exists in the library — almost always a
                # duplicate disc track or a mis-matched extra. Record a structured
                # review reason (the Inspector renders a "File exists" badge +
                # message from match_details.error) so the conflict surfaces in the
                # UI instead of failing silently. Mirror the other organize paths
                # (movie / process_matched / _finalize_tv) which already do this.
                result["state"] = TitleState.REVIEW
                result["match_details"] = _merge_match_details(
                    cap["match_details"],
                    {
                        "error": "file_exists",
                        "message": (
                            f"{org_result['error']} — likely a duplicate or extra; "
                            "reassign the episode or mark it as an Extra."
                        ),
                    },
                )
                logger.warning(f"Organization conflict for Title {tid}: {org_result['error']}")
            else:
                # Record WHY, the same way FILE_EXISTS does. Previously the
                # track landed in REVIEW with untouched match_details, so the
                # job reason read "needs manual episode assignment" for what was
                # really a permissions or disk error (#563).
                err = str(org_result.get("error") or "unknown error")
                result["state"] = TitleState.REVIEW
                result["organize_failed"] = True
                result["match_details"] = _organize_failure_details(cap["match_details"], err)
                logger.error(f"Organize failed for Title {tid}: {err}")

            results[tid] = result

            await ws_manager.broadcast_title_update(
                job_id,
                tid,
                result["state"].value,
                matched_episode=matched_episode,
                match_confidence=cap["match_confidence"],
                organized_from=result["organized_from"],
                organized_to=result["organized_to"],
                output_filename=cap["output_filename"],
                is_extra=is_extra,
                match_details=result["match_details"] or cap["match_details"],
            )
            # Watchdog heartbeat + count-based progress for the organizing UI.
            # Use ws_manager directly (state=None ⇒ unchanged) to match the title
            # broadcast above and avoid awaiting a non-async broadcaster mock.
            if self._note_activity:
                self._note_activity(job_id)
            await ws_manager.broadcast_job_update(job_id, None, progress=int(done / total * 100))

        # --- Phase 3: persist outcomes + final state (fresh session) ---
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            titles = (
                (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
                .scalars()
                .all()
            )

            for t in titles:
                res = results.get(t.id)
                if not res:
                    continue
                t.state = res["state"]
                if res["is_extra"] is not None:
                    t.is_extra = res["is_extra"]
                if res["state"] == TitleState.COMPLETED:
                    t.organized_from = res["organized_from"]
                    t.organized_to = res["organized_to"]
                    if res["episode_ordering"] is not None:
                        t.episode_ordering = res["episode_ordering"]
                        t.episode_group_id = res["episode_group_id"]
                if res["match_details"] is not None:
                    t.match_details = res["match_details"]
                session.add(t)

            await session.commit()

            # Determine final job state
            has_review = any(t.state == TitleState.REVIEW for t in titles)
            has_completed = any(t.state == TitleState.COMPLETED for t in titles)

            if has_review:
                review_count = sum(1 for t in titles if t.state == TitleState.REVIEW)
                # Name the organize failure instead of blaming episode
                # assignment: the two need completely different user actions
                # (fix a path/permission vs. pick an episode) (#563).
                organize_failed = [res for res in results.values() if res.get("organize_failed")]
                if organize_failed:
                    reason = (
                        f"{len(organize_failed)} title(s) failed to organize: "
                        f"{_first_detail_message(organize_failed[0]['match_details'])}"
                    )
                else:
                    reason = f"{review_count} title(s) need manual episode assignment"
                await self._state_machine.transition_to_review(job, session, reason=reason)
            elif has_completed:
                job.progress_percent = 100.0
                from app.services.config_service import get_config as get_db_config

                db_config = await get_db_config()
                _lib_path = _library_path_for_job(job, "tv")
                job.final_path = str(
                    (_lib_path if _lib_path else Path(db_config.library_tv_path))
                    / (job.detected_title or job.volume_label)
                )
                await self._state_machine.transition_to_completed(job, session)
            elif stranded := [t for t in titles if t.state == TitleState.MATCHED]:
                # MATCHED titles this sweep could not organize (no episode code)
                # still hold files nobody moved. Reporting COMPLETED here is how a
                # movie import "finished" with its MKV left in place (#676).
                reason = f"{len(stranded)} title(s) matched but have no episode to organize"
                logger.warning(f"Job {sanitize_log_value(job_id)}: {reason}")
                await self._state_machine.transition_to_review(job, session, reason=reason)
            else:
                job.progress_percent = 100.0
                await self._state_machine.transition_to_completed(job, session)

    async def _select_movie_title_to_rip(
        self, job: DiscJob, title: DiscTitle, edition: str | None, session
    ) -> None:
        """Make ``title`` the only feature-length title the coming rip reads (#1009).

        Shorter titles keep whatever the extras policy gave them. Commits, because
        ``start_ripping`` reads the rows in a session of its own.
        """
        from app.services.config_service import get_config

        min_duration = (await get_config()).analyst_movie_min_duration
        titles = (
            (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job.id)))
            .scalars()
            .all()
        )
        refusal = start_rip_refusal(job, titles)
        if refusal:
            raise ValueError(refusal)
        if has_own_film(title):
            raise ValueError("This title is another film. Select the disc's own film to rip both.")
        # Another film on the disc (#1012) is not a rejected copy of this one.
        others = [
            t
            for t in titles
            if t.id != title.id
            and not has_own_film(t)
            and (t.duration_seconds or 0) >= min_duration
        ]
        if others and (title.duration_seconds or 0) < min_duration:
            raise ValueError("This title is too short to be the film. Select a longer one.")
        for t in others:
            t.state = TitleState.SKIPPED
            t.is_selected = False
            t.match_details = json.dumps(
                {"reason": "Another playlist was picked as the film", "skipped": True}
            )
            session.add(t)
        title.state = TitleState.PENDING
        title.is_selected = True
        title.is_extra = False
        title.match_details = None
        if edition:
            title.edition = edition
        job.review_reason = None
        await session.commit()

    async def apply_review(
        self,
        job_id: int,
        title_id: int,
        episode_code: str | None = None,
        edition: str | None = None,
        conflict_resolution: str | None = None,
    ) -> None:
        """Apply a user's review decision for a title.

        ``conflict_resolution`` ("overwrite" / "rename" / "skip") answers a
        FILE_EXISTS conflict and is recorded on the title. A movie falls back to
        the configured default when absent; a TV track honors only an explicit
        choice, and its "skip" is a Discard (see ``_apply_decision_fields``).
        """
        from datetime import UTC, datetime

        from app.core.organizer import movie_organizer, organize_movie

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError("Job not found")

            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                raise ValueError("Title not found for this job")

            # Its rip was deleted when another title was selected. Selecting it
            # would find no file and start a re-rip of a disc that has usually
            # left the drive (#812); the review page no longer lists it.
            if (
                job.content_type == ContentType.MOVIE
                and episode_code != "skip"
                and _is_unselected_by_cleanup(title)
            ):
                raise ValueError("This title's file was removed when another title was selected")

            if (
                job.content_type == ContentType.MOVIE
                and episode_code != "skip"
                and is_unripped(title)
            ):
                await self._select_movie_title_to_rip(job, title, edition, session)
                await self._start_ripping(job_id)
                return

            self._apply_decision_fields(
                title,
                episode_code,
                edition,
                conflict_resolution,
                is_tv=job.content_type != ContentType.MOVIE,
            )
            session.add(title)
            await session.commit()

            # Discard on a movie is terminal; for TV fall through to the
            # all-resolved check that triggers organizing.
            if episode_code == "skip" and job.content_type == ContentType.MOVIE:
                await self._complete_if_every_film_is_filed(session, job)
                return

            if job.content_type == ContentType.MOVIE and has_own_film(title):
                if await self._file_own_films(session, job, only=title.id):
                    await self._complete_if_every_film_is_filed(session, job)
                return

            # Handle Movie Workflow
            if job.content_type == ContentType.MOVIE:
                if title.output_filename:
                    source_file = Path(title.output_filename)
                    if not source_file.exists():
                        logger.info(
                            f"Source file {source_file} not found. "
                            f"Triggering ripping for selected title."
                        )

                        statement = select(DiscTitle).where(DiscTitle.job_id == job_id)
                        all_titles = (await session.execute(statement)).scalars().all()
                        for t in all_titles:
                            t.is_selected = t.id == title.id
                            # Answered: this rip must not be held for it again (#1012).
                            details = _title_details(t)
                            if details.pop(DISC_FILMS_MARKER, None):
                                t.match_details = json.dumps(details) if details else None
                            session.add(t)

                        await session.commit()

                        job.state = JobState.RIPPING
                        job.updated_at = datetime.now(UTC)
                        session.add(job)
                        await session.commit()
                        await self._broadcaster.broadcast_job_state_changed(job_id, job.state)

                        task = asyncio.create_task(self._run_ripping(job_id))
                        task.add_done_callback(lambda t, jid=job_id: self._on_task_done(t, jid))
                        self._active_jobs[job_id] = task
                        return

                    else:
                        # The disc's other films go first (#1012): a library
                        # conflict on one parks the job with this rip untouched.
                        if not await self._file_own_films(session, job):
                            return

                        # File exists — Post-Rip workflow
                        # Select makes this title the feature. One the rip-end pick
                        # had tagged as an extra stops being one, or it is filed as
                        # the movie while its row still says is_extra (#814).
                        statement = select(DiscTitle).where(DiscTitle.job_id == job_id)
                        disc_titles = (await session.execute(statement)).scalars().all()
                        for t in disc_titles:
                            t.is_selected = t.id == title.id
                            session.add(t)
                        _has_films = any(has_own_film(t) for t in disc_titles)
                        title.is_extra = False
                        job.state = JobState.ORGANIZING
                        await session.commit()
                        await self._broadcaster.broadcast_job_state_changed(job_id, job.state)

                        # Clean up unselected ripped files. Not when this review is
                        # answering a library conflict: the version was already
                        # chosen (by the rip-end auto-select or an earlier review),
                        # so the other files on the job are extras the reviewer
                        # never rejected, and deleting them here would lose them.
                        unselected_titles = []
                        # Extras held for a keep/discard choice (extras_policy "ask",
                        # #773) that the reviewer did not discard ride along into
                        # Extras/ instead of being deleted with the other cuts. Only
                        # `_apply_movie_extras_policy` puts a movie extra in REVIEW;
                        # the frontend's `isHeldMovieExtra` (ReviewQueue/utils.ts)
                        # uses the same is_extra + REVIEW test, keep them in step.
                        kept_extras: list[DiscTitle] = []
                        if not _has_file_exists(title.match_details):
                            cleanup_statement = select(DiscTitle).where(
                                DiscTitle.job_id == job_id,
                                DiscTitle.id != title_id,
                                DiscTitle.output_filename.isnot(None),
                            )
                            # A version kept beside the feature (#966) is already in
                            # the library; it is neither deleted nor marked
                            # unselected. Keyed on its marker, not its state: on a
                            # movie job COMPLETED also means "ripped".
                            others = [
                                t
                                for t in (await session.execute(cleanup_statement)).scalars().all()
                                if not is_kept_movie_version(t.match_details)
                                # Another film (#1012) is already in the library, or
                                # its rip was kept because the library had a copy.
                                and (not has_own_film(t) or t.matched_episode == "skip")
                            ]
                            kept_extras = [
                                t for t in others if t.is_extra and t.state == TitleState.REVIEW
                            ]
                            unselected_titles = [t for t in others if t not in kept_extras]
                        elif _has_films:
                            # The folder scan that would pick these up is off below.
                            kept_extras = [
                                t
                                for t in disc_titles
                                if t.id != title.id
                                and t.is_extra
                                and t.state == TitleState.REVIEW
                                and t.output_filename
                            ]

                        # A manual import's files are the user's originals, not
                        # regenerable rips: an unselected cut stays where it is.
                        _is_import = job.drive_id == "import"
                        for unselected in unselected_titles:
                            try:
                                p = Path(unselected.output_filename)
                                if p.exists() and not _is_import:
                                    p.unlink()
                                    logger.info(f"Deleted unselected file: {p}")

                                unselected.state = TitleState.FAILED
                                unselected.match_details = json.dumps(
                                    {"reason": UNSELECTED_BY_USER_REASON}
                                )
                                session.add(unselected)
                            except Exception as e:
                                logger.warning(
                                    f"Failed to delete unselected file "
                                    f"{unselected.output_filename}: {e}"
                                )

                        # Read while the session is open. `canonical` skips
                        # clean_movie_name only when the title in use IS a TMDB title.
                        film = film_for(job, title)
                        # Edition is a real argument now. Concatenating
                        # "{edition-X}" into the title let clean_movie_name flatten
                        # it to "{Edition X}", which Plex cannot parse (#576). It is
                        # suppressed when the title already spells the edition out,
                        # preserving the previous behavior.
                        _edition = title.edition
                        if _edition and _edition.lower() in film.title.lower():
                            _edition = None
                        _conflict = await _movie_conflict_strategy(title.conflict_resolution)

                        # Every title, not just kept_extras: answering a library
                        # conflict leaves the extras to the organizer's folder scan.
                        _extra_names = extra_names_by_file(
                            job,
                            (
                                await session.execute(
                                    select(DiscTitle).where(DiscTitle.job_id == job_id)
                                )
                            ).scalars(),
                        )

                        _lib_path = _library_path_for_job(job, "movie")
                        if _lib_path or _is_import or _has_films:
                            # For an import the kept unselected files sit beside the
                            # chosen one; an empty extras list stops the folder scan
                            # from filing them as this movie's Extras. The same goes
                            # for another film's rip left in staging (#1012).
                            org_result = await asyncio.to_thread(
                                organize_movie,
                                source_file,
                                film.title,
                                film.year,
                                _lib_path,
                                conflict_resolution=_conflict,
                                tmdb_id=film.tmdb_id,
                                edition=_edition,
                                already_clean=film.canonical,
                                extra_files=(
                                    [Path(t.output_filename) for t in kept_extras]
                                    if _is_import or _has_films
                                    else None
                                ),
                                extra_names=_extra_names,
                            )
                        else:
                            org_result = await asyncio.to_thread(
                                movie_organizer.organize,
                                source_file,
                                job.volume_label,
                                film.title,
                                film.year,
                                tmdb_id=film.tmdb_id,
                                edition=_edition,
                                already_clean=film.canonical,
                                conflict_resolution=_conflict,
                                extra_names=_extra_names,
                            )

                        if org_result.get("skipped"):
                            # "skip" keeps the library copy and leaves this rip in
                            # staging. It reports success with no main_file, so it
                            # must not fall into the organized branch below, which
                            # would record organized_to/final_path as "None".
                            title.state = TitleState.FAILED
                            title.match_details = _merge_match_details(
                                _clear_file_exists(title.match_details),
                                {"reason": "Skipped: file already exists in library"},
                            )
                            session.add(title)
                            job.progress_percent = 100.0
                            job.error_message = None
                            await self._state_machine.transition_to_completed(job, session)
                            logger.info(
                                "Kept the existing library file; the selected rip "
                                f"stays in staging: {source_file}"
                            )
                        elif org_result["success"]:
                            title.state = TitleState.COMPLETED
                            title.organized_from = source_file.name
                            title.organized_to = str(org_result["main_file"])
                            title.match_details = _clear_file_exists(title.match_details)
                            session.add(title)
                            _org_from = title.organized_from
                            _org_to = title.organized_to
                            _out = title.output_filename
                            _state = title.state.value
                            await ws_manager.broadcast_title_update(
                                job_id,
                                title.id,
                                _state,
                                organized_from=_org_from,
                                organized_to=_org_to,
                                output_filename=_out,
                            )
                            extras_mapping = org_result.get("extras_mapping") or {}
                            for extra in kept_extras:
                                dest = extras_mapping.get(Path(extra.output_filename).name)
                                extra.state = TitleState.COMPLETED
                                extra.organized_from = Path(extra.output_filename).name
                                extra.organized_to = str(dest) if dest else None
                                session.add(extra)
                                await ws_manager.broadcast_title_update(
                                    job_id,
                                    extra.id,
                                    extra.state.value,
                                    organized_from=extra.organized_from,
                                    organized_to=extra.organized_to,
                                )
                            job.progress_percent = 100.0
                            job.error_message = None
                            job.final_path = str(org_result["main_file"])
                            await self._state_machine.transition_to_completed(job, session)
                            logger.info(f"Organized movie: {org_result['main_file']}")
                        elif org_result.get("error_code") == "FILE_EXISTS":
                            title.state = TitleState.REVIEW
                            title.match_details = _merge_match_details(
                                title.match_details,
                                {
                                    "error": "file_exists",
                                    "message": str(org_result["error"]),
                                },
                            )

                            await self._state_machine.transition_to_review(
                                job,
                                session,
                                reason="File already exists in library",
                            )
                            logger.warning(
                                f"Organization conflict for movie: {org_result['error']}"
                            )
                        else:
                            title.state = TitleState.FAILED
                            logger.error(f"Failed to organize movie: {org_result['error']}")
                            await self._state_machine.transition_to_failed(
                                job,
                                session,
                                error_message=org_result["error"],
                            )

                return

            # TV: organize everything once all titles are resolved.
            await self._finalize_tv_if_resolved(session, job)

    async def _file_own_films(self, session, job: DiscJob, only: int | None = None) -> bool:
        """File the titles that are other films than the job's (#1012).

        Every waiting one, or just ``only``. Each goes under its own film's name with
        nothing swept along, and the job stays in review for whatever is left. Every
        rip is checked before the first one moves. Returns False when a library
        conflict parked one: the caller must stop, the reviewer has a question to
        answer. Raises ValueError for something the reviewer can fix and
        OrganizationError when a move failed.
        """
        job_id = job.id
        lock = self._file_as_extras_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            # Re-read inside the lock: a double click finds what the first one left.
            await session.refresh(job)
            statement = (
                select(DiscTitle)
                .where(DiscTitle.job_id == job_id)
                .order_by(DiscTitle.title_index)
                .execution_options(populate_existing=True)
            )
            waiting = [
                t
                for t in (await session.execute(statement)).scalars().all()
                if awaits_own_filing(t) and only in (None, t.id)
            ]
            if not waiting:
                return True
            if job.state != JobState.REVIEW_NEEDED:
                raise ValueError("Only a movie job awaiting review can file a film")
            for t in waiting:
                if not t.output_filename or not Path(t.output_filename).exists():
                    raise ValueError(
                        f"The file for {film_for(job, t).label} is missing. "
                        "Discard that title to finish without it."
                    )

            for t in waiting:
                if not await self._file_own_film(session, job, t):
                    return False
            return True

    async def _file_own_film(self, session, job: DiscJob, title: DiscTitle) -> bool:
        """File one title as its own film. False when a library conflict parked it."""
        film = film_for(job, title)
        source_file = Path(title.output_filename)
        edition = title.edition
        if edition and edition.lower() in film.title.lower():
            edition = None  # the title already spells it out, as in Select
        result = await self._organize_movie_title_alone(job, title, source_file, edition)

        conflict = result.get("error_code") == "FILE_EXISTS"
        if conflict:
            title.state = TitleState.REVIEW
            title.match_details = _merge_match_details(
                title.match_details, {"error": "file_exists", "message": str(result["error"])}
            )
        elif result.get("skipped"):
            title.state = TitleState.FAILED
            title.match_details = _merge_match_details(
                _clear_file_exists(title.match_details),
                {"reason": "Skipped: file already exists in library"},
            )
        elif not result.get("success"):
            raise OrganizationError(str(result.get("error") or f"Could not file {film.label}"))
        else:
            title.state = TitleState.COMPLETED
            title.is_extra = False
            title.organized_from = source_file.name
            title.organized_to = str(result["main_file"])
            title.match_details = _clear_file_exists(title.match_details)
        session.add(title)

        try:
            if conflict:
                await self._state_machine.transition_to_review(
                    job, session, reason="File already exists in library"
                )
            else:
                await session.commit()
        except Exception as e:
            # A filed rip is no longer in staging, so say where it went.
            logger.error(
                f"Job {job.id}: could not record the filing of title {title.title_index} "
                f"({sanitize_log_value(title.organized_to or 'not moved')})",
                exc_info=True,
            )
            raise OrganizationError(
                f"{film.label} was handled, but recording it failed: {e}"
            ) from e

        await ws_manager.broadcast_title_update(
            job.id,
            title.id,
            title.state.value,
            organized_from=title.organized_from,
            organized_to=title.organized_to,
            output_filename=title.output_filename,
            is_extra=title.is_extra,
            match_details=title.match_details,
        )
        logger.info(
            f"Job {job.id}: title {title.title_index} as its own film "
            f"{sanitize_log_value(film.label)}: {sanitize_log_value(title.organized_to or 'not filed')}"
        )
        return not conflict

    async def _complete_if_every_film_is_filed(self, session, job: DiscJob) -> None:
        """Finish a movie job whose last open title was another film (#1012).

        Select on the job's own film normally completes the job. With that film
        discarded, or kept as a version, nothing is left to Select.
        """
        statement = (
            select(DiscTitle).where(DiscTitle.job_id == job.id).order_by(DiscTitle.title_index)
        )
        titles = (await session.execute(statement)).scalars().all()
        filed = [t for t in titles if has_own_film(t) and t.organized_to]
        if not filed or any(_is_open_movie_title(t) for t in titles):
            return
        job.final_path = filed[0].organized_to
        job.progress_percent = 100.0
        job.error_message = None
        job.review_reason = None
        await self._state_machine.transition_to_completed(job, session)

    async def set_title_film(self, job_id: int, title_id: int, film: Film | None) -> None:
        """Say which film a ripped movie title is (#1012); ``None`` is the job's own.

        Records the answer and moves nothing. Naming the job's own film clears the
        title's, so the two can never both say the same thing. Any ruling made for
        the previous film (an extra, a library conflict and its answer) goes.

        Raises ValueError when the job is not a movie awaiting review, or the title
        has no rip waiting to be filed.
        """
        lock = self._file_as_extras_locks.setdefault(job_id, asyncio.Lock())
        async with lock, async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError("Job not found")
            if job.content_type != ContentType.MOVIE or job.state != JobState.REVIEW_NEEDED:
                raise ValueError("Only a movie job awaiting review can change a title's film")
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                raise ValueError("Title not found for this job")
            if title.organized_to or title.state in (TitleState.FAILED, TitleState.SKIPPED):
                raise ValueError("This title is already settled")
            if not title.output_filename:
                raise ValueError("Only a ripped title can be given another film")

            own = film_for(job, None)
            if film is not None and (
                film.tmdb_id == own.tmdb_id
                if film.tmdb_id and own.tmdb_id
                else (film.title, film.year) == (own.title, own.year)
            ):
                film = None
            title.film_title = film.title if film else None
            title.film_year = film.year if film else None
            title.film_tmdb_id = film.tmdb_id if film else None

            title.is_extra = False
            title.conflict_resolution = None
            if _has_file_exists(title.match_details):
                job.review_reason = None
            details = _title_details(title)
            if _is_skipped_by_extras_policy(title):
                title.state = TitleState.REVIEW
            if details.get("auto_sorted") == "extras":
                for key in ("auto_sorted", "action", "reason"):
                    details.pop(key, None)
            if details.get("error") == "file_exists":
                details.pop("error")
                details.pop("message", None)
            title.match_details = json.dumps(details) if details else None
            session.add_all([job, title])
            await session.commit()
            await ws_manager.broadcast_title_update(
                job_id,
                title.id,
                title.state.value,
                is_extra=False,
                match_details=title.match_details or "{}",
            )
            logger.info(
                f"Job {sanitize_log_value(job_id)}: title {title.title_index} is "
                f"{sanitize_log_value(film_for(job, title).label)}"
            )

    async def keep_movie_version(self, job_id: int, title_id: int, edition: str) -> str:
        """File one movie title beside the feature as another version of it (#966).

        A disc can carry two real cuts of one film (4:3 and 16:9, theatrical and
        extended). Select files one and deletes the rest, so the second is filed
        here first, with its own edition tag, and the job stays in review for the
        Select that finishes it (which leaves COMPLETED titles alone). Nothing else
        moves: no extras are swept along, and the "edition already in the title"
        suppression does not apply, since the tag is the only thing keeping this
        file off the feature's path. Returns the library path.

        Raises ValueError when the job is not a movie awaiting review, the title
        has no rip to file, the edition is blank, or the organize fails
        (including a library conflict, which is reported rather than re-parked).
        """
        lock = self._file_as_extras_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            return await self._keep_movie_version_locked(job_id, title_id, edition)

    @staticmethod
    async def _organize_movie_title_alone(
        job: DiscJob, title: DiscTitle, source_file: Path, edition: str | None
    ) -> dict:
        """File one movie title under its film's name; no other file moves with it."""
        from app.core import organizer

        film = film_for(job, title)
        return await asyncio.to_thread(
            organizer.organize_movie,
            source_file,
            film.title,
            film.year,
            _library_path_for_job(job, "movie"),
            move_extras=False,
            conflict_resolution=await _movie_conflict_strategy(title.conflict_resolution),
            tmdb_id=film.tmdb_id,
            edition=edition,
            already_clean=film.canonical,
            extra_files=[],
        )

    async def _keep_movie_version_locked(self, job_id: int, title_id: int, edition: str) -> str:
        from app.core.variants import KEPT_VERSION_KEY

        edition = (edition or "").strip()
        if not edition:
            raise ValueError("A version needs an edition label")

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError("Job not found")
            if job.content_type != ContentType.MOVIE or job.state != JobState.REVIEW_NEEDED:
                raise ValueError("Only a movie job awaiting review can keep a version")
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                raise ValueError("Title not found for this job")
            # COMPLETED is not "settled" here: on a movie job it also means ripped.
            if is_kept_movie_version(title.match_details):
                raise ValueError("This title is already filed as a version")
            if title.state in (TitleState.FAILED, TitleState.SKIPPED) or title.organized_to:
                raise ValueError("This title is already settled")
            if _is_unselected_by_cleanup(title):
                raise ValueError("This title's file was removed when another title was selected")
            source_file = Path(title.output_filename) if title.output_filename else None
            if source_file is None or not source_file.exists():
                raise ValueError("Only a ripped title can be kept as a version")

            org_result = await self._organize_movie_title_alone(job, title, source_file, edition)
            # A library conflict is the reviewer's to resolve (another tag, or clear
            # the slot); anything else is a server-side failure to file the file.
            if org_result.get("skipped"):
                raise ValueError("A file for this version is already in the library")
            if org_result.get("error_code") == "FILE_EXISTS":
                raise ValueError(str(org_result.get("error")))
            if not org_result.get("success"):
                raise OrganizationError(
                    str(org_result.get("error") or "Could not file this version")
                )

            title.edition = edition
            title.is_extra = False
            title.match_confidence = 1.0
            title.state = TitleState.COMPLETED
            title.organized_from = source_file.name
            title.organized_to = str(org_result["main_file"])
            title.match_details = _merge_match_details(
                _clear_file_exists(title.match_details), {KEPT_VERSION_KEY: True}
            )
            session.add(title)
            try:
                await session.commit()
            except Exception as e:
                # The file has already moved, so say where: a retry would find no
                # rip to file, and this line is how the reviewer finds the copy.
                logger.error(
                    f"Job {sanitize_log_value(job_id)}: filed version '{sanitize_log_value(edition)}' to "
                    f"{sanitize_log_value(title.organized_to)} but could not record it: "
                    f"{sanitize_log_value(str(e))}",
                    exc_info=True,
                )
                raise OrganizationError(
                    f"This version was filed to {title.organized_to}, but recording it failed: {e}"
                ) from e
            await ws_manager.broadcast_title_update(
                job_id,
                title.id,
                title.state.value,
                organized_from=title.organized_from,
                organized_to=title.organized_to,
                output_filename=title.output_filename,
                is_extra=False,
                match_details=title.match_details,
            )
            logger.info(
                f"Kept movie version '{sanitize_log_value(edition)}': "
                f"{sanitize_log_value(title.organized_to)}"
            )
            return title.organized_to

    async def file_movie_as_extras(self, job_id: int) -> int:
        """File every kept title of a movie job under the movie's ``Extras/``.

        The review's answer for a disc with no feature on it, typically a bonus
        disc that identified as the film (#813): every other movie action names
        one title the feature. Kept means still holding a rip the reviewer did not
        discard: discarded titles, rips an earlier Select deleted, and extras the
        skip policy already settled stay as they are. The movie's own file is
        never touched. Returns how many titles were filed.

        Raises ValueError when the job is not a movie awaiting review or nothing
        is left to file.
        """
        # Held for the whole action, and the session opened inside it, so a second
        # request (a double click, a retried POST) reads the state the first one
        # left instead of passing the REVIEW_NEEDED check alongside it and filing
        # the same titles again past the first run's Extra N.
        lock = self._file_as_extras_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            return await self._file_movie_as_extras_locked(job_id)

    async def _file_movie_as_extras_locked(self, job_id: int) -> int:
        from app.core import organizer

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError("Job not found")
            if job.content_type != ContentType.MOVIE or job.state != JobState.REVIEW_NEEDED:
                raise ValueError("Only a movie job awaiting review can be filed as extras")

            statement = (
                select(DiscTitle).where(DiscTitle.job_id == job_id).order_by(DiscTitle.title_index)
            )
            disc_titles = (await session.execute(statement)).scalars().all()
            pending_film = next((t for t in disc_titles if awaits_own_filing(t)), None)
            if pending_film is not None:
                raise ValueError(
                    f"File or discard {film_for(job, pending_film).label} first: "
                    "it is another film, not an extra."
                )
            titles = [
                t
                for t in disc_titles
                if not has_own_film(t)
                and t.state not in (TitleState.FAILED, TitleState.SKIPPED, TitleState.COMPLETED)
                and t.matched_episode != "skip"
                and t.output_filename
                and Path(t.output_filename).exists()
            ]
            if not titles:
                raise ValueError("Nothing is left to file as extras")

            film = film_for(job, None)  # bonus content belongs to the disc's own film
            _lib_path = _library_path_for_job(job, "movie")
            files = [Path(t.output_filename) for t in titles]
            if not await self._state_machine.transition_to_organizing(job, session):
                raise ValueError("Only a movie job awaiting review can be filed as extras")

            try:
                result = await asyncio.to_thread(
                    organizer.organize_movie_extras,
                    files,
                    film.title,
                    film.year,
                    _lib_path,
                    tmdb_id=film.tmdb_id,
                    already_clean=film.canonical,
                    extra_names=extra_names_by_file(job, titles),
                )
            except Exception as e:
                # Anything outside the organizer's own guarded move (reading the
                # naming config, say) must not leave the job stranded in ORGANIZING.
                logger.error(f"Filing movie extras crashed: {e}", exc_info=True)
                result = {"success": False, "extras_dir": None, "moved": {}, "error": str(e)}

            moved = result.get("moved") or {}
            for t in titles:
                dest = moved.get(str(Path(t.output_filename)))
                if dest is None:
                    continue
                t.state = TitleState.COMPLETED
                t.is_extra = True
                t.is_selected = False
                t.organized_from = Path(t.output_filename).name
                t.organized_to = str(dest)
                t.match_details = _clear_file_exists(t.match_details)
                session.add(t)
                await ws_manager.broadcast_title_update(
                    job_id,
                    t.id,
                    t.state.value,
                    organized_from=t.organized_from,
                    organized_to=t.organized_to,
                    is_extra=True,
                )

            if not result["success"]:
                await self._state_machine.transition_to_failed(
                    job, session, error_message=result["error"]
                )
                logger.error(f"Failed to file movie extras: {result['error']}")
                return len(moved)

            job.final_path = str(result["extras_dir"])
            job.progress_percent = 100.0
            job.error_message = None
            await self._state_machine.transition_to_completed(job, session)
            logger.info(f"Filed {len(moved)} title(s) as extras in {result['extras_dir']}")
            return len(moved)

    @staticmethod
    def _validated_decision_code(title: DiscTitle, episode_code: str | None) -> str | None:
        """A review decision's code, canonical, or ``ValueError`` when malformed (#830).

        No code (leave the pick alone) and a re-save of exactly what the title
        already holds pass untouched: the review page re-submits pre-filled picks,
        and one odd legacy value must not make the whole disc unsaveable.
        """
        if not episode_code or episode_code == title.matched_episode:
            return episode_code
        return canonical_assignment_code(episode_code)

    @staticmethod
    def _tv_skip_as_discard(
        episode_code: str | None, conflict_resolution: str | None, *, is_tv: bool
    ) -> tuple[str | None, str | None]:
        """For TV, "skip" (keep the library copy) is exactly a Discard.

        One rule for the batch pre-check and ``_apply_decision_fields``, so a code
        the Discard throws away is never what fails the batch.
        """
        if is_tv and conflict_resolution == "skip":
            return "skip", None
        return episode_code, conflict_resolution

    @staticmethod
    def _apply_decision_fields(
        title: DiscTitle,
        episode_code: str | None,
        edition: str | None,
        conflict_resolution: str | None = None,
        *,
        is_tv: bool = False,
    ) -> None:
        """Apply a single review decision to a title's fields (no commit).

        Shared by the single-title ``apply_review`` and the batch path so both
        record decisions identically. Does not organize or change job state.

        A recorded conflict choice answers a conflict on ONE target path, so a
        decision that moves the target (new episode, new edition) clears it;
        otherwise "Replace" chosen for S01E03 would silently replace S01E05
        after a later reassignment. A choice sent with the same decision is
        applied after the clear. For TV, "skip" (keep the library copy) is
        exactly a Discard, so it becomes one and the organizer never sees it.
        """
        episode_code, conflict_resolution = FinalizationCoordinator._tv_skip_as_discard(
            episode_code, conflict_resolution, is_tv=is_tv
        )
        episode_code = FinalizationCoordinator._validated_decision_code(title, episode_code)

        target_moved = (
            episode_code not in (None, "", "skip")
            and (episode_code if episode_code == "extra" else normalize_episode_code(episode_code))
            != title.matched_episode
        ) or bool(edition and edition != title.edition)
        if target_moved:
            title.conflict_resolution = None
        if conflict_resolution in CONFLICT_STRATEGIES:
            title.conflict_resolution = conflict_resolution

        if episode_code:
            # Canonicalize so padded/unpadded and hyphen/run-on spellings of one
            # assignment ("S1E3", "S01E03"; "S01E01E02", "S01E01-E02") can't land
            # in the DB as distinct claims. Pseudo-codes pass through untouched.
            if episode_code not in ("extra", "skip"):
                title.matched_episode = normalize_episode_code(episode_code)
            else:
                title.matched_episode = episode_code
            if episode_code == "extra":
                title.is_extra = True
            elif episode_code != "skip":
                # Reassigning a (possibly auto-detected) extra to a real episode
                # must clear the extra flag so finalize files it as an episode,
                # not back into Extras/.
                title.is_extra = False

        if is_tv:
            # A TV title's edition is its variant label (#966). None leaves it
            # alone; a label that names no variant once sanitized ("", "   ",
            # "{}") clears it, so the stored value always matches the filename.
            if edition is not None:
                from app.core.organizer import sanitize_variant_label

                label = edition.strip()
                title.edition = label if sanitize_variant_label(label) else None
        elif edition:
            title.edition = edition

        title.match_confidence = 1.0  # User-confirmed

        # Discard: mark title as failed for both movie and TV.
        if episode_code == "skip":
            title.state = TitleState.FAILED

    async def _finalize_tv_if_resolved(self, session, job) -> None:
        """Organize a TV job's resolved titles in one pass once none are unresolved.

        Runs a single organization sweep with one monotonic ``extra_index``, so
        marking many extras at once names them uniquely (``Extra tNN``) instead
        of colliding on FILE_EXISTS across repeated single-title finalizes.
        """
        from app.core.organizer import (
            organize_tv_episode,
            organize_tv_extras,
            tv_organizer,
        )
        from app.services.episode_ordering_service import resolve_show_ordering

        job_id = job.id

        # Check for unresolved titles, excluding already-completed and failed
        # titles (they don't need review).
        result = await session.execute(
            select(DiscTitle).where(
                DiscTitle.job_id == job_id,
                DiscTitle.state.notin_(
                    [TitleState.COMPLETED, TitleState.FAILED, TitleState.SKIPPED]
                ),
            )
        )
        unresolved = [
            t
            for t in result.scalars().all()
            if t.matched_episode is None or _is_unconfirmed_part(t)
        ]

        if unresolved:
            await session.commit()
            return

        # Preflight the destination before entering ORGANIZING: an unwritable
        # library is a configuration problem, and saying so up front beats
        # failing once per title with the same errno (#563).
        _preflight_root = _library_path_for_job(job, "tv")
        if _preflight_root is None:
            from app.services.config_service import get_config_sync

            _preflight_root = get_config_sync().library_tv_path
        unwritable = await asyncio.to_thread(check_library_writable, _preflight_root)
        if unwritable:
            logger.error(f"Job {job_id}: library preflight failed - {unwritable}")
            await self._state_machine.transition_to_failed(
                job, session, error_message=f"Cannot organize into the TV library: {unwritable}"
            )
            return

        job.state = JobState.ORGANIZING
        session.add(job)
        await session.commit()
        await ws_manager.broadcast_job_update(job_id, JobState.ORGANIZING.value)

        all_titles_result = await session.execute(
            select(DiscTitle).where(
                DiscTitle.job_id == job_id,
                DiscTitle.matched_episode.isnot(None),
            )
        )
        resolved_titles = all_titles_result.scalars().all()

        # Resolve output ordering once for this sweep (#200); filename-only projection.
        ordering, ordering_group_id = await resolve_show_ordering(job.tmdb_id, session)
        _tmdb_id_str = str(job.tmdb_id) if job.tmdb_id else None
        _tmdb_year = job.tmdb_year

        success_count = 0
        conflict_count = 0
        organize_errors: list[str] = []
        missing_files: list[str] = []

        extra_index = 1
        _extras_season = extras_season(
            job.detected_season, [t.matched_episode for t in resolved_titles]
        )
        for disc_title in resolved_titles:
            if disc_title.output_filename and disc_title.matched_episode != "skip":
                # Skip already-organized titles
                if disc_title.state == TitleState.COMPLETED and disc_title.organized_to:
                    success_count += 1
                    continue

                source_file = Path(disc_title.output_filename)
                if source_file.exists():
                    _lib_path = _library_path_for_job(job, "tv")
                    # Per title: a code from a corpus numbered unlike the TMDB roster is not
                    # a coordinate the episode group can resolve, so it keeps aired numbering.
                    _title_ordering = _ordering_for_title(
                        disc_title.match_details, ordering, job.episode_namespace
                    )
                    if disc_title.matched_episode == "extra":
                        org_result = await asyncio.to_thread(
                            organize_tv_extras,
                            source_file,
                            job.detected_title or job.volume_label,
                            _extras_season,
                            library_path=_lib_path,
                            disc_number=job.disc_number or 1,
                            extra_index=extra_index,
                            title_index=disc_title.title_index,
                            tmdb_id=_tmdb_id_str,
                            year=_tmdb_year,
                            extra_name=extra_name_for(job, disc_title),
                        )
                        extra_index += 1
                    else:
                        if _lib_path:
                            org_result = await asyncio.to_thread(
                                organize_tv_episode,
                                source_file,
                                job.detected_title or job.volume_label,
                                disc_title.matched_episode,
                                _lib_path,
                                _tv_conflict_strategy(disc_title.conflict_resolution),
                                tmdb_id=_tmdb_id_str,
                                ordering=_title_ordering,
                                episode_group_id=ordering_group_id,
                                year=_tmdb_year,
                                episode_namespace=job.episode_namespace,
                                variant=disc_title.edition,
                            )
                        else:
                            org_result = await asyncio.to_thread(
                                tv_organizer.organize,
                                source_file,
                                job.detected_title or job.volume_label,
                                disc_title.matched_episode,
                                tmdb_id=_tmdb_id_str,
                                ordering=_title_ordering,
                                episode_group_id=ordering_group_id,
                                year=_tmdb_year,
                                conflict_resolution=_tv_conflict_strategy(
                                    disc_title.conflict_resolution
                                ),
                                episode_namespace=job.episode_namespace,
                                variant=disc_title.edition,
                            )
                    if org_result["success"]:
                        success_count += 1
                        disc_title.organized_from = source_file.name
                        disc_title.organized_to = (
                            str(org_result.get("final_path"))
                            if org_result.get("final_path")
                            else None
                        )
                        disc_title.is_extra = disc_title.matched_episode == "extra"
                        if disc_title.matched_episode != "extra" and _title_ordering != "aired":
                            disc_title.episode_ordering = _title_ordering
                            disc_title.episode_group_id = ordering_group_id
                        disc_title.state = TitleState.COMPLETED
                        logger.info(f"Organized: {org_result['final_path']}")
                    elif org_result.get("error_code") == "FILE_EXISTS":
                        conflict_count += 1
                        disc_title.state = TitleState.REVIEW
                        disc_title.match_details = _merge_match_details(
                            disc_title.match_details,
                            {
                                "error": "file_exists",
                                "message": str(org_result["error"]),
                            },
                        )
                        logger.warning(f"Organization conflict for TV: {org_result['error']}")
                    else:
                        err = str(org_result.get("error") or "unknown error")
                        organize_errors.append(err)
                        disc_title.match_details = _organize_failure_details(
                            disc_title.match_details, err
                        )
                        # Flag the title too: left at MATCHED it looks organized,
                        # and nothing downstream can tell its file never moved.
                        disc_title.state = TitleState.REVIEW
                        logger.error(f"Failed to organize title {disc_title.id}: {err}")

                    session.add(disc_title)
                    await session.commit()
                    await ws_manager.broadcast_title_update(
                        job_id,
                        disc_title.id,
                        disc_title.state.value,
                        matched_episode=disc_title.matched_episode,
                        match_confidence=disc_title.match_confidence,
                        organized_from=disc_title.organized_from,
                        organized_to=disc_title.organized_to,
                        output_filename=disc_title.output_filename,
                        is_extra=disc_title.is_extra,
                        match_details=disc_title.match_details,
                    )
                else:
                    missing_files.append(source_file.name)
                    logger.warning(f"Source file not found: {source_file}")

        failure_total = len(organize_errors) + len(missing_files)
        if conflict_count > 0:
            await self._state_machine.transition_to_review(
                job,
                session,
                reason=f"{conflict_count} files already exist in library",
            )
        elif failure_total > 0 and success_count > 0:
            # Partial success is NOT completion: some files are still sitting in
            # staging. Park the disc in review naming the real cause, instead of
            # reporting COMPLETED over a file that never moved.
            await self._state_machine.transition_to_review(
                job,
                session,
                reason=(
                    f"{failure_total} title(s) failed to organize: "
                    f"{_summarize_organize_failures(organize_errors, missing_files)}"
                ),
            )
        elif success_count > 0:
            await self._complete_tv_job(session, job)
        else:
            # Carry the real cause: this used to be a hardcoded string, leaving
            # the user with "Failed to organize files" and no errno (#563).
            await self._state_machine.transition_to_failed(
                job,
                session,
                error_message=(
                    "Failed to organize files: "
                    f"{_summarize_organize_failures(organize_errors, missing_files)}"
                ),
            )

    async def apply_review_batch(self, job_id: int, decisions: list[dict]) -> None:
        """Apply several review decisions for a job in one atomic pass.

        ``decisions`` is a list of ``{"title_id", "episode_code", "edition"}``
        dicts. For TV, every decision is recorded first, then the job is
        finalized once — so bulk "mark as extra" organizes without FILE_EXISTS
        collisions. Movies stay single-title: each decision runs the proven
        ``apply_review`` path.
        """
        # An empty batch is a no-op — never let it sweep an already-resolved
        # disc into finalization.
        if not decisions:
            return

        # Re-verify state inside our own session: the HTTP route's check is a
        # stale snapshot by the time we run, and a concurrent save could have
        # moved the job out of review.
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError("Job not found")
            if job.state != JobState.REVIEW_NEEDED:
                raise ValueError("Job is not awaiting review")

            if job.content_type != ContentType.MOVIE:
                # TV: record every decision and finalize once, all in this
                # single session. Every decision is checked before any title is
                # touched, so one malformed code rejects the batch cleanly.
                checked = []
                for decision in decisions:
                    title = await session.get(DiscTitle, decision["title_id"])
                    if not title or title.job_id != job_id:
                        raise ValueError(f"Title {decision['title_id']} not found for this job")
                    code, _ = self._tv_skip_as_discard(
                        decision.get("episode_code"),
                        decision.get("conflict_resolution"),
                        is_tv=True,
                    )
                    self._validated_decision_code(title, code)
                    checked.append((title, decision))
                for title, decision in checked:
                    self._apply_decision_fields(
                        title,
                        decision.get("episode_code"),
                        decision.get("edition"),
                        decision.get("conflict_resolution"),
                        is_tv=True,
                    )
                    session.add(title)
                await session.commit()
                await self._finalize_tv_if_resolved(session, job)
                return

        # Movies are single-title selection: apply via the proven single-title
        # path, stopping once the job leaves review — the first accepted version
        # finalizes the job, so later decisions would run on a non-review job.
        for decision in decisions:
            async with async_session() as session:
                current = await session.get(DiscJob, job_id)
                if not current or current.state != JobState.REVIEW_NEEDED:
                    break
            await self.apply_review(
                job_id,
                decision["title_id"],
                episode_code=decision.get("episode_code"),
                edition=decision.get("edition"),
                conflict_resolution=decision.get("conflict_resolution"),
            )

    async def process_matched_titles(self, job_id: int) -> dict:
        """Process all matched titles for a job without waiting for unresolved ones."""
        from app.core.organizer import organize_tv_episode, organize_tv_extras, tv_organizer
        from app.services.episode_ordering_service import resolve_show_ordering

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError("Job not found")

            result = await session.execute(
                select(DiscTitle).where(
                    DiscTitle.job_id == job_id,
                    DiscTitle.matched_episode.isnot(None),
                    DiscTitle.matched_episode != "skip",
                    DiscTitle.state.not_in(
                        [TitleState.COMPLETED, TitleState.FAILED, TitleState.SKIPPED]
                    ),
                )
            )
            matched_titles = [t for t in result.scalars().all() if not _is_unconfirmed_part(t)]

            # Resolve output ordering once for this sweep (#200); filename-only projection.
            ordering, ordering_group_id = await resolve_show_ordering(job.tmdb_id, session)
            _tmdb_id_str = str(job.tmdb_id) if job.tmdb_id else None
            _tmdb_year = job.tmdb_year

            success_count = 0
            conflict_count = 0
            failure_count = 0
            extra_index = 1
            # Every title votes, including episodes an earlier sweep filed.
            codes = await session.execute(
                select(DiscTitle.matched_episode).where(DiscTitle.job_id == job_id)
            )
            _extras_season = extras_season(job.detected_season, codes.scalars().all())

            for disc_title in matched_titles:
                if not disc_title.output_filename:
                    continue

                source_file = Path(disc_title.output_filename)
                if not source_file.exists():
                    logger.warning(f"Source file not found: {source_file}")
                    continue

                _lib_path = _library_path_for_job(job, "tv")
                # Per title: a code from a corpus numbered unlike the TMDB roster is not
                # a coordinate the episode group can resolve, so it keeps aired numbering.
                _title_ordering = _ordering_for_title(
                    disc_title.match_details, ordering, job.episode_namespace
                )
                if disc_title.matched_episode == "extra":
                    org_result = await asyncio.to_thread(
                        organize_tv_extras,
                        source_file,
                        job.detected_title or job.volume_label,
                        _extras_season,
                        library_path=_lib_path,
                        disc_number=job.disc_number or 1,
                        extra_index=extra_index,
                        title_index=disc_title.title_index,
                        tmdb_id=_tmdb_id_str,
                        year=_tmdb_year,
                        extra_name=extra_name_for(job, disc_title),
                    )
                    extra_index += 1
                else:
                    if _lib_path:
                        org_result = await asyncio.to_thread(
                            organize_tv_episode,
                            source_file,
                            job.detected_title or job.volume_label,
                            disc_title.matched_episode,
                            _lib_path,
                            _tv_conflict_strategy(disc_title.conflict_resolution),
                            tmdb_id=_tmdb_id_str,
                            ordering=_title_ordering,
                            episode_group_id=ordering_group_id,
                            year=_tmdb_year,
                            episode_namespace=job.episode_namespace,
                            variant=disc_title.edition,
                        )
                    else:
                        org_result = await asyncio.to_thread(
                            tv_organizer.organize,
                            source_file,
                            job.detected_title or job.volume_label,
                            disc_title.matched_episode,
                            tmdb_id=_tmdb_id_str,
                            ordering=_title_ordering,
                            episode_group_id=ordering_group_id,
                            year=_tmdb_year,
                            conflict_resolution=_tv_conflict_strategy(
                                disc_title.conflict_resolution
                            ),
                            episode_namespace=job.episode_namespace,
                            variant=disc_title.edition,
                        )

                if org_result["success"]:
                    success_count += 1
                    disc_title.organized_from = source_file.name
                    disc_title.organized_to = (
                        str(org_result.get("final_path")) if org_result.get("final_path") else None
                    )
                    disc_title.is_extra = disc_title.matched_episode == "extra"
                    if disc_title.matched_episode != "extra" and _title_ordering != "aired":
                        disc_title.episode_ordering = _title_ordering
                        disc_title.episode_group_id = ordering_group_id
                    disc_title.state = TitleState.COMPLETED
                    logger.info(f"Organized: {org_result['final_path']}")
                elif org_result.get("error_code") == "FILE_EXISTS":
                    conflict_count += 1
                    disc_title.state = TitleState.REVIEW
                    disc_title.match_details = _merge_match_details(
                        disc_title.match_details,
                        {
                            "error": "file_exists",
                            "message": str(org_result["error"]),
                        },
                    )
                    logger.warning(f"Organization conflict for TV: {org_result['error']}")
                else:
                    # Persist the cause before moving on. A bare `continue` left
                    # the track looking like an ordinary unmatched one (#563).
                    err = str(org_result.get("error") or "unknown error")
                    failure_count += 1
                    disc_title.match_details = _organize_failure_details(
                        disc_title.match_details, err
                    )
                    disc_title.state = TitleState.REVIEW
                    logger.error(f"Failed to organize title {disc_title.id}: {err}")

                session.add(disc_title)
                await session.commit()
                await ws_manager.broadcast_title_update(
                    job_id,
                    disc_title.id,
                    disc_title.state.value,
                    matched_episode=disc_title.matched_episode,
                    match_confidence=disc_title.match_confidence,
                    organized_from=disc_title.organized_from,
                    organized_to=disc_title.organized_to,
                    output_filename=disc_title.output_filename,
                    is_extra=disc_title.is_extra,
                    match_details=disc_title.match_details,
                )

            # Check if any unresolved titles remain
            unresolved_result = await session.execute(
                select(DiscTitle).where(
                    DiscTitle.job_id == job_id,
                    DiscTitle.state.not_in(
                        [TitleState.COMPLETED, TitleState.FAILED, TitleState.SKIPPED]
                    ),
                )
            )
            unresolved = [
                t
                for t in unresolved_result.scalars().all()
                if t.matched_episode is None or _is_unconfirmed_part(t)
            ]

            # A title whose move failed still has a matched_episode, so the
            # "unresolved" query above cannot see it. Without failure_count the
            # job would complete while its files sat in staging (#563).
            if not unresolved and conflict_count == 0 and failure_count == 0:
                await self._complete_tv_job(session, job)
            else:
                await session.commit()

        return {
            "organized": success_count,
            "conflicts": conflict_count,
            "unresolved": len(unresolved),
        }
